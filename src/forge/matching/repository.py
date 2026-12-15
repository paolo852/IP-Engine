"""Persistence for need-matching outputs (T11)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..db.models import Asset, NeedHypothesis
from .need_hypothesis import NeedHypothesisDraft


def save_need_hypotheses(
    session: Session, asset: Asset, drafts: list[NeedHypothesisDraft]
) -> list[NeedHypothesis]:
    """Replace an asset's need hypotheses with ``drafts`` (idempotent re-generation).

    A researcher's tip (Layer 2, "I know this company") is a person's input, not a
    generated row: it survives re-generation unless a draft now covers the same
    company and track (the generated one, which reads the same tie, replaces it).
    """
    from ..graph.tacit import TIP_MODEL
    from .discovery import DISCOVERY_MODEL

    drafted = {(d.company_id, d.track) for d in drafts}
    for old in session.execute(select(NeedHypothesis).where(NeedHypothesis.asset_id == asset.id)).scalars():
        if old.model not in (TIP_MODEL, DISCOVERY_MODEL) or (old.company_id, old.track) in drafted:
            session.delete(old)
    session.flush()
    rows: list[NeedHypothesis] = []
    for d in drafts:
        row = NeedHypothesis(
            asset=asset,
            company_id=d.company_id,
            hypothesised_need=d.hypothesised_need,
            track=d.track,
            strength=d.strength,
            evidence=d.evidence,
            rationale=d.rationale,
            model=d.model,
        )
        session.add(row)
        rows.append(row)
    session.commit()
    return rows


def get_need_hypotheses(session: Session, asset_id: uuid.UUID) -> list[NeedHypothesis]:
    """An asset's need hypotheses, strongest first, with the company loaded."""
    stmt = (
        select(NeedHypothesis)
        .where(NeedHypothesis.asset_id == asset_id)
        .options(selectinload(NeedHypothesis.company))
        .order_by(NeedHypothesis.track, NeedHypothesis.created_at)
    )
    return list(session.execute(stmt).scalars())
