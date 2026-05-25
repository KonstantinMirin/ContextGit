"""Regression tests for scan idempotency and deleted-file pruning.

Covers two fixes:

* Index serialization must be deterministic — a no-op rescan (no file
  changes) must leave the index byte-identical, so git diffs only ever show
  real changes. The previous behavior rewrote every node's ``last_updated``
  and every link's ``last_checked`` on every scan, churning the whole file.

* ``scan`` must prune nodes whose source file was deleted. The previous
  behavior left orphan nodes in the index forever. Pruning is on by default
  for full-tree recursive scans and off for path/file-scoped scans, with an
  explicit ``--prune/--no-prune`` override.

These tests restore the working directory in a finally block; the older
integration tests chdir without restoring, which leaks cwd between tests.
"""

import os
import tempfile
from pathlib import Path

from contextgit.handlers.init_handler import InitHandler
from contextgit.handlers.scan_handler import ScanHandler
from contextgit.infra.filesystem import FileSystem
from contextgit.infra.yaml_io import YAMLSerializer
from contextgit.infra.output import OutputFormatter

INDEX_PATH = ".contextgit/requirements_index.yaml"

REQ_MD = """---
contextgit:
  id: SR-001
  type: system
  title: "Sample requirement"
  status: active
  upstream: []
---
# Requirement
"""

IMPL_MD = """---
contextgit:
  id: C-001
  type: code
  title: "Sample impl"
  status: active
  upstream: [SR-001]
---
# Impl
"""


def _handler():
    return ScanHandler(FileSystem(), YAMLSerializer(), OutputFormatter())


def _setup_repo(tmpdir):
    fs, yaml, fmt = FileSystem(), YAMLSerializer(), OutputFormatter()
    InitHandler(fs, yaml, fmt).handle()
    Path("req.md").write_text(REQ_MD)
    Path("impl.md").write_text(IMPL_MD)


class TestScanIdempotency:
    def test_noop_rescan_is_byte_identical(self):
        prev = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.chdir(tmpdir)
                _setup_repo(tmpdir)

                _handler().handle(recursive=True)
                first = Path(INDEX_PATH).read_bytes()

                # No file changes between scans -> index must not move at all.
                _handler().handle(recursive=True)
                second = Path(INDEX_PATH).read_bytes()

                assert first == second, "no-op rescan churned the index"
        finally:
            os.chdir(prev)

    def test_real_change_updates_only_changed_node(self):
        prev = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.chdir(tmpdir)
                _setup_repo(tmpdir)

                _handler().handle(recursive=True)
                before = Path(INDEX_PATH).read_text().splitlines()

                Path("impl.md").write_text(IMPL_MD.replace("Sample impl", "Edited impl"))
                _handler().handle(recursive=True)
                after = Path(INDEX_PATH).read_text().splitlines()

                changed = set(before) ^ set(after)
                # The only non-timestamp content change must be the C-001 title.
                non_ts = [
                    ln for ln in changed
                    if "last_updated" not in ln and "last_checked" not in ln
                ]
                assert any("Edited impl" in ln for ln in non_ts)
                assert all(
                    "Sample impl" in ln or "Edited impl" in ln for ln in non_ts
                ), f"unexpected unrelated lines changed: {non_ts}"
        finally:
            os.chdir(prev)


class TestScanPrune:
    def test_full_tree_scan_prunes_deleted_file_node(self):
        prev = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.chdir(tmpdir)
                _setup_repo(tmpdir)
                _handler().handle(recursive=True)

                Path("impl.md").unlink()
                _handler().handle(recursive=True)  # prune defaults ON for full-tree

                text = Path(INDEX_PATH).read_text()
                assert "id: C-001" not in text, "deleted-file node not pruned"
                assert "id: SR-001" in text, "live node wrongly pruned"
                assert "C-001" not in text, "dangling link to pruned node remains"
        finally:
            os.chdir(prev)

    def test_path_scoped_scan_does_not_prune_by_default(self):
        prev = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.chdir(tmpdir)
                _setup_repo(tmpdir)
                _handler().handle(recursive=True)

                Path("impl.md").unlink()
                # Path-scoped scan (explicit file list) must NOT prune.
                _handler().handle(files=["req.md"])

                text = Path(INDEX_PATH).read_text()
                assert "id: C-001" in text, "path-scoped scan pruned out-of-scope node"
        finally:
            os.chdir(prev)

    def test_explicit_no_prune_overrides_full_tree_default(self):
        prev = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.chdir(tmpdir)
                _setup_repo(tmpdir)
                _handler().handle(recursive=True)

                Path("impl.md").unlink()
                _handler().handle(recursive=True, prune=False)

                text = Path(INDEX_PATH).read_text()
                assert "id: C-001" in text, "--no-prune did not suppress prune"
        finally:
            os.chdir(prev)

    def test_explicit_prune_only_removes_missing_file_nodes(self):
        prev = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                os.chdir(tmpdir)
                _setup_repo(tmpdir)
                _handler().handle(recursive=True)

                Path("impl.md").unlink()
                # Explicit prune on a file-scoped scan: only the gone file's
                # node is removed; SR-001 (file still present) is untouched.
                _handler().handle(files=["req.md"], prune=True)

                text = Path(INDEX_PATH).read_text()
                assert "id: C-001" not in text
                assert "id: SR-001" in text
        finally:
            os.chdir(prev)
