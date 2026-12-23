"""Map of candidate results of the EU projects, one row per result, all clusters (T43).

T41 keeps one record per project; a project can yield several results, or none that can be
named. This module lists the candidates from what the project **delivered** (its public
deliverables) and **reported** (the "work performed" part of its public summary), by the fixed
word rules of config/results_map.yaml. The plan is never a source of results.

Each candidate keeps the exact text it comes from, a link, and what the project itself says about
maturity (a TRL only when the project writes one, always as a quote). The Engine does not say who
owns a result, whether it is eligible, or how good it is. People confirm or reject each candidate;
a random sample measures how often the Engine is right.
"""

from __future__ import annotations

import hashlib
import io
import random
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path

import yaml
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, contains_eager

from .db.models import ScreeningRecord, ScreeningResult
from .screening import ScreeningError, Text, _clean, _log, _NEGATED, _pattern, find, quote_around

SOURCES = {"output": "Delivered", "summary": "Reported", "person": "Added by a person"}
HEALTH = {"project": "Health project", "possible": "Possible health use", "none": "No health use named"}
_TRL = re.compile(r"\bTRL[\s\-:]*(?:level\s*)?([1-9])(?:\s*(?:-|–|to|/|and)\s*(?:TRL[\s\-]*)?([1-9]))?(?!\d)", re.I)


def load_map_config(path: str = "config/results_map.yaml") -> dict:
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    for key in ("kinds", "made", "not_made", "maturity", "health", "clusters", "verdicts", "reasons", "sample"):
        if not cfg.get(key):
            raise ScreeningError(f"{path}: '{key}' is missing")
    return cfg


def cluster_of(basis: str, cfg: dict) -> str:
    hits = [p for p in cfg["clusters"] if (basis + ".").startswith(p + ".")]
    return cfg["clusters"][max(hits, key=len)]["key"] if hits else ""


def cluster_labels(cfg: dict) -> dict[str, str]:
    return {c["key"]: c["label"] for c in cfg["clusters"].values()}


# -- finding the candidates ---------------------------------------------------
@dataclass
class Candidate:
    source: str  # output | summary
    quote: str
    url: str
    kind: str
    also: list[dict] = field(default_factory=list)  # other versions of the same thing

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.source}|{self.quote}".encode()).hexdigest()[:20]


def kind_of(text: str, cfg: dict) -> str | None:
    """The kind named most often; the first in the config wins a tie."""
    best, top = None, 0
    for key, k in cfg["kinds"].items():
        n = len({m.group(0).lower() for m in _pattern(tuple(k["words"])).finditer(text)})
        if n > top:
            best, top = key, n
    return best


@lru_cache(maxsize=4)
def _skip(words: tuple[str, ...]) -> frozenset[str]:
    return frozenset(words)


def says_made(text: str, kind: str, cfg: dict) -> bool:
    """A "made" verb, not negated, close to the thing it speaks of."""
    things = [m.span() for m in _pattern(tuple(cfg["kinds"][kind]["words"])).finditer(text)]
    reach = int(cfg["made_reach"])
    for v in _pattern(tuple(cfg["made"])).finditer(text):
        if _NEGATED.search(text[max(0, v.start() - 40):v.start()]):
            continue
        if any(max(a - v.end(), v.start() - b) <= reach for a, b in things):
            return True
    return False


def _tokens(text: str, cfg: dict) -> frozenset[str]:
    skip = _skip(tuple(str(w) for w in cfg["version_words"]))
    return frozenset(t for t in re.findall(r"[a-z][a-z0-9\-]+", text.lower()) if t not in skip)


def _same(a: frozenset[str], b: frozenset[str], cfg: dict) -> bool:
    return bool(a and b) and len(a & b) / min(len(a), len(b)) >= float(cfg["same_result"]) and len(a & b) >= 3


_SPLIT = re.compile(r"(?<=[.;!?])\s+(?=[\"“'(•\-–\d]*[A-Z])|\s+[•▪●]\s+|\s+(?=(?:WP|Task)\s?\d)|\s+(?=\d{1,2}[.)]\s+[A-Z])")


def sentences(text: str) -> list[str]:
    return [s.strip(" -–•") for s in _SPLIT.split(text or "") if s and s.strip(" -–•")]


def candidates(rec: ScreeningRecord, cfg: dict) -> list[Candidate]:
    found: list[tuple[Candidate, frozenset[str]]] = []

    def add(c: Candidate) -> None:
        tok = _tokens(c.quote, cfg)
        for old, old_tok in found:
            if _same(tok, old_tok, cfg):
                if len(old.also) < 6:
                    old.also.append({"source": c.source, "quote": c.quote, "url": c.url})
                return
        found.append((c, tok))

    noise, least = _pattern(tuple(cfg["deliverable_noise"])), int(cfg["min_words"])
    for o in rec.outputs or []:
        if o["kind"] != "output":
            continue
        text = o["title"]
        head = text[:200]
        kind = kind_of(head, cfg)
        if kind and not noise.search(head) and len(_tokens(head, cfg)) >= least - 1:
            add(Candidate("output", text, o["url"] or rec.url, kind))
    not_made, taken = _pattern(tuple(cfg["not_made"])), 0
    for s in sentences(rec.summary or ""):
        if taken >= int(cfg["max_from_summary"]):
            break
        if len(s) > int(cfg["max_sentence"]) or len(s.split()) < least + 2 or not_made.search(s):
            continue
        if s.split()[-1].lower() in cfg["cut_after"]:
            continue
        kind = kind_of(s, cfg)
        if kind and says_made(s, kind, cfg):
            before = len(found)
            add(Candidate("summary", s, rec.summary_url or rec.url, kind))
            taken += len(found) > before
    return [c for c, _ in found][:int(cfg["max_per_project"])]


def maturity(texts: list[Text], cfg: dict) -> list[dict]:
    out = []
    for key, m in cfg["maturity"].items():
        hits = find(m["words"], texts, limit=320)
        if hits:
            out.append({"key": key, "quote": hits[0]["quote"], "source": hits[0]["source"], "url": hits[0]["url"]})
    return out


def reported_trl(rec: ScreeningRecord) -> dict | None:
    """The TRL the project writes, quoted. From the plan it is only what was intended."""
    texts = [("summary", rec.summary or "", rec.summary_url or rec.url)]
    texts += [("output", o["title"], o["url"] or rec.url) for o in rec.outputs or [] if o["kind"] == "output"]
    texts += [("objective", rec.objective or "", rec.url)]
    for source, text, url in texts:
        hits = list(_TRL.finditer(text))
        if hits:
            top = max(hits, key=lambda m: int(m.group(2) or m.group(1)))
            level = max(int(top.group(2) or 0), int(top.group(1)))
            return {"level": level, "planned": source == "objective", "source": source, "url": url,
                    "quote": quote_around(text, top.start(), top.end(), 320)}
    return None


def health_link(rec: ScreeningRecord, cfg: dict) -> dict:
    """Is a health use visible? By programme part, by CORDIS field of science, or in the project's words."""
    if rec.scope == "health":
        return {"key": "project", "evidence": []}
    h = cfg["health"]
    texts = [Text("title", rec.title or "", rec.url), Text("objective", rec.objective or "", rec.url)]
    texts += [Text("output", o["title"], o["url"] or rec.url) for o in rec.outputs or [] if o["kind"] == "output"]
    if rec.summary:
        texts.append(Text("summary", rec.summary, rec.summary_url or rec.url))
    hits = find(h["words"], texts, but=h["not"])
    seen, best = set(), []
    for x in hits:
        if x["quote"] not in seen:
            seen.add(x["quote"])
            best.append({k: x[k] for k in ("phrase", "quote", "source", "url")})
    enough = len({x["phrase"].lower() for x in hits}) >= int(h["min_phrases"]) or any(x["source"] == "title" for x in hits)
    if rec.scope == "other" or enough:  # "other": CORDIS files it under a medical field of science
        return {"key": "possible", "evidence": best[:3], "field": rec.scope == "other"}
    return {"key": "none", "evidence": []}


def sync(rec: ScreeningRecord, cfg: dict) -> None:
    """Redraw the candidates of one project from its stored texts. What a person answered always stays."""
    link = health_link(rec, cfg)
    rec.health_link = link["key"]
    rec.card = {**(rec.card or {}), "health": link, "trl": reported_trl(rec)}
    have = {r.key: r for r in rec.results}
    wanted = candidates(rec, cfg)
    for i, c in enumerate(wanted):
        r = have.get(c.key)
        if r is None:
            r = ScreeningResult(key=c.key, source=c.source, quote=c.quote, sample=False)
            rec.results.append(r)
        r.position, r.kind, r.url, r.also, r.current = i, c.kind, c.url, c.also, True
        r.maturity = maturity([Text(c.source, c.quote, c.url)], cfg)
    keys = {c.key for c in wanted}
    for r in list(rec.results):
        if r.key not in keys and r.source != "person":
            if r.verdict or r.sample:
                r.current = False
            else:
                rec.results.remove(r)


# -- people -------------------------------------------------------------------
def review(session: Session, res: ScreeningResult, cfg: dict, *, by: str, verdict: str, reason: str = "", name: str = "") -> None:
    if verdict not in cfg["verdicts"]:
        raise ScreeningError("say whether it is a usable result")
    if verdict == "not" and reason not in cfg["reasons"]:
        raise ScreeningError("say why it is not a usable result")
    res.verdict, res.reason, res.name = verdict, reason if verdict == "not" else None, _clean(name)[:300] or None
    res.reviewed_by, res.reviewed_at = by, datetime.now(timezone.utc)
    _log(res.record, by, f"{cfg['verdicts'][verdict]}: {_clean(res.name or res.quote, 80)}")
    session.flush()


def add_by_hand(session: Session, rec: ScreeningRecord, cfg: dict, *, by: str, name: str, kind: str, url: str) -> ScreeningResult:
    """A result the rules missed. It needs the page where it can be checked."""
    name, url = _clean(name)[:600], url.strip()
    if len(name.split()) < 3:
        raise ScreeningError("describe the result in a few words")
    if kind not in cfg["kinds"]:
        raise ScreeningError("choose what kind of result it is")
    if not re.match(r"https://[^\s<>\"']+$", url):
        raise ScreeningError("add the address of the page that describes it, starting with https://")
    key = hashlib.sha256(f"person|{name}".encode()).hexdigest()[:20]
    if any(r.key == key for r in rec.results):
        raise ScreeningError("this result is already there")
    res = ScreeningResult(key=key, source="person", quote=name, url=url, kind=kind, position=90, also=[], maturity=[], current=True,
                          sample=False, verdict="real", reviewed_by=by, reviewed_at=datetime.now(timezone.utc))
    rec.results.append(res)
    _log(rec, by, f"result added: {_clean(name, 80)}")
    session.flush()
    return res


# -- the map ------------------------------------------------------------------
VIEWS = {"open": "All except rejected", "real": "Confirmed by a person", "todo": "Not checked yet", "not": "Rejected",
         "sample": "Check sample"}


def query(cfg: dict, *, q: str = "", view: str = "open", cluster: str = "", health: str = "", kind: str = "", source: str = "",
          country: str = "", maturity: str = ""):
    R, P = ScreeningResult, ScreeningRecord
    s = select(R).join(R.record).options(contains_eager(R.record)).where(func.jsonb_array_length(P.set_aside) == 0)
    if view == "sample":
        s = s.where(R.sample)
    elif view in ("real", "not"):
        s = s.where(R.verdict == view)
    elif view == "todo":
        s = s.where(R.verdict.is_(None), R.current)
    else:
        s = s.where(func.coalesce(R.verdict, "") != "not", R.current)
    for word in q.split()[:8]:
        like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        s = s.where(or_(R.quote.ilike(like), R.name.ilike(like), P.title.ilike(like), P.acronym.ilike(like), P.project_id == word))
    if cluster:
        s = s.where(P.cluster == cluster)
    if health == "any":
        s = s.where(P.health_link != "none")
    elif health in HEALTH:
        s = s.where(P.health_link == health)
    if kind in cfg["kinds"]:
        s = s.where(R.kind == kind)
    if source in SOURCES:
        s = s.where(R.source == source)
    if country:
        s = s.where(P.countries.contains([country]))
    if maturity in cfg["maturity"]:
        s = s.where(R.maturity.contains([{"key": maturity}]))
    return s


def ordered(stmt):
    """Newest project first: an order of reading, not a ranking."""
    return stmt.order_by(ScreeningRecord.end_date.desc().nulls_last(), ScreeningRecord.project_id, ScreeningResult.position)


def overview(session: Session, cfg: dict) -> dict:
    """Projects and candidates, by part of the programme, with what is still unread."""
    P, R = ScreeningRecord, ScreeningResult
    ok = func.jsonb_array_length(P.set_aside) == 0
    n = select(R.record_id, func.count().label("n")).where(R.current, func.coalesce(R.verdict, "") != "not").group_by(R.record_id).subquery()
    rows = session.execute(select(
        P.cluster, func.count(), func.count(P.summary), func.count().filter(P.health_link != "none"), func.count(n.c.n),
        func.coalesce(func.sum(n.c.n), 0), func.coalesce(func.sum(n.c.n).filter(P.health_link != "none"), 0),
        func.count().filter(P.summary.is_(None), P.summary_checked_at.is_(None)))
        .outerjoin(n, n.c.record_id == P.id).where(ok).group_by(P.cluster)).all()
    names = ("projects", "summaries", "health", "with_result", "results", "health_results", "unread")
    labels = cluster_labels(cfg)
    order = list(labels)
    table = [{"key": r[0], "label": labels.get(r[0], "Other"), **{k: int(v) for k, v in zip(names, r[1:])}} for r in rows]
    table.sort(key=lambda x: order.index(x["key"]) if x["key"] in order else 99)
    return {"rows": table, "total": {k: sum(x[k] for x in table) for k in names},
            "confirmed": session.scalar(select(func.count()).select_from(R).where(R.verdict == "real")) or 0}


def draw_sample(session: Session, cfg: dict) -> int:
    """Random candidates, fixed seed. Once somebody has answered on one, the sample stays."""
    R = ScreeningResult
    if session.scalar(select(func.count()).select_from(R).where(R.sample, R.verdict.is_not(None))):
        raise ScreeningError("the check has started: the sample can no longer change")
    stmt = query(cfg, view="open").where(R.source != "person", R.verdict.is_(None))
    ids = sorted(session.execute(stmt.with_only_columns(R.key, R.id)).all(), key=lambda x: (x[0], str(x[1])))
    if not ids:
        raise ScreeningError("load the CORDIS projects first")
    chosen = {i for _, i in random.Random(int(cfg["sample"]["seed"])).sample(ids, min(int(cfg["sample"]["size"]), len(ids)))}
    for r in session.scalars(select(R).where(or_(R.sample, R.id.in_(chosen)))):
        r.sample = r.id in chosen
    session.flush()
    return len(chosen)


def sample_report(session: Session, cfg: dict) -> dict:
    from collections import Counter

    from .usefulness import wilson

    got = list(session.scalars(query(cfg, view="sample")))
    done = [r for r in got if r.verdict]

    def share(rows):
        return wilson(sum(r.verdict == "real" for r in rows), len(rows))

    return {"size": len(got), "done": len(done), "real": share(done),
            "by_source": [(SOURCES[s], share([r for r in done if r.source == s])) for s in ("output", "summary")],
            "reasons": Counter(cfg["reasons"][r.reason] for r in done if r.reason).most_common()}


# -- Excel --------------------------------------------------------------------
COLUMNS = (("Result", 60), ("Kind", 22), ("Evidence", 14), ("Reported maturity", 26), ("TRL the project states", 14),
           ("Health link", 20), ("Why health", 40), ("Project", 18), ("Project title", 44), ("Part of the programme", 32),
           ("Project ends", 13), ("Public and research partners", 44), ("Countries", 18), ("Source text", 60), ("Source link", 30),
           ("CORDIS", 30), ("EU platform page", 30), ("Checked", 18), ("Reason", 22), ("Checked by", 16))


def _cell(v) -> str:
    """Never a live formula, never a character Excel refuses."""
    v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", "" if v is None else str(v))[:32000]
    return "'" + v if v.startswith(("=", "+", "-", "@", "\t", "\r")) else v


def excel_row(r: ScreeningResult, cfg: dict, owner_types) -> list:
    p, card = r.record, r.record.card or {}
    trl, health = card.get("trl"), card.get("health") or {}
    return [_cell(v) for v in (
        r.name or _clean(r.quote, int(cfg["max_name"])), cfg["kinds"][r.kind]["label"], SOURCES[r.source],
        "; ".join(cfg["maturity"][m["key"]]["label"] for m in r.maturity),
        (f"TRL {trl['level']}" + (" (planned)" if trl["planned"] else "")) if trl else "",
        HEALTH[p.health_link], " | ".join(e["quote"] for e in health.get("evidence", [])[:2]),
        p.acronym, p.title, cluster_labels(cfg).get(p.cluster, ""))] + [p.end_date] + [_cell(v) for v in (
        "; ".join(f"{x['name']} ({x['country']})" for x in p.partners if x["type"] in owner_types), " ".join(p.countries), r.quote, r.url,
        p.url, " ".join(e["url"] for e in p.listings if e["url"]), cfg["verdicts"].get(r.verdict, "Not checked"),
        cfg["reasons"].get(r.reason, ""), r.reviewed_by)]


def to_excel(session: Session, stmt, cfg: dict, *, owner_types, note: str = "") -> bytes:
    """The map as a workbook, streamed row by row to stay small on a modest host."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook(write_only=True)
    about = wb.create_sheet("Read me")
    about.column_dimensions["A"].width = 110
    ov = overview(session, cfg)["total"]
    lines = ["Map of candidate results from EU projects", "",
             f"Made on {date.today().isoformat()} from CORDIS open data (European Union, CC BY 4.0). {note}".strip(), "",
             f"{ov['projects']} projects, finished or ending within six months, with a public partner; {ov['summaries']} public summaries read; "
             f"{ov['with_result']} projects with at least one candidate.", "",
             "Each row is a candidate found by fixed word rules. It is a lead until a person checks it.",
             "Evidence: Delivered = a public deliverable. Reported = the project's public summary.",
             "TRL: only when the project writes one. 'Planned' means it comes from the project's plan.",
             "Health link: Possible = health words in the project's texts, or a medical field of science in CORDIS.",
             "Partners are not owners: CORDIS does not say who owns a result.", "The order is by date. It is not a ranking."]
    for i, text in enumerate(lines):
        c = WriteOnlyCell(about, value=text)
        c.font, c.alignment = Font(name="Arial", size=14 if i == 0 else 10, bold=i == 0), Alignment(wrap_text=True, vertical="top")
        about.append([c])
    ws = wb.create_sheet("Results")
    ws.freeze_panes = "B2"
    for i, (_, w) in enumerate(COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    head = []
    for title, _ in COLUMNS:
        c = WriteOnlyCell(ws, value=title)
        c.font, c.fill = Font(name="Arial", size=10, bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3A5F")
        c.alignment = Alignment(wrap_text=True, vertical="center")
        head.append(c)
    ws.append(head)
    font, top, n = Font(name="Arial", size=10), Alignment(vertical="top", wrap_text=True), 1
    for r in session.scalars(ordered(stmt).limit(int(cfg["excel_max_rows"])).execution_options(yield_per=200)):
        cells = []
        for v in excel_row(r, cfg, owner_types):
            c = WriteOnlyCell(ws, value=v)
            c.font, c.alignment = font, top
            if isinstance(v, date):
                c.number_format = "yyyy-mm-dd"
            cells.append(c)
        ws.append(cells)
        n += 1
    ws.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{n}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
