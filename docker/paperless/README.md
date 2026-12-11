# Paperless-ngx (udragon)

Searchable archive for documents (PDF, Word/Office, images, email, text): OCR, full-text search, tags, and duplicate detection. Listed on the Dragonsuite dashboard as an `always_on` entry (like Pi-hole and FreshRSS); Docker keeps it running (`restart: unless-stopped`).

- URL: http://192.168.7.226:8089/ on the LAN, or http://udragon.tailabdedc.ts.net:8089/ over Tailscale. Published on all interfaces; the login is the only protection, so don't port-forward it. It will hold personal records.
- User: `admin`; password in `.env` (git-ignored, mode 600) as `ADMIN_PASSWORD`. Keep a copy in Vaultwarden.
- Stack (from the official `docker-compose.postgres-tika.yml`): paperless-ngx, PostgreSQL 18, Valkey, Gotenberg, Apache Tika. Tika + Gotenberg are what let it read Word/Office files.
- Data lives in Docker volumes `paperless_data`, `paperless_media`, `paperless_pgdata`, `paperless_redisdata`. **Back these up** (see Export below); nothing else keeps a copy of the processed archive.

## Putting documents in

Copy files into `consume/` (or drag them into the web UI). Paperless **moves them out** of `consume/` once imported, so only ever put **copies** there, never your only original.

- Subfolders become tags (`PAPERLESS_CONSUMER_SUBDIRS_AS_TAGS`): `consume/Records/Medical/file.pdf` is tagged `Records` and `Medical`.
- Duplicates are **not** auto-deleted. That would delete the *incoming file* on a hash match. They are imported and flagged instead: open a document and the duplicates are listed (`duplicate_documents` in the API). Matching is on file content (exact bytes), so a re-saved or re-scanned copy of the same paper will not match.

## Backup

`scripts/backup_paperless.sh` runs nightly at 02:40 (cron): Paperless's exporter updates `export/` (incremental), then the folder is tarred, encrypted with gpg (AES256, passphrase `PAPERLESS_BACKUP_PASSPHRASE` in `/srv/containers/edq/.env`; keep a copy in Vaultwarden) and written to `/mnt/ancalagon/Cavedragon/Drive/sys/paperless/paperless_<ts>.tar.gpg` (keeps 7). Each run test-decrypts its archive and checks `manifest.json` is inside. `consume/` and `export/` are git-ignored: this repo is public and auto-pushed nightly. Restore: decrypt, untar into this folder, then `docker compose exec webserver document_importer ../export`.

## Operate

```bash
cd /srv/containers/edq/docker/paperless
docker compose up -d                          # start
docker compose pull && docker compose up -d   # update (read the release notes first)
docker compose logs -f webserver              # watch imports
docker compose exec webserver document_exporter ../export   # full backup into ./export
```

`PAPERLESS_ADMIN_*` only creates the user on first start. Settings reference: https://docs.paperless-ngx.com/configuration/
