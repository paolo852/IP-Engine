#!/usr/bin/env sh
# Container entrypoint for the FORGE demo UI.
#
# Optional one-time setup, then serve. Toggle with env vars:
#   FORGE_AUTO_MIGRATE=1  -> run `forge db upgrade` before serving
#   FORGE_AUTO_SEED=1     -> load the synthetic demo data (offline) before serving
# FORGE_DATABASE_URL must point at a reachable Postgres (e.g. a Supabase project).
set -e

if [ -z "${FORGE_DATABASE_URL}" ]; then
  echo "error: FORGE_DATABASE_URL is not set" >&2
  exit 1
fi

if [ "${FORGE_AUTO_MIGRATE}" = "1" ]; then
  echo "[entrypoint] running migrations..."
  forge db upgrade
fi

#   FORGE_PUBLIC_FUNDING=1 -> load the CORDIS open-data export (EU R&I funding) if not loaded yet.
# It runs in the BACKGROUND: the download + parse takes minutes, longer than a host's
# port-binding timeout (Render), so the server must not wait for it. The corpus is
# written atomically (.part then rename) and the app picks it up on the next request
# that needs it (the index is keyed on the file's mtime); until then S1 public funding
# and CORDIS company discovery simply have no corpus, as when the variable is off.
#   FORGE_SCREENING=1 -> load the EU health projects for the screening (T41), once per database,
#     and look up their pages on the EU result platforms (T42), at most once a week. Since T43 the
#     finished projects of every other part of the programmes are loaded too, for the results map.
#   FORGE_SCREENING_READ=1 -> then read the projects' public summaries on CORDIS, one page at a time
#     (several hours for all; safe to interrupt, each start goes on from where it stopped).
# Both jobs run one after the other, never together: a small host has little memory.
(
  if [ "${FORGE_PUBLIC_FUNDING}" = "1" ] && [ ! -f data/cordis_projects.jsonl.gz ]; then
    echo "[entrypoint] loading EU public-funding corpus from CORDIS in the background..."
    nice -n 10 forge public-funding load \
      && echo "[entrypoint] CORDIS corpus ready" \
      || echo "[entrypoint] CORDIS download failed (continuing without it)"
  fi
  if [ "${FORGE_SCREENING}" = "1" ]; then
    echo "[entrypoint] loading the EU results screening in the background..."
    FORGE_ROLE=admin nice -n 10 forge screening load --if-empty \
      && echo "[entrypoint] screening ready" \
      || echo "[entrypoint] screening load failed (continuing without it)"
    FORGE_ROLE=admin nice -n 10 forge screening platforms --max-age-days 7 \
      || echo "[entrypoint] EU result platforms not reachable (continuing without them)"
    if [ "${FORGE_SCREENING_READ}" = "1" ]; then
      FORGE_ROLE=admin nice -n 10 forge screening read --view candidates --area all --limit 6500 > /dev/null 2>&1 \
        && echo "[entrypoint] public summaries read" \
        || echo "[entrypoint] reading the public summaries stopped (it goes on at the next start)"
    fi
  fi
) &

#   FORGE_RESET_DEMO=<token> -> delete and rebuild the synthetic demo ONCE per token (the
# last token applied is kept in the database, so restarts do not reset again). Change the
# value (e.g. to today's date) to reset again; empty or "0" = never.
if [ "${FORGE_AUTO_SEED}" = "1" ]; then
  echo "[entrypoint] seeding synthetic demo data..."
  if [ -n "${FORGE_RESET_DEMO}" ] && [ "${FORGE_RESET_DEMO}" != "0" ]; then
    forge seed --reset-once "${FORGE_RESET_DEMO}" || echo "[entrypoint] seed skipped/failed (continuing)"
  else
    forge seed || echo "[entrypoint] seed skipped/failed (continuing)"
  fi
fi

# T33: the first administrator, only when no account exists yet (accounts mode).
#   FORGE_ADMIN_USER + FORGE_ADMIN_PASSWORD -> created once; they must pick a new password at sign-in.
if [ -n "${FORGE_ADMIN_USER}" ] && [ -n "${FORGE_ADMIN_PASSWORD}" ]; then
  echo "[entrypoint] ensuring a first administrator exists..."
  FORGE_ROLE=admin forge user bootstrap || echo "[entrypoint] admin bootstrap failed (continuing)"
fi

echo "[entrypoint] starting FORGE demo UI on ${FORGE_HOST:-0.0.0.0}:${PORT:-8000}"
exec forge serve --host "${FORGE_HOST:-0.0.0.0}" --port "${PORT:-8000}"
