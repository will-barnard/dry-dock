#!/bin/sh
# Every BACKUP_INTERVAL_SECONDS (default daily):
#   backups/dry-dock/db-<date>.sql.gz              pg_dump of the orchestrator DB
#   backups/dry-dock/repos/<slug>-<date>.bundle    every workspace project's repo
#
# Workspace repos exist only in the dry-dock-repos volume, so this is what
# makes unapproved work survive losing it (approved versions are already in
# artifacts/dry-dock/<slug>/). GitHub projects' cached clones are skipped.
# Restore a repo with: git clone <slug>-<date>.bundle <slug>
set -u

INTERVAL="${BACKUP_INTERVAL_SECONDS:-86400}"
BUCKET="${BREW_BUCKET_BACKUPS:-backups}"
export PGPASSWORD="${DB_PASSWORD:-}"
git config --global --add safe.directory '*'

log() { echo "[backup] $*"; }

# PUT with retry. brew-bucket answers 503 while the NAS is asleep; that's
# normal, so back off and retry rather than failing the night.
put() { # <file> <key> <content-type>
  i=1
  while [ "$i" -le 6 ]; do
    code=$(curl -sS -o /tmp/put.out -w '%{http_code}' -T "$1" -X PUT \
      -H "X-API-Key: ${BREW_BUCKET_KEY}" -H "Content-Type: $3" \
      "${BREW_BUCKET_URL%/}/api/v1/b/${BUCKET}/o/$2") || code=000
    case "$code" in
      2*) log "stored ${BUCKET}/$2 ($(wc -c < "$1") bytes)"; return 0 ;;
      507) log "quota exceeded storing $2 — raise the backups quota"; return 1 ;;
      5*|000) log "brew-bucket returned $code for $2, retry $i"; sleep $((i * 60)) ;;
      *) log "brew-bucket rejected $2 with $code: $(cat /tmp/put.out)"; return 1 ;;
    esac
    i=$((i + 1))
  done
  return 1
}

# Don't run in the middle of a Beachhead deploy, and give postgres a moment.
sleep "${BACKUP_START_DELAY_SECONDS:-900}"

while true; do
  if [ -z "${BREW_BUCKET_URL:-}" ] || [ -z "${BREW_BUCKET_KEY:-}" ]; then
    log "BREW_BUCKET_URL / BREW_BUCKET_BACKUP_KEY not set; nothing to do"
  else
    STAMP=$(date -u +%Y-%m-%d)
    if pg_dump -h postgres -U drydock drydock | gzip > /tmp/db.sql.gz; then
      put /tmp/db.sql.gz "dry-dock/db-${STAMP}.sql.gz" application/gzip
    else
      log "pg_dump failed"
    fi
    rm -f /tmp/db.sql.gz

    for slug in $(psql -h postgres -U drydock -d drydock -Atc "SELECT slug FROM projects WHERE source = 'workspace'" 2>/dev/null); do
      repo="/repos/${slug}"
      [ -d "${repo}/.git" ] || { log "no repo for ${slug}"; continue; }
      if git -C "$repo" bundle create -q /tmp/repo.bundle --all; then
        put /tmp/repo.bundle "dry-dock/repos/${slug}-${STAMP}.bundle" application/octet-stream
      else
        log "bundle failed for ${slug}"
      fi
      rm -f /tmp/repo.bundle
    done
  fi
  sleep "$INTERVAL"
done
