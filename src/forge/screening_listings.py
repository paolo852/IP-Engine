"""Which screened projects have a page on the EU's own showcases of results (T42).

* **Horizon Results Platform** and **EU Innovation Platform**: one public search API of the
  Funding & Tenders Portal serves both; results meant for the market moved to the second in June 2026.
* **Innovation Radar**: its site refuses automated reading, so it is never fetched. What reaches us
  is the mark the Commission put on some of those pages, plus links a person adds by hand or by CSV.

The platforms' terms reserve what the partners wrote (title, description, type, needs): reuse needs
their agreement. So the request does not ask for those fields and nothing of them is stored: only the
page number, the project number, dates and the Commission's own Radar mark. People read the page.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .connectors.http import HttpError
from .db.models import ScreeningRecord
from .screening import ScreeningError, _log, refresh

# Asked by name: anything else (texts, needs, account names) never leaves the portal.
FIELDS = ("id", "projectId", "isMarketInnovation", "isRadar", "innovationRadar", "reviewDateIR", "publicationDate")
_BOUNDARY = "forge-listings"


def _page(cfg: dict, transport, number: int) -> dict:
    p = cfg["listings"]
    parts = {"languages": ["en"], "displayFields": list(FIELDS), "sort": {"field": "id", "order": "ASC"},
             "query": {"bool": {"must": [{"terms": {"type": [p["type"]]}}]}}}
    body = "".join(f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{k}"; filename="blob"\r\n'
                   f"Content-Type: application/json\r\n\r\n{json.dumps(v)}\r\n" for k, v in parts.items()) + f"--{_BOUNDARY}--\r\n"
    url = p["api"] + "?" + urlencode({"apiKey": p["index"], "text": "***", "pageSize": p["page_size"], "pageNumber": number})
    try:
        resp = transport.request("POST", url, data=body.encode(), timeout=40.0,
                                 headers={"Content-Type": f"multipart/form-data; boundary={_BOUNDARY}"})
    except (HttpError, OSError) as exc:
        raise ScreeningError("the EU platforms cannot be reached now: try again later") from exc
    if resp.status != 200:
        raise ScreeningError(f"the EU platforms answered {resp.status}: try again later")
    try:
        got = json.loads(resp.body)
        return {"total": int(got["totalResults"]), "results": list(got["results"])}
    except (ValueError, KeyError, TypeError) as exc:
        raise ScreeningError("the EU platforms sent an answer that cannot be read") from exc


def _day(value: str) -> str:
    """'2026-06-18T08:30:24.000+0000' or milliseconds since 1970 -> '2026-06-18'; else ''."""
    try:
        if value.isdigit():
            return datetime.fromtimestamp(int(value) / 1000, timezone.utc).date().isoformat()
        return date.fromisoformat(value[:10]).isoformat()
    except (ValueError, OverflowError, OSError):
        return ""


def _entry(meta: dict, cfg: dict) -> tuple[str, dict] | None:
    def one(key: str) -> str:
        v = meta.get(key) or [""]
        return str(v[0] if isinstance(v, list) else v)

    pid, rid = one("projectId"), one("id")
    if not (re.fullmatch(r"\d{4,12}", pid) and re.fullmatch(r"\d{1,12}", rid)):
        return None
    platform = "euip" if one("isMarketInnovation") == "true" else "hrp"
    out = {"platform": platform, "id": rid, "url": cfg["platforms"][platform]["page"].format(id=rid),
           "published": _day(one("publicationDate"))}
    if one("isRadar") == "yes":  # 'noShow' means it must not be shown: treated as no mark
        out["radar"] = {"level": cfg["listings"]["radar_levels"].get(one("innovationRadar"), ""), "date": _day(one("reviewDateIR"))}
    return pid, out


def fetch(cfg: dict, transport, *, sleep=time.sleep) -> tuple[dict[str, list[dict]], int]:
    """Every published page, by project number. All or nothing: a partial read would look like 'no page'."""
    first = _page(cfg, transport, 1)
    total, results = first["total"], first["results"]
    size = int(cfg["listings"]["page_size"])
    if not 0 < total <= int(cfg["listings"]["max_results"]):
        raise ScreeningError(f"the EU platforms reported {total} results: not plausible, nothing was changed")
    for n in range(2, -(-total // size) + 1):
        sleep(float(cfg["listings"]["pause_seconds"]))
        results += _page(cfg, transport, n)["results"]
    if len({r.get("reference") for r in results}) != total:
        raise ScreeningError("the list changed while it was being read: try again")
    found: dict[str, dict[str, dict]] = {}
    for r in results:
        got = _entry(r.get("metadata") or {}, cfg)
        if got:
            found.setdefault(got[0], {})[got[1]["url"]] = got[1]
    return {pid: sorted(v.values(), key=lambda e: e["published"], reverse=True) for pid, v in found.items()}, total


def update_listings(session: Session, cfg: dict, transport, *, sleep=time.sleep) -> dict:
    """Redraw what the platforms say; links a person added always stay."""
    found, total = fetch(cfg, transport, sleep=sleep)
    R = ScreeningRecord
    real = R.synthetic.is_(False)
    matched = changed = 0
    for rec in session.scalars(select(R).where(real, (func.jsonb_array_length(R.listings) > 0) | R.project_id.in_(list(found)))):
        by_hand = [e for e in rec.listings if e.get("by")]
        auto = found.get(rec.project_id, [])
        matched += bool(auto)
        known = {e["url"] for e in auto}
        new = auto + [e for e in by_hand if e["url"] not in known]
        if new != rec.listings:
            rec.listings = new
            refresh(rec, cfg)
            changed += 1
    session.execute(update(R).where(real).values(listings_checked_at=datetime.now(timezone.utc)))
    session.flush()
    return {"published": total, "projects": len(found), "matched": matched, "changed": changed}


def checked_at(session: Session) -> datetime | None:
    """When every real record was last compared with the platforms (None if some never were)."""
    R = ScreeningRecord
    n, seen, oldest = session.execute(select(func.count(), func.count(R.listings_checked_at), func.min(R.listings_checked_at))
                                      .where(R.synthetic.is_(False))).one()
    return oldest if n and n == seen else None


def is_fresh(session: Session, days: int) -> bool:
    at = checked_at(session)
    return bool(at and at > datetime.now(timezone.utc) - timedelta(days=days))


# -- links added by people ----------------------------------------------------
def platform_of(url: str, cfg: dict) -> str:
    """The platform is read from the address; other sites are refused."""
    ok = re.fullmatch(r"https://[^\s<>\"'\\]{1,1000}", url)
    parts = urlsplit(url) if ok else None
    for key, p in cfg["platforms"].items():
        if parts and parts.netloc == p["host"] and parts.path.startswith(p["path"]) and len(parts.path) > len(p["path"]):
            return key
    raise ScreeningError("paste the address of the result's own page on Innovation Radar, the EU Innovation Platform "
                         "or the Horizon Results Platform")


def add_link(session: Session, rec: ScreeningRecord, cfg: dict, *, by: str, url: str) -> bool:
    url = url.strip()
    key = platform_of(url, cfg)
    if any(e["url"] == url for e in rec.listings or []):
        return False
    rec.listings = [*(rec.listings or []), {"platform": key, "id": "", "url": url, "published": "", "by": by,
                                            "added": date.today().isoformat()}]
    refresh(rec, cfg)
    _log(rec, by, f"added a page on {cfg['platforms'][key]['label']}")
    session.flush()
    return True


def remove_link(session: Session, rec: ScreeningRecord, cfg: dict, *, by: str, url: str) -> None:
    keep = [e for e in rec.listings or [] if not (e.get("by") and e["url"] == url)]
    if len(keep) == len(rec.listings or []):
        raise ScreeningError("only a link added by a person can be removed")
    rec.listings = keep
    refresh(rec, cfg)
    _log(rec, by, "removed a page added by hand")
    session.flush()


def import_links(session: Session, text: str, cfg: dict, *, by: str) -> dict:
    """CSV with ``project_id`` and ``url``; other columns are not read. Any bad line stops it all."""
    first = text.lstrip("\ufeff").split("\n", 1)[0]
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")), delimiter=";" if first.count(";") > first.count(",") else ",")
    if not {"project_id", "url"} <= set(reader.fieldnames or []):
        raise ScreeningError("the file needs the columns project_id and url")
    todo, errors, unknown = [], [], 0
    for row in reader:
        pid, url = (row["project_id"] or "").strip(), (row["url"] or "").strip()
        try:
            platform_of(url, cfg)
        except ScreeningError:
            errors.append(f"line {reader.line_num}: not the page of a result on one of the three platforms")
            continue
        rec = session.scalars(select(ScreeningRecord).where(ScreeningRecord.project_id == pid)).first()
        if rec is None:
            unknown += 1  # the source covers every field, the screening only health
        else:
            todo.append((rec, url))
    if errors:
        raise ScreeningError("; ".join(errors[:10]) + (f"; and {len(errors) - 10} more" if len(errors) > 10 else ""))
    added = sum(add_link(session, rec, cfg, by=by, url=url) for rec, url in todo)
    return {"added": added, "already_there": len(todo) - added, "not_in_screening": unknown}
