#!/usr/bin/env bash
# ALGO-69 (READY-1, C): a real restore of the 4 production databases from the nightly copy on the Mac, no servers.
#
#   scripts/restore_check.sh --prod-auth HEAD --prod-exam HEAD --rel-auth HEAD --rel-exam HEAD [--copy YYYYMMDD] [--keep] [--wait-queue SECONDS | --now] [--report FILE]
#   The heads are PARAMETERS (not code).  Now: --prod-auth 5954b77 --prod-exam f6c13cc --rel-auth 2b121865 --rel-exam 1f84e32
#   Exit code: 0 only when there are no discrepancies; 1 discrepancies (or a damaged copy); 2 not checked (busy queue, no such copy, docker did not start).
#   --now: do not look at the queue of the other runs at all (the lead's explicit key); --wait-queue SECONDS waits for two quiet minutes.
#
# Source: ~/algolab-backups/.mirror/<day> (the newest full copy if --copy is not given; mounted READ-ONLY, never changed).
# Temporary Postgres 15-alpine in a docker network with --internal and NO published ports; mail is off (SMTP_* empty, MAIL_STAGE_MODE=true), keys are invented.
# Order: sha256 -> restore (seconds per base) -> rows / indexes / constraints / sequences / freshness -> schema against the migrations of the same version ->
# prod versions alive on the restore (+ money reconcile without --apply) -> a SEPARATE copy migrated to the heads of the release -> money reconcile again -> pay_tails_before_after.
# Any difference is only DESCRIBED (what / was / became / why); nothing is "fixed".  The report carries table names, codes of centres and numbers - never a person's data.
#
# Как часто запускать: раз в месяц и после каждой смены версии Postgres (проверка доказывает копию той ночи, а не будущие).
# Everything this run creates (container, network, volume, images, git worktrees) is written to ONE file at the moment of creation and removed on EVERY exit by name
# (LESSONS 230: nothing by a pattern).  --keep leaves the Postgres container with the restored bases (network and volume too) for the money gate of the lead:
# the apps, images and worktrees are removed anyway.  Docker is not started while containers algo-e2e-* / algo-auth-test-fast-* exist (--wait-queue waits for two quiet minutes).
set -u -o pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
INFRA="$(cd "$HERE/.." && pwd)"
DOCKER="${DOCKER:-docker}"
export DOCKER
NAME="algo-restore-check-$$"
WORK="${RESTORE_CHECK_WORK:-$HOME/.algo-restore-check}/$NAME"
OWN="$WORK/own.txt"
COPY=""
KEEP=0
WAIT=0
NOW=0
REPORT=""
HEADS=()
TREES="${RESTORE_CHECK_TREES:-$(cd "$INFRA/.." && pwd)}"

usage() { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
  case "$1" in
    --copy) COPY="${2:-}"; shift 2 ;;
    --keep) KEEP=1; shift ;;
    --wait-queue) WAIT="${2:-0}"; shift 2 ;;
    --now) NOW=1; shift ;;
    --prod-auth|--prod-exam|--rel-auth|--rel-exam) [ -n "${2:-}" ] || { echo "$1 needs a value (head of the code)" >&2; exit 2; }; HEADS+=("$1" "$2"); shift 2 ;;
    --report) REPORT="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done
for h in --prod-auth --prod-exam --rel-auth --rel-exam; do
  case " ${HEADS[*]:-} " in *" $h "*) ;; *) echo "the head $h is not given: the heads of prod and of the release are parameters, see --help" >&2; usage >&2; exit 2 ;; esac
done
[ -n "$REPORT" ] || REPORT="$WORK/RESTORE_REPORT.md"

mkdir -p "$WORK"
: > "$OWN"

cleanup() {
  local code=$?
  trap - EXIT INT TERM
  [ -f "$OWN" ] || exit "$code"
  # reverse order: containers first, then network / volume (only when the containers are gone), images, worktrees
  local kind name extra
  while IFS=$'\t' read -r kind name extra; do
    [ "$kind" = container ] || continue
    if [ "$KEEP" = 1 ] && [ "$name" = "$NAME" ]; then continue; fi
    case "$name" in "$NAME"|"$NAME"-*) "$DOCKER" rm -f -v "$name" >/dev/null 2>&1 ;; esac
  done < "$OWN"
  if [ "$KEEP" = 1 ]; then
    echo "kept for the money gate: container $NAME, network $NAME-net, volume $NAME-data (remove with: docker rm -f -v $NAME; docker network rm $NAME-net; docker volume rm $NAME-data)"
  else
    while IFS=$'\t' read -r kind name extra; do
      case "$kind" in
        network) "$DOCKER" network rm "$name" >/dev/null 2>&1 ;;
        volume) "$DOCKER" volume rm "$name" >/dev/null 2>&1 ;;
      esac
    done < "$OWN"
  fi
  while IFS=$'\t' read -r kind name extra; do
    case "$kind" in
      image) "$DOCKER" rmi "$name" >/dev/null 2>&1 ;;
      worktree) git -C "$extra" worktree remove --force "$name" >/dev/null 2>&1; git -C "$extra" worktree prune >/dev/null 2>&1 ;;
    esac
  done < "$OWN"
  exit "$code"
}
trap cleanup EXIT INT TERM

INFRA_HEAD="$(git -C "$INFRA" rev-parse --short HEAD 2>/dev/null || echo unknown)"
python3 -I "$HERE/restore_check_lib.py" --name "$NAME" --own "$OWN" --work "$WORK" --copy "$COPY" --trees "$TREES" --mirror "${RESTORE_CHECK_MIRROR:-$HOME/algolab-backups/.mirror}" --report "$REPORT" \
  --infra-head "$INFRA_HEAD" --wait-queue "$WAIT" "${HEADS[@]}" $([ "$KEEP" = 1 ] && echo --keep) $([ "$NOW" = 1 ] && echo --now)
code=$?
[ -f "$REPORT" ] && echo "report: $REPORT (exit code $code)"
exit "$code"
