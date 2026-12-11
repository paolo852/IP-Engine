"""Layer 2 of the Relationship Graph — "I know this company" (brief §6).

A researcher (or the T2M Unit / TTO) reports a company they know, for an asset
that is actually entering matching. That records:

* the company (entity-resolved: registry id first, then normalised name);
* a **tacit tie** (source_layer 2) signed by the reporter, pointing at the asset,
  with how they know the firm — shown as "to verify" until TTO or T2M confirm it;
* a **weak need hypothesis** on the chosen track (has the problem / could make or
  license it), so the firm appears in the asset's adopter lists. It is a lead to
  test in an interview, never a need (rule 4).

Company level only: names of people, emails and phone numbers are refused — a
contact goes only to the restricted contact register (GDPR, brief §7).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import ConfigError, _read_yaml
from ..db.models import Asset, NeedHypothesis, Relationship, RelationshipType, Strength, Track
from .repository import add_relationship, resolve_company

TIP_MODEL = "researcher-tip"
TRACK_WORDS = {
    "customer": "has the problem this asset solves",
    "producer": "could make, sell or license it",
}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?:\+|00)?\d[\d\s./-]{7,}\d")


class TieError(ValueError):
    """The tip cannot be recorded as given (the message says what to change)."""


@dataclass(frozen=True)
class TacitConfig:
    open_in_stages: tuple[str, ...]
    default_strength: str
    max_note_chars: int


def load_tacit_config(path: str = "config/tacit.yaml") -> TacitConfig:
    data = _read_yaml(path)
    try:
        cfg = TacitConfig(
            open_in_stages=tuple(data["open_in_stages"]),
            default_strength=str(data.get("default_strength", "weak")),
            max_note_chars=int(data.get("max_note_chars", 500)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"tacit config is malformed: {exc}") from exc
    if cfg.default_strength not in Strength.__members__:
        raise ConfigError("tacit config: default_strength must be weak, medium or strong")
    if cfg.max_note_chars < 20:
        raise ConfigError("tacit config: max_note_chars is too small")
    return cfg


def is_open(stage: str, cfg: TacitConfig) -> bool:
    """The form is offered only for assets entering matching."""
    return stage in cfg.open_in_stages


def _no_personal_data(*texts: str | None) -> None:
    for t in texts:
        if t and _EMAIL.search(t):
            raise TieError("remove the email address: contacts go only to the restricted contact register")
        if t and any(sum(ch.isdigit() for ch in m.group()) >= 9 for m in _PHONE.finditer(t)):
            raise TieError("remove the phone number: contacts go only to the restricted contact register")


def report_tie(
    session: Session,
    asset: Asset,
    *,
    stage: str,
    company: str,
    track: str,
    how_known: str,
    by: str,
    cfg: TacitConfig,
    type: str = "other",
    topic: str | None = None,
    since: str | None = None,
    strength: str | None = None,
    country: str | None = None,
    sector: str | None = None,
    registry_id: str | None = None,
) -> tuple[Relationship, NeedHypothesis | None]:
    """Record a researcher's tip. Returns (the tie, the new hypothesis or None if
    the firm was already on that list). Commits."""
    if not is_open(stage, cfg):
        raise TieError("tips are collected only for assets entering matching "
                       f"({', '.join(s.replace('_', ' ') for s in cfg.open_in_stages)})")
    company = (company or "").strip()
    how_known = (how_known or "").strip()
    topic = (topic or "").strip() or None
    if len(company) < 2:
        raise TieError("name the company")
    if track not in TRACK_WORDS:
        raise TieError("say whether the company has the problem or could make or license it")
    if not how_known:
        raise TieError("say how you know the company (e.g. 'joint project 2021', 'their R&D visited our lab')")
    if len(how_known) > cfg.max_note_chars:
        raise TieError(f"keep 'how you know them' under {cfg.max_note_chars} characters")
    if type not in RelationshipType.__members__:
        raise TieError(f"unknown kind of tie {type!r}")
    strength = strength or cfg.default_strength
    if strength not in Strength.__members__:
        raise TieError("strength must be weak, medium or strong")
    if since and not re.fullmatch(r"(19|20)\d\d(-\d\d(-\d\d)?)?", since.strip()):
        raise TieError("'since' must be a year such as 2021")
    country = (country or "").strip().upper() or None
    if country and not re.fullmatch(r"[A-Z]{2}", country):
        raise TieError("country: use a two-letter code such as IT or DE")
    _no_personal_data(company, how_known, topic, sector)

    try:
        firm, _ = resolve_company(session, name=company, registry_id=(registry_id or "").strip() or None,
                                  sector=(sector or "").strip() or None, country=country)
        rel, created = add_relationship(
            session, firm, type=RelationshipType(type), source_layer=2, topic=topic,
            start_date=since.strip() if since else None, strength=Strength(strength),
            source_ref=f"tacit:asset:{asset.id}:{by}")
        if created:
            rel.asset_id, rel.reported_by, rel.how_known = asset.id, by, how_known
        hyp = session.execute(select(NeedHypothesis).where(
            NeedHypothesis.asset_id == asset.id, NeedHypothesis.company_id == firm.id,
            NeedHypothesis.track == Track(track))).scalars().first()
        new_hyp = None
        if hyp is None:
            new_hyp = NeedHypothesis(
                asset=asset, company_id=firm.id, track=Track(track), strength=Strength.weak,
                hypothesised_need=(f"{firm.name} {TRACK_WORDS[track]} — a lead from {by}, "
                                   "to test in an interview"),
                evidence=[{"kind": "graph_tie", "ref": f"relationship:{rel.id} (layer 2, tacit)",
                           "detail": f"reported by {by}: {how_known}"}],
                rationale="Researcher's tip (Layer 2). A hypothesis until the company confirms the need.",
                model=TIP_MODEL)
            session.add(new_hyp)
        session.commit()
    except Exception:
        session.rollback()
        raise
    return rel, new_hyp


def verify_tie(session: Session, rel: Relationship, *, by: str) -> Relationship:
    """TTO / T2M confirm a tacit tie (the 'to verify' flag goes away). Not self-verification."""
    if rel.source_layer != 2:
        raise TieError("only researcher-reported ties need verifying")
    if rel.verified_at is not None:
        raise TieError(f"already verified by {rel.verified_by}")
    if rel.reported_by and rel.reported_by == by:
        raise TieError("someone other than the reporter must verify the tie")
    rel.verified_by, rel.verified_at = by, datetime.now(timezone.utc)
    session.commit()
    return rel


def tips_for(session: Session, asset_id) -> list[Relationship]:
    """The Layer-2 ties reported for this asset, newest first."""
    return list(session.execute(select(Relationship).where(Relationship.asset_id == asset_id)
                                .order_by(Relationship.created_at.desc())).scalars())
