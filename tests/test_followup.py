"""Following up adopters that have not answered (Step 3, the "Follow up" button)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from forge.db.models import Asset, FollowUp, NeedOutcome
from forge.followup import FollowUpError, next_reply_due, record_follow_up, silences
from forge.seed import seed_demo
from forge.workflow import next_action
from forge.worklist import WorklistConfig, last_activity

TODAY = date.today()
CFG = WorklistConfig(no_reply_after_days=14, reply_window_days=10)


def _enzymatic(session):
    seed_demo(session, as_of=TODAY)
    return session.query(Asset).filter(Asset.title.like("Enzymatic%")).one()


def test_silent_adopter_is_flagged_and_becomes_the_next_action(session):
    asset = _enzymatic(session)
    sil = silences(session, asset.id, today=TODAY, cfg=CFG)
    assert [s.company_name for s in sil] == ["EcoMonomer Chemicals BV"]   # PackRight answered (denied)
    assert sil[0].due and sil[0].days >= 14 and sil[0].pending is None
    act = next_action(session, asset.id, today=TODAY)
    assert act.what.startswith("Follow up EcoMonomer Chemicals BV") and act.due is None


def test_follow_up_sets_the_next_date_and_counts_as_movement(session):
    asset = _enzymatic(session)
    eco = silences(session, asset.id, today=TODAY, cfg=CFG)[0].company_id
    before = last_activity(session)[asset.id]
    row = record_follow_up(session, asset, company_id=eco, channel="email", sent_by="fellow",
                           today=TODAY, cfg=CFG, note="resent the summary")
    assert row.reply_by == TODAY + timedelta(days=10)
    s = silences(session, asset.id, today=TODAY, cfg=CFG)[0]
    assert s.pending is not None and not s.due and s.follow_ups == 1 and s.days == 0
    assert next_reply_due(session, asset.id, today=TODAY, cfg=CFG) == row.reply_by
    act = next_action(session, asset.id, today=TODAY)
    assert act.due == row.reply_by and not act.overdue and "Wait for the reply" in act.what
    assert last_activity(session)[asset.id] > before          # no longer "stuck"
    # past the reply date it is due again, and the next action is overdue
    later = row.reply_by + timedelta(days=1)
    assert silences(session, asset.id, today=later, cfg=CFG)[0].due
    assert next_action(session, asset.id, today=later).overdue


def test_follow_up_refuses_bad_input(session):
    asset = _enzymatic(session)
    sil = silences(session, asset.id, today=TODAY, cfg=CFG)[0]
    from forge.db.models import NeedValidation

    packright = session.query(NeedValidation).filter_by(asset_id=asset.id, outcome=NeedOutcome.need_denied).one()
    with pytest.raises(FollowUpError):  # it already answered
        record_follow_up(session, asset, company_id=packright.company_id, channel="email", sent_by="x",
                         today=TODAY, cfg=CFG)
    with pytest.raises(FollowUpError):
        record_follow_up(session, asset, company_id=sil.company_id, channel="pigeon", sent_by="x",
                         today=TODAY, cfg=CFG)
    with pytest.raises(FollowUpError):
        record_follow_up(session, asset, company_id=sil.company_id, channel="email", sent_by="x",
                         today=TODAY, cfg=CFG, reply_by=TODAY)
    assert session.query(FollowUp).count() == 0


def test_a_newer_fit_record_answers_the_follow_up(session):
    from forge.fit import record_fit

    asset = _enzymatic(session)
    eco = silences(session, asset.id, today=TODAY, cfg=CFG)[0].company_id
    record_follow_up(session, asset, company_id=eco, channel="phone", sent_by="fellow", today=TODAY, cfg=CFG)
    record_fit(session, asset, company_id=eco, adopter_role="producer", outcome=NeedOutcome.need_denied,
               validated_by="fellow", interview_date=TODAY)
    assert silences(session, asset.id, today=TODAY, cfg=CFG) == []
    assert next_reply_due(session, asset.id, today=TODAY, cfg=CFG) is None
