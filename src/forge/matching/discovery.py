"""Company discovery beyond the university's own graph (reliability plan T28).

The adopter lists (T12) start from the Relationship Graph — companies the university
already knows. That is the most reachable set but not the whole market. Discovery adds,
per candidate application, companies found in FREE PUBLIC SOURCES, each with a role and
a reason anyone can check:

* **CORDIS** — for-profit participants (activityType PRC) of EU projects whose text
  matches the application (the open-data export loaded by ``forge public-funding load``;
  the project is the evidence, linked);
* **EPO OPS** — corporate applicants of neighbouring patents found with the
  application's industry terms (the patent is the evidence, linked).

Companies already in the graph are recognised and ranked first, tagged with their tie.
No language model is involved: a company is never taken from a model's memory. A
candidate is a lead, not a need (rule 4): it joins an adopter list only when a person
promotes it, as a weak hypothesis to test in an interview. Academic applicants and
private individuals (inventor-applicants) are never listed — company level only.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import (
    Asset,
    Company,
    CompanyCandidate,
    NeedHypothesis,
    Relationship,
    Strength,
    Track,
)
from ..graph.entities import normalize_company_name
from ..streams.entities import classify_entity

DISCOVERY_MODEL = "discovery-promoted"
ESPACENET = "https://worldwide.espacenet.com/patent/search?q=pn%3D{pub}"
CORDIS_PROJECT = "https://cordis.europa.eu/project/id/{id}"


class DiscoveryError(ValueError):
    """Discovery cannot run or a decision cannot be recorded; the message says why."""


@dataclass
class DiscoveryReport:
    found: int = 0
    known: int = 0
    notes: list[str] = field(default_factory=list)


def load_discovery_config(path: str | Path = "config/discovery.yaml") -> dict:
    from ..config import _read_yaml

    try:
        return dict(_read_yaml(str(path)) or {})
    except FileNotFoundError:
        return {}


def _applications(session: Session, asset: Asset, limit: int) -> list[dict]:
    from ..repository import get_profile

    profile = get_profile(session, asset.id)
    apps = (profile.candidate_applications or []) if profile else []
    return [a for a in apps if isinstance(a, dict) and a.get("application")][:limit]


def _terms(app: dict) -> list[str]:
    terms = [t for t in (app.get("industry_terms") or []) if isinstance(t, str) and t.strip()]
    return terms or [app["application"]]


# -- sources ---------------------------------------------------------------------------
def from_cordis(index, app: dict, cfg: dict) -> dict[str, dict]:
    """For-profit participants of the EU projects that best match this application."""
    query = " ".join([app["application"], app.get("use_case") or "", *_terms(app)])
    out: dict[str, dict] = {}
    hits = [(p, s) for p, s in index.query(query) if s >= float(cfg.get("min_score", 0.12))]
    per_project = int(cfg.get("max_per_project", 4))
    for project, score in hits[: int(cfg.get("top_projects", 10))]:
        new_here = 0
        for org in getattr(project, "orgs", None) or []:
            key = normalize_company_name(org.get("name") or "")
            if not key:
                continue
            if key not in out:
                if new_here >= per_project:
                    continue  # one big consortium must not fill the whole list
                new_here += 1
            ev = {"ref": f"cordis:project:{project.id}", "link": CORDIS_PROJECT.format(id=project.id),
                  "title": f"{project.acronym or project.id} — {project.title}",
                  "date": project.start, "score": round(score, 3)}
            c = out.setdefault(key, {"name": org["name"], "country": org.get("country"), "sme": org.get("sme"),
                                     "origin": "cordis", "evidence": [], "score": 0.0})
            if ev["ref"] not in {e["ref"] for e in c["evidence"]}:
                c["evidence"].append(ev)
                c["score"] = max(c["score"], score) + 0.02 * (len(c["evidence"]) - 1)
    for c in out.values():
        n = len(c["evidence"])
        first = c["evidence"][0]["title"]
        c["reason"] = (f"For-profit participant in {n} EU project(s) on this problem, e.g. {first}"
                       if n > 1 else f"For-profit participant in the EU project {first}")
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["score"])[: int(cfg.get("max_companies", 12))])


def from_epo(client, app: dict, cfg: dict, *, exclude: set[str], markers: dict) -> dict[str, dict]:
    """Corporate applicants of the neighbouring patents found with the industry terms."""
    terms = _terms(app)[: int(cfg.get("max_terms", 3))]
    cql = " or ".join('txt="{}"'.format(t.replace('"', " ").strip()) for t in terms)
    patents = client.biblio_search(cql, limit=int(cfg.get("max_results", 25)))
    out: dict[str, dict] = {}
    for rank, p in enumerate(patents):
        for name in p.applicants or []:
            m = re.match(r"^(.*?)\s*\[([A-Z]{2})\]\s*$", name.strip())  # epodoc: "SIEMENS AG [DE]"
            clean = (m.group(1) if m else name).strip().strip(",").strip()
            country = m.group(2) if m else None
            key = normalize_company_name(clean)
            if not key or key in exclude:
                continue
            if classify_entity(clean, **markers) != "corporate":
                continue  # universities and private individuals are never listed
            ev = {"ref": f"epo:{p.publication_id}", "link": ESPACENET.format(pub=p.publication_id),
                  "title": f"{p.publication_id} — {p.title or 'untitled'}", "date": p.publication_date}
            c = out.setdefault(key, {"name": clean, "country": country, "sme": None, "origin": "epo_ops",
                                     "evidence": [], "score": 0.0})
            if ev["ref"] not in {e["ref"] for e in c["evidence"]}:
                c["evidence"].append(ev)
                c["score"] += 1.0 / (1 + rank)
    for c in out.values():
        n = len(c["evidence"])
        c["reason"] = (f"Applicant of {n} neighbouring patents, e.g. {c['evidence'][0]['title']}" if n > 1
                       else f"Applicant of the neighbouring patent {c['evidence'][0]['title']}")
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["score"])[: int(cfg.get("max_companies", 12))])


# -- run -------------------------------------------------------------------------------
def discover(session: Session, asset: Asset, *, cfg: dict, cordis_index=None, epo_client=None,
             entity_markers: dict | None = None) -> DiscoveryReport:
    """Replace the asset's open candidates with a fresh discovery. Promoted and dismissed
    candidates are kept and never proposed again. Flushes, does not commit."""
    apps = _applications(session, asset, int(cfg.get("max_applications", 6)))
    if not apps:
        raise DiscoveryError("no candidate applications yet — run the analysis (profile) first")
    if cordis_index is None and epo_client is None:
        raise DiscoveryError("no public source available: load the CORDIS export (forge public-funding load) "
                             "or set the EPO OPS key")
    report = DiscoveryReport()
    if cordis_index is None:
        report.notes.append("CORDIS not loaded — EU-project participants not searched")
    if epo_client is None:
        report.notes.append("no EPO OPS key — neighbouring-patent applicants not searched")
    existing = list(session.execute(select(CompanyCandidate).where(CompanyCandidate.asset_id == asset.id))
                    .scalars())
    decided = {c.normalized_name for c in existing if c.status != "candidate"}
    for c in existing:
        if c.status == "candidate":
            session.delete(c)
    session.flush()
    exclude = {normalize_company_name(n) for n in (asset.owners or []) + (asset.co_owners or [])}
    roles = cfg.get("roles") or {}
    graph = {c.normalized_name: c for c in session.execute(select(Company)).scalars()}
    for app in apps:
        found: dict[str, dict] = {}
        if cordis_index is not None:
            for k, v in from_cordis(cordis_index, app, cfg.get("cordis") or {}).items():
                v["role"] = (cfg.get("cordis") or {}).get("role", "development_partner")
                found[k] = v
        if epo_client is not None:
            try:
                epo = from_epo(epo_client, app, cfg.get("epo_ops") or {}, exclude=exclude,
                               markers=entity_markers or {})
            except Exception as exc:  # noqa: BLE001 - a network failure leaves CORDIS results usable
                report.notes.append(f"EPO OPS search failed for {app['application']}: {exc}")
                epo = {}
            for k, v in epo.items():
                v["role"] = (cfg.get("epo_ops") or {}).get("role", "producer_integrator")
                if k in found:  # seen in both sources: keep both reasons and both evidence trails
                    found[k]["evidence"] += v["evidence"]
                    found[k]["reason"] += f"; also {v['reason'][0].lower()}{v['reason'][1:]}"
                    found[k]["score"] += v["score"]
                else:
                    found[k] = v
        for key, v in found.items():
            if key in exclude or key in decided or v["role"] not in roles:
                continue
            known = graph.get(key)
            session.add(CompanyCandidate(
                asset_id=asset.id, application=app["application"], name=v["name"], normalized_name=key,
                country=(v.get("country") or None), sme=v.get("sme"), role=v["role"], origin=v["origin"],
                reason=v["reason"], evidence=v["evidence"], score=round(float(v["score"]), 4),
                company_id=known.id if known else None))
            report.found += 1
            report.known += int(known is not None)
    session.flush()
    return report


# -- decisions ---------------------------------------------------------------------------
def promote(session: Session, cand: CompanyCandidate, asset: Asset, *, role: str, by: str,
            cfg: dict) -> NeedHypothesis | None:
    """A person puts the candidate on an adopter list, as a weak lead to test (rule 4)."""
    from ..graph.repository import resolve_company

    if cand.status != "candidate":
        raise DiscoveryError(f"already {cand.status}")
    roles, tracks = cfg.get("roles") or {}, cfg.get("role_track") or {}
    if role not in roles or role not in tracks:
        raise DiscoveryError(f"unknown role {role!r}")
    track = Track(tracks[role])
    firm, _ = resolve_company(session, name=cand.name, country=cand.country,
                              size="sme" if cand.sme else None)
    hyp = session.execute(select(NeedHypothesis).where(
        NeedHypothesis.asset_id == asset.id, NeedHypothesis.company_id == firm.id,
        NeedHypothesis.track == track)).scalars().first()
    new = None
    if hyp is None:
        src = "EU project" if cand.origin == "cordis" else "neighbouring patent"
        new = NeedHypothesis(
            asset=asset, company_id=firm.id, track=track, strength=Strength.weak,
            hypothesised_need=(f"{firm.name} {roles[role]} for {cand.application} — a lead found in a public "
                               f"{src}, to test in an interview"),
            evidence=[{"kind": cand.origin, "ref": e["ref"], "detail": e.get("title", ""), "link": e.get("link")}
                      for e in cand.evidence],
            rationale=f"Discovered outside the graph ({cand.reason}); promoted by {by}. A hypothesis until "
                      "the company confirms the need.",
            model=DISCOVERY_MODEL)
        session.add(new)
    cand.status, cand.role, cand.company_id = "promoted", role, firm.id
    cand.decided_by, cand.decided_at = by, datetime.now(timezone.utc)
    session.flush()
    return new


def dismiss(session: Session, cand: CompanyCandidate, *, by: str, note: str) -> None:
    if cand.status != "candidate":
        raise DiscoveryError(f"already {cand.status}")
    if not (note or "").strip():
        raise DiscoveryError("say why the company is not relevant")
    cand.status, cand.decided_by, cand.decided_note = "dismissed", by, note.strip()[:500]
    cand.decided_at = datetime.now(timezone.utc)
    session.flush()


# -- view ------------------------------------------------------------------------------
def candidates_view(session: Session, asset_id: uuid.UUID) -> dict:
    """Open candidates per application — graph ties first, then by score."""
    rows = list(session.execute(select(CompanyCandidate).where(CompanyCandidate.asset_id == asset_id)).scalars())
    ties: dict = {}
    ids = {r.company_id for r in rows if r.company_id}
    if ids:
        for rel in session.execute(select(Relationship).where(Relationship.company_id.in_(ids))).scalars():
            ties.setdefault(rel.company_id, []).append(rel)
    by_app: dict[str, list] = {}
    for r in sorted((r for r in rows if r.status == "candidate"),
                    key=lambda r: (r.company_id is None, -r.score, r.name)):
        by_app.setdefault(r.application, []).append(r)
    return {"by_app": by_app, "ties": ties,
            "decided": [r for r in rows if r.status != "candidate"],
            "count": sum(len(v) for v in by_app.values())}
