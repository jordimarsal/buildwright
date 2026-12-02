"""Parse debrief's ``routing.propose`` output (its ADR-0003 diff-as-text).

The contract is debrief's rendered proposal, pinned by fixtures on both sides:
this parser only ever applies ``+ BW_ROLE_<ROLE>=<model>`` lines, so a ``-``
line can never un-apply anything. Format drift between debrief and buildwright
fails ``tests/test_roles_apply.py`` (fixture ``debrief_proposal.txt``) before
any user pastes a broken proposal.

Spec: docs/specs/2026-11-14-roles-apply-design.md §4.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# `(?a:\w)` is ASCII-only \w (role names are ASCII): spelled concisely, with no
# duplicate range in the class and no backtracking trap.
_CANDIDATE_RE = re.compile(r"^\+\s*bw_role_((?a:\w)+)=(\S+)\s*$", re.IGNORECASE)
_PROPOSAL_RE = re.compile(r"^proposal:")

_LINE_KINDS: tuple[tuple[str, str], ...] = (
    ("minus", "- "),
    ("why", "why "),
    ("signature", "signature:"),
    ("note", "note:"),
    ("not_applied", "not applied:"),
)


@dataclass(frozen=True)
class Candidate:
    """One ``+ BW_ROLE_<ROLE>=<model>`` line, canonicalized."""

    role: str  # canonical lowercase, e.g. "worker" (matches config.ROLES)
    role_env: str  # "BW_ROLE_WORKER"
    model: str  # target registry id
    why: tuple[str, ...] = ()  # the block's `why run` / `why bench` lines (display only)


@dataclass(frozen=True)
class ParseResult:
    candidates: tuple[Candidate, ...] = ()
    conflicts: tuple[str, ...] = ()  # non-empty => refuse the whole apply
    saw: dict[str, int] = field(default_factory=dict)  # line kinds found (for refusals)


def canonical_role(raw: str) -> tuple[str, str]:
    """`bw_role_Worker` -> ("worker", "BW_ROLE_WORKER") — mirrors debrief's canonicalization."""
    upper = raw.upper().removeprefix("BW_ROLE_")
    return upper.lower(), f"BW_ROLE_{upper}"


@dataclass
class _Entry:
    """Mutable accumulation for one role while scanning lines."""

    model: str
    role_env: str
    why: list[str] = field(default_factory=list)


def _bump(saw: dict[str, int], kind: str) -> None:
    """Count one line kind (``saw`` feeds the refusal summary)."""
    saw[kind] = saw.get(kind, 0) + 1


def _scan_candidate(
    line: str,
    saw: dict[str, int],
    entries: dict[str, _Entry],
    conflicts: list[str],
) -> tuple[bool, str | None]:
    """Read a ``+ BW_ROLE_<ROLE>=<model>`` line.

    Returns ``(matched, role)``: ``matched`` tells the caller the line is a
    candidate block (so it is not re-read as a malformed ``+`` line), ``role``
    is the role that owns the following ``why`` lines (None after a conflict).
    """
    m = _CANDIDATE_RE.match(line)
    if m is None:
        return False, None
    _bump(saw, "plus")
    role, role_env = canonical_role(m.group(1))
    model = m.group(2)
    prev = entries.get(role)
    if prev is not None and prev.model != model:
        conflicts.append(
            f"role {role} proposed twice with different models: {prev.model} vs {model}"
        )
        return True, None
    if role not in entries:
        entries[role] = _Entry(model=model, role_env=role_env)
    return True, role


def _line_kind(line: str) -> str | None:
    """The first ``_LINE_KINDS`` prefix the line starts with, if any."""
    for kind, prefix in _LINE_KINDS:
        if line.startswith(prefix):
            return kind
    return None


def _apply_line(
    line: str,
    saw: dict[str, int],
    entries: dict[str, _Entry],
    conflicts: list[str],
    last_role: str | None,
) -> str | None:
    """Classify one line, fold it into the accumulators, return the new ``last_role``."""
    if _PROPOSAL_RE.match(line):
        _bump(saw, "proposal")
        return None  # a why line before its `+` belongs to the next block
    matched, role = _scan_candidate(line, saw, entries, conflicts)
    if matched:
        return role if role is not None else last_role
    if line.startswith("+ "):
        _bump(saw, "plus_malformed")
        return last_role
    kind = _line_kind(line)
    if kind is not None:
        _bump(saw, kind)
        if kind == "why" and last_role is not None:
            entries[last_role].why.append(line)
    return last_role


def parse_proposals(text: str) -> ParseResult:
    """Extract the apply candidates from debrief's proposal text.

    Every other line kind is counted (``saw``) so an empty paste can be
    refused with a useful summary. Identical duplicates dedupe; the same role
    proposed with two different models is a conflict that refuses everything
    (never silently pick first or last).
    """
    saw: dict[str, int] = {}
    entries: dict[str, _Entry] = {}
    conflicts: list[str] = []
    last_role: str | None = None

    for line in text.splitlines():
        last_role = _apply_line(line, saw, entries, conflicts, last_role)

    if conflicts:
        return ParseResult(candidates=(), conflicts=tuple(conflicts), saw=saw)
    candidates = tuple(
        Candidate(role=role, role_env=entry.role_env, model=entry.model, why=tuple(entry.why))
        for role, entry in entries.items()
    )
    return ParseResult(candidates=candidates, saw=saw)
