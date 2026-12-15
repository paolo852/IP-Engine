"""The Matching Workspace (Excellence §1.2.2): Need / Capability / Match.

"The shared space where the researcher, the TTO and the venture builder discuss
and decide around a market need, on three linked records: a Need (a problem
brought by a company, collected by direct contact or interview), a Capability (a
competence, line of research, disclosure or result) and a Match (the link between
the two, where the conversation and every decision are recorded). It works in both
directions": technology push (a Capability receives suggested Needs) and market
pull (a Need is matched against the university's capabilities).

Rules carried over from the method:
  * AI-prepared drafts (from calls, roadmaps or company patents) become Needs only
    after a person validates them — a draft is never matched (rule 4);
  * every Match moves through explicit states, each change logged with who and
    why; the states produce evaluation data as a by-product;
  * a validated Need still without a solution stays open as a brief for research
    groups; parking stays reversible through the watch list;
  * pre-disclosure capabilities are confidential: visible to their owner and to
    roles allowed to see confidential material; disclosures stay out of the
    development store unless synthetic (rule 6).
Suggestions are deterministic and explainable: shared market terms, shown.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .db.models import Asset, AssetType, ParkRecord, WsCapability, WsMatch, WsMatchEvent, WsNeed
from .governance import DataProtectionError, Principal, permissions_for
from .matching.need_hypothesis import _tokens

NEED_SOURCES = {
    "interview": "Direct contact / interview",
    "partner_channel": "Partner company (dedicated channel)",
    "een_request": "EEN technology request (Enterprise Europe Network profile)",
    "ai_draft": "AI-prepared draft (needs a person's validation)",
}
CAPABILITY_KINDS = {
    "competence": "Competence",
    "research_line": "Line of research",
    "disclosure": "Invention disclosure (confidential)",
    "result": "Result",
    "thesis": "Doctoral result / thesis",
    "project": "Project",
}
MATCH_STATES = ("proposed", "in_dialogue", "direction_decided", "in_development", "converted", "archived")
STATE_LABELS = {
    "proposed": "Proposed",
    "in_dialogue": "In dialogue",
    "direction_decided": "Direction decided",
    "in_development": "In development",
    "converted": "Converted",
    "archived": "Archived",
}
TRANSITIONS = {
    "proposed": ("in_dialogue", "archived"),
    "in_dialogue": ("direction_decided", "archived"),
    "direction_decided": ("in_development", "converted", "archived"),
    "in_development": ("converted", "archived"),
    "archived": ("proposed",),
    "converted": (),
}
# Moves that must say what was decided / why.
NEEDS_TEXT = {
    "direction_decided": "the direction decided",
    "converted": "what it converted into",
    "archived": "the reason for archiving",
    "proposed": "why it is reopened",
}
_SOLVED = ("direction_decided", "in_development", "converted")


class WorkspaceError(ValueError):
    """A Workspace action was refused (the message says why)."""


def _terms(*texts) -> list[str]:
    out: set[str] = set()
    for t in texts:
        if isinstance(t, (list, tuple)):
            for x in t:
                out |= _tokens(x)
        else:
            out |= _tokens(t)
    return sorted(out)


# -- Needs ------------------------------------------------------------------
def create_need(session: Session, *, title: str, problem: str, source: str, entered_by: str,
                company_id: uuid.UUID | None = None, company_name: str | None = None,
                sector: str | None = None, source_ref: str | None = None) -> WsNeed:
    if source not in NEED_SOURCES:
        raise WorkspaceError(f"source must be one of {list(NEED_SOURCES)}")
    if not (title or "").strip() or not (problem or "").strip():
        raise WorkspaceError("a Need needs a title and the problem in the company's words")
    if source == "een_request" and not (source_ref or "").strip():
        # The EEN profile reference is the evidence: the request is the company's own
        # published words, so a person entering it from the profile validates it.
        raise WorkspaceError("an EEN request needs its profile reference (e.g. TRDE20240312001)")
    # AI drafts and partner submissions wait in triage until a person accepts them;
    # a Need collected by direct contact/interview is entered by that person.
    draft = source in ("ai_draft", "partner_channel")
    need = WsNeed(
        title=title.strip(), problem=problem.strip(), source=source,
        source_ref=(source_ref or "").strip() or None,
        company_id=company_id, company_name=(company_name or "").strip() or None,
        sector=(sector or "").strip() or None, status="draft" if draft else "validated",
        terms=_terms(title, problem, sector), entered_by=entered_by,
        validated_by=None if draft else entered_by,
        validated_at=None if draft else datetime.now(timezone.utc),
    )
    session.add(need)
    session.commit()
    return need


def validate_need(session: Session, need: WsNeed, *, by: str) -> WsNeed:
    """A person accepts a triaged submission (AI draft or partner) as a Need."""
    if need.status != "draft":
        raise WorkspaceError("only a draft needs validating")
    need.status = "validated"
    need.validated_by = by
    need.validated_at = datetime.now(timezone.utc)
    session.commit()
    return need


def dismiss_need(session: Session, need: WsNeed, *, by: str, reason: str) -> WsNeed:
    """Triage: a person declines a submission, with the reason (kept, not deleted)."""
    if need.status != "draft":
        raise WorkspaceError("only a submission waiting in triage can be dismissed")
    if not (reason or "").strip():
        raise WorkspaceError("say why it is dismissed")
    need.status = "dismissed"
    need.dismissed_reason = reason.strip()
    need.validated_by = by
    need.validated_at = datetime.now(timezone.utc)
    session.commit()
    return need


def draft_needs_from_roadmaps(session: Session, *, corpus_path: str = "data/s3_corpus.jsonl",
                              by: str = "engine") -> int:
    """AI-prepared Need drafts from the roadmap/regulation corpus. They stay drafts
    — never matched — until a person validates them. Idempotent."""
    import json

    existing = {n.source_ref for n in session.execute(select(WsNeed).where(WsNeed.source == "ai_draft")).scalars()}
    created = 0
    with open(corpus_path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            doc = json.loads(line)
            ref = f"s3:{doc['id']}"
            if ref in existing:
                continue
            first = (doc.get("text") or "").split(". ")[0].strip()
            create_need(session, title=f"Implied by {doc.get('doc_type', 'document')}: {doc['title']}",
                        problem=first or doc["title"], source="ai_draft", entered_by=by, source_ref=ref)
            created += 1
    return created


# -- Capabilities --------------------------------------------------------------
def create_capability(session: Session, *, title: str, description: str, kind: str, opened_by: str,
                      asset_id: uuid.UUID | None = None, group_name: str | None = None,
                      owner: str | None = None, synthetic: bool = False, extra_terms=(),
                      gov=None) -> WsCapability:
    if kind not in CAPABILITY_KINDS:
        raise WorkspaceError(f"kind must be one of {list(CAPABILITY_KINDS)}")
    if not (title or "").strip():
        raise WorkspaceError("a Capability needs a title")
    confidential = kind == "disclosure"
    if confidential and gov is not None and gov.mode == "development" and not synthetic:
        raise DataProtectionError(
            "invention disclosures are confidential: only synthetic ones may be stored in development (rule 6)"
        )
    cap = WsCapability(
        title=title.strip(), description=(description or "").strip() or title.strip(), kind=kind,
        asset_id=asset_id, group_name=(group_name or "").strip() or None, owner=(owner or "").strip() or None,
        confidential=confidential, synthetic=bool(synthetic),
        terms=_terms(title, description, list(extra_terms)), opened_by=opened_by,
    )
    session.add(cap)
    session.commit()
    return cap


_KIND_FOR_ASSET = {
    AssetType.disclosure: "disclosure",
    AssetType.thesis: "thesis",
    AssetType.project_result: "result",
}


def capability_from_asset(session: Session, asset: Asset, *, opened_by: str, gov=None) -> WsCapability:
    """Technology push: open an Engine-triaged asset as a Capability, carrying its
    candidate applications as market terms. Re-uses an existing link."""
    from .repository import get_profile

    existing = session.execute(select(WsCapability).where(WsCapability.asset_id == asset.id)).scalars().first()
    if existing is not None:
        return existing
    profile = get_profile(session, asset.id)
    extra: list[str] = []
    for app in (getattr(profile, "candidate_applications", None) or []) if profile else []:
        extra += [app.get("application") or "", app.get("end_customer") or "", app.get("use_case") or ""]
        extra += list(app.get("industry_terms") or [])
    synthetic = any(p.source.licence.value == "synthetic" for p in asset.provenance)
    return create_capability(
        session, title=asset.title or "(untitled asset)", description=asset.abstract or asset.title or "",
        kind=_KIND_FOR_ASSET.get(asset.asset_type, "result"), opened_by=opened_by, asset_id=asset.id,
        owner=(asset.inventors or [None])[0], synthetic=synthetic, extra_terms=extra, gov=gov,
    )


def can_see(principal: Principal, gov, cap: WsCapability) -> bool:
    """Confidential (pre-disclosure) capabilities: owner or view_confidential only."""
    if not cap.confidential:
        return True
    if cap.opened_by == principal.name:
        return True
    try:
        return "view_confidential" in permissions_for(principal.role, gov)
    except Exception:  # noqa: BLE001 - unknown role sees nothing confidential
        return False


# -- suggestions (both directions) -----------------------------------------
@dataclass
class Suggestion:
    item: object
    shared: list[str] = field(default_factory=list)


def _matched_pairs(session: Session) -> set[tuple[uuid.UUID, uuid.UUID]]:
    return {(m.need_id, m.capability_id) for m in session.execute(select(WsMatch)).scalars()}


def suggest_needs(session: Session, cap: WsCapability, *, limit: int = 5) -> list[Suggestion]:
    """Technology push: validated Needs that share market terms with a Capability."""
    pairs = _matched_pairs(session)
    out = []
    for need in session.execute(select(WsNeed).where(WsNeed.status == "validated")).scalars():
        if (need.id, cap.id) in pairs:
            continue
        shared = sorted(set(need.terms) & set(cap.terms))
        if shared:
            out.append(Suggestion(need, shared))
    return sorted(out, key=lambda s: (-len(s.shared), s.item.title))[:limit]


def suggest_capabilities(session: Session, need: WsNeed, *, limit: int = 5) -> list[Suggestion]:
    """Market pull: the university's capabilities that share terms with a Need."""
    pairs = _matched_pairs(session)
    out = []
    for cap in session.execute(select(WsCapability)).scalars():
        if (need.id, cap.id) in pairs:
            continue
        shared = sorted(set(need.terms) & set(cap.terms))
        if shared:
            out.append(Suggestion(cap, shared))
    return sorted(out, key=lambda s: (-len(s.shared), s.item.title))[:limit]


# -- Matches ----------------------------------------------------------------
def propose_match(session: Session, need: WsNeed, cap: WsCapability, *, proposed_by: str,
                  note: str | None = None) -> WsMatch:
    if need.status != "validated":
        raise WorkspaceError("a draft is not a Need yet — validate it before matching")
    exists = session.execute(
        select(WsMatch).where(WsMatch.need_id == need.id, WsMatch.capability_id == cap.id)
    ).scalars().first()
    if exists is not None:
        raise WorkspaceError("this Need and Capability are already matched")
    match = WsMatch(need=need, capability=cap, state="proposed", proposed_by=proposed_by,
                    shared_terms=sorted(set(need.terms) & set(cap.terms)))
    match.events.append(WsMatchEvent(kind="state", from_state=None, to_state="proposed",
                                     text=note, actor=proposed_by))
    session.add(match)
    session.commit()
    return match


def move_match(session: Session, match: WsMatch, to: str, *, actor: str, text: str | None = None) -> WsMatch:
    if to not in TRANSITIONS.get(match.state, ()):
        raise WorkspaceError(f"a match cannot go from {STATE_LABELS[match.state].lower()} "
                             f"to {STATE_LABELS.get(to, to).lower()}")
    if to in NEEDS_TEXT and not (text and text.strip()):
        raise WorkspaceError(f"say {NEEDS_TEXT[to]}")
    if to == "direction_decided":
        match.direction = text.strip()
    if to == "archived":
        match.archive_reason = text.strip()
    match.events.append(WsMatchEvent(kind="state", from_state=match.state, to_state=to,
                                     text=(text or "").strip() or None, actor=actor))
    match.state = to
    session.commit()
    return match


def add_note(session: Session, match: WsMatch, *, actor: str, text: str) -> WsMatch:
    if not (text or "").strip():
        raise WorkspaceError("an empty note records nothing")
    match.events.append(WsMatchEvent(kind="note", text=text.strip(), actor=actor))
    session.commit()
    return match


def get_match(session: Session, match_id: uuid.UUID) -> WsMatch | None:
    return session.execute(
        select(WsMatch).where(WsMatch.id == match_id)
        .options(selectinload(WsMatch.events), selectinload(WsMatch.need), selectinload(WsMatch.capability))
    ).scalar_one_or_none()


# -- registers + evaluation data ---------------------------------------------
@dataclass
class Registers:
    open_briefs: list[WsNeed]  # validated Needs still without a solution
    watch_list: list[ParkRecord]  # parked assets with their reawakening conditions


def registers(session: Session) -> Registers:
    solved = {m.need_id for m in session.execute(select(WsMatch).where(WsMatch.state.in_(_SOLVED))).scalars()}
    briefs = [n for n in session.execute(
        select(WsNeed).where(WsNeed.status == "validated").order_by(WsNeed.created_at)).scalars()
        if n.id not in solved]
    watch = list(session.execute(
        select(ParkRecord).where(ParkRecord.kind == "watch", ParkRecord.closed_at.is_(None))
        .order_by(ParkRecord.review_date)).scalars())
    return Registers(briefs, watch)


def evaluation(session: Session) -> dict:
    """By-product evaluation data: matches per state and how far they got."""
    matches = list(session.execute(select(WsMatch).options(selectinload(WsMatch.events))).scalars())
    states = Counter(m.state for m in matches)
    return {
        "by_state": {s: states.get(s, 0) for s in MATCH_STATES},
        "total": len(matches),
        "converted": states.get("converted", 0),
        # matches that ever reached a real conversation (from their state history)
        "reached_dialogue": sum(1 for m in matches if any(e.to_state == "in_dialogue" for e in m.events)),
    }
