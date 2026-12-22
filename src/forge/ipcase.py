"""IP check (T39): the file that ties what a product does to the rights it needs, the
evidence available and the effect on the licence terms.

One case answers one decision (acquire/licence, file, make/sell, price). It never
concludes: a freedom-to-operate check cannot be "closed" here, an opinion cannot be
signed and a project cannot be discarded. What the module does by fixed rules:

* **Open points** (``gaps``) — recomputed on the record every time: each says which
  document or test is missing, whom to ask and whether it is critical.
* **Comparisons** — claim element by claim element, each row quoting BOTH texts. A row
  without both quotes, with counter-evidence or with a number that contradicts it is
  suspended, never counted. Dependent claims include their parents; alternatives count as
  one element; numeric ranges are checked by the software.
* **Dates of prior art** — published before the relevant date: novelty and inventive step;
  earlier European application published later: novelty only (Art. 54(3), 56 EPC).
* **Freedom to operate per country** — third-party titles against each activity, with the
  limits of the search (age, 18 unpublished months, unavailable sources).
* **Price** — with/without cash flows, probability, third-party royalty, break-even.
* **Targeted reopening** — a new version, country or right reopens only what depends on it.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import ConfigError, _read_yaml
from .db.models import (
    Asset,
    IpCase,
    IpElement,
    IpEvent,
    IpFinding,
    IpReference,
    IpRight,
    IpScenario,
    IpSearch,
    IpVersion,
)
from .enrichment.doc_extraction import _norm
from .enrichment.dossier import _number_in
from .governance import AuthorizationError, permissions_for

QUESTIONS = {"acquire": "Acquire, license or invest", "file": "File a patent",
             "make_sell": "Make or sell the product", "price": "Set a price"}
DECISIONS = {
    "acquire": {"option": "Take an option", "sign_with_conditions": "Sign, with conditions", "sign": "Sign",
                "archive": "Archive, with reasons"},
    "file": {"file": "File", "keep_secret": "Keep it secret", "search_more": "Search or test more first",
             "archive": "Archive, with reasons"},
    "make_sell": {"proceed": "Proceed", "license_in": "Seek a licence", "modify": "Modify the product",
                  "postpone": "Postpone the launch", "archive": "Archive, with reasons"},
    "price": {"offer": "Make the offer", "renegotiate": "Renegotiate", "archive": "Archive, with reasons"},
}
# decisions that commit the organisation: open critical points must be turned into conditions
COMMITTING = ("sign", "sign_with_conditions", "option", "file", "proceed", "offer")
AREAS = {"rights": "Rights available", "patentability": "Patentability", "fto": "Freedom to operate",
         "value": "Price", "product": "Product"}
# which areas matter first for each decision
AREA_ORDER = {"acquire": ("product", "rights", "fto", "value", "patentability"),
              "file": ("product", "patentability", "rights", "fto", "value"),
              "make_sell": ("product", "fto", "rights", "value", "patentability"),
              "price": ("value", "product", "rights", "fto", "patentability")}
NATURES = {"fact": "Fact", "interpretation": "Interpretation", "missing": "Missing information"}
ACTIVITIES = {"make": "Make", "sell": "Sell", "import": "Import", "use": "Use"}
RIGHT_KINDS = {"patent": "Patent", "know_how": "Know-how", "software": "Software", "data": "Data",
               "secret": "Trade secret", "design": "Design", "trademark": "Trade mark"}
PURPOSES = {"own": "Right offered to us", "fto": "Third-party title", "prior_art": "Prior art"}
REF_KINDS = {"patent": "Granted patent", "ep_application": "European application",
             "other_application": "Other patent application", "article": "Article", "thesis": "Thesis",
             "poster": "Poster or talk", "own_disclosure": "The authors' own disclosure"}
RESULTS = {"match": "Match", "difference": "Difference", "missing": "Missing information"}
STATUSES = {"in_force": "In force", "pending": "Pending application", "ceased": "Ceased",
            "not_filed": "No title there", "unknown": "Unknown"}
YES_NO = ("yes", "no", "unknown")


class IpCaseError(ValueError):
    """The change is refused; the message says why in plain words."""


def load_ipcase_config(path: str = "config/ipcase.yaml") -> dict:
    cfg = dict(_read_yaml(str(path)) or {})
    for key in ("search_max_age_days", "unpublished_months", "status_max_age_days", "disclosure_alert_days"):
        if not isinstance(cfg.get(key), int) or isinstance(cfg[key], bool) or cfg[key] < 0:
            raise ConfigError(f"ipcase.{key} must be a whole number of 0 or more")
    if not all(isinstance(c, str) and len(c) == 2 for c in cfg.get("epc_countries") or [None]):
        raise ConfigError("ipcase.epc_countries must list two-letter codes (quote \"NO\")")
    steps = (cfg.get("valuation") or {}).get("royalty_steps") or []
    if not steps or any(not isinstance(s, (int, float)) or not 0 <= s < 1 for s in steps):
        raise ConfigError("ipcase.valuation.royalty_steps must be shares between 0 and 1")
    da = cfg.get("design_around") or {}
    if not 0 <= float(da.get("max_cost_share", -1)) <= 1 or not 0 <= float(da.get("max_performance_loss_pct", -1)) <= 100:
        raise ConfigError("ipcase.design_around needs max_cost_share (0-1) and max_performance_loss_pct (0-100)")
    return cfg


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(text) -> str:
    return " ".join(str(text or "").split())


def _need(value, what: str) -> str:
    value = _clean(value)
    if not value:
        raise IpCaseError(f"{what} is required")
    return value


def _one_of(value, allowed, what: str) -> str:
    if value not in allowed:
        raise IpCaseError(f"{what} must be one of: {', '.join(allowed)}")
    return value


def _country(value) -> str:
    code = _clean(value).upper()
    if len(code) != 2 or not code.isalpha():
        raise IpCaseError(f"country {value!r}: use the two-letter code (IT, DE…)")
    return code


def countries_of(text) -> list[str]:
    out = []
    for part in str(text or "").replace(";", ",").replace(" ", ",").split(","):
        if part.strip():
            c = _country(part)
            if c not in out:
                out.append(c)
    return out


def minus_months(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 - months, 12)
    return date(y, m + 1, min(d.day, monthrange(y, m + 1)[1]))


def log(session: Session, case: IpCase, by: str, text: str) -> None:
    case.events.append(IpEvent(by=by, text=text, at=_now()))
    session.flush()


# -- access ---------------------------------------------------------------------------
def can_see(principal, gov, case: IpCase) -> bool:
    """IP cases are for the roles that work on them; a confidential one only for its
    author, the IP counsel and view_confidential."""
    try:
        perms = permissions_for(principal.role, gov)
    except AuthorizationError:
        return False
    if not perms & {"ip_case", "ip_review", "decide"}:
        return False
    return (not case.confidential) or case.created_by == principal.name or bool(
        perms & {"ip_review", "view_confidential"})


# -- building the case ----------------------------------------------------------------
def create_case(session: Session, asset: Asset, *, title: str, question: str, by: str, confidential: bool = False,
                relevant_date: date | None = None) -> IpCase:
    case = IpCase(asset_id=asset.id, title=_need(title, "a title")[:200],
                  question=_one_of(question, QUESTIONS, "the decision"), confidential=bool(confidential),
                  relevant_date=relevant_date, created_by=by, activities=[], disclosures=[], variants=[], decisions=[])
    session.add(case)
    session.flush()
    log(session, case, by, f"case opened: {QUESTIONS[question].lower()}")
    return case


def current_version(case: IpCase) -> IpVersion | None:
    return max(case.versions, key=lambda v: v.seq, default=None)


def _reopen(case: IpCase, why: str, test) -> int:
    n = 0
    for f in case.findings:
        if f.status == "settled" and test(f.depends or {}):
            f.status, f.reopened_why = "reopened", why
            n += 1
    return n


def add_version(session: Session, case: IpCase, *, label: str, description: str, source: str, by: str) -> dict:
    """A new product version. Comparisons are carried over: a match whose product quote is
    still in the new text keeps its review; everything else must be compared again (a
    difference can disappear because of something added elsewhere)."""
    label, source = _need(label, "a version name")[:64], _need(source, "the document the description comes from")
    if not (description or "").strip():
        raise IpCaseError("the product description is required: comparisons quote it")
    if any(v.label.lower() == label.lower() for v in case.versions):
        raise IpCaseError(f"version {label} already exists — a changed product is a new version")
    old = current_version(case)
    new = IpVersion(seq=(old.seq + 1 if old else 1), label=label, description=description.strip(), source=source,
                    created_by=by)
    case.versions.append(new)
    session.flush()
    kept = again = 0
    if old is not None:
        text = _norm(new.description)
        for e in [e for e in case.elements if e.version_id == old.id]:
            still = e.result == "match" and e.product_quote and _norm(e.product_quote) in text and not e.recheck
            kept, again = kept + bool(still), again + (not still)
            case.elements.append(IpElement(
                reference_id=e.reference_id, version_id=new.id, claim_no=e.claim_no, depends_on=e.depends_on,
                alt_group=e.alt_group, position=e.position, text=e.text, result=e.result, ref_quote=e.ref_quote,
                product_quote=e.product_quote, numeric=e.numeric, note=e.note, counter=e.counter, origin=e.origin,
                created_by=e.created_by, reviewed_by=e.reviewed_by if still else None,
                reviewed_at=e.reviewed_at if still else None,
                recheck=None if still else f"compared with {old.label}: compare again with {label}"))
    why = f"product changed: {label}" + (f" replaces {old.label}" if old else "")
    reopened = _reopen(case, why, lambda d: d.get("version")) if old else 0
    log(session, case, by, why + (f"; {again} comparison row(s) to redo, {kept} kept, {reopened} conclusion(s) reopened"
                                  if old else ""))
    return {"version": new, "kept": kept, "again": again, "reopened": reopened}


def confirm_version(session: Session, case: IpCase, version: IpVersion, *, by: str) -> None:
    version.confirmed_by, version.confirmed_at = by, _now()
    log(session, case, by, f"version {version.label} confirmed as the product to assess")


def set_activities(session: Session, case: IpCase, rows: list[dict], *, by: str) -> dict:
    """Replace the list of activities. Only conclusions on countries whose activities
    changed are reopened."""
    clean = []
    for r in rows:
        start = _clean(r.get("start"))
        if start:
            try:
                date.fromisoformat(start)
            except ValueError as exc:
                raise IpCaseError(f"start date {start!r}: use YYYY-MM-DD") from exc
        clean.append({"country": _country(r.get("country")), "activity": _one_of(r.get("activity"), ACTIVITIES, "activity"),
                      "by": _clean(r.get("by")), "third_party": bool(r.get("third_party")), "start": start,
                      "market": _clean(r.get("market"))})
    if len({(r["country"], r["activity"]) for r in clean}) != len(clean):
        raise IpCaseError("each country + activity can appear once")
    before = {json.dumps(r, sort_keys=True): r["country"] for r in case.activities or []}
    after = {json.dumps(r, sort_keys=True): r["country"] for r in clean}
    changed = {before.get(k) or after.get(k) for k in set(before) ^ set(after)}
    case.activities = sorted(clean, key=lambda r: (r["country"], r["activity"]))
    n = _reopen(case, f"activities changed in {', '.join(sorted(changed))}",
                lambda d: changed & set(d.get("countries") or [])) if changed else 0
    if changed:
        log(session, case, by, f"activities changed in {', '.join(sorted(changed))}; {n} conclusion(s) reopened")
    session.flush()
    return {"changed": sorted(changed), "reopened": n}


def save_right(session: Session, case: IpCase, *, by: str, right: IpRight | None = None, kind: str, name: str,
               holder: str = "", grantor: str = "", grant_document: str = "", contributors: str = "",
               terms: dict | None = None, source: str = "") -> IpRight:
    terms = {k: v for k, v in (terms or {}).items() if v not in (None, "", [], "unknown")}
    for k in ("exclusive", "sublicence", "commercial_use", "public_funding"):
        if k in terms:
            _one_of(terms[k], YES_NO, k.replace("_", " "))
    if "territories" in terms and terms["territories"] != "worldwide":
        terms["territories"] = countries_of(",".join(terms["territories"]) if isinstance(terms["territories"], list)
                                            else terms["territories"])
    values = dict(kind=_one_of(kind, RIGHT_KINDS, "the kind of right"), name=_need(name, "a name")[:200],
                  holder=_clean(holder) or None, grantor=_clean(grantor) or None,
                  grant_document=_clean(grant_document) or None, contributors=_clean(contributors) or None,
                  terms=terms, source=_need(source, "the document or register this comes from"))
    if right is None:
        right = IpRight(**values)
        case.rights.append(right)
        session.flush()
        log(session, case, by, f"right added: {right.name}")
        return right
    changed = [k for k, v in values.items() if getattr(right, k) != v]
    for k, v in values.items():
        setattr(right, k, v)
    if changed:
        rid = str(right.id)
        n = _reopen(case, f"right changed: {right.name}", lambda d: rid in (d.get("rights") or []))
        log(session, case, by, f"right changed: {right.name} ({', '.join(changed)}); {n} conclusion(s) reopened")
    return right


def add_reference(session: Session, case: IpCase, *, by: str, purpose: str, kind: str, title: str, source: str,
                  number: str = "", family: str = "", published_on: date | None = None,
                  effective_on: date | None = None, text: str = "") -> IpReference:
    _one_of(purpose, PURPOSES, "the purpose")
    _one_of(kind, REF_KINDS, "the kind of document")
    if purpose != "prior_art" and kind not in ("patent", "ep_application", "other_application"):
        raise IpCaseError("only patents and applications can be compared as rights")
    if published_on and effective_on and published_on < effective_on:
        raise IpCaseError("a document cannot be published before its filing or priority date")
    number = _clean(number).upper().replace(" ", "")
    if number and any(r.number == number and r.purpose == purpose for r in case.references):
        raise IpCaseError(f"{number} is already in the case")
    ref = IpReference(purpose=purpose, kind=kind, title=_need(title, "a title"), number=number or None,
                      family=_clean(family) or None, published_on=published_on, effective_on=effective_on,
                      text=(text or "").strip(), source=_need(source, "where the document was found"), statuses={})
    case.references.append(ref)
    session.flush()
    log(session, case, by, f"{PURPOSES[purpose].lower()} added: {ref.number or ref.title}")
    return ref


def set_status(session: Session, case: IpCase, ref: IpReference, *, by: str, country: str, status: str, source: str,
               checked: date, expires: date | None = None, today: date | None = None) -> None:
    if ref.purpose == "prior_art":
        raise IpCaseError("legal status matters for titles, not for prior art")
    if checked > (today or date.today()):
        raise IpCaseError("the check date is in the future")
    c = _country(country)
    row = {"status": _one_of(status, STATUSES, "the status"), "source": _need(source, "the register consulted"),
           "checked": checked.isoformat(), "expires": expires.isoformat() if expires else None}
    old = (ref.statuses or {}).get(c)
    ref.statuses = {**(ref.statuses or {}), c: row}
    n = 0
    if old and old["status"] != status:
        rid = str(ref.id)
        n = _reopen(case, f"{ref.number or ref.title}: status in {c} is now {STATUSES[status].lower()}",
                    lambda d: rid in (d.get("references") or []))
    log(session, case, by, f"{ref.number or ref.title} in {c}: {STATUSES[status].lower()} "
                           f"(checked {checked}); {n} conclusion(s) reopened")


# -- comparisons ----------------------------------------------------------------------
def _num(value, what: str) -> float | None:
    s = _clean(value).replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError as exc:
        raise IpCaseError(f"{what}: {value!r} is not a number") from exc


def numeric_result(numeric: dict | None) -> str | None:
    """What the numbers say on their own: inside the claimed range = match."""
    if not numeric or numeric.get("value") is None:
        return None
    lo, hi, v = numeric.get("min"), numeric.get("max"), numeric["value"]
    if lo is None and hi is None:
        return None
    return "match" if (lo is None or v >= lo) and (hi is None or v <= hi) else "difference"


def check_row(ref: IpReference, version: IpVersion, *, result: str, ref_quote: str, product_quote: str,
              numeric: dict | None) -> str | None:
    """Why this row cannot be recorded as stated; None when it holds."""
    if ref_quote and _norm(ref_quote) not in _norm(ref.text):
        return "the quote from the document is not in its stored text"
    if product_quote and _norm(product_quote) not in _norm(version.description):
        return f"the product quote is not in the description of {version.label}"
    if result in ("match", "difference") and not (ref_quote and product_quote):
        return "a match or a difference needs a quote from both texts — otherwise record it as missing"
    if numeric:
        for key, quote in (("min", ref_quote), ("max", ref_quote), ("value", product_quote)):
            v = numeric.get(key)
            if v is not None and not any(_number_in(n, quote or "") for n in (f"{v:g}", str(v))):
                return f"{v:g} is not in the quote it should come from"
        says = numeric_result(numeric)
        if says and result in ("match", "difference") and says != result:
            return (f"the numbers say {says}: {numeric['value']:g} is "
                    f"{'inside' if says == 'match' else 'outside'} the claimed range")
    return None


def add_element(session: Session, case: IpCase, ref: IpReference, *, by: str, text: str, result: str,
                ref_quote: str = "", product_quote: str = "", claim_no: int = 1, depends_on: int | None = None,
                alt_group: str = "", numeric: dict | None = None, note: str = "", counter: str = "",
                origin: str = "person", version: IpVersion | None = None) -> IpElement:
    version = version or current_version(case)
    if version is None:
        raise IpCaseError("describe the product version first: the comparison quotes it")
    _one_of(result, RESULTS, "the result")
    ref_quote, product_quote = _clean(ref_quote), _clean(product_quote)
    if claim_no < 1 or (depends_on is not None and not 1 <= depends_on < claim_no):
        raise IpCaseError("a dependent claim depends on an earlier claim")
    for e in case.elements:
        if e.reference_id == ref.id and e.version_id == version.id and e.claim_no == claim_no \
                and e.depends_on != depends_on:
            raise IpCaseError(f"claim {claim_no} is already recorded as "
                              + (f"depending on claim {e.depends_on}" if e.depends_on else "independent"))
    why = check_row(ref, version, result=result, ref_quote=ref_quote, product_quote=product_quote, numeric=numeric)
    if why:
        raise IpCaseError(why)
    el = IpElement(reference_id=ref.id, version_id=version.id, claim_no=claim_no, depends_on=depends_on,
                   alt_group=_clean(alt_group)[:16] or None,
                   position=1 + max((e.position for e in case.elements), default=0),
                   text=_need(text, "the claim element or feature"), result=result, ref_quote=ref_quote or None,
                   product_quote=product_quote or None, numeric=numeric, note=_clean(note) or None,
                   counter=_clean(counter) or None, origin=origin, created_by=by)
    case.elements.append(el)
    session.flush()
    if origin == "person":
        log(session, case, by, f"comparison row added: {ref.number or ref.title}, claim {claim_no}")
    return el


def review_element(session: Session, case: IpCase, el: IpElement, *, by: str, result: str, note: str = "",
                   ref_quote: str = "", product_quote: str = "") -> None:
    """The specialist confirms or corrects a row. Counter-evidence and numbers must be
    answered in a note; the quotes are checked again."""
    ref = next(r for r in case.references if r.id == el.reference_id)
    version = next(v for v in case.versions if v.id == el.version_id)
    if version is not current_version(case):
        raise IpCaseError("this row belongs to an earlier version, kept as history")
    _one_of(result, RESULTS, "the result")
    rq = _clean(ref_quote) or el.ref_quote or ""
    pq = _clean(product_quote) or el.product_quote or ""
    if (result != el.result or el.counter) and not _clean(note):
        raise IpCaseError("say why: the row is corrected or has counter-evidence")
    why = check_row(ref, version, result=result, ref_quote=rq, product_quote=pq, numeric=el.numeric)
    if why:
        raise IpCaseError(why)
    was = el.result
    el.result, el.ref_quote, el.product_quote = result, rq or None, pq or None
    el.note, el.recheck = _clean(note) or el.note, None
    el.reviewed_by, el.reviewed_at = by, _now()
    n = 0
    if was != result:
        rid = str(ref.id)
        n = _reopen(case, f"comparison corrected: {ref.number or ref.title}, claim {el.claim_no}",
                    lambda d: rid in (d.get("references") or []))
    log(session, case, by, f"{ref.number or ref.title}, claim {el.claim_no}: “{el.text[:60]}” reviewed as "
                           f"{RESULTS[result].lower()}" + (f" (was {RESULTS[was].lower()}); {n} conclusion(s) reopened"
                                                           if was != result else ""))


def suspended(el: IpElement) -> str | None:
    """Why the row cannot be counted; None when it can."""
    if el.recheck:
        return el.recheck
    if el.result == "missing":
        return el.note or "information missing"
    if not (el.ref_quote and el.product_quote):
        return "a quote is missing"
    if el.counter and not el.reviewed_by:
        return f"counter-evidence to resolve: “{el.counter}”"
    return None


@dataclass
class ClaimVerdict:
    claim_no: int
    depends_on: int | None
    rows: list[IpElement]
    code: str                      # match | difference | suspended
    text: str
    differences: list[str] = field(default_factory=list)
    open_rows: list[str] = field(default_factory=list)
    matched: int = 0
    total: int = 0
    unreviewed: int = 0
    unconfirmed: bool = False      # the difference it rests on has not been reviewed by a specialist


@dataclass
class Chart:
    ref: IpReference
    claims: list[ClaimVerdict]

    @property
    def code(self) -> str:
        codes = {c.code for c in self.claims}
        for c in ("match", "suspended", "difference"):
            if c in codes:
                return c
        return "none"

    @property
    def matched(self) -> int:
        return max((c.matched for c in self.claims), default=0)

    @property
    def text(self) -> str:
        if not self.claims:
            return "not compared yet"
        hit = [str(c.claim_no) for c in self.claims if c.code == self.code]
        return {"match": f"every element of claim {', '.join(hit)} matched",
                "suspended": f"claim {', '.join(hit)} suspended: information missing",
                "difference": "no literal match on the claims compared; equivalents to be assessed"
                if self.ref.purpose != "prior_art" else "not every feature is in this document"}[self.code]


def chart(case: IpCase, ref: IpReference, version: IpVersion | None = None) -> Chart:
    version = version or current_version(case)
    rows = [e for e in case.elements if version and e.reference_id == ref.id and e.version_id == version.id]
    by_claim: dict[int, list[IpElement]] = {}
    for e in sorted(rows, key=lambda e: (e.claim_no, e.position)):
        by_claim.setdefault(e.claim_no, []).append(e)
    out = []
    for no, own in by_claim.items():
        parent, every, lost = own[0].depends_on, list(own), None
        while parent is not None:              # a dependent claim contains its parents' elements
            if parent not in by_claim:
                lost = parent
                break
            every = by_claim[parent] + every
            parent = by_claim[parent][0].depends_on
        units: dict[str, list[IpElement]] = {}
        for e in every:                        # alternatives ("A or B") are one unit
            units.setdefault(f"{e.claim_no}:{e.alt_group}" if e.alt_group else str(e.id), []).append(e)
        v = ClaimVerdict(no, own[0].depends_on, own, "", "", total=len(units),
                         unreviewed=sum(1 for e in every if not e.reviewed_by))
        confirmed = False
        for alts in units.values():
            state = [(e, suspended(e)) for e in alts]
            label = " or ".join(e.text for e in alts)
            if any(s is None and e.result == "match" for e, s in state):
                v.matched += 1
            elif all(s is None and e.result == "difference" for e, s in state):
                v.differences.append(label)
                confirmed = confirmed or all(e.reviewed_by for e in alts)
            else:
                v.open_rows.append(f"{label} — {next(s for _, s in state if s)}")
        if lost is not None:
            v.open_rows.append(f"claim {lost}, on which it depends, is not compared")
        prior = ref.purpose == "prior_art"
        v.unconfirmed = bool(v.differences) and not confirmed
        if v.differences:
            v.code = "difference"
            v.text = (f"not disclosed: {'; '.join(v.differences)}" if prior else
                      f"no literal match on: {'; '.join(v.differences)}. Equivalents to be assessed (Art. 69 EPC)")
        elif v.open_rows:
            v.code, v.text = "suspended", "judgement suspended: " + "; ".join(v.open_rows)
        else:
            v.code = "match"
            v.text = ("this single document shows the whole combination: novelty objection indicated" if prior else
                      "every element is matched literally")
        out.append(v)
    return Chart(ref, out)


# -- prior art ------------------------------------------------------------------------
def prior_art_use(ref: IpReference, relevant: date | None) -> tuple[str, str]:
    """(code, plain words) — how this document can be used against the invention."""
    if relevant is None:
        return "unknown", "set the relevant date of the invention first"
    if ref.published_on is None:
        return "unknown", "publication date missing"
    if ref.published_on < relevant:
        return "both", "published before the relevant date: counts for novelty and inventive step"
    if ref.kind == "ep_application" or (ref.kind == "patent" and (ref.number or "").startswith("EP")):
        if ref.effective_on is None:
            return "unknown", "filing or priority date missing: it may be an earlier European application"
        if ref.effective_on < relevant:
            return "novelty", ("earlier European application published later: novelty only, not inventive step "
                               "(Art. 54(3) and 56 EPC)")
    elif ref.kind in ("other_application", "patent"):
        if ref.effective_on is None:
            return "unknown", "filing or priority date missing"
        if ref.effective_on < relevant:
            return "national", ("earlier application outside the European system, published later: check national law "
                                "and any European phase")
    return "none", "published on or after the relevant date: not prior art"


@dataclass
class PriorArtRow:
    ref: IpReference
    use: str
    why: str
    chart: Chart


def prior_art(case: IpCase) -> tuple[list[PriorArtRow], PriorArtRow | None]:
    """Every document with its use, and the closest one for inventive step: the eligible
    document with most matching features. Documents are never combined for novelty."""
    rows = [PriorArtRow(r, *prior_art_use(r, case.relevant_date), chart(case, r))
            for r in case.references if r.purpose == "prior_art"]
    eligible = [r for r in rows if r.use == "both" and r.chart.claims]
    return rows, max(eligible, key=lambda r: r.chart.matched, default=None)


# -- freedom to operate ---------------------------------------------------------------
@dataclass
class FtoRow:
    country: str
    activities: str
    ref: IpReference
    status: str
    status_note: str
    chart: Chart
    level: str        # counsel | open | lower
    text: str


def where_to_look(ref: IpReference, country: str, cfg: dict) -> str:
    """What the publications of the family say about a country. Never a legal status."""
    if not ref.members:
        return "check the national register"
    here = [m["number"] for m in ref.members if m["country"] == country]
    if here:
        return f"published there as {', '.join(here)}: check the national register"
    ep = [m["number"] for m in ref.members if m["country"] == "EP"]
    if ep and country in cfg["epc_countries"]:
        return f"European family member {ep[-1]}: check validation or unitary effect in {country}"
    if any(m["country"] == "WO" for m in ref.members):
        return f"international application in the family: check whether it entered {country}"
    return f"no publication for {country} in this family at the EPO: confirm in the national register"


def _start(case: IpCase, country: str) -> date | None:
    starts = [a["start"] for a in case.activities if a["country"] == country]
    if not starts or not all(starts):
        return None
    return date.fromisoformat(min(starts))


def fto_table(case: IpCase, cfg: dict, *, today: date | None = None) -> list[FtoRow]:
    today = today or date.today()
    out = []
    for c in sorted({a["country"] for a in case.activities or []}):
        acts = ", ".join(ACTIVITIES[a["activity"]].lower() for a in case.activities if a["country"] == c)
        for ref in [r for r in case.references if r.purpose == "fto"]:
            st = (ref.statuses or {}).get(c) or {}
            status, ch, start = st.get("status", "unknown"), chart(case, ref), _start(case, c)
            stale = bool(st) and (today - date.fromisoformat(st["checked"])).days > cfg["status_max_age_days"]
            note = f"{st['source']}, checked {st['checked']}" + (" — check again" if stale else "") if st else \
                "status not checked"
            expires = date.fromisoformat(st["expires"]) if st.get("expires") else None
            if status == "unknown" or stale:
                level, text = "open", where_to_look(ref, c, cfg) if not stale else "the status check is out of date"
            elif status in ("ceased", "not_filed"):
                level, text = "lower", "no title in force there on the day of the check"
            elif expires and start and expires < start:
                level, text = "lower", f"expires {expires}, before the planned start ({start})"
            elif ch.code == "match":
                level, text = "counsel", ch.text + (": ask counsel before starting" if status == "in_force" else
                                                    " on pending claims, which may still change: ask counsel")
            elif ch.code in ("none", "suspended"):
                level, text = "open", ch.text
            elif any(cl.unconfirmed for cl in ch.claims):
                level, text = "open", ch.text + " — proposed, a specialist has not reviewed it"
            else:
                level, text = "lower", ch.text
            out.append(FtoRow(c, acts, ref, status, note, ch, level, text))
    order = {"counsel": 0, "open": 1, "lower": 2}
    return sorted(out, key=lambda r: (order[r.level], r.country, r.ref.title))


def add_search(session: Session, case: IpCase, *, by: str, purpose: str, source: str, query: str, run_on: date,
               countries: list[str], results: int | None = None, exclusions: str = "", unavailable: str = "",
               today: date | None = None) -> IpSearch:
    version = current_version(case)
    if version is None:
        raise IpCaseError("describe the product version first: a search is made for a version")
    _one_of(purpose, ("fto", "prior_art"), "the purpose")
    if run_on > (today or date.today()):
        raise IpCaseError("the search date is in the future")
    if purpose == "fto" and not countries:
        raise IpCaseError("say which countries the search covered")
    s = IpSearch(version_id=version.id, purpose=purpose, source=_need(source, "the database searched"),
                 query=_need(query, "the query"), run_on=run_on, countries=countries, results=results,
                 exclusions=_clean(exclusions) or None, unavailable=_clean(unavailable) or None, recorded_by=by)
    case.searches.append(s)
    session.flush()
    log(session, case, by, f"search recorded: {s.source}, {run_on}"
                           + (f", {', '.join(countries)}" if countries else ""))
    return s


# -- findings entered by people -------------------------------------------------------
def add_finding(session: Session, case: IpCase, *, by: str, area: str, nature: str, statement: str, source: str = "",
                would_change: str = "", critical: bool = False, depends: dict | None = None) -> IpFinding:
    _one_of(area, AREAS, "the area")
    _one_of(nature, NATURES, "the nature")
    if nature != "missing" and not _clean(source):
        raise IpCaseError("a fact or an interpretation needs its source (document and page, claim or register)")
    if nature != "fact" and not _clean(would_change):
        raise IpCaseError("say which document or test would settle it")
    depends = {k: v for k, v in (depends or {}).items() if v}
    f = IpFinding(area=area, nature=nature, statement=_need(statement, "the statement"), source=_clean(source) or None,
                  would_change=_clean(would_change) or None, critical=bool(critical), depends=depends, created_by=by,
                  status="open")
    case.findings.append(f)
    session.flush()
    log(session, case, by, f"{NATURES[nature].lower()} added ({AREAS[area].lower()}): {f.statement[:80]}")
    return f


def settle_finding(session: Session, case: IpCase, f: IpFinding, *, by: str, note: str) -> None:
    f.settled_note = _need(note, "the reason, with the document that settles it")
    f.status, f.settled_by, f.settled_at, f.reopened_why = "settled", by, _now(), None
    log(session, case, by, f"settled: {f.statement[:80]}")


def reopen_finding(session: Session, case: IpCase, f: IpFinding, *, by: str, why: str) -> None:
    if f.status != "settled":
        raise IpCaseError("this point is already open")
    f.reopened_why, f.status = _need(why, "the reason"), "reopened"
    log(session, case, by, f"reopened: {f.statement[:80]} — {f.reopened_why}")


# -- planned disclosures and design-around --------------------------------------------
def add_disclosure(session: Session, case: IpCase, *, by: str, what: str, on: date) -> None:
    case.disclosures = sorted([*(case.disclosures or []), {"what": _need(what, "what will be disclosed"),
                                                           "on": on.isoformat()}], key=lambda d: d["on"])
    log(session, case, by, f"planned disclosure: {what} on {on}")


def add_variant(session: Session, case: IpCase, *, by: str, description: str, keeps_benefit: str, source: str,
                months: float | None = None, cost: float | None = None, loss_pct: float | None = None) -> None:
    if any(v is not None and v < 0 for v in (months, cost, loss_pct)):
        raise IpCaseError("time, cost and performance loss cannot be negative")
    row = {"description": _need(description, "the variant"),
           "keeps_benefit": _one_of(keeps_benefit, YES_NO, "keeps the customer's benefit"),
           "months": months, "cost": cost, "loss_pct": loss_pct,
           "source": _need(source, "the basis of the estimate"), "by": by}
    case.variants = [*(case.variants or []), row]
    log(session, case, by, f"design-around variant added: {row['description'][:80]}")


def easy_variants(case: IpCase, cfg: dict) -> list[dict]:
    """Variants that keep the benefit at a low cost, against the latest asking price."""
    s = latest_scenario(case)
    upfront = (s.inputs.get("upfront") or 0) if s else 0
    da = cfg["design_around"]
    return [v for v in case.variants or [] if upfront and v["keeps_benefit"] == "yes" and v["cost"] is not None
            and v["cost"] <= da["max_cost_share"] * upfront and v["loss_pct"] is not None
            and v["loss_pct"] <= da["max_performance_loss_pct"]]


# -- price ----------------------------------------------------------------------------
def series(value, years: int, what: str) -> list[float]:
    """One number for every year, or a list with one number per year (separated by ;)."""
    if isinstance(value, (int, float)):
        return [float(value)] * years
    parts = [p for p in str(value or "0").split(";") if p.strip()]
    nums = [_num(p, what) for p in parts]
    if len(nums) == 1:
        return nums * years
    if len(nums) != years:
        raise IpCaseError(f"{what}: give one number, or {years} separated by “;”")
    return nums


def valuation(inputs: dict, steps: list[float]) -> dict:
    """Risk-adjusted value of the incremental cash flows (with − without the rights).

    max upfront = probability × Σ (incremental cash − royalties) / (1+rate)^year − integration.
    In the failure case future flows are zero; the integration cost is certain and paid today.
    It is this buyer's break-even, not an appraisal of the patent."""
    first, last = inputs["first_year"], inputs["last_year"]
    p, rate = inputs["probability"], inputs["rate"]
    years = list(range(first, last + 1))
    inc = [a - b for a, b in zip(inputs["cash_with"], inputs["cash_without"])]
    disc = [1 / (1 + rate) ** y for y in years]
    own = inputs.get("licensor_royalty") or 0.0
    pv_cash = p * sum((c - own * s) * d for c, s, d in zip(inc, inputs["sales"], disc))
    pv_sales = p * sum(s * d for s, d in zip(inputs["sales"], disc))
    base = pv_cash - inputs["integration"]
    rows = [{"royalty": r, "yearly_cost": max(inputs["sales"]) * r, "max_upfront": base - r * pv_sales,
             "balance": base - r * pv_sales - inputs["upfront"]} for r in steps]
    return {"rows": rows, "base": base, "pv_sales": pv_sales,
            "break_even": (base - inputs["upfront"]) / pv_sales if pv_sales else None}


def scenario_inputs(raw: dict, *, max_years: int = 25) -> dict:
    def n(key, what, default=None, lo=0.0, hi=None):
        v = _num(raw.get(key), what)
        v = default if v is None else v
        if v is None:
            raise IpCaseError(f"{what} is required")
        if v < lo or (hi is not None and v > hi):
            raise IpCaseError(f"{what} must be {'at least ' + format(lo, 'g') if hi is None else f'between {lo:g} and {hi:g}'}")
        return v

    first, last = n("first_year", "first year"), n("last_year", "last year")
    if first != int(first) or last != int(last) or last < first or last > max_years:
        raise IpCaseError(f"years must be whole numbers, first to last, at most {max_years}")
    first, last = int(first), int(last)
    k = last - first + 1
    sales = series(raw.get("sales"), k, "sales")
    if min(sales) < 0:
        raise IpCaseError("sales cannot be negative")
    return {"first_year": first, "last_year": last,
            "cash_with": series(raw.get("cash_with"), k, "cash with the rights"),
            "cash_without": series(raw.get("cash_without"), k, "cash without the rights"), "sales": sales,
            "probability": n("probability_pct", "probability of success", hi=100) / 100,
            "rate": n("rate_pct", "discount rate", hi=100) / 100,
            "integration": n("integration", "integration cost", 0.0), "upfront": n("upfront", "asking price", 0.0),
            "licensor_royalty": n("licensor_royalty_pct", "royalty to the licensor", 0.0, hi=100) / 100}


def fingerprint(case: IpCase) -> str:
    """What a conclusion rests on: version, activities and rights."""
    v = current_version(case)
    data = [str(v.id) if v else "", case.activities or [],
            [[str(r.id), r.kind, r.name, r.holder, r.grantor, r.grant_document, r.terms or {}]
             for r in sorted(case.rights, key=lambda r: str(r.id))]]
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def add_scenario(session: Session, case: IpCase, *, by: str, label: str, inputs: dict, assumptions: str) -> IpScenario:
    s = IpScenario(label=_need(label, "a name")[:120], inputs=inputs, created_by=by, basis=fingerprint(case),
                   created_at=_now(),
                   assumptions=_need(assumptions, "where the numbers come from (assumption, quote, comparable licence)"))
    case.scenarios.append(s)
    session.flush()
    log(session, case, by, f"price scenario added: {s.label}")
    return s


def approve_scenario(session: Session, case: IpCase, s: IpScenario, *, by: str) -> None:
    if s.basis != fingerprint(case):
        raise IpCaseError("the product, countries or rights changed since: compute the scenario again")
    s.approved_by, s.approved_at = by, _now()
    log(session, case, by, f"assumptions approved: {s.label}")


def latest_scenario(case: IpCase) -> IpScenario | None:
    return max(case.scenarios, key=lambda s: s.created_at, default=None)


# -- open points ----------------------------------------------------------------------
@dataclass
class Gap:
    area: str
    text: str
    ask: str           # the precise document, test or check
    whom: str
    critical: bool = False
    nature: str = "missing"


def _rights_gaps(case: IpCase) -> list[Gap]:
    out: list[Gap] = []
    if not case.rights:
        return [Gap("rights", "No right is recorded: what exactly would be licensed or used?",
                    "The licence draft or the list of patents, know-how, software and data", "TTO", True)]
    makers = [a for a in case.activities if a["activity"] == "make" and a["third_party"]]
    for r in case.rights:
        t = r.terms or {}
        if not r.holder:
            out.append(Gap("rights", f"{r.name}: holder unknown", "Register extract or assignment deed", "TTO", True))
        if not r.grantor or not r.grant_document:
            out.append(Gap("rights", f"{r.name}: nobody is shown to have the power to grant it",
                           "The signed assignment, mandate or agreement that gives that power", "TTO", True))
        elif r.holder and _norm(r.holder) != _norm(r.grantor):
            out.append(Gap("rights", f"{r.name}: registered holder ({r.holder}) and grantor ({r.grantor}) differ",
                           f"Check that “{r.grant_document}” covers this grant", "Legal", False, "interpretation"))
        if r.contributors:
            out.append(Gap("rights", f"{r.name}: also signed or developed by {r.contributors}",
                           f"Their written consent, or the clause that assigns their share, for {r.name}", "TTO", True))
        terr = t.get("territories")
        if not terr:
            out.append(Gap("rights", f"{r.name}: territories granted not known", "The territory clause", "TTO"))
        elif terr != "worldwide":
            lost = sorted({a["country"] for a in case.activities} - set(terr))
            if lost:
                out.append(Gap("rights", f"{r.name}: not granted in {', '.join(lost)}, where the product is planned",
                               "Extend the territory or change the plan", "Legal", True, "interpretation"))
        if makers and r.kind != "trademark":
            who = ", ".join(sorted({a["by"] or "a third party" for a in makers}))
            if t.get("sublicence") == "no":
                out.append(Gap("rights", f"{r.name}: no sublicence, but {who} would make the product",
                               "A sublicence or have-made clause", "Legal", True, "interpretation"))
            elif "sublicence" not in t:
                out.append(Gap("rights", f"{r.name}: right to sublicense to {who} not known", "The sublicence clause", "TTO"))
        for key, name in (("exclusive", "exclusivity"), ("field", "field of use"), ("improvements", "improvements"),
                          ("termination", "termination")):
            if key not in t:
                out.append(Gap("rights", f"{r.name}: {name} not known", f"The {name} clause of the draft", "TTO"))
        if r.kind in ("software", "data"):
            if t.get("commercial_use") == "no":
                out.append(Gap("rights", f"{r.name}: commercial use is not allowed", "A commercial licence", "Legal", True,
                               "interpretation"))
            elif "commercial_use" not in t:
                out.append(Gap("rights", f"{r.name}: right to commercial use not shown", "The licence of the code or data",
                               "Technical lead", True))
            if "third_party" not in t:
                out.append(Gap("rights", f"{r.name}: origin and third-party licences not listed",
                               "The list of components or data sources with their licences", "Technical lead"))
        if r.kind in ("secret", "know_how"):
            if "protection" not in t:
                out.append(Gap("rights", f"{r.name}: measures that keep it secret not shown",
                               "NDAs and access rules in place", "TTO"))
            if "transfer_plan" not in t:
                out.append(Gap("rights", f"{r.name}: no transfer plan", "Who trains whom, with which documents", "TTO"))
        if t.get("public_funding") == "yes":
            for key, doc in (("grant_agreement", "Grant Agreement"), ("consortium_agreement", "Consortium Agreement")):
                if key not in t:
                    out.append(Gap("rights", f"{r.name}: publicly funded, {doc} not read", f"The {doc}", "TTO", True))
            if "access_rights" not in t:
                out.append(Gap("rights", f"{r.name}: partners' access rights and background not listed",
                               "The access-rights clauses and the background list", "TTO"))
        elif "public_funding" not in t:
            out.append(Gap("rights", f"{r.name}: not known whether it comes from a funded project",
                           "Ask whether Horizon Europe or other funds paid for it", "TTO"))
    return out


def _search_gaps(case: IpCase, v: IpVersion | None, purpose: str) -> list[Gap]:
    """What the Engine's own searches leave open. They never count as complete: EPO searches
    titles and abstracts, and only patents."""
    area = "fto" if purpose == "fto" else "patentability"
    mine = [s for s in case.searches if s.purpose == purpose]
    auto = [s for s in mine if s.auto and v and s.version_id == v.id]
    out: list[Gap] = []
    ids = {s.id for s in mine}
    waiting = sum(c.status == "proposed" and c.search_id in ids for c in case.candidates)
    if waiting:
        out.append(Gap(area, f"{waiting} document{'s' if waiting > 1 else ''} found by the EPO search not looked at yet",
                       "Add each one to the comparisons, or exclude it with a reason", "Analyst",
                       purpose == "fto" or case.question == "file"))
    if not auto:
        return out
    last = auto[-1]
    missed = [n for n in last.detail.get("known", []) if n not in last.detail.get("known_found", [])]
    if missed:
        out.append(Gap(area, f"The last EPO search did not bring up {', '.join(missed)}, already in the file, among its first "
                             f"{last.detail.get('top')} results", "Change the concepts or classes and search again",
                       "Patent attorney"))
    for text in last.detail.get("limits", []):
        out.append(Gap(area, f"EPO search: {text}", "Run it again, or narrow it", "Analyst"))
    if not last.reviewed_by:
        out.append(Gap(area, "Concepts and classes of the EPO search not reviewed", "The specialist confirms or corrects them",
                       "Patent attorney"))
    if purpose == "prior_art" and all(s.auto for s in mine if s.version_id == v.id):
        out.append(Gap(area, "Only patent titles and abstracts searched", "A search of articles, theses, full texts and the "
                       "authors' own disclosures", "Patent attorney"))
    return out


def _ref_name(r: IpReference) -> str:
    return r.number or r.title


def gaps(case: IpCase, cfg: dict, *, today: date | None = None) -> list[Gap]:
    """Everything still open, most important first for the decision of this case."""
    today = today or date.today()
    out: list[Gap] = []
    v = current_version(case)
    if v is None:
        out.append(Gap("product", "The product or invention is not described", "The specification of the version to assess",
                       "Technical lead", True))
    elif not v.confirmed_by:
        out.append(Gap("product", f"Version {v.label} is not confirmed", "Confirmation that this is the product to assess",
                       "Technical lead"))
    if case.question != "file" and not case.activities:
        out.append(Gap("product", "Not stated where the product is made and sold", "Countries, activity, who does it, start date",
                       "Project manager", True))
    if case.question != "file":
        out += _rights_gaps(case)

    own = [r for r in case.references if r.purpose == "own"]
    if case.question in ("acquire", "price") and any(r.kind == "patent" for r in case.rights) and not own:
        out.append(Gap("rights", "Not checked whether the patent offered covers the product",
                       "The claims in force, to compare with the product", "Patent attorney", True))
    for r in own:
        ch = chart(case, r)
        if ch.code == "none":
            out.append(Gap("rights", f"{_ref_name(r)}: claims not compared with the product", "Compare the claims",
                           "Patent attorney", True))
        elif ch.code == "difference":
            out.append(Gap("rights", f"{_ref_name(r)} may not cover {v.label}: {ch.claims[0].text}",
                           "Check the other claims and equivalents before paying for exclusivity", "Patent attorney", True,
                           "interpretation"))
        elif ch.code == "suspended":
            out.append(Gap("rights", f"{_ref_name(r)}: {ch.text}",
                           "; ".join(o for c in ch.claims for o in c.open_rows), "Technical lead", True))

    # patentability
    rows, closest = prior_art(case)
    if case.question == "file" or case.disclosures or rows:
        if case.relevant_date is None:
            out.append(Gap("patentability", "Relevant date not set", "The priority date, or the planned filing date",
                           "Patent attorney", True))
        searched = [s for s in case.searches if s.purpose == "prior_art" and v and s.version_id == v.id]
        if not searched:
            out.append(Gap("patentability", "No prior-art search recorded for this version",
                           "A worldwide search of patents (expired too), articles, theses and the authors' own disclosures",
                           "Patent attorney", case.question == "file"))
        out += _search_gaps(case, v, "prior_art")
        for row in rows:
            name = _ref_name(row.ref)
            if row.use == "unknown" and case.relevant_date:
                out.append(Gap("patentability", f"{name}: {row.why}", "The bibliographic record", "Analyst"))
            elif row.use in ("both", "novelty") and row.chart.code == "match":
                out.append(Gap("patentability", f"{name} shows the whole combination on its own ({row.why})",
                               "Identify a feature it does not show", "Patent attorney", True, "interpretation"))
            elif row.use in ("both", "novelty", "national") and row.chart.code in ("none", "suspended"):
                out.append(Gap("patentability", f"{name}: {row.chart.text}", "Complete the feature comparison", "Analyst"))
        if closest and closest.chart.code == "difference":
            diff = "; ".join(d for c in closest.chart.claims for d in c.differences)
            out.append(Gap("patentability", f"Closest document: {_ref_name(closest.ref)}. It does not show: {diff}",
                           "Measure the technical effect of that difference, and check why an expert would or would not "
                           "have adopted it", "Technical lead", False, "interpretation"))
    filed = any(d["decision"] in ("file", "keep_secret") for d in case.decisions or [])
    for d in case.disclosures or []:
        days = (date.fromisoformat(d["on"]) - today).days
        if not filed and days <= cfg["disclosure_alert_days"]:
            out.append(Gap("patentability", f"{d['what']} on {d['on']}" + (" has passed" if days < 0 else f", in {days} days")
                           + ": no filing decision recorded",
                           "Decide on filing or secrecy before disclosing" if days >= 0 else
                           "Check what was disclosed and when", "Patent attorney", True))

    # freedom to operate
    if case.question != "file" and case.activities and v is not None:
        for c in sorted({a["country"] for a in case.activities}):
            hits = [s for s in case.searches if s.purpose == "fto" and c in (s.countries or [])]
            valid = [s for s in hits if s.version_id == v.id]
            if not hits:
                out.append(Gap("fto", f"{c}: no freedom-to-operate search recorded", f"A search of titles in force in {c}",
                               "Patent attorney", True))
            elif not valid:
                out.append(Gap("fto", f"{c}: the search was made for an earlier version", f"Repeat it for {v.label}",
                               "Patent attorney", True))
            else:
                last = max(valid, key=lambda s: s.run_on)
                if all(s.auto for s in valid):
                    out.append(Gap("fto", f"{c}: searched only in titles and abstracts", f"A search of the claims in force in {c}",
                                   "Patent attorney", True))
                if (today - last.run_on).days > cfg["search_max_age_days"]:
                    out.append(Gap("fto", f"{c}: last search {last.run_on}, out of date", "Repeat the search",
                                   "Patent attorney", True))
                if last.unavailable:
                    out.append(Gap("fto", f"{c}: source not available in the last search: {last.unavailable}",
                                   "Search it by other means", "Analyst"))
        out += _search_gaps(case, v, "fto")
        for row in fto_table(case, cfg, today=today):
            if row.level == "counsel":
                out.append(Gap("fto", f"{_ref_name(row.ref)} in {row.country}: {row.text}",
                               "Counsel's opinion; a licence, a change or a later launch", "Patent attorney", True,
                               "interpretation"))
            elif row.level == "open":
                ask = "; ".join(o for cl in row.chart.claims for o in cl.open_rows) or row.text
                out.append(Gap("fto", f"{_ref_name(row.ref)} in {row.country}: {row.text}", ask,
                               "Patent attorney" if row.status == "unknown" else "Technical lead", row.status == "in_force"))

    # price
    s = latest_scenario(case)
    if s is None:
        if case.question in ("acquire", "price"):
            out.append(Gap("value", "No price scenario", "Cash flows with and without the rights", "Product and finance",
                           case.question == "price"))
    else:
        if s.basis != fingerprint(case):
            out.append(Gap("value", f"Scenario “{s.label}” was computed before the last change", "Compute it again",
                           "Product and finance", True))
        elif not s.approved_by:
            out.append(Gap("value", f"Assumptions of “{s.label}” not approved", "The investment team approves or corrects them",
                           "Investment team"))
        for x in easy_variants(case, cfg):
            out.append(Gap("value", f"Easy to design around: {x['description']}",
                           "Check how much of the price is justified by exclusive know-how and data", "Investment team", True,
                           "interpretation"))
    if case.question in ("acquire", "price") and not case.variants:
        out.append(Gap("value", "Design-around not tested", "One variant that keeps the customer's benefit: time, cost, loss",
                       "Technical lead"))

    for f in case.findings:
        if f.status != "settled" and f.nature != "fact":
            out.append(Gap(f.area, f.statement + (f" (reopened: {f.reopened_why})" if f.reopened_why else ""),
                           f.would_change or "", "", f.critical, f.nature))
        elif f.status == "reopened":
            out.append(Gap(f.area, f"{f.statement} (reopened: {f.reopened_why})", "Confirm it again", "", f.critical, f.nature))
    order = {a: i for i, a in enumerate(AREA_ORDER[case.question])}
    return sorted(out, key=lambda g: (not g.critical, order[g.area]))


# -- the committee page ---------------------------------------------------------------
@dataclass
class Summary:
    headline: str
    level: str                      # price | critical | open | ready
    gaps: list[Gap]
    next: Gap | None
    why_next: str
    areas: list[dict]
    scenario: IpScenario | None
    result: dict | None
    stale_scenario: bool
    limits: list[str]


def summarise(case: IpCase, cfg: dict, *, today: date | None = None) -> Summary:
    today = today or date.today()
    gs = gaps(case, cfg, today=today)
    crit = [g for g in gs if g.critical]
    s = latest_scenario(case)
    stale = bool(s) and s.basis != fingerprint(case)
    res = valuation(s.inputs, cfg["valuation"]["royalty_steps"]) if s else None
    if res and not stale and res["base"] <= 0:
        level, head = "price", ("The expected benefit does not cover the integration cost, even with no royalty to third "
                                "parties. Check these assumptions before spending expert hours.")
    elif crit:
        n = len(crit)
        level, head = "critical", (f"{n} critical point{'s' if n > 1 else ''} open. The next hours are best spent on the "
                                   "first one below.")
    elif gs:
        level, head = "open", f"No critical point open; {len(gs)} smaller one{'s' if len(gs) > 1 else ''} to complete."
    else:
        level, head = "ready", "Every point on record has an answer. Ready for the specialists and the committee."
    first = gs[0] if gs else None
    why = ""
    if first and first.area == "fto" and res and not stale and res["break_even"] is not None:
        why = (f"Above a third-party royalty of about {res['break_even']:.2%}, the asking price absorbs the whole expected "
               "benefit." if res["break_even"] > 0 else "The asking price already exceeds the expected benefit, before any royalty.")
    # facts on record: what a register, a signed document or a run search shows
    v = current_version(case)
    known = {"product": bool(v and v.confirmed_by) + len(case.activities or []),
             "rights": sum(bool(r.holder) + bool(r.grantor and r.grant_document) for r in case.rights),
             "fto": sum(st["status"] != "unknown" for r in case.references if r.purpose == "fto"
                        for st in (r.statuses or {}).values()) + sum(x.purpose == "fto" for x in case.searches),
             "patentability": sum(r.published_on is not None for r in case.references if r.purpose == "prior_art")
             + sum(x.purpose == "prior_art" for x in case.searches)}
    areas = []
    for a in AREA_ORDER[case.question]:
        mine = [g for g in gs if g.area == a]
        facts = [f for f in case.findings if f.area == a and f.status != "reopened"
                 and (f.nature == "fact" or f.status == "settled")]
        areas.append({"key": a, "label": AREAS[a], "facts": len(facts) + known.get(a, 0),
                      "interpretations": sum(g.nature == "interpretation" for g in mine),
                      "missing": sum(g.nature == "missing" for g in mine), "critical": sum(g.critical for g in mine),
                      "top": mine[0].text if mine else ""})
    limits = ["This file prepares the work of the specialists. It is not a legal opinion and does not close a "
              "freedom-to-operate check."]
    fto = [x for x in case.searches if x.purpose == "fto"]
    if fto:
        last = max(x.run_on for x in fto)
        limits.append(f"Applications filed after {minus_months(last, cfg['unpublished_months'])} may not have been "
                      f"published yet when the last search was run ({last}).")
    return Summary(head, level, gs, first, why, areas, s, res, stale, limits)


# -- the committee's decision ---------------------------------------------------------
def decide(session: Session, case: IpCase, cfg: dict, *, by: str, decision: str, rationale: str, conditions: str = "",
           today: date | None = None) -> dict:
    """A person decides; the file records what was still open at that moment."""
    _one_of(decision, DECISIONS[case.question], "the decision")
    rationale, conditions = _need(rationale, "the reason"), _clean(conditions)
    open_now = [g.text for g in gaps(case, cfg, today=today) if g.critical]
    if decision == "sign_with_conditions" and not conditions:
        raise IpCaseError("write the conditions for signing")
    if decision in COMMITTING and open_now and not conditions:
        raise IpCaseError(f"{len(open_now)} critical point(s) are open: write the conditions that cover them")
    row = {"decision": decision, "label": DECISIONS[case.question][decision], "rationale": rationale,
           "conditions": conditions, "open_critical": open_now, "by": by, "at": _now().isoformat(),
           "basis": fingerprint(case)}
    case.decisions = [*(case.decisions or []), row]
    log(session, case, by, f"decision: {row['label']} — {len(open_now)} critical point(s) open")
    return row


def last_decision(case: IpCase) -> dict | None:
    if not case.decisions:
        return None
    d = dict(case.decisions[-1])
    d["changed_since"] = d["basis"] != fingerprint(case)
    return d


def cases_for(session: Session, asset_id: uuid.UUID | None = None) -> list[IpCase]:
    q = select(IpCase).order_by(IpCase.created_at.desc())
    if asset_id is not None:
        q = q.where(IpCase.asset_id == asset_id)
    return list(session.execute(q).scalars())

