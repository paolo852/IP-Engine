"""Bulk screening of EU project results in health, from CORDIS open data (T41).

One record per project, with a **Result Card** the Engine drafts by fixed word rules
(config/screening.yaml): what kind of result, which outputs were delivered, how close it got
to a clinic (C0–C5), what the project says about maturity, rights, data and exploitation, and
a suggested route. Every signal carries a verbatim quote, where it was found and a confidence:

* the project's **objective is a plan** — a signal found only there is always "low";
* a delivered output or the project's own reported summary is stronger.

What the Engine never does here: rank projects for funding, say who owns a result, decide
eligibility, give a TRL or a regulatory class, record people or contacts. People triage; a
random audit sample measures how often they agree with the Engine.
"""

from __future__ import annotations

import csv
import io
import random
import re
import tempfile
import time
import unicodedata
import urllib.request
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path

import yaml
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from .db.models import Asset, AssetType, Licence, ScreeningLoad, ScreeningRecord, Source

PROJECT_URL = "https://cordis.europa.eu/project/id/{id}"
STRONG = {"output", "summary", "partners"}
SOURCE_LABELS = {"title": "project title", "objective": "project plan (objective)", "output": "delivered output",
                 "summary": "reported summary", "partners": "partner list"}
NONE = "none"  # a person's answer: "no identifiable result type"


class ScreeningError(ValueError):
    """A screening action that cannot be done; the message is shown to the user."""


def load_screening_config(path: str = "config/screening.yaml") -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    for key in ("programmes", "result_types", "clinical_levels", "flags", "routes", "exclusion_reasons", "audit"):
        if not cfg.get(key):
            raise ScreeningError(f"{path}: '{key}' is missing")
    if not 0 <= int(cfg.get("engine_max_level", 4)) < max(cfg["clinical_levels"]):
        raise ScreeningError(f"{path}: engine_max_level must stay below the top level, which only a person records")
    from .results_map import load_map_config

    cfg["map"] = load_map_config(str(Path(path).with_name("results_map.yaml")))
    return cfg


# -- reading the exports ------------------------------------------------------
csv.field_size_limit(1 << 24)
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")


def _member(zf: zipfile.ZipFile, name: str):
    for info in zf.infolist():
        if info.filename.rsplit("/", 1)[-1] == name:
            return zf.open(info)
    raise ScreeningError(f"{name} is not in this export")


def _repair(row: list[str], header: list[str]) -> list[str] | None:
    """CORDIS leaves some ';' unprotected inside the objective, which splits the row. The
    columns around it have a fixed shape, so the pieces can be put back together."""
    if "objective" not in header or len(row) <= len(header):
        return None
    start = header.index("objective")
    tail = header[start + 1:]  # contentUpdateDate first
    for i in range(start + 1, len(row)):
        if _STAMP.fullmatch(row[i].strip()):
            rest = row[i:]
            if len(rest) > len(tail) and "keywords" in tail:  # keywords may be split too
                k, extra = tail.index("keywords"), len(rest) - len(tail)
                rest = rest[:k] + ["; ".join(rest[k:k + extra + 1])] + rest[k + extra + 1:]
            return row[:start] + [";".join(row[start:i])] + rest if len(rest) == len(tail) else None
    return None


def rows(path: str, name: str, *, bad: Counter | None = None):
    """Rows of one CSV of the zip, streamed; unreadable rows are counted, never guessed."""
    with zipfile.ZipFile(path) as zf, _member(zf, name) as fh:
        reader = csv.reader(io.TextIOWrapper(fh, "utf-8-sig", errors="replace", newline=""), delimiter=";")
        header = next(reader, [])
        for row in reader:
            if len(row) != len(header):
                fixed = _repair(row, header)
                if bad is not None:
                    bad["repaired" if fixed else "unreadable"] += 1
                if fixed is None:
                    continue
                row = fixed
            yield dict(zip(header, row))


def _iso(value: str) -> date | None:
    try:
        return date.fromisoformat((value or "")[:10])
    except ValueError:
        return None


def _clean(text: str, limit: int = 0) -> str:
    text = " ".join((text or "").split())
    return text[:limit].rsplit(" ", 1)[0] + " …" if limit and len(text) > limit else text


# -- word rules ---------------------------------------------------------------
@lru_cache(maxsize=256)
def _pattern(words: tuple[str, ...]) -> re.Pattern:
    alts = "|".join(re.escape(w).replace(r"\*", r"\w*") for w in sorted(words, key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alts})(?!\w)", re.I)


_NEGATED = re.compile(r"(?:\b(?:no|not|without|lack of|non|never)\s+(?:\w+\s+){0,2}|non-)$", re.I)


def quote_around(text: str, start: int, end: int, limit: int) -> str:
    """The sentence holding the match: always an exact piece of the text."""
    left = max((m.end() for m in re.finditer(r"[.!?;]\s+", text[:start])), default=0)
    m = re.search(r"[.!?;](?:\s|$)", text[end:])
    right = end + m.start() + 1 if m else len(text)
    if right - left > limit:
        room = max(0, limit - (end - start)) // 2
        left, right = max(left, start - room), min(right, end + room)
        if left > 0 and text[left - 1] != " ":
            left = text.find(" ", left, start) + 1 or left
        if right < len(text) and text[right] != " ":
            right = max(text.rfind(" ", end, right), end)
    return text[left:right].strip()


@dataclass
class Text:
    kind: str  # title | objective | output | summary
    text: str
    url: str


def find(words, texts: list[Text], *, limit: int = 320, kinds: set[str] | None = None, but=()) -> list[dict]:
    """Every distinct phrase per text, with its quote. A negated phrase is not a signal, nor is
    one inside a phrase of ``but`` (a patent search is not a patent)."""
    if not words:
        return []
    pat, out, seen = _pattern(tuple(words)), [], set()
    for t in texts:
        if kinds and t.kind not in kinds:
            continue
        blocked = [m.span() for m in _pattern(tuple(but)).finditer(t.text)] if but else []
        for m in pat.finditer(t.text):
            if any(a <= m.start() < b for a, b in blocked):
                continue
            key = (t.kind, t.url, m.group(0).lower())
            if key in seen or _NEGATED.search(t.text[max(0, m.start() - 40):m.start()]):
                continue
            seen.add(key)
            out.append({"phrase": m.group(0), "quote": quote_around(t.text, m.start(), m.end(), limit),
                        "source": t.kind, "url": t.url})
    return out


def confidence(hits: list[dict]) -> str:
    strong = {h["source"] for h in hits} & STRONG
    return "high" if len(strong) >= 2 else "medium" if strong else "low"


def _best(hits: list[dict], n: int = 3) -> list[dict]:
    """The strongest quotes first, one per distinct quote."""
    order = {"summary": 0, "output": 1, "partners": 1, "title": 2, "objective": 3}
    out, seen = [], set()
    for h in sorted(hits, key=lambda h: order[h["source"]]):
        if h["quote"] not in seen:
            seen.add(h["quote"])
            out.append(h)
    return out[:n]


def _plain(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c)).casefold()


@lru_cache(maxsize=4)
def _hospital_pattern(words: tuple[str, ...]) -> re.Pattern:
    return _pattern(tuple(sorted({_plain(w) for w in words})))


def is_hospital(name: str, cfg: dict) -> bool:
    return bool(_hospital_pattern(tuple(cfg["hospital_words"])).search(_plain(name)))


def pick_one(d: dict, cfg: dict) -> dict | None:
    """One deliverable: a usable output, a mention of a clinical, rights or data signal, or nothing."""
    o = cfg["outputs"]
    noise, usable = _pattern(tuple(o["noise"])), _pattern(tuple(o["words"]))
    signal = _pattern(tuple(cfg["clinical_words"][3] + cfg["clinical_words"][4] + cfg["exploitation_words"]["patent"]["words"]))
    text = _clean(d["title"])
    head = text[:200]  # some H2020 descriptions run for pages: the first words say what it is
    if not text:
        return None
    item = {"title": _clean(text, 600), "type": d["type"], "url": d["url"]}
    if not noise.search(head) and (d["type"] in o["types"] or (d["type"] != "Documents, reports" and usable.search(head))):
        return {**item, "kind": "output"}
    m = signal.search(text)
    if m and not re.search(r"(?i)data management plan|ethic", head):
        return {**item, "title": quote_around(text, m.start(), m.end(), 600), "kind": "mention"}
    return None


def cap_outputs(picked: list[dict], cfg: dict) -> list[dict]:
    limit = int(cfg["texts"]["max_outputs"])
    outputs = sorted((i for i in picked if i["kind"] == "output"), key=lambda i: i["type"] not in cfg["outputs"]["types"])
    return outputs[:limit] + [i for i in picked if i["kind"] == "mention"][:max(5, limit // 2)]


def pick_deliverables(items: list[dict], cfg: dict) -> list[dict]:
    """Keep the deliverables that look like a usable output, plus those that carry a clinical,
    rights or data signal. Websites, plans and meeting papers are left out."""
    return cap_outputs([p for d in items if (p := pick_one(d, cfg))], cfg)


def build_card(rec: ScreeningRecord, cfg: dict) -> dict:
    """The Result Card, from the record's stored texts only. Recomputed when a summary is read."""
    limit = int(cfg["texts"]["max_quote"])
    planned = [Text("title", rec.title or "", rec.url), Text("objective", rec.objective or "", rec.url)]
    summary = [Text("summary", rec.summary, rec.summary_url or rec.url)] if rec.summary else []
    outs = [Text("output", o["title"], o["url"] or rec.url) for o in rec.outputs if o["kind"] == "output"]
    mentions = [Text("output", o["title"], o["url"] or rec.url) for o in rec.outputs if o["kind"] == "mention"]
    typed, everything = planned + summary + outs, planned + summary + outs + mentions

    points, types = cfg["type_points"], []
    for key, t in cfg["result_types"].items():
        hits = find(t["words"], typed, limit=limit)
        if sum(points[h["source"]] for h in hits) >= int(cfg.get("min_type_points", 1)):
            types.append({"key": key, "points": sum(points[h["source"]] for h in hits),
                          "confidence": confidence(hits), "evidence": _best(hits)})
    types.sort(key=lambda t: -t["points"])

    hospitals = [p for p in rec.partners if p.get("hospital")]
    levels = {}
    for lvl in (1, 3, 4):
        # use in a clinical setting counts only when delivered or reported, never when planned
        hits = find(cfg["clinical_words"][lvl], everything, limit=limit, kinds={"output", "summary"} if lvl == 4 else None)
        if hits:
            levels[lvl] = hits
    if hospitals:
        levels[2] = [{"phrase": p["name"], "quote": f"{p['name']} ({p['country']})", "source": "partners", "url": rec.url}
                     for p in hospitals]
    level = min(max(levels, default=0), int(cfg["engine_max_level"]))
    clinical = {"level": level, "confidence": confidence(levels.get(level, [])),
                "evidence": _best(levels.get(level, [])),
                "hospitals": [f"{p['name']} ({p['country']})" for p in hospitals][:12]}

    def signals(group: dict) -> list[dict]:
        out = []
        for key, g in group.items():
            hits = find(g["words"], everything, limit=limit, but=g.get("not", ()))
            if hits:
                out.append({"key": key, "confidence": confidence(hits), "evidence": _best(hits, 2)})
        return out

    top = types[0]["key"] if types else None
    flags = signals(cfg["flags"])
    have = {f["key"] for f in flags}
    for key, f in cfg["flags"].items():  # the proposed type alone raises the question
        if key not in have and top and top in f["types"]:
            flags.append({"key": key, "confidence": types[0]["confidence"], "evidence": types[0]["evidence"][:1]})
    card = {"types": types[:4], "clinical": clinical, "maturity": signals(cfg["maturity_words"]), "flags": flags,
            "exploitation": signals(cfg["exploitation_words"]), "outputs": len(outs)}
    card["route"] = suggest_route(rec, card)
    card["questions"] = open_questions(rec, card, cfg)
    return card


def suggest_route(rec: ScreeningRecord, card: dict) -> dict:
    """A fixed rule. The challenge route is never proposed: no challenge has been entered yet."""
    level = card["clinical"]["level"]
    if not card["types"] or not (card["outputs"] or rec.summary):
        why = "CORDIS shows a plan, but no delivered output we could recognise"
        if rec.listings:
            why += "; the project has a page on an EU platform, which should name the result"
        return {"key": "clarify_result", "why": why}
    if any(e["key"] in ("patent", "licence", "startup") for e in card["exploitation"]):
        return {"key": "ip_clarification", "why": "a patent, licence or spin-off is mentioned: find out who can grant the rights"}
    if level >= 2:
        return {"key": "self_sourced", "why": "a hospital or a patient study was part of the project: start from that site"
                if level >= 3 else "a hospital was a partner: ask whether it would test the result"}
    return {"key": "site_brokerage", "why": "no hospital or patient testing found: a clinical site is missing"}


def open_questions(rec: ScreeningRecord, card: dict, cfg: dict) -> list[str]:
    out = []
    if rec.listings:
        out.append("What does the project's own page say it offers, and what is it looking for? Open it below.")
    if not rec.summary:
        out.append("What was achieved? The plan is not the result: read the project's public summary.")
    out.append("Which partner owns the result and can license it? CORDIS does not say.")
    if card["clinical"]["level"] < 3:
        out.append("Has it been tried with patients, and where?")
    out += [cfg["flags"][f["key"]]["ask"] for f in card["flags"]]
    return out


def _public_owner(partners: list[dict], cfg: dict) -> bool:
    return any(p["type"] in cfg["set_aside"]["owner_types"] and p["role"] != "thirdParty" for p in partners)


def _finished(end: date | None, cfg: dict, today: date) -> bool:
    return end is not None and end <= today + timedelta(days=int(cfg["set_aside"].get("finishing_within_days", 0)))


def set_aside_reasons(rec: ScreeningRecord, cfg: dict, today: date) -> list[str]:
    rules, out = cfg["set_aside"], []
    if rec.scheme in rules["no_result_schemes"]:
        out.append("coordination, co-funding or feasibility action: no result of its own expected")
    if rules.get("require_finished") and not _finished(rec.end_date, cfg, today):
        out.append(f"still running (ends {rec.end_date or 'on an unknown date'})")
    if not _public_owner(rec.partners, cfg):
        out.append("no university, research or public partner")
    return out


# -- loading ------------------------------------------------------------------
@dataclass
class LoadReport:
    counts: dict = field(default_factory=dict)
    added: int = 0
    updated: int = 0


def read_programme(prog: dict, projects_zip: str, deliverables_zip: str | None, cfg: dict, *,
                   today: date | None = None) -> tuple[dict[str, dict], dict]:
    """Compact dicts of the projects in scope for one programme, plus the counts of what was read.

    Health projects are all kept, with a reason when set aside. Those of the other parts ("cross",
    T43) are kept only when they pass the same rules: the rest is counted, to stay small."""
    from .results_map import cluster_of

    rules, today = cfg["set_aside"], today or date.today()
    bad: Counter = Counter()
    in_scope, health = tuple(prog["in_scope"]), tuple(prog["health"])
    parts: dict[str, str] = {}
    basis_of: dict[str, str] = {}

    def note(pid: str, basis: str) -> None:
        if basis.startswith(in_scope):
            basis_of.setdefault(pid, basis)
        if basis.startswith(health):
            parts[pid] = "health"
        elif basis.startswith(in_scope):
            parts.setdefault(pid, "other")

    for r in rows(projects_zip, "legalBasis.csv", bad=bad):
        note(r["projectID"], r["legalBasis"])
    medical, topics = set(), {}
    for r in rows(projects_zip, "euroSciVoc.csv", bad=bad):
        pid = r["projectID"]
        if (r.get("euroSciVocPath") or "").strip("/").startswith(tuple(cfg["medical_fields"])):
            medical.add(pid)
        if pid in parts:
            topics.setdefault(pid, []).append(r.get("euroSciVocTitle") or "")

    found: dict[str, dict] = {}
    read = 0
    for r in rows(projects_zip, "project.csv", bad=bad):
        read += 1
        pid = r["id"]
        note(pid, r.get("legalBasis") or "")
        if pid not in parts:
            continue
        scope = parts[pid] if parts[pid] == "health" or pid in medical else "cross"
        if scope == "cross" and (not cfg.get("all_clusters") or r["fundingScheme"] in rules["no_result_schemes"]
                                 or not _finished(_iso(r["endDate"]), cfg, today)):
            continue
        main = r.get("legalBasis") or ""
        found[pid] = {
            "project_id": pid, "programme": prog["code"], "scope": scope,
            "cluster": cluster_of(main if main.startswith(in_scope) else basis_of.get(pid, ""), cfg["map"]), "acronym": _clean(r["acronym"])[:128],
            "title": _clean(r["title"]), "objective": _clean(r["objective"], int(cfg["texts"]["max_objective"])),
            "topic": (r["topics"] or "")[:200], "scheme": (r["fundingScheme"] or "")[:64], "status": (r["status"] or "")[:32],
            "start_date": _iso(r["startDate"]), "end_date": _iso(r["endDate"]), "fields": topics.get(pid, [])[:8],
            "partners": [], "outputs": [], "topic_title": ""}
    scope_count = len(parts)
    for r in rows(projects_zip, "topics.csv", bad=bad):
        if r["projectID"] in found:
            found[r["projectID"]]["topic_title"] = _clean(r["title"])
    for r in rows(projects_zip, "organization.csv", bad=bad):
        rec = found.get(r["projectID"])
        if rec is not None and r.get("name"):
            name = _clean(r["name"])[:300]
            rec["partners"].append({"name": name, "type": r["activityType"], "role": r["role"], "country": r["country"],
                                    "nuts": r["nutsCode"], "hospital": is_hospital(name, cfg)})
    tried = sum(x["scope"] == "cross" for x in found.values())
    for pid in [k for k, x in found.items() if x["scope"] == "cross" and not _public_owner(x["partners"], cfg)]:
        del found[pid]
    if deliverables_zip:
        for r in rows(deliverables_zip, "projectDeliverables.csv", bad=bad):
            rec = found.get(r["projectID"])
            if rec is not None:
                url = r["url"] if (r["url"] or "").startswith("https://") else ""
                kept = pick_one({"title": r["description"], "type": r["deliverableType"], "url": url}, cfg)
                if kept:
                    rec["outputs"].append(kept)
    for rec in found.values():
        rec["partners"].sort(key=lambda p: p["role"] != "coordinator")
        rec["outputs"] = cap_outputs(rec["outputs"], cfg)
    cross = sum(x["scope"] == "cross" for x in found.values())
    return found, {"projects_read": read, "in_programme": scope_count, "health": len(found) - cross,
                   "cross": cross, "cross_no_public_owner": tried - cross,
                   "repaired_rows": bad["repaired"], "unreadable_rows": bad["unreadable"]}


def store(session: Session, found: dict[str, dict], cfg: dict, *, today: date | None = None, synthetic: bool = False) -> tuple[int, int]:
    """Add or refresh the records. What people wrote, and a summary already read, always stay."""
    today = today or date.today()
    added = updated = 0
    ids = sorted(found)
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        have = {r.project_id: r for r in session.scalars(
            select(ScreeningRecord).options(selectinload(ScreeningRecord.results)).where(ScreeningRecord.project_id.in_(chunk)))}
        for pid in chunk:
            rec = have.get(pid)
            if rec is None:
                rec = ScreeningRecord(project_id=pid, synthetic=synthetic, history=[])
                session.add(rec)
                added += 1
            else:
                updated += 1
            for k, v in found[pid].items():
                setattr(rec, k, v)
            rec.url = PROJECT_URL.format(id=pid)
            rec.countries = sorted({p["country"] for p in rec.partners if p["country"]})
            refresh(rec, cfg)
            rec.set_aside = set_aside_reasons(rec, cfg, today)
            rec.loaded_at = datetime.now(timezone.utc)
        session.commit()
        session.expunge_all()  # keep memory flat on a small host
    return added, updated


def refresh(rec: ScreeningRecord, cfg: dict) -> None:
    rec.card = build_card(rec, cfg)
    rec.result_type = rec.card["types"][0]["key"] if rec.card["types"] else None
    rec.clinical_level = rec.card["clinical"]["level"]
    from .results_map import sync

    sync(rec, cfg["map"])


def _download(url: str) -> str:
    if not url.startswith("https://cordis.europa.eu/"):
        raise ScreeningError(f"not a CORDIS address: {url}")
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        with urllib.request.urlopen(url, timeout=300) as resp:  # noqa: S310 - official address, checked above
            while chunk := resp.read(1 << 20):
                tmp.write(chunk)
    return tmp.name


def load(session: Session, cfg: dict, *, by: str, folder: str | None = None, say=print) -> LoadReport:
    """Read every programme's export (downloaded, or from a folder that holds the same file names)."""
    out = LoadReport()
    for prog in cfg["programmes"]:
        paths, temp = [], []
        for url in (prog["projects_url"], prog["deliverables_url"]):
            if folder:
                p = Path(folder) / url.rsplit("/", 1)[-1]
                if not p.exists():
                    raise ScreeningError(f"{p.name} is not in {folder}")
                paths.append(str(p))
            else:
                say(f"downloading {url} ...")
                paths.append(_download(url))
                temp.append(paths[-1])
        try:
            found, counts = read_programme(prog, paths[0], paths[1], cfg)
        finally:
            for t in temp:
                Path(t).unlink(missing_ok=True)
        added, updated = store(session, found, cfg)
        out.counts[prog["code"]] = counts
        out.added += added
        out.updated += updated
        say(f"{prog['label']}: {counts['projects_read']} projects read, {counts['health']} in health, "
            f"{counts['cross']} finished ones from the other parts")
    # the invented demo examples leave as soon as real records arrive
    for rec in session.scalars(select(ScreeningRecord).where(ScreeningRecord.synthetic, ScreeningRecord.asset_id.is_(None))):
        session.delete(rec)
    session.add(ScreeningLoad(by=by, counts=out.counts))
    session.commit()
    return out


# -- the project's own public summary ----------------------------------------
class _Report(HTMLParser):
    """Section titles and texts of a CORDIS 'Reporting' page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[list[str]] = []
        self._in, self._depth = None, 0

    def handle_starttag(self, tag, attrs):
        cls = dict(attrs).get("class") or ""
        if self._in:
            if tag == ("span" if self._in == "title" else "div"):
                self._depth += 1
            elif tag in ("br", "p", "li"):
                self.handle_data(" ")
        elif tag == "span" and "c-collapse__title" in cls:
            self._in, self._depth = "title", 1
            self.sections.append(["", ""])
        elif tag == "div" and "c-article__text" in cls and self.sections:
            self._in, self._depth = "text", 1

    def handle_endtag(self, tag):
        if self._in and tag == ("span" if self._in == "title" else "div"):
            self._depth -= 1
            if self._depth == 0:
                self._in = None

    def handle_data(self, data):
        if self._in:
            self.sections[-1][self._in == "text"] += data


def parse_report(html: str) -> str:
    """Only what was done and achieved: the context and the expected impact are still intentions."""
    p = _Report()
    p.feed(html)
    keep = [(_clean(t), _clean(x)) for t, x in p.sections]
    return " ".join(x for t, x in keep if x and t.lower().startswith("work performed"))


def read_summary(session: Session, rec: ScreeningRecord, cfg: dict, transport, *, by: str) -> str:
    """Fetch the public summary of one project and redraw its card. Only the project number is sent."""
    if rec.synthetic:
        raise ScreeningError("this is an invented example: there is no CORDIS page to read")
    url = cfg["summary"]["url"].format(id=rec.project_id)
    resp = transport.request("GET", url, timeout=30.0)
    if resp.status == 404:
        rec.summary_checked_at = datetime.now(timezone.utc)
        raise ScreeningError("this project has no public summary on CORDIS")
    if resp.status != 200:
        raise ScreeningError(f"CORDIS answered {resp.status}: try again later")
    text = parse_report(resp.body.decode("utf-8", errors="replace"))
    rec.summary_checked_at = datetime.now(timezone.utc)
    if not text:
        raise ScreeningError("CORDIS has no public summary for this project yet")
    rec.summary, rec.summary_url = _clean(text, int(cfg["summary"]["max_chars"])), url
    rec.summary_read_at = datetime.now(timezone.utc)
    before = (rec.result_type, rec.clinical_level)
    refresh(rec, cfg)
    changed = "the Engine's proposal changed" if before != (rec.result_type, rec.clinical_level) else "same proposal"
    _log(rec, by, f"public summary read ({changed})")
    session.flush()
    return changed


def read_many(session: Session, records: list[ScreeningRecord], cfg: dict, transport, *, by: str, say=print, sleep=time.sleep) -> dict:
    from .connectors.http import HttpError

    out = {"read": 0, "none": 0, "failed": 0}
    for i, rec in enumerate(records):
        if i:
            sleep(float(cfg["summary"]["pause_seconds"]))
        try:
            read_summary(session, rec, cfg, transport, by=by)
            out["read"] += 1
        except (ScreeningError, HttpError) as exc:
            out["none"] += 1
            out["failed"] += rec.summary_checked_at is None or isinstance(exc, HttpError)
            say(f"{rec.acronym}: {exc}")
        session.commit()
    return out


def read_pending(session: Session, cfg: dict, transport, *, by: str, view: str = "candidates", area: str = "", limit: int = 50,
                 retry_days: int = 90, say=print, sleep=time.sleep) -> dict:
    """Read the summaries still missing, health first. Safe to stop and start again: a project
    looked up without success is not asked again for ``retry_days``."""
    R = ScreeningRecord
    old = datetime.now(timezone.utc) - timedelta(days=retry_days)
    q = query(cfg, view=view, area=area).where(R.summary.is_(None), R.synthetic.is_(False),
                                               or_(R.summary_checked_at.is_(None), R.summary_checked_at < old))
    ids = list(session.scalars(q.with_only_columns(R.id).order_by(R.scope == "cross", R.project_id).limit(limit)))
    out = {"read": 0, "none": 0, "pending": len(ids)}
    for i in range(0, len(ids), 25):
        got = read_many(session, list(session.scalars(select(R).where(R.id.in_(ids[i:i + 25])))), cfg, transport, by=by, say=say, sleep=sleep)
        out["read"] += got["read"]
        out["none"] += got["none"]
        session.expunge_all()
        if got["read"] == 0 and got["failed"] >= 10:  # the site is down or refuses: stop asking
            say("CORDIS does not answer: stopped, run again later")
            break
        if i + 25 < len(ids):
            sleep(float(cfg["summary"]["pause_seconds"]))
    return out


# -- people -------------------------------------------------------------------
def _log(rec: ScreeningRecord, by: str, what: str) -> None:
    rec.history = [*(rec.history or []), {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": by, "what": what}]


def review(session: Session, rec: ScreeningRecord, cfg: dict, *, by: str, triage: str, reason: str = "", route: str = "",
           next_action: str = "", note: str = "", person_type: str = "", person_level: str = "", link: str = "") -> None:
    if triage not in cfg["triage"]:
        raise ScreeningError("choose keep, exclude or needs more information")
    if triage == "exclude" and reason not in cfg["exclusion_reasons"]:
        raise ScreeningError("say why it is excluded")
    if triage == "keep" and route not in cfg["routes"]:
        raise ScreeningError("choose the route of a result you keep")
    if route and route not in cfg["routes"]:
        raise ScreeningError("unknown route")
    if triage != "exclude" and not next_action.strip():
        raise ScreeningError("write the next action")
    if person_type and person_type != NONE and person_type not in cfg["result_types"]:
        raise ScreeningError("unknown result type")
    if person_level and person_level not in {str(k) for k in cfg["clinical_levels"]}:
        raise ScreeningError("unknown clinical level")
    if rec.audit_batch and not (person_type and person_level):
        raise ScreeningError("this project is in the audit sample: give your own result type and clinical level")
    link = link.strip()
    if link and not re.match(r"https://[^\s<>\"']+$", link):
        raise ScreeningError("the link must start with https://")
    rec.triage, rec.reason = triage, reason if triage == "exclude" else None
    rec.route, rec.next_action = (route or None) if triage != "exclude" else None, next_action.strip() or None
    rec.note, rec.link = note.strip() or None, link or None
    rec.person_type, rec.person_level = person_type or None, int(person_level) if person_level else None
    # the proposal the person saw: a later redraw must not change the measured agreement
    rec.engine_at_review = {"type": rec.result_type or NONE, "level": rec.clinical_level}
    rec.reviewed_by, rec.reviewed_at = by, datetime.now(timezone.utc)
    detail = cfg["exclusion_reasons"][reason] if triage == "exclude" else cfg["routes"].get(route, "")
    _log(rec, by, cfg["triage"][triage] + (f": {detail}" if detail else ""))
    session.flush()


def promote(session: Session, rec: ScreeningRecord, *, by: str, gov=None) -> Asset:
    """Open an asset from a kept record. Owners stay empty: CORDIS does not say who owns the result."""
    from .repository import AssetBundle, ProvenanceEntry, save_asset

    if rec.asset_id:
        raise ScreeningError("this project already has an asset")
    if rec.triage != "keep":
        raise ScreeningError("keep the project first")
    asset = Asset(asset_type=AssetType.project_result, source_layer="L1.cordis_screening", title=rec.title,
                  abstract=rec.summary or rec.objective or None,
                  key_dates={"end_date": rec.end_date.isoformat()} if rec.end_date else None,
                  linked_publications=[f"cordis:project:{rec.project_id}"])
    src = Source(source_type="cordis", licence=Licence.synthetic if rec.synthetic else Licence.free,
                 locator=rec.url or f"synthetic:{rec.project_id}",
                 raw_ref=f"cordis:project:{rec.project_id}", retrieved_at=rec.summary_read_at or rec.loaded_at)
    what = "the project's reported summary" if rec.summary else "the project's plan, not what it achieved"
    prov = [ProvenanceEntry(field_name=f, source=src, note=f"CORDIS: {what}" if f == "abstract" else "CORDIS project record")
            for f in asset.populated_groundable_fields()]
    saved = save_asset(session, AssetBundle(asset=asset, provenance=prov), policy=gov)
    rec = session.merge(rec)
    rec.asset_id = saved.id
    _log(rec, by, "opened as an asset")
    session.commit()
    return saved


# -- lists, funnel, audit -----------------------------------------------------
def query(cfg: dict, *, q: str = "", view: str = "candidates", programme: str = "", result_type: str = "", level: str = "",
          country: str = "", route: str = "", area: str = ""):
    """The filtered list. Newest end date first: this is an order of reading, not a ranking."""
    R = ScreeningRecord
    s = select(R)
    if area != "all":  # the projects of the other clusters live on the results map (T43)
        s = s.where(R.scope != "cross")
    if view == "aside":
        s = s.where(func.jsonb_array_length(R.set_aside) > 0)
    elif view != "all":
        if view == "audit":
            s = s.where(R.audit_batch.is_not(None))
        elif view in cfg["triage"]:
            s = s.where(R.triage == view)
        else:
            s = s.where(func.jsonb_array_length(R.set_aside) == 0)
            if view == "todo":
                s = s.where(R.triage.is_(None))
            elif view == "outputs":
                s = s.where(R.card["outputs"].as_integer() > 0)
            elif view == "listed":
                s = s.where(func.jsonb_array_length(R.listings) > 0)
    for word in q.split()[:8]:
        like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        s = s.where(or_(R.title.ilike(like), R.acronym.ilike(like), R.objective.ilike(like), R.summary.ilike(like),
                        R.project_id == word))
    if programme:
        s = s.where(R.programme == programme)
    if result_type:
        s = s.where(func.coalesce(R.person_type, R.result_type, NONE) == result_type)
    if level.isdigit() and len(level) == 1:
        s = s.where(func.coalesce(R.person_level, R.clinical_level) == int(level))
    if country:
        s = s.where(R.countries.contains([country]))
    if route:
        s = s.where(func.coalesce(R.route, R.card["route"]["key"].astext) == route)
    return s


def count(session: Session, stmt) -> int:
    return session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0


def last_load(session: Session) -> ScreeningLoad | None:
    return session.scalars(select(ScreeningLoad).order_by(ScreeningLoad.at.desc()).limit(1)).first()


def funnel(session: Session, cfg: dict) -> list[tuple[str, int, str]]:
    ld = last_load(session)
    c = list((ld.counts or {}).values()) if ld else []
    out = [("Projects read", sum(x["projects_read"] for x in c), ""),
           ("In the two programme pillars", sum(x["in_programme"] for x in c), "")] if c else []
    out += [("Health", count(session, query(cfg, view="all")), "all"),
            ("To screen", count(session, query(cfg)), "candidates"),
            ("With a delivered output", count(session, query(cfg, view="outputs")), "outputs"),
            ("On an EU platform", count(session, query(cfg, view="listed")), "listed"),
            ("Kept", count(session, query(cfg, view="keep")), "keep"),
            ("Opened as assets", session.scalar(select(func.count()).select_from(ScreeningRecord)
                                                .where(ScreeningRecord.asset_id.is_not(None))) or 0, "")]
    return out


def draw_audit(session: Session, cfg: dict) -> int:
    """A random sample of the candidates (fixed seed, so it can be redrawn and checked)."""
    if session.scalar(select(func.count()).select_from(ScreeningRecord).where(
            ScreeningRecord.audit_batch.is_not(None), ScreeningRecord.triage.is_not(None))):
        raise ScreeningError("the audit has started: the sample can no longer change")
    ids = sorted(session.scalars(query(cfg).with_only_columns(ScreeningRecord.project_id)))
    if not ids:
        raise ScreeningError("load the CORDIS projects first")
    chosen = set(random.Random(int(cfg["audit"]["seed"])).sample(ids, min(int(cfg["audit"]["size"]), len(ids))))
    batch = date.today().isoformat()
    for r in session.scalars(select(ScreeningRecord).where(or_(ScreeningRecord.audit_batch.is_not(None),
                                                               ScreeningRecord.project_id.in_(chosen)))):
        r.audit_batch = batch if r.project_id in chosen else None
    session.flush()
    return len(chosen)


def audit_report(session: Session, cfg: dict) -> dict:
    from .usefulness import wilson

    sample = list(session.scalars(query(cfg, view="audit")))
    done = [r for r in sample if r.triage and r.person_type and r.person_level is not None]
    kept = sum(r.triage == "keep" for r in done)
    seen = [(r.engine_at_review or {}, r) for r in done]
    out = {"size": len(sample), "done": len(done), "candidates": count(session, query(cfg)),
           "kept": wilson(kept, len(done)),
           "type": wilson(sum(e.get("type") == r.person_type for e, r in seen), len(done)),
           "level": wilson(sum(e.get("level") == r.person_level for e, r in seen), len(done)),
           "level_near": wilson(sum(abs((e.get("level") or 0) - r.person_level) <= 1 for e, r in seen), len(done)),
           "reasons": Counter(cfg["exclusion_reasons"][r.reason] for r in done if r.reason).most_common()}
    return out


COLUMNS = ("project", "acronym", "title", "programme", "topic", "scheme", "end_date", "public_research_partners", "hospitals",
           "countries", "engine_result_type", "engine_clinical_level", "confidence_type", "delivered_outputs", "flags",
           "exploitation_signals", "suggested_route", "set_aside", "triage", "reason", "result_type", "clinical_level", "route",
           "next_action", "note", "link", "reviewed_by", "cordis_url", "eu_platform_pages", "innovation_radar")


def to_csv(records, cfg: dict) -> str:
    def safe(v) -> str:
        v = "" if v is None else str(v)
        return "'" + v if v.startswith(("=", "+", "-", "@", "\t", "\r")) else v  # never a live formula in a spreadsheet

    types, buf = cfg["result_types"], io.StringIO()
    w = csv.writer(buf)
    w.writerow(COLUMNS)
    for r in records:
        c = r.card
        w.writerow([safe(v) for v in (
            r.project_id, r.acronym, r.title, r.programme, r.topic, r.scheme, r.end_date,
            "; ".join(p["name"] for p in r.partners if p["type"] in cfg["set_aside"]["owner_types"]),
            "; ".join(c["clinical"]["hospitals"]), " ".join(r.countries),
            types[r.result_type]["label"] if r.result_type else "", f"C{r.clinical_level}",
            c["types"][0]["confidence"] if c["types"] else "",
            "; ".join(_clean(o["title"], 120) for o in r.outputs if o["kind"] == "output"),
            "; ".join(cfg["flags"][f["key"]]["label"] for f in c["flags"]),
            "; ".join(cfg["exploitation_words"][f["key"]]["label"] for f in c["exploitation"]),
            cfg["routes"][c["route"]["key"]], "; ".join(r.set_aside), cfg["triage"].get(r.triage, ""),
            cfg["exclusion_reasons"].get(r.reason, ""),
            "No identifiable type" if r.person_type == NONE else types[r.person_type]["label"] if r.person_type else "",
            "" if r.person_level is None else f"C{r.person_level}", cfg["routes"].get(r.route, ""), r.next_action, r.note,
            r.link, r.reviewed_by, r.url, " ".join(e["url"] for e in r.listings if e["url"]),
            "yes" if any(e["platform"] == "radar" or e.get("radar") for e in r.listings) else "")])
    return buf.getvalue()


