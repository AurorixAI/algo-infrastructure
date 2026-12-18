#!/bin/bash
# Mac of the owner: launchd (me.algolab.backup-pull) starts the COPY ~/algolab-backups/bin/pull_prod_backups.sh, not the file of the repository.
# This step refreshes the copy and checks with diff that it is the same. Run by the lead after the release is merged; changes nothing else.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${ALGO_BACKUP_ROOT:-$HOME/algolab-backups}/bin/pull_prod_backups.sh"
mkdir -p "$(dirname "$DEST")"
cp "$HERE/pull_prod_backups.sh" "$DEST"
chmod 755 "$DEST"
diff -q "$HERE/pull_prod_backups.sh" "$DEST" && echo "the launchd copy is up to date: $DEST"
