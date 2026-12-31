# Deployment and configuration

For feature usage, see the [Operator guide](operator-guide.md).

## Requirements and installation

Tikpilot² requires Python 3.10 or newer. It uses SQLite and runs as one process;
no separate database, queue, or frontend build is required. Production use is
intended for Linux. Docker is recommended on Windows and macOS.

### Docker

```bash
git clone https://github.com/rollopack/tikpilot2.git
cd tikpilot2
cp .env.example .env
# Set a unique, strong ADMIN_PASSWORD in .env.
mkdir -p data
sudo chown 10001:10001 data
docker compose up -d --build
```

The panel is published on `127.0.0.1:8080` by default. Put a reverse proxy in
front of it or deliberately configure `DOCKER_BIND_ADDRESS` and
`DOCKER_PORT`. Set `ADMIN_NETWORKS` to trusted CIDRs. An empty value leaves
administrative routes open to every network that can reach the listener and
logs a warning.

Docker also publishes the RouterOS syslog listeners on UDP and TCP port `5514`
by default. Restrict Docker-published traffic to router sources with host
network rules. The collector accepts registered device addresses and
explicitly allowed sources; `SYSLOG_NETWORKS` adds trusted source CIDRs. Check
the source address that reaches the container before adding a narrow CIDR to
that setting.

For upgrades, stop the container and make `data/` writable by UID/GID `10001`
before rebuilding. The bootstrap `ADMIN_PASSWORD` applies only when creating
the first account; change an existing password in **Settings → Access**.
Settings are read from the host `.env`; after editing it, run
`docker compose up -d` (no rebuild is needed for environment changes).

Use a local `docker-compose.override.yml` for extra mounts or environment
settings such as `TZ`. Ensure mounted backup paths are writable and mounted
before starting the container.

### Linux service

```bash
cd ~/tikpilot2
sudo bash install-ubuntu.sh
```

The installer creates a system user, installs dependencies, configures
autostart, and deploys to `/opt/tikpilot`. It can also update an existing
installation while preserving its database, keys, and `.env`.

```bash
sudo systemctl status tikpilot
sudo systemctl restart tikpilot
sudo journalctl -u tikpilot -f
```

### Local trial

Run `./run.sh` on Linux/macOS or `run.bat` on Windows. These launchers create a
Python environment, but are intended for evaluation rather than a persistent
production service.

## Updating and migrating

For an installed service, use the update script:

```bash
cd /opt/tikpilot
bash tools/update.sh
# Optional: --check, a release/tag, branch, or local archive.
```

It backs up the current code, installs the update, restarts the detected
service, and checks `/healthz`; it rolls the code back if the health check
fails. It does not modify `data/` or `.env`.

To migrate, stop Tikpilot² and copy the complete `data/` directory and `.env`
to the new host. Preserve `data/fernet.key`; without it stored router
passwords cannot be decrypted. Restore the old account credentials as well.
For Docker, copy data into `/data` while the destination container is stopped.

## Settings

Panel-managed settings are available under **Settings** and override
corresponding `.env` values. Keep `.env` and the contents of `data/` private.

| Variable | Default | Purpose |
|---|---:|---|
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / direct-run default `admin` | Initial administrator; Docker Compose requires a password. |
| `DOCKER_BIND_ADDRESS` / `DOCKER_PORT` | `127.0.0.1` / `8080` | Host address and port published by Docker. |
| `HOST` / `PORT` | `0.0.0.0` / `8080` | Application listen address and port. |
| `DATA_DIR` | `./data` | Database, keys, and backups. |
| `SECRET_KEY` / `FERNET_KEY` | generated | Session signing and encryption of router passwords. Preserve the keys. |
| `DEFAULT_LANG` | `en` | Initial interface language (`en` or `it`). |
| `MAX_WORKERS` | `12` | Concurrent device operations; use one Uvicorn process. |
| `API_TIMEOUT` / `FTP_TIMEOUT` | `10` / `30` | Router API and backup timeouts, seconds. |
| `BACKUP_TRANSPORT` | `auto` | `auto` (SFTP then FTP), `sftp`, or `ftp`. |
| `SYSLOG_UDP_PORT` / `SYSLOG_TCP_PORT` | `5514` / `5514` | Syslog listener ports; Docker publishes both transports. |
| `SYSLOG_BIND` | `0.0.0.0` | Address the syslog listeners bind to inside the container. |
| `SYSLOG_NETWORKS` | empty | Additional CIDRs allowed to send syslog; registered device addresses are accepted separately. |
| `MONITOR_ENABLED` | `1` | Enable monitoring. |
| `MONITOR_INTERVAL` / `MONITOR_FULL_INTERVAL` | `60` / `900` | Reachability and full-poll intervals, seconds. |
| `MONITOR_FAIL_THRESHOLD` | `3` | Misses before marking a device unreachable. |
| `MONITOR_WORKERS` | `0` | Monitoring workers; zero uses `MAX_WORKERS`. |
| `LATENCY_ENABLED` / `LATENCY_TARGETS` | `1` / `8.8.8.8` | Ping collection and comma-separated shared targets. |
| `LATENCY_PING_GATEWAY` | `1` | Include each device's default gateway as a target. |
| `TRAFFIC_ENABLED` | `1` | Collect interface throughput. |
| `ADMIN_NETWORKS` | empty | CIDRs allowed to access administrative routes; empty is unrestricted. |
| `TRUSTED_PROXIES` | `127.0.0.1,::1` | Proxy addresses trusted for forwarded client IPs. |
| `COOKIE_SECURE` | `0` | Set to `1` behind HTTPS. |
| `SESSION_MAX_AGE` / `SESSION_REMEMBER_AGE` | `43200` / `2592000` | Session lifetime, seconds. |
| `OTP_AUTH_ENABLED` | `0` | Require password plus OTP outside `ADMIN_NETWORKS`. |
| `OTP_CODE_TTL_SECONDS` / `OTP_DELIVERY_TIMEOUT` | `300` / `10` | OTP lifetime and delivery timeout, seconds. |
| `OTP_SMTP_HOST` / `OTP_SMTP_PORT` | empty / `587` | SMTP server and port for email OTP. |
| `OTP_SMTP_SECURITY` | `starttls` | `starttls` or implicit `ssl`. |
| `OTP_SMTP_USERNAME` / `OTP_SMTP_PASSWORD` / `OTP_SMTP_FROM` | empty | SMTP credentials and required sender address. |
| `OTP_TELEGRAM_ENABLED` | `0` | Allow OTP through the first configured notification bot. |
| `NOTIFY_ENABLED` | `0` | Enable Telegram alert digests. |
| `PUBLIC_BASE_URL` | empty | Base URL used to build public status links. |
| `PANEL_BASE_URL` | empty | Base URL used for account invitation links. |

See `.env.example` for the complete list, including retention, update, and
notification tuning options.

## Remote access, OTP, and HTTPS

`ADMIN_NETWORKS` restricts administrative routes. Public status pages, their
static assets, the favicon, and the minimal `/healthz` response remain
accessible outside those networks. Set the allowlist to trusted client
networks, not proxy networks unless the proxy setup is deliberately secured.
The WireGuard machine API retains its own token authentication and network
restriction.

Conditional OTP is opt-in:

1. Configure SMTP and/or a notification bot. Telegram OTP reuses the first
   configured notification bot; set `OTP_TELEGRAM_ENABLED=1` and restart.
2. From a trusted network, configure and verify each user's email and/or
   personal Telegram chat ID under **Settings → Access**. Telegram users must
   start a conversation with the bot.
3. Save the recovery codes displayed after verification.
4. Set `OTP_AUTH_ENABLED=1` and restart. Keep it disabled until all users who
   need remote access have a verified channel.

Trusted-network sign-ins remain password-only. Outside those networks, users
must enter a code from a verified channel or use a recovery code. With no
verified channel, remote sign-in fails closed.

The app expects plain HTTP behind a reverse proxy. Set `COOKIE_SECURE=1` and
configure `TRUSTED_PROXIES` only for proxies you control. Run Uvicorn with
`--no-proxy-headers`; the supplied launchers already do this. The proxy must
pass a valid `X-Forwarded-For` chain and prevent clients from spoofing it.

RouterOS API-SSL encrypts the connection, but Tikpilot² does not verify the
router's TLS certificate. Do not treat API-SSL alone as proof of router
identity; keep management access on a trusted network and restrict the API
service to the panel server.

## Panel backups and troubleshooting

Panel archives include the database and, when selected, device backups, plus
`data/fernet.key` when that file exists. They do **not** include `.env` or a
`FERNET_KEY` supplied through the process environment.

If the source installation uses the `FERNET_KEY` environment variable, preserve
its exact value separately and configure that same value in the restored
installation **before it starts**. For Docker, put it in the `.env` file read
by Compose; for a host install, put it in the target application's `.env`.
When using `restore-panel.sh`, provide it in the private `env` file beside the
restore script so it is copied before the service starts. Keep that temporary
file owner-only (`600`) and remove it securely after the restore. Environment
configuration overrides
`data/fernet.key`; a different target value makes the stored router passwords
undecryptable. If the source used the file-based key, restore the archived
`data/fernet.key` and leave `FERNET_KEY` unset. Without the matching key, router
passwords cannot be recovered. Treat both the archive and any separately stored
key as highly sensitive; do not put the key in shell history, tickets, or
unprotected backups.

A basic manual archive is:

```bash
tar czf tikpilot2-$(date +%F).tar.gz data/ .env
```

| Symptom | Check |
|---|---|
| Connection refused | RouterOS API enabled, port, and service address restriction. |
| Invalid login | Router username/password and `api` policy. |
| Connection timeout | Network/firewall path; consider `API_TIMEOUT`. |
| RouterOS rejects a command | Required user policy (`write`, `test`, `policy`, or `reboot`). |
| SFTP/FTP backup fails | SSH/SFTP or FTP service, policy, port, and device storage. |
| Devices fail after changing `FERNET_KEY` | Restore the original key or re-enter router passwords. |

Logs: `journalctl -u tikpilot -f` or `docker compose logs -f tikpilot2`.
