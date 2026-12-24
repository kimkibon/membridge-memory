from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional


KindType = Literal["atom", "decision", "moc", "synthesis", "procedural"]
AtomType = Literal["semantic", "episodic"]
TrustLevel = Literal[
    "user_direct",
    "user_requested_revision",
    "agent_generated",
    "external_untrusted",
]
EdgeRelation = Literal["supersedes", "derived_from", "contradicts", "depends_on"]


@dataclass
class EdgeInput:
    target_id: str
    relation: EdgeRelation
    reason: Optional[str] = None


@dataclass
class MemoryDraft:
    scope: str
    summary: str
    body: str
    kind: KindType = "atom"
    atom_type: Optional[AtomType] = "semantic"
    trust_level: TrustLevel = "user_direct"
    importance: float = 0.5
    event_time: Optional[int] = None
    valid_from: Optional[int] = None
    valid_until: Optional[int] = None
    supersedes: list[str] = field(default_factory=list)
    moc_refs: list[str] = field(default_factory=list)
    edges: list[EdgeInput] = field(default_factory=list)
    taint_flags: list[str] = field(default_factory=list)
    decision: Optional[dict[str, Any]] = None
    synthesis_sources: list[dict[str, str]] = field(default_factory=list)
    logical_id: Optional[str] = None
    revision: int = 1
