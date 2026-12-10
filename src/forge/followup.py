"""Following up adopters that have not answered (Step 3).

An interview request that gets no reply is the commonest way a validation stalls.
The T2M Unit records each follow-up (channel, optional note, the date a reply is
expected); the asset's next action then carries that date, so the queue shows it
as scheduled — or overdue once the date passes. A follow-up is answered as soon
as a newer fit record for that company exists. Company-level only: who was
contacted stays in the restricted contact register (GDPR), never here.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import Asset, FollowUp, NeedOutcome, NeedValidation

CHANNELS = {"email": "Email", "phone": "Phone call", "meeting": "Meeting / event", "other": "Other"}


class FollowUpError(ValueError):
    pass


@dataclass
class Silence:
    """An adopter on record with no answer yet."""

    company_id: uuid.UUID
    company_name: str
    last_contact: date | None  # interview request or latest follow-up
    days: int | None
    follow_ups: int
    pending: FollowUp | None  # the latest unanswered follow-up, if any
    due: bool  # silent past the threshold and nothing pending: follow up now


def _when(v: NeedValidation) -> date | None:
    return v.interview_date or (v.recorded_at.date() if v.recorded_at else None)


def follow_ups(session: Session, asset_id: uuid.UUID) -> list[FollowUp]:
    return list(session.execute(select(FollowUp).where(FollowUp.asset_id == asset_id)
                                .order_by(FollowUp.sent_at)).scalars())


def silences(session: Session, asset_id: uuid.UUID, *, today: date, cfg) -> list[Silence]:
    """Adopters whose latest fit record says 'no response', with the chase so far."""
    from .fit import latest_fits

    fits = latest_fits(session, asset_id)
    answered = {v.company_id for v in fits if v.outcome is not NeedOutcome.no_response}
    by_company: dict[uuid.UUID, list[FollowUp]] = {}
    for f in follow_ups(session, asset_id):
        by_company.setdefault(f.company_id, []).append(f)
    out, seen = [], set()
    for v in fits:
        if v.outcome is not NeedOutcome.no_response or v.company_id in answered or v.company_id in seen:
            continue
        seen.add(v.company_id)
        after = [f for f in by_company.get(v.company_id, [])
                 if v.recorded_at is None or f.sent_at >= v.recorded_at]
        last = max([d for d in [_when(v)] + [f.sent_at.date() for f in after] if d], default=None)
        days = (today - last).days if last else None
        pending = after[-1] if after else None
        due = pending is None and days is not None and days >= cfg.no_reply_after_days
        if pending is not None and pending.reply_by < today:
            due = True  # the reply date passed: chase again or move on
        out.append(Silence(v.company_id, v.company.name if v.company else "company", last, days,
                           len(after), pending, due))
    return out


def next_reply_due(session: Session, asset_id: uuid.UUID, *, today: date, cfg) -> date | None:
    """The earliest reply date among pending follow-ups (the asset's next date)."""
    dates = [s.pending.reply_by for s in silences(session, asset_id, today=today, cfg=cfg) if s.pending]
    return min(dates) if dates else None


def record_follow_up(session: Session, asset: Asset, *, company_id: uuid.UUID, channel: str, sent_by: str,
                     today: date, cfg, reply_by: date | None = None, note: str | None = None) -> FollowUp:
    if channel not in CHANNELS:
        raise FollowUpError(f"channel must be one of {list(CHANNELS)}")
    silent = {s.company_id for s in silences(session, asset.id, today=today, cfg=cfg)}
    if company_id not in silent:
        raise FollowUpError("follow up only an adopter on record that has not answered yet")
    reply_by = reply_by or today + timedelta(days=cfg.reply_window_days)
    if reply_by <= today:
        raise FollowUpError("the reply date must be after today")
    row = FollowUp(asset_id=asset.id, company_id=company_id, channel=channel,
                   note=(note or "").strip() or None, reply_by=reply_by, sent_by=sent_by,
                   sent_at=datetime.now(timezone.utc))
    session.add(row)
    session.commit()
    return row
