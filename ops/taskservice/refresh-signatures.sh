#!/usr/bin/env bash
# Run only against the existing TaskService scanner and its configured update channel.
set -euo pipefail
cd /opt/taskservice
exec 9>/run/lock/taskservice-release.lock
flock -w 15 9 || { echo 'Another TaskService operation is active'; exit 1; }
# Never pass the lock FD to Docker clients, and bound potentially hung exec calls.
docker() { timeout --kill-after=3s 25s docker "$@" 9>&-; }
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
disk_version() {
  docker exec "$scanner" sh -c 'for f in /var/lib/clamav/daily.cld /var/lib/clamav/daily.cvd; do
    [ ! -f "$f" ] || head -c 512 "$f" | cut -d: -f3; done' |
    sed -nE '/^[0-9]+$/p' | sort -nr | head -1
}
version
echo "DISK_DAILY_REVISION=$(disk_version)"
docker exec "$scanner" sh -c '
  if grep -Eiq "^[[:space:]]*PrivateMirror[[:space:]]+" /etc/clamav/freshclam.conf; then echo UPDATER_SOURCE=private_mirror;
  elif grep -Eiq "^[[:space:]]*DatabaseMirror[[:space:]]+database\.clamav\.net[[:space:]]*$" /etc/clamav/freshclam.conf; then echo UPDATER_SOURCE=official_configured;
  else echo UPDATER_SOURCE=other_or_default; fi
  if command -v nslookup >/dev/null; then nslookup -type=TXT current.cvd.clamav.net 2>/dev/null || true; fi
' | python3 -c '
import re,sys
for line in sys.stdin:
    if re.fullmatch(r"UPDATER_SOURCE=[a-z_]+\n?",line): print(line.strip())
    for m in re.finditer(r"[0-9]+\.[0-9]+\.[0-9]+[^:\s]*:\d+:(\d+):(\d{9,12}):",line):
        print("SCANNER_DNS_DAILY="+m[1]+" DNS_TIMESTAMP="+m[2])'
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
reloaded=0
for attempt in {1..12}; do
  if ready 2>/dev/null; then version; echo 'API_READY=healthy'; exit; fi
  loaded=$(version | sed -nE 's/^LOADED_REVISION=([0-9]+) .*/\1/p')
  disk=$(disk_version)
  if [[ $disk =~ ^[0-9]+$ && $loaded =~ ^[0-9]+$ ]] && (( disk > loaded && disk > reloaded )); then
    capacity || { echo 'SIGNATURE_GATE=reload_headroom'; exit 1; }
    echo "SIGNATURE_RELOAD_TARGET=$disk"
    docker exec "$scanner" sh -c 'printf "nRELOAD\n" | nc -w 4 127.0.0.1 3310' | grep -q '^RELOADING'
    reloaded=$disk
  fi
  sleep 8
done
version
echo "DISK_DAILY_REVISION=$(disk_version)"
# Never disclose mirror URLs, proxy credentials or entire service logs.
docker logs --since 10m --tail 400 "$scanner" 2>&1 | python3 -c '
import sys
s=sys.stdin.read().lower()
for token,label in [("429","rate_limited"),("cool-down","cooldown"),("403","upstream_forbidden"),("outdated","outdated"),("dns","dns"),("up-to-date","up_to_date"),("updated","updated")]:
    if token in s: print("UPDATER_STATUS="+label)'
echo 'API_READY=failed_after_update_attempt'
exit 1
