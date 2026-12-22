"""The IP file as Markdown: the committee page first, then the annex for the specialists (T39)."""

from __future__ import annotations

from datetime import date

from .. import ipcase as ip
from ..db.models import IpCase


def _c(text) -> str:
    return " ".join(str(text if text not in (None, "") else "—").split()).replace("|", "\\|")


def _table(head: list[str], rows: list[list]) -> list[str]:
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
            *("| " + " | ".join(_c(x) for x in r) + " |" for r in rows), ""]


def to_markdown(case: IpCase, cfg: dict, *, today: date | None = None) -> str:
    today = today or date.today()
    s, v, dec = ip.summarise(case, cfg, today=today), ip.current_version(case), ip.last_decision(case)
    out = [f"# IP check — {_c(case.title)}", "",
           f"Decision to take: **{ip.QUESTIONS[case.question]}** · asset: {_c(case.asset.title)} · version: "
           f"{_c(v.label) if v else 'not described'} · {today}", ""]
    if case.confidential:
        out += ["**Confidential**", ""]
    out += ["## For the committee", "", s.headline, ""]
    if s.next:
        out += [f"**Next question:** {_c(s.next.text)}", "", f"- To settle it: {_c(s.next.ask)}"
                + (f" ({s.next.whom})" if s.next.whom else "")] + ([f"- {s.why_next}"] if s.why_next else []) + [""]
    out += _table(["Area", "Facts", "Interpretations", "Missing", "Critical", "First point"],
                  [[a["label"], a["facts"], a["interpretations"], a["missing"], a["critical"], a["top"]] for a in s.areas])
    if s.result:
        i = s.scenario.inputs
        out += [f"**Price — {_c(s.scenario.label)}**" + (" (to compute again: the case changed)" if s.stale_scenario else ""), ""]
        out += _table(["Third-party royalty", "Highest yearly cost if sold", "Highest upfront today", f"Balance after {i['upfront']:,.0f} €"],
                      [[f"{r['royalty']:.1%}", f"{r['yearly_cost']:,.0f} €", f"{r['max_upfront']:,.0f} €", f"{r['balance']:+,.0f} €"]
                       for r in s.result["rows"]])
        if s.result["break_even"] is not None:
            out += [f"Break-even third-party royalty: {s.result['break_even']:.2%}. Before tax; this buyer's limit, not an "
                    "appraisal of the patent.", ""]
        out += [f"Years {i['first_year']}–{i['last_year']}, probability {i['probability']:.0%}, rate {i['rate']:.1%}, integration "
                f"{i['integration']:,.0f} €. Assumptions: {_c(s.scenario.assumptions)} — "
                + (f"approved by {s.scenario.approved_by}" if s.scenario.approved_by else "not approved yet"), ""]
    if dec:
        out += [f"**Decision:** {dec['label']} — {_c(dec['rationale'])} ({dec['by']}, {dec['at'][:10]})", ""]
        if dec["conditions"]:
            out += [f"- Conditions: {_c(dec['conditions'])}"]
        out += [f"- Critical points open at the time: {len(dec['open_critical'])}"]
        if dec["changed_since"]:
            out += ["- The product, countries or rights changed after this decision: confirm it again."]
        out += [""]
    out += [f"> {x}" for x in s.limits] + ["", "# Annex", "", "## Open points", ""]
    out += _table(["Area", "Kind", "Point", "To settle it", "Who", "Critical"],
                  [[ip.AREAS[g.area], ip.NATURES[g.nature], g.text, g.ask, g.whom, "yes" if g.critical else ""] for g in s.gaps]) \
        if s.gaps else ["None.", ""]
    out += ["## Where and what", ""]
    out += _table(["Country", "Activity", "By", "From"],
                  [[a["country"], ip.ACTIVITIES[a["activity"]], (a["by"] or "") + (" (third party)" if a["third_party"] else ""),
                    a["start"]] for a in case.activities or []])
    out += ["## Rights", ""]
    out += _table(["Right", "Registered holder", "Who can grant it", "Shown by", "Terms", "Source"],
                  [[f"{r.name} ({ip.RIGHT_KINDS[r.kind].lower()})", r.holder, r.grantor, r.grant_document,
                    "; ".join(f"{k.replace('_', ' ')}: {', '.join(x) if isinstance(x, list) else x}" for k, x in (r.terms or {}).items()),
                    r.source] for r in case.rights])
    out += ["## Comparisons", ""]
    for ref in case.references:
        ch = ip.chart(case, ref)
        out += [f"### {ip.PURPOSES[ref.purpose]}: {_c(ref.number or '')} {_c(ref.title)}", "",
                f"Source: {_c(ref.source)}. First published {ref.published_on or 'unknown'}, filed or priority "
                f"{ref.effective_on or 'unknown'}. Result: {ch.text}.", ""]
        for cl in ch.claims:
            out += [f"**Claim {cl.claim_no}**" + (f" (depends on {cl.depends_on})" if cl.depends_on else "") + f": {_c(cl.text)}", ""]
            out += _table(["Element", "Result", "Document", f"Product {v.label}", "Review"],
                          [[e.text, "Suspended: " + why if (why := ip.suspended(e)) else ip.RESULTS[e.result],
                            f"“{e.ref_quote}”" if e.ref_quote else "", f"“{e.product_quote}”" if e.product_quote else "",
                            f"{e.reviewed_by}, {e.reviewed_at:%Y-%m-%d}" if e.reviewed_by else
                            f"proposed by the {'Engine' if e.origin == 'engine' else e.created_by}"] for e in cl.rows])
    prior, closest = ip.prior_art(case)
    if prior:
        out += ["## Prior art", "", f"Relevant date: {case.relevant_date or 'not set'}.", ""]
        out += _table(["Document", "Use", "Features shown"],
                      [[(r.ref.number or r.ref.title) + (" — closest" if r is closest else ""), r.why, r.chart.text] for r in prior])
    fto = ip.fto_table(case, cfg, today=today)
    if fto:
        out += ["## Third-party titles by country", ""]
        out += _table(["Country", "Activity", "Title", "Status", "Result"],
                      [[r.country, r.activities, r.ref.number or r.ref.title, f"{ip.STATUSES[r.status]} ({r.status_note})", r.text]
                       for r in fto])
    if case.searches:
        out += ["## Searches", ""]
        out += _table(["Date", "Purpose", "Source", "Query", "Countries", "Results", "Excluded", "Not available"],
                      [[x.run_on, ip.PURPOSES[x.purpose], x.source, x.query, ", ".join(x.countries or []), x.results,
                        x.exclusions, x.unavailable] for x in case.searches])
        for x in [x for x in case.searches if x.auto]:
            out += [f"### Queries sent to the EPO on {x.run_on}", "", "Titles and abstracts only. "
                    + (f"Concepts reviewed by {_c(x.reviewed_by)}." if x.reviewed_by else "Concepts not reviewed by a specialist."), ""]
            out += _table(["Query", "Found", "Read", "Problem"], [[q["cql"], q["total"], q["read"], q["error"]]
                                                                  for q in x.detail.get("queries", [])])
            found = [c for c in case.candidates if c.search_id == x.id]
            out += _table(["Document", "Title", "Why proposed", "Outcome"],
                          [[c.number, c.title, c.why, {"proposed": "not looked at yet", "added": "compared"}.get(
                              c.status, f"excluded: {c.reason} ({c.decided_by})")] for c in found])
    if case.variants:
        out += ["## Design-around variants", ""]
        out += _table(["Variant", "Keeps the benefit", "Months", "Cost", "Performance loss %", "Basis"],
                      [[x["description"], x["keeps_benefit"], x["months"], x["cost"], x["loss_pct"], x["source"]] for x in case.variants])
    if case.findings:
        out += ["## Points entered by people", ""]
        out += _table(["Kind", "Point", "Source", "Status"],
                      [[ip.NATURES[f.nature], f.statement, f.source, f.status + (f": {f.settled_note} ({f.settled_by})"
                        if f.status == "settled" else "")] for f in case.findings])
    out += ["## History", ""] + [f"- {e.at:%Y-%m-%d %H:%M} · {_c(e.by)} · {_c(e.text)}" for e in case.events]
    return "\n".join(out) + "\n"
