"""Production readiness (T33): what the code can check, and what only people can.

``production_eu`` is the only mode in which real portfolios and personal data may
enter (rule 6). The web app refuses to start in that mode while any *code* check
fails; ``forge production-check`` prints every check, including the organisational
ones the code cannot verify (contracts, impact assessment), so nothing is forgotten.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .config import GovernanceConfig, LLMConfig
from .governance import check_llm_residency


@dataclass
class Check:
    name: str
    ok: bool | None       # None = cannot be verified by code (a person confirms it)
    detail: str


MANUAL = [
    ("Hosting in the EU", "the database, the application and its backups run in an EU region, under a "
                          "data-processing agreement (DPA) with the provider"),
    ("LLM provider agreement", "a DPA with the LLM provider: EU processing, no training on the data, "
                               "zero or short data retention"),
    ("Confidentiality", "confidentiality agreements cover everyone with a 'view_confidential' role"),
    ("Impact assessment", "a data-protection impact assessment (DPIA) covers the relationship graph and "
                          "the confidential dossiers"),
    ("Lawful basis for contacts", "the lawful basis for every contact record is documented"),
    ("HTTPS", "the site is served only over HTTPS (session cookies are marked Secure in production_eu)"),
]


def production_checks(gov: GovernanceConfig, llm: LLMConfig | None, env: dict | None = None,
                      *, admins: int | None = None) -> list[Check]:
    env = os.environ if env is None else env
    out = [
        Check("Mode", gov.mode == "production_eu",
              f"governance mode is {gov.mode!r}" + ("" if gov.mode == "production_eu"
                                                   else " — real data is not allowed in this mode")),
        Check("Sign-in", gov.auth_mode == "accounts", f"auth.mode is {gov.auth_mode!r}"),
        Check("Secure cookies", gov.secure_cookie, "session cookies are HTTPS-only" if gov.secure_cookie
              else "session cookies are not marked Secure"),
        Check("EU hosting enforced", gov.require_eu_hosting,
              "residency.require_eu_hosting is " + str(gov.require_eu_hosting).lower()),
        Check("Contacts need a lawful basis", gov.contacts_require_lawful_basis,
              "contacts.require_lawful_basis is " + str(gov.contacts_require_lawful_basis).lower()),
    ]
    if llm is not None:
        ok, why = check_llm_residency(llm.base_url, gov)
        out.append(Check("LLM endpoint in the EU", ok and gov.require_eu_hosting,
                         why if gov.require_eu_hosting else "not checked: EU hosting is not enforced"))
    db = env.get("FORGE_DATABASE_URL", "")
    out.append(Check("Database configured", bool(db), "FORGE_DATABASE_URL is set" if db
                     else "FORGE_DATABASE_URL is not set"))
    if admins is not None:
        out.append(Check("An administrator exists", admins > 0, f"{admins} active administrator(s)"))
    out += [Check(name, None, detail) for name, detail in MANUAL]
    return out


def blocking_problems(checks: list[Check]) -> list[str]:
    return [f"{c.name}: {c.detail}" for c in checks if c.ok is False]


def assert_can_start(gov: GovernanceConfig, llm: LLMConfig | None, env: dict | None = None) -> None:
    """In production_eu, refuse to serve while a code check fails (the admin check is the CLI's)."""
    if gov.mode != "production_eu":
        return
    problems = blocking_problems(production_checks(gov, llm, env))
    if problems:
        raise RuntimeError("FORGE will not start in production_eu: " + "; ".join(problems))
