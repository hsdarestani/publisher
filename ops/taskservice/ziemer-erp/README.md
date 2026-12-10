# TaskService synthetic ERP release staging

Run **TaskService ZIEMER synthetic ERP staging** on Publisher main with
`confirm_synthetic=true`, then approve its existing `production` job. This
workflow uses the same pinned SSH host and release lock as cutover. It does
not restart containers, run migrations, modify proxy routing, or send mail.

For the permissions recovery, also set `repair_permissions=true`. The
run logs the paths, numeric owners, groups and modes before any repair.
Under the release lock, the opt-in can change the known legacy archive
owner of `/opt/taskservice` to root while keeping its group and mode. It
can also remove excess read bits from regular root-owned Compose API and
worker environment files that the running services do not bind-mount.
Other ownership, link or write-permission problems fail the same protection
gates and are reported by path. The Relay and held-mail probes report
their results separately in the same run.

## Approved Relay prerequisite

To provision a missing Relay, set `confirm_synthetic=true`,
`provision_relay=true` and `repair_permissions=false`. Approve the existing
`production` job. Publisher uses `CLOUDFLARE_ACCOUNT_ID` and an account-scoped
Workers Scripts Write token from `CLOUDFLARE_WORKERS_API_TOKEN` or the existing
`CLOUDFLARE_API_TOKEN` if it already has that permission. The account must have
an active `workers.dev` subdomain. Store deployment credentials in GitHub
Actions secrets. The job uses neither the Workers AI token nor a management
credential from TaskService.

The host generates the installation, tenant and document UUIDs and the
canary signing key under the release lock. The protected runner relays this
fixture via a Cloudflare secret binding to the dedicated
`taskservice-ziemer-synthetic-relay` Worker. The code reuses the pinned
[TaskService connector][simulator] and [synthetic Relay contract][relay].
It serves one synthetic invoice for customer `ZIEMER-CANARY` and primary
contact `ziemer-canary`. Only the Worker, on its existing account
`workers.dev` subdomain, receives traffic. DNS records, application
containers and shared proxy settings are untouched.

The workflow verifies public DNS from the API container, standard TLS,
anonymous rejection, signed metadata, the exact invoice UUID and PDF
availability. It also checks fixed response lengths without compression
or chunking. After the preflight succeeds, Publisher installs the verified
configuration as root-owned `/etc/taskservice/ziemer-relay.json` with mode
`0600`. Run with `provision_relay=false` to verify an already approved Relay.
The pre-deployment canary is distinct from the eventual hosted ERP tenant.

## Host configuration staged before cutover

The protected job checks the exact running API and worker labels, native
synthetic mode, disabled outbound mail in both services, public readiness,
co-host readiness, memory headroom, and resolved Compose settings.
It installs the private mailbox adapter and verifies a local protect/unprotect
round trip with the live read-only keyring in the existing TaskService slice.
Keys and plaintext stay on the host. The helper is built off-host and its
build artifact contains executable code only.

The job creates or retains separate access-token signing and management
credentials in root-only `/etc/taskservice/ziemer-erp/identity.json`.
Only the management digest enters the API environment, under the
`ziemer-synthetic` scope. The next Compose application start loads the
managed settings. A failed Compose proof restores the previous API
environment. The managed block intentionally enables the synthetic issuer,
native customer links, and the approved Relay origin without enabling document
delivery or self-registration for any tenant.

After the log reports `ERP_PREDEPLOY_CONFIGURATION=verified`, run
**TaskService synthetic demo cutover** on Publisher main with
`source_pr=68` and `tested_sha=b1dccde24fe1a2e42937167e1717fa6000e8f002`.
The cutover retains its own guarded checkpoint, isolated restore, migration,
service and co-host verification.

## Application-dependent work after cutover

Once both running image labels have been verified, create or recover one
company with external reference `synthetic-ziemer-erp-edition`, using the
scoped management credential. Register the synthetic connector installation
and retain its private P-256 key and state on the host. Provision its ERP
tenant using the existing connector. If enrollment partially succeeds,
reconcile the resulting records before retrying.

In the private fixture process, use the mailbox adapter with the exact ERP
company and tenant identifiers, a per-run random bearer, and an allowlist of
`ziemer-erp-*@taskservice-demo.invalid` recipients. The listener binds to an
ephemeral loopback port and reads only recent held mail from the mapped
synthetic tenant. Stop the listener at exit. Keep recipient credentials, link
fragments, Relay binding secret and connector state out of Actions logs and
artifacts.

Bind that installation and tenant to the approved simulator with a dedicated
secret. Enable document Relay and self-registration only for the synthetic
company. Then enable the required portal visibility policies with the company
administrator. Run the consolidated hosted journey and verify the Standalone
portal independently. The [release acceptance notes][acceptance] describe
the expected flows. The disposable loopback-only browser suite remains the
local validation entry point.

[simulator]: https://github.com/hsdarestani/taskservice/blob/b1dccde24fe1a2e42937167e1717fa6000e8f002/v2/samples/ErpConnector/relay.mjs
[relay]: https://github.com/hsdarestani/taskservice/blob/b1dccde24fe1a2e42937167e1717fa6000e8f002/v2/docs/erp-relay-v1.yaml
[acceptance]: https://github.com/hsdarestani/taskservice/blob/b1dccde24fe1a2e42937167e1717fa6000e8f002/v2/docs/erp-release-acceptance.md
