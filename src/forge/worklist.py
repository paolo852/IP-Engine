"""The work queue behind "My work" and the portfolio's signals.

Every open thing someone must do — an asset's next step, a renewal decision, a
Workspace submission waiting for triage — becomes one ``WorkItem`` with the role
that acts, a due date and a deadline-risk level. Two signals are kept apart on
purpose (a red that means two things is a known trap of pipeline CRMs):

* **next-action state** — overdue / today / scheduled / unscheduled;
* **stuck** — days with no recorded movement on the asset, against a per-stage
  threshold (config/worklist.yaml). A flag only: nothing moves automatically.

A person may **snooze** an item until a date. It comes back on that date, or
earlier when the item itself changes (a new next action, a new due date), which
is detected with a fingerprint. Snoozing never changes the underlying record.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import ConfigError, _read_yaml
from .db.models import (
    Asset,
    AssetStage,
    FollowUp,
    InventorTrlCheck,
    NeedValidation,
    ScreeningCheck,
    Snooze,
    SprintGate,
    StageEvent,
    WsNeed,
)

# The roles that act in the flow (who does the next step). Governance roles map
# onto them for "My work"; admin sees every queue.
ACTOR_LABELS = {"tto": "TTO", "t2m": "T2M Unit", "committee": "Committee"}
QUEUE_FOR_ROLE = {"tto": ("tto",), "analyst": ("t2m",), "committee": ("committee",),
                  "admin": ("tto", "t2m", "committee")}
RISKS = ("overdue", "high", "medium", "low", "none")


@dataclass(frozen=True)
class WorklistConfig:
    high_days: int = 7
    medium_days: int = 30
    stale_days: dict = field(default_factory=dict)
    default_snooze_days: int = 7
    no_reply_after_days: int = 14
    reply_window_days: int = 10


def load_worklist_config(path: str = "config/worklist.yaml") -> WorklistConfig:
    data = _read_yaml(path)
    risk = data.get("risk_days") or {}
    try:
        cfg = WorklistConfig(
            high_days=int(risk.get("high", 7)),
            medium_days=int(risk.get("medium", 30)),
            stale_days={str(k): int(v) for k, v in (data.get("stale_days") or {}).items()},
            default_snooze_days=int(data.get("default_snooze_days", 7)),
            no_reply_after_days=int((data.get("follow_up") or {}).get("no_reply_after_days", 14)),
            reply_window_days=int((data.get("follow_up") or {}).get("reply_window_days", 10)),
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"worklist config values must be integers: {exc}") from exc
    if not 0 <= cfg.high_days <= cfg.medium_days:
        raise ConfigError("worklist risk_days: need 0 <= high <= medium")
    if cfg.no_reply_after_days < 1 or cfg.reply_window_days < 1:
        raise ConfigError("worklist follow_up: days must be at least 1")
    return cfg


def actor_of(who: str) -> str:
    """Map a next action's 'who' to the acting role."""
    w = (who or "").lower()
    if w.startswith("tto"):
        return "tto"
    if "committee" in w:
        return "committee"
    return "t2m"  # T2M Unit, Fellows, a named sprint lead or park owner


def risk_of(due: date | None, today: date, cfg: WorklistConfig) -> str:
    if due is None:
        return "none"
    days = (due - today).days
    if days < 0:
        return "overdue"
    if days <= cfg.high_days:
        return "high"
    if days <= cfg.medium_days:
        return "medium"
    return "low"


def action_state(due: date | None, today: date) -> str:
    """Pipedrive-style next-action state: overdue / today / scheduled / unscheduled."""
    if due is None:
        return "unscheduled"
    if due < today:
        return "overdue"
    if due == today:
        return "today"
    return "scheduled"


# -- movement / staleness ---------------------------------------------------
def _as_date(v) -> date | None:
    if v is None:
        return None
    return v.date() if isinstance(v, datetime) else v


def last_activity(session: Session) -> dict[uuid.UUID, date]:
    """The latest recorded movement per asset, across the flow's records."""
    sources = (
        (StageEvent.asset_id, StageEvent.at),
        (ScreeningCheck.asset_id, ScreeningCheck.checked_at),
        (NeedValidation.asset_id, NeedValidation.recorded_at),
        (InventorTrlCheck.asset_id, InventorTrlCheck.recorded_at),
        (AssetStage.asset_id, AssetStage.updated_at),
        (FollowUp.asset_id, FollowUp.sent_at),  # chasing a silent adopter is movement too
    )
    out: dict[uuid.UUID, date] = {}
    for col_id, col_at in sources:
        for aid, at in session.execute(select(col_id, func.max(col_at)).group_by(col_id)):
            d = _as_date(at)
            if d and (aid not in out or d > out[aid]):
                out[aid] = d
    from .db.models import Sprint

    rows = session.execute(
        select(Sprint.asset_id, func.max(SprintGate.decided_at)).join(Sprint, SprintGate.sprint_id == Sprint.id)
        .group_by(Sprint.asset_id))
    for aid, at in rows:
        d = _as_date(at)
        if d and (aid not in out or d > out[aid]):
            out[aid] = d
    return out


def stuck_days(stage: str, last: date | None, today: date, cfg: WorklistConfig) -> int | None:
    """Days without movement if past the stage's threshold, else None."""
    limit = cfg.stale_days.get(stage)
    if limit is None or last is None:
        return None
    days = (today - last).days
    return days if days >= limit else None


# -- the queue ----------------------------------------------------------------
@dataclass
class WorkItem:
    key: str
    kind: str  # stage | renewal | triage
    actor: str  # tto | t2m | committee
    title: str  # what to do
    subject: str  # which asset / need
    detail: str
    href: str
    due: date | None
    risk: str
    owner: str | None = None
    stage: str | None = None
    stuck: int | None = None
    blocked_by: list[str] = field(default_factory=list)

    @property
    def fingerprint(self) -> str:
        raw = f"{self.title}|{self.due}|{self.stage}"
        return hashlib.sha1(raw.encode()).hexdigest()[:16]

    @property
    def actor_label(self) -> str:
        return ACTOR_LABELS.get(self.actor, self.actor)

    def sort_key(self):
        return (RISKS.index(self.risk) if self.risk != "none" else (1 if self.stuck else 4),
                self.due or date.max, self.subject)


def work_items(session: Session, *, today: date, cfg: WorklistConfig, renewal_cfg=None) -> list[WorkItem]:
    from .renewal import load_renewal_config, renewals_due
    from .workflow import STAGE_LABELS, pipeline

    items: list[WorkItem] = []
    last = last_activity(session)
    owners = {r.asset_id: r.owner for r in session.execute(select(AssetStage)).scalars()}
    for stage, entries in pipeline(session, today=today).items():
        if stage in ("released", "excluded", "done"):
            continue
        for asset, act in entries:
            stuck = stuck_days(stage, last.get(asset.id), today, cfg)
            items.append(WorkItem(
                key=f"asset:{asset.id}", kind="stage", actor=actor_of(act.who), title=act.what,
                subject=asset.title or "(untitled)", detail=STAGE_LABELS[stage],
                href=f"/asset/{asset.id}", due=act.due, risk=risk_of(act.due, today, cfg),
                owner=owners.get(asset.id) or (act.who if actor_of(act.who) == "t2m"
                                                and act.who not in ("T2M Unit", "T2M Fellows") else None),
                stage=stage, stuck=stuck, blocked_by=list(act.blocked_by)))
    rcfg = renewal_cfg or load_renewal_config()
    for asset, due in renewals_due(session, today=today, cfg=rcfg):
        items.append(WorkItem(
            key=f"renewal:{asset.id}:{due.isoformat()}", kind="renewal", actor="tto",
            title="Decide the renewal", subject=asset.title or "(untitled)",
            detail=f"Renewal deadline {due.isoformat()}", href=f"/asset/{asset.id}#renewal",
            due=due, risk=risk_of(due, today, cfg)))
    drafts = session.execute(select(WsNeed).where(WsNeed.status == "draft")).scalars().all()
    if drafts:
        partner = sum(1 for n in drafts if n.source == "partner_channel")
        detail = f"{len(drafts)} waiting" + (f", {partner} from partners" if partner else "")
        items.append(WorkItem(
            key="triage:workspace", kind="triage", actor="t2m", title="Triage new Needs",
            subject="Matching Workspace", detail=detail, href="/workspace#triage", due=None, risk="none"))
    return items


@dataclass
class MyWork:
    mine: list[WorkItem]
    others: list[WorkItem]
    snoozed: list[tuple[WorkItem, date]]


def snoozes(session: Session, person: str, today: date) -> dict[str, Snooze]:
    rows = session.execute(select(Snooze).where(Snooze.person == person, Snooze.until > today)).scalars()
    return {s.item_key: s for s in rows}


def my_work(session: Session, *, person: str, actors: tuple[str, ...], today: date,
            cfg: WorklistConfig, renewal_cfg=None) -> MyWork:
    """Split the queue into the person's own items (their role's, or assigned to
    them by name) and everyone else's; snoozed items wait aside."""
    active = snoozes(session, person, today)
    mine, others, asleep = [], [], []
    for item in work_items(session, today=today, cfg=cfg, renewal_cfg=renewal_cfg):
        is_mine = item.actor in actors or (item.owner and item.owner == person)
        sn = active.get(item.key)
        if is_mine and sn is not None and sn.fingerprint == item.fingerprint:
            asleep.append((item, sn.until))
            continue
        (mine if is_mine else others).append(item)
    mine.sort(key=WorkItem.sort_key)
    others.sort(key=WorkItem.sort_key)
    asleep.sort(key=lambda x: x[1])
    return MyWork(mine, others, asleep)


def snooze(session: Session, item: WorkItem, *, person: str, until: date | None, today: date,
           cfg: WorklistConfig) -> Snooze:
    until = until or today + timedelta(days=cfg.default_snooze_days)
    if until <= today:
        raise ValueError("snooze until a date after today")
    for old in session.execute(select(Snooze).where(Snooze.item_key == item.key,
                                                    Snooze.person == person)).scalars():
        session.delete(old)
    row = Snooze(item_key=item.key, person=person, until=until, fingerprint=item.fingerprint,
                 created_at=datetime.now(timezone.utc))
    session.add(row)
    session.commit()
    return row


def unsnooze(session: Session, *, key: str, person: str) -> None:
    for old in session.execute(select(Snooze).where(Snooze.item_key == key, Snooze.person == person)).scalars():
        session.delete(old)
    session.commit()


def asset_signals(session: Session, *, today: date, cfg: WorklistConfig) -> dict[uuid.UUID, dict]:
    """Per-asset portfolio signals: next-action state and stuck days."""
    from .workflow import pipeline

    last = last_activity(session)
    out = {}
    for stage, entries in pipeline(session, today=today).items():
        for asset, act in entries:
            out[asset.id] = {
                "stage": stage, "action": act, "state": action_state(act.due, today),
                "risk": risk_of(act.due, today, cfg),
                "stuck": stuck_days(stage, last.get(asset.id), today, cfg),
                "last": last.get(asset.id),
            }
    return out


__all__ = [
    "ACTOR_LABELS", "QUEUE_FOR_ROLE", "WorkItem", "WorklistConfig", "Asset", "action_state",
    "actor_of", "asset_signals", "last_activity", "load_worklist_config", "my_work", "risk_of",
    "snooze", "stuck_days", "unsnooze", "work_items",
]
