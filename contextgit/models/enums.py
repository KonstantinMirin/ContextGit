"""Enumerations for contextgit data models.

This module defines the core enumerations used throughout the contextgit system:
- NodeType: Types of requirement/context nodes
- NodeStatus: Lifecycle status of nodes
- RelationType: Types of traceability relationships between nodes
- SyncStatus: Synchronization status of linked nodes
"""

from enum import Enum


class _ExtensibleStrType(str):
    """Base for extensible string types that work with Pydantic v2."""

    def __new__(cls, value: str) -> "_ExtensibleStrType":
        return str.__new__(cls, value)

    @property
    def value(self) -> str:
        """Compatibility with code that reads .value (Enum pattern)."""
        return str(self)

    @classmethod
    def __get_pydantic_core_schema__(cls, _source_type, _handler):
        from pydantic import GetCoreSchemaHandler
        from pydantic_core import core_schema
        return core_schema.no_info_plain_validator_function(
            lambda v: cls(v) if not isinstance(v, cls) else v,
            serialization=core_schema.to_string_ser_schema(),
        )


class NodeType(_ExtensibleStrType):
    """Extensible node type.

    Any string value is a valid NodeType. Built-in constants are provided for
    the standard types, but downstream projects can use any string
    (e.g. NodeType("use_case"), NodeType("scenario")).
    """

    BUSINESS: "NodeType"
    SYSTEM: "NodeType"
    ARCHITECTURE: "NodeType"
    CODE: "NodeType"
    TEST: "NodeType"
    DECISION: "NodeType"
    OTHER: "NodeType"

    def __repr__(self) -> str:
        return f"NodeType({str(self)!r})"


# Built-in constants (backward compatible with NodeType.BUSINESS etc.)
NodeType.BUSINESS = NodeType("business")
NodeType.SYSTEM = NodeType("system")
NodeType.ARCHITECTURE = NodeType("architecture")
NodeType.CODE = NodeType("code")
NodeType.TEST = NodeType("test")
NodeType.DECISION = NodeType("decision")
NodeType.OTHER = NodeType("other")


class NodeStatus(_ExtensibleStrType):
    """Extensible node status. Any string value is valid."""

    DRAFT: "NodeStatus"
    ACTIVE: "NodeStatus"
    DEPRECATED: "NodeStatus"
    SUPERSEDED: "NodeStatus"

    def __repr__(self) -> str:
        return f"NodeStatus({str(self)!r})"


NodeStatus.DRAFT = NodeStatus("draft")
NodeStatus.ACTIVE = NodeStatus("active")
NodeStatus.DEPRECATED = NodeStatus("deprecated")
NodeStatus.SUPERSEDED = NodeStatus("superseded")


class RelationType(Enum):
    """Relation type enumeration.

    Defines the types of traceability relationships between nodes:
    - REFINES: Target provides more detail about source
    - IMPLEMENTS: Target implements the requirements in source
    - TESTS: Target tests the functionality in source
    - DERIVED_FROM: Target is derived from source
    - DEPENDS_ON: Target depends on source
    """

    REFINES = "refines"
    IMPLEMENTS = "implements"
    TESTS = "tests"
    DERIVED_FROM = "derived_from"
    DEPENDS_ON = "depends_on"


class SyncStatus(Enum):
    """Sync status enumeration.

    Defines the synchronization status of linked nodes:
    - OK: Source and target are in sync
    - UPSTREAM_CHANGED: Source node has changed since link was created
    - DOWNSTREAM_CHANGED: Target node has changed since link was created
    - BROKEN: Link is broken (referenced node no longer exists)
    """

    OK = "ok"
    UPSTREAM_CHANGED = "upstream_changed"
    DOWNSTREAM_CHANGED = "downstream_changed"
    BROKEN = "broken"
