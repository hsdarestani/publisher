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

ssh_and_kernel_observation() {
  local sshd_status effective sockets key_file expected_key user_home daemon_ports cutoff
  local records window unit key_count key_match rules tool client_address
  expected_key='SHA256:jedFgkWoxHJNfRVQ2cAWEuS5ibqjDSWcgZb9/TXFU74'
  printf 'HOST captured_at=%s boot_started_at=%s\n' "$(date -u +%FT%TZ)"     "$(date -u -d "@$(awk '$1=="btime" {print $2}' /proc/stat)" +%FT%TZ)"
  cutoff=$(date -u -d '24 hours ago' +%FT%TZ)
  if command -v journalctl >/dev/null; then
    for window in boot last_24_hours retained; do
      local -a span=()
      case $window in boot) span=(-b);; last_24_hours) span=(--since "$cutoff");; esac
      if records=$(timeout 8 journalctl "${span[@]}" --no-pager -o cat _TRANSPORT=kernel 2>/dev/null); then
        awk -v window="$window" '
          /Out of memory: Killed process/ { host++ }
          /Memory cgroup out of memory: Killed process/ { group++ }
          /Memory cgroup out of memory: Killed process/ && /taskservice[.]slice/ { taskservice++ }
          END { printf "OOM window=%s kernel_kills=%d cgroup_kills=%d taskservice_mentions=%d\n", window, host, group, taskservice }
        ' <<< "$records"
      else
        printf 'OOM window=%s journal=unavailable\n' "$window"
      fi
    done
  fi
  for unit in ssh.service sshd.service ssh.socket fail2ban.service ufw.service nftables.service; do
    printf 'UNIT name=%s state=%s\n' "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
  done

  client_address=$(awk '{print $1}' <<< "${SSH_CONNECTION:-}")
  [[ $client_address =~ ^[0-9a-fA-F.:]+$ ]] || client_address=127.0.0.1
  sshd_status=$(command -v sshd || true)
  if [[ -n $sshd_status ]] && effective=$(timeout 6 "$sshd_status" -T       -C "user=root,host=$client_address,addr=$client_address" 2>/dev/null); then
    daemon_ports=$(awk '$1=="port"{print $2}' <<< "$effective" | paste -sd ',' -)
    printf 'SSH effective_port_publisher_session=%s\n' "$daemon_ports"
    awk '$1=="permitrootlogin" || $1=="pubkeyauthentication" || $1=="passwordauthentication" ||       $1=="authenticationmethods" {print "SSH effective_publisher_root " $0}' <<< "$effective"
    awk '$1=="allowusers" || $1=="denyusers" || $1=="allowgroups" || $1=="denygroups" {
      printf "SSH restriction=%s entries=%d\n", $1, NF-1
    } $1=="authorizedkeyscommand" {printf "SSH authorized_keys_command=%s\n", ($2=="none" ? "none" : "configured")}' <<< "$effective"
    if command -v ss >/dev/null && sockets=$(timeout 6 ss -H -ltnp 2>/dev/null); then
      awk -v ports="$daemon_ports" 'BEGIN {split(ports, list, ","); for (n in list) visible[list[n]]=1}
        { port=$4; sub(/^.*:/, "", port); address=$4; sub(/:[^:]+$/, "", address)
          if (visible[port] || /sshd/) {
            binding=(address=="0.0.0.0" || address=="*" || address=="[::]") ? "wildcard" :
              ((address ~ /^127[.]/ || address=="[::1]") ? "loopback" : "specific")
            printf "SSH listener_port=%s binding=%s\n", port, binding
          }
        }' <<< "$sockets"
    fi
    user_home=$(getent passwd root | cut -d: -f6)
    key_count=0
    key_match=false
    while IFS= read -r key_file; do
      [[ -n $key_file && $key_file != none ]] || continue
      key_file=${key_file//%h/$user_home}
      key_file=${key_file//%u/root}
      key_file=${key_file//%U/0}
      [[ $key_file = /* ]] || key_file="$user_home/$key_file"
      [[ -f $key_file && -r $key_file ]] || continue
      ((key_count+=1))
      if ssh-keygen -E sha256 -lf "$key_file" 2>/dev/null | awk -v key="$expected_key" '$2==key {found=1} END{exit !found}'; then
        key_match=true
      fi
    done < <(awk '$1=="authorizedkeysfile"{for(i=2;i<=NF;i++)print $i}' <<< "$effective")
    printf 'SSH checked_root_key_files=%s requested_fingerprint_found=%s\n' "$key_count" "$key_match"
  else
    printf 'SSH effective_settings=unavailable\n'
  fi

  if command -v ufw >/dev/null && rules=$(timeout 6 ufw status 2>/dev/null); then
    awk 'NR==1 {print "FIREWALL ufw " $0}
      /(^|[[:space:]])(22(\/tcp)?|OpenSSH)([[:space:]]|$)/ {ssh++}
      END {printf "FIREWALL ufw port_22_or_openssh_rules=%d\n", ssh}' <<< "$rules"
  fi
  if command -v nft >/dev/null && rules=$(timeout 6 nft list ruleset 2>/dev/null); then
    awk '/hook input/ {chains++; if (/policy drop/) drop++ }
      /tcp dport/ {tcp++}
      /tcp dport.*(^|[^0-9])22([^0-9]|$)/ {port22++; if (/[[:space:]]saddr[[:space:]]/) sources++}
      END {printf "FIREWALL nft input_chains=%d drop_policy=%d tcp_port_rules=%d explicit_port_22=%d with_source_match=%d\n", chains,drop,tcp,port22,sources}' <<< "$rules"
  fi
  for tool in iptables ip6tables; do
    if command -v "$tool" >/dev/null && rules=$(timeout 6 "$tool" -w 2 -S 2>/dev/null); then
      awk -v tool="$tool" '$1=="-P" && $2=="INPUT" {print "FIREWALL " tool " input_policy=" $3}
        /--dport[s]? 22([[:space:],:]|$)/ {port22++; if (/ -s /) sources++}
        END {printf "FIREWALL %s explicit_port_22=%d with_source_match=%d\n", tool,port22,sources}' <<< "$rules"
    fi
  done
  if command -v fail2ban-client >/dev/null && records=$(timeout 6 fail2ban-client status sshd 2>/dev/null); then
    awk '/Currently (failed|banned):|Total (failed|banned):/ {sub(/^[^A-Za-z]+/, ""); print "FAIL2BAN sshd " $0}' <<< "$records"
  else
    printf 'FAIL2BAN sshd_jail=unavailable\n'
  fi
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
  if [[ -d /run/systemd/system ]]; then ssh_and_kernel_observation; fi
  echo 'OBSERVATION=complete'
}

if [[ ${BASH_SOURCE[0]:-$0} == "$0" ]]; then observe; fi
