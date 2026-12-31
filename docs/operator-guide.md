# Operator guide

This guide summarizes day-to-day use of Tikpilot². For installation, network
exposure, backups of the panel, and environment settings, see
[Deployment and configuration](deployment.md).

## Devices and access

Import a fleet from **Devices → Import CSV**. The delimiter may be a comma or
semicolon; recognized columns are `name`, `host`, `username`, `password`,
`api_port`, `ftp_port`, `ssh_port`, `group`, and `comment`. Missing groups are
created automatically.

User accounts combine individual capabilities with scope over selected groups
and devices. Rights are checked on the server; new accounts start with none.
Viewer, Operator, and Administrator are editable presets. Users cannot change
their own rights. Password changes revoke that user's existing sessions.

Use invitation links instead of sharing a password. A link is single-use,
expires, and can only be opened from a trusted network. Grant permissions after
the invited user creates an account.

## Monitoring and alerts

Tikpilot² checks device reachability every minute and collects detailed status,
including RouterOS version, uptime, CPU, memory, and ping measurements every
15 minutes by default. Persistent API sessions reduce repeated logins. A device
is marked unreachable after three consecutive misses and returns online after
the first successful check.

Latency targets are pinged from each router, not from the panel. Configure
shared targets with `LATENCY_TARGETS` or set targets per device. The default
gateway can be included or disabled with `LATENCY_PING_GATEWAY`. Public ping
targets may rate-limit ICMP; prefer a stable host inside your network.

Interface throughput is calculated from byte-counter differences between
polls. The uplink is detected from the default route; other interfaces can be
selected on the device page. Disable collection with `TRAFFIC_ENABLED=0`.

The dashboard's **Needs attention** list highlights outages, stale backups,
failed jobs, resource pressure, and exposed RouterOS services. Alert rules are
configured under **Settings → Notifications**. Rules support fleet, group, or
device scope and a hold time to suppress brief spikes. Telegram notifications
are sent in digests, with quiet hours and per-rule/device cooldowns.

## Bulk jobs and RouterOS upgrades

Bulk actions include scripts, API/SSH commands, backups, reboots, upgrades, and
site-to-site speed tests. Jobs show per-device results and run within the
configured worker limit. Devices sharing a router are serialized. Dangerous
actions require confirmation; some changes support rollback safeguards.

One-off scheduled jobs use the browser's local date and time. The selected
instant is converted before it is sent to the panel, so the server may use a
different time zone. A local time skipped by a daylight-saving change is
rejected; during the repeated hour, the browser's earlier occurrence is used.

RouterOS upgrades first check versions, create the selected backups, download
packages without rebooting, then install and verify the expected version. Test
one non-critical device before upgrading a fleet; use batches and pauses for
production. Tikpilot² refuses downgrades. RouterOS itself reports whether a
device has enough storage.

Speed tests run from the source router to the target and temporarily enable
the target's bandwidth-test server, restoring its prior state even after a
failed test. They consume the site's link; use a bandwidth cap or run them
outside business hours.

Long-running RouterOS scripts can exceed the action's wait timeout. A timeout
means the router did not reply in time; it does not stop a script already
running on the device.

## Backups, exports, and reports

Backups use SFTP when available and can fall back to FTP. Scheduled rules
support fleet, group, device, or panel archives, with retention. Older backup
sets may be permanently pruned when a scheduled rule runs; review retention
before lowering it.

Sensitive RouterOS exports can contain passwords in plaintext and are off by
default. Enable them only when necessary and restrict access to backup files.
A panel archive contains the database, device backups when selected, and
`data/fernet.key` when present. It does not contain `.env` or an
environment-provided `FERNET_KEY`. If the source installation uses that
variable, preserve its exact value separately and configure it on the restored
installation before startup. A different target value overrides the archived
key and makes router passwords undecryptable. See
[deployment and recovery](deployment.md#panel-backups-and-troubleshooting).

The Backups page can compare successive text exports and search the latest
exports across devices. The Monitoring page generates printable availability
reports and CSV. Reports respect the user's device scope; device reports also
include traffic totals.

## WireGuard

**Site-to-site WireGuard** creates hub-and-spoke router links, routes, and a
ready-to-apply spoke configuration. Tikpilot² tags the resources it creates so
removing a link does not remove unrelated peers or routes. RouterOS peers'
`allowed-address` does not create routes, so the panel adds routes for remote
networks.

**WireGuard client peers** is a separate workflow for client devices connecting
to a router interface. It generates a key pair and required pre-shared key,
then provides a `.conf`, RouterOS `.rsc`, or QR code. Private keys are shown
only when created or regenerated; downloaded configurations and QR codes are
sensitive credentials.

The client-peer API uses separate Bearer tokens bound to a router interface.
See the [WireGuard M2M API guide](wireguard-m2m-api.md).

## Public status pages

Each group can have a revocable public status link. Visitors can see site names,
availability, and recent downtime, but not addresses, RouterOS versions, error
details, or other groups. Revoking a link takes effect immediately; enabling it
again creates a new token.

The optional operator label is per group and displays only the operator name.
Public-link visits can be reviewed under **Logs → Public links**; viewing them
requires a separate permission. Configure `PUBLIC_BASE_URL` when generated
links need a public hostname.

## Other useful pages

- **Scripts** tracks command templates and script/scheduler markers discovered
  on routers; it can deploy missing scripts and remove discovered entries.
- **Changes** compares the latest text export with the previous one.
- **Search configurations** searches the latest text export per device.
- **Health check:** `GET /healthz` returns 200 when the panel can access its
  database, otherwise 503.
- **Site operator:** the panel can read LTE operator information, optionally
  look up public IP ownership with `OPERATOR_LOOKUP=1`, or use a manually
  entered operator value.
