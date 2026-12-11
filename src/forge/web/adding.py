"""Add an asset from a file: read it, show what was found, save after review.

POST /upload reads the PDF/text, classifies it (patent vs unpatented result) and
extracts the text fields plus the bibliographic data of a patent's front page
(INID codes, publication number, kind code). Nothing is saved yet: the review page
shows every field with WHERE it was read from, or "not found". If the document
names a published patent, the page offers the official record from EPO instead,
or points to the asset already in the portfolio.

POST /upload/save stores the asset. Grounding (rule 1) per field: a value left as
extracted points to the FILE (with the snippet it was read from); a value typed
or corrected by the reviewer points to a manual source signed by that person.
The extracted values travel in the form signed (HMAC), so they cannot be passed
off as read from the file when they were not.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from ..db.models import Asset, AssetType, FieldProvenance, Licence, Source
from ..documents import DocumentError, extract_bibliographic, extract_text, parse_document
from ..governance import AuthorizationError, DataProtectionError, GovernanceError, authorize
from ..repository import AssetBundle, GroundingError, ProvenanceEntry, save_asset

LIST_FIELDS = ("inventors", "owners", "co_owners", "classification_codes")
DATE_FIELDS = ("priority_date", "filing_date", "publication_date", "grant_date", "end_date")
TEXT_FIELDS = ("title", "abstract", "claims_or_description", "legal_status", "fee_status")
FIELD_LABELS = {
    "title": "Title", "abstract": "Abstract", "claims_or_description": "Claims or description",
    "inventors": "Inventors", "owners": "Owners / applicants", "co_owners": "Co-owners",
    "legal_status": "Legal status", "fee_status": "Fee status", "classification_codes": "IPC classes",
    "priority_date": "Priority date", "filing_date": "Filing date", "publication_date": "Publication date",
    "grant_date": "Grant date", "end_date": "Project end date",
}
# What the flow needs from a patent and why (shown when a field is missing).
WHY_NEEDED = {
    "filing_date": "patent age (dormancy) and renewal deadlines",
    "priority_date": "patent age when the filing date is unknown",
    "fee_status": "dormancy: fees paid or lapsing",
    "legal_status": "maturity and dormancy",
    "owners": "screening: who holds the rights",
    "inventors": "the inventor's TRL check and team availability",
}
# The same, for a deliverable / thesis / project result.
WHY_NEEDED_RESULT = {
    "end_date": "dormancy: years since the project ended",
    "owners": "screening: who holds the rights",
    "inventors": "the researchers' TRL check and team availability",
}
_SECRET = os.environ.get("FORGE_FORM_SECRET", "").encode() or os.urandom(32)


def _sign(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True).encode()
    mac = hmac.new(_SECRET, raw, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(raw).decode() + "." + mac


def _unsign(token: str) -> dict:
    try:
        b64, mac = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(b64.encode())
    except (ValueError, TypeError):
        raise ValueError("the review form came back damaged; upload the file again")
    if not hmac.compare_digest(mac, hmac.new(_SECRET, raw, hashlib.sha256).hexdigest()):
        raise ValueError("the review form expired or was altered; upload the file again")
    return json.loads(raw)


def _as_text(field: str, value) -> str:
    if value is None:
        return ""
    return "; ".join(value) if field in LIST_FIELDS else str(value)


def _split(text: str) -> list[str]:
    return [p.strip() for p in text.replace("\n", ";").split(";") if p.strip()]


def document_llm(config_dir: str, gov) -> tuple[object | None, str]:
    """The LLM for non-patent documents, or (None, why not). Never a fake model:
    without a key the review page says the fields come from the headings only."""
    from ..config import load_llm_config
    from ..governance import ResidencyError, assert_residency
    from ..llm.provider import API_KEY_ENV, build_provider

    if not (os.environ.get(API_KEY_ENV) or os.environ.get("ANTHROPIC_API_KEY")):
        return None, "no LLM key configured (FORGE_LLM_API_KEY)"
    try:
        cfg = load_llm_config(f"{config_dir}/llm.yaml")
        assert_residency(cfg.base_url, gov)
        return build_provider(cfg), ""
    except ResidencyError as exc:
        return None, f"LLM endpoint not allowed by the EU-hosting policy: {exc}"
    except Exception as exc:  # noqa: BLE001 - the upload still works by headings
        return None, f"LLM unavailable: {exc}"


def _extraction_settings(config_dir: str) -> dict:
    from ..config import _read_yaml

    try:
        return dict(_read_yaml(f"{config_dir}/llm.yaml").get("document_extraction") or {})
    except Exception:  # noqa: BLE001
        return {}


def read_upload(filename: str, raw: bytes, *, llm=None, llm_note: str = "", max_chars: int = 30000) -> dict:
    """Everything the review page shows: classification, fields and their evidence."""
    from ..enrichment.doc_extraction import ExtractionError, extract_document_fields

    parsed = parse_document(filename, raw)
    text = extract_text(filename, raw)
    found: dict[str, dict] = {}
    for name, value in parsed.fields.items():
        found[name] = {"value": value, "how": "section of the document", "evidence": value[:140]}
    asset_type = parsed.asset_type.value
    llm_info = {"used": False, "note": llm_note, "dropped": [], "project": None, "model": ""}
    if parsed.asset_type is AssetType.patent:
        for name, f in extract_bibliographic(text).items():
            found[name] = {"value": f.value, "how": f.how, "evidence": f.evidence}
        llm_info["note"] = "patent: read by INID rules, no LLM needed"
    elif llm is not None:
        try:
            res = extract_document_fields(text, llm, max_chars=max_chars)
        except ExtractionError as exc:
            llm_info["note"] = f"LLM answer unusable ({exc}); fields come from the headings only"
        except Exception as exc:  # noqa: BLE001 - network/provider errors never block the upload
            llm_info["note"] = f"LLM call failed ({exc.__class__.__name__}); fields come from the headings only"
        else:
            llm_info.update(used=True, dropped=res.dropped, model=res.model, note="")
            how = f"LLM ({res.model}), quote checked in the document" if res.model else "LLM, quote checked"
            for name, f in res.fields.items():
                if name == "project":
                    llm_info["project"] = {"value": f.value, "quote": f.quote}
                elif name == "asset_type":
                    asset_type = f.value
                elif name == "title" or name not in found:  # the LLM title is verbatim-checked; headings often aren't titles
                    found[name] = {"value": f.value, "how": how, "evidence": f.quote}
    return {
        "llm": llm_info,
        "asset_type": asset_type,
        "classified_as": parsed.classification.label,
        "reasons": parsed.classification.reasons[:4],
        "found": found,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "chars": parsed.char_count,
    }


def existing_matches(session, reading: dict) -> dict:
    """The same file uploaded before, or the same patent already in the portfolio."""
    out = {}
    same = session.execute(select(FieldProvenance.asset_id).join(Source).where(
        Source.raw_ref == f"upload:sha256:{reading['sha256']}").limit(1)).first()
    if same:
        out["same_file"] = session.get(Asset, same[0])
    pub = (reading["found"].get("publication_number") or {}).get("value")
    if pub:
        bare = re.sub(r"[ABU]\d?$", "", pub)
        refs = [f"epodoc:{bare}", f"epodoc:{pub}", f"docdb:{bare}"]
        if re.fullmatch(r"US(19|20)\d\d0\d{6}", bare):  # EPO stores US 2025/0041349 as US2025041349
            refs.append(f"epodoc:{bare[:6]}{bare[7:]}")
        hit = session.execute(select(FieldProvenance.asset_id).join(Source).where(
            Source.raw_ref.in_(refs)).limit(1)).first()
        if hit:
            out["same_patent"] = session.get(Asset, hit[0])
        out["publication_number"] = pub
        out["epo_ref"] = bare
    return out


def build_bundle(form: dict, reading: dict, *, filename: str, licence: str, by: str) -> AssetBundle:
    """Ground each field to the file (unchanged extraction) or to the reviewer (typed)."""
    if licence not in Licence.__members__ or licence.startswith("licensed"):
        raise ValueError("choose a valid licence")
    asset_type = form.get("asset_type") or reading["asset_type"]
    if asset_type not in AssetType.__members__:
        raise ValueError("unknown asset type")
    values: dict = {}
    for name in TEXT_FIELDS:
        values[name] = (form.get(name) or "").strip() or None
    for name in LIST_FIELDS:
        values[name] = _split(form.get(name) or "") or None
    dates = {}
    for name in DATE_FIELDS:
        v = (form.get(name) or "").strip()
        if v:
            from datetime import date as _date

            try:
                _date.fromisoformat(v)
            except ValueError:
                raise ValueError(f"{FIELD_LABELS[name].lower()}: use a valid date")
            dates[name] = v
    if not values["title"]:
        raise ValueError("the title is required")

    pub = (reading["found"].get("publication_number") or {}).get("value")
    file_src = Source(source_type="upload", licence=Licence(licence),
                      locator=filename + (f" ({pub})" if pub else ""), raw_ref=f"upload:sha256:{reading['sha256']}")
    manual_src = Source(source_type="manual", licence=Licence(licence),
                        locator=f"entered by {by} while reviewing the upload of {filename}")
    found = reading["found"]
    provenance: list[ProvenanceEntry] = []
    date_notes, date_manual = [], False
    for name in TEXT_FIELDS + LIST_FIELDS + DATE_FIELDS:
        value = dates.get(name) if name in DATE_FIELDS else values[name]
        if not value:
            continue
        f = found.get(name)
        from_file = f is not None and _as_text(name, value) == _as_text(name, f["value"])
        if name in DATE_FIELDS:
            if from_file:
                date_notes.append(f"{name}: {f['how']} “{f['evidence']}”")
            else:
                date_manual = True
            continue
        if from_file:
            provenance.append(ProvenanceEntry(field_name=name, source=file_src,
                                              note=f"read from the file — {f['how']}: “{f['evidence']}”"))
        else:
            provenance.append(ProvenanceEntry(field_name=name, source=manual_src, note="entered at upload review"))
    if dates:
        if date_notes:
            provenance.append(ProvenanceEntry(field_name="key_dates", source=file_src,
                                              note="read from the file — " + "; ".join(date_notes)))
        if date_manual:
            provenance.append(ProvenanceEntry(field_name="key_dates", source=manual_src,
                                              note="entered at upload review"))
    asset = Asset(asset_type=AssetType(asset_type), source_layer="L1.upload", key_dates=dates or None,
                  **{k: values[k] for k in TEXT_FIELDS + LIST_FIELDS})
    return AssetBundle(asset=asset, provenance=provenance)


def register_adding_routes(app: FastAPI, *, session_factory, principal_fn, gov, templates, config_dir: str,
                           score) -> None:
    def _auth():
        principal = principal_fn()
        try:
            authorize(principal, "ingest", gov)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return principal

    def _licences():
        return ["public", "free", "synthetic"] if gov.mode == "development" else ["internal", "public", "free",
                                                                                   "synthetic"]

    @app.post("/upload", response_class=HTMLResponse)
    async def upload_review(request: Request, file: UploadFile = File(...), licence: str = Form("public")):
        principal = _auth()
        raw = await file.read()
        filename = (file.filename or "document").rsplit("/", 1)[-1]
        try:
            llm, llm_note = document_llm(config_dir, gov)
            reading = read_upload(filename, raw, llm=llm, llm_note=llm_note,
                                  max_chars=int(_extraction_settings(config_dir).get("max_chars", 30000)))
        except DocumentError as exc:
            return RedirectResponse(url=f"/upload?error={quote(str(exc))}", status_code=303)
        session = session_factory()
        try:
            matches = existing_matches(session, reading)
        finally:
            session.close()
        found = reading["found"]
        why = WHY_NEEDED if reading["asset_type"] == "patent" else WHY_NEEDED_RESULT
        missing = [f for f in why if f not in found]
        return templates.TemplateResponse(request, "upload_review.html", dict(
            principal=principal, mode=gov.mode, nav="new", filename=filename, licence=licence,
            licences=_licences(), reading=reading, matches=matches, token=_sign(reading),
            values={k: _as_text(k, v["value"]) for k, v in found.items()}, missing=missing,
            LABELS=FIELD_LABELS, WHY=why, LIST_FIELDS=LIST_FIELDS, DATE_FIELDS=DATE_FIELDS,
            asset_types=[t.value for t in AssetType if t.value not in gov.restricted_asset_types],
            has_epo_key=bool(os.environ.get("FORGE_EPO_OPS_KEY"))))

    @app.post("/upload/save")
    async def upload_save(request: Request):
        principal = _auth()
        form = dict(await request.form())
        try:
            reading = _unsign(form.get("token", ""))
            bundle = build_bundle(form, reading, filename=form.get("filename", "document"),
                                  licence=form.get("licence", "public"), by=principal.name)
        except ValueError as exc:
            return RedirectResponse(url=f"/upload?error={quote(str(exc))}", status_code=303)
        session = session_factory()
        try:
            try:
                asset = save_asset(session, bundle, policy=gov)
            except (DataProtectionError, GroundingError, GovernanceError, ValueError) as exc:
                session.rollback()
                return RedirectResponse(url=f"/upload?error={quote(str(exc))}", status_code=303)
            asset_id = asset.id
            note = ""
            try:
                score(session, [asset_id])
            except Exception as exc:  # noqa: BLE001 - scoring is best-effort; the asset is kept
                session.rollback()
                note = f" Scoring incomplete: {exc}."
        finally:
            session.close()
        msg = (f"Classified as {reading['classified_as']} — {', '.join(reading['reasons'][:3])}. "
               "Saved after your review; each field shows whether it was read from the file or typed." + note)
        return RedirectResponse(url=f"/asset/{asset_id}?note={quote(msg)}", status_code=303)
