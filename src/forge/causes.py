"""Dormancy diagnosis on ten causes (reliability plan T29).

The barrier rules (diagnosis.py) answer narrow questions — is the patent life short, is
market pull weak. A committee asks a broader one: WHY has this asset not moved? This
module answers it on ten causes — technical, economic, market, application, IP, team,
timing, visibility, resources and the information gap — and for each gives:

* **evidence for** and **evidence against**, each a pointer to something stored: a
  barrier finding, a dossier fact (with its quote), an opportunity's gap, an interview,
  the TTO's screening — and who stated it (Engine, record or a person);
* **context**: facts that bear on the cause but do not decide it (a cost, a rights
  fact, a feedback event);
* a **confidence** computed by a fixed rule (config/causes.yaml), never by a model;
* whether the cause is **surmountable or structural**;
* the **check** that would settle it.

A cause with no evidence either way is UNKNOWN — an information gap. The tenth cause
counts those gaps: "we do not know enough" is a legitimate diagnosis and is shown, not
hidden. Absence of a record is never read as evidence (e.g. no recorded outreach does not
prove the asset was never shown to companies). Like every diagnosis it is a hypothesis
for people to confirm (rule 4); TRL is read only from the inventor (rule 5).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .diagnosis import Diagnosis, Finding

INFORMATION_GAP = "information_gap"


@dataclass
class Item:
    text: str
    by: str = "engine"  # engine | record | person name
    weight: int = 1


@dataclass
class CauseFinding:
    cause: str
    label: str
    status: str  # indicated | not_indicated | contested | unknown
    confidence: str  # high | medium | low | none
    nature: str  # surmountable | structural
    check: str
    evidence_for: list[Item] = field(default_factory=list)
    evidence_against: list[Item] = field(default_factory=list)
    context: list[Item] = field(default_factory=list)
    person_stated: bool = False


@dataclass
class CauseDiagnosis:
    causes: list[CauseFinding]

    def by_status(self, status: str) -> list[CauseFinding]:
        return [c for c in self.causes if c.status == status]

    @property
    def unknown_count(self) -> int:
        return sum(1 for c in self.causes if c.cause != INFORMATION_GAP and c.status == "unknown")

    @property
    def leading(self) -> list[CauseFinding]:
        """Indicated causes, most confident first (config order breaks ties)."""
        rank = {"high": 0, "medium": 1, "low": 2, "none": 3}
        return sorted([c for c in self.causes if c.status == "indicated" and c.cause != INFORMATION_GAP],
                      key=lambda c: rank[c.confidence])

    def statuses(self) -> dict[str, str]:
        return {f"cause:{c.cause}": c.status for c in self.causes}


def load_causes_config(path: str | Path = "config/causes.yaml") -> dict:
    from .config import _read_yaml

    data = dict(_read_yaml(str(path)) or {})
    causes = data.get("causes") or {}
    if INFORMATION_GAP not in causes or len(causes) != 10:
        raise ValueError("config/causes.yaml must define ten causes including 'information_gap'")
    for cid, spec in causes.items():
        if spec.get("nature") not in ("surmountable", "structural"):
            raise ValueError(f"cause {cid}: nature must be surmountable or structural")
        if not spec.get("check"):
            raise ValueError(f"cause {cid}: every cause needs the check that would settle it")
    return data


@dataclass
class CauseInputs:
    """What the causes read — all stored already (built by ``gather``)."""

    diagnosis: Diagnosis
    facts: list = field(default_factory=list)  # [(DossierFact, doc title or None if hidden)]
    opportunities: list = field(default_factory=list)  # [(Opportunity, gap dict)]
    fits: list = field(default_factory=list)  # company-confirmed NeedValidation rows
    screening: object = None
    has_applications: bool = False


def _confidence(weight: int, cfg: dict) -> str:
    return "high" if weight >= int(cfg.get("high_weight", 2)) else "medium"


def _judge(f: CauseFinding, cfg: dict) -> CauseFinding:
    wf = sum(i.weight for i in f.evidence_for)
    wa = sum(i.weight for i in f.evidence_against)
    if not wf and not wa:
        f.status, f.confidence = "unknown", "none"
    elif wf and wa:
        f.status, f.confidence = "contested", "low"
    elif wf:
        f.status, f.confidence = "indicated", _confidence(wf, cfg)
    else:
        f.status, f.confidence = "not_indicated", _confidence(wa, cfg)
    return f


def _barrier_items(diag: Diagnosis, barrier_ids: list[str]) -> tuple[list[Item], list[Item]]:
    pro, con = [], []
    for b in diag.findings:
        if b.barrier not in barrier_ids:
            continue
        pointer = f" ← {'; '.join(b.evidence)}" if b.evidence else ""
        if b.status is Finding.indicated:
            pro.append(Item(f"{b.label}: {b.detail}{pointer}", "engine"))
        elif b.status is Finding.clear:
            con.append(Item(f"Rule “{b.label}” is clear: {b.detail}{pointer}", "engine"))
    return pro, con


def _fact(f, label: str | None) -> str:
    """A dossier fact with its quote; ``label`` None = from a document the viewer may not see."""
    if label is None:
        return "a fact recorded in a confidential document"
    return f"{f.statement} — “{f.quote}” ({label})"


def diagnose_causes(inp: CauseInputs, cfg: dict, *, barrier_to_cause: dict[str, str] | None = None) -> CauseDiagnosis:
    causes_cfg = cfg["causes"]
    words = [w.lower() for w in cfg.get("outside_lab_words", [])]
    person_w = int(cfg.get("person_weight", 2))
    barrier_to_cause = barrier_to_cause or {b: cid for cid, spec in causes_cfg.items()
                                            for b in spec.get("barriers") or []}
    out: dict[str, CauseFinding] = {}
    for cid, spec in causes_cfg.items():
        out[cid] = CauseFinding(cause=cid, label=spec.get("label", cid), status="unknown", confidence="none",
                                nature=spec["nature"], check=spec["check"])
        pro, con = _barrier_items(inp.diagnosis, spec.get("barriers") or [])
        out[cid].evidence_for += pro
        out[cid].evidence_against += con
        if any(b.barrier in (spec.get("structural_if") or []) and b.status is Finding.indicated
               for b in inp.diagnosis.findings):
            out[cid].nature = "structural"

    def facts(ftype: str):
        return [(f, lbl) for f, lbl in inp.facts if f.fact_type == ftype]

    def events(*kinds: str):
        return [(f, lbl) for f, lbl in facts("history_event") if (f.details or {}).get("event_type") in kinds]

    # technical — limits for; field tests against; the requirement gap either way (sourced only)
    t = out.get("technical")
    if t:
        for f, lbl in facts("limit"):
            t.evidence_for.append(Item("Stated limit: " + _fact(f, lbl), f.created_by))
        for f, lbl in facts("performance") + facts("prototype"):
            blob = " ".join([f.statement, f.quote, (f.details or {}).get("conditions", "")]).lower()
            if any(w in blob for w in words):
                t.evidence_against.append(Item("Tested outside the lab: " + _fact(f, lbl), f.created_by))
        for opp, gap in inp.opportunities:
            req = opp.requirement or {}
            if req.get("status") != "sourced":
                if gap.get("status") in ("short", "meets"):
                    t.context.append(Item(f"{opp.application}: {gap['text']}", "engine"))
                continue
            if gap.get("status") == "short":
                t.evidence_for.append(Item(f"{opp.application}: {gap['text']}", req.get("by", "engine")))
            elif gap.get("status") == "meets":
                t.evidence_against.append(Item(f"{opp.application}: {gap['text']}", req.get("by", "engine")))
    # economic — cost facts are context
    e = out.get("economic")
    if e:
        e.context += [Item("Cost: " + _fact(f, lbl), f.created_by) for f, lbl in facts("cost")]
    # market — company-confirmed needs against; feedback is context
    m = out.get("market")
    if m:
        for v in inp.fits:
            m.evidence_against.append(Item(f"{v.company.name} confirmed the need in an interview"
                                           + (f" ({v.interview_date})" if v.interview_date else ""), v.validated_by,
                                           person_w))
        m.context += [Item("Feedback: " + _fact(f, lbl), f.created_by) for f, lbl in events("feedback")]
    # application — people's verdicts on the applications, sourced requirements met
    a = out.get("application")
    if a:
        for opp, gap in inp.opportunities:
            if opp.status == "rejected":
                a.evidence_for.append(Item(f"{opp.application} judged not credible: {opp.rejected_note}",
                                           opp.rejected_by or "person", person_w))
            elif (opp.requirement or {}).get("status") == "sourced" and gap.get("status") == "meets":
                a.evidence_against.append(Item(f"{opp.application}: a sourced requirement the asset meets",
                                               (opp.requirement or {}).get("by", "engine")))
        active = [o for o, _ in inp.opportunities if o.status == "active"]
        if inp.has_applications and active and not any((o.requirement or {}).get("status") == "sourced"
                                                       for o in active):
            a.context.append(Item(f"No application has a sourced requirement yet ({len(active)} with "
                                  "assumptions only)", "engine"))
    # IP — the TTO's rights check
    ip = out.get("ip")
    s = inp.screening
    if ip:
        if s is not None and s.rights_status in ("co_ownership_unresolved", "restricted"):
            ip.evidence_for.append(Item(f"TTO screening: rights {s.rights_status.replace('_', ' ')}",
                                        s.checked_by, person_w))
        elif s is not None and s.rights_status == "clear":
            ip.evidence_against.append(Item("TTO screening: rights clear", s.checked_by, person_w))
        ip.context += [Item("Rights: " + _fact(f, lbl), f.created_by) for f, lbl in facts("rights")]
    # team — the know-how holder named by the TTO
    tm = out.get("team")
    if tm:
        if s is not None and s.know_how_holder:
            tm.evidence_against.append(Item(f"TTO screening: know-how held by {s.know_how_holder}",
                                            s.checked_by, person_w))
        tm.context += [Item("Team: " + _fact(f, lbl), f.created_by) for f, lbl in facts("team")]
    # visibility — shown to companies (only positive records count; absence proves nothing)
    vis = out.get("visibility")
    if vis:
        for f, lbl in events("company_contacted", "licensing_attempt"):
            vis.evidence_against.append(Item("Shown to a company: " + _fact(f, lbl), f.created_by))
        if inp.fits:
            vis.evidence_against.append(Item(f"{len(inp.fits)} company interview(s) recorded", "record"))
    # resources — funding or development effort recorded
    r = out.get("resources")
    if r:
        for f, lbl in events("funding", "development"):
            r.evidence_against.append(Item("Resources were applied: " + _fact(f, lbl), f.created_by))
    # the TTO's own reason weighs as a person's statement on its cause
    if s is not None and s.inactivity_reason not in (None, "", "unknown", "other"):
        cid = s.inactivity_reason if s.inactivity_reason in out else barrier_to_cause.get(s.inactivity_reason)
        if cid in out and cid != INFORMATION_GAP:
            out[cid].evidence_for.append(Item(f"TTO screening names this as the reason ({s.inactivity_reason.replace('_', ' ')})",
                                              s.checked_by, person_w))
            out[cid].person_stated = True

    for cid, f in out.items():
        if cid != INFORMATION_GAP:
            _judge(f, cfg)
    gap = out.get(INFORMATION_GAP)
    if gap:
        unknown = [f for c, f in out.items() if c != INFORMATION_GAP and f.status == "unknown"]
        known = [f for c, f in out.items() if c != INFORMATION_GAP and f.status != "unknown"]
        gap.evidence_for = [Item(f"No evidence either way on: {u.label.lower()}", "engine") for u in unknown]
        gap.evidence_against = [Item(f"Evidence on: {k.label.lower()}", "engine") for k in known]
        limit = int(cfg.get("information_gap_min", 5))
        gap.status = "indicated" if len(unknown) >= limit else "not_indicated"
        gap.confidence = "high"  # it is a count, not a judgement
        if unknown:
            gap.check = f"{gap.check} First: {unknown[0].check}"
    return CauseDiagnosis(list(out.values()))


def gather(session: Session, asset, diagnosis: Diagnosis, *, may_see: Callable | None = None) -> CauseInputs:
    """Read what the causes need. ``may_see(doc)`` hides confidential documents' quotes."""
    from .db.models import AssetDocument, NeedValidation, Opportunity
    from .enrichment.opportunity import requirement_gap
    from .repository import get_profile
    from .workflow import latest_screening

    docs = list(session.execute(select(AssetDocument).where(AssetDocument.asset_id == asset.id)).scalars())
    facts, all_facts = [], []
    for d in docs:
        visible = may_see(d) if may_see else True
        for f in d.facts:
            if f.status != "active":
                continue
            all_facts.append(f)
            facts.append((f, d.title if visible else None))
    opps = [(o, requirement_gap(o.requirement, all_facts)) for o in session.execute(
        select(Opportunity).where(Opportunity.asset_id == asset.id)).scalars()]
    fits = [v for v in session.execute(select(NeedValidation).where(
        NeedValidation.asset_id == asset.id, NeedValidation.company_confirmed.is_(True))).scalars()
        if v.outcome.value == "need_confirmed"]
    profile = get_profile(session, asset.id)
    return CauseInputs(diagnosis=diagnosis, facts=facts, opportunities=opps, fits=fits,
                       screening=latest_screening(session, asset.id),
                       has_applications=bool(profile and profile.candidate_applications))


def causes_for(session: Session, asset, diagnosis: Diagnosis, cfg: dict, *, may_see: Callable | None = None
               ) -> CauseDiagnosis:
    return diagnose_causes(gather(session, asset, diagnosis, may_see=may_see), cfg)
