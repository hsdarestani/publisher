#!/usr/bin/env bash
# Run only against the existing TaskService scanner and its configured update channel.
set -euo pipefail
cd /opt/taskservice
exec 9>/run/lock/taskservice-release.lock
flock -n 9 || { echo 'Another TaskService operation is active'; exit 1; }
compose() { docker compose -p taskservice -f compose.yaml -f compose-lowmem.experimental.yaml "$@"; }
scanner=$(compose ps -q scanner)
api=$(compose ps -q api)
ready() { docker exec "$api" curl --max-time 6 -fsS -o /dev/null -H 'Host: taskservice.smarbiz.sbs' http://127.0.0.1:8080/health/ready; }
if ready 2>/dev/null; then echo 'API_READY=already_healthy'; exit; fi
test "$(docker inspect -f '{{.State.Health.Status}}' "$scanner")" = healthy
cg=/sys/fs/cgroup/taskservice.slice
capacity() {
  local current limit available
  current=$(cat "$cg/memory.current"); limit=$(cat "$cg/memory.max")
  available=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  (( available > 393216 && limit-current > 128*1024*1024 )) &&
  awk '$1=="full" {split($2,a,"="); ok=(a[2]+0 < 1)} END {exit !ok}' "$cg/memory.pressure"
}
capacity || { echo 'SIGNATURE_GATE=insufficient_headroom'; exit 1; }
docker exec "$scanner" grep -Eiq '^ConcurrentDatabaseReload[[:space:]]+no([[:space:]]|$)' /etc/clamav/clamd.conf
version() {
  docker exec "$scanner" sh -c 'printf "nVERSION\n" | nc -w 4 127.0.0.1 3310' |
    sed -nE 's@^ClamAV [0-9.]+/([0-9]+)/([[:alnum:] :+-]+).*$@LOADED_REVISION=\1 BUILT=\2@p'
}
version
# Only wake a daemon that has installed a USR1 handler. An update already in progress can finish.
docker exec -i "$scanner" sh -se <<'CLAM'
pid=$(pidof freshclam || true)
if [ -z "$pid" ]; then echo 'UPDATER=one_shot'; exec freshclam --quiet; fi
case "$pid" in *' '*) echo 'UPDATER=ambiguous'; exit 1;; esac
handled=$(awk '/^SigCgt:/ {print $2}' "/proc/$pid/status")
if [ $((0x$handled & 512)) -ne 0 ]; then
  kill -USR1 "$pid"; echo 'UPDATER=daemon_woken'
else
  echo 'UPDATER=daemon_busy'
fi
CLAM
# Retain the configured safety and freshness checks. Reload only when the on-disk daily revision is newer.
for attempt in {1..12}; do
  if ready 2>/dev/null; then version; echo 'API_READY=healthy'; exit; fi
  if ((attempt == 3)); then
    loaded=$(version | sed -nE 's/^LOADED_REVISION=([0-9]+) .*/\1/p')
    disk=$(docker exec "$scanner" sh -c 'for f in /var/lib/clamav/daily.cld /var/lib/clamav/daily.cvd; do
      [ ! -f "$f" ] || head -c 512 "$f" | cut -d: -f3; done' | sed -nE '/^[0-9]+$/p' | sort -nr | head -1)
    if [[ $disk =~ ^[0-9]+$ && $loaded =~ ^[0-9]+$ ]] && (( disk > loaded )); then
      capacity || { echo 'SIGNATURE_GATE=reload_headroom'; exit 1; }
      docker exec "$scanner" sh -c 'printf "nRELOAD\n" | nc -w 4 127.0.0.1 3310' | grep -q '^RELOADING'
    fi
  fi
  sleep 8
done
version
# Never disclose mirror URLs, proxy credentials or entire service logs.
docker logs --since 10m --tail 400 "$scanner" 2>&1 | python3 -c '
import sys
s=sys.stdin.read().lower()
for token,label in [("429","rate_limited"),("cool-down","cooldown"),("403","upstream_forbidden"),("outdated","outdated"),("dns","dns"),("up-to-date","up_to_date"),("updated","updated")]:
    if token in s: print("UPDATER_STATUS="+label)'
echo 'API_READY=failed_after_update_attempt'
exit 1
