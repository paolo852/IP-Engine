"""Offline demo seeding: grounded profiles, persisted scores, idempotency."""

from __future__ import annotations

from datetime import date

from forge.enrichment.profiling import build_profile
from forge.repository import get_profile, get_score
from forge.seed import (
    OfflineProfilingProvider,
    seed_demo,
    synthetic_demo_bundles,
)

AS_OF = date(2026, 6, 18)


def test_offline_provider_grounds_every_statement():
    # The offline provider must satisfy the same grounding contract as the LLM:
    # each quote is a verbatim span of the asset's own text.
    provider = OfflineProfilingProvider()
    for bundle in synthetic_demo_bundles():
        profile = build_profile(bundle.asset, provider)  # raises if ungrounded
        assert profile.problem.source_field is not None
        assert profile.solution.source_field is not None
        for app in profile.applications:
            assert app.source_field is not None
        assert profile.query_terms  # query terms derived


def test_seed_demo_creates_scores_and_profiles(session):
    report = seed_demo(session, as_of=AS_OF)
    assert report.created == len(synthetic_demo_bundles())
    assert report.scored == report.created
    assert report.errors == []

    # Every seeded asset has a persisted, grounded profile and an engine score.
    from forge.db.models import Asset

    assets = session.query(Asset).all()
    assert len(assets) == report.created
    for asset in assets:
        assert get_profile(session, asset.id) is not None
        assert get_score(session, asset.id) is not None


def test_seed_demo_is_idempotent(session):
    first = seed_demo(session, as_of=AS_OF)
    assert first.created == len(synthetic_demo_bundles())
    second = seed_demo(session, as_of=AS_OF)
    assert second.created == 0
    assert second.skipped == len(synthetic_demo_bundles())


def test_seed_demo_self_heals_unscored_assets(session):
    # Simulate a partial run: assets created but never scored.
    first = seed_demo(session, as_of=AS_OF, run_pipeline=False)
    assert first.created == len(synthetic_demo_bundles())
    assert first.scored == 0

    from forge.db.models import Asset

    for asset in session.query(Asset).all():
        assert get_score(session, asset.id) is None

    # Re-running seeds nothing new but scores the previously-unscored assets.
    second = seed_demo(session, as_of=AS_OF)
    assert second.created == 0
    assert second.scored == len(synthetic_demo_bundles())
    for asset in session.query(Asset).all():
        assert get_score(session, asset.id) is not None


def test_seed_demo_respects_governance_policy(session):
    from forge.config import load_governance_config

    gov = load_governance_config("config/governance.yaml")
    # Synthetic assets are storable in development — seeding succeeds under policy.
    report = seed_demo(session, policy=gov, as_of=AS_OF)
    assert report.created == len(synthetic_demo_bundles())
    assert report.errors == []


# -- the demo populates the whole need-matching chain -------------------------
def _routes(session):
    from forge.config import load_trl_config
    from forge.db.models import Asset
    from forge.routing import compute_routing

    trl = load_trl_config("config/trl.yaml")
    return {
        a.title.split()[0]: compute_routing(session, a.id, trl_cfg=trl)
        for a in session.query(Asset).all()
    }


def test_seed_demo_puts_an_asset_in_every_step(session):
    from forge.db.models import Asset
    from forge.workflow import get_stage

    seed_demo(session, as_of=date(2026, 12, 10))
    stages = {a.title.split()[0]: get_stage(session, a.id) for a in session.query(Asset)}
    assert stages == {"Printed": "screen", "Soil-moisture": "map_adopters", "Enzymatic": "validate",
                      "Solid-state": "decide", "Low-power": "execute",
                      "Self-healing": "brief", "Digital": "brief"}  # new IP: day-zero briefs
    routes = _routes(session)
    assert routes["Solid-state"].suggested_path == "codevelopment_sprint"  # gaps, producer licenses
    assert routes["Enzymatic"].suggested_path == "park"                    # denied / no response
    assert routes["Low-power"].suggested_path == "venture_sprint"          # customer only, ready


def test_seed_demo_builds_dual_track_lists_and_passes_the_audit(session):
    from forge.db.models import Asset
    from forge.matching import build_company_lists
    from forge.output.audit import audit_store

    seed_demo(session, as_of=date(2026, 12, 10))
    photonic = session.query(Asset).filter(Asset.title.like("Low-power%")).one()
    lists = build_company_lists(session, photonic.id)
    assert [e.name for e in lists.customer] == ["Nordic Hyperscale Data AB"]
    assert [e.name for e in lists.producer] == ["Lumen Optics GmbH"]
    # every claim of the demo — incl. hypotheses from a tacit tie — is grounded
    store = audit_store(session)
    assert store.ok, store.violations()


def test_seed_demo_chain_is_idempotent_and_freezes_a_baseline(session):
    from forge.db.models import DiagnosisSnapshot, NeedHypothesis, NeedValidation

    seed_demo(session, as_of=date(2026, 12, 10))
    counts = (session.query(NeedHypothesis).count(), session.query(NeedValidation).count(),
              session.query(DiagnosisSnapshot).count())
    seed_demo(session, as_of=date(2026, 12, 10))
    assert counts == (session.query(NeedHypothesis).count(), session.query(NeedValidation).count(),
                      session.query(DiagnosisSnapshot).count())
    assert counts[2] == 5  # one diagnosis baseline per dormant demo asset (not the new IP)


def test_reset_demo_rebuilds_cleanly(session):
    from forge.db.models import Asset, Company
    from forge.seed import reset_demo

    seed_demo(session, as_of=date(2026, 12, 10))
    assert reset_demo(session) == 7
    from forge.db.models import WsCapability, WsNeed

    assert session.query(Asset).count() == 0 and session.query(Company).count() == 0
    assert session.query(WsNeed).count() == 0 and session.query(WsCapability).count() == 0
    seed_demo(session, as_of=date(2026, 12, 10))
    assert session.query(Asset).count() == 7


def test_seed_demo_fills_the_workspace_renewals_and_new_ip(session):
    from forge.config import load_governance_config
    from forge.db.models import Asset, AssetStage, WsCapability, WsMatch, WsNeed
    from forge.governance import Principal
    from forge.renewal import load_renewal_config, renewals_due
    from forge.workflow import gate_brief
    from forge.workspace import can_see

    seed_demo(session, as_of=date(2026, 12, 10))
    seed_demo(session, as_of=date(2026, 12, 10))  # idempotent
    states = sorted(m.state for m in session.query(WsMatch))
    assert states == ["direction_decided", "in_dialogue", "proposed"]
    assert session.query(WsNeed).filter_by(status="draft").count() >= 1     # AI drafts wait for a person
    disclosure = session.query(WsCapability).filter_by(kind="disclosure").one()
    assert disclosure.confidential and disclosure.synthetic
    gov = load_governance_config("config/governance.yaml")
    assert not can_see(Principal("a", "analyst"), gov, disclosure)
    # the two new-IP briefs: the project-end one has its owner and adopters, the doctoral one lacks an owner
    rows = {session.get(Asset, r.asset_id).asset_type.value: r for r in session.query(AssetStage).filter_by(track="new_ip")}
    assert gate_brief(session, rows["project_result"].asset_id).ok
    assert any("after the candidate leaves" in r for r in gate_brief(session, rows["thesis"].asset_id).reasons)
    due = renewals_due(session, today=date(2026, 12, 10), cfg=load_renewal_config("config/renewal.yaml"))
    assert [a.title.split()[0] for a, _ in due] == ["Enzymatic", "Low-power"]


def test_reset_demo_once_per_token_survives_restarts(session):
    # A host that restarts the container (free plan waking up) must not wipe the demo
    # again: the reset runs once per token, remembered in the database.
    from forge.db.models import AppMarker, Asset, AssetStage
    from forge.seed import reset_demo_once

    seed_demo(session, as_of=date(2026, 12, 10))
    first = {a.id for a in session.query(Asset)}
    assert reset_demo_once(session, "2026-12-16") is True
    assert session.query(Asset).count() == 0
    seed_demo(session, as_of=date(2026, 12, 10))
    rebuilt = {a.id for a in session.query(Asset)}
    assert rebuilt and rebuilt.isdisjoint(first)

    # a "restart" with the same token keeps what visitors did since
    stage = session.query(AssetStage).first()
    stage.stage = "parked"
    session.commit()
    assert reset_demo_once(session, "2026-12-16") is False
    assert session.get(AssetStage, stage.id).stage == "parked"
    assert {a.id for a in session.query(Asset)} == rebuilt

    # a new token resets once more; empty / "0" never resets
    assert reset_demo_once(session, "") is False and reset_demo_once(session, "0") is False
    assert reset_demo_once(session, "2026-12-17") is True
    assert session.get(AppMarker, "demo_reset").value == "2026-12-17"
