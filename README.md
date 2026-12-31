# Tikpilot²

[![tests](https://github.com/rollopack/tikpilot2/actions/workflows/tests.yml/badge.svg)](https://github.com/rollopack/tikpilot2/actions/workflows/tests.yml)
[![license: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)

![Tikpilot² social preview](docs/brand/social_preview.jpeg)

Tikpilot² is a self-hosted panel for managing MikroTik fleets. It combines
monitoring, bulk RouterOS operations, backups, reporting, and two WireGuard
workflows in one Python process backed by SQLite. No separate database, job
queue, frontend build, or third-party runtime assets are required.

The interface is available in English and Italian. Tikpilot² is maintained
independently from the original project; in-place upgrades from the original
Tikpilot are untested. See [compatibility notes](COMPATIBILITY.md) before
migrating. A fresh install can import device inventory from CSV, but not
operational history.

![Dashboard](docs/screenshots/dashboard.png)

| | |
|---|---|
| ![Devices](docs/screenshots/devices.png) | ![Clients](docs/screenshots/clients.png) |
| **Fleet inventory** | **Connected clients** |
| ![Scripts](docs/screenshots/scripts.png) | ![Monitoring](docs/screenshots/monitoring.png) |
| **Script library** | **Monitoring overview** |
| ![Backups](docs/screenshots/backups.png) | ![Bulk job progress](docs/screenshots/job.png) |
| **Backups** | **Bulk operation progress, per-device results, and estimated time remaining** |
| ![Device card](docs/screenshots/device.png) | ![WireGuard peer clients](docs/screenshots/wireguard-links.png) |
| **Device status (dark theme)** | **WireGuard client peers** |

<details>
<summary>More screenshots</summary>

![Bulk operations](docs/screenshots/actions.png)
![Bulk job history](docs/screenshots/jobs.png)
![Groups](docs/screenshots/groups.png)
![Audit log](docs/screenshots/history.png)
![Rights](docs/screenshots/permissions.png)
![Ports and services](docs/screenshots/device-ports.png)
![Site-to-site WireGuard](docs/screenshots/wireguard.png)

</details>

## Features

- Fleet inventory, availability and resource monitoring, latency, packet loss,
  and interface throughput.
- Scoped user permissions, audit history, Telegram alert digests, and optional
  public status links.
- Built-in SSH terminal and RouterOS syslog collection over UDP and TCP.
- Connected-client discovery from DHCP leases, ARP, and bridge host tables.
- Optional OTP for browser sign-ins outside trusted administrative networks.
- Background bulk jobs for scripts, API/SSH commands, backups, reboots,
  upgrades, and speed tests.
- Scheduled and searchable backups, configuration comparison/search, and
  printable availability reports with CSV exports.
- Router-to-router hub-and-spoke WireGuard links and a separate WireGuard client
  peer manager.
- Winbox 4 `.cdb` address-book export. Passwords are omitted unless explicitly
  included by a permitted user; exported passwords are plaintext.

## Requirements

Python 3.10 or newer. Docker includes Python and SQLite. Production deployments
are intended for Linux; Docker is recommended on Windows and macOS. Resource use
depends on fleet size, polling, concurrent jobs, and backup retention; the
project does not specify a minimum CPU or RAM.

## Install with Docker

```bash
git clone https://github.com/rollopack/tikpilot2.git
cd tikpilot2
cp .env.example .env
# Set a unique, strong ADMIN_PASSWORD in .env.
mkdir -p data
sudo chown 10001:10001 data
docker compose up -d --build
```

The panel is published on `127.0.0.1:8080` by default. Use a reverse proxy or
configure the published address deliberately. Set `ADMIN_NETWORKS` to trusted
CIDRs; leaving it empty allows administrative access from any reachable network
and logs a warning.

Docker also publishes RouterOS syslog on UDP and TCP port `5514` by default.
Restrict Docker-published traffic to router sources with host network rules; see
[deployment and configuration](docs/deployment.md#settings) for source
allowlisting.

Other installation methods, updates, migrations, HTTPS, OTP, and settings are
covered in [Deployment and configuration](docs/deployment.md).

## Connect MikroTik devices

Enable the API and create a dedicated, restricted user. Enable FTP only if
needed for backup fallback; SFTP over SSH is preferred. The `ssh` policy is
required for SFTP, SSH commands, and the terminal.

Replace `192.0.2.10/32` below with the panel's actual source address as seen by
the router. It is a documentation-only example address, not the panel's IP.
`/ip service set api address=` replaces the API service's existing address
allowlist, so include any existing allowed CIDRs in the value.

```rsc
/ip service set api disabled=no port=8728
/ip service set api address=192.0.2.10/32
/user group add name=tikpilot policy=api,ssh,read,write,test,ftp,reboot,policy
/user add name=tikpilot group=tikpilot password="StrongPassword" address=192.0.2.10/32
```

Grant only the policies required for your operations. Do not grant `sensitive`
unless you need exports containing passwords. See the [Operator guide](docs/operator-guide.md)
for policy descriptions and backup transport details.

Load a fleet with **Devices → Import CSV**. Comma and semicolon delimiters are
auto-detected; recognized columns include `name`, `host`, `username`, `password`,
`api_port`, `ftp_port`, `ssh_port`, `use_ssl`, `group`, and `comment`. Groups are
created when needed.

## Documentation

- [Operator guide](docs/operator-guide.md) — access, monitoring, alerts, jobs,
  backups, reports, and WireGuard.
- [Deployment and configuration](docs/deployment.md) — installation, updates,
  migration, settings, remote access, HTTPS, and troubleshooting.
- [Development](docs/development.md) — tests, code layout, translations, and
  adding bulk actions.
- [WireGuard M2M API](docs/wireguard-m2m-api.md) — peer API authentication and
  request examples.
- [Changelog](CHANGELOG.md) · [Compatibility notes](COMPATIBILITY.md)

## Project origin and credits

Tikpilot² is an independent evolution of
[Tikpilot by maximdr86](https://github.com/maximdr86/tikpilot). It preserves
copyright notices for inherited code and is not affiliated with or endorsed by
the original maintainer. The WireGuard client-peer manager is derived from
[rollopack/mikrotik-wireguard](https://github.com/rollopack/mikrotik-wireguard).

Tikpilot² is distributed under GPL-3.0; see [LICENSE](LICENSE) and
[LICENSE-MIT](LICENSE-MIT). The panel can reboot and upgrade routers: test on a
non-critical device first.

## Contributing and security

Report bugs and feature requests through
[GitHub Issues](https://github.com/rollopack/tikpilot2/issues). Send security
reports according to the [security policy](docs/SECURITY.md), not through a
public issue. See the [development guide](docs/development.md) for testing
instructions.
