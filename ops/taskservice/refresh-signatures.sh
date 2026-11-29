#!/usr/bin/env bash
# Scoped signature recovery. Avoid Docker exec for scanner protocol and updater signaling.
set -euo pipefail
cd /opt/taskservice
exec 9>/run/lock/taskservice-release.lock
flock -w 15 9 || { echo 'Another TaskService operation is active'; exit 1; }
docker() { timeout --kill-after=3s 12s docker "$@" 9>&-; }
compose() { docker compose -p taskservice -f compose.yaml -f compose-lowmem.experimental.yaml "$@"; }
echo 'SIGNATURE_STAGE=locate'
scanner=$(compose ps -q scanner)
test -n "$scanner"
ready() { curl -fsS --max-time 8 -o /dev/null https://taskservice.smarbiz.sbs/health/ready; }
if ready 2>/dev/null; then echo 'API_READY=already_healthy'; exit; fi
test "$(docker inspect -f '{{.State.Health.Status}}' "$scanner")" = healthy
pid=$(docker inspect -f '{{.State.Pid}}' "$scanner")
[[ $pid =~ ^[1-9][0-9]*$ ]]
root=/proc/$pid/root
cg=/sys/fs/cgroup/taskservice.slice
capacity() {
  local current limit available
  current=$(cat "$cg/memory.current"); limit=$(cat "$cg/memory.max")
  available=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
  (( available > 393216 && limit-current > 128*1024*1024 )) &&
  awk '$1=="full" {split($2,a,"="); ok=(a[2]+0 < 1)} END {exit !ok}' "$cg/memory.pressure"
}
capacity || { echo 'SIGNATURE_GATE=insufficient_headroom'; exit 1; }
grep -Eiq '^ConcurrentDatabaseReload[[:space:]]+no([[:space:]]|$)' "$root/etc/clamav/clamd.conf"
echo 'SIGNATURE_STAGE=protocol'
clam_command() {
  timeout --kill-after=2s 8s nsenter -t "$pid" -n python3 - "$1" 9>&- <<'PY'
import socket,re,sys
cmd=sys.argv[1]
assert cmd in ("VERSION","RELOAD")
with socket.create_connection(("127.0.0.1",3310),timeout=3) as s:
    s.sendall(("z"+cmd).encode()+b"\0")
    b=bytearray()
    while len(b)<1024 and 0 not in b:
        chunk=s.recv(1024-len(b))
        if not chunk: break
        b.extend(chunk)
assert 0 in b, "unterminated response"
reply=bytes(b).split(b"\0",1)[0]
if cmd=="VERSION":
    m=re.fullmatch(rb"ClamAV [\w.()+~-]+/(\d{1,18})/([A-Za-z0-9 :+-]{1,48})",reply)
    assert m, "unexpected version format"
    print("LOADED_REVISION="+m[1].decode()+" BUILT="+m[2].decode())
else:
    assert reply==b"RELOADING", "reload rejected"
    print("SIGNATURE_RELOAD=accepted")
PY
}
disk_version() {
  python3 - "$root" <<'PY'
from pathlib import Path
import sys
versions=[]
for name in ("daily.cld","daily.cvd"):
    p=Path(sys.argv[1])/"var/lib/clamav"/name
    if p.is_file():
        with p.open("rb") as f:
            fields=f.read(512).split(b":")
        if len(fields)>2 and fields[0]==b"ClamAV-VDB" and fields[2].isdigit():
            versions.append(int(fields[2]))
if versions: print(max(versions))
PY
}
clam_command VERSION
echo "DISK_DAILY_REVISION=$(disk_version)"
if grep -Eiq '^[[:space:]]*PrivateMirror[[:space:]]+' "$root/etc/clamav/freshclam.conf"; then
  echo UPDATER_SOURCE=private_mirror
elif grep -Eiq '^[[:space:]]*DatabaseMirror[[:space:]]+database\.clamav\.net[[:space:]]*$' "$root/etc/clamav/freshclam.conf"; then
  echo UPDATER_SOURCE=official_configured
else
  echo UPDATER_SOURCE=other_or_default
fi
echo 'SIGNATURE_STAGE=updater'
# Signal only the unique freshclam daemon in the verified scanner container.
pids=$(docker top "$scanner" -eo pid,comm | awk '$2=="freshclam" {print $1}')
if [[ $pids =~ ^[1-9][0-9]*$ ]]; then
  python3 - "$pid" "$pids" 9>&- <<'PY'
import os,pathlib,signal,sys
init,updater=map(int,sys.argv[1:])
p=pathlib.Path("/proc")/str(updater)
fd=os.pidfd_open(updater)
try:
    assert (p/"comm").read_text().strip()=="freshclam"
    assert (p/"cgroup").read_bytes()==(pathlib.Path("/proc")/str(init)/"cgroup").read_bytes()
    mask=next(x.split()[1] for x in (p/"status").read_text().splitlines() if x.startswith("SigCgt:"))
    if int(mask,16)&(1<<(signal.SIGUSR1-1)):
        signal.pidfd_send_signal(fd,signal.SIGUSR1)
        print("UPDATER=daemon_woken")
    else:
        print("UPDATER=daemon_busy")
finally:
    os.close(fd)
PY
elif [[ -z $pids ]]; then
  echo 'UPDATER=no_daemon; not starting concurrent updater'
  exit 1
else
  echo 'UPDATER=ambiguous'
  exit 1
fi
reloaded=0
for attempt in {1..12}; do
  if ready 2>/dev/null; then clam_command VERSION; echo 'API_READY=healthy'; exit; fi
  loaded=$(clam_command VERSION | sed -nE 's/^LOADED_REVISION=([0-9]+) .*/\1/p')
  disk=$(disk_version)
  if [[ $disk =~ ^[0-9]+$ && $loaded =~ ^[0-9]+$ ]] && (( disk > loaded && disk > reloaded )); then
    capacity || { echo 'SIGNATURE_GATE=reload_headroom'; exit 1; }
    echo "SIGNATURE_RELOAD_TARGET=$disk"
    clam_command RELOAD
    reloaded=$disk
  fi
  sleep 8
done
clam_command VERSION
echo "DISK_DAILY_REVISION=$(disk_version)"
docker logs --since 10m --tail 400 "$scanner" 2>&1 | python3 -c '
import sys
s=sys.stdin.read().lower()
for token,label in [("429","rate_limited"),("cool-down","cooldown"),("403","upstream_forbidden"),("outdated","outdated"),("dns","dns"),("up-to-date","up_to_date"),("updated","updated")]:
    if token in s: print("UPDATER_STATUS="+label)'
echo 'API_READY=failed_after_update_attempt'
exit 1
