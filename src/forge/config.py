"""Externalised configuration loading (non-negotiable rules 2 & 3).

Dormancy thresholds and scoring weights live in YAML, never as hard-coded
constants. These loaders read + validate that config so later slices can depend
on a stable, checked shape. Validation here is deliberate: a typo in a weight
must fail loudly, not silently skew a score.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# The six ventureability dimensions. The set is fixed by the scoring rubric; the
# *weights* are configuration. Keeping the names here lets config validation
# reject unknown/missing dimensions.
VENTUREABILITY_DIMENSIONS = (
    "technology_maturity",
    "market_pull",
    "ip_defensibility",
    "capital_intensity",
    "regulatory_pathway",
    "team_availability",
)

_WEIGHT_SUM_TOLERANCE = 1e-6


class ConfigError(ValueError):
    """Raised when externalised config is missing, malformed, or invalid."""


def _read_yaml(path: str | os.PathLike[str]) -> dict:
    p = Path(path)
    if not p.is_file():
        raise ConfigError(f"config file not found: {p}")
    try:
        data = yaml.safe_load(p.read_text()) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - passthrough of parser msg
        raise ConfigError(f"invalid YAML in {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"config root must be a mapping in {p}")
    return data


@dataclass(frozen=True)
class ScoringConfig:
    """Validated ventureability weights + optional signal scaling. Immutable."""

    weights: dict[str, float]
    scaling: dict = field(default_factory=dict)
    # Below this scorable-weight share, the score is treated as evidence-poor and
    # flagged for human review rather than presented as a reliable number.
    min_coverage: float = 0.5

    def weight(self, dimension: str) -> float:
        return self.weights[dimension]


def load_scoring_config(path: str | os.PathLike[str]) -> ScoringConfig:
    """Load + validate scoring weights.

    Enforces: exactly the six known dimensions are present, every weight is a
    non-negative number, and the weights sum to 1.0. A black-box would hide this;
    a transparent function must not.
    """
    data = _read_yaml(path)
    raw = data.get("weights")
    if not isinstance(raw, dict):
        raise ConfigError("scoring config must have a 'weights' mapping")

    keys = set(raw)
    expected = set(VENTUREABILITY_DIMENSIONS)
    if keys != expected:
        missing = expected - keys
        unknown = keys - expected
        problems = []
        if missing:
            problems.append(f"missing {sorted(missing)}")
        if unknown:
            problems.append(f"unknown {sorted(unknown)}")
        raise ConfigError("scoring weights " + "; ".join(problems))

    weights: dict[str, float] = {}
    for dim in VENTUREABILITY_DIMENSIONS:
        value = raw[dim]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ConfigError(f"weight for {dim!r} must be a number, got {value!r}")
        if value < 0:
            raise ConfigError(f"weight for {dim!r} must be non-negative")
        weights[dim] = float(value)

    total = math.fsum(weights.values())
    if abs(total - 1.0) > _WEIGHT_SUM_TOLERANCE:
        raise ConfigError(f"scoring weights must sum to 1.0, got {total:g}")

    scaling = data.get("scaling", {})
    if not isinstance(scaling, dict):
        raise ConfigError("scoring 'scaling' must be a mapping if present")

    min_coverage = data.get("min_coverage", 0.5)
    if not isinstance(min_coverage, (int, float)) or isinstance(min_coverage, bool):
        raise ConfigError(f"scoring 'min_coverage' must be a number, got {min_coverage!r}")
    if not 0.0 <= float(min_coverage) <= 1.0:
        raise ConfigError("scoring 'min_coverage' must be in [0, 1]")

    return ScoringConfig(weights=weights, scaling=scaling, min_coverage=float(min_coverage))


@dataclass(frozen=True)
class DormancyConfig:
    """Validated dormancy thresholds + signal definitions for each asset family.

    ``signals`` holds the (also configurable) markers the L4 rules use to derive
    boolean facts from asset fields — e.g. which ``encumbrances`` values count as
    "clear". Keeping these in config means no thresholds or magic strings live in
    the rule code (rule 3).
    """

    patents: dict
    project_results: dict
    signals: dict = field(default_factory=dict)


def load_dormancy_config(path: str | os.PathLike[str]) -> DormancyConfig:
    """Load dormancy thresholds. Shape-validated; semantics consumed by L4 rules."""
    data = _read_yaml(path)
    for section in ("patents", "project_results"):
        if not isinstance(data.get(section), dict):
            raise ConfigError(f"dormancy config must have a '{section}' mapping")
    signals = data.get("signals", {})
    if not isinstance(signals, dict):
        raise ConfigError("dormancy 'signals' must be a mapping if present")
    return DormancyConfig(
        patents=data["patents"],
        project_results=data["project_results"],
        signals=signals,
    )


@dataclass(frozen=True)
class OrganisationConfig:
    """Our organisation's identity — used by the dormancy ownership check.

    Identifiers are the name variants that count as "us" when matching an asset's
    owners/co-owners. Config, not code: who "we" are is never hard-coded.
    """

    name: str
    identifiers: tuple[str, ...]

    def matches(self, party: str | None) -> bool:
        if not party:
            return False
        needle = party.strip().lower()
        return any(needle == ident.strip().lower() for ident in self.identifiers)


def load_organisation_config(path: str | os.PathLike[str]) -> OrganisationConfig:
    """Load the organisation identity used by ownership-based rules."""
    data = _read_yaml(path)
    org = data.get("organisation")
    if not isinstance(org, dict):
        raise ConfigError("organisation config must have an 'organisation' mapping")
    identifiers = org.get("identifiers") or []
    if not isinstance(identifiers, list) or not identifiers:
        raise ConfigError("organisation config needs a non-empty 'identifiers' list")
    name = org.get("name") or identifiers[0]
    return OrganisationConfig(name=str(name), identifiers=tuple(str(i) for i in identifiers))


@dataclass(frozen=True)
class ConnectorsConfig:
    """Validated connector settings (endpoints, formats, throttle). No secrets."""

    sections: dict

    def section(self, name: str) -> dict:
        if name not in self.sections:
            raise ConfigError(f"no connector config section named {name!r}")
        return self.sections[name]


def load_connectors_config(path: str | os.PathLike[str]) -> ConnectorsConfig:
    """Load + lightly validate connector settings.

    Endpoints live in config (rule 3); credentials never do. Each known section
    must carry the URLs its connector needs so failures surface at load time, not
    mid-ingestion.
    """
    data = _read_yaml(path)
    epo = data.get("epo_ops")
    if not isinstance(epo, dict):
        raise ConfigError("connectors config must have an 'epo_ops' mapping")
    for key in ("base_url", "auth_url"):
        if not epo.get(key):
            raise ConfigError(f"epo_ops connector config missing {key!r}")
    return ConnectorsConfig(sections=data)


@dataclass(frozen=True)
class LLMConfig:
    """Provider-agnostic LLM settings. EU-hosting preferred via ``base_url``.

    The provider/region is swappable here so the Engine is not locked to one
    vendor or location. API keys are NEVER stored here — they come from the
    environment (rule: no secrets in code).
    """

    provider: str
    model: str
    base_url: str | None
    max_tokens: int
    adaptive_thinking: bool


@dataclass(frozen=True)
class StreamsConfig:
    """Validated cross-referencing stream parameters."""

    sections: dict

    def section(self, name: str) -> dict:
        if name not in self.sections:
            raise ConfigError(f"no streams config section named {name!r}")
        return self.sections[name]


def load_streams_config(path: str | os.PathLike[str]) -> StreamsConfig:
    """Load + lightly validate stream parameters."""
    data = _read_yaml(path)
    if not isinstance(data.get("s2_patents"), dict):
        raise ConfigError("streams config must have an 's2_patents' mapping")
    s3 = data.get("s3_roadmaps")
    if not isinstance(s3, dict) or not s3.get("corpus_path"):
        raise ConfigError("streams config must have 's3_roadmaps' with a 'corpus_path'")
    if not isinstance(data.get("s1_funding"), dict):
        raise ConfigError("streams config must have an 's1_funding' mapping")
    return StreamsConfig(sections=data)


@dataclass(frozen=True)
class CorroborationConfig:
    """Validated thresholds for turning stream sub-signals into indicators."""

    indicators: dict

    def indicator(self, name: str) -> dict:
        if name not in self.indicators:
            raise ConfigError(f"no corroboration indicator config for {name!r}")
        return self.indicators[name]


def load_corroboration_config(path: str | os.PathLike[str]) -> CorroborationConfig:
    """Load + validate cross-stream corroboration thresholds."""
    data = _read_yaml(path)
    indicators = data.get("indicators")
    if not isinstance(indicators, dict):
        raise ConfigError("corroboration config must have an 'indicators' mapping")
    for name in (
        "field_momentum", "industry_attention", "field_crowding", "market_pull", "capital_flow",
    ):
        if not isinstance(indicators.get(name), dict):
            raise ConfigError(f"corroboration config missing '{name}' thresholds")
    return CorroborationConfig(indicators=indicators)


@dataclass(frozen=True)
class TaxonomyConfig:
    """Validated EU-taxonomy term sets for the deterministic S4 classifier."""

    categories: dict  # name -> {"label": str, "terms": tuple[str, ...]}
    strong_match_count: int


def load_taxonomy_config(path: str | os.PathLike[str]) -> TaxonomyConfig:
    """Load the EU taxonomy. Each category needs a non-empty 'terms' list."""
    data = _read_yaml(path)
    root = data.get("eu_taxonomy")
    if not isinstance(root, dict):
        raise ConfigError("taxonomy config must have an 'eu_taxonomy' mapping")
    raw_categories = root.get("categories")
    if not isinstance(raw_categories, dict) or not raw_categories:
        raise ConfigError("taxonomy 'eu_taxonomy' needs a non-empty 'categories' mapping")

    categories: dict = {}
    for name, spec in raw_categories.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("terms"), list) or not spec["terms"]:
            raise ConfigError(f"taxonomy category {name!r} needs a non-empty 'terms' list")
        categories[name] = {
            "label": str(spec.get("label", name)),
            "terms": tuple(str(t) for t in spec["terms"]),
        }

    try:
        strong = int(root.get("strong_match_count", 3))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"taxonomy 'strong_match_count' must be an integer: {exc}") from exc
    if strong < 1:
        raise ConfigError("taxonomy 'strong_match_count' must be >= 1")

    return TaxonomyConfig(categories=categories, strong_match_count=strong)


def load_llm_config(path: str | os.PathLike[str]) -> LLMConfig:
    """Load + validate LLM settings."""
    data = _read_yaml(path)
    model = data.get("model")
    if not model:
        raise ConfigError("llm config must set 'model'")
    try:
        max_tokens = int(data.get("max_tokens", 4096))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"llm 'max_tokens' must be an integer: {exc}") from exc
    if max_tokens <= 0:
        raise ConfigError("llm 'max_tokens' must be positive")
    return LLMConfig(
        provider=str(data.get("provider", "anthropic")),
        model=str(model),
        base_url=data.get("base_url"),
        max_tokens=max_tokens,
        adaptive_thinking=bool(data.get("adaptive_thinking", True)),
    )


@dataclass(frozen=True)
class RecalibrationConfig:
    """Validated quarterly-recalibration parameters."""

    outcome_quality: dict
    good_outcomes: tuple
    bad_outcomes: tuple
    min_sample: int
    min_separation: float
    # Diagnosis-rule validation (see diagnosis_validation in recalibration.yaml).
    diagnosis_min_per_group: int = 3
    diagnosis_min_lift: float = 0.2


def load_recalibration_config(path: str | os.PathLike[str]) -> RecalibrationConfig:
    """Load + validate recalibration parameters."""
    data = _read_yaml(path)
    quality = data.get("outcome_quality")
    if not isinstance(quality, dict) or not quality:
        raise ConfigError("recalibration config needs a non-empty 'outcome_quality' mapping")
    for section in ("good_outcomes", "bad_outcomes"):
        if not isinstance(data.get(section), list) or not data[section]:
            raise ConfigError(f"recalibration config needs a non-empty '{section}' list")
    try:
        min_sample = int(data.get("min_sample", 4))
        min_separation = float(data.get("min_separation", 0.1))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"recalibration thresholds must be numeric: {exc}") from exc
    return RecalibrationConfig(
        outcome_quality={str(k): float(v) for k, v in quality.items()},
        good_outcomes=tuple(str(x) for x in data["good_outcomes"]),
        bad_outcomes=tuple(str(x) for x in data["bad_outcomes"]),
        min_sample=min_sample,
        min_separation=min_separation,
        **_diagnosis_validation(data.get("diagnosis_validation") or {}),
    )


def _diagnosis_validation(section: dict) -> dict:
    try:
        per_group = int(section.get("min_per_group", 3))
        lift = float(section.get("min_lift", 0.2))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"diagnosis_validation thresholds must be numbers: {exc}") from exc
    if per_group < 1:
        raise ConfigError("diagnosis_validation 'min_per_group' must be >= 1")
    if not 0.0 < lift <= 1.0:
        raise ConfigError("diagnosis_validation 'min_lift' must be in (0, 1]")
    return {"diagnosis_min_per_group": per_group, "diagnosis_min_lift": lift}


@dataclass(frozen=True)
class Sector:
    id: str
    label: str
    terms: tuple[str, ...]


@dataclass(frozen=True)
class SectorsConfig:
    """Validated sector taxonomy for deterministic L4 clustering."""

    sectors: tuple[Sector, ...]
    min_terms: int


def load_sectors_config(path: str | os.PathLike[str]) -> SectorsConfig:
    """Load + validate the sector taxonomy (unique ids, non-empty term sets)."""
    data = _read_yaml(path)
    raw = data.get("sectors")
    if not isinstance(raw, list) or not raw:
        raise ConfigError("sectors config needs a non-empty 'sectors' list")
    sectors: list[Sector] = []
    seen: set[str] = set()
    for spec in raw:
        if not isinstance(spec, dict) or not spec.get("id") or not isinstance(
            spec.get("terms"), list
        ) or not spec["terms"]:
            raise ConfigError("each sector needs an 'id' and a non-empty 'terms' list")
        sid = str(spec["id"])
        if sid in seen:
            raise ConfigError(f"duplicate sector id {sid!r}")
        seen.add(sid)
        sectors.append(
            Sector(id=sid, label=str(spec.get("label", sid)),
                   terms=tuple(str(t) for t in spec["terms"]))
        )
    try:
        min_terms = int(data.get("min_terms", 1))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"sectors 'min_terms' must be an integer: {exc}") from exc
    if min_terms < 1:
        raise ConfigError("sectors 'min_terms' must be >= 1")
    return SectorsConfig(sectors=tuple(sectors), min_terms=min_terms)


@dataclass(frozen=True)
class GovernanceConfig:
    """Validated governance policy: RBAC, data residency, data protection."""

    mode: str
    restricted_asset_types: tuple[str, ...]
    dev_allowed_licences: tuple[str, ...]
    require_eu_hosting: bool
    eu_host_markers: tuple[str, ...]
    roles: dict  # role name -> tuple[str, ...] of permission names
    # Relationship-graph contact policy (personal data — the strictest gate).
    contacts_enabled_in_dev: bool = False
    contacts_require_lawful_basis: bool = True
    # Web sign-in (T33): 'demo' (no login, env principal) or 'accounts'.
    auth_mode: str = "demo"
    session_hours: float = 10.0
    max_failed_logins: int = 5
    lockout_minutes: float = 15.0
    min_password_length: int = 12
    secure_cookie: bool = False


def load_governance_config(path: str | os.PathLike[str]) -> GovernanceConfig:
    """Load + structurally validate the governance policy."""
    data = _read_yaml(path)
    mode = str(data.get("mode", "development"))
    if mode not in ("development", "production_eu"):
        raise ConfigError("governance 'mode' must be 'development' or 'production_eu'")

    dp = data.get("data_protection") or {}
    res = data.get("residency") or {}
    contacts = data.get("contacts") or {}
    rbac = data.get("rbac") or {}
    roles_raw = rbac.get("roles")
    if not isinstance(roles_raw, dict) or not roles_raw:
        raise ConfigError("governance config needs a non-empty 'rbac.roles' mapping")
    roles: dict = {}
    for name, perms in roles_raw.items():
        if not isinstance(perms, list):
            raise ConfigError(f"role {name!r} permissions must be a list")
        roles[str(name)] = tuple(str(p) for p in perms)

    auth = data.get("auth") or {}
    auth_mode = str(auth.get("mode", "demo"))
    if auth_mode not in ("demo", "accounts"):
        raise ConfigError("governance 'auth.mode' must be 'demo' or 'accounts'")
    if mode == "production_eu" and auth_mode != "accounts":
        raise ConfigError("production_eu needs auth.mode 'accounts': no anonymous access to real data")
    try:
        session_hours = float(auth.get("session_hours", 10))
        max_failed = int(auth.get("max_failed_logins", 5))
        lockout = float(auth.get("lockout_minutes", 15))
        min_len = int(auth.get("min_password_length", 12))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"governance auth values must be numeric: {exc}") from exc
    if session_hours <= 0 or max_failed < 1 or lockout < 0 or min_len < 8:
        raise ConfigError("governance auth: session_hours > 0, max_failed_logins >= 1, "
                          "lockout_minutes >= 0, min_password_length >= 8")

    return GovernanceConfig(
        mode=mode,
        restricted_asset_types=tuple(str(t) for t in dp.get("restricted_asset_types", [])),
        dev_allowed_licences=tuple(str(t) for t in dp.get("dev_allowed_licences", [])),
        require_eu_hosting=bool(res.get("require_eu_hosting", False)),
        eu_host_markers=tuple(str(m) for m in res.get("eu_host_markers", [])),
        roles=roles,
        contacts_enabled_in_dev=bool(contacts.get("enabled_in_dev", False)),
        contacts_require_lawful_basis=bool(contacts.get("require_lawful_basis", True)),
        auth_mode=auth_mode,
        session_hours=session_hours,
        max_failed_logins=max_failed,
        lockout_minutes=lockout,
        min_password_length=min_len,
        secure_cookie=bool(auth.get("secure_cookie", False)) or mode == "production_eu",
    )


@dataclass(frozen=True)
class NeedsConfig:
    """Validated need-hypothesis phrasing + thresholds (rule 3).

    Phrasing carries the falsifiability guard by construction; a hypothesis is
    never a need (rule 4).
    """

    min_shared_terms: int
    strengthen_shared_terms: int
    prefix: str
    customer_template: str
    producer_template: str


def load_needs_config(path: str | os.PathLike[str]) -> NeedsConfig:
    """Load + validate need-hypothesis generation config."""
    data = _read_yaml(path)
    try:
        min_shared = int(data.get("min_shared_terms", 1))
        strengthen = int(data.get("strengthen_shared_terms", 2))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"needs config thresholds must be integers: {exc}") from exc
    if min_shared < 1:
        raise ConfigError("needs 'min_shared_terms' must be >= 1")

    templates = data.get("templates") or {}
    if not isinstance(templates, dict):
        raise ConfigError("needs config 'templates' must be a mapping")
    for key in ("prefix", "customer", "producer"):
        if not isinstance(templates.get(key), str) or not templates[key].strip():
            raise ConfigError(f"needs config 'templates.{key}' must be a non-empty string")

    return NeedsConfig(
        min_shared_terms=min_shared,
        strengthen_shared_terms=strengthen,
        prefix=templates["prefix"],
        customer_template=templates["customer"],
        producer_template=templates["producer"],
    )


@dataclass(frozen=True)
class TrlConfig:
    """Validated TRL micro-questionnaire config (rules 3 & 5).

    The Engine generates the questionnaire; the inventor answers. ``high_bands``
    is a deterministic interpretation of the inventor's own band for routing, not
    an Engine estimate of TRL.
    """

    bands: tuple[str, ...]
    high_bands: tuple[str, ...]
    questions: tuple[dict, ...]  # ({"id": str, "text": str}, ...)

    def is_high(self, band: str) -> bool:
        return band in self.high_bands


def load_trl_config(path: str | os.PathLike[str]) -> TrlConfig:
    """Load + validate the TRL micro-questionnaire."""
    data = _read_yaml(path)
    bands = data.get("bands")
    if not isinstance(bands, list) or not bands or not all(isinstance(b, str) for b in bands):
        raise ConfigError("trl config 'bands' must be a non-empty list of strings")
    high = data.get("high_bands", [])
    if not isinstance(high, list) or not all(isinstance(b, str) for b in high):
        raise ConfigError("trl config 'high_bands' must be a list of strings")
    if not set(high) <= set(bands):
        raise ConfigError("trl 'high_bands' must be a subset of 'bands'")

    raw_qs = data.get("questions")
    if not isinstance(raw_qs, list) or not raw_qs:
        raise ConfigError("trl config 'questions' must be a non-empty list")
    questions: list[dict] = []
    for q in raw_qs:
        if not isinstance(q, dict) or not q.get("id") or not q.get("text"):
            raise ConfigError("each trl question needs an 'id' and 'text'")
        questions.append({"id": str(q["id"]), "text": str(q["text"])})

    return TrlConfig(
        bands=tuple(str(b) for b in bands),
        high_bands=tuple(str(b) for b in high),
        questions=tuple(questions),
    )


@dataclass(frozen=True)
class DiagnosisConfig:
    """Validated dormancy-diagnosis config (rule 3): barrier thresholds + remedies."""

    patent_term_years: float
    min_residual_life_years: float
    market_pull_floor: float
    capital_intensive_ipc: tuple[str, ...]
    barriers: dict  # id -> {"label": str, "remedy": str}, in display order


DIAGNOSIS_BARRIERS = (
    "residual_life",
    "low_maturity",
    "weak_market_pull",
    "no_validated_demand",
    "regulatory_barrier",
    "capital_intensity",
    "fragmented_ownership",
    "encumbrance",
    "team_engagement",
)


def load_diagnosis_config(path: str | os.PathLike[str]) -> DiagnosisConfig:
    """Load + validate the dormancy-diagnosis config."""
    data = _read_yaml(path)
    try:
        term = float(data.get("patent_term_years", 20))
        min_life = float(data.get("min_residual_life_years", 8))
        floor = float(data.get("market_pull_floor", 0.3))
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"diagnosis thresholds must be numbers: {exc}") from exc
    if not 0.0 <= floor <= 1.0:
        raise ConfigError("diagnosis 'market_pull_floor' must be in [0, 1]")

    ipc = data.get("capital_intensive_ipc", [])
    if not isinstance(ipc, list):
        raise ConfigError("diagnosis 'capital_intensive_ipc' must be a list")

    raw = data.get("barriers")
    if not isinstance(raw, dict):
        raise ConfigError("diagnosis config needs a 'barriers' mapping")
    unknown = set(raw) - set(DIAGNOSIS_BARRIERS)
    if unknown:
        raise ConfigError(f"unknown diagnosis barrier(s): {sorted(unknown)}")
    barriers: dict = {}
    for bid, spec in raw.items():
        if not isinstance(spec, dict) or not spec.get("label") or not spec.get("remedy"):
            raise ConfigError(f"diagnosis barrier {bid!r} needs a 'label' and a 'remedy'")
        barriers[bid] = {"label": str(spec["label"]), "remedy": str(spec["remedy"])}

    return DiagnosisConfig(
        patent_term_years=term,
        min_residual_life_years=min_life,
        market_pull_floor=floor,
        capital_intensive_ipc=tuple(str(c).upper()[:4] for c in ipc),
        barriers=barriers,
    )
