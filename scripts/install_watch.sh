#!/bin/bash
# Installs (or removes) the watchman of one target in the crontab of the user that runs it (user `algo`, not root):
#   scripts/install_watch.sh <prod|stage>          copy algo_watch.py to ~/algo-watch/, add one cron line, send a trial letter
#   scripts/install_watch.sh <prod|stage> --remove remove that line (the files stay)
# A new install (no line of the target in the crontab) starts the state of the target again; a repeat keeps it.
# Safe to repeat: the line of the target is replaced, never duplicated. The crontab is saved first; the number of the OTHER lines before and
# after must be equal, otherwise the saved crontab is put back and the script refuses. No address or mail key in the env file of the target -> refuses.
set -euo pipefail
TARGET="${1:-}"
MODE="${2:-}"
case "$TARGET" in prod|stage) ;; *) echo "usage: $0 <prod|stage> [--remove]" >&2; exit 2 ;; esac
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="$HOME/algo-watch"
MARK="# algo-watch:$TARGET"
LINE="* * * * * timeout -k 5 55 python3 $DIR/algo_watch.py --target $TARGET >/dev/null 2>&1 $MARK"
mkdir -p "$DIR"
if [ "$MODE" != "--remove" ]; then
  cp "$HERE/algo_watch.py" "$DIR/algo_watch.py"
  python3 "$DIR/algo_watch.py" --target "$TARGET" --check-env || { echo "refuse: no address or mail key for the letters" >&2; exit 1; }
fi
BACKUP="$DIR/crontab.before.$(date +%Y%m%d%H%M%S)"
crontab -l > "$BACKUP" 2>/dev/null || : > "$BACKUP"
others() { grep -v -F "$MARK" "$1" | grep -c . || true; }
BEFORE="$(others "$BACKUP")"
HAD="$(grep -c -F "$MARK" "$BACKUP" || true)"
NEW="$(mktemp "$DIR/crontab.new.XXXXXX")"
grep -v -F "$MARK" "$BACKUP" > "$NEW" || true
[ "$MODE" = "--remove" ] || echo "$LINE" >> "$NEW"
crontab "$NEW"
AFTER_FILE="$(mktemp "$DIR/crontab.after.XXXXXX")"
crontab -l > "$AFTER_FILE" 2>/dev/null || : > "$AFTER_FILE"
AFTER="$(others "$AFTER_FILE")"
rm -f "$NEW" "$AFTER_FILE"
if [ "$BEFORE" != "$AFTER" ]; then
  crontab "$BACKUP"
  echo "refuse: other crontab lines changed ($BEFORE -> $AFTER); the saved crontab is back ($BACKUP)" >&2
  exit 1
fi
if [ "$MODE" = "--remove" ]; then
  echo "removed the line of $TARGET; other lines: $AFTER; saved: $BACKUP"
  exit 0
fi
echo "installed $TARGET; other lines: $AFTER; saved: $BACKUP"
if [ "$HAD" = 0 ]; then   # the line was not there (first install or after a removal): the old «last run» would be told as «the server did not work»
  STATE="state.json"; [ "$TARGET" = "prod" ] || STATE="state-$TARGET.json"
  rm -f "$DIR/$STATE" "/dev/shm/algo-watch-$(id -u)-$STATE"
fi
python3 "$DIR/algo_watch.py" --target "$TARGET" --trial && echo "trial letter sent"
