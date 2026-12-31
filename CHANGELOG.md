# Tikpilot² Changelog

This changelog covers the independent Tikpilot² release line.

## 1.4.8 — Safer administrative network configuration

### Fixed

- Prevented startup when a non-empty `ADMIN_NETWORKS` value contains no valid
  IP addresses or CIDR networks, rather than leaving administrative routes
  unrestricted.

## 1.4.7 — Deployment guidance and log names

### Added

- Published the UDP and TCP RouterOS syslog listeners from Docker Compose.

### Changed

- Renamed application loggers to use the `tikpilot2` prefix.
- Left `PANEL_BASE_URL` empty in the example environment so invitation links
  use the current panel address until a public URL is configured.
- Clarified RouterOS policy, API allowlist, syslog source filtering, and CSV
  import guidance.

## 1.4.6 — Device details and interface refinements

### Added

- Displayed free and total router disk space in device resources, with a meter
  for used capacity.
- Added a language picker that shows the current language and available
  choices in the desktop header and mobile navigation.
- Made the offline-device indicator in the header clearer and accessible.

### Changed

- Standardized back-navigation arrows across Jobs, job details, and monitoring
  reports to match device details.

### Fixed

- Reopened Ports and services after a successful inventory collection, even
  when the panel had previously been collapsed.

## 1.4.5 — Dashboard and monitoring overview

### Fixed

- Kept syslog silence warnings after log retention and distinguished a full
  router disk from missing or invalid free-space readings.

### Changed

- Added a collapsible dashboard summary for fleet and panel conditions that
  need attention.
- Limited long Monitoring lists with per-section expansion and showed only
  problematic hosts on the status map.

## 1.4.4 — Quieter logs and clearer security guidance

### Changed

- Moved routine client-count and successful MikroTik session lifecycle
  messages to DEBUG while keeping monitor-cycle summaries at INFO.
- Removed the duplicate security recommendations panel and clarified network
  access and RouterOS API-SSL certificate limitations in the documentation.
- Added process start time, uptime, and SQLite engine version to system
  diagnostics.
- Localized generated alert-rule names.
- Moved Invitations below Accounts and made the section non-collapsible.

## 1.4.3 — Safer dashboard jobs and recovery

### Changed

- Scheduled jobs now send the browser-selected instant with an explicit UTC
  offset; success is reported only after the API accepts the job.
- Added Italian text for invalid scheduled date and time input.
- Updated the Backup navigation icon and made restore-script messages English
  only.
- Clarified panel-archive recovery requirements for environment-provided
  `FERNET_KEY` values.

### Fixed

- Dashboard job lists and failed-job summaries no longer expose panel-archive
  jobs to users without `panel.backup`.

## 1.4.2 — Device detail dashboard

### Changed

- Reworked details with summary cards and clearer connection sections,
  covering model, architecture, uptime, and RouterOS/RouterBOOT.
- Showed the assigned group as a color badge beside device status.
- Kept all clients in a scrollable list, always showing the MAC, and
  linked to Clients for details.
- Moved VPN peers into connection status, hid the section when none were
  detected, and placed timeline beside backups.
- Kept RouterOS Cloud's public IP and interface in the address list.
- Localized uptime with full units and consistent report formatting.

## 1.4.1 — Faster development checks

### Changed

- `check.sh` runs tests in parallel with pytest-xdist by default, with
  configurable worker counts and a serial mode.

### Fixed

- Isolated xdist workers' test data and syslog ports, and guarded test-runner
  setup when changing directories or creating temporary data.

## 1.4.0 — Conditional OTP

### Added

- Conditional OTP for browser sign-ins outside trusted networks, with
  per-user email and Telegram channels and one-time recovery codes.
- Telegram OTP delivery through the first configured notification bot.

### Changed

- Recovery codes are generated only on explicit user request.
- Grouped the Access settings and renamed the Thresholds settings tab to
  Notifications.
- Updated and shortened the README; split operator, deployment, and
  development documentation into focused guides.

### Fixed

- Telegram channel verification is invalidated when its notification bot
  changes, and delivery failures give actionable guidance without exposing
  bot credentials.

## 1.3.1 — WireGuard peer management

### Added

- WireGuard peer lists can hide offline peers and peers already in the fleet.
- WireGuard M2M clients can optionally add new peers to the device fleet using
  a separately authorized token scope.
- Revoked WireGuard API tokens can be deleted from the token list.

## 1.3.0 — Concurrent jobs and upgrades

### Added

- Finished jobs can retry their visible failed devices, subject to current
  permissions and device access.
- RouterOS upgrades can stop starting devices after a configured number of
  errors or timeouts.
- Running jobs show an approximate remaining time once progress is available.
- Scheduled panel-archive rules can include or exclude router backups. Existing
  rules continue to include them by default, and the selected option is shown
  in the schedule list.
- Manual panel-archive builds run as background jobs with visible progress.

### Changed

- Jobs can run concurrently within a shared device-operation limit. Serial
  actions run exclusively, and waiting devices show their queue reason.
- Independent jobs can advance while earlier jobs wait for shared routers.
- Jobs on independent routers can advance while other jobs pause between
  batches.
- Jobs on independent routers can advance while other jobs wait for monitoring
  sessions.
- Devices in the same batch can proceed while a monitoring session is busy;
  later batches still wait for the current batch to finish.
- Queued jobs identify when they are waiting for an available job slot.
- Graceful shutdown waits for active operations, marks waiting items in running
  jobs as interrupted, and leaves unstarted jobs queued.
- The RouterOS update form defaults to 20 devices per batch, a 10-second batch
  pause, and a 360-second return wait.
- Scheduled backup rules show the final job outcome and device counts.
- Split standalone tests for schedules, panel backups, configuration comparison,
  and traffic counters into focused modules. Translation checks remain in
  `check.sh`.
- Reduced fast-suite runtime by using a lower bcrypt cost only for synthetic
  integration accounts and limiting the scheduled-retention test to its target
  device.

### Fixed

- Scheduled backup retention is completed before another job can use the same
  router, and older scheduled runs cannot overwrite newer outcomes.
- Monitoring avoids the secondary router during speed tests in both session
  and TCP modes.
- Panel archives include router backups in device subdirectories.
- Panel archives are verified before atomic publication with private permissions.

### Removed

- Removed tests for `/monitoring/report` and its CSV export while retaining
  monitoring summary coverage.

## 1.2.4 — Reliability fixes

### Fixed

- Made job creation and claiming atomic, and kept job progress consistent
  through cancellation and service restarts.
- Skipped devices disabled after a job was queued.
- Preserved scheduled local times across daylight-saving changes and rejected
  invalid scheduled dates.
- Rejected backup schedules without a selected file format and preserved an
  unchecked device-enabled setting when adding a device.
- Transliterated accented characters in generated backup filenames and new
  device backup directories. Existing backup directories are not renamed.

## 1.2.3 — Date formatting

### Changed

- Standardized displayed dates across the panel, reports, charts, and event
  summaries to `dd/mm/yyyy`, retaining time details where shown.

## 1.2.2 — WireGuard API HTTPS diagnostics

### Added

- Added server-side diagnostics for WireGuard API requests rejected as
  non-HTTPS, without logging bearer tokens or request bodies.

## 1.2.1 — Device detail improvements

### Added

- Added permission-gated direct deletion controls for device backups.
- Device details now show PSK presence inside WireGuard status badges.

### Changed

- Limited the device-detail timeline height and made its event list scrollable.
- Unnamed clients no longer show a name placeholder on the device details page.
- Moved the traffic interface watch label into the checkbox tooltip and applied
  the shared checkbox styling.
- Clarified that newly added traffic interfaces appear after the next full poll.
- Reorganized device connection details: show RouterOS version and channel,
  group FTP/SSH ports and CPU/memory, move architecture beside the model, and
  remove the masked password row.

### Removed

- Removed the “first seen” timestamp from client rows on the device page.

## 1.2.0 — Docker security hardening

### Added

- Added configurable Docker host binding and a startup warning when
  `ADMIN_NETWORKS` is empty.
- Added a Backups & updates settings tab for preferred `.backup`/`.rsc`
  formats and independent sensitive-export controls.
- Added an About section with project credits and a direct changelog link.

### Changed

- Docker now requires an explicit bootstrap password, binds to localhost by
  default, and runs the application as a non-root user.
- Documented ownership requirements and migration steps for Docker data mounts.
- Backup and update settings now share one save action. When
  `allow-sensitive` is enabled, `show-sensitive` is preselected for the
  corresponding operation and can be cleared per run; it is disabled by
  default.

### Removed

- Removed obsolete and redundant test checks while retaining security,
  permission, migration, and behavior coverage.

## 1.1.2 — Backup policy and retention

### Added

- Added selectable pre-upgrade RouterOS backup formats: `.backup`, `.rsc`, or
  both. Sensitive exports remain an explicit opt-in.
- Added per-rule retention for scheduled RouterOS backups and panel archives.
  Generated legacy files in successful devices' backup folders are included.
- Linked configuration-search results to their device pages.

### Changed

- Scheduled jobs remain in progress until retention finishes. Failed device
  items are excluded from cleanup; unrecognized files are left untouched.
- Job details show a human-readable per-device retention label.

## 1.1.1 — Safer branch updates

### Changed

- The updater defaults to `main`, reports its source version, and asks for
  confirmation before replacing the installed code.
- Successful updates show the commands to restore shell-script permissions
  and restart the panel.

## 1.1.0 — WireGuard peer M2M API

### Added

- Added a WireGuard Manager-compatible M2M API for checking, creating,
  regenerating, toggling, and deleting WireGuard client peers.
- Added administrator-managed Bearer tokens with per-action and per-interface
  scope, one-time display, revocation, and optional expiry.

### Changed

- M2M credential regeneration now replaces both the peer key pair and PSK while
  preserving its name and tunnel address.
- M2M requests use the router/interface bound to the token; the `server`
  selector is not part of the Tikpilot API contract.

### Fixed

- Prevented showcase-mode masking from rewriting M2M responses containing
  configuration material or one-time bearer tokens.
- Applied the shared text-input styling to the API token label field.

## 1.0.1 — Action button refinements

### Improved

- Refined the button hierarchy and replaced row-action text and crosses with
  accessible icons across the panel.
- Aligned backup actions and added icon-only download and comparison controls.
- Updated the interface screenshots to match the revised layout.

## 1.0.0 — Initial independent release

### Added

- A WireGuard client-peer manager, separate from site-to-site links and derived
  from [rollopack/mikrotik-wireguard](https://github.com/rollopack/mikrotik-wireguard).
  It assigns free tunnel addresses, requires per-peer PSKs, and exports client
  configurations as `.conf`, RouterOS `.rsc`, or QR codes.
- Winbox 4 address-book export (`.cdb`) and Excel export of the client inventory.
- Fleet filters for operator, model, and RouterOS version, plus local model
  aliases that preserve the board name reported by RouterOS.
- SFTP-first router backups with an optional FTP fallback, bulk deletion, and
  Docker support for mounting backup storage separately.
- An explicit opt-in for including `show-sensitive` values in scheduled text
  exports.

### Improved

- The interface uses English as its source language and includes an Italian
  translation.
- Fleet inventory, device details, and operational reports have been revised.
- RouterBOOT upgrades can be checked independently of RouterOS package updates.
- Bulk hardening can disable unsafe RouterOS services while checking that the
  secure management connection remains available.

### Project identity

- Tikpilot² is maintained independently from
  [Tikpilot by maximdr86](https://github.com/maximdr86/tikpilot).
- The integrated client-peer manager is derived from
  [rollopack/mikrotik-wireguard](https://github.com/rollopack/mikrotik-wireguard).
- The combined project is distributed under GNU GPL-3.0; the original MIT
  notice for inherited Tikpilot code is retained in [`LICENSE-MIT`](LICENSE-MIT).

See [compatibility and upgrade notes](COMPATIBILITY.md) before reusing data or
deploying over an existing Tikpilot installation.
