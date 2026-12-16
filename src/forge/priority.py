"""Prioritisation that tells assets apart (reliability plan T30).

The ventureability score ranks on market signals that many assets share. This module
adds what distinguishes ONE asset from the next — the asset-level factors gathered in
T25–T29 — and turns them into a proposal:

    Advance · Investigate · Park · Release candidate

with the reason and the single most decisive missing piece of information (the unknown
factor that could flip the recommendation, heaviest first).

Transparent by construction (rule 2): eight factors on [0, 1], config weights and values
(config/priority.yaml), a weighted mean over the KNOWN factors only, and fixed rules for
the recommendation. An unknown factor is never scored — it lowers the coverage, and low
coverage means "Investigate", not a confident number. Each factor names the record it
comes from (rule 1). The committee decides; this only proposes.

The portfolio view answers "given capacity N, which N — and why is each one in and the
next one out?".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

FACTORS = {
    "performance_gap": "Performance vs requirement",
    "prototype": "Prototype",
    "rights_clarity": "Rights clarity",
    "residual_life": "Residual life",
    "team": "Team",
    "surmountability": "Causes surmountable",
    "companies": "Sourced companies",
    "market_signals": "Market signals",
}
RECOMMENDATIONS = ("advance", "investigate", "park", "release")
_TIER = {r: i for i, r in enumerate(RECOMMENDATIONS)}


class PriorityConfigError(ValueError):
    pass


def load_priority_config(path: str | Path = "config/priority.yaml") -> dict:
    from .config import _read_yaml

    data = dict(_read_yaml(str(path)) or {})
    w = data.get("weights") or {}
    if set(w) != set(FACTORS):
        raise PriorityConfigError(f"priority weights must name exactly {sorted(FACTORS)}")
    if any(float(v) < 0 for v in w.values()) or abs(sum(float(v) for v in w.values()) - 1.0) > 1e-6:
        raise PriorityConfigError("priority weights must be non-negative and sum to 1.0")
    rec = data.get("recommendation") or {}
    for k in ("min_coverage", "advance_at", "park_below", "release_below", "release_if_residual_below",
              "tie_margin"):
        if k not in rec:
            raise PriorityConfigError(f"priority recommendation.{k} is missing")
    if not (rec["release_below"] <= rec["park_below"] <= rec["advance_at"]):
        raise PriorityConfigError("need release_below <= park_below <= advance_at")
    if set(data.get("checks") or {}) != set(FACTORS):
        raise PriorityConfigError("every factor needs its check (what to ask to fill it)")
    return data


@dataclass
class Factor:
    name: str
    label: str
    value: float | None  # None = unknown (not scored)
    basis: str  # the record it comes from, or what is missing
    by: str = "engine"
    applicable: bool = True  # e.g. residual life does not apply to a thesis
    plain: str | None = None  # the basis in plain words for the pages (basis stays the record pointer)

    @property
    def known(self) -> bool:
        return self.applicable and self.value is not None

    @property
    def says(self) -> str:
        """What a person reads: the plain wording, else the basis without its record pointer."""
        return self.plain or self.basis.split(" ← ")[0]


@dataclass
class Priority:
    asset_id: object
    title: str
    factors: list[Factor]
    score: float | None
    coverage: float
    recommendation: str
    label: str
    reason: str
    decisive: dict | None  # {factor, label, check, flips, anchor}
    confirmed_needs: int = 0
    headline: str = ""  # why this recommendation, in plain words
    strong: list = field(default_factory=list)  # up to two best known factors
    weak: Factor | None = None  # the weakest known factor below 0.5
    stage: str | None = None
    notes: list[str] = field(default_factory=list)

    def factor(self, name: str) -> Factor:
        return next(f for f in self.factors if f.name == name)


# -- the eight factors -------------------------------------------------------------
@dataclass
class PriorityInputs:
    asset: object
    diagnosis: object  # diagnosis.Diagnosis
    causes: object  # causes.CauseDiagnosis
    cause_inputs: object  # causes.CauseInputs (facts, opportunities, fits, screening)
    trl: object = None  # InventorTrlCheck
    market_pull: tuple[float, str] | None = None  # (value, evidence)
    companies: dict = field(default_factory=dict)  # name -> (kind, pointer)
    residual_years: tuple[float, str] | None = None  # (years, pointer); None = unknown
    residual_applicable: bool = True


def _barrier(diag, bid: str) -> str | None:
    f = next((b for b in diag.findings if b.barrier == bid), None)
    return f.status.value if f else None


def _performance_gap(inp: PriorityInputs, v: dict) -> Factor:
    best = None
    for opp, gap in inp.cause_inputs.opportunities:
        req = opp.requirement or {}
        if opp.status != "active" or req.get("status") != "sourced" or gap.get("status") not in ("meets", "short"):
            continue
        if best is None or (gap["status"] == "meets" and best[1]["status"] != "meets"):
            best = (opp, gap)
    if best is None:
        return Factor("performance_gap", FACTORS["performance_gap"], None,
                      "no application has a sourced requirement compared with a demonstrated performance")
    opp, gap = best
    return Factor("performance_gap", FACTORS["performance_gap"], v[gap["status"]],
                  f"{opp.application}: {gap['text']}", (opp.requirement or {}).get("by", "engine"))


def _prototype(inp: PriorityInputs, v: dict, words: list[str]) -> Factor:
    name, label = "prototype", FACTORS["prototype"]
    for f, doc in inp.cause_inputs.facts:
        if f.fact_type not in ("performance", "prototype"):
            continue
        blob = " ".join([f.statement, f.quote, (f.details or {}).get("conditions", "")]).lower()
        if any(w in blob for w in words):
            src = doc or "a confidential document"
            text = f"tested outside the lab — {f.statement} ({src})" if doc else f"tested outside the lab ({src})"
            return Factor(name, label, v["outside_lab"], text, f.created_by)
    ev = (inp.trl.evidence or {}) if inp.trl is not None else {}
    if ev.get("real_case_tested"):
        return Factor(name, label, v["outside_lab"], "the inventor reports a real case tested (TRL check)",
                      inp.trl.recorded_by)
    proto = next(((f, doc) for f, doc in inp.cause_inputs.facts if f.fact_type == "prototype"), None)
    if proto:
        f, doc = proto
        return Factor(name, label, v["prototype"],
                      f"prototype in the dossier — {f.statement} ({doc})" if doc else
                      "prototype in the dossier (a confidential document)", f.created_by)
    if ev.get("prototype"):
        return Factor(name, label, v["prototype"], "the inventor reports a working prototype (TRL check)",
                      inp.trl.recorded_by)
    if ev.get("simulation_only"):
        return Factor(name, label, v["simulation_only"], "the inventor reports simulation-only evidence (TRL check)",
                      inp.trl.recorded_by)
    return Factor(name, label, None, "no prototype or test in the dossier and no inventor TRL check")


def _rights(inp: PriorityInputs, v: dict) -> Factor:
    name, label = "rights_clarity", FACTORS["rights_clarity"]
    s = inp.cause_inputs.screening
    encumbered = _barrier(inp.diagnosis, "encumbrance") == "indicated"
    if s is not None and s.rights_status in ("clear", "restricted", "co_ownership_unresolved"):
        if s.rights_status == "clear" and encumbered:
            return Factor(name, label, v["encumbered"], "TTO: rights clear, but an encumbrance is on record",
                          s.checked_by)
        return Factor(name, label, v[s.rights_status], f"TTO screening: rights {s.rights_status.replace('_', ' ')}",
                      s.checked_by)
    if encumbered:
        return Factor(name, label, v["encumbered"], "an encumbrance is on the asset record (not yet screened)")
    if _barrier(inp.diagnosis, "fragmented_ownership") == "indicated":
        return Factor(name, label, v["co_ownership_unresolved"], "co-owners on the asset record (not yet screened)")
    return Factor(name, label, None, "rights not screened by the TTO yet")


def _residual(inp: PriorityInputs, full: float) -> Factor:
    name, label = "residual_life", FACTORS["residual_life"]
    if not inp.residual_applicable:
        return Factor(name, label, None, "not a patent — no protection term", applicable=False)
    if inp.residual_years is None:
        return Factor(name, label, None, "no filing or priority date stored")
    years, pointer = inp.residual_years
    return Factor(name, label, round(max(0.0, min(years / full, 1.0)), 3),
                  f"~{max(years, 0):.1f} years of protection left ← {pointer}")


def _team(inp: PriorityInputs, v: dict) -> Factor:
    name, label = "team", FACTORS["team"]
    s = inp.cause_inputs.screening
    if s is not None and s.know_how_holder:
        return Factor(name, label, v["named"], f"TTO screening: know-how held by {s.know_how_holder}", s.checked_by)
    st = _barrier(inp.diagnosis, "team_engagement")
    if st == "indicated":
        return Factor(name, label, v["engagement_barrier"], "rule: the inventors' engagement is in doubt")
    if st == "clear":
        return Factor(name, label, v["engaged"], "rule: the inventors' engagement is on record")
    return Factor(name, label, None, "no know-how holder named")


def _surmountable(inp: PriorityInputs, v: dict) -> Factor:
    name, label = "surmountability", FACTORS["surmountability"]
    causes = [c for c in inp.causes.causes if c.cause != "information_gap"]
    known = [c for c in causes if c.status != "unknown"]
    if not known:
        return Factor(name, label, None, "no cause has evidence either way yet")
    ind = [c for c in causes if c.status == "indicated"]
    structural = [c for c in ind if c.nature == "structural"]
    if structural:
        return Factor(name, label, v["structural"],
                      "structural cause indicated: " + ", ".join(c.label.lower() for c in structural))
    if ind:
        return Factor(name, label, v["surmountable_only"],
                      "indicated causes are surmountable: " + ", ".join(c.label.lower() for c in ind))
    return Factor(name, label, v["nothing_indicated"], f"no cause indicated ({len(known)} of {len(causes)} known)")


def _companies(inp: PriorityInputs, cfg: dict) -> Factor:
    name, label = "companies", FACTORS["companies"]
    if not inp.companies:
        return Factor(name, label, None, "no company named yet (lists or discovery not run)")
    pts = {k: float(cfg[k]) for k in ("confirmed_need", "graph_tie", "public_source")}
    kinds = [k for k, _ in inp.companies.values()]
    total = sum(pts[k] for k in kinds)
    parts = [f"{kinds.count(k)} {k.replace('_', ' ')}" for k in ("confirmed_need", "graph_tie", "public_source")
             if kinds.count(k)]
    words = {"confirmed_need": "confirmed a need", "graph_tie": "already known to the university",
             "public_source": "found in public sources"}
    plain = f"{len(kinds)} compan{'y' if len(kinds) == 1 else 'ies'}: " + ", ".join(
        f"{kinds.count(k)} {words[k]}" for k in ("confirmed_need", "graph_tie", "public_source") if kinds.count(k))
    return Factor(name, label, round(min(total / float(cfg["reference"]), 1.0), 3),
                  f"{len(kinds)} compan{'y' if len(kinds) == 1 else 'ies'}: " + ", ".join(parts), plain=plain)


def _market(inp: PriorityInputs) -> Factor:
    if inp.market_pull is None:
        return Factor("market_signals", FACTORS["market_signals"], None, "market pull not measured (no score)")
    from .scoring import describe_market_pull

    value, ev = inp.market_pull
    return Factor("market_signals", FACTORS["market_signals"], round(float(value), 3),
                  f"market_pull dimension ← {ev[:160]}", plain=describe_market_pull(ev))


def factors_of(inp: PriorityInputs, cfg: dict, *, outside_lab_words: list[str]) -> list[Factor]:
    v = cfg["values"]
    return [
        _performance_gap(inp, v["performance_gap"]),
        _prototype(inp, v["prototype"], [w.lower() for w in outside_lab_words]),
        _rights(inp, v["rights_clarity"]),
        _residual(inp, float(v["residual_life_full_years"])),
        _team(inp, v["team"]),
        _surmountable(inp, v["surmountability"]),
        _companies(inp, v["companies"]),
        _market(inp),
    ]


# -- score, recommendation, decisive missing piece ---------------------------------
def _score(factors: list[Factor], weights: dict) -> tuple[float | None, float]:
    applicable = [f for f in factors if f.applicable]
    total_w = sum(float(weights[f.name]) for f in applicable) or 1.0
    known = [f for f in applicable if f.value is not None]
    kw = sum(float(weights[f.name]) for f in known)
    coverage = round(kw / total_w, 3)
    if not kw:
        return None, coverage
    return round(sum(float(weights[f.name]) * f.value for f in known) / kw, 3), coverage


def _recommend(factors: list[Factor], cfg: dict, confirmed: int) -> tuple[str, str, float | None, float, str]:
    """(recommendation, reason with the thresholds, score, coverage, headline in plain words)."""
    rec = cfg["recommendation"]
    score, coverage = _score(factors, cfg["weights"])
    by = {f.name: f for f in factors}
    structural = by["surmountability"].known and by["surmountability"].value <= \
        cfg["values"]["surmountability"]["structural"]
    res = by["residual_life"]
    if res.known and res.value < rec["release_if_residual_below"] and not confirmed:
        left = res.basis.split(' ←')[0]
        return "release", f"little protection left ({left}) and no company confirmed a need", score, coverage, \
            f"Little protection left ({left.replace(' of protection left', '')}) and no company has confirmed a need."
    if coverage < rec["min_coverage"] or score is None:
        return "investigate", (f"only {coverage:.0%} of the factor weight is known — too little to rank; "
                               "fill the missing pieces first"), score, coverage, \
            f"Too little is known to rank it: only {coverage:.0%} of the factors have a record."
    if score < rec["release_below"] and not confirmed:
        return "release", f"priority {score:.2f} is below {rec['release_below']:.2f} and no company confirmed a need", \
            score, coverage, f"Weak on what is known ({score:.2f}) and no company has confirmed a need."
    if score < rec["park_below"]:
        return "park", f"priority {score:.2f} is below {rec['park_below']:.2f}", score, coverage, \
            f"Weak on what is known ({score:.2f}, below the {rec['park_below']:.2f} bar)."
    if score >= rec["advance_at"] and not structural:
        return "advance", f"priority {score:.2f} at or above {rec['advance_at']:.2f} with no structural cause", \
            score, coverage, f"Strong on what is known ({score:.2f}) and nothing structural in the way."
    if score >= rec["advance_at"]:
        cause = by['surmountability'].basis.split(': ', 1)[-1]
        return "investigate", f"priority {score:.2f} is high but a structural cause is indicated ({cause})", \
            score, coverage, f"Strong on what is known ({score:.2f}), but a structural cause is indicated: {cause}."
    return "investigate", f"priority {score:.2f} is between {rec['park_below']:.2f} and {rec['advance_at']:.2f}", \
        score, coverage, f"In between on what is known ({score:.2f}) — worth a closer look before deciding."


def _decisive(factors: list[Factor], cfg: dict, confirmed: int, current: str) -> dict | None:
    """The unknown factor whose answer could change the recommendation (heaviest first)."""
    unknown = sorted([f for f in factors if f.applicable and f.value is None],
                     key=lambda f: -float(cfg["weights"][f.name]))
    if not unknown:
        return None
    for f in unknown:
        outcomes = set()
        for probe in (0.0, 1.0):
            trial = [Factor(x.name, x.label, probe if x.name == f.name else x.value, x.basis,
                            applicable=x.applicable) for x in factors]
            outcomes.add(_recommend(trial, cfg, confirmed)[0])
        if outcomes != {current}:
            alts = " or ".join(cfg["labels"][o] for o in RECOMMENDATIONS if o in outcomes and o != current)
            return {"factor": f.name, "label": f.label, "check": cfg["checks"][f.name], "flips": True,
                    "anchor": ANCHORS.get(f.name, "priority"),
                    "why": f"on its own it could turn the recommendation into {alts}"}
    f = unknown[0]
    return {"factor": f.name, "label": f.label, "check": cfg["checks"][f.name], "flips": False,
            "anchor": ANCHORS.get(f.name, "priority"),
            "why": "the heaviest unknown factor; on its own it would not change the recommendation"}


# Where on the asset page each missing factor is filled in.
ANCHORS = {"performance_gap": "opportunities", "prototype": "dossier", "rights_clarity": "step",
           "residual_life": "facts", "team": "step", "surmountability": "why", "companies": "companies",
           "market_signals": "grounding"}


def prioritise(inp: PriorityInputs, cfg: dict, *, outside_lab_words: list[str]) -> Priority:
    factors = factors_of(inp, cfg, outside_lab_words=outside_lab_words)
    confirmed = len(inp.cause_inputs.fits)
    rec, why, score, coverage, headline = _recommend(factors, cfg, confirmed)
    known = sorted([f for f in factors if f.known], key=lambda f: -f.value)
    parts = [why]
    weak = [f for f in known[::-1] if f.value < 0.5][:1]
    if known:
        parts.append("strongest: " + "; ".join(f"{f.label.lower()} ({f.basis})" for f in known[:2]))
        if weak:
            parts.append(f"weakest: {weak[0].label.lower()} ({weak[0].basis})")
    return Priority(asset_id=inp.asset.id, title=inp.asset.title, factors=factors, score=score, coverage=coverage,
                    recommendation=rec, label=cfg["labels"][rec], reason=" · ".join(parts),
                    decisive=_decisive(factors, cfg, confirmed, rec), confirmed_needs=confirmed,
                    headline=headline, strong=known[:2], weak=weak[0] if weak else None)


# -- reading the store -------------------------------------------------------------
def _companies_of(session: Session, asset_id, fits) -> dict:
    from .db.models import CompanyCandidate, NeedHypothesis, Relationship

    out: dict = {}
    for v in fits:
        out[v.company.name.lower()] = ("confirmed_need", f"need_validation:{v.id}")
    hyps = list(session.execute(select(NeedHypothesis).where(NeedHypothesis.asset_id == asset_id)).scalars())
    tied = {r.company_id for r in session.execute(select(Relationship).where(
        Relationship.company_id.in_({h.company_id for h in hyps}))).scalars()} if hyps else set()
    for h in hyps:
        key = h.company.name.lower()
        if key not in out:
            out[key] = ("graph_tie" if h.company_id in tied else "public_source", f"need_hypothesis:{h.id}")
    for c in session.execute(select(CompanyCandidate).where(
            CompanyCandidate.asset_id == asset_id, CompanyCandidate.status == "candidate")).scalars():
        out.setdefault(c.name.lower(), ("public_source", f"company_candidate:{c.id}"))
    return out


def gather(session: Session, asset, diagnosis, causes, cause_inputs, *, patent_term_years: float,
           today: date | None = None) -> PriorityInputs:
    from .db.models import AssetType
    from .dormancy import PATENT_AGE_DATE_KEYS, _first_date, _years_between
    from .repository import get_score
    from .validation import latest_trl_check

    today = today or date.today()
    residual, applicable = None, asset.asset_type is AssetType.patent
    if applicable:
        start, key = _first_date(asset.key_dates, PATENT_AGE_DATE_KEYS)
        if start is not None:
            residual = (patent_term_years - _years_between(start, today),
                        f"asset.key_dates.{key}={start.isoformat()}")
    market = None
    score = get_score(session, asset.id)
    if score is not None:
        dim = next((d for d in (score.dimensions or []) if d.get("dimension") == "market_pull"), None)
        if dim and dim.get("value") is not None:
            market = (dim["value"], dim.get("rationale") or "asset_score")
    return PriorityInputs(asset=asset, diagnosis=diagnosis, causes=causes, cause_inputs=cause_inputs,
                          trl=latest_trl_check(session, asset.id), market_pull=market,
                          companies=_companies_of(session, asset.id, cause_inputs.fits),
                          residual_years=residual, residual_applicable=applicable)


def priority_for(session: Session, asset, *, diagnosis_cfgs: dict, causes_cfg: dict, cfg: dict,
                 may_see=None, today: date | None = None) -> Priority:
    from .causes import diagnose_causes
    from .causes import gather as gather_causes
    from .diagnosis import diagnose_asset

    diagnosis = diagnose_asset(session, asset, **diagnosis_cfgs)
    ci = gather_causes(session, asset, diagnosis, may_see=may_see)
    causes = diagnose_causes(ci, causes_cfg)
    inp = gather(session, asset, diagnosis, causes, ci,
                 patent_term_years=diagnosis_cfgs["cfg"].patent_term_years, today=today)
    return prioritise(inp, cfg, outside_lab_words=causes_cfg.get("outside_lab_words", []))


# -- the portfolio shortlist -------------------------------------------------------
@dataclass
class Shortlist:
    capacity: int
    rows: list[Priority]  # ranked
    first_out: Priority | None
    first_out_why: str | None
    excluded: int


def _order_key(min_coverage: float):
    def key(p: Priority):
        # within a tier, an asset with enough known to rank comes before one that is mostly unknown:
        # a priority computed on 30% of the factors does not outrank one computed on 75%
        enough = p.coverage >= min_coverage and p.score is not None
        return (_TIER[p.recommendation], not enough, -(p.score if p.score is not None else -1), -p.coverage,
                p.title or "")
    return key


def rank(priorities: list[Priority], cfg: dict, capacity: int) -> Shortlist:
    """Rank by recommendation, then priority, then coverage; explain the cut at ``capacity``."""
    min_cov = float(cfg["recommendation"]["min_coverage"])
    ranked = sorted(priorities, key=_order_key(min_cov))
    margin = float(cfg["recommendation"]["tie_margin"])
    for i, p in enumerate(ranked):
        p.notes = []
        if i + 1 < len(ranked):
            nxt = ranked[i + 1]
            both_ranked = min(p.coverage, nxt.coverage) >= min_cov
            if (nxt.recommendation == p.recommendation and p.score is not None and nxt.score is not None
                    and both_ranked and abs(p.score - nxt.score) < margin):
                p.notes.append(f"too close to call with {nxt.title} ({p.score:.2f} vs {nxt.score:.2f})")
    first_out = why = None
    if 0 < capacity < len(ranked):
        last_in, first_out = ranked[capacity - 1], ranked[capacity]
        why = _cut_reason(last_in, first_out, margin, min_cov)
    return Shortlist(capacity=capacity, rows=ranked, first_out=first_out, first_out_why=why, excluded=0)


def _cut_reason(last_in: Priority, out: Priority, margin: float, min_cov: float = 0.0) -> str:
    if last_in.recommendation != out.recommendation:
        return (f"{out.title} is {out.label} ({out.reason.split(' · ')[0]}), "
                f"while {last_in.title}, the last one in, is {last_in.label}.")
    if out.coverage < min_cov <= last_in.coverage or (out.score is None and last_in.score is not None):
        return (f"{out.title} has too little known to rank (coverage {out.coverage:.0%} vs "
                f"{last_in.coverage:.0%} for {last_in.title}) — fill its missing pieces before comparing.")
    if last_in.score is None or out.score is None:
        return f"{out.title} has less known about it (coverage {out.coverage:.0%} vs {last_in.coverage:.0%})."
    if abs(last_in.score - out.score) < margin:
        return (f"Too close to call: {out.title} {out.score:.2f} vs {last_in.title} {last_in.score:.2f} "
                f"(less than {margin:.2f} apart) — a person should choose between them.")
    a, b = {f.name: f for f in last_in.factors}, {f.name: f for f in out.factors}
    diffs = sorted(((a[n].value - b[n].value, a[n].label) for n in a
                    if a[n].known and b[n].known and a[n].value > b[n].value), reverse=True)
    weaker = f"; weaker on {diffs[0][1].lower()}" if diffs else ""
    return f"{out.title}: priority {out.score:.2f} vs {last_in.score:.2f} for {last_in.title}{weaker}."


def portfolio_priorities(session: Session, *, diagnosis_cfgs: dict, causes_cfg: dict, cfg: dict,
                         capacity: int | None = None, today: date | None = None) -> Shortlist:
    from .db.models import Asset
    from .workflow import get_stage

    capacity = int(capacity if capacity is not None else cfg.get("default_capacity", 5))
    excluded = set(cfg.get("exclude_stages") or [])
    out, skipped = [], 0
    for asset in session.execute(select(Asset).order_by(Asset.created_at)).scalars():
        stage = get_stage(session, asset.id)
        if stage in excluded:
            skipped += 1
            continue
        p = priority_for(session, asset, diagnosis_cfgs=diagnosis_cfgs, causes_cfg=causes_cfg, cfg=cfg, today=today)
        p.stage = stage
        out.append(p)
    sl = rank(out, cfg, max(capacity, 0))
    sl.excluded = skipped
    return sl
