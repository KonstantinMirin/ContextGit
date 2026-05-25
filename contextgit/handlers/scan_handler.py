"""Handler for contextgit scan command.

contextgit:
  id: C-101
  type: code
  title: "Scan Handler - File Scanning and Index Update Implementation"
  status: active
  upstream: [SR-012]
  tags: [cli, scanning, fr-3, metadata-parsing]

This module implements the ScanHandler, which is the most complex command handler.
It discovers metadata in Markdown files, creates/updates nodes, builds links, and
updates sync status.

Key Design Decisions:
--------------------
1. **ID Generation for 'auto' nodes**: When a metadata block has `id: auto`, we first
   check if a node with the same file and location already exists. If so, we reuse
   that ID. Otherwise, we generate a new sequential ID. This ensures that rescanning
   the same file doesn't create duplicate nodes.

2. **Link Preservation**: When doing partial scans (not --recursive), we preserve
   existing links that don't involve any of the scanned nodes. However, links
   involving scanned nodes are rebuilt from scratch based on the metadata.

   **Important**: Partial scans may lose some links if the referenced nodes aren't
   scanned. For example, if node A references node B in its upstream field, but you
   only scan file B (not A), the link A→B will be lost. Best practice is to always
   use `--recursive` for full project scans.

3. **Checksum Change Detection**: We calculate checksums of the extracted snippets
   (not the entire file) to detect content changes. When a checksum changes, we
   mark the node as updated and trigger sync status updates for all related links.

4. **Atomic Operations**: All index modifications are done in-memory and saved
   atomically at the end. If scanning fails partway through, the index is left
   unchanged (unless --dry-run is used, in which case nothing is saved anyway).
"""

import dataclasses
import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
import typer

from contextgit.handlers.base import BaseHandler
from contextgit.infra.filesystem import FileSystem
from contextgit.infra.yaml_io import YAMLSerializer
from contextgit.infra.output import OutputFormatter
from contextgit.domain.index.manager import IndexManager
from contextgit.domain.config.manager import ConfigManager
from contextgit.domain.metadata.parser import MetadataParser, RawMetadata
from contextgit.domain.location.resolver import LocationResolver
from contextgit.domain.location.snippet import SnippetExtractor
from contextgit.domain.checksum.calculator import ChecksumCalculator
from contextgit.domain.linking.engine import LinkingEngine
from contextgit.domain.id_gen.generator import IDGenerator
from contextgit.models.node import Node
from contextgit.models.enums import NodeType, NodeStatus
from contextgit.exceptions import InvalidMetadataError
from contextgit.scanners import get_scanner, get_supported_extensions


def _node_persisted_repr(node: Node) -> dict:
    """Persisted representation of a node with the volatile timestamp removed.

    Two nodes that serialize identically except for ``last_updated`` represent
    the same content, so a rescan must not rewrite the timestamp (which would
    churn the index on every no-op scan). Comparing ``to_dict()`` also
    normalizes tag ordering, so re-scanning a file with the same tags in a
    different order is correctly treated as unchanged.
    """
    d = node.to_dict()
    d.pop('last_updated', None)
    return d


class ScanHandler(BaseHandler):
    """Handler for contextgit scan command.

    The scan command discovers metadata blocks in multiple file formats and updates
    the index accordingly. It performs the following operations:
    1. Scans specified files/directories for supported files (Markdown, Python, JS/TS)
    2. Parses metadata blocks using format-specific scanners
    3. Creates or updates nodes in the index
    4. Generates IDs for nodes marked with 'id: auto'
    5. Extracts content snippets and calculates checksums
    6. Builds traceability links from upstream/downstream fields
    7. Updates sync status for changed nodes

    Supported formats:
    - Markdown (.md, .markdown): YAML frontmatter and HTML comments
    - Python (.py, .pyw): Module docstrings and comment blocks
    - JavaScript/TypeScript (.js, .jsx, .ts, .tsx, .mjs, .cjs): JSDoc blocks
    """

    def handle(
        self,
        path: str | None = None,
        recursive: bool = False,
        files: list[str] | None = None,
        dry_run: bool = False,
        format: str = "text",
        prune: bool | None = None,
    ) -> str:
        """
        Scan files for metadata and update index.

        Args:
            path: Path to scan (default: current directory)
            recursive: Scan recursively through subdirectories
            files: List of specific files to scan (overrides path/recursive)
            dry_run: Don't save changes to index
            format: Output format (text or json)
            prune: Remove nodes whose source file no longer exists. When None
                (the default), pruning is enabled only for a full-tree
                recursive scan and disabled for path/file-scoped scans, so a
                narrow scan can never delete nodes outside its scope.

        Returns:
            Summary of scan results formatted according to format parameter

        Raises:
            RepoNotFoundError: If not in a contextgit repository
            InvalidMetadataError: If metadata is malformed
        """
        # Find repo root
        repo_root = self.find_repo_root()

        # A full-tree scan covers the whole repo recursively (no explicit file
        # list, recursive, and either no path or the repo root itself). Only a
        # full-tree scan is safe to prune from by default: it has seen every
        # file, so a node whose source file is absent is genuinely gone.
        scanning_whole_repo = (
            not files
            and recursive
            and (path is None or Path(path).resolve() == Path(repo_root).resolve())
        )
        effective_prune = scanning_whole_repo if prune is None else prune

        # Load config and index
        config_mgr = ConfigManager(self.fs, self.yaml, repo_root)
        config = config_mgr.load_config()

        index_mgr = IndexManager(self.fs, self.yaml, repo_root)
        index = index_mgr.load_index()

        # Determine which files to scan
        files_to_scan = []

        if files:
            # Scan specific files provided as argument
            for file_path in files:
                file_path_obj = Path(file_path)
                if file_path_obj.is_absolute():
                    files_to_scan.append(str(file_path_obj))
                else:
                    # Convert relative path to absolute
                    abs_path = (Path(repo_root) / file_path).resolve()
                    files_to_scan.append(str(abs_path))
        else:
            # Determine scan path (default to repo root)
            if path:
                scan_path = Path(path).resolve()
                # Validate that path is within repo
                try:
                    scan_path.relative_to(repo_root)
                except ValueError:
                    # Path is outside repo, scan it anyway but warn
                    pass
            else:
                scan_path = Path(repo_root)

            # Find all supported files (markdown, python, javascript/typescript)
            supported_extensions = get_supported_extensions()
            for ext in supported_extensions:
                # Convert extension to glob pattern (e.g., '.py' -> '*.py')
                pattern = f"*{ext}"
                files_to_scan.extend(list(self.fs.walk_files(str(scan_path), pattern, recursive)))

        # Initialize domain components
        location_resolver = LocationResolver(self.fs)
        snippet_extractor = SnippetExtractor(self.fs)
        checksum_calc = ChecksumCalculator()
        linking_engine = LinkingEngine()
        id_gen = IDGenerator()

        # Track statistics
        nodes_added = []
        nodes_updated = []
        changed_nodes = set()
        metadata_map = {}  # node_id -> RawMetadata
        errors = []

        # Process each file
        for file_path in files_to_scan:
            # Calculate relative path from repo root
            try:
                rel_path = str(Path(file_path).relative_to(repo_root))
            except ValueError:
                # File is outside repo, use absolute path
                rel_path = str(file_path)

            # Get appropriate scanner for file type
            scanner = get_scanner(Path(file_path))
            if not scanner:
                # Skip files with unsupported extensions
                continue

            try:
                extracted_blocks = scanner.extract_metadata(Path(file_path))
            except InvalidMetadataError as e:
                errors.append(f"{rel_path}: {e}")
                continue
            except Exception as e:
                errors.append(f"{rel_path}: Unexpected error - {e}")
                continue

            # Convert ExtractedMetadata to RawMetadata and process
            for extracted in extracted_blocks:
                # Convert to RawMetadata format
                metadata = RawMetadata(
                    id=extracted.id,
                    type=extracted.type,
                    title=extracted.title,
                    upstream=extracted.upstream,
                    downstream=extracted.downstream,
                    status=extracted.status,
                    tags=extracted.tags,
                    llm_generated=extracted.llm_generated,
                    line_number=extracted.line_number,
                )
                try:
                    # Resolve location first (needed for finding existing nodes)
                    location = location_resolver.resolve_location(
                        file_path, metadata.line_number
                    )

                    # Extract snippet and calculate checksum
                    snippet = snippet_extractor.extract_snippet(file_path, location)
                    checksum = checksum_calc.calculate_checksum(snippet)

                    # Generate ID if auto
                    # If auto, first check if a node with same file+location exists
                    node_id = metadata.id
                    if node_id == "auto":
                        # Look for existing node with same file and location
                        existing_id = None
                        for existing_node_id, existing_node in index.nodes.items():
                            if (existing_node.file == rel_path and
                                existing_node.location == location):
                                existing_id = existing_node_id
                                break

                        if existing_id:
                            # Reuse existing ID
                            node_id = existing_id
                        else:
                            # Generate new ID
                            node_id = id_gen.next_id(metadata.type, index, config)

                    # Create timestamp
                    now = datetime.now(timezone.utc).isoformat()

                    # Create or update node
                    node = Node(
                        id=node_id,
                        type=NodeType(metadata.type),
                        title=metadata.title,
                        file=rel_path,
                        location=location,
                        status=NodeStatus(metadata.status),
                        last_updated=now,
                        checksum=checksum,
                        llm_generated=metadata.llm_generated,
                        tags=metadata.tags,
                    )

                    # Check if node exists
                    existing_node = index.nodes.get(node_id)
                    if existing_node is None:
                        # New node
                        index.nodes[node_id] = node
                        nodes_added.append(node_id)
                    elif _node_persisted_repr(node) == _node_persisted_repr(existing_node):
                        # Nothing but the timestamp would change — keep the
                        # existing node verbatim so a no-op rescan does not
                        # rewrite last_updated (the main source of index churn).
                        index.nodes[node_id] = existing_node
                    else:
                        # A real change occurred (content and/or metadata).
                        # Keep the fresh timestamp on the rebuilt node.
                        if existing_node.checksum != checksum:
                            changed_nodes.add(node_id)
                        nodes_updated.append(node_id)
                        index.nodes[node_id] = node

                    # Store metadata for linking phase
                    metadata_map[node_id] = metadata

                except Exception as e:
                    errors.append(f"{rel_path} (node {metadata.id}): {e}")
                    continue

        # Build links from metadata
        # Note: Link building requires scanning all files because links are bidirectional:
        # - A node can specify its upstream dependencies
        # - A node can specify its downstream dependencies
        # If we only scan a subset of files, we can't properly rebuild all links.
        #
        # For MVP simplicity, we rebuild ALL links from ALL scanned nodes.
        # This means partial scans will only update links for scanned nodes,
        # and may lose links from unscanned nodes.
        #
        # Best practice: Always use --recursive for full project scans.

        # Build new links from scanned nodes
        new_links = linking_engine.build_links_from_metadata(
            index.nodes, metadata_map
        )

        # build_links_from_metadata stamps every rebuilt link with a fresh
        # last_checked and SyncStatus.OK. For edges that already existed and are
        # otherwise identical, carry over the prior timestamp + sync_status so a
        # no-op rescan does not churn every link line. update_sync_status (below)
        # then bumps only the links whose endpoints actually changed.
        existing_link_by_key = {
            (l.from_id, l.to_id, l.relation_type): l for l in index.links
        }
        reconciled_links = []
        for link in new_links:
            prior = existing_link_by_key.get(
                (link.from_id, link.to_id, link.relation_type)
            )
            if prior is not None:
                link = dataclasses.replace(
                    link,
                    last_checked=prior.last_checked,
                    sync_status=prior.sync_status,
                )
            reconciled_links.append(link)
        new_links = reconciled_links

        # Get node IDs that were scanned
        scanned_node_ids = set(metadata_map.keys())

        # Preserve existing links that don't involve any scanned nodes
        preserved_links = [
            link for link in index.links
            if link.from_id not in scanned_node_ids and link.to_id not in scanned_node_ids
        ]

        # Combine preserved and new links
        index.links = preserved_links + new_links

        # Update sync status for changed nodes
        linking_engine.update_sync_status(index, changed_nodes)

        # Prune nodes whose source file no longer exists. Only done when
        # effective_prune is set (full-tree scan by default, or explicit
        # --prune). The criterion is file existence, never "was scanned", so
        # nodes in unscanned-but-present files are never removed. Edges touching
        # a pruned node are dropped to keep the graph consistent.
        nodes_pruned = []
        if effective_prune:
            for node_id in list(index.nodes.keys()):
                node_file = Path(index.nodes[node_id].file)
                if not node_file.is_absolute():
                    node_file = Path(repo_root) / node_file
                if not node_file.exists():
                    del index.nodes[node_id]
                    nodes_pruned.append(node_id)
            if nodes_pruned:
                pruned_set = set(nodes_pruned)
                index.links = [
                    link for link in index.links
                    if link.from_id not in pruned_set and link.to_id not in pruned_set
                ]

        # Save index (unless dry run)
        if not dry_run:
            index_mgr.save_index(index)

        # Format output
        summary = {
            'files_scanned': len(files_to_scan),
            'nodes_added': len(nodes_added),
            'nodes_updated': len(nodes_updated),
            'nodes_pruned': len(nodes_pruned),
            'errors': errors,
            'dry_run': dry_run,
        }

        if format == "json":
            return json.dumps(summary, indent=2)
        else:
            lines = [
                f"Scanned {len(files_to_scan)} files",
                f"Added: {len(nodes_added)} nodes",
                f"Updated: {len(nodes_updated)} nodes",
            ]
            if nodes_pruned:
                lines.append(f"Pruned: {len(nodes_pruned)} nodes (source file deleted)")
            if errors:
                lines.append(f"Errors: {len(errors)}")
                for error in errors[:5]:  # Show first 5 errors
                    lines.append(f"  - {error}")
                if len(errors) > 5:
                    lines.append(f"  ... and {len(errors) - 5} more errors")
            if dry_run:
                lines.append("(dry run - no changes saved)")
            return '\n'.join(lines)


def scan_command(
    path: str = typer.Argument(
        None,
        help="Path to scan (default: current directory)"
    ),
    recursive: bool = typer.Option(
        False,
        "--recursive",
        "-r",
        help="Scan recursively through subdirectories"
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Don't save changes to index"
    ),
    prune: Optional[bool] = typer.Option(
        None,
        "--prune/--no-prune",
        help="Remove index nodes whose source file no longer exists. "
             "Default: on for a full-tree recursive scan, off for "
             "path/file-scoped scans (so a narrow scan never deletes "
             "out-of-scope nodes)."
    ),
    format: str = typer.Option(
        "text",
        "--format",
        help="Output format: text or json"
    ),
):
    """Scan files for contextgit metadata and update index.

    Discovers metadata blocks in Markdown, Python, and JavaScript/TypeScript files,
    creates/updates nodes, generates IDs for 'auto' nodes, builds links, and
    updates sync status.

    Examples:
        # Scan current directory (non-recursive)
        contextgit scan

        # Scan specific directory recursively
        contextgit scan docs/ --recursive

        # Preview changes without saving
        contextgit scan --dry-run

        # Get JSON output for LLM consumption
        contextgit scan --format json
    """
    fs = FileSystem()
    yaml = YAMLSerializer()
    formatter = OutputFormatter()
    handler = ScanHandler(fs, yaml, formatter)

    try:
        result = handler.handle(
            path=path,
            recursive=recursive,
            dry_run=dry_run,
            format=format,
            prune=prune,
        )
        typer.echo(result)
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(code=1)
