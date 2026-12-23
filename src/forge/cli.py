"""FORGE command-line interface.

Thin wrappers over the existing services so the engine is runnable against a real
database. The DB URL comes from FORGE_DATABASE_URL; credentials (LLM / OPS /
Dealroom) come from the environment — never flags.

    forge db upgrade
    forge assets
    forge ingest-epo EP1000000 EP1000001
    forge dormancy --all
    forge pipeline --all
    forge cluster
    forge dashboard
    forge decide <asset-id> sprint --by committee@org
    forge outcome <asset-id> licensed --by ops@org
    forge recalibrate --since-days 90
    forge audit --trace
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import load_governance_config
from .db.base import create_db_engine, get_database_url, make_session_factory
from .db.models import Asset, DecisionType, NeedOutcome, OutcomeType, Track
from .governance import GovernanceError, Principal, authorize

# Each command requires a permission; RBAC is enforced before the command runs.
COMMAND_PERMISSIONS = {
    "db": "migrate",
    "assets": "view",
    "ingest-epo": "ingest",
    "ingest-cordis": "ingest",
    "import": "import_records",
    "screening": "screening",
    "needs-template": "view",
    "graph-cordis": "ingest",
    "graph": "view_graph",
    "hypotheses": "match",
    "company-lists": "view_graph",
    "validate-need": "validate",
    "trl": "record_trl",
    "trl-form": "view_graph",
    "route": "run_pipeline",
    "diagnose": "view",
    "validate-diagnosis": "recalibrate",
    "dormancy": "view",
    "pipeline": "run_pipeline",
    "cluster": "view",
    "dashboard": "view",
    "decide": "decide",
    "outcome": "record_outcome",
    "recalibrate": "recalibrate",
    "usefulness": "view",
    "user": "admin",
    "pilot": "pilot",
    "production-check": "view",
    "delete": "delete_asset",
    "seed": "ingest",
    "serve": "view",
    "audit": "view",
}


def _asset_ids(session: Session, args) -> list[uuid.UUID]:
    if getattr(args, "all", False):
        return list(session.execute(select(Asset.id)).scalars())
    return [uuid.UUID(a) for a in args.asset_ids]


# -- commands (each takes the parsed args + an open session) -----------------
def cmd_db(args, session: Session) -> int:
    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    if args.action == "upgrade":
        command.upgrade(cfg, "head")
    else:
        command.current(cfg)
    return 0


def cmd_assets(args, session: Session) -> int:
    rows = session.execute(select(Asset).order_by(Asset.created_at)).scalars().all()
    if not rows:
        print("(no assets)")
        return 0
    for a in rows:
        print(f"{a.id}  {a.asset_type.value:<14} {a.title or '(untitled)'}")
    return 0


def cmd_ingest_epo(args, session: Session) -> int:
    from .config import load_connectors_config
    from .connectors.epo_ops import EpoOpsConnector, OpsClient, OpsSettings

    settings = OpsSettings.from_config(load_connectors_config("config/connectors.yaml"))
    # The governance policy guards what may be stored (GDPR / rule 4).
    from .connectors.epo_ops.client import split_references

    report = EpoOpsConnector(OpsClient(settings)).run(split_references(" ".join(args.refs)), session,
                                                       policy=args.gov)
    print(f"EPO OPS ingest: {report.summary()}")
    for f in report.failed:
        print(f"  FAILED {f.ref} [{f.stage}]: {f.error}")
    return 0 if report.ok else 1


def cmd_import(args, session: Session) -> int:
    from pathlib import Path

    from .importer import ImportError_, apply, load_import_config, preview

    path = Path(args.file)
    try:
        pv = preview(session, args.kind, path.read_bytes(), filename=path.name, licence=args.licence,
                     cfg=load_import_config(), gov=args.gov)
    except (OSError, ImportError_) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{args.kind} import of {path.name}: " + ", ".join(
        f"{pv.count(a)} {a}" for a in ("create", "update", "link", "unchanged")))
    for issue in pv.issues:
        where = f"line {issue.line}" if issue.line else "file"
        print(f"  {issue.level.upper()} {where}: {issue.message}")
    if not pv.ok:
        print("nothing imported: fix the errors and run again", file=sys.stderr)
        return 1
    if args.dry_run:
        print("dry run: nothing written")
        return 0
    counts = apply(session, pv, by=os.environ.get("FORGE_USER", "cli"))
    print("imported: " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in counts.items()))
    return 0


def cmd_ingest_cordis(args, session: Session) -> int:
    from .config import load_connectors_config
    from .connectors.cordis import CordisClient, CordisConnector, CordisSettings

    settings = CordisSettings.from_config(load_connectors_config("config/connectors.yaml"))
    report = CordisConnector(CordisClient(settings)).run(args.refs, session, policy=args.gov)
    print(f"CORDIS ingest: {report.summary()}")
    for f in report.failed:
        print(f"  FAILED {f.ref} [{f.stage}]: {f.error}")
    return 0 if report.ok else 1


def cmd_graph_cordis(args, session: Session) -> int:
    from .config import load_connectors_config
    from .connectors.cordis import CordisClient, CordisSettings
    from .graph import populate_from_cordis_project

    settings = CordisSettings.from_config(load_connectors_config("config/connectors.yaml"))
    client = CordisClient(settings)
    failed = False
    for ref in args.refs:
        try:
            report = populate_from_cordis_project(session, client, ref)
            print(f"  {report.summary()}")
        except Exception as exc:  # noqa: BLE001 - isolate each project
            session.rollback()
            failed = True
            print(f"  FAILED {ref}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def cmd_graph(args, session: Session) -> int:
    from .graph import get_companies

    companies = get_companies(session)
    if not companies:
        print("(empty relationship graph)")
        return 0
    for c in companies:
        rels = ", ".join(sorted({r.type.value for r in c.relationships})) or "-"
        layers = sorted({r.source_layer for r in c.relationships})
        print(f"{c.name}  [{c.country or '-'}]  ties: {rels}  layers: {layers}")
    return 0


def cmd_hypotheses(args, session: Session) -> int:
    from .config import load_needs_config
    from .matching import get_need_hypotheses, run_matching
    from .repository import get_asset

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    if args.generate:
        run_matching(session, asset, cfg=load_needs_config("config/needs.yaml"))

    rows = get_need_hypotheses(session, asset.id)
    if not rows:
        print("(no need hypotheses — run with --generate, and populate the graph first)")
        return 0
    print(f"Need HYPOTHESES for {asset.title or asset.id} (unvalidated — humans decide):")
    for h in rows:
        print(f"  [{h.track.value}/{h.strength.value}] {h.company.name}")
        print(f"      {h.hypothesised_need}")
    return 0


def cmd_company_lists(args, session: Session) -> int:
    from .matching import build_company_lists
    from .repository import get_asset

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    principal = Principal(
        name=os.environ.get("FORGE_USER", "cli"),
        role=os.environ.get("FORGE_ROLE", "admin"),
    )
    lists = build_company_lists(session, asset.id, principal=principal, governance=args.gov)
    if lists.total() == 0:
        print("(no company lists — generate hypotheses first: forge hypotheses <id> --generate)")
        return 0

    print(f"Dual-track company HYPOTHESES for {asset.title or asset.id} (unvalidated):")
    for track, entries in (("CUSTOMER (has the problem)", lists.customer),
                           ("PRODUCER / licensee (would make/sell)", lists.producer)):
        print(f"\n{track}:")
        if not entries:
            print("  (none)")
        for e in entries:
            tag = "★ related" if e.related else "  unrelated"
            rel = ", ".join(e.relationship_types) or "-"
            contact = "" if e.has_contact is None else f"  contact:{'yes' if e.has_contact else 'no'}"
            print(f"  {tag} [{e.strength}] {e.name}  (ties: {rel}, layers {e.source_layers}){contact}")
    return 0


def cmd_validate_need(args, session: Session) -> int:
    from .db.models import NeedOutcome, Track
    from .repository import get_asset
    from .validation import record_need_validation

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    record_need_validation(
        session, asset,
        company_id=uuid.UUID(args.company_id),
        track=Track[args.track],
        outcome=NeedOutcome[args.outcome],
        validated_by=args.by,
        note=args.note,
    )
    print(f"recorded need validation: {args.track} {args.outcome} for {asset.title or asset.id}")
    return 0


def cmd_trl_form(args, session) -> int:
    from .config import load_trl_config
    from .validation import build_questionnaire

    print(build_questionnaire(load_trl_config("config/trl.yaml")).render())
    return 0


def cmd_trl(args, session: Session) -> int:
    from .config import load_trl_config
    from .repository import get_asset
    from .validation import record_trl_check, validate_band

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    cfg = load_trl_config("config/trl.yaml")
    try:
        band = validate_band(args.band, cfg)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    evidence = {
        "prototype": args.prototype,
        "real_case_tested": args.real_case_tested,
        "simulation_only": args.simulation_only,
    }
    record_trl_check(session, asset, trl_band=band, evidence=evidence, recorded_by=args.by, note=args.note)
    reading = "high (~6-9)" if cfg.is_high(band) else "low (~2-4)"
    print(f"recorded inventor TRL {band} [{reading}] for {asset.title or asset.id}")
    return 0


def _diagnosis_configs():
    from .config import load_diagnosis_config, load_dormancy_config, load_trl_config

    return dict(
        cfg=load_diagnosis_config("config/diagnosis.yaml"),
        trl_cfg=load_trl_config("config/trl.yaml"),
        dormancy_cfg=load_dormancy_config("config/dormancy.yaml"),
    )


def cmd_evaluate(args, session: Session) -> int:
    """Replay an asset's assessment as of a past date (T31): admitted inputs only, leak-checked."""
    import datetime as _dt
    import os as _os

    from .causes import load_causes_config
    from .evaluation import EvaluationError, evaluate, manifest_json
    from .priority import load_priority_config
    from .repository import get_asset

    try:
        as_of = _dt.date.fromisoformat(args.as_of)
        asset = get_asset(session, uuid.UUID(args.asset_id))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if asset is None:
        print("error: asset not found", file=sys.stderr)
        return 1
    try:
        from .replay import replay_sources

        probe_llm = None
        if args.probe:
            from .config import load_governance_config
            from .web.adding import document_llm

            probe_llm, why = document_llm("config", load_governance_config(
                _os.environ.get("FORGE_GOVERNANCE_CONFIG", "config/governance.yaml")))
            if probe_llm is None:
                print(f"error: contamination probe not run: {why}", file=sys.stderr)
                return 1
        run = evaluate(session, asset, as_of=as_of, diagnosis_cfgs=_diagnosis_configs(),
                       causes_cfg=load_causes_config("config/causes.yaml"),
                       priority_cfg=load_priority_config("config/priority.yaml"),
                       by=_os.environ.get("FORGE_USER", "cli"),
                       replay=None if args.no_replay else replay_sources("config"), probe_llm=probe_llm)
    except EvaluationError as exc:  # LeakError included: nothing is stored
        session.rollback()
        print(f"error: {exc}", file=sys.stderr)
        return 1
    session.commit()
    if args.json:
        print(manifest_json(run))
        return 0
    if args.report:
        from .output.report import report_from_run, to_markdown

        print(to_markdown(report_from_run(asset, run)))
        return 0
    r = run.result
    left = sum(1 for i in run.ledger if not i["included"])
    print(f"{asset.title} — as of {as_of.isoformat()}: {r['label']}"
          + (f" (priority {r['score']:.2f}, {r['coverage']:.0%} known)" if r["score"] is not None else ""))
    print(f"  {r['reason']}")
    print(f"  inputs admitted: {len(run.ledger) - left}, left out: {left} · leak check {run.leak_check} · run {run.id}")
    print(f"  {run.manifest['contamination_risk']}")
    return 0


def cmd_diagnose(args, session: Session) -> int:
    from .diagnosis import Finding, diagnose_asset, portfolio_diagnosis
    from .repository import get_asset

    cfgs = _diagnosis_configs()
    if args.snapshot:
        from .diagnosis_validation import snapshot_diagnosis

        targets = (
            [get_asset(session, uuid.UUID(args.asset_id))]
            if args.asset_id
            else list(session.execute(select(Asset)).scalars())
        )
        targets = [a for a in targets if a is not None]
        for a in targets:
            snapshot_diagnosis(session, a, trigger="manual", **cfgs)
        print(f"froze the current diagnosis of {len(targets)} asset(s) (baseline for validation)")
        return 0
    if args.asset_id is None:
        pf = portfolio_diagnosis(session, **cfgs)
        if pf.asset_count == 0:
            print("(no assets)")
            return 0
        print(f"Why is the portfolio dormant? — {pf.asset_count} assets diagnosed (hypotheses)")
        print(f"{'barrier':<42} {'indicated':>9} {'unknown':>8} {'clear':>6}")
        for t in pf.tallies:
            print(f"{t.label:<42} {t.indicated:>9} {t.unknown:>8} {t.clear:>6}")
        return 0

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    d = diagnose_asset(session, asset, **cfgs)
    print(f"Why is '{asset.title or asset.id}' dormant?")
    print(f"  {d.summary()}")
    marks = {Finding.indicated: "✗", Finding.unknown: "?", Finding.clear: "✓"}
    for f in d.findings:
        print(f"  {marks[f.status]} [{f.status.value:<9}] {f.label} — {f.detail}")
        for e in f.evidence:
            print(f"        ← {e}")
        if f.remedy:
            print(f"        therapy (suggestion): {f.remedy}")
        if f.question:
            print(f"        to resolve: {f.question}")
    return 0


def cmd_validate_diagnosis(args, session: Session) -> int:
    from .config import load_recalibration_config
    from .diagnosis_validation import validate_diagnoses

    result = validate_diagnoses(
        session,
        recal_cfg=load_recalibration_config("config/recalibration.yaml"),
        diagnosis_cfg=_diagnosis_configs()["cfg"],
    )
    print(result.summary())
    print(f"{'rule':<42} {'ind bad/good':>12} {'clear bad/good':>15} {'lift':>6}  verdict")
    for r in result.rules:
        lift = f"{r.lift:+.2f}" if r.lift is not None else "  -  "
        print(f"{r.label:<42} {r.indicated_bad:>5}/{r.indicated_good:<6} "
              f"{r.clear_bad:>7}/{r.clear_good:<7} {lift:>6}  {r.verdict}")
    print(f"note: {result.caveat}")
    return 0


def cmd_route(args, session: Session) -> int:
    from .config import load_trl_config
    from .repository import get_asset
    from .routing import route_asset

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    routing = route_asset(session, asset, trl_cfg=load_trl_config("config/trl.yaml"))
    if routing.status == "pending":
        print(f"routing: PENDING — {routing.rationale}")
    else:
        print(f"routing: {routing.suggested_path.upper()} "
              f"(vehicle={routing.vehicle or '-'}, readiness={routing.readiness or '-'}) — {routing.rationale}")
    return 0


def cmd_dormancy(args, session: Session) -> int:
    from .config import load_dormancy_config, load_organisation_config
    from .dormancy import assess_asset
    from .repository import get_asset

    dcfg = load_dormancy_config("config/dormancy.yaml")
    org = load_organisation_config("config/organisation.yaml")
    for asset_id in _asset_ids(session, args):
        asset = get_asset(session, asset_id)
        if asset is None:
            print(f"{asset_id}: not found")
            continue
        try:
            print(f"{asset.title or asset_id}: {assess_asset(asset, dcfg, org=org).verdict()}")
        except ValueError as exc:
            print(f"{asset.title or asset_id}: n/a ({exc})")
    return 0


def cmd_pipeline(args, session: Session) -> int:
    from .config import load_connectors_config, load_llm_config
    from .llm import build_provider
    from .pipeline import Pipeline, PipelineConfig

    from .governance import assert_residency

    config = PipelineConfig.from_files()
    llm_config = load_llm_config("config/llm.yaml")
    # EU-hosting policy: raise in production_eu if non-EU; advisory warning in dev.
    ok, reason = assert_residency(llm_config.base_url, args.gov)
    if not ok:
        print(f"warning: {reason}", file=sys.stderr)
    provider = build_provider(llm_config)

    s2_client = s1_client = None
    if os.environ.get("FORGE_EPO_OPS_KEY"):
        from .connectors.epo_ops import OpsClient, OpsSettings
        from .streams.s2_patents import OpsS2Client

        ops = OpsClient(OpsSettings.from_config(load_connectors_config("config/connectors.yaml")))
        s2_client = OpsS2Client(ops)
    if os.environ.get("FORGE_DEALROOM_API_KEY"):
        from .connectors.http import UrllibTransport
        from .streams.s1_funding import DealroomS1Client

        s1_client = DealroomS1Client(
            UrllibTransport(), base_url=config.streams.section("s1_funding")["base_url"]
        )

    from .seed import build_ted_client

    pipe = Pipeline(config, provider, s2_client=s2_client, s1_client=s1_client,
                    ted_client=build_ted_client())
    report = pipe.run(session, _asset_ids(session, args))
    print(f"pipeline: {report.summary()}")
    for r in report.results:
        routing = r.corroboration.routing.value if r.corroboration else "-"
        score = f"{r.score.value:.2f}" if (r.score and r.score.value is not None) else "  - "
        print(f"  {score}  {routing:<14} {r.asset_id}")
        for err in r.errors:
            print(f"      ! {err}")
    return 0 if report.ok else 1


def cmd_cluster(args, session: Session) -> int:
    from .clustering import ClusterInput, cluster_assets
    from .config import load_sectors_config
    from .repository import get_profile, get_score, latest_decision

    inputs: list[ClusterInput] = []
    for asset in session.execute(select(Asset)).scalars():
        profile = get_profile(session, asset.id)
        if profile is None:
            continue  # only profiled assets cluster
        text = " ".join(
            [profile.problem, profile.solution]
            + list(profile.applications or [])
            + list(profile.query_terms or [])
        )
        # Prefer the live persisted engine score; fall back to the decision snapshot.
        score = get_score(session, asset.id)
        if score is not None:
            ventureability = score.ventureability
        else:
            decision = latest_decision(session, asset.id)
            ventureability = decision.engine_score if decision else None
        inputs.append(
            ClusterInput(
                asset_id=asset.id, title=asset.title, text=text,
                ventureability=ventureability,
            )
        )

    result = cluster_assets(inputs, load_sectors_config("config/sectors.yaml"))
    if not result.clusters:
        print("(no profiled assets to cluster)")
        return 0
    for cluster in result.clusters:
        mean = f"{cluster.mean_score:.2f}" if cluster.mean_score is not None else "n/a"
        print(f"## {cluster.label}  ({cluster.size} assets, mean {mean})")
        for m in cluster.members:
            score = f"{m.ventureability:.2f}" if m.ventureability is not None else "  - "
            print(f"   {score}  {m.title or m.asset_id}")
    return 0


def cmd_dashboard(args, session: Session) -> int:
    from .output.decisions import dashboard

    rows = dashboard(session)
    if not rows:
        print("(no assets)")
        return 0
    print(f"{'score':>6}  {'routing':<14} {'decision':<8} {'outcome':<12} title")
    for r in rows:
        score = f"{r.engine_score:.2f}" if r.engine_score is not None else "  -  "
        print(
            f"{score:>6}  {r.engine_routing or '-':<14} {r.decision or 'pending':<8} "
            f"{r.outcome or '-':<12} {(r.title or '')[:40]}"
        )
    return 0


def cmd_decide(args, session: Session) -> int:
    from .output.decisions import capture_decision
    from .repository import get_asset

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    capture_decision(
        session, asset, decision=DecisionType[args.decision],
        decided_by=args.by, rationale=args.rationale,
    )
    _freeze_diagnosis(session, asset)
    print(f"recorded decision {args.decision} for {asset.title or asset.id}")
    return 0


def _freeze_diagnosis(session: Session, asset) -> None:
    """Snapshot the diagnosis that informed a decision (best-effort: a failure
    here must never lose the decision itself)."""
    from .diagnosis_validation import snapshot_diagnosis

    try:
        snapshot_diagnosis(session, asset, trigger="decision", **_diagnosis_configs())
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        print(f"warning: diagnosis snapshot not saved: {exc}", file=sys.stderr)


def cmd_outcome(args, session: Session) -> int:
    from .output.decisions import capture_outcome
    from .repository import get_asset

    asset = get_asset(session, uuid.UUID(args.asset_id))
    if asset is None:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    capture_outcome(session, asset, outcome=OutcomeType[args.outcome],
                    recorded_by=args.by, notes=args.notes)
    print(f"recorded outcome {args.outcome} for {asset.title or asset.id}")
    return 0


def cmd_seed(args, session: Session) -> int:
    from .seed import reset_demo, reset_demo_once, seed_demo

    if args.reset:
        print(f"removed {reset_demo(session)} demo asset(s) and the demo graph")
    elif args.reset_once:
        if reset_demo_once(session, args.reset_once):
            print(f"demo reset applied for token {args.reset_once!r}")
        else:
            print(f"demo reset for token {args.reset_once!r} already applied — skipped")
    report = seed_demo(session, policy=args.gov)
    print(report.summary())
    for err in report.errors:
        print(f"  ! {err}")
    return 0 if not report.errors else 1


def cmd_public_funding(args, session) -> int:
    """Load the CORDIS open-data project export into the local EU-funding corpus."""
    import tempfile
    import urllib.request

    from .config import load_streams_config
    from .streams.s1_public import read_cordis_export, write_corpus

    cfg = load_streams_config("config/streams.yaml").section("s1_funding").get("public") or {}
    out = cfg.get("corpus_path", "data/cordis_projects.jsonl.gz")
    src = args.file
    if not src:
        url = args.url or cfg.get("export_url")
        print(f"downloading {url} ...")
        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        with urllib.request.urlopen(url, timeout=300) as resp:  # noqa: S310 - configured official URL
            while chunk := resp.read(1 << 20):
                tmp.write(chunk)
        tmp.close()
        src = tmp.name
    projects = read_cordis_export(src)
    write_corpus(projects, out)
    eic = sum(1 for p in projects if p.is_eic)
    print(f"EU public funding corpus: {len(projects)} projects ({eic} EIC) -> {out}")
    return 0


def cmd_screening(args, session: Session) -> int:
    """T41/T43: load the CORDIS exports, read public summaries, export the Result Cards and the results map."""
    from . import results_map as rm
    from . import screening as sc
    from . import screening_listings as sl
    from .connectors.http import UrllibTransport
    from .db.models import ScreeningRecord as R

    cfg = sc.load_screening_config("config/screening.yaml")
    by = os.environ.get("FORGE_USER") or "cli"
    try:
        if args.action == "load":
            last = sc.last_load(session)
            if args.if_empty and last and all("cross" in c for c in last.counts.values()):
                print("screening already loaded")
                return 0
            rep = sc.load(session, cfg, by=by, folder=args.folder)
            for code, c in rep.counts.items():
                print(f"  {code}: {c['repaired_rows']} rows repaired, {c['unreadable_rows']} unreadable")
            print(f"{rep.added} added, {rep.updated} updated")
        elif args.action == "read":
            out = sc.read_pending(session, cfg, UrllibTransport(), by=by, view=args.view, area=args.area, limit=args.limit)
            print(f"{out['read']} summaries read, {out['none']} without one")
        elif args.action == "platforms":
            if args.csv:
                with open(args.csv, encoding="utf-8-sig") as fh:
                    got = sl.import_links(session, fh.read(), cfg, by=by)
            elif args.max_age_days and sl.is_fresh(session, args.max_age_days):
                print("EU platforms already checked")
                return 0
            else:
                got = sl.update_listings(session, cfg, UrllibTransport())
            session.commit()
            print(", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in got.items()))
        elif args.action == "map":
            m = cfg["map"]
            stmt = rm.query(m, health="" if args.area == "all" else "any")
            with open(args.out, "wb") as fh:
                fh.write(rm.to_excel(session, stmt, m, owner_types=cfg["set_aside"]["owner_types"]))
            print(f"written {args.out}")
            print(", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in rm.overview(session, m)["total"].items()))
            return 0
        elif args.action == "audit":
            print(f"{sc.draw_audit(session, cfg)} projects drawn")
            session.commit()
        else:
            with open(args.out, "w", encoding="utf-8-sig", newline="") as fh:
                fh.write(sc.to_csv(session.scalars(sc.query(cfg, view=args.view).order_by(R.end_date.desc())), cfg))
            print(f"written {args.out}")
        for label, n, _ in sc.funnel(session, cfg):
            print(f"  {label}: {n}")
    except sc.ScreeningError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_needs_template(args, session) -> int:
    from . import health_needs as hn

    with open(args.out, "wb") as fh:
        fh.write(hn.build_template(hn.load_needs_config()))
    print(f"written {args.out}")
    return 0


def cmd_serve(args, session) -> int:
    import uvicorn

    from .web import create_app

    app = create_app()
    print(f"FORGE demo UI on http://{args.host}:{args.port}  (Ctrl-C to stop)")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def cmd_delete(args, session: Session) -> int:
    from .repository import delete_asset

    removed = delete_asset(session, uuid.UUID(args.asset_id))
    if not removed:
        print(f"{args.asset_id}: not found", file=sys.stderr)
        return 1
    print(f"deleted {args.asset_id} (and all derived data)")
    return 0


def cmd_audit(args, session: Session) -> int:
    from .output.audit import StoreAudit, audit_asset, audit_store

    if getattr(args, "asset_ids", None):
        store = StoreAudit()
        for asset_id in (uuid.UUID(a) for a in args.asset_ids):
            a = audit_asset(session, asset_id)
            if a is None:
                print(f"{asset_id}: not found", file=sys.stderr)
                return 1
            store.audits.append(a)
    else:
        store = audit_store(session)

    print(store.render() if args.trace else store.summary())
    # Non-zero on any ungrounded claim, so this works as a CI grounding gate.
    return 0 if store.ok else 1


def cmd_recalibrate(args, session: Session) -> int:
    from .config import load_recalibration_config, load_scoring_config
    from .recalibration import run_recalibration

    since = None
    if args.since_days is not None:
        since = datetime.now(timezone.utc) - timedelta(days=args.since_days)
    from .usefulness import usefulness_from_dir

    useful = usefulness_from_dir(session, "config")
    result = run_recalibration(
        session,
        scoring_config=load_scoring_config("config/scoring.yaml"),
        config=load_recalibration_config("config/recalibration.yaml"),
        since=since,
        usefulness=useful.to_json(),
    )
    print(result.summary())
    print("usefulness numbers stored with this run (see `forge usefulness`)")
    return 0


def _password_from(args, prompt: str) -> str:
    """Passwords never travel on the command line: an environment variable, else a prompt."""
    value = os.environ.get(args.password_env or "", "")
    if value:
        return value
    import getpass

    first = getpass.getpass(prompt)
    if getpass.getpass("again: ") != first:
        raise ValueError("the two passwords differ")
    return first


def cmd_user(args, session: Session) -> int:
    """T33: personal accounts for the web UI."""
    from .auth import (AuthError, bootstrap_admin, create_user, get_user, reset_password, set_active,
                       set_role)
    from .db.models import UserAccount

    actor = os.environ.get("FORGE_USER", "cli")
    gov = args.gov
    try:
        if args.action == "list":
            for u in session.execute(select(UserAccount).order_by(UserAccount.username)).scalars():
                state = "active" if u.active else "disabled"
                last = u.last_login_at.strftime("%Y-%m-%d %H:%M") if u.last_login_at else "never"
                print(f"{u.username:<24} {u.role:<12} {state:<9} last sign-in {last}")
            return 0
        if args.action == "bootstrap":
            name = os.environ.get("FORGE_ADMIN_USER", "")
            pw = os.environ.get("FORGE_ADMIN_PASSWORD", "")
            if not name or not pw:
                print("error: set FORGE_ADMIN_USER and FORGE_ADMIN_PASSWORD", file=sys.stderr)
                return 1
            u = bootstrap_admin(session, gov, name, pw)
            print(f"administrator {u.username} created (must choose a new password at first sign-in)"
                  if u else "accounts already exist: nothing to do")
            return 0
        if not args.username:
            print("error: give a username", file=sys.stderr)
            return 2
        if args.action == "add":
            if not args.role:
                print("error: --role is required", file=sys.stderr)
                return 2
            u = create_user(session, gov, username=args.username, role=args.role, actor=actor,
                            display_name=args.display_name,
                            password=_password_from(args, "temporary password: "))
            print(f"user {u.username} created as {u.role}; they choose their own password at first sign-in")
            return 0
        u = get_user(session, args.username)
        if u is None:
            print(f"error: no user {args.username!r}", file=sys.stderr)
            return 1
        if args.action == "role":
            set_role(session, gov, u, args.role or "", actor=actor)
            print(f"{u.username} is now {u.role}")
        elif args.action in ("disable", "enable"):
            set_active(session, gov, u, args.action == "enable", actor=actor)
            print(f"{u.username} {args.action}d")
        elif args.action == "reset":
            reset_password(session, gov, u, _password_from(args, "temporary password: "), actor=actor)
            print(f"temporary password set for {u.username}; signed out everywhere")
        return 0
    except AuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_production_check(args, session) -> int:
    """T33: what production_eu needs — code checks, then what people must confirm."""
    from .config import load_llm_config
    from .production import production_checks

    admins = None
    if os.environ.get("FORGE_DATABASE_URL"):
        try:
            from .auth import _active_admins

            s = make_session_factory(create_db_engine(get_database_url()))()
            try:
                admins = _active_admins(s, args.gov)
            finally:
                s.close()
        except Exception as exc:  # database unreachable: say so, keep the other checks
            print(f"(could not count administrators: {exc})")
    path = "config/llm.yaml"
    checks = production_checks(args.gov, load_llm_config(path) if os.path.exists(path) else None,
                               admins=admins)
    failed = 0
    for c in checks:
        mark = "OK  " if c.ok else ("TODO" if c.ok is None else "FAIL")
        failed += c.ok is False
        print(f"[{mark}] {c.name}: {c.detail}")
    print(f"{failed} blocking problem(s); items marked TODO are confirmed by people, not code.")
    return 1 if failed else 0


def _pilot(session, pid):
    from .db.models import Pilot

    try:
        p = session.get(Pilot, uuid.UUID(pid))
    except (ValueError, TypeError):
        p = None
    if p is None:
        raise ValueError(f"no pilot {pid!r}")
    return p


def cmd_pilot(args, session: Session) -> int:
    """T34: retrospective pilot — import, freeze, run, expert calls, report."""
    from .pilot import (PilotError, eval_cfgs_from, freeze, group_report, load_pilot_config, pilots,
                        preview_cases, protocol_status, record_expert, register_pilot, run_group, to_markdown)
    from .usefulness import load_usefulness_config

    cfg = load_pilot_config("config/pilot.yaml")
    by = os.environ.get("FORGE_USER", "cli")
    try:
        if args.action == "list":
            for p in pilots(session):
                st = protocol_status(p)
                phase = ("test complete" if st["test_complete"] else "testing" if st["test_started"]
                         else "frozen" if st["frozen"] else "calibration")
                print(f"{p.id}  {p.name}  {len(p.cases)} cases  {phase}")
            return 0
        if args.action == "import":
            if not args.name or not args.file:
                print("error: pilot import NAME --file cases.csv", file=sys.stderr)
                return 2
            with open(args.file, "rb") as fh:
                pv = preview_cases(session, fh.read(), cfg)
            for n, problem in pv.issues:
                print(f"line {n}: {problem}")
            for problem in pv.problems:
                print(problem)
            if not pv.ok:
                print("nothing registered")
                return 1
            p = register_pilot(session, name=args.name, preview=pv, cfg=cfg, by=by, seed=args.seed)
            st = protocol_status(p)
            print(f"pilot {p.id} registered: {len(p.cases)} cases, seed {p.seed}, "
                  f"calibration {st['counts']['calibration']}, test {st['counts']['test']}")
            return 0
        p = _pilot(session, args.name)
        if args.action == "freeze":
            freeze(session, p, by=by)
            print(f"configuration frozen for pilot {p.name}; the test group may now run once")
        elif args.action == "run":
            from .replay import replay_sources

            probe = None
            if args.probe:
                from .web.adding import document_llm

                probe, why = document_llm("config", args.gov)
                if probe is None:
                    print(f"error: contamination probe not run: {why}", file=sys.stderr)
                    return 1
            res = run_group(session, p, args.group, by=by, eval_cfgs=eval_cfgs_from("config", _diagnosis_configs()),
                            replay=None if args.no_replay else replay_sources("config"), probe_llm=probe)
            print(f"{args.group}: {res['ran']} run, {res['failed']} failed, {res['skipped']} already run")
        elif args.action == "expert":
            if not args.file:
                print("error: --file expert.csv (columns: asset, recommendation, note)", file=sys.stderr)
                return 2
            import csv as _csv

            by_ref = {c.reference: c for c in p.cases} | {str(c.asset_id): c for c in p.cases}
            with open(args.file, encoding="utf-8-sig") as fh:
                for n, row in enumerate(_csv.DictReader(fh), start=2):
                    row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                    case = by_ref.get(row.get("asset", ""))
                    if case is None:
                        print(f"line {n}: not a case of this pilot")
                        continue
                    try:
                        record_expert(session, case, recommendation=row.get("recommendation", "").lower(),
                                      note=row.get("note", ""), by=args.expert or by, blind=args.blind)
                    except PilotError as exc:
                        print(f"line {n}: {exc}")
            print("expert calls recorded" + ("" if args.blind else " (NOT blind: left out of the comparison)"))
        elif args.action == "report":
            ucfg = load_usefulness_config("config/usefulness.yaml")
            reps = [group_report(p, g, cfg, ucfg) for g in ("calibration", "test")]
            print(to_markdown(p, reps, protocol_status(p)))
        return 0
    except PilotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_usefulness(args, session: Session) -> int:
    """T32: usefulness measured from the records already kept (report only)."""
    from .usefulness import usefulness_from_dir

    u = usefulness_from_dir(session, "config")
    if args.json:
        print(json.dumps(u.to_json(), indent=2, default=str))
        return 0
    print("Companies proposed -> fit record / confirmed need")
    for r in u.companies:
        print(f"  {r.label}: {r.proposed} proposed, {r.interviewed} interviewed; "
              f"fit record {r.fit_record.text()}; confirmed need {r.confirmed.text()}")
    a = u.applications
    print(f"Applications beyond the inventors': {a['share_beyond'].text()}; "
          f"confirmed {a['beyond']['confirmed'].text()}")
    print(f"Diagnosis flagged the TTO's reason beforehand: {u.diagnosis['flagged_before'].text()}")
    rk = u.ranking
    print(f"Priority AUC: {rk['priority_auc'].text()}")
    print(f"Ventureability AUC: {rk['ventureability_auc'].text()}")
    print(f"Engine-committee agreement: {rk['committee_agreement'].text()}")
    sp = u.speed
    print(f"Days to first confirmed need: median {sp['median_days']} "
          f"({sp['reached']} reached, {sp['waiting']} waiting)")
    return 0


# -- parser -----------------------------------------------------------------
def _ids(p: argparse.ArgumentParser) -> None:
    p.add_argument("asset_ids", nargs="*", help="asset ids (or use --all)")
    p.add_argument("--all", action="store_true", help="all assets")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="forge", description="FORGE Mining Engine CLI")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("db", help="database migrations")
    p.add_argument("action", choices=["upgrade", "current"])
    p.set_defaults(func=cmd_db, needs_db=False)

    sub.add_parser("assets", help="list assets").set_defaults(func=cmd_assets)

    p = sub.add_parser("ingest-epo", help="ingest patents from EPO OPS")
    p.add_argument("refs", nargs="+")
    p.set_defaults(func=cmd_ingest_epo)

    p = sub.add_parser("ingest-cordis", help="ingest EU project results from CORDIS")
    p.add_argument("refs", nargs="+", help="CORDIS result ids or URLs")
    p.set_defaults(func=cmd_ingest_cordis)

    p = sub.add_parser("import", help="import a CSV export: portfolio (assets) or relationships (graph Layer 1)")
    p.add_argument("kind", choices=["portfolio", "relationships"])
    p.add_argument("file")
    p.add_argument("--licence", default="internal",
                   help="internal for a real export (production only); synthetic or public in development")
    p.add_argument("--dry-run", action="store_true", help="validate and preview only")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("graph-cordis", help="populate Layer-0 graph from CORDIS projects")
    p.add_argument("refs", nargs="+", help="CORDIS project ids or URLs")
    p.set_defaults(func=cmd_graph_cordis)

    sub.add_parser("graph", help="list the relationship graph (companies + ties)").set_defaults(
        func=cmd_graph
    )

    p = sub.add_parser("hypotheses", help="generate/list falsifiable need hypotheses")
    p.add_argument("asset_id")
    p.add_argument("--generate", action="store_true", help="(re)generate before listing")
    p.set_defaults(func=cmd_hypotheses)

    p = sub.add_parser("company-lists", help="dual-track customer/producer lists (graph-ranked)")
    p.add_argument("asset_id")
    p.set_defaults(func=cmd_company_lists)

    sub.add_parser("trl-form", help="print the inventor TRL micro-questionnaire").set_defaults(
        func=cmd_trl_form, needs_db=False
    )

    p = sub.add_parser("validate-need", help="record a company's validation of a need hypothesis")
    p.add_argument("asset_id")
    p.add_argument("company_id")
    p.add_argument("track", choices=[t.name for t in Track])
    p.add_argument("outcome", choices=[o.name for o in NeedOutcome])
    p.add_argument("--by", default="analyst")
    p.add_argument("--note", default=None)
    p.set_defaults(func=cmd_validate_need)

    p = sub.add_parser("evaluate", help="replay an asset's assessment as of a past date (leak-checked)")
    p.add_argument("asset_id")
    p.add_argument("--as-of", required=True, help="cut-off date YYYY-MM-DD")
    p.add_argument("--json", action="store_true", help="print the manifest, result and ledger as JSON")
    p.add_argument("--no-replay", action="store_true",
                   help="use stored stream records by date instead of re-querying the streams as of the date")
    p.add_argument("--probe", action="store_true", help="ask the LLM what it already knows (contamination probe)")
    p.add_argument("--report", action="store_true", help="print the assessment report A-E (Markdown)")
    p.set_defaults(func=cmd_evaluate)

    p = sub.add_parser("diagnose", help="why is an asset dormant? (omit id for the portfolio view)")
    p.add_argument("asset_id", nargs="?", default=None)
    p.add_argument("--snapshot", action="store_true",
                   help="freeze the current diagnosis (baseline for validation)")
    p.set_defaults(func=cmd_diagnose)

    sub.add_parser(
        "validate-diagnosis",
        help="test each diagnosis rule against realised outcomes (proposes only)",
    ).set_defaults(func=cmd_validate_diagnosis)

    p = sub.add_parser("route", help="compute the two-axis routing suggestion (need x TRL)")
    p.add_argument("asset_id")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("trl", help="record the inventor's TRL band for an asset")
    p.add_argument("asset_id")
    p.add_argument("band", help="a TRL band from config/trl.yaml, e.g. 2-4 or 6-9")
    p.add_argument("--prototype", action="store_true")
    p.add_argument("--real-case-tested", action="store_true", dest="real_case_tested")
    p.add_argument("--simulation-only", action="store_true", dest="simulation_only")
    p.add_argument("--by", default="inventor")
    p.add_argument("--note", default=None)
    p.set_defaults(func=cmd_trl)

    p = sub.add_parser("dormancy", help="assess dormancy")
    _ids(p)
    p.set_defaults(func=cmd_dormancy)

    p = sub.add_parser("pipeline", help="run the end-to-end pipeline")
    _ids(p)
    p.set_defaults(func=cmd_pipeline)

    sub.add_parser("cluster", help="cluster profiled assets by sector").set_defaults(func=cmd_cluster)
    sub.add_parser("dashboard", help="print the ranked committee dashboard").set_defaults(func=cmd_dashboard)
    p = sub.add_parser("seed", help="load synthetic demo assets and score them offline")
    p.add_argument("--reset", action="store_true",
                   help="delete the demo assets + demo graph first, then rebuild the current demo")
    p.add_argument("--reset-once", dest="reset_once", metavar="TOKEN",
                   help="like --reset, but only once per TOKEN (remembered in the database)")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("public-funding", help="load CORDIS open data (EU R&I funding) for the S1 public signal")
    sub_pf = p.add_subparsers(dest="action", required=True)
    pl = sub_pf.add_parser("load", help="download the official export (or --file a local one)")
    pl.add_argument("--file", help="a CORDIS projects export: the zip, project.csv or project.json")
    pl.add_argument("--url", help="override the export URL in config/streams.yaml")
    pl.set_defaults(func=cmd_public_funding, needs_db=False)

    p = sub.add_parser("screening", help="bulk screening of EU health project results from CORDIS (T41)")
    sub_sc = p.add_subparsers(dest="action", required=True)
    views = ["candidates", "outputs", "listed", "keep", "audit", "all"]
    a = sub_sc.add_parser("load", help="download the official exports (or --folder with the same files)")
    a.add_argument("--folder")
    a.add_argument("--if-empty", action="store_true", help="do nothing when a load is already recorded")
    a = sub_sc.add_parser("read", help="read the public summaries from CORDIS, one page at a time")
    a.add_argument("--view", choices=views, default="audit")
    a.add_argument("--area", choices=["health", "all"], default="health", help="all = every part of the programmes (T43)")
    a.add_argument("--limit", type=int, default=50)
    a = sub_sc.add_parser("map", help="write the map of candidate results to Excel (T43)")
    a.add_argument("--area", choices=["health", "all"], default="all", help="health = only projects with a possible health use")
    a.add_argument("--out", required=True)
    a = sub_sc.add_parser("platforms", help="find the projects' pages on the Horizon Results Platform and EU Innovation Platform")
    a.add_argument("--csv", help="instead, add links from a file with the columns project_id and url (e.g. Innovation Radar)")
    a.add_argument("--max-age-days", type=int, default=0, help="do nothing when checked more recently than this")
    sub_sc.add_parser("audit", help="draw the random audit sample")
    a = sub_sc.add_parser("export", help="write the Result Cards to a CSV file")
    a.add_argument("out")
    a.add_argument("--view", choices=views, default="candidates")
    p.set_defaults(func=cmd_screening)

    p = sub.add_parser("needs-template", help="write the Excel template partners fill in with health needs (T43)")
    p.add_argument("--out", required=True)
    p.set_defaults(func=cmd_needs_template, needs_db=False)

    p = sub.add_parser("serve", help="run the demo web UI")
    # Defaults come from the environment so a container can just run `forge serve`.
    p.add_argument("--host", default=os.environ.get("FORGE_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    p.set_defaults(func=cmd_serve, needs_db=False)

    p = sub.add_parser("decide", help="record a committee decision")
    p.add_argument("asset_id")
    p.add_argument("decision", choices=[d.name for d in DecisionType])
    p.add_argument("--by", default="committee")
    p.add_argument("--rationale", default=None)
    p.set_defaults(func=cmd_decide)

    p = sub.add_parser("outcome", help="record a realised outcome")
    p.add_argument("asset_id")
    p.add_argument("outcome", choices=[o.name for o in OutcomeType])
    p.add_argument("--by", default="ops")
    p.add_argument("--notes", default=None)
    p.set_defaults(func=cmd_outcome)

    p = sub.add_parser("recalibrate", help="run the recalibration loop")
    p.add_argument("--since-days", type=int, default=None)
    p.set_defaults(func=cmd_recalibrate)

    p = sub.add_parser("user", help="web accounts (T33): list, add, role, disable, enable, reset, bootstrap")
    p.add_argument("action", choices=["list", "add", "role", "disable", "enable", "reset", "bootstrap"])
    p.add_argument("username", nargs="?")
    p.add_argument("--role")
    p.add_argument("--display-name", dest="display_name")
    p.add_argument("--password-env", dest="password_env", default="FORGE_NEW_PASSWORD",
                   help="read the password from this environment variable (else prompt)")
    p.set_defaults(func=cmd_user)

    p = sub.add_parser("pilot", help="retrospective pilot (T34): list, import, freeze, run, expert, report")
    p.add_argument("action", choices=["list", "import", "freeze", "run", "expert", "report"])
    p.add_argument("name", nargs="?", help="pilot name (import) or pilot id (the other actions)")
    p.add_argument("--file")
    p.add_argument("--seed", type=int)
    p.add_argument("--group", choices=["calibration", "test"], default="calibration")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--no-replay", dest="no_replay", action="store_true")
    p.add_argument("--blind", action="store_true", help="the expert confirms they did not know the outcomes")
    p.add_argument("--expert", help="who made the expert calls")
    p.set_defaults(func=cmd_pilot)

    p = sub.add_parser("production-check", help="what production_eu needs (T33)")
    p.set_defaults(func=cmd_production_check, needs_db=False)

    p = sub.add_parser("usefulness", help="usefulness measured in ordinary use (T32)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_usefulness)

    p = sub.add_parser("delete", help="remove an asset and all its derived data")
    p.add_argument("asset_id")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("audit", help="grounding audit: trace every stored claim to a source")
    p.add_argument("asset_ids", nargs="*", help="asset ids (default: the whole store)")
    p.add_argument("--trace", action="store_true", help="print the full claim→source trace")
    p.set_defaults(func=cmd_audit)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2

    # Governance: load the policy and authorize (RBAC) before touching anything.
    try:
        gov = load_governance_config(
            os.environ.get("FORGE_GOVERNANCE_CONFIG", "config/governance.yaml")
        )
        principal = Principal(
            name=os.environ.get("FORGE_USER", "cli"),
            role=os.environ.get("FORGE_ROLE", "admin"),
        )
        authorize(principal, COMMAND_PERMISSIONS.get(args.command, "admin"), gov)
    except GovernanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # config load problems
        print(f"error: governance config: {exc}", file=sys.stderr)
        return 1
    args.gov = gov

    # Commands that own their own DB lifecycle (or need none) skip the shared
    # session — e.g. `serve` launches a server with a per-request session factory.
    if not getattr(args, "needs_db", True):
        return args.func(args, None)

    try:
        session = make_session_factory(create_db_engine(get_database_url()))()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        return args.func(args, session)
    except (GovernanceError, RuntimeError, ValueError) as exc:  # friendly errors
        session.rollback()
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
