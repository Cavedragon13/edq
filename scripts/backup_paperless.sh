#!/bin/bash
# backup_paperless.sh — nightly encrypted backup of the Paperless-ngx archive to ancalagon.
# Cron: 02:40 daily. Added 2026-12-10: the archive lives only in Docker volumes, so it had no backup.
#
# What: Paperless's own exporter (documents, archive PDFs, thumbnails, manifest.json with every tag,
# correspondent and setting) writes an incremental mirror into docker/paperless/export, which is then
# tarred and encrypted with gpg (AES256) using PAPERLESS_BACKUP_PASSPHRASE from /srv/containers/edq/.env.
# The archive holds personal records, so it is never stored on the NAS unencrypted.
# Where: /mnt/ancalagon/Cavedragon/Drive/sys/paperless/paperless_<ts>.tar.gpg (keeps 7).
# Each run test-decrypts its own archive and checks that manifest.json is inside before reporting success.
#
# Restore: docker compose exec webserver document_importer ../export  (after decrypting + untarring into
# docker/paperless/ so that ./export exists) — https://docs.paperless-ngx.com/administration/#importer
set -euo pipefail

APP=/srv/containers/edq/docker/paperless
DEST=/mnt/ancalagon/Cavedragon/Drive/sys/paperless
KEEP=7
TS=$(date +%Y%m%d_%H%M%S)
log() { echo "[$(date '+%F %T')] $*"; }

PASS=$(grep -E '^PAPERLESS_BACKUP_PASSPHRASE=' /srv/containers/edq/.env | cut -d= -f2-)
[ -n "$PASS" ] || { log "ERROR: PAPERLESS_BACKUP_PASSPHRASE missing from .env"; exit 1; }

cd "$APP"
docker compose ps --status running --format '{{.Name}}' | grep -qx paperless || { log "ERROR: paperless container is not running"; exit 1; }

log "Exporting (incremental, -d removes files of deleted documents from the mirror)"
docker compose exec -T webserver document_exporter ../export -d --no-progress-bar >/dev/null

mkdir -p "$DEST"
OUT="$DEST/paperless_$TS.tar.gpg"
tar -C "$APP" -cf - export \
    | gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-fd 3 \
          --symmetric --cipher-algo AES256 -o "$OUT" 3<<<"$PASS"

log "Verifying $OUT"
LIST=$(mktemp)
trap 'rm -f "$LIST"' EXIT
gpg --batch --quiet --pinentry-mode loopback --passphrase-fd 3 -d "$OUT" 3<<<"$PASS" | tar -tf - > "$LIST"
grep -qx 'export/manifest.json' "$LIST" || { log "ERROR: manifest.json missing from $OUT"; rm -f -- "$OUT"; exit 1; }
NFILES=$(wc -l < "$LIST")

ls -1t "$DEST"/paperless_*.tar.gpg 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do rm -f -- "$old"; done

log "paperless backup finished: $(basename "$OUT") ($(du -h "$OUT" | cut -f1)), $NFILES entries, manifest ok"
