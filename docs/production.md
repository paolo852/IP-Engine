# Production instance (T33)

The public demo (`render.yaml`) runs in `mode: development` with `auth.mode: demo`:
synthetic and public data only, no login. Real portfolios, confidential dossiers and
any personal data enter **only** an instance in `mode: production_eu` (rule 6).

## What the code enforces

`governance.yaml` for production:

```yaml
mode: production_eu
auth:
  mode: accounts          # required: production_eu refuses 'demo'
  session_hours: 10
  max_failed_logins: 5
  lockout_minutes: 15
  min_password_length: 12
residency:
  require_eu_hosting: true
contacts:
  enabled_in_dev: false
  require_lawful_basis: true
```

and `llm.yaml` with a `base_url` that points at an EU endpoint.

The web app **will not start** in `production_eu` while one of these fails:

- sign-in by personal accounts;
- Secure (HTTPS-only) session cookies, which production_eu sets on its own;
- EU hosting enforced, with the LLM endpoint in the EU;
- a lawful basis required for contacts;
- a database configured.

`forge production-check` prints every check, plus the ones only people can confirm. It
also counts the active administrators.

## Accounts

- Each account keeps only a username, an optional display name, a role from
  `governance.yaml` and a salted scrypt hash. No e-mail address is stored.
- A sign-in is a random token in an HttpOnly, SameSite=Lax cookie. Only its SHA-256 is
  stored.
- These actions sign the account out everywhere:
  - signing out;
  - changing the role;
  - disabling the account;
  - resetting the password.
- After 5 wrong passwords the account is locked for 15 minutes (configurable).
- New and reset accounts must choose their own password at first sign-in.
- A form posted from another site is refused.
- The last active administrator cannot be disabled or demoted.
- The access log (`auth_event`, also under **Users**) records the following, with who did
  each. It stores no IP addresses and no passwords.
  - sign-ins;
  - failures;
  - lockouts;
  - sign-outs;
  - every account change.

First administrator, once:

```
FORGE_ADMIN_USER=giulia FORGE_ADMIN_PASSWORD='temporary-long-pass' forge user bootstrap
```

The entrypoint runs this command when both variables are set. It does nothing if any
account already exists.

Then use **Users** in the sidebar, or the CLI:

```
FORGE_NEW_PASSWORD='temporary-long-pass' forge user add marco --role tto
forge user list | role marco committee | disable marco | enable marco | reset marco
```

Passwords never go on the command line: the CLI reads them from an environment variable
or prompts for them. The CLI is for operators with shell access to the server, so its
`FORGE_ROLE` is the operator's, not a web user's.

## What people must confirm (`TODO` in the check)

- EU hosting for the database, the application and its backups, under a DPA.
- A DPA with the LLM provider: EU processing, no training on the data, zero or short
  retention.
- Confidentiality agreements for every role that has `view_confidential`.
- A DPIA covering the relationship graph and the confidential dossiers.
- A documented lawful basis for each contact record.
- HTTPS only.

## Not yet

- Single sign-on with the university's identity provider (SAML/OIDC).
- Two-factor authentication.

Until one of these exists, accounts with passwords are the sign-in method.
