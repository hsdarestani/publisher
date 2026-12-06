#!/usr/bin/env bash
# Run through taskservice-2gib-capacity.yml, which loads capacity-observe.sh first.
set -euo pipefail
umask 077

unit=taskservice.slice
cg=/sys/fs/cgroup/$unit
mib=$((1024*1024))
target_high=$((1856*mib))
target_max=$((2048*mib))
runtime=/run/systemd/system.control/$unit.d
persistent=/etc/systemd/system.control/$unit.d

fail() { printf 'RESIZE_GATE=%s\n' "$1" >&2; exit 1; }
meminfo() { awk -v key="$1:" '$1==key {print $2}' /proc/meminfo; }
counter() { awk -v key="$2" '$1==key {print $2}' "$1"; }
psi() { awk '$1=="full" {split($2,a,"="); print a[2]}' "$1"; }
slice_matches() { [[ $(cat "$cg/memory.high") == "$1" && $(cat "$cg/memory.max") == "$2" ]]; }

docker() { timeout --kill-after=2s 10s docker "$@" 9>&-; }
compose() { docker compose -p taskservice -f compose.yaml -f compose-lowmem.experimental.yaml "$@"; }
endpoint() { curl --fail --silent --show-error --max-time 8 -o /dev/null "$1"; }

verify_services() {
  local service id status
  for service in db scanner api worker; do
    id=$(compose ps -q "$service") || return 1
    [[ $id =~ ^[a-f0-9]{12,64}$ ]] || return 1
    status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$id") || return 1
    printf 'HEALTH service=%s status=%s\n' "$service" "$status"
    [[ $status == healthy || ( $service == worker && $status == running ) ]] || return 1
  done
  compose exec -T db pg_isready -t 3 -U postgres -d taskservice >/dev/null &&
  compose exec -T scanner sh -c 'printf "PING\n" | nc -w 3 127.0.0.1 3310 | grep -qx PONG' &&
  compose exec -T api sh -c 'curl -fsS --max-time 6 -H "Host: $TASKSERVICE_HEALTH_HOST" http://127.0.0.1:8080/health/ready' >/dev/null &&
  endpoint https://taskservice.smarbiz.sbs/health/ready &&
  endpoint https://publisher.smarbiz.sbs/healthz/ &&
  endpoint https://reimflow.smarbiz.sbs/
}

cohost_status() {
  local app code
  for app in pwyw ffm-aktuell; do
    code=$(curl -sS --max-time 8 -o /dev/null -w '%{http_code}' "https://$app.smarbiz.sbs/") || code=000
    printf 'COHOST_ENDPOINT app=%s status=%s\n' "$app" "$code"
  done
}

container_status() {
  local ids
  ids=$(docker ps -q) || return 1
  [[ -n $ids ]] || return 1
  # docker inspect exposes only running state, health, restart counts and OOM outcomes.
  # shellcheck disable=SC2086
  docker inspect -f '{{.Name}} {{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}} {{.State.OOMKilled}}' $ids | sort
}

verify_cohosts() {
  local before=$1 after=$2
  awk 'NR==FNR { state[$1]=$2; health[$1]=$3; restarts[$1]=$4; oom[$1]=$5; next }
    $1 in state {
      if (state[$1]!=$2 || (health[$1]=="healthy" && $3!="healthy") || restarts[$1]<$4 || oom[$1]!=$5) {
        print "CONTAINER_REGRESSION=" $1; failed=1
      }
      delete state[$1]
    }
    END {for (name in state) {print "CONTAINER_MISSING=" name; failed=1} exit failed}' "$before" "$after"
}

sample() {
  local host slice host_psi slice_psi host_io slice_io
  host=$(meminfo MemAvailable)
  slice=$(( $(cat "$cg/memory.max") - $(cat "$cg/memory.current") ))
  host_psi=$(psi /proc/pressure/memory)
  slice_psi=$(psi "$cg/memory.pressure")
  host_io=$(psi /proc/pressure/io)
  slice_io=$(psi "$cg/io.pressure")
  printf 'SAMPLE=%s HOST_AVAILABLE_KIB=%s SLICE_HEADROOM_BYTES=%s MEMORY_FULL_AVG10=%s/%s IO_FULL_AVG10=%s/%s SWAP_USED_KIB=%s\n' \
    "$1" "$host" "$slice" "$host_psi" "$slice_psi" "$host_io" "$slice_io" \
    "$(( $(meminfo SwapTotal) - $(meminfo SwapFree) ))"
  awk '$1 ~ /^(pswpin|pswpout|oom_kill)$/ {printf "HOST_VMSTAT %s=%s\n",$1,$2}' /proc/vmstat
  (( host > 256*1024 && slice > 256*mib )) || fail release_reserve
  [[ $(counter /proc/vmstat oom_kill) == "$host_oom" &&
     $(counter "$cg/memory.events" oom) == "$slice_oom" &&
     $(counter "$cg/memory.events" oom_kill) == "$slice_kill" ]] || fail oom_events
  awk -v host="$host_psi" -v slice="$slice_psi" 'BEGIN {exit !(host!="" && slice!="" && host<2 && slice<2)}' &&
  awk -v host="$host_io" -v slice="$slice_io" 'BEGIN {exit !(host!="" && slice!="" && host<10 && slice<10)}'
}

save_dropins() {
  local root=$1 name=$2 property
  mkdir "$record/$name"
  for property in MemoryHigh MemoryMax; do
    if [[ -e $root/50-$property.conf ]]; then
      cp -a -- "$root/50-$property.conf" "$record/$name/"
    fi
  done
}

restore_dropins() {
  local root=$1 name=$2 property file
  for property in MemoryHigh MemoryMax; do
    file=50-$property.conf
    if [[ -e $record/$name/$file ]]; then
      install -d "$root" && cp -a -- "$record/$name/$file" "$root/$file" || return 1
    else
      rm -f -- "$root/$file" || return 1
    fi
  done
}

rollback() {
  local rc=$? attempt
  trap - EXIT
  trap '' HUP INT TERM
  if (( rc == 0 )); then return; fi
  # Restore on-disk files even if returning to the former hard cap must be deferred.
  restore_dropins "$persistent" persistent || echo 'RESIZE_ROLLBACK=persistent_restore_failed'
  for attempt in {1..5}; do
    if (( $(cat "$cg/memory.current") + 32*mib < old_max )); then
      if systemctl set-property --runtime "$unit" "MemoryHigh=$old_high" "MemoryMax=$old_max" &&
         restore_dropins "$runtime" runtime && systemctl daemon-reload && slice_matches "$old_high" "$old_max"; then
        echo 'RESIZE_ROLLBACK=verified'
        exit "$rc"
      fi
      echo 'RESIZE_ROLLBACK=verification_failed'
      exit 1
    fi
    sleep 4
  done
  echo 'RESIZE_ROLLBACK=live_hard_cap_deferred_due_to_current_usage'
  exit 1
}

cd /opt/taskservice
exec 9>/run/lock/taskservice-release.lock
flock -w 12 9 || fail operation_active
[[ $(systemctl show "$unit" -p ControlGroup --value) == /taskservice.slice ]] || fail unexpected_slice
old_high=$(cat "$cg/memory.high")
old_max=$(cat "$cg/memory.max")
if ! slice_matches "$target_high" "$target_max"; then
  [[ $old_max == "$((1536*mib))" && $old_high =~ ^[0-9]+$ && $old_high -le $old_max ]] || fail unexpected_baseline_limits
fi
host_oom=$(counter /proc/vmstat oom_kill)
slice_oom=$(counter "$cg/memory.events" oom)
slice_kill=$(counter "$cg/memory.events" oom_kill)
[[ $host_oom =~ ^[0-9]+$ && $slice_oom =~ ^[0-9]+$ && $slice_kill =~ ^[0-9]+$ ]] || fail oom_counters_unavailable

install -d -m 0700 /var/backups/taskservice/capacity
record=$(mktemp -d /var/backups/taskservice/capacity/resize-XXXXXXXX)
printf 'BASELINE_RECORD=%s\n' "$record"
systemctl cat "$unit" > "$record/systemd-before.txt"
save_dropins "$runtime" runtime
save_dropins "$persistent" persistent
observe | tee "$record/before.txt"
container_status > "$record/containers-before.txt"
cohost_status | tee "$record/cohosts-before.txt"
swapon --show=TYPE,SIZE,USED,PRIO --bytes
verify_services || fail baseline_service_health
(( $(meminfo MemAvailable) > 256*1024 )) || fail baseline_host_reserve

trap rollback EXIT
trap 'exit 143' HUP INT TERM
systemctl set-property --runtime "$unit" "MemoryHigh=$target_high" "MemoryMax=$target_max"
slice_matches "$target_high" "$target_max" || fail runtime_limits
for attempt in {1..6}; do
  if (( attempt > 1 )); then sleep 12; fi
  sample "$attempt" || fail pressure
  verify_services || fail trial_service_health
done
container_status > "$record/containers-after.txt"
verify_cohosts "$record/containers-before.txt" "$record/containers-after.txt" || fail container_regression
cohost_status | tee "$record/cohosts-after.txt"
cmp -s "$record/cohosts-before.txt" "$record/cohosts-after.txt" || fail additional_public_route_status_changed
observe | tee "$record/after.txt"

systemctl set-property "$unit" "MemoryHigh=$target_high" "MemoryMax=$target_max"
grep -Fxq "MemoryHigh=$target_high" "$persistent/50-MemoryHigh.conf" || fail persistent_memory_high
grep -Fxq "MemoryMax=$target_max" "$persistent/50-MemoryMax.conf" || fail persistent_memory_max
systemctl daemon-reload
slice_matches "$target_high" "$target_max" || fail persistent_effective_limits
[[ $(systemctl show "$unit" -p MemoryHigh --value) == "$target_high" &&
   $(systemctl show "$unit" -p MemoryMax --value) == "$target_max" ]] || fail systemd_effective_limits
sample persisted || fail persisted_pressure
verify_services || fail persisted_service_health
systemctl cat "$unit" > "$record/systemd-after.txt"
trap - EXIT HUP INT TERM
echo 'RESIZE_RESULT=persisted_and_verified'
