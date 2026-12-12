#!/bin/sh
# watchdog.sh -- reference supervisor for pond_delegate on hosts
# without systemd (containers, ephemeral vms, laptops). on a real
# box prefer the systemd unit in delegate/README.md; this loop is
# the fallback that still leaves a death record.
#
# contract:
#   ./watchdog.sh [delegate-dir]
# delegate-dir (default: this script's directory) must contain:
#   start.sh     launcher that execs pond_delegate.py in the
#                foreground (config via env file it sources)
#   delegate.log append-only log; watchdog lines land here too
# the watchdog writes delegate.pid (child pid) beside start.sh,
# restarts the delegate on any exit with backoff (10s doubling
# to 300s, reset after a 10-minute run), and logs exit code +
# runtime for every death. combined with the delegate's own
# "exiting: reason=... code=..." final line, that distinguishes
# clean drain (0), crash (1 + traceback), config refusal (2),
# second-signal kill (130), and sigkill/oom/vm-replacement
# (no delegate final line at all -- the absence is the signal).
#
# stop the delegate for real: kill the watchdog first, then the
# delegate pid. killing only the delegate restarts it, by design.
set -u
dir="${1:-$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)}"
cd "$dir" || exit 1
backoff=10
while true; do
  start=$(date +%s)
  echo "[watchdog $(date '+%F %T %Z')] starting delegate" >> delegate.log
  ./start.sh >> delegate.log 2>&1 < /dev/null &
  child=$!
  echo "$child" > delegate.pid
  wait "$child"
  code=$?
  ran=$(( $(date +%s) - start ))
  echo "[watchdog $(date '+%F %T %Z')] delegate exited code=$code after ${ran}s; restarting in ${backoff}s" >> delegate.log
  if [ "$ran" -gt 600 ]; then backoff=10; fi
  sleep "$backoff"
  backoff=$(( backoff * 2 ))
  if [ "$backoff" -gt 300 ]; then backoff=300; fi
done
