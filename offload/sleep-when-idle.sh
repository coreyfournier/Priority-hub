#!/bin/sh
# Puts this PC to sleep when the offload agent has had no AI jobs for a while. The NAS wakes it again (wake-on-LAN)
# when work is waiting. install-linux.sh runs this as a systemd service.
#
# The agent touches state/last-job at the start and end of every job. A file named stay-awake in the same folder
# keeps the PC awake (create it while you use or maintain the PC; delete it to go back to sleeping when idle).
STATE_DIR=${STATE_DIR:-$(dirname "$0")/state}
IDLE_MINUTES=${IDLE_MINUTES:-20}

mkdir -p "$STATE_DIR"
say() { echo "$(date +%FT%T) $*"; }
say "started: sleeping after $IDLE_MINUTES min without AI jobs"
awake_since=$(date +%s)
last_loop=$awake_since
while true; do
  sleep 30
  now=$(date +%s)
  if [ $((now - last_loop)) -gt 90 ]; then
    # the loop did not run for a while: the PC was asleep. Give the agent time to take the waiting work.
    say "awake again"
    awake_since=$now
  fi
  last_loop=$now
  [ -e "$STATE_DIR/stay-awake" ] && continue
  last=$awake_since
  if [ -e "$STATE_DIR/last-job" ]; then
    t=$(stat -c %Y "$STATE_DIR/last-job")
    [ "$t" -gt "$last" ] && last=$t
  fi
  if [ $((now - last)) -ge $((IDLE_MINUTES * 60)) ]; then
    say "no AI jobs for $IDLE_MINUTES min: going to sleep"
    systemctl suspend
    sleep 5
    awake_since=$(date +%s)
    last_loop=$awake_since
  fi
done
