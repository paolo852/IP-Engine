"""Usefulness measured in ordinary use (reliability plan T32).

Five questions, each answered only from records FORGE already keeps — no new data
entry, no learning, nothing the committee did not record itself:

1. **Companies** — of the companies on the adopter lists, how many reached a fit
   record and a confirmed need, by who proposed them (Engine from the university
   network, Engine from public sources, a person)?  Plus Workspace matches by
   proposer.
2. **Applications** — of the applications the Engine drafted, how many go beyond the
   inventors' own texts, and how many of those a company then confirmed (a requirement
   stated in an interview) or a person rejected?
3. **Diagnosis** — when the TTO named the reason for inactivity at screening, had the
   diagnosis frozen BEFORE that screening flagged it?
4. **Ranking** — against later terminal outcomes, did the Engine's priority score
   (T30, frozen in snapshots) and ventureability score (frozen in the decision) put
   good outcomes above bad ones?  AUC with a bootstrap interval, precision of the
   Advance / Park-Release calls with Wilson intervals, Engine–committee agreement.
5. **Speed** — days from intake to the first company-confirmed need.

Every rate carries its interval and its n; below ``min_sample`` it is shown but
marked "too few to judge". Only frozen records are compared with outcomes (a
snapshot taken after the fact would flatter the Engine). The page and each quarterly
recalibration run report the same numbers; people decide what to change.
"""

from __future__ import annotations

import random
from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timezone
from pathlib import Path
from statistics import NormalDist, median

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db.models import (
    Asset,
    AssetOutcome,
    CommitteeDecision,
    DiagnosisSnapshot,
    NeedHypothesis,
    NeedOutcome,
    NeedValidation,
    Opportunity,
    ScreeningCheck,
    WsMatch,
)

ORIGINS = ("engine_graph", "engine_public", "person")
_SOLVED_MATCH = ("direction_decided", "in_development", "converted")


# -- config --------------------------------------------------------------------------
def load_usefulness_config(path: str | Path = "config/usefulness.yaml") -> dict:
    from .config import ConfigError, _read_yaml

    data = dict(_read_yaml(str(path)) or {})
    try:
        conf = float(data.get("confidence", 0.95))
        b = int(data.get("bootstrap_samples", 1000))
        data["min_sample"] = int(data.get("min_sample", 5))
        data["seed"] = int(data.get("seed", 7))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"usefulness config values must be numeric: {exc}") from exc
    if not 0.5 <= conf < 1:
        raise ConfigError("usefulness confidence must be in [0.5, 1)")
    if b < 100:
        raise ConfigError("usefulness bootstrap_samples must be at least 100")
    origins = dict(data.get("list_origins") or {})
    if any(v not in ORIGINS for v in origins.values()):
        raise ConfigError(f"usefulness list_origins values must be one of {ORIGINS}")
    data.update(confidence=conf, bootstrap_samples=b, list_origins=origins,
                origin_labels=dict(data.get("origin_labels") or {}),
                positive_recommendations=list(data.get("positive_recommendations") or ["advance"]),
                negative_recommendations=list(data.get("negative_recommendations") or ["park", "release"]))
    return data


# -- statistics ----------------------------------------------------------------------
@dataclass
class Rate:
    """k out of n, with a Wilson interval (robust for small n and for 0 or n)."""

    k: int
    n: int
    low: float | None
    high: float | None
    enough: bool

    @property
    def value(self) -> float | None:
        return self.k / self.n if self.n else None

    def text(self) -> str:
        if not self.n:
            return "no cases yet"
        s = f"{self.k}/{self.n} = {self.value:.0%} ({self.low:.0%}–{self.high:.0%})"
        return s if self.enough else s + " — too few to judge"


def wilson(k: int, n: int, confidence: float = 0.95, min_sample: int = 5) -> Rate:
    if n <= 0:
        return Rate(k=0, n=0, low=None, high=None, enough=False)
    z = NormalDist().inv_cdf(0.5 + confidence / 2)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / denom
    low = 0.0 if k == 0 else max(0.0, centre - half)
    high = 1.0 if k == n else min(1.0, centre + half)
    return Rate(k=k, n=n, low=low, high=high,
                enough=n >= min_sample)


def auc(good: list[float], bad: list[float]) -> float | None:
    """P(a good outcome scored above a bad one); ties count one half."""
    if not good or not bad:
        return None
    wins = sum(1.0 if g > b else 0.5 if g == b else 0.0 for g in good for b in bad)
    return wins / (len(good) * len(bad))


@dataclass
class Auc:
    value: float | None
    low: float | None
    high: float | None
    n_good: int
    n_bad: int
    enough: bool

    def text(self) -> str:
        if self.value is None:
            return "needs at least one good and one bad outcome"
        s = f"{self.value:.2f} ({self.low:.2f}–{self.high:.2f}) on {self.n_good} good / {self.n_bad} bad"
        return s if self.enough else s + " — too few to judge"


def auc_interval(good: list[float], bad: list[float], *, confidence: float, samples: int, seed: int,
                 min_sample: int) -> Auc:
    """AUC with a percentile bootstrap (good and bad resampled separately, fixed seed)."""
    value = auc(good, bad)
    if value is None:
        return Auc(None, None, None, len(good), len(bad), False)
    rng = random.Random(seed)
    boots = sorted(auc([rng.choice(good) for _ in good], [rng.choice(bad) for _ in bad])
                   for _ in range(samples))
    lo_i = int(((1 - confidence) / 2) * (samples - 1))
    hi_i = int((1 - (1 - confidence) / 2) * (samples - 1))
    return Auc(value, boots[lo_i], boots[hi_i], len(good), len(bad),
               len(good) + len(bad) >= min_sample and min(len(good), len(bad)) >= 2)


# -- report shapes -------------------------------------------------------------------
@dataclass
class OriginRow:
    origin: str
    label: str
    proposed: int
    interviewed: int
    fit_record: Rate
    confirmed: Rate


@dataclass
class Usefulness:
    computed_at: datetime
    config: dict
    companies: list[OriginRow]
    companies_note: str
    matches: dict           # proposer -> Rate (reached a decided direction or beyond)
    applications: dict      # counts + rates
    diagnosis: dict         # hit rate, tto-confirmed-engine rate, misses, not evaluable
    ranking: dict           # priority AUC, ventureability AUC, precision, agreement
    speed: dict             # median days, quartiles, reached / waiting
    caveats: list[str] = field(default_factory=list)
    need_sources: dict = field(default_factory=dict)  # Need source -> {"needs": n, "solved": Rate}

    def to_json(self) -> dict:
        def conv(x):
            if isinstance(x, (Rate, Auc, OriginRow)):
                d = asdict(x)
                if isinstance(x, (Rate, Auc)):
                    d["value"], d["text"] = x.value, x.text()
                return d
            if isinstance(x, dict):
                return {k: conv(v) for k, v in x.items()}
            if isinstance(x, list):
                return [conv(v) for v in x]
            if isinstance(x, datetime):
                return x.isoformat()
            return x

        return conv({"computed_at": self.computed_at, "companies": self.companies,
                     "companies_note": self.companies_note, "matches": self.matches,
                     "applications": self.applications, "diagnosis": self.diagnosis,
                     "ranking": self.ranking, "speed": self.speed, "caveats": self.caveats,
                     "need_sources": self.need_sources,
                     "confidence": self.config["confidence"], "min_sample": self.config["min_sample"]})


# -- 1. companies --------------------------------------------------------------------
def _companies(session: Session, cfg: dict) -> tuple[list[OriginRow], str]:
    origin_of: dict[tuple, str] = {}
    for h in session.execute(select(NeedHypothesis)).scalars():
        o = cfg["list_origins"].get(h.model, "engine_graph")
        key = (h.asset_id, h.company_id)
        # a pair on both tracks counts once; if the Engine also proposed it, the Engine's origin counts
        if key not in origin_of or ORIGINS.index(o) < ORIGINS.index(origin_of[key]):
            origin_of[key] = o
    vals: dict[tuple, list[NeedValidation]] = {}
    for v in session.execute(select(NeedValidation)).scalars():
        vals.setdefault((v.asset_id, v.company_id), []).append(v)
    direct = 0
    for key in vals:
        if key not in origin_of:  # interviewed but never on a list: a person brought it
            origin_of[key] = "person"
            direct += 1
    rows = []
    for o in ORIGINS:
        keys = [k for k, oo in origin_of.items() if oo == o]
        interviewed = sum(1 for k in keys if k in vals)
        fit = sum(1 for k in keys if any(v.company_confirmed for v in vals.get(k, [])))
        conf = sum(1 for k in keys if any(v.company_confirmed and v.outcome is NeedOutcome.need_confirmed
                                          for v in vals.get(k, [])))
        rows.append(OriginRow(
            origin=o, label=cfg["origin_labels"].get(o, o), proposed=len(keys), interviewed=interviewed,
            fit_record=wilson(fit, len(keys), cfg["confidence"], cfg["min_sample"]),
            confirmed=wilson(conf, len(keys), cfg["confidence"], cfg["min_sample"])))
    note = (f"{direct} company(ies) were interviewed without being on a list and count as a person's. "
            "Lists regenerated since an interview may have dropped a pair; it then counts as a person's too.")
    return rows, note


def _matches(session: Session, cfg: dict) -> dict:
    by: dict[str, list[int]] = {"engine": [0, 0], "person": [0, 0]}
    for m in session.execute(select(WsMatch)).scalars():
        who = "engine" if m.proposed_by == "engine" else "person"
        by[who][1] += 1
        by[who][0] += 1 if m.state in _SOLVED_MATCH else 0
    return {k: wilson(v[0], v[1], cfg["confidence"], cfg["min_sample"]) for k, v in by.items()}


def _need_sources(session: Session, cfg: dict) -> dict:
    """Per Need source (interview, partner channel, EEN request, AI draft): of the Needs a
    person validated, how many led to a match that reached a decided direction or beyond."""
    from .db.models import WsNeed

    solved_needs = {m.need_id for m in session.execute(select(WsMatch)).scalars() if m.state in _SOLVED_MATCH}
    by: dict[str, list[int]] = {}
    for n in session.execute(select(WsNeed).where(WsNeed.status == "validated")).scalars():
        row = by.setdefault(n.source, [0, 0])
        row[1] += 1
        row[0] += 1 if n.id in solved_needs else 0
    return {k: {"needs": v[1], "solved": wilson(v[0], v[1], cfg["confidence"], cfg["min_sample"])}
            for k, v in sorted(by.items())}


# -- 2. applications -----------------------------------------------------------------
def _applications(session: Session, cfg: dict) -> dict:
    rows = list(session.execute(select(Opportunity).where(Opportunity.created_by == "engine")).scalars())

    def confirmed(o: Opportunity) -> bool:
        r = o.requirement or {}
        return o.status == "active" and r.get("source_ref") == "interview" and r.get("by") != "engine"

    out = {}
    for key, group in (("inventors", [o for o in rows if o.inventors_use]),
                       ("beyond", [o for o in rows if not o.inventors_use])):
        n = len(group)
        out[key] = {"drafted": n,
                    "confirmed": wilson(sum(1 for o in group if confirmed(o)), n, cfg["confidence"],
                                        cfg["min_sample"]),
                    "rejected": wilson(sum(1 for o in group if o.status == "rejected"), n, cfg["confidence"],
                                       cfg["min_sample"])}
    out["share_beyond"] = wilson(out["beyond"]["drafted"], len(rows), cfg["confidence"], cfg["min_sample"])
    return out


# -- 3. diagnosis --------------------------------------------------------------------
def _snapshot_at(session: Session, asset_id, when: datetime) -> DiagnosisSnapshot | None:
    return session.execute(
        select(DiagnosisSnapshot).where(DiagnosisSnapshot.asset_id == asset_id,
                                        DiagnosisSnapshot.taken_at <= when)
        .order_by(DiagnosisSnapshot.taken_at.desc()).limit(1)).scalars().first()


def _diagnosis(session: Session, cfg: dict, causes_cfg: dict | None) -> dict:
    causes = (causes_cfg or {}).get("causes") or {}
    cause_of_barrier = {b: cid for cid, spec in causes.items() for b in (spec.get("barriers") or [])}
    latest: dict = {}
    for s in session.execute(select(ScreeningCheck).order_by(ScreeningCheck.checked_at)).scalars():
        latest[s.asset_id] = s
    hits, n, misses, no_snapshot, open_ = 0, 0, [], 0, 0
    engine_ok, engine_n = 0, 0
    for asset_id, s in latest.items():
        if s.reason_source in ("engine_confirmed", "corrected"):
            engine_n += 1
            engine_ok += 1 if s.reason_source == "engine_confirmed" else 0
        reason = s.inactivity_reason
        if reason in ("unknown", "other", "", None):
            open_ += 1
            continue
        snap = _snapshot_at(session, asset_id, s.checked_at)
        if snap is None:
            no_snapshot += 1
            continue
        f = snap.findings or {}
        cause = reason if reason in causes else cause_of_barrier.get(reason)
        hit = f.get(reason) == "indicated" or (cause is not None and f.get(f"cause:{cause}") == "indicated")
        n += 1
        if hit:
            hits += 1
        else:
            a = session.get(Asset, asset_id)
            misses.append({"asset_id": str(asset_id), "title": a.title if a else "?", "reason": reason,
                           "snapshot": snap.taken_at.date().isoformat()})
    return {"flagged_before": wilson(hits, n, cfg["confidence"], cfg["min_sample"]),
            "tto_kept_engine_reason": wilson(engine_ok, engine_n, cfg["confidence"], cfg["min_sample"]),
            "misses": misses, "no_snapshot": no_snapshot, "open": open_}


# -- 4. ranking ----------------------------------------------------------------------
def _latest_outcomes(session: Session) -> dict:
    out: dict = {}
    for o in session.execute(select(AssetOutcome).order_by(AssetOutcome.recorded_at)).scalars():
        out[o.asset_id] = o
    return out


def _ranking(session: Session, cfg: dict, recal_cfg) -> dict:
    good_set, bad_set = set(recal_cfg.good_outcomes), set(recal_cfg.bad_outcomes)
    pr_good, pr_bad, vs_good, vs_bad = [], [], [], []
    pos = {"k": 0, "n": 0}
    neg = {"k": 0, "n": 0}
    for asset_id, o in _latest_outcomes(session).items():
        val = o.outcome.value
        if val not in good_set and val not in bad_set:
            continue
        is_good = val in good_set
        snap = session.execute(
            select(DiagnosisSnapshot).where(DiagnosisSnapshot.asset_id == asset_id,
                                            DiagnosisSnapshot.taken_at <= o.recorded_at)
            .order_by(DiagnosisSnapshot.taken_at.desc())).scalars()
        snap = next((s for s in snap if (s.findings or {}).get("priority:recommendation")), None)
        if snap is not None:
            f = snap.findings
            if f.get("priority:score"):
                (pr_good if is_good else pr_bad).append(float(f["priority:score"]))
            rec = f.get("priority:recommendation")
            if rec in cfg["positive_recommendations"]:
                pos["n"] += 1
                pos["k"] += 1 if is_good else 0
            elif rec in cfg["negative_recommendations"]:
                neg["n"] += 1
                neg["k"] += 0 if is_good else 1
        dec = session.execute(
            select(CommitteeDecision).where(CommitteeDecision.asset_id == asset_id,
                                            CommitteeDecision.decided_at <= o.recorded_at,
                                            CommitteeDecision.engine_score.is_not(None))
            .order_by(CommitteeDecision.decided_at.desc()).limit(1)).scalars().first()
        if dec is not None:
            (vs_good if is_good else vs_bad).append(float(dec.engine_score))
    kw = dict(confidence=cfg["confidence"], samples=cfg["bootstrap_samples"], seed=cfg["seed"],
              min_sample=cfg["min_sample"])
    agree = [d for d in session.execute(select(CommitteeDecision)).scalars() if d.engine_path and d.path]
    return {
        "priority_auc": auc_interval(pr_good, pr_bad, **kw),
        "ventureability_auc": auc_interval(vs_good, vs_bad, **kw),
        "advance_ended_well": wilson(pos["k"], pos["n"], cfg["confidence"], cfg["min_sample"]),
        "park_release_ended_badly": wilson(neg["k"], neg["n"], cfg["confidence"], cfg["min_sample"]),
        "committee_agreement": wilson(sum(1 for d in agree if d.engine_path == d.path), len(agree),
                                      cfg["confidence"], cfg["min_sample"]),
    }


# -- 5. speed ------------------------------------------------------------------------
def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _speed(session: Session, now: datetime) -> dict:
    first: dict = {}
    for v in session.execute(select(NeedValidation).where(
            NeedValidation.outcome == NeedOutcome.need_confirmed,
            NeedValidation.company_confirmed.is_(True))).scalars():
        when = (datetime.combine(v.interview_date, time(), tzinfo=timezone.utc) if v.interview_date
                else _aware(v.recorded_at))
        if v.asset_id not in first or when < first[v.asset_id]:
            first[v.asset_id] = when
    reached, waiting = [], []
    for a in session.execute(select(Asset)).scalars():
        start = _aware(a.created_at)
        if a.id in first:
            reached.append(max(0, (first[a.id] - start).days))
        else:
            waiting.append(max(0, (now - start).days))

    def q(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))] if xs else None

    return {"reached": len(reached), "waiting": len(waiting),
            "median_days": median(reached) if reached else None,
            "q1_days": q(reached, 0.25), "q3_days": q(reached, 0.75),
            "waiting_median_days": median(waiting) if waiting else None}


# -- entry points --------------------------------------------------------------------
CAVEATS = [
    "Numbers describe what happened in this instance's records; a small portfolio gives wide intervals.",
    "If people acted on the Engine's suggestion, outcomes are not independent of it: agreement partly "
    "measures people following the Engine.",
    "Only records frozen before an outcome are compared with it (diagnosis snapshots, decision "
    "snapshots); nothing is recomputed after the fact.",
    "Weights must be fixed before they are judged on the same cases: calibrate on one set, check on another.",
]


def measure_usefulness(session: Session, *, cfg: dict, recal_cfg, causes_cfg: dict | None = None,
                       now: datetime | None = None) -> Usefulness:
    now = now or datetime.now(timezone.utc)
    companies, note = _companies(session, cfg)
    return Usefulness(
        computed_at=now, config=cfg, companies=companies, companies_note=note,
        matches=_matches(session, cfg), applications=_applications(session, cfg),
        diagnosis=_diagnosis(session, cfg, causes_cfg), ranking=_ranking(session, cfg, recal_cfg),
        speed=_speed(session, now), caveats=list(CAVEATS), need_sources=_need_sources(session, cfg))


def usefulness_from_dir(session: Session, config_dir: str = "config") -> Usefulness:
    from .causes import load_causes_config
    from .config import load_recalibration_config

    return measure_usefulness(
        session, cfg=load_usefulness_config(f"{config_dir}/usefulness.yaml"),
        recal_cfg=load_recalibration_config(f"{config_dir}/recalibration.yaml"),
        causes_cfg=load_causes_config(f"{config_dir}/causes.yaml"))
