#!/bin/bash
# Installs (or removes) the watchman of one target in the crontab of the user that runs it (user `algo`, not root):
#   scripts/install_watch.sh <prod|stage>          copy algo_watch.py to ~/algo-watch/, add one cron line, send a trial letter
#   scripts/install_watch.sh <prod|stage> --remove remove that line (the files stay)
# A new install (no line of the target in the crontab) starts the state of the target again; a repeat keeps it.
# Safe to repeat: the line of the target is replaced, never duplicated. The crontab is saved first (read twice, the reads must be equal; only the text
# «no crontab for …» is an empty crontab); the OTHER lines before and after must be equal in content, otherwise the saved crontab is put back and the script refuses. No address or mail key in the env file of the target -> refuses.
set -euo pipefail
TARGET="${1:-}"
MODE="${2:-}"
case "$TARGET" in prod|stage) ;; *) echo "usage: $0 <prod|stage> [--remove]" >&2; exit 2 ;; esac
case "$MODE" in ""|--remove) ;; *) echo "usage: $0 <prod|stage> [--remove]" >&2; exit 2 ;; esac     # a mistyped mode is not an install
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIR="$HOME/algo-watch"
MARK="# algo-watch:$TARGET"
LINE="* * * * * timeout -k 5 55 python3 $DIR/algo_watch.py --target $TARGET >/dev/null 2>&1 $MARK"
mkdir -p "$DIR"
if [ "$MODE" != "--remove" ]; then
  cp "$HERE/algo_watch.py" "$DIR/algo_watch.py"
  echo "--- what the watchman sees right now (--facts; exit 1 does not stop the install) ---"
  python3 "$DIR/algo_watch.py" --target "$TARGET" --facts || echo "сейчас не в порядке: смотрите строки выше (ключ — уровень — слова); установка продолжается" >&2
  echo "--- end of facts ---"
  python3 "$DIR/algo_watch.py" --target "$TARGET" --check-env || { echo "refuse: no address or mail key for the letters" >&2; exit 1; }
fi
BACKUP="$DIR/crontab.before.$(date +%Y%m%d%H%M%S)"
# «no crontab» is an answer only with the text of crontab itself; any other failure (a busy spool, no rights) is not an empty crontab: refuse, change nothing.
read_cron() {   # $1 = file; 1 = the crontab could not be read (the caller says what that means: before the write nothing changed, after it the saved crontab goes back)
  local err rc=0
  err="$(crontab -l 2>&1 >"$1")" || rc=$?
  if [ "$rc" != 0 ]; then
    case "$err" in *"no crontab for "*) : > "$1" ;; *) return 1 ;; esac
  fi
}
read_cron "$BACKUP" || { echo "refuse: crontab -l failed; nothing changed" >&2; exit 1; }
SECOND="$(mktemp "$DIR/crontab.second.XXXXXX")"
read_cron "$SECOND" || { rm -f "$SECOND"; echo "refuse: crontab -l failed; nothing changed" >&2; exit 1; }
if ! cmp -s "$BACKUP" "$SECOND"; then rm -f "$SECOND"; echo "refuse: two reads of the crontab differ; nothing changed" >&2; exit 1; fi
rm -f "$SECOND"
others() { grep -v -F "$MARK" "$1" || true; }          # the CONTENT of the other lines (the cleaning and both reconciliations of money are there), not their number
HAD="$(grep -c -F "$MARK" "$BACKUP" || true)"
NEW="$(mktemp "$DIR/crontab.new.XXXXXX")"
others "$BACKUP" > "$NEW"
[ "$MODE" = "--remove" ] || echo "$LINE" >> "$NEW"
crontab "$NEW" || { rm -f "$NEW"; echo "refuse: crontab could not write the new text; look at \`crontab -l\` (the saved crontab: $BACKUP)" >&2; exit 1; }
AFTER_FILE="$(mktemp "$DIR/crontab.after.XXXXXX")"
WHY=""
read_cron "$AFTER_FILE" || WHY="the crontab could not be read after the write"
[ -n "$WHY" ] || [ "$(others "$BACKUP")" = "$(others "$AFTER_FILE")" ] || WHY="other crontab lines changed"
if [ -n "$WHY" ]; then
  if crontab "$BACKUP"; then SAID="the saved crontab is back ($BACKUP)"; else SAID="the saved crontab could NOT be put back: run \`crontab $BACKUP\` by hand"; fi
  rm -f "$NEW" "$AFTER_FILE"
  echo "refuse: $WHY; $SAID" >&2
  exit 1
fi
AFTER="$(others "$AFTER_FILE" | grep -c . || true)"
rm -f "$NEW" "$AFTER_FILE"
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
