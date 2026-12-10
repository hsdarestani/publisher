#!/usr/bin/env bash
# Runs on the existing Publisher host using its own Compose configuration.
set -euo pipefail
umask 077
phase=${1:?}
revision=${2:-}
backup_scope=${3:-off_host}
[[ $backup_scope == off_host || $backup_scope == demo_local ]]
cd /opt/taskservice
exec 9>/run/lock/taskservice-release.lock
flock -n 9 || { echo 'A TaskService release operation is active'; exit 1; }
compose() { docker compose -p taskservice -f compose.yaml -f compose-lowmem.experimental.yaml "$@"; }
sql() { compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U postgres -d "$1" "${@:2}"; }
die() { echo "$*" >&2; exit 1; }
config=/etc/taskservice/release.env
load_backup_config() {
  [[ -f $config && ! -L $config && $(stat -c '%u:%a' "$config") =~ ^0:(400|600)$ ]] ||
    die 'BACKUP_GATE: approved recovery configuration unavailable'
  # Root-owned operational configuration. Never print its contents.
  source "$config"
  : "${TASKSERVICE_BACKUP_MOUNT:?}" "${TASKSERVICE_BACKUP_DIR:?}" "${TASKSERVICE_AGE_RECIPIENT:?}" "${TASKSERVICE_RECOVERY_IDENTITY:?}"
  local mount dest
  mount=$(realpath -e "$TASKSERVICE_BACKUP_MOUNT")
  dest=$(realpath -e "$TASKSERVICE_BACKUP_DIR")
  [[ $mount != / && ( $dest == "$mount" || $dest == "$mount/"* ) ]] || die 'BACKUP_GATE: destination outside approved mount'
  [[ $(findmnt -n -T "$dest" -o TARGET) == "$mount" ]] || die 'BACKUP_GATE: recovery mount unavailable'
  [[ $(findmnt -n -T "$dest" -o FSTYPE) =~ ^(nfs|nfs4|cifs|fuse.sshfs|ceph)$ ]] || die 'BACKUP_GATE: off-host storage not verified'
  [[ -r $TASKSERVICE_RECOVERY_IDENTITY ]] || die 'BACKUP_GATE: recovery identity unavailable'
  command -v age >/dev/null
  checkpoint_storage=off_host
}
require_demo() {
  local api
  api=$(compose ps -q api)
  timeout 8 docker exec "$api" sh -c 'test "$Demo__Enabled" = true && test "$Identity__Mode" = native && test "$Mail__DeliveryMode" = disabled' ||
    die 'DEMO_GATE: native demo with disabled mail required'
  curl -fsS --max-time 10 https://taskservice.smarbiz.sbs/api/v1/session |
    python3 -c 'import json,sys; s=json.load(sys.stdin); sys.exit(0 if s.get("demo") is True and s.get("signedIn") is False else 1)' ||
    die 'DEMO_GATE: public demo session not verified'
}
load_demo_backup_config() {
  require_demo
  export PATH="/run/taskservice-recovery-tools:$PATH"
  command -v age >/dev/null && command -v age-keygen >/dev/null || die 'DEMO_GATE: age tools unavailable'
  local root=/var/backups/taskservice identity=/etc/taskservice/recovery/host-checkpoint.agekey
  [[ -d $root && ! -L $root && $(stat -c '%u:%a' "$root") == 0:700 ]] || die 'DEMO_GATE: verified local checkpoint directory missing'
  [[ -f $identity && ! -L $identity && $(stat -c '%u:%a' "$identity") == 0:400 ]] || die 'DEMO_GATE: verified local recovery identity missing'
  TASKSERVICE_BACKUP_DIR=$root
  TASKSERVICE_RECOVERY_IDENTITY=$identity
  TASKSERVICE_AGE_RECIPIENT=$(age-keygen -y "$identity")
  checkpoint_storage=host_local_demo
  echo 'BACKUP_SCOPE=host_local_demo_only'
}
load_release_backup_config() {
  if [[ $backup_scope == demo_local ]]; then load_demo_backup_config; else load_backup_config; fi
}
ready() {
  compose exec -T api sh -c 'curl -fsS --max-time 8 -H "Host: $TASKSERVICE_HEALTH_HOST" http://127.0.0.1:8080/health/ready' >/dev/null &&
  curl -fsS --max-time 10 https://taskservice.smarbiz.sbs/api/v1/session |
    python3 -c 'import json,sys; s=json.load(sys.stdin); sys.exit(0 if s.get("demo") is (sys.argv[1]=="demo_local") and s.get("signedIn") is False else 1)' "$backup_scope" &&
  (cd /opt/aplus-publisher && docker compose exec -T web curl -fsS --max-time 8 http://127.0.0.1:8000/healthz/ >/dev/null)
}
scanner_version_evidence() (
  set -eu
  local api pid ip port hours
  api=$(compose ps -q api)
  pid=$(docker inspect -f '{{.State.Pid}}' "$api")
  ip=$(timeout 5 docker exec "$api" sh -c 'getent ahostsv4 "$ClamAv__Host"' | awk 'NR==1 {print $1}')
  port=$(timeout 5 docker exec "$api" printenv ClamAv__Port) || port=3310
  hours=$(timeout 5 docker exec "$api" printenv ClamAv__MaxSignatureAgeHours)
  timeout 8 nsenter -t "$pid" -n python3 - "$ip" "$port" "$hours" <<'PY'
import datetime
import re
import socket
import sys

ip, port, hours = sys.argv[1:]
with socket.create_connection((ip, int(port)), timeout=3) as sock:
    sock.sendall(b"zVERSION\0")
    data = bytearray()
    while len(data) < 1024 and 0 not in data:
        chunk = sock.recv(1024 - len(data))
        if not chunk:
            break
        data.extend(chunk)
if 0 not in data:
    print("SCANNER_VERSION=unterminated")
    sys.exit()
reply = bytes(data).split(b"\0", 1)[0]
match = re.fullmatch(rb"ClamAV [\w.()+~-]+/(\d{1,18})/([A-Za-z0-9 :+-]{1,48})", reply)
if not match:
    print("SCANNER_VERSION=unexpected_format")
    sys.exit()
stamp = match[2].decode("ascii")
print(f"SCANNER_DATABASE={int(match[1])} SCANNER_BUILD={stamp}")
try:
    built = datetime.datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y").replace(tzinfo=datetime.timezone.utc)
except ValueError:
    print("SCANNER_BUILD_FORMAT=unexpected")
else:
    age = (datetime.datetime.now(datetime.timezone.utc) - built).total_seconds() / 3600
    print(f"SCANNER_AGE_HOURS={age:.2f} CONFIGURED_MAX_HOURS={int(hours)}")
PY
)
service_health() {
  compose config -q
  local unhealthy=0
  for svc in db scanner api worker; do
    local cid health
    cid=$(compose ps -q "$svc")
    if [[ -z $cid ]]; then echo "SERVICE=$svc HEALTH=absent"; unhealthy=1; continue; fi
    health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid")
    printf 'SERVICE=%s HEALTH=%s\n' "$svc" "$health"
    if [[ $health != healthy && !( $svc == worker && $health == running ) ]]; then unhealthy=1; fi
  done
  local bytes headroom group limit current mem free_db free_image dbpath
  if ((unhealthy)); then
    printf 'MEM_AVAILABLE_KIB=%s DISK_AVAILABLE_KIB=%s\n' "$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)" "$(df -Pk . | awk 'NR==2 {print $4}')"
    local cg=/sys/fs/cgroup/taskservice.slice
    for metric in memory.current memory.max memory.high memory.swap.current pids.current pids.max cgroup.freeze; do
      if [[ -r $cg/$metric ]]; then printf 'CGROUP_%s=%s\n' "$metric" "$(cat "$cg/$metric")"; fi
    done
    if [[ -r $cg/memory.events ]]; then awk '{print "MEMORY_EVENT_" $1 "=" $2}' "$cg/memory.events"; fi
    for metric in cpu memory io; do
      if [[ -r $cg/$metric.pressure ]]; then awk -v m="$metric" '{print "PRESSURE_" m "_" $1 "=" $2}' "$cg/$metric.pressure"; fi
    done
    for svc in db scanner api worker; do
      cid=$(compose ps -q "$svc")
      if [[ -n $cid ]]; then
        docker inspect -f 'PROCESS={{.Name}} PAUSED={{.State.Paused}} OOM_KILLED={{.State.OOMKilled}} RESTARTS={{.RestartCount}}' "$cid"
      fi
    done
    if (load_backup_config) >/dev/null 2>&1; then echo RECOVERY_DESTINATION=verified_mount; else echo RECOVERY_DESTINATION=unverified; fi
    # Use read-only probes bounded independently, including when Docker exec hangs.
    if timeout 8 docker exec "$(compose ps -q db)" pg_isready -t 3 -U postgres -d taskservice >/dev/null; then echo DB_ACCEPTING=yes; else echo DB_ACCEPTING=no; fi
    if timeout 8 docker exec "$(compose ps -q scanner)" sh -c 'printf "PING\n" | nc -w 3 127.0.0.1 3310 | grep -qx PONG'; then echo SCANNER_PONG=yes; else echo SCANNER_PONG=no; fi
    scanner_version_evidence || echo SCANNER_VERSION=probe_unavailable
    curl -sS --max-time 8 -o /dev/null -w 'PUBLIC_SESSION_HTTP=%{http_code}\n' https://taskservice.smarbiz.sbs/api/v1/session || true
    die 'READINESS_GATE: unhealthy baseline'
  fi
}
release_capacity() {
  local host_available=$1 slice_available=$2 disk_available=$3 db_bytes=$4 failed=0
  local memory_floor=$((256*1024*1024)) disk_floor=$((3*db_bytes+256*1024*1024))
  if ((host_available <= memory_floor)); then
    printf 'CAPACITY_BLOCKER=host_memory available=%s must_exceed=%s\n' "$host_available" "$memory_floor"
    failed=1
  fi
  if ((slice_available <= memory_floor)); then
    printf 'CAPACITY_BLOCKER=taskservice_slice_memory available=%s must_exceed=%s\n' "$slice_available" "$memory_floor"
    failed=1
  fi
  if ((disk_available <= disk_floor)); then
    printf 'CAPACITY_BLOCKER=database_disk available=%s must_exceed=%s\n' "$disk_available" "$disk_floor"
    failed=1
  fi
  return "$failed"
}
memory_breakdown() {
  local subject=$1 cg=$2 metric
  for metric in memory.current memory.max memory.high; do
    if [[ -r $cg/$metric ]]; then printf 'CAPACITY_MEMORY scope=%s %s=%s\n' "$subject" "$metric" "$(cat "$cg/$metric")"; fi
  done
  if [[ -r $cg/memory.stat ]]; then
    awk -v scope="$subject" '$1 ~ /^(anon|file|shmem|kernel|slab_reclaimable|inactive_file)$/ {
      printf "CAPACITY_MEMORY scope=%s %s=%s\n", scope, $1, $2
    }' "$cg/memory.stat"
  fi
  if [[ -r $cg/memory.events ]]; then
    awk -v scope="$subject" '$1 ~ /^(high|max|oom|oom_kill)$/ {
      printf "CAPACITY_MEMORY scope=%s event_%s=%s\n", scope, $1, $2
    }' "$cg/memory.events"
  fi
  if [[ -r $cg/memory.pressure ]]; then
    awk -v scope="$subject" '{printf "CAPACITY_MEMORY scope=%s pressure_%s %s %s %s\n", scope, $1, $2, $3, $4}' "$cg/memory.pressure"
  fi
}
checkpoint_capacity() {
  local scope=$1 bytes=$2 free_db=$3 mem=$4 headroom=$5 db_headroom=$6 free_tasks=$7
  local original_limit=$((32*1024*1024)) size_limit extra=0
  size_limit=$original_limit
  if [[ $scope == demo_local ]]; then
    # Allow one additional database-sized increment for the serial synthetic restore.
    # Reserve one extra byte at each memory boundary for every byte above the old cap.
    size_limit=$((2*original_limit))
    if ((bytes > original_limit)); then extra=$((bytes-original_limit)); fi
  fi
  printf 'CHECKPOINT_BUDGET db_limit=%s extra_reserve=%s db_headroom=%s free_tasks=%s\n' \
    "$size_limit" "$extra" "$db_headroom" "$free_tasks"
  (( bytes <= size_limit && free_db > 3*bytes+256*1024*1024 &&
     mem > 256*1024*1024+extra && headroom > 128*1024*1024+extra &&
     db_headroom > 64*1024*1024+extra && free_tasks >= 16 ))
}
check_capacity() {
  local bytes headroom group limit current mem free_db free_image dbpath
  bytes=$(sql taskservice -c "SELECT pg_database_size(current_database())")
  mem=$(( $(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) * 1024 ))
  group=$(systemctl show taskservice.slice -p ControlGroup --value)
  [[ $group == /taskservice.slice ]] || die 'CAPACITY_GATE: isolation unavailable'
  limit=$(cat "/sys/fs/cgroup$group/memory.max")
  current=$(cat "/sys/fs/cgroup$group/memory.current")
  [[ $limit =~ ^[0-9]+$ ]] || die 'CAPACITY_GATE: finite aggregate limit required'
  headroom=$((limit - current))
  dbpath=$(docker inspect "$(compose ps -q db)" --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Source}}{{end}}{{end}}')
  [[ -d $dbpath ]] || die 'CAPACITY_GATE: database volume unavailable'
  free_db=$(df -PB1 "$dbpath" | awk 'NR==2 {print $4}')
  free_image=$(df -PB1 "$(docker info --format '{{.DockerRootDir}}')" | awk 'NR==2 {print $4}')
  printf 'HOST_AVAILABLE_BYTES=%s SLICE_HEADROOM_BYTES=%s DB_BYTES=%s DB_DISK_AVAILABLE_BYTES=%s IMAGE_DISK_AVAILABLE_BYTES=%s\n' "$mem" "$headroom" "$bytes" "$free_db" "$free_image"
  if ((headroom <= 256*1024*1024)); then
    memory_breakdown slice "/sys/fs/cgroup$group" || true
    local service pid child
    for service in db scanner api worker; do
      pid=$(docker inspect -f '{{.State.Pid}}' "$(compose ps -q "$service")") || continue
      [[ $pid =~ ^[1-9][0-9]*$ && -r /proc/$pid/cgroup ]] || continue
      child=$(awk -F: '$1=="0" {print $3}' "/proc/$pid/cgroup") || continue
      [[ $child == "$group/"* ]] || continue
      memory_breakdown "$service" "/sys/fs/cgroup$child" || true
    done
  fi
  if [[ $backup_scope == demo_local && $phase != checkpoint ]]; then
    # Recover reclaimable cache only; never raise the hard cap or evict other services.
    local filecache
    filecache=$(awk '$1=="file" {print $2}' "/sys/fs/cgroup$group/memory.stat")
    if ((headroom <= 128*1024*1024 && filecache >= 192*1024*1024 && mem >= 393216*1024)); then
      timeout 12 bash -c 'printf "160M\n" > "$1/memory.reclaim"' -- "/sys/fs/cgroup$group" || true
      current=$(cat "/sys/fs/cgroup$group/memory.current")
      headroom=$((limit-current))
      mem=$(( $(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) * 1024 ))
      echo "DEMO_BACKUP_HEADROOM_BYTES=$headroom"
    fi
  fi
  if [[ $phase == checkpoint || $backup_scope == demo_local ]]; then
    # The small-database rehearsal uses one existing PostgreSQL backend. No migration container runs.
    # Bound the supported input, memory-intensive index builds, process capacity and current pressure.
    local cg="/sys/fs/cgroup$group" dbpid dbcg dbmax dbcurrent tasks task_limit
    dbpid=$(docker inspect -f '{{.State.Pid}}' "$(compose ps -q db)")
    dbcg=$(awk -F: '$1=="0" {print $3}' "/proc/$dbpid/cgroup")
    [[ $dbcg == "$group/"* ]] || die 'CHECKPOINT_GATE: database outside expected slice'
    dbmax=$(cat "/sys/fs/cgroup$dbcg/memory.max")
    dbcurrent=$(cat "/sys/fs/cgroup$dbcg/memory.current")
    tasks=$(cat "$cg/pids.current"); task_limit=$(cat "$cg/pids.max")
    [[ $dbmax =~ ^[0-9]+$ && $task_limit =~ ^[0-9]+$ ]] || die 'CHECKPOINT_GATE: limits unavailable'
    checkpoint_capacity "$backup_scope" "$bytes" "$free_db" "$mem" "$headroom" "$((dbmax-dbcurrent))" "$((task_limit-tasks))" ||
      die 'CHECKPOINT_GATE: small-database recovery budget unavailable'
    awk '$1=="full" {split($2,a,"="); ok=(a[2]+0 < 1)} END {exit !ok}' "$cg/memory.pressure" ||
      die 'CHECKPOINT_GATE: sustained memory pressure'
    return
  fi
  # The release also starts a 256 MiB migration container.
  release_capacity "$mem" "$headroom" "$free_db" "$bytes" ||
    die 'CAPACITY_GATE: insufficient current restore or migration headroom'
}
backup_and_restore() (
  set -euo pipefail
  local bytes free tmp scratch created=false started=$SECONDS restore_started
  bytes=$(sql taskservice -c "SELECT pg_database_size(current_database())")
  free=$(df -PB1 "$TASKSERVICE_BACKUP_DIR" | awk 'NR==2 {print $4}')
  ((free > bytes + 64 * 1024 * 1024)) || die 'BACKUP_GATE: recovery destination has insufficient free space'
  tmp=$(mktemp -d "$TASKSERVICE_BACKUP_DIR/taskservice-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")
  scratch="ts_restore_$(cat /proc/sys/kernel/random/uuid | tr -d -)"
  cleanup_restore() {
    if [[ $created == true ]]; then sql postgres -c "DROP DATABASE $scratch" >/dev/null; fi
  }
  trap cleanup_restore EXIT
  compose exec -T db pg_dump -U postgres -Fc -d taskservice | age -r "$TASKSERVICE_AGE_RECIPIENT" -o "$tmp/postgres.age"
  compose exec -T api tar -C /var/lib/taskservice/keys -cf - . | age -r "$TASKSERVICE_AGE_RECIPIENT" -o "$tmp/keys.age"
  (cd "$tmp" && sha256sum postgres.age keys.age > SHA256SUMS && sha256sum -c SHA256SUMS)
  # Verify an actual keyring is recoverable, without printing key material or extracting it.
  age -d -i "$TASKSERVICE_RECOVERY_IDENTITY" "$tmp/keys.age" | tar -tf - |
    awk '/(^|\/)key-[^/]+\.xml$/ {found=1} END {exit !found}'
  sql postgres -c "CREATE DATABASE $scratch TEMPLATE template0" >/dev/null
  created=true
  restore_started=$SECONDS
  age -d -i "$TASKSERVICE_RECOVERY_IDENTITY" "$tmp/postgres.age" |
    compose exec -T -e 'PGOPTIONS=-c maintenance_work_mem=16MB -c work_mem=2MB -c max_parallel_maintenance_workers=0 -c statement_timeout=180000 -c lock_timeout=10000' db pg_restore -U postgres --exit-on-error --single-transaction --dbname="$scratch"
  sql "$scratch" <<'SQL'
DO $$
DECLARE relation regclass;
BEGIN
 IF NOT EXISTS (SELECT FROM ts.tenants) OR NOT EXISTS (SELECT FROM public."__EFMigrationsHistory") THEN
   RAISE EXCEPTION 'Restored schema or company records are missing';
 END IF;
 FOR relation IN SELECT unnest(ARRAY[
   'ts.requests'::regclass, 'ts.outbox'::regclass,
   to_regclass('ts.inspection_publications'), to_regclass('ts.push_subscriptions'),
   to_regclass('ts.company_logos'), to_regclass('ts.working_availability'),
   to_regclass('ts.tenant_domain_claims'), to_regclass('ts.integration_mappings'), to_regclass('ts.privacy_cases')
 ]) LOOP
   CONTINUE WHEN relation IS NULL;
   IF (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=relation) IS NOT TRUE THEN
     RAISE EXCEPTION 'Restored tenant isolation missing on %', relation;
   END IF;
 END LOOP;
END $$;
DO $$
DECLARE sample record;
DECLARE sampled bigint;
DECLARE mismatched bigint;
DECLARE total bigint := 0;
BEGIN
 FOR sample IN SELECT * FROM (VALUES
   ('service reports', 'ts.report_files', '
     SELECT checksum, content FROM ts.report_files ORDER BY tenant_id, request_id, version LIMIT 8'),
   ('invoice originals', 'ts.invoice_files', '
     SELECT v.checksum, f.content FROM ts.invoice_files f
     JOIN ts.invoice_versions v USING (tenant_id, invoice_id, version)
     ORDER BY f.tenant_id, f.invoice_id, f.version LIMIT 8'),
   ('request photos', 'ts.request_photo_files', '
     SELECT p.checksum, f.content FROM ts.request_photo_files f
     JOIN ts.request_photos p USING (tenant_id, request_id, id)
     ORDER BY f.tenant_id, f.request_id, f.id LIMIT 8'),
   ('inspection protocols', 'ts.inspection_protocol_files', '
     SELECT checksum, content FROM ts.inspection_protocol_files ORDER BY tenant_id, request_id, revision LIMIT 8'),
   ('customer inspection files', 'ts.inspection_customer_files', '
     SELECT checksum, content FROM ts.inspection_customer_files ORDER BY tenant_id, request_id, revision LIMIT 8')
 ) AS sources(kind, relation, query) LOOP
   CONTINUE WHEN to_regclass(sample.relation) IS NULL;
   EXECUTE 'SELECT count(*), count(*) FILTER (WHERE checksum IS DISTINCT FROM sha256(content)) FROM (' || sample.query || ') sample'
     INTO sampled, mismatched;
   IF mismatched <> 0 THEN RAISE EXCEPTION 'Restored private file checksum mismatch for %', sample.kind; END IF;
   total := total + sampled;
 END LOOP;
 RAISE NOTICE 'PRIVATE_FILE_RESTORE_SAMPLES=%', total;
END $$;
SET ROLE taskservice_api;
DO $$
DECLARE relation regclass;
DECLARE exposed boolean;
BEGIN
 FOR relation IN SELECT unnest(ARRAY[
   'ts.requests'::regclass, to_regclass('ts.inspection_publications'),
   to_regclass('ts.push_subscriptions'), to_regclass('ts.company_logos'), to_regclass('ts.working_availability'),
   to_regclass('ts.integration_mappings'), to_regclass('ts.privacy_cases')
 ]) LOOP
   CONTINUE WHEN relation IS NULL;
   EXECUTE format('SELECT EXISTS (SELECT FROM %s)', relation) INTO exposed;
   IF exposed THEN RAISE EXCEPTION 'Unscoped restored data exposed on %', relation; END IF;
 END LOOP;
 IF to_regclass('ts.tenant_domain_claims') IS NOT NULL THEN
   IF EXISTS (SELECT hostname FROM ts.tenant_domain_claims) THEN
     RAISE EXCEPTION 'Unscoped restored domain claims exposed';
   END IF;
 END IF;
 IF to_regclass('ts.integration_mappings') IS NOT NULL AND to_regclass('ts.privacy_cases') IS NOT NULL THEN
   RAISE NOTICE 'RESTORED_INTEGRATION_AND_PRIVACY_ISOLATION=verified';
 END IF;
END $$;
RESET ROLE;
SET ROLE taskservice_worker;
DO $$
BEGIN
 IF EXISTS (SELECT FROM ts.outbox) THEN RAISE EXCEPTION 'Unscoped restored worker outbox exposed'; END IF;
END $$;
SQL
  local archive_bytes elapsed restore_elapsed
  archive_bytes=$(stat -c '%s' "$tmp/postgres.age")
  elapsed=$((SECONDS-started))
  restore_elapsed=$((SECONDS-restore_started))
  printf '{"storage":"%s","databaseBytes":%d,"encryptedDumpBytes":%d,"restoreSeconds":%d,"checkpointSeconds":%d}\n' \
    "$checkpoint_storage" "$bytes" "$archive_bytes" "$restore_elapsed" "$elapsed" > "$tmp/restore-evidence.json"
  date -u +%FT%TZ > "$tmp/RESTORE_VERIFIED"
  echo "BACKUP_RESTORE=verified ARCHIVE=$(basename "$tmp") RESTORE_SECONDS=$restore_elapsed CHECKPOINT_SECONDS=$elapsed"
)
capture_previous() {
  local cid
  cid=$(compose ps -q api)
  [[ -n $cid ]] || die 'API container missing'
  [[ $(docker inspect -f '{{.State.Running}}' "$cid") == true ]] || die 'API is down'
}
wait_ready() {
  for _ in {1..25}; do
    if ready && [[ $(docker inspect -f '{{.State.Running}}' "$(compose ps -q worker)") == true ]]; then return 0; fi
    sleep 3
  done
  return 1
}
rollback() {
  test -s "$release_dir/dotenv" && test -s "$release_dir/previous-images.yaml" || return 1
  grep -Fxq "TASKSERVICE_IMAGE=taskservice:v3-$revision" .env || return 1
  install -m 0600 "$release_dir/dotenv" .env.rollback || return 1
  mv -fT .env.rollback .env || return 1
  docker compose -p taskservice -f compose.yaml -f compose-lowmem.experimental.yaml -f "$release_dir/previous-images.yaml" up -d --no-deps api worker || return 1
  wait_ready || return 1
  echo 'ROLLBACK=previous application images restored and verified'
}
case "$phase" in
  checkpoint|preflight|rehearse|release|rollback) ;;
  *) die 'Unknown release operation';;
esac
if [[ $phase == release || $phase == rollback ]]; then
  [[ $revision =~ ^[a-f0-9]{40}$ ]] || die 'Invalid revision'
  release_dir="/opt/taskservice/releases/$revision"
fi
if [[ $backup_scope == demo_local && $phase == checkpoint ]]; then die 'Use the existing checkpoint operation'; fi
if [[ $phase == rollback ]]; then rollback; exit; fi
if [[ $phase == checkpoint ]]; then
  compose config -q
  dbid=$(compose ps -q db)
  [[ $(docker inspect -f '{{.State.Health.Status}}' "$dbid") == healthy ]]
  timeout 8 docker exec "$dbid" pg_isready -t 3 -U postgres -d taskservice >/dev/null
  # Report only known readiness categories, never raw application log records or configuration.
  apiid=$(compose ps -q api)
  curl --max-time 8 -s -o /dev/null -w 'PUBLIC_READY_HTTP=%{http_code}\n' https://taskservice.smarbiz.sbs/health/ready || true
  docker logs --since 30m --tail 500 "$apiid" 2>&1 |
    sed -nE 's/.*TaskService readiness blocked at (configuration|tenant|identity|scanner|scanner-signatures) \(([A-Za-z0-9]+)\).*/API_READINESS=\1 REASON=\2/p' | tail -1
  for mode in configured canonical; do
    if [[ $mode == configured ]]; then
      timeout 10 docker exec "$apiid" sh -c 'curl --max-time 6 -so /dev/null -w "API_CONFIGURED_HOST_READY=%{http_code}\n" -H "Host: $TASKSERVICE_HEALTH_HOST" http://127.0.0.1:8080/health/ready' || true
    else
      timeout 10 docker exec "$apiid" curl --max-time 6 -so /dev/null -w 'API_CANONICAL_HOST_READY=%{http_code}\n' -H 'Host: taskservice.smarbiz.sbs' http://127.0.0.1:8080/health/ready || true
    fi
  done
  check_capacity
  export PATH="/run/taskservice-recovery-tools:$PATH"
  if (load_backup_config) >/dev/null 2>&1; then
    load_backup_config
    echo 'CHECKPOINT_STORAGE=off_host'
  else
    command -v age >/dev/null && command -v age-keygen >/dev/null || die 'CHECKPOINT_GATE: age unavailable'
    root=/var/backups/taskservice
    install -d -m 0700 "$root" /etc/taskservice/recovery
    identity=/etc/taskservice/recovery/host-checkpoint.agekey
    if [[ ! -e $identity ]]; then
      keytmp=$(mktemp -d /etc/taskservice/recovery/.new-XXXXXXXX)
      age-keygen -o "$keytmp/key" >/dev/null 2>&1
      install -m 0400 "$keytmp/key" "$identity"
      rm -f "$keytmp/key"; rmdir "$keytmp"
    fi
    [[ -f $identity && ! -L $identity && $(stat -c '%u:%a' "$identity") == 0:400 ]]
    TASKSERVICE_BACKUP_DIR=$root
    TASKSERVICE_RECOVERY_IDENTITY=$identity
    TASKSERVICE_AGE_RECIPIENT=$(age-keygen -y "$identity")
    checkpoint_storage=host_local
    echo 'CHECKPOINT_STORAGE=host_local'
  fi
  backup_and_restore
  exit
fi
if [[ $backup_scope == demo_local ]]; then require_demo; fi
service_health
check_capacity
capture_previous
ready || die 'READINESS_GATE: TaskService or Publisher baseline health failed'
load_release_backup_config
echo 'PREFLIGHT=passed'
if [[ $phase == preflight ]]; then exit; fi
backup_and_restore
if [[ $phase == rehearse ]]; then exit; fi
target="taskservice:v3-$revision"
[[ $(docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$target") == "$revision" ]] || die 'Release image mismatch'
install -d -m 0700 "$release_dir"
# Preserve the original rollback point across retries of the same revision.
if ! grep -Fxq "TASKSERVICE_IMAGE=$target" .env; then
  install -m 0600 .env "$release_dir/dotenv"
  # The pilot can have different API and worker revisions. Retain both exact images.
  {
    echo 'services:'
    for svc in api worker; do
      previous=$(docker inspect -f '{{.Image}}' "$(compose ps -q "$svc")")
      [[ $previous =~ ^sha256:[a-f0-9]{64}$ ]] || die 'Previous image identity unavailable'
      docker tag "$previous" "taskservice:rollback-$revision-$svc"
      printf '  %s:\n    image: taskservice:rollback-%s-%s\n' "$svc" "$revision" "$svc"
    done
  } > "$release_dir/previous-images.yaml"
fi
test -s "$release_dir/dotenv"
test -s "$release_dir/previous-images.yaml"
maintenance=0
restore_demo_apps() {
  local rc=$?
  trap - EXIT
  if (( maintenance )); then
    echo 'DEMO_MAINTENANCE=restoring_previous_apps'
    if grep -Fxq "TASKSERVICE_IMAGE=$target" .env; then
      rollback || echo 'DEMO_ROLLBACK=failed'
    else
      docker compose -p taskservice -f compose.yaml -f compose-lowmem.experimental.yaml -f "$release_dir/previous-images.yaml" up -d --no-deps api worker &&
        wait_ready && echo 'DEMO_ROLLBACK=previous_apps_verified' || echo 'DEMO_ROLLBACK=failed'
    fi
  fi
  exit "$rc"
}
if [[ $backup_scope == demo_local ]]; then
  # Backup and isolated restore already succeeded. Stop only demo application containers,
  # preserving the DB and current scanner; reclaim their budget before starting the migrator.
  maintenance=1
  trap restore_demo_apps EXIT
  trap 'exit 143' TERM HUP INT
  compose stop -t 20 api worker
  for svc in api worker; do
    cid=$(compose ps -a -q "$svc")
    [[ -n $cid && $(docker inspect -f '{{.State.Running}}' "$cid") == false ]]
  done
  cg=/sys/fs/cgroup/taskservice.slice
  limit=$(cat "$cg/memory.max")
  current=$(cat "$cg/memory.current")
  if ((limit-current <= 256*1024*1024)); then
    timeout 12 bash -c 'printf "128M\n" > "$1/memory.reclaim"' -- "$cg" || true
    current=$(cat "$cg/memory.current")
  fi
  mem=$(( $(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) * 1024 ))
  ((limit-current > 256*1024*1024 && mem > 384*1024*1024)) || die 'DEMO_MIGRATION_GATE: insufficient measured headroom'
  awk '$1=="full" {split($2,a,"="); ok=(a[2]+0 < 2)} END{exit !ok}' "$cg/memory.pressure" || die 'DEMO_MIGRATION_GATE: memory pressure'
  echo "DEMO_MIGRATION_HEADROOM_BYTES=$((limit-current))"
fi
TASKSERVICE_IMAGE="$target" compose run --rm -T --no-deps migrate
# Migration precedes activation. Both images must match the schema.
python3 - "$target" <<'PY'
from pathlib import Path
import os, re, sys
path = Path('.env')
data = path.read_bytes()
data, count = re.subn(rb'^TASKSERVICE_IMAGE=[^\r\n]+', b'TASKSERVICE_IMAGE=' + sys.argv[1].encode('ascii'), data, flags=re.M)
if count != 1:
    raise SystemExit('Expected exactly one application image setting')
out = Path('.env.release')
out.write_bytes(data)
os.chmod(out, 0o600)
out.replace(path)
PY
if ! compose up -d --no-deps api worker || ! wait_ready; then
  if [[ $backup_scope != demo_local ]]; then rollback; fi
  die 'New release failed its health checks'
fi
for svc in api worker; do
  [[ $(docker inspect -f '{{.Image}}' "$(compose ps -q "$svc")") == "$(docker image inspect -f '{{.Id}}' "$target")" ]] || {
    if [[ $backup_scope != demo_local ]]; then rollback; fi
    die 'Running image mismatch'
  }
done
maintenance=0
trap - EXIT TERM HUP INT
echo "RELEASE_REVISION=$revision"
