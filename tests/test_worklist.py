"""The "My work" queue: deadline risk, next-action state, stuck flags, snooze."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from forge.config import ConfigError
from forge.seed import seed_demo
from forge.worklist import (
    QUEUE_FOR_ROLE,
    WorklistConfig,
    action_state,
    actor_of,
    asset_signals,
    load_worklist_config,
    my_work,
    risk_of,
    snooze,
    stuck_days,
    unsnooze,
    work_items,
)

TODAY = date(2026, 12, 10)
CFG = WorklistConfig(high_days=7, medium_days=30, stale_days={"validate": 30, "decide": 21},
                     default_snooze_days=7)


def test_config_loads_and_rejects_bad_values(tmp_path):
    cfg = load_worklist_config("config/worklist.yaml")
    assert cfg.high_days <= cfg.medium_days and cfg.stale_days["decide"] > 0
    bad = tmp_path / "w.yaml"
    bad.write_text("risk_days: {high: 40, medium: 10}\n")
    with pytest.raises(ConfigError):
        load_worklist_config(bad)
    bad.write_text("risk_days: {high: soon}\n")
    with pytest.raises(ConfigError):
        load_worklist_config(bad)


def test_risk_and_state_are_separate_signals():
    assert risk_of(None, TODAY, CFG) == "none"
    assert risk_of(TODAY - timedelta(days=1), TODAY, CFG) == "overdue"
    assert risk_of(TODAY + timedelta(days=7), TODAY, CFG) == "high"
    assert risk_of(TODAY + timedelta(days=30), TODAY, CFG) == "medium"
    assert risk_of(TODAY + timedelta(days=31), TODAY, CFG) == "low"
    assert action_state(None, TODAY) == "unscheduled"
    assert action_state(TODAY, TODAY) == "today"
    assert action_state(TODAY - timedelta(days=1), TODAY) == "overdue"
    assert action_state(TODAY + timedelta(days=3), TODAY) == "scheduled"


def test_stuck_only_past_the_stage_threshold():
    assert stuck_days("decide", TODAY - timedelta(days=20), TODAY, CFG) is None
    assert stuck_days("decide", TODAY - timedelta(days=21), TODAY, CFG) == 21
    assert stuck_days("screen", TODAY - timedelta(days=400), TODAY, CFG) is None  # no threshold set
    assert stuck_days("validate", None, TODAY, CFG) is None  # no recorded movement: not a guess


def test_actor_mapping():
    assert actor_of("TTO") == "tto"
    assert actor_of("Deal-flow committee") == "committee"
    assert actor_of("T2M Fellows") == "t2m"
    assert actor_of("M. Rossi") == "t2m"  # a named lead belongs to the T2M side
    assert QUEUE_FOR_ROLE["admin"] == ("tto", "t2m", "committee")


def test_queue_covers_steps_renewals_and_triage(session):
    seed_demo(session, as_of=TODAY)
    items = work_items(session, today=TODAY, cfg=CFG)
    kinds = {i.kind for i in items}
    assert kinds == {"stage", "renewal", "triage"}
    renewals = [i for i in items if i.kind == "renewal"]
    assert all(i.actor == "tto" and i.due for i in renewals)
    assert len({i.key for i in items}) == len(items)  # keys are unique
    # released/excluded assets never appear
    assert all(i.stage not in ("released", "excluded", "done") for i in items if i.kind == "stage")


def test_my_work_splits_by_role_and_sorts_by_risk(session):
    seed_demo(session, as_of=TODAY)
    work = my_work(session, person="ana", actors=QUEUE_FOR_ROLE["tto"], today=TODAY, cfg=CFG)
    assert work.mine and all(i.actor == "tto" or i.owner == "ana" for i in work.mine)
    assert all(i.actor != "tto" for i in work.others)
    order = [i.sort_key() for i in work.mine]
    assert order == sorted(order)
    everyone = my_work(session, person="root", actors=QUEUE_FOR_ROLE["admin"], today=TODAY, cfg=CFG)
    assert not everyone.others


def test_snooze_hides_until_date_or_until_the_item_changes(session):
    seed_demo(session, as_of=TODAY)
    work = my_work(session, person="ana", actors=("tto",), today=TODAY, cfg=CFG)
    item = work.mine[0]
    with pytest.raises(ValueError):
        snooze(session, item, person="ana", until=TODAY, today=TODAY, cfg=CFG)
    snooze(session, item, person="ana", until=None, today=TODAY, cfg=CFG)  # default +7 days
    after = my_work(session, person="ana", actors=("tto",), today=TODAY, cfg=CFG)
    assert item.key not in {i.key for i in after.mine}
    assert [(i.key, d) for i, d in after.snoozed] == [(item.key, TODAY + timedelta(days=7))]
    # someone else's view is unaffected
    other = my_work(session, person="bea", actors=("tto",), today=TODAY, cfg=CFG)
    assert item.key in {i.key for i in other.mine}
    # it comes back on the date
    back = my_work(session, person="ana", actors=("tto",), today=TODAY + timedelta(days=7), cfg=CFG)
    assert item.key in {i.key for i in back.mine}
    # it comes back early when the item itself changes (fingerprint differs)
    from forge.db.models import Snooze

    row = session.query(Snooze).filter_by(item_key=item.key, person="ana").one()
    row.fingerprint = "something-else"
    session.commit()
    changed = my_work(session, person="ana", actors=("tto",), today=TODAY, cfg=CFG)
    assert item.key in {i.key for i in changed.mine}
    # snoozing again replaces; unsnooze removes
    snooze(session, item, person="ana", until=TODAY + timedelta(days=3), today=TODAY, cfg=CFG)
    assert session.query(Snooze).filter_by(item_key=item.key, person="ana").count() == 1
    unsnooze(session, key=item.key, person="ana")
    assert session.query(Snooze).count() == 0


def test_asset_signals_flag_stuck_assets_from_recorded_movement(session):
    seed_demo(session, as_of=TODAY)
    signals = asset_signals(session, today=TODAY, cfg=CFG)
    assert signals
    for s in signals.values():
        assert s["state"] in ("overdue", "today", "scheduled", "unscheduled")
    # far in the future, anything in a thresholded stage with movement on record is stuck
    later = asset_signals(session, today=TODAY + timedelta(days=400), cfg=CFG)
    flagged = [s for s in later.values() if s["stage"] in CFG.stale_days and s["last"]]
    assert flagged and all(s["stuck"] for s in flagged)


def test_demo_has_one_stuck_asset(session):
    seed_demo(session, as_of=TODAY)
    signals = asset_signals(session, today=date.today(), cfg=load_worklist_config("config/worklist.yaml"))
    from forge.db.models import Asset

    stuck = sorted(session.get(Asset, aid).title.split()[0] for aid, s in signals.items() if s["stuck"])
    assert stuck == ["Enzymatic"]
