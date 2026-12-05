#!/usr/bin/env bash
# Read-only snapshot. No container lifecycle, cache reclaim or configuration changes.
set -euo pipefail

scope_metrics() {
  local scope=$1 path=$2 metric
  for metric in memory.current memory.peak memory.high memory.max memory.swap.current memory.swap.max pids.current pids.max; do
    if [[ -r $path/$metric ]]; then
      printf 'CAPACITY scope=%s %s=%s\n' "$scope" "$metric" "$(cat "$path/$metric")"
    fi
  done
  for metric in memory.stat memory.events; do
    if [[ -r $path/$metric ]]; then
      awk -v scope="$scope" -v metric="$metric" '$1 ~ /^(anon|file|shmem|inactive_file|kernel|high|max|oom|oom_kill)$/ {printf "CAPACITY scope=%s %s.%s=%s\n",scope,metric,$1,$2}' "$path/$metric"
    fi
  done
  for metric in memory.pressure io.pressure io.stat; do
    if [[ -r $path/$metric ]]; then
      awk -v scope="$scope" -v metric="$metric" '{printf "CAPACITY scope=%s %s %s\n",scope,metric,$0}' "$path/$metric"
    fi
  done
}

application_revision() {
  local id=$1 image revision
  image=$(timeout 8 docker inspect -f '{{.Image}}' "$id")
  [[ $image =~ ^sha256:[a-f0-9]{64}$ ]] || return 1
  revision=$(timeout 8 docker image inspect -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
  [[ $revision =~ ^[a-f0-9]{40}$ ]] || return 1
  printf '%s' "$revision"
}

observe() {
  local group=/taskservice.slice root=/sys/fs/cgroup svc id pid child revision api_revision='' worker_revision=''
  [[ $(systemctl show taskservice.slice -p ControlGroup --value) == "$group" ]]
  awk '/^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ {printf "HOST %s %s KiB\n",$1,$2}' /proc/meminfo
  for svc in memory io; do
    [[ ! -r /proc/pressure/$svc ]] || awk -v metric="$svc" '{print "HOST pressure_" metric, $0}' "/proc/pressure/$svc"
  done
  scope_metrics slice "$root$group"
  for svc in db api worker scanner; do
    id=$(timeout 8 docker ps -q --filter label=com.docker.compose.project=taskservice --filter "label=com.docker.compose.service=$svc")
    [[ $id =~ ^[a-f0-9]{12,64}$ ]]
    pid=$(timeout 8 docker inspect -f '{{.State.Pid}}' "$id")
    [[ $pid =~ ^[1-9][0-9]*$ ]]
    child=$(awk -F: '$1=="0" {print $3}' "/proc/$pid/cgroup")
    [[ $child == "$group/"* ]]
    scope_metrics "$svc" "$root$child"
    timeout 8 docker inspect -f "SERVICE=$svc HEALTH={{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}} RESTARTS={{.RestartCount}} OOM_KILLED={{.State.OOMKilled}}" "$id"
    if [[ $svc == api || $svc == worker ]]; then
      revision=$(application_revision "$id")
      printf 'APPLICATION_REVISION service=%s revision=%s\n' "$svc" "$revision"
      if [[ $svc == api ]]; then api_revision=$revision; else worker_revision=$revision; fi
    fi
  done
  [[ -n $api_revision && $api_revision == "$worker_revision" ]]

  local db_id db_path image_path
  db_id=$(timeout 8 docker ps -q --filter label=com.docker.compose.project=taskservice --filter label=com.docker.compose.service=db)
  [[ $db_id =~ ^[a-f0-9]{12,64}$ ]]
  db_path=$(timeout 8 docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Source}}{{end}}{{end}}' "$db_id")
  image_path=$(timeout 8 docker info --format '{{.DockerRootDir}}')
  printf 'DISK database_available_bytes=%s image_available_bytes=%s\n' "$(df -PB1 "$db_path" | awk 'NR==2 {print $4}')" "$(df -PB1 "$image_path" | awk 'NR==2 {print $4}')"
  # Never read individual customer records. Count only known isolated acceptance fixtures.
  timeout 12 docker exec -i -e 'PGOPTIONS=-c statement_timeout=5000 -c default_transaction_read_only=on' "$db_id" psql -X -qAt -v ON_ERROR_STOP=1 -U postgres -d taskservice <<'SQL'
SELECT 'DATABASE size_bytes=' || pg_database_size(current_database());
SELECT 'DATABASE latest_migration=' || max("MigrationId") FROM public."__EFMigrationsHistory";
SELECT 'FIXTURES qa_inspection_total=' || count(*) || ' active=' || count(*) FILTER (WHERE active)
FROM ts.tenants WHERE slug ~ '^qa-inspection-[a-f0-9]{10}$';
SELECT 'FIXTURES qa_inspection_requests=' || count(*) FROM ts.requests r
JOIN ts.tenants t ON t.id = r.tenant_id WHERE t.slug ~ '^qa-inspection-[a-f0-9]{10}$';
SQL
  echo 'OBSERVATION=complete'
}

if [[ ${BASH_SOURCE[0]:-$0} == "$0" ]]; then observe; fi
