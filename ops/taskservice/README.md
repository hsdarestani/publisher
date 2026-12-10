# TaskService release operations

A merge of the Publisher workflow runs the read-only application and capacity checks. Manual runs on Publisher main offer a backup rehearsal and a release. The release resolves its source from the chosen merged TaskService PR, checks its tree against the current integration branch, and requires successful CI for that exact head. Builds run on GitHub.

The supported off-host recovery adapter uses a mounted network filesystem. Configure the actual approved destination and recovery identity on the host in root-owned `/etc/taskservice/release.env` (0400 or 0600). The four settings are `TASKSERVICE_BACKUP_MOUNT`, `TASKSERVICE_BACKUP_DIR`, `TASKSERVICE_AGE_RECIPIENT`, and `TASKSERVICE_RECOVERY_IDENTITY`. The last setting is the path to a securely provisioned age identity accessible during the rehearsal. Keep an independent recovery copy outside Publisher. The adapter checks the live mount to prevent accidental fallback to local disk.

A rehearsal streams an encrypted PostgreSQL dump and Data Protection key archive to that destination, decrypts and checks the key archive, restores into a uniquely named disposable database, checks the migration history and runtime row-level permissions, and removes the rehearsal database. A successful backup directory records checksums, a `RESTORE_VERIFIED` timestamp and `restore-evidence.json` with elapsed time and aggregate byte counts. The restore checks enforce tenant scoping for customer requests, inspection publications, Web Push subscriptions and company logo versions when present, as well as the worker outbox and tenant domain claims when present. The rehearsal recomputes SHA-256 for up to eight restored files per storage type for reports, invoices, photos and both inspection document types. A mismatch fails rehearsal. A zero sample count means no matching files were present in that snapshot. In a disaster, recover the database to a separate target with matching DB roles and restore the key archive to an isolated Data Protection volume under the existing application UID. Validate protected records, tenant access and quarantined files before redirecting traffic.

Release takes its own fresh backup and repeats the rehearsal before running the supplied EF migration. Existing host-specific Compose and secret files supply configuration. The API and worker receive the same image. The readiness check covers TaskService and the co-hosted Publisher. A real public browser opens the customer portal and verifies anonymous access restrictions. An application failure restores the previous image configuration. Schema and data remain in place for a forward fix. Only ship migrations whose running predecessor tolerates the expanded schema. A destructive schema change needs its own cutover and reconciliation procedure.

The recovery checkpoint can operate while the API readiness gate is closed. It requires a healthy database, the mounted application keyring and sufficient measured headroom. It prefers the configured recovery destination. If that destination is unavailable it creates an encrypted host-local checkpoint under /var/backups/taskservice and a root-only identity under /etc/taskservice/recovery. It decrypts and restores to a separate disposable database before marking the archive. A host-local checkpoint protects against logical data loss while the host is available. Independent storage and key custody remain the default production requirement. The checkpoint never migrates or activates an image.

A manual `demo_local` release or rehearsal is available only when the operator explicitly confirms that the deployment contains exclusively synthetic test data and accepts the host-loss risk. The host verifies native demo mode, held mail, the anonymous public demo session, and the existing root-only local recovery identity. It requires a fresh encrypted dump, verified isolated restore, normal resource and scanner readiness gates, and normal rollback. Automatic preflights and normal releases retain the off-host policy. Do not select this scope for deployments with actual customer data.

## TaskService slice allocation

The production-environment capacity adjustment trials `MemoryHigh=1856 MiB` and `MemoryMax=2048 MiB` through the existing Publisher SSH workflow. Container caps and existing swap settings are retained for measurement. The TaskService API readiness probe checks the scanner and configured signature-age policy. The operation also checks ClamAV PING, PostgreSQL, the worker, Publisher, Reimflow, additional public routes and baseline running containers. Six samples report host and slice memory and I/O pressure, available memory, swap and OOM counters before the settings are persisted. Run the existing release preflight and isolated restore for release-specific headroom evidence.

The root-only directory printed as `BASELINE_RECORD` contains the preceding effective unit configuration, both saved property drop-ins, container status and capacity snapshots. A failed trial restores the previous settings if usage permits a safe return to the former hard cap. If the run reports deferred live rollback, use the existing `/run/lock/taskservice-release.lock` and record that run's `memory.high` and `memory.max` before touching the files. Wait until slice usage is below the former cap with at least 32 MiB to spare. Restore the two recorded persistent and runtime drop-ins to `/etc/systemd/system.control/taskservice.slice.d/` and `/run/systemd/system.control/taskservice.slice.d/` respectively, removing only the corresponding drop-ins that were absent in the record. Apply the previous effective values with `systemctl set-property --runtime taskservice.slice MemoryHigh=<old-bytes> MemoryMax=<old-bytes>` before restoring the saved runtime files. Reload systemd and verify both effective cgroup files and application health. A reboot is unnecessary for the trial or its rollback.

## Commercial presentation

The demo cutover workflow also accepts a release request committed to
`ops/taskservice/commercial-release.json` on Publisher main. The file pins the
merged TaskService pull request, the exact green PR head and the explicit
`synthetic_presenter` selection. The protected environment applies the same
source, capacity, backup, restore, revision and smoke gates as the manual cutover.
It then binds the existing two dedicated synthetic tenants and opens all six
demo roles in Chromium using a private test session. Presenter access uses a
personal platform MFA sign-in and the browser launcher.

If the live rehearsal prospect has been converted, run the protected hosted ERP
acceptance with the current exact deployed presenter revision. It retains the
completed case and creates a new review case under a new synthetic account.
The fixture refresh reconciles the designated scopes only. It leaves other
tenants and historical requests intact.
