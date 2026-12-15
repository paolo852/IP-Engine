"""FORGE Asset Assessment Report — fixed sections A–E (reliability plan T31b).

A  Technology       — what can it actually do?            (T26 card)
B  Diagnosis        — why has it not been exploited?       (T29 causes, TTO screening)
C  Applications     — where could it be used, with what gap? (T27 opportunities)
D  Companies        — who may have the problem?            (lists, interviews, discovery)
E  Recommendation   — where should limited time go?        (T30 priority, routing)

The same template serves three uses: the report of the asset as it stands today, the
report of an evaluation run "as of" a past date (built only from what that run admitted),
and a BLANK template a person fills in by hand — so an Engine report and a person's
report can be compared section by section.

Every line carries its source; a line without one says "assumed — to verify" (rule 1).
Hypotheses are labelled as such (rule 4): a listed company is a lead to validate, not a
need.
"""

from __future__ import annotations

from dataclasses import dataclass, field

SECTIONS = (
    ("A", "Technology", "What can this technology actually do?",
     ["Core function", "Demonstrated performance (with test conditions)", "Advantages over named alternatives",
      "Limits", "Missing evidence"]),
    ("B", "Diagnosis", "Why has it not been exploited so far?",
     ["Reason stated at screening", "Causes with evidence for / against (technical, economic, market, "
      "application, IP, team, timing, visibility, resources)", "What is unknown (information gap)"]),
    ("C", "Applications", "Are there industrial applications, including ones the inventors did not imagine?",
     ["Application and industrial process", "Problem and current solution", "Minimum requirement (sourced or "
      "assumed) and gap to demonstrated performance", "Inventors' application or beyond"]),
    ("D", "Companies", "Which companies may have a problem this technology helps solve?",
     ["Companies that confirmed a need (interview)", "Leads to validate: customers / producers-licensees",
      "Known ties with the university", "Companies found in public sources"]),
    ("E", "Recommendation", "Where should the TTO's and the venture builder's limited time go?",
     ["Advance / Investigate / Park / Release candidate, with the reason", "The most decisive missing piece",
      "Suggested route (readiness × vehicle) — the committee decides"]),
)
TO_VERIFY = "assumed — to verify"


@dataclass
class RLine:
    text: str
    source: str = TO_VERIFY


@dataclass
class RSection:
    letter: str
    title: str
    question: str
    lines: list[RLine] = field(default_factory=list)


@dataclass
class Report:
    title: str
    subtitle: str
    sections: list[RSection]
    notes: list[str] = field(default_factory=list)

    def section(self, letter: str) -> RSection:
        return next(s for s in self.sections if s.letter == letter)


def _empty(title: str, subtitle: str) -> Report:
    return Report(title=title, subtitle=subtitle,
                  sections=[RSection(letter, t, q) for letter, t, q, _ in SECTIONS])


def _src(label: str | None, quote: str | None = None) -> str:
    if not label:
        return TO_VERIFY
    return f"{label} — “{quote}”" if quote else label


# -- today ---------------------------------------------------------------------------
def report_from_context(asset, ctx: dict) -> Report:
    """The report as the asset page shows it to this person (confidential sources already hidden)."""
    from datetime import date

    rep = _empty(f"FORGE Asset Assessment Report — {asset.title}",
                 f"as it stands on {ctx.get('today', date.today()).isoformat()}")
    A, B, C, D, E = (rep.section(x) for x in "ABCDE")

    card = ctx.get("card")
    if card is not None:
        if card.function:
            A.lines.append(RLine(f"Function: {card.function.statement}", _src(card.function.source,
                                                                               card.function.quote)))
        for p in card.performance:
            cond = f" ({p.conditions})" if p.conditions else ""
            A.lines.append(RLine(f"Demonstrated: {p.statement}{cond}", _src(p.source, p.quote)))
        for a in card.advantages:
            vs = f" vs {a.compared_with}" if a.compared_with else ""
            kind = {"claimed": "claimed", "reported": "reported"}.get(a.basis, "")
            A.lines.append(RLine(f"Advantage{vs}{' (' + kind + ')' if kind else ''}: {a.statement}",
                                 _src(a.source, a.quote)))
        for li in card.limits:
            A.lines.append(RLine(f"Limit: {li.statement}", _src(li.source, li.quote)))
        for c in card.missing:
            A.lines.append(RLine(f"Missing evidence: {c.label} — {c.how}", "checklist (config/assessment.yaml)"))
    if not A.lines:
        A.lines.append(RLine("No technology assessment yet — run it on the asset page.", "Engine"))

    s = ctx.get("screening")
    if s is not None:
        label = (ctx.get("barrier_labels", {}).get(s.inactivity_reason)
                 or ctx.get("cause_labels", {}).get(s.inactivity_reason) or s.inactivity_reason.replace("_", " "))
        B.lines.append(RLine(f"Reason stated at screening: {label}",
                             f"TTO screening by {s.checked_by}, {s.checked_at:%Y-%m-%d}"))
    causes = ctx.get("causes")
    if causes is not None:
        for c in causes.causes:
            if c.cause == "information_gap" or c.status == "unknown":
                continue
            extra = ""
            if c.evidence_for:
                extra += f" For: {c.evidence_for[0].text}."
            if c.evidence_against:
                extra += f" Against: {c.evidence_against[0].text}."
            B.lines.append(RLine(f"{c.label}: {c.status.replace('_', ' ')} (confidence {c.confidence}, "
                                 f"{c.nature}).{extra}", "T29 causes (barrier rules, dossier, interviews, screening)"))
        unknown = [c.label.lower() for c in causes.causes if c.cause != "information_gap" and c.status == "unknown"]
        if unknown:
            B.lines.append(RLine(f"No evidence either way on: {', '.join(unknown)}.", "T29 information gap"))

    opps = ctx.get("opps") or {}
    for o in opps.get("rows", []):
        row, f = o["row"], o["fields"]

        def item(name, label):
            v = f.get(name) or {}
            if v.get("value"):
                status = "" if v.get("status") == "sourced" else f" [{TO_VERIFY}]"
                C.lines.append(RLine(f"{row.application} — {label}: {v['value']}{status}",
                                     _src(v.get("source_label"), v.get("quote")) if v.get("status") == "sourced"
                                     else TO_VERIFY))

        item("industrial_process", "process")
        item("problem", "problem")
        item("current_solution", "current solution")
        req = o.get("requirement") or {}
        if req.get("statement") or req.get("value"):
            sourced = req.get("status") == "sourced"
            C.lines.append(RLine(f"{row.application} — minimum requirement: {req.get('statement') or req.get('value')}"
                                 f"{'' if sourced else ' [' + TO_VERIFY + ']'}",
                                 _src(req.get("source_label"), req.get("quote")) if sourced else TO_VERIFY))
        gap = o.get("gap") or {}
        if gap.get("text"):
            C.lines.append(RLine(f"{row.application} — gap: {gap['text']}", "requirement vs dossier performance"))
        use = o.get("inventors_use")
        C.lines.append(RLine(f"{row.application} — "
                             + ("the inventors' own application" if use else "proposed beyond the inventors' texts"),
                             _src(use.get("source_label"), use.get("quote")) if use else "Engine (no inventors' quote)"))
    for o in opps.get("rejected", []):
        C.lines.append(RLine(f"{o['row'].application} — judged not credible: {o['row'].rejected_note}",
                             f"rejected by {o['row'].rejected_by}"))
    if not C.lines:
        C.lines.append(RLine("No applications drafted yet.", "Engine"))

    for v, _missing in ctx.get("fits") or []:
        if v.company_confirmed and v.outcome.value == "need_confirmed":
            D.lines.append(RLine(f"{v.company.name} confirmed the need: {v.problem or 'see the fit record'}",
                                 f"fit record by {v.validated_by}"
                                 + (f", interview {v.interview_date.isoformat()}" if v.interview_date else "")))
    lists = ctx.get("lists")
    if lists is not None:
        for track, entries in (("customer", lists.customer), ("producer / licensee", lists.producer)):
            for e in entries:
                tie = f"; known tie: {', '.join(e.relationship_types)}" if e.related else ""
                D.lines.append(RLine(f"Lead to validate ({track}): {e.name} — hypothesis: {e.hypothesis}{tie}",
                                     f"need hypothesis ({e.strength}), graph layers {e.source_layers or '—'}"))
    disc = ctx.get("discovery") or {}
    for app, cands in (disc.get("by_app") or {}).items():
        for c in cands[:5]:
            ev = c.evidence[0] if c.evidence else {}
            D.lines.append(RLine(f"Found in public sources ({app}): {c.name} — {c.reason}",
                                 ev.get("link") or c.origin))
    if not D.lines:
        D.lines.append(RLine("No company named yet.", "Engine"))

    p = ctx.get("priority")
    if p is not None:
        E.lines.append(RLine(f"{p.label}" + (f" — priority {p.score:.2f}" if p.score is not None else "")
                             + f", {p.coverage:.0%} of the factors known. {p.reason}",
                             "T30 priority (config/priority.yaml)"))
        if p.decisive:
            E.lines.append(RLine(f"Most decisive missing piece: {p.decisive['label'].lower()} — {p.decisive['check']}",
                                 "T30 priority"))
    r = ctx.get("routing")
    if r is not None:
        E.lines.append(RLine(f"Suggested route: {r.label} — {r.rationale}", "routing matrix (fit records, inventor TRL)"))
    rep.notes.append("The Engine proposes; the deal-flow committee decides. Leads are hypotheses until a company "
                     "confirms the need in an interview.")
    return rep


# -- an evaluation run ---------------------------------------------------------------
def report_from_run(asset, run) -> Report:
    """The report of a past-date run, built only from what the run admitted."""
    res, m = run.result, run.manifest
    rep = _empty(f"FORGE Asset Assessment Report — {asset.title}",
                 f"evaluation as of {run.as_of.isoformat()} (run {run.created_at:%Y-%m-%d}, leak check "
                 f"{run.leak_check})")
    A, B, C, D, E = (rep.section(x) for x in "ABCDE")
    admitted = [i for i in run.ledger if i["included"]]
    for i in admitted:
        if i["kind"] in ("document", "fact"):
            A.lines.append(RLine(f"Known then: {i['label']}", f"{i['kind']} dated {i['date'] or '—'}"))
    f = {x["name"]: x for x in res["factors"]}
    if f.get("prototype", {}).get("value") is not None:
        A.lines.append(RLine(f"Prototype: {f['prototype']['basis']}", "T30 factor"))
    if not A.lines:
        A.lines.append(RLine("Nothing about the technology was dated on or before the cut-off.", "run ledger"))
    for c in res["causes"]:
        if c["cause"] != "information_gap" and c["status"] != "unknown":
            B.lines.append(RLine(f"{c['label']}: {c['status'].replace('_', ' ')} (confidence {c['confidence']}, "
                                 f"{c['nature']})", "T29 causes as of the cut-off"))
    unknown = [c["label"].lower() for c in res["causes"] if c["cause"] != "information_gap" and c["status"] == "unknown"]
    if unknown:
        B.lines.append(RLine(f"No evidence either way on: {', '.join(unknown)}.", "T29 information gap"))
    for i in admitted:
        if i["kind"] == "requirement":
            C.lines.append(RLine(i["label"], i["reason"]))
    if f.get("performance_gap", {}).get("value") is not None:
        C.lines.append(RLine(f"Gap: {f['performance_gap']['basis']}", "T30 factor"))
    if not C.lines:
        C.lines.append(RLine("No sourced requirement existed at the cut-off.", "run ledger"))
    for i in admitted:
        if i["kind"] in ("interview", "graph_tie", "public_company"):
            D.lines.append(RLine(i["label"], f"{i['kind'].replace('_', ' ')} dated {i['date'] or '—'}"))
    if not D.lines:
        D.lines.append(RLine("No company was dated on or before the cut-off.", "run ledger"))
    E.lines.append(RLine(f"{res['label']}" + (f" — priority {res['score']:.2f}" if res["score"] is not None else "")
                         + f", {res['coverage']:.0%} of the factors known. {res['reason']}", "T30 priority as of the cut-off"))
    if res.get("decisive"):
        E.lines.append(RLine(f"Most decisive missing piece then: {res['decisive']['label'].lower()} — "
                             f"{res['decisive']['check']}", "T30 priority"))
    rep.notes.append(m.get("contamination_risk", ""))
    probe = m.get("contamination_probe")
    if probe and probe.get("status") == "done":
        rep.notes.append(f"Contamination probe ({probe['model']}): {probe['verdict']}.")
    rep.notes.append(f"Streams: {m.get('streams', 'stored records admitted by their date')}.")
    return rep


# -- rendering -----------------------------------------------------------------------
def to_markdown(rep: Report) -> str:
    out = [f"# {rep.title}", "", f"_{rep.subtitle}_", ""]
    for s in rep.sections:
        out += [f"## {s.letter}. {s.title}", "", f"**{s.question}**", ""]
        for line in s.lines:
            out.append(f"- {line.text}  \n  _Source: {line.source}_")
        out.append("")
    if rep.notes:
        out += ["---", ""] + [f"> {n}" for n in rep.notes if n] + [""]
    return "\n".join(out)


def blank_template() -> str:
    """The same sections for a person to fill in, so the two reports can be compared."""
    out = ["# FORGE Asset Assessment Report — <asset title>", "",
           "_Filled in by: <name> · date: <YYYY-MM-DD> · information used up to: <YYYY-MM-DD>_", "",
           "Every statement needs a source (document and quote, interview with date, or record). "
           "Write \"assumed — to verify\" when there is none.", ""]
    for letter, title, question, prompts in SECTIONS:
        out += [f"## {letter}. {title}", "", f"**{question}**", ""]
        for p in prompts:
            out += [f"- {p}:", "  _Source:_", ""]
    out += ["## Recommendation", "", "- [ ] Advance  - [ ] Investigate  - [ ] Park  - [ ] Release candidate", ""]
    return "\n".join(out)
