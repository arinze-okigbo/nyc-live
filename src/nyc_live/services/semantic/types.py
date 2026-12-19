"""Frozen shapes of the semantic (agent question) layer, version 1.

Every semantic tool returns a `SemanticAnswer`. It is built for an agent to read and
quote, so it never dumps whole snapshots. Rules every producer follows:

* **Provenance on everything.** Each `Section` lists the `Provenance` of every feed or
  table it was computed from; `SemanticAnswer.provenance` is the de-duplicated union.
  A provenance row always carries feed, status, fetched_at, stale_after and record_count.
* **Missing is an answer.** A section that cannot be computed is a `Missing` naming the
  feed (or table) and why, never an empty `Section` and never a guess.
* **Summary lines are derived, not invented.** Each `summary` line restates a number or
  fact found in `sections`; nothing in `summary` is absent from `sections`.
* **Proxies say so.** A derived metric that approximates something (e.g. headway gaps
  as a delay proxy) is named for what it measures, with a `notes` line saying it is a
  proxy.

Additive changes bump `SEMANTIC_VERSION`'s minor; a breaking change bumps the major and
keeps the old shape reachable (see docs/upgrade-log.md, Phase 3).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from nyc_live.contracts import Envelope, ErrorKind, FeedHealth, now_utc

SEMANTIC_VERSION = "1.0"

ProvenanceStatus = Literal["fresh", "stale", "error", "not_configured", "never_fetched"]

MissingKind = Literal[
    # a feed-level failure, mirrors contracts.ErrorKind values
    "not_configured",
    "upstream_http",
    "upstream_timeout",
    "upstream_parse",
    "rate_limited",
    "not_found",
    "internal",
    # semantic-layer reasons
    "no_store",  # the DuckDB warehouse could not be opened
    "insufficient_history",  # fewer samples than the minimum for a baseline
    "no_coverage",  # e.g. no camera within radius of the place
    "place_not_resolved",  # places.resolve found nothing
    "out_of_scope",  # the question needs data nyc-live does not collect
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Provenance(_Strict):
    """Where one input came from and how current it was."""

    feed: str = Field(description="FeedName value, or 'warehouse:<table>' for stored history.")
    status: ProvenanceStatus
    source_url: str | None = None
    fetched_at: AwareDatetime | None = None
    stale_after: AwareDatetime | None = None
    upstream_generated_at: AwareDatetime | None = Field(
        default=None, description="The upstream's own as-of time, when it publishes one."
    )
    record_count: int = Field(ge=0, description="Records this input contributed (0 on error).")
    error: str | None = Field(default=None, description="'<kind>: <message>' when status is error.")


class Section(_Strict):
    """One computed part of an answer."""

    kind: Literal["section"] = "section"
    provenance: list[Provenance] = Field(min_length=1)
    data: dict[str, Any] = Field(
        description="JSON-serializable result. Keys are documented per tool."
    )
    notes: list[str] = Field(default_factory=list)


class Missing(_Strict):
    """A part of the answer that could not be computed, and why."""

    kind: Literal["missing"] = "missing"
    feed: str | None = Field(description="FeedName value, 'warehouse:<table>', or None.")
    reason: MissingKind
    message: str
    provenance: Provenance | None = None


class SemanticAnswer(_Strict):
    """Top-level return value of every semantic tool."""

    semantic_version: str = SEMANTIC_VERSION
    tool: str
    asked_at: AwareDatetime
    scope: dict[str, Any] = Field(
        default_factory=dict, description="Echo of resolved inputs (place, borough, window...)."
    )
    summary: list[str] = Field(default_factory=list)
    sections: dict[str, Section | Missing]
    provenance: list[Provenance]
    counts: dict[str, int] = Field(
        default_factory=dict, description="Headline record counts, keyed like sections."
    )


# ---------------------------------------------------------------------------
# Helpers every producer uses (do not reimplement)
# ---------------------------------------------------------------------------


def provenance_from_envelope(
    env: Envelope[Any], *, source_url: str | None = None, record_count: int | None = None
) -> Provenance:
    """Provenance for a live feed envelope. `record_count` defaults to len(env.records)."""
    status: ProvenanceStatus = env.status
    err = None
    if env.error is not None:
        err = f"{env.error.kind.value}: {env.error.message}"
        if env.error.kind is ErrorKind.NOT_CONFIGURED:
            status = "not_configured"
        source_url = source_url or env.error.url
    return Provenance(
        feed=env.feed.value,
        status=status,
        source_url=source_url,
        fetched_at=env.fetched_at,
        stale_after=env.stale_after,
        upstream_generated_at=env.upstream_generated_at,
        record_count=len(env.records) if record_count is None else record_count,
        error=err,
    )


def provenance_from_health(h: FeedHealth) -> Provenance:
    status: ProvenanceStatus = h.status
    err = None
    if h.last_error is not None:
        err = f"{h.last_error.kind.value}: {h.last_error.message}"
        if h.last_error.kind is ErrorKind.NOT_CONFIGURED:
            status = "not_configured"
    if not h.configured:
        status = "not_configured"
    return Provenance(
        feed=h.feed.value,
        status=status,
        fetched_at=h.last_ok_at,
        record_count=h.record_count or 0,
        error=err,
    )


def provenance_from_table(
    table: str,
    *,
    rows: int,
    newest: datetime | None,
    oldest: datetime | None = None,
    error: str | None = None,
) -> Provenance:
    """Provenance for warehouse history. `fetched_at` is the newest stored row's time."""
    del oldest  # kept in the signature for callers that report a window in `data`
    return Provenance(
        feed=f"warehouse:{table}",
        status="error" if error else "fresh",
        fetched_at=newest,
        record_count=rows,
        error=error,
    )


def missing_from_envelope(env: Envelope[Any], *, message: str | None = None) -> Missing:
    """Missing for a feed whose envelope is an error."""
    assert env.error is not None, "missing_from_envelope needs an error envelope"
    return Missing(
        feed=env.feed.value,
        reason=env.error.kind.value,  # ErrorKind values are a subset of MissingKind
        message=message or env.error.message,
        provenance=provenance_from_envelope(env),
    )


def _missing_provenance(m: Missing) -> Provenance | None:
    """A Missing's own provenance, or one synthesized from its feed and reason."""
    if m.provenance is not None or m.feed is None:
        return m.provenance
    status: ProvenanceStatus = "not_configured" if m.reason == "not_configured" else "error"
    return Provenance(feed=m.feed, status=status, record_count=0, error=f"{m.reason}: {m.message}")


def build_answer(
    tool: str,
    sections: dict[str, Section | Missing],
    *,
    scope: dict[str, Any] | None = None,
    summary: list[str] | None = None,
    counts: dict[str, int] | None = None,
    asked_at: datetime | None = None,
) -> SemanticAnswer:
    """Assemble an answer; computes the de-duplicated provenance union."""
    seen: dict[tuple[str, str | None, str], Provenance] = {}
    for sec in sections.values():
        provs = sec.provenance if isinstance(sec, Section) else [_missing_provenance(sec)]
        for p in provs:
            if p is None:
                continue
            key = (p.feed, p.fetched_at.isoformat() if p.fetched_at else None, p.status)
            seen.setdefault(key, p)
    return SemanticAnswer(
        tool=tool,
        asked_at=asked_at or now_utc(),
        scope=scope or {},
        summary=summary or [],
        sections=sections,
        provenance=list(seen.values()),
        counts=counts or {},
    )


ALL_ERROR_KINDS: frozenset[str] = frozenset(k.value for k in ErrorKind)
