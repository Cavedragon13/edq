#!/bin/bash
# The existing user unit owns the catalog process (not a background scanner).
set -e
systemctl --user start dragon-file-watcher.service
curl --retry 6 --retry-connrefused --retry-delay 1 --max-time 5 -fsS http://127.0.0.1:8876/health
printf '\nDragon File Catalog on udragon: http://127.0.0.1:8876/\n'
