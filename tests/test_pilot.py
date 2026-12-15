"""Retrospective pilot (T34): cases, registration, calibration, freeze, test, report."""

from __future__ import annotations

import shutil
from datetime import date, datetime, timedelta, timezone

import pytest

from forge.config import ConfigError
from forge.db.models import Asset, AssetType, EvaluationRun, Pilot
from forge.pilot import (
    PilotError,
    config_drift,
    eval_cfgs_from,
    freeze,
    group_cases,
    group_report,
    load_pilot_config,
    preview_cases,
    protocol_status,
    record_expert,
    register_pilot,
    run_group,
    split_cases,
    to_markdown,
)
from forge.usefulness import load_usefulness_config

CFG = load_pilot_config("config/pilot.yaml")
UCFG = load_usefulness_config("config/usefulness.yaml")
TODAY = date(2026, 12, 1)


def _assets(session, n=12):
    out = []
    for i in range(n):
        a = Asset(asset_type=AssetType.patent, source_layer="L1.test", title=f"Synthetic case {i:02d}",
                  key_dates={"filing_date": "2014-03-01"})
        session.add(a)
        out.append(a)
    session.commit()
    return out


def _csv(assets, *, outcomes=None, as_of="2019-06-30", outcome_date="2021-02-01", extra=""):
    outcomes = outcomes or ["licensed", "abandoned"]
    lines = ["asset,as_of,outcome,outcome_date,outcome_source"]
    for i, a in enumerate(assets):
        lines.append(f"{a.id},{as_of},{outcomes[i % len(outcomes)]},{outcome_date},board minutes {i}")
    return ("\n".join(lines) + "\n" + extra).encode()


def _registered(session, n=12, seed=11, config_dir="config"):
    assets = _assets(session, n)
    pv = preview_cases(session, _csv(assets), CFG, today=TODAY)
    return register_pilot(session, name="Synthetic pilot", preview=pv, cfg=CFG, by="giulia",
                          config_dir=config_dir, seed=seed)


# -- config and cases ----------------------------------------------------------------
def test_config_validation(tmp_path):
    import yaml

    p = tmp_path / "p.yaml"
    for bad in ({"test_share": 0.95}, {"bad_outcomes": ["licensed"]}, {"min_cases": "ten"}):
        p.write_text(yaml.safe_dump(dict(yaml.safe_load(open("config/pilot.yaml")), **bad)))
        with pytest.raises(ConfigError):
            load_pilot_config(p)


def test_case_file_is_checked_line_by_line(session):
    assets = _assets(session, 4)
    raw = _csv(assets[:2], extra="\n".join([
        f"{assets[0].id},2019-06-30,licensed,2021-02-01,again",              # duplicate
        "PT-999,2019-06-30,licensed,2021-02-01,x",                          # unknown asset
        f"{assets[2].id},30/06/2019,licensed,2021-02-01,x",                 # bad date
        f"{assets[3].id},2019-06-30,in_progress,2021-02-01,x",              # not terminal
        f"{assets[3].id},2021-01-20,licensed,2021-02-01,x",                 # too close to the outcome
        f"{assets[3].id},2019-06-30,licensed,2027-02-01,x",                 # outcome in the future
        f"{assets[3].id},2019-06-30,licensed,2021-02-01,",                  # no source
    ]))
    pv = preview_cases(session, raw, CFG, today=TODAY)
    msgs = " | ".join(p for _, p in pv.issues)
    for part in ("already on line 2", "not in the portfolio", "must be a date", "not a terminal outcome",
                 "at least 30 days before", "in the future", "where the outcome comes from"):
        assert part in msgs
    assert len(pv.rows) == 2 and not pv.ok
    assert any("a pilot needs at least 10" in p for p in pv.problems)
    assert preview_cases(session, b"asset,outcome\nx,licensed\n", CFG).problems[0].startswith("missing column")
    one_class = preview_cases(session, _csv(_assets(session, 12), outcomes=["licensed"]), CFG, today=TODAY)
    assert any("at least 3 of each" in p for p in one_class.problems)


def test_split_is_seeded_and_stratified(session):
    assets = _assets(session, 12)
    pv = preview_cases(session, _csv(assets), CFG, today=TODAY)
    assert pv.ok and pv.counts(CFG) == {"good": 6, "bad": 6}
    a, b = split_cases(pv.rows, CFG, 5), split_cases(pv.rows, CFG, 5)
    assert a == b and split_cases(pv.rows, CFG, 6) != a
    for cls_outcome in ("licensed", "abandoned"):
        ids = [str(r.asset.id) for r in pv.rows if r.outcome == cls_outcome]
        assert sum(a[i] == "test" for i in ids) == 3  # half of each class


# -- the protocol --------------------------------------------------------------------
def test_protocol_end_to_end(session, tmp_path):
    cfg_dir = tmp_path / "config"
    shutil.copytree("config", cfg_dir)
    p = _registered(session, config_dir=str(cfg_dir))
    st = protocol_status(p, str(cfg_dir))
    assert st["counts"]["test"] == {"good": 3, "bad": 3} and not st["frozen"]
    eval_cfgs = eval_cfgs_from("config", _diag())
    kw = dict(by="giulia", eval_cfgs=eval_cfgs, config_dir=str(cfg_dir), today=TODAY)
    with pytest.raises(PilotError, match="freeze the configuration"):
        run_group(session, p, "test", **kw)
    res = run_group(session, p, "calibration", **kw)
    assert res["ran"] == 6 and all(c.run_id for c in group_cases(p, "calibration"))
    run_group(session, p, "calibration", **kw)  # calibration may run again
    assert group_report(p, "test", CFG, UCFG)["hidden"]  # test outcomes not shown yet
    assert not group_report(p, "calibration", CFG, UCFG)["hidden"]
    (cfg_dir / "priority.yaml").write_text((cfg_dir / "priority.yaml").read_text() + "\n# tuned\n")
    freeze(session, p, by="committee", config_dir=str(cfg_dir))
    assert protocol_status(p, str(cfg_dir))["tuned_during_calibration"] == ["priority.yaml"]
    (cfg_dir / "scoring.yaml").write_text((cfg_dir / "scoring.yaml").read_text() + "\n# later\n")
    with pytest.raises(PilotError, match="changed since it was frozen: scoring.yaml"):
        run_group(session, p, "test", **kw)
    assert config_drift(p, str(cfg_dir)) == ["scoring.yaml"]
    freeze(session, p, by="committee", config_dir=str(cfg_dir))  # allowed: the test has not started
    res = run_group(session, p, "test", **kw)
    assert res["ran"] == 6 and p.revealed_at is not None
    assert run_group(session, p, "test", **kw)["skipped"] == 6  # one run per test case
    with pytest.raises(PilotError, match="locked"):
        freeze(session, p, by="committee", config_dir=str(cfg_dir))
    rep = group_report(p, "test", CFG, UCFG)
    assert not rep["hidden"] and rep["ran"] == 6
    for case in group_cases(p, "test"):  # the Engine never saw the outcome
        run = session.get(EvaluationRun, case.run_id)
        assert run.as_of == case.as_of and case.outcome not in str(run.result) + str(run.ledger)


def _diag():
    from forge.config import load_diagnosis_config, load_dormancy_config, load_trl_config

    return dict(cfg=load_diagnosis_config("config/diagnosis.yaml"), trl_cfg=load_trl_config("config/trl.yaml"),
                dormancy_cfg=load_dormancy_config("config/dormancy.yaml"))


def test_a_failing_case_is_reported_not_waited_for(session, tmp_path):
    p = _registered(session)
    freeze(session, p, by="c")
    victim = group_cases(p, "test")[0]
    victim.as_of = TODAY  # a cut-off that is not in the past: evaluate refuses it
    session.commit()
    res = run_group(session, p, "test", by="c", eval_cfgs=eval_cfgs_from("config", _diag()), today=TODAY)
    assert res["failed"] == 1 and "in the past" in victim.run_error and p.revealed_at is not None
    assert group_report(p, "test", CFG, UCFG)["failed"] == 1


# -- report --------------------------------------------------------------------------
def _fake_runs(session, p, scores):
    """Attach runs with known scores to the calibration group, by outcome."""
    for c in group_cases(p, "calibration"):
        good = c.outcome == "licensed"
        score, rec, probe = scores[good].pop(0)
        run = EvaluationRun(asset_id=c.asset_id, as_of=c.as_of, ledger=[], leak_check="passed", created_by="t",
                            result={"recommendation": rec, "score": score, "coverage": 0.8},
                            manifest={"contamination_probe": probe} if probe else {})
        session.add(run)
        session.flush()
        c.run_id, c.ran_at = run.id, datetime.now(timezone.utc)
    session.commit()


def test_report_numbers(session):
    p = _registered(session)
    known = {"status": "done", "after_cut_off": 2, "verdict": "may know"}
    _fake_runs(session, p, {True: [(0.8, "advance", None), (0.7, "advance", None), (0.3, "investigate", known)],
                            False: [(0.6, "park", None), (0.2, "release", None), (0.75, "advance", None)]})
    cases = sorted(group_cases(p, "calibration"), key=lambda c: c.reference)
    record_expert(session, cases[0], recommendation="advance", note="", by="ext", blind=True)
    record_expert(session, cases[1], recommendation="park", note="", by="ext", blind=False)  # not blind
    with pytest.raises(PilotError, match="not overwritten"):
        record_expert(session, cases[0], recommendation="park", note="", by="ext", blind=True)
    with pytest.raises(PilotError, match="must be one of"):
        record_expert(session, cases[2], recommendation="maybe", note="", by="ext", blind=True)
    rep = group_report(p, "calibration", CFG, UCFG)
    # good 0.8 0.7 0.3 vs bad 0.6 0.2 0.75: 0.8>3, 0.7>2, 0.3>1 -> 6/9
    assert rep["auc"].value == pytest.approx(6 / 9)
    assert rep["contaminated"] == 1  # without it: 0.8>3, 0.7>2 -> 5/6
    assert rep["auc_without_contaminated"].value == pytest.approx(5 / 6)
    assert (rep["engine"]["positive_ended_well"].k, rep["engine"]["positive_ended_well"].n) == (2, 3)
    assert (rep["engine"]["negative_ended_badly"].k, rep["engine"]["negative_ended_badly"].n) == (2, 2)
    assert rep["expert_cases"] == 1 and rep["expert_excluded"] == 1
    md = to_markdown(p, [rep, group_report(p, "test", CFG, UCFG)], protocol_status(p))
    assert "## Calibration group" in md and "Outcomes hidden until every test case has run" in md
    assert "| Case | As of | Engine |" in md


# -- web and CLI ---------------------------------------------------------------------
from .test_web import client  # noqa: E402,F401


def test_web_pilot_flow(client, session, monkeypatch):
    assets = _assets(session, 12)
    r = client.get("/pilots")
    assert r.status_code == 200 and "New pilot from a CSV" in r.text and 'href="/pilots"' in r.text
    r = client.post("/pilots/preview", data={"name": "Web pilot"},
                    files={"file": ("cases.csv", _csv(assets), "text/csv")})
    assert r.status_code == 200 and "12 valid case(s)" in r.text and "Register" in r.text
    import re

    raw = re.search(r'name="raw" value="([^"]+)"', r.text).group(1)
    r = client.post("/pilots", data={"name": "Web pilot", "raw": raw, "seed": "3"}, follow_redirects=False)
    assert r.status_code == 303
    pid = r.headers["location"].split("/pilot/")[1].split("?")[0]
    page = client.get(f"/pilot/{pid}")
    assert "Outcomes hidden until every test case has run" in page.text and "Calibration group" in page.text
    r = client.post(f"/pilot/{pid}/run", data={"group": "test"}, follow_redirects=False)
    assert "freeze" in r.headers["location"]
    expert = client.get(f"/pilot/{pid}/expert")
    assert expert.status_code == 200 and "I did not know the outcome" in expert.text
    for word in ("licensed", "abandoned", "board minutes", "calibration"):
        assert word not in expert.text  # the expert never sees outcomes, sources or groups
    p = session.get(Pilot, __import__("uuid").UUID(pid))
    case = p.cases[0]
    r = client.post(f"/pilot/{pid}/expert/{case.id}", data={"recommendation": "park", "blind": "1"},
                    follow_redirects=False)
    assert "call+recorded" in r.headers["location"] or "call%20recorded" in r.headers["location"]
    assert client.get(f"/pilot/{pid}/report.md").text.startswith("# FORGE retrospective pilot")
    monkeypatch.setenv("FORGE_ROLE", "expert")
    assert client.get(f"/pilot/{pid}").status_code == 403  # an expert never sees the pilot page
    assert client.get(f"/pilot/{pid}/expert").status_code == 200
    assert "Give blind calls" in client.get("/pilots").text
    monkeypatch.setenv("FORGE_ROLE", "viewer")
    assert client.get("/pilots").status_code == 403


def test_cli_pilot(session, tmp_path, capsys):
    from forge.cli import main

    assets = _assets(session, 12)
    f = tmp_path / "cases.csv"
    f.write_bytes(_csv(assets))
    assert main(["pilot", "import", "CLI pilot", "--file", str(f), "--seed", "9"]) == 0
    out = capsys.readouterr().out
    assert "registered: 12 cases, seed 9" in out
    pid = out.split("pilot ")[1].split(" ")[0]
    assert main(["pilot", "list"]) == 0 and "calibration" in capsys.readouterr().out
    assert main(["pilot", "run", pid, "--group", "test", "--no-replay"]) == 1
    assert "freeze the configuration" in capsys.readouterr().err
    assert main(["pilot", "run", pid, "--group", "calibration", "--no-replay"]) == 0
    assert main(["pilot", "freeze", pid]) == 0
    e = tmp_path / "expert.csv"
    e.write_text("asset,recommendation,note\n" + f"{assets[0].id},advance,looks good\n")
    assert main(["pilot", "expert", pid, "--file", str(e), "--blind", "--expert", "ext"]) == 0
    assert main(["pilot", "report", pid]) == 0
    assert "## Calibration group" in capsys.readouterr().out
    bad = tmp_path / "bad.csv"
    bad.write_bytes(_csv(assets[:3]))
    assert main(["pilot", "import", "Too small", "--file", str(bad)]) == 1
