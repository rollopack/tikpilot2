"""
Background device-availability monitoring.

Checks use **persistent API sessions** (see sessions.py): each device is
authenticated once, and subsequent checks reuse the open connection. This
matters for two reasons:

* RouterOS records logins, so logging in every minute across dozens of devices
  would crowd out all other messages;
* a stream of short TCP connections can make low-powered devices report
  "possible SYN flooding on tcp port 8728".

There are two kinds of checks:

* **Quick (every 60 seconds by default)** — an inexpensive command in the open
  session.
* **Full (every 15 minutes)** — reads the version, uptime, CPU load, and memory
  through the same session.

A device is not marked unreachable after one missed check, but after several
consecutive misses (MONITOR_FAIL_THRESHOLD). This prevents status flapping on
unstable tunnels.

A device returns to "online" after the first successful response: its status
must reflect reality.

Flapping is suppressed in the history, not in the current status. An outage
shorter than MONITOR_MIN_OUTAGE is recorded as a flap: it does not count toward
downtime or appear in the event feed, but it remains visible in the flapping
devices list. Otherwise, brief failures on an unreliable link would inflate
daily downtime and fill the history with hundreds of rows.

Every status change is written to the status_events table, showing when a
device went down, how long it was unavailable, and when it recovered.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import settings
from .crypto import decrypt
from .database import execute, query, query_one, save_device_info, utcnow
from .mikrotik import DeviceError, MikroTik
from .sessions import pool

log = logging.getLogger("tikpilot2.monitor")

# Consecutive failed checks required to distinguish an ICMP-silent target
# from a bad link.
MUTE_AFTER_FAILURES = 3

_stop = threading.Event()
_thread: threading.Thread | None = None

# Monitor status displayed in settings.
state: dict[str, Any] = {
    "enabled": False,
    "last_cycle": None,      # Time of the last cycle (UTC string).
    "last_full_cycle": None,
    "last_duration": 0.0,    # Duration of the last cycle, in seconds.
    "checked": 0,            # Devices checked in the last cycle.
    "skipped": 0,            # Devices skipped because a job was using them.
    "sessions": 0,           # Open persistent sessions.
    "logins": 0,             # Total logins since startup.
    "interval": settings.monitor_interval,
    "full_interval": settings.monitor_full_interval,
}


# ------------------------------------------------------------------ startup
def start() -> None:
    """Start the background monitor (called during application startup)."""
    global _thread

    # Always clear the flag; otherwise stop() leaves it set and blocks manual
    # calls to run_cycle().
    _stop.clear()

    if not settings.monitor_enabled:
        log.info("Monitoring disabled (MONITOR_ENABLED=0)")
        return
    if _thread is not None:
        return

    state["enabled"] = True
    _thread = threading.Thread(target=_loop, name="monitor", daemon=True)
    _thread.start()
    log.info(
        "Monitoring started: quick probe every %s s, full poll every %s s, "
        "offline threshold %s missed checks",
        settings.monitor_interval,
        settings.monitor_full_interval,
        settings.monitor_fail_threshold,
    )


def stop() -> None:
    """Stop the monitor and close all persistent sessions."""
    global _thread

    _stop.set()
    if _thread is not None:
        _thread.join(timeout=5)
        _thread = None
    state["enabled"] = False
    pool.close_all()


# --------------------------------------------------------------------- loop
def _loop() -> None:
    """Main loop alternating quick checks and full polls."""
    last_full = 0.0
    # Brief startup delay gives the application time to come up.
    if _stop.wait(timeout=5):
        return

    while not _stop.is_set():
        started = time.monotonic()
        full = (started - last_full) >= settings.monitor_full_interval
        try:
            run_cycle(full=full, stop_event=_stop)
            if full:
                last_full = started
        except Exception:  # noqa: BLE001 — keep the monitor running.
            log.exception("Monitor cycle failed")

        # Wait for the rest of the interval. If a cycle ran long, start the
        # next one immediately, but never more often than every five seconds.
        elapsed = time.monotonic() - started
        _stop.wait(timeout=max(5.0, settings.monitor_interval - elapsed))


def run_cycle(full: bool = False, stop_event: threading.Event | None = None) -> dict[str, int]:
    """
    Run one pass over all enabled devices.

    This is separate from the loop so it can be called manually, from tests or
    by the "check now" button.

    :param full: perform a full API poll instead of a quick port check.
    :param stop_event: stop the pass if this event is set. Only the background
        loop passes it; manual calls must finish regardless of monitor state.
    """
    started = time.monotonic()

    devices = [dict(d) for d in query(
        "SELECT id, name, host, api_port, ftp_port, use_ssl, username, password_enc, "
        "status, fail_streak, status_changed_at FROM devices WHERE enabled = 1"
    )]

    # Skip devices currently being handled by a bulk job: they may be rebooting,
    # so a missed check would be expected.
    busy = {
        row["device_id"]
        for row in query("SELECT DISTINCT device_id FROM job_items WHERE status = 'running'")
    }
    # Jobs use the same session, and a missed check during a reboot would be a
    # false failure.
    targets = [d for d in devices if d["id"] not in busy]

    if targets:
        # Stagger checks to avoid hitting every device at once.
        spacing = min(0.3, settings.monitor_interval * 0.5 / len(targets))
        workers = max(1, min(settings.monitor_workers, len(targets)))

        # Name the executor, not the persistent API-session pool.
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="monitor") as executor:
            futures = []
            for device in targets:
                if stop_event is not None and stop_event.is_set():
                    break
                futures.append(executor.submit(_check_device, device, full))
                if spacing:
                    time.sleep(spacing)
            wait(futures)

    state["last_cycle"] = utcnow()
    state["last_duration"] = round(time.monotonic() - started, 1)
    # One line per pass lets the live console show that the panel is running,
    # rather than silent because a thread has stalled.
    offline = query_one(
        "SELECT COUNT(*) AS c FROM devices WHERE enabled = 1 AND status = 'offline'")
    log.info(
        "%s: %d devices, %d unreachable, in %s s",
        "full poll" if full else "check",
        len(targets), offline["c"] if offline else 0,
        round(time.monotonic() - started, 1),
    )
    state["checked"] = len(targets)
    state["skipped"] = len(busy)
    state["sessions"] = pool.size()
    state["logins"] = pool.logins
    if full:
        state["last_full_cycle"] = state["last_cycle"]

    return {"checked": len(targets), "skipped": len(busy)}


# --------------------------------------------------------------- checks
def _check_device(device: dict[str, Any], full: bool) -> None:
    """Check one device and update its status unless it is busy."""
    try:
        if settings.monitor_probe_method == "tcp":
            with pool.reserve_monitor(device["id"]) as acquired:
                if not acquired:
                    return
                alive, error = _full_poll(device) if full else _quick_check(device)
                if alive is not None:
                    apply_result(device, alive, error)
        else:
            alive, error = _full_poll(device) if full else _quick_check(device)
            if alive is not None:
                apply_result(device, alive, error)
    except Exception:  # noqa: BLE001 - one failure must not stop the cycle
        log.exception("Device check failed for %s", device.get("host"))


def _quick_check(device: dict[str, Any]) -> tuple[bool, str]:
    """Quick liveness check using the configured method."""
    if settings.monitor_probe_method == "tcp":
        return _tcp_probe(device)
    return pool.check(device)


def _tcp_probe(device: dict[str, Any]) -> tuple[bool, str]:
    """
    Fallback method: simply open and close the API port.

    This is not used by default. A stream of short connections can trigger
    "possible SYN flooding on tcp port 8728" warnings on low-powered devices,
    so enable it only when a persistent session cannot be kept
    (MONITOR_PROBE_METHOD=tcp).
    """
    host, port = device["host"], int(device["api_port"] or 8728)
    try:
        with socket.create_connection((host, port), timeout=settings.monitor_probe_timeout):
            return True, ""
    except socket.timeout:
        return False, "Connection timeout"
    except ConnectionRefusedError:
        return False, "Connection refused (is the API service off, or is the port different?)"
    except socket.gaierror:
        return False, "Could not resolve the host name"
    except OSError as exc:
        return False, f"Host unreachable ({exc.strerror or exc})"


def _collect_clients(device: dict[str, Any]) -> None:
    """
    Read site clients in the same session used for the other checks.

    No separate connection is opened: three commands use the existing
    connection. This is less expensive on a weak link than it may seem, and
    "where is this cable plugged in?" is a common question.
    """
    from . import clients as client_list

    try:
        with pool.borrow(device) as mt:
            rows = client_list.collect(mt)
    except DeviceError as exc:
        log.debug("Could not read clients from %s: %s", device.get("host"), exc)
        return

    if rows:
        client_list.save(device["id"], rows)
        log.debug("%s: %d clients", device.get("name"), len(rows))


def _collect_inventory(device: dict[str, Any]) -> None:
    """
    Read the device inventory: ports, services, neighbors, and sensors.

    This runs in the same session and only during a full poll. It adds four
    commands to the existing connection; quick availability checks must stay
    quick, since extra traffic on a remote link every minute costs more than
    the freshness of this data is worth.
    """
    from . import inventory

    try:
        with pool.borrow(device) as mt:
            data = inventory.collect(mt)
    except DeviceError as exc:
        log.debug("Could not read inventory from %s: %s", device.get("host"), exc)
        return

    if data.get("ports") or data.get("services"):
        inventory.save(device["id"], data)


def _collect_metrics(device: dict[str, Any], info: dict[str, str]) -> None:
    """Save one time-series sample of CPU load and free memory."""
    cpu = info.get("cpu_load")
    free = info.get("free_memory_bytes") or ""
    try:
        cpu_value = float(str(cpu).strip()) if str(cpu).strip() else None
    except ValueError:
        cpu_value = None
    try:
        free_value = int(str(free).strip()) if str(free).strip() else None
    except ValueError:
        free_value = None

    if cpu_value is None and free_value is None:
        return
    execute(
        "INSERT INTO device_metrics (device_id, ts, cpu_load, free_memory) VALUES (?,?,?,?)",
        (device["id"], utcnow(), cpu_value, free_value),
    )


def _collect_traffic(device: dict[str, Any]) -> None:
    """
    Read interface counters in the same session as the other checks.

    Determine the uplink once and store it in the device record. Read routes
    only until the interface used for outbound traffic is known.
    """
    from . import traffic

    try:
        with pool.borrow(device) as mt:
            if not str(device.get("uplink_interface") or "").strip():
                routes = mt.cmd("/ip/route/print", **{
                    ".proplist": "dst-address,gateway,immediate-gw,gateway-status,disabled",
                })
                name = traffic.uplink_from_routes(routes)
                if name:
                    traffic.remember_uplink(device["id"], name)
                    device["uplink_interface"] = name
            traffic.collect(device, mt)
    except DeviceError as exc:
        log.debug("Could not read traffic from %s: %s", device.get("host"), exc)


def _latency_targets(device: dict[str, Any]) -> list[tuple[str, str]]:
    """
    Return ping targets for a device as (address, label) pairs.

    Device-specific targets override the global list. Add the gateway
    automatically when it is known and the corresponding setting is enabled.
    """
    own = [t.strip() for t in str(device.get("latency_targets") or "").split(",") if t.strip()]
    targets = [_split_target(t) for t in (own or settings.latency_targets)]

    if settings.latency_ping_gateway:
        gateway = str(device.get("gateway") or "").strip()
        if gateway and all(gateway != t for t, _ in targets):
            targets.insert(0, (gateway, "gateway"))
    return targets


def _split_target(value: str) -> tuple[str, str]:
    """
    Parse a target entry in the form "address=label".

    The label is optional, but makes the table easier to read:
    "10.0.0.1 (hub)" is clearer than a bare address.
    """
    address, _, label = str(value).partition("=")
    return address.strip(), label.strip()


def _target_is_mute(device_id: int, target: str) -> bool:
    """
    Determine whether this target should temporarily stop being pinged.

    Many providers block ICMP to their gateway. Such a target always shows
    100% packet loss; this is a silent address, not a degraded link. It adds no
    value and can obscure actual problems in the table.

    Rule: if every check has failed and the target has **never** responded,
    skip it. Retry once an hour in case ICMP has been enabled.
    """
    row = query_one(
        "SELECT COUNT(*) AS total, "
        "       SUM(CASE WHEN received > 0 THEN 1 ELSE 0 END) AS answered, "
        "       MAX(ts) AS last_ts "
        "FROM latency_samples WHERE device_id = ? AND target = ?",
        (device_id, target),
    )
    if row is None or not row["total"]:
        return False
    if row["answered"]:
        return False                       # It has responded; keep monitoring.
    if row["total"] < MUTE_AFTER_FAILURES:
        return False                       # Not enough failures yet.

    # Give the target another chance once an hour in case ICMP was enabled.
    last = _parse_ts(row["last_ts"])
    if last is None:
        return False
    return (datetime.now(timezone.utc) - last) < timedelta(hours=1)


def _check_latency(device: dict[str, Any], mt: MikroTik) -> None:
    """Ping the configured targets from the device and save the results."""
    # Determine and store the gateway once; routes rarely change.
    if settings.latency_ping_gateway and not str(device.get("gateway") or "").strip():
        gateway = mt.default_gateway()
        if gateway:
            device["gateway"] = gateway
            execute("UPDATE devices SET gateway = ? WHERE id = ?", (gateway, device["id"]))

    now = utcnow()
    for target, label in _latency_targets(device):
        # Avoid endlessly pinging silent targets; see _target_is_mute.
        if _target_is_mute(device["id"], target):
            continue
        try:
            result = mt.ping(target, count=settings.latency_count)
            execute(
                "INSERT INTO latency_samples (device_id, target, label, ts, sent, received, "
                "loss, rtt_min, rtt_avg, rtt_max) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (device["id"], target, label, now, result["sent"], result["received"],
                 result["loss"], result["rtt_min"], result["rtt_avg"], result["rtt_max"]),
            )
        except DeviceError as exc:
            execute(
                "INSERT INTO latency_samples (device_id, target, label, ts, error) "
                "VALUES (?,?,?,?,?)",
                (device["id"], target, label, now, str(exc)[:300]),
            )


#: How often to refresh the carrier. It rarely changes (for example, after
#: changing the SIM or switching providers), so checking on every full poll is unnecessary,
#: especially because some lookups use the internet.
OPERATOR_REFRESH_HOURS = 24


def _collect_operator(device: dict[str, Any]) -> None:
    """
    Identify the device's carrier from the modem or, if needed, an address registry.

    Refresh daily: carriers rarely change, and registry lookups take time and
    require internet access.
    """
    from . import operator

    last = _parse_ts(device.get("operator_at"))
    if last is not None:
        age = (datetime.now(timezone.utc) - last).total_seconds()
        if age < OPERATOR_REFRESH_HOURS * 3600:
            return

    try:
        with pool.borrow(device) as mt:
            name, note = operator.collect(mt, device)
    except DeviceError as exc:
        log.debug("Could not identify the operator for %s: %s", device.get("host"), exc)
        return

    if not name:
        # Keep the reason so an empty column does not look broken. Also avoid
        # repeating the lookup every hour.
        operator.remember_miss(device["id"], note)
        log.debug("Operator not identified for %s: %s", device.get("host"), note)


def _full_poll(device: dict[str, Any]) -> tuple[bool, str]:
    """Full poll that refreshes version, uptime, and other data in one session."""
    if settings.monitor_probe_method == "tcp":
        # Without persistent sessions, connect only for this poll.
        try:
            with MikroTik(device, decrypt(device["password_enc"])) as mt:
                info = mt.system_info()
        except DeviceError as exc:
            return False, str(exc)
        save_device_info(device["id"], info)
        return True, ""

    alive, error, info = pool.poll(device)
    if alive and info:
        save_device_info(device["id"], info)
        _collect_metrics(device, info)
        if settings.clients_enabled:
            _collect_clients(device)
        if settings.inventory_enabled:
            _collect_inventory(device)
        if settings.traffic_enabled:
            _collect_traffic(device)
        _collect_operator(device)
        if settings.latency_enabled:
            try:
                with pool.borrow(device) as mt:
                    _check_latency(device, mt)
            except DeviceError as exc:
                log.debug("Latency check failed for %s: %s", device.get("host"), exc)
    return alive, error


# --------------------------------------------------------------- application
def apply_result(device: dict[str, Any], alive: bool, error: str = "",
                 threshold: int | None = None) -> None:
    """
    Update a device status using the configured failure threshold.

    Mark a device down only after several consecutive misses, and restore it
    after the first successful response. Both the monitor and job worker use
    this public function.

    There is intentionally no recovery threshold. It proved harmful: one
    missed check on a lossy link could reset the successful-check counter,
    leaving a device that was reachable nine minutes out of ten marked
    "offline" indefinitely. A panel that misreports availability is worse
    than a noisy history.

    Flapping is handled in the history instead: short outages are recorded as
    flaps and excluded from downtime (see MONITOR_MIN_OUTAGE).

    :param threshold: consecutive misses required to mark a device offline.
        The worker passes 1 because it makes a full connection; a failed
        connection is conclusive rather than a suspicion.
    """
    if threshold is None:
        threshold = settings.monitor_fail_threshold

    previous = device.get("status") or "unknown"
    now = utcnow()

    # Get a second opinion when the API is unreachable. Status means the device
    # itself is reachable, not that the panel can manage it: operators first
    # need to know whether the site is up. A router that answers ping but not
    # the API indicates a link or service problem, not a reason to mark the
    # site down and wake someone at night.
    ping = None if alive else _icmp_answer(device)
    reachable = bool(alive) or ping is True

    if reachable:
        new_status, streak = "online", 0
    else:
        streak = int(device.get("fail_streak") or 0) + 1
        # Keep the previous status until the threshold is reached; the device is
        # only suspected to be down.
        new_status = "offline" if streak >= threshold else previous

    changed = new_status != previous

    if alive:
        execute(
            "UPDATE devices SET status='online', fail_streak=0, last_seen=?, last_check=?, "
            "last_error='', api_ok=1, api_seen=?, icmp_ok=NULL, icmp_at=NULL, "
            "status_changed_at=COALESCE(?, status_changed_at), updated_at=? "
            "WHERE id=?",
            (now, now, now, now if changed else None, now, device["id"]),
        )
    elif reachable:
        # The device is reachable, but the panel cannot manage it. This is a
        # distinct state and must not be confused with an outage: the link,
        # tunnel, or router service needs attention.
        execute(
            "UPDATE devices SET status='online', fail_streak=0, last_seen=?, last_check=?, "
            "last_error=?, api_ok=0, icmp_ok=1, icmp_at=?, "
            "status_changed_at=COALESCE(?, status_changed_at), updated_at=? WHERE id=?",
            (now, now, error[:500], now, now if changed else None, now, device["id"]),
        )
    else:
        execute(
            "UPDATE devices SET status=?, fail_streak=?, last_check=?, last_error=?, "
            "api_ok=0, icmp_ok=?, icmp_at=?, "
            "status_changed_at=COALESCE(?, status_changed_at), updated_at=? WHERE id=?",
            (new_status, streak, now, error[:500],
             None if ping is None else 0,
             None if ping is None else now,
             now if changed else None, now, device["id"]),
        )

    if changed:
        _record_event(device, new_status, error)


def _icmp_answer(device: dict[str, Any]) -> bool | None:
    """
    Ping the device from the panel server. None means the check could not run.

    A ping takes about a second and is used only when the API does not respond,
    so it normally does not run at all.
    """
    if not settings.icmp_check_enabled:
        return None
    try:
        from . import icmp

        return icmp.alive(str(device.get("host") or ""))
    except Exception as exc:  # noqa: BLE001 - diagnostics must not break the check.
        log.debug("Ping failed for %s: %s", device.get("host"), exc)
        return None


def _record_event(device: dict[str, Any], status: str, reason: str) -> None:
    """
    Record a status change in the history and server log.

    A short outage is marked as a flap: both the down and recovery records get
    the `short` flag. These pairs do not count toward downtime or appear in the
    event feed, but remain in the database and are counted in the flapping
    devices list.

    This prevents brief failures from inflating daily downtime or filling the
    history with hundreds of rows, while keeping the current status accurate:
    a reachable device remains online.
    """
    downtime = None
    if status == "online":
        downtime = _seconds_since(device.get("status_changed_at"))

    limit = max(0, settings.monitor_min_outage)
    short = bool(limit and status == "online" and downtime is not None and downtime < limit)

    execute(
        "INSERT INTO status_events (device_id, device_name, device_host, status, reason, "
        "downtime, short, ts) VALUES (?,?,?,?,?,?,?,?)",
        (device["id"], device["name"], device["host"], status, reason[:500],
         downtime, 1 if short else 0, utcnow()),
    )

    if short:
        # Mark the matching outage too. Each entry is meaningless on its own,
        # and finding the pair during every downtime calculation costs more
        # than setting this flag once.
        execute(
            "UPDATE status_events SET short = 1 WHERE id = ("
            "  SELECT id FROM status_events WHERE device_id = ? AND status = 'offline' "
            "  ORDER BY id DESC LIMIT 1)",
            (device["id"],),
        )
        log.info("Flapping: %s (%s), %s", device["name"], device["host"],
                 _human_duration(downtime))
        return

    if status == "offline":
        log.warning("Device unreachable: %s (%s), reason: %s",
                    device["name"], device["host"], reason)
    else:
        extra = f", was down {_human_duration(downtime)}" if downtime else ""
        log.info("Device came back: %s (%s)%s", device["name"], device["host"], extra)


def _seconds_since(value: str | None) -> int | None:
    """Return the seconds elapsed since the timestamp stored in the database."""
    if not value:
        return None
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return max(0, int((datetime.now(timezone.utc) - moment).total_seconds()))


def _human_duration(seconds: int | None) -> str:
    """Format seconds as compact English duration units."""
    if not seconds:
        return "—"
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min"
    return f"{sec} s"


#: User visibility scope: an SQL fragment and its parameters.
#: An empty pair means the entire fleet is visible, as for background calls.
Scope = tuple[str, list[Any]]
NO_SCOPE: Scope = ("", [])

def recent_events(limit: int = 20, scope: Scope = NO_SCOPE) -> list[Any]:
    """Return recent status changes for the dashboard."""
    where, params = scope
    if where:
        # Events store device_id, so filter them with a device subquery.
        return query(
            "SELECT * FROM status_events WHERE short = 0 AND device_id IN "
            f"(SELECT d.id FROM devices d WHERE 1=1{where}) "
            "ORDER BY id DESC LIMIT ?",
            (*params, limit),
        )
    return query(
        "SELECT * FROM status_events WHERE short = 0 ORDER BY id DESC LIMIT ?", (limit,))


def device_events(device_id: int, limit: int = 20) -> list[Any]:
    """Return the availability history for one device."""
    return query(
        "SELECT * FROM status_events WHERE device_id = ? ORDER BY id DESC LIMIT ?",
        (device_id, limit),
    )


def availability(hours: int = 24, scope: Scope = NO_SCOPE,
                 until: datetime | None = None) -> list[dict[str, Any]]:
    """
    Return each device's availability over the last `hours` hours.

    Calculate it from the event history by summing all periods when a device
    was unavailable and dividing by the window length.

    Details to account for:

    * A recovery event includes the downtime duration, but the outage may have
      started before the window; in that case, clip it to the window boundary.
    * If a device is currently down, count its open outage through the present.
    * If there are no events, the device stayed in its current status for the
      entire window.
    * A device added during the window was not monitored before it appeared.
      No recorded outage does not mean none occurred; the panel was not
      watching it. Start each device's window no earlier than its creation
      time, and return `covered` to show what fraction of the period was
      observed. Otherwise, a device added yesterday would appear to have had
      perfect availability in a monthly report.
    """
    window = max(1, hours) * 3600
    # `until` is the right edge of the window. It defaults to now, but reports
    # can cover a past period; then use the date from the form, or a report for
    # the first through the seventh would be calculated through today.
    now = until or datetime.now(timezone.utc)
    since = now - timedelta(seconds=window)
    since_text = since.strftime("%Y-%m-%d %H:%M:%S")

    devices = query(
        "SELECT d.id, d.name, d.host, d.status, d.status_changed_at, d.created_at, "
        "d.operator, g.name AS group_name, g.color AS group_color "
        "FROM devices d LEFT JOIN groups g ON g.id = d.group_id "
        f"WHERE d.enabled = 1{scope[0]} ORDER BY d.name COLLATE NOCASE",
        tuple(scope[1]),
    )
    # Exclude flaps so brief failures do not inflate the downtime figure.
    until_text = now.strftime("%Y-%m-%d %H:%M:%S")
    events = query(
        "SELECT device_id, status, downtime, ts FROM status_events "
        "WHERE ts >= ? AND ts <= ? AND short = 0 ORDER BY id",
        (since_text, until_text),
    )
    flaps = {
        row["device_id"]: row["c"]
        for row in query(
            "SELECT device_id, COUNT(*) AS c FROM status_events "
            "WHERE ts >= ? AND ts <= ? AND short = 1 AND status = 'online' "
            "GROUP BY device_id",
            (since_text, until_text),
        )
    }

    by_device: dict[int, list[Any]] = {}
    for event in events:
        by_device.setdefault(event["device_id"], []).append(event)

    result: list[dict[str, Any]] = []
    for device in devices:
        rows = by_device.get(device["id"], [])
        down_seconds = 0
        outages = 0

        # This device's left boundary is usually the window start, but
        # monitoring began later for recently added devices.
        watched = max(since, _parse_ts(device["created_at"]) or since)
        observed = max(0, int((now - watched).total_seconds()))

        for event in rows:
            if event["status"] != "online":
                outages += 1
                continue
            # On recovery, add downtime clipped to both window boundaries.
            # The left edge is always needed because the outage may have begun
            # earlier. The right edge matters for past reports: a later outage
            # does not belong to the reported period.
            downtime = int(event["downtime"] or 0)
            moment = _parse_ts(event["ts"])
            if moment is not None:
                started = moment - timedelta(seconds=downtime)
                left = max(started, watched)
                right = min(moment, now)
                downtime = max(0, int((right - left).total_seconds()))
            down_seconds += downtime

        # An open outage means the device is down right now.
        if device["status"] == "offline":
            changed = _parse_ts(device["status_changed_at"]) or watched
            down_seconds += max(0, int((now - max(changed, watched)).total_seconds()))
            if not rows:
                outages = 1

        down_seconds = min(down_seconds, observed)
        # Calculate the percentage over observed time, not the whole window;
        # otherwise a device added yesterday would be counted for the whole
        # previous month.
        percent = round(100.0 * (observed - down_seconds) / observed, 2) \
            if observed else 100.0

        result.append({
            "id": device["id"],
            "name": device["name"],
            "host": device["host"],
            "status": device["status"],
            "group_name": device["group_name"],
            "group_color": device["group_color"],
            "operator": device["operator"] or "",
            "uptime_percent": percent,
            "down_seconds": down_seconds,
            "outages": outages,
            "flaps": flaps.get(device["id"], 0),
            # Observation start and fraction of the period covered:
            # 100 means the full window; 0 means the device did not yet exist.
            "watched_since": watched,
            "observed_seconds": observed,
            "covered": min(100, int(round(100.0 * observed / window))),
        })

    return result


def outage_intervals(hours: int = 24, scope: Scope = NO_SCOPE,
                     until: datetime | None = None) -> list[dict[str, Any]]:
    """
    Return outage intervals in the window, one for each failure.

    `availability()` answers "how much in total"; a report also needs to show
    "when exactly". Providers discuss dates, not just totals. Both use the same
    event history, so their totals agree.

    Outage start times are not stored: the recovery event includes the
    duration, so the start is calculated by subtraction. An outage that began
    before the window is clipped to its boundary and marked `trimmed`;
    otherwise, a daily report could show a date from a week ago.

    Exclude flaps (`short = 1`), which are marked to keep them out of reports.
    """
    window = max(1, hours) * 3600
    now = until or datetime.now(timezone.utc)
    since = now - timedelta(seconds=window)
    since_text = since.strftime("%Y-%m-%d %H:%M:%S")

    devices = {
        row["id"]: row
        for row in query(
            "SELECT d.id, d.name, d.host, d.status, d.status_changed_at, "
            "g.name AS group_name FROM devices d LEFT JOIN groups g ON g.id = d.group_id "
            f"WHERE d.enabled = 1{scope[0]}",
            tuple(scope[1]),
        )
    }
    events = query(
        "SELECT device_id, status, downtime, ts FROM status_events "
        "WHERE ts >= ? AND short = 0 AND status = 'online' ORDER BY id",
        (since_text,),
    )

    result: list[dict[str, Any]] = []

    def add(device: Any, start: datetime, end: datetime, ongoing: bool, trimmed: bool) -> None:
        seconds = int((end - start).total_seconds())
        if seconds <= 0:
            return
        result.append({
            "device_id": device["id"],
            "name": device["name"],
            "host": device["host"],
            "group_name": device["group_name"],
            "start": start,
            "end": end,
            "seconds": seconds,
            "ongoing": ongoing,
            "trimmed": trimmed,
        })

    for event in events:
        device = devices.get(event["device_id"])
        downtime = int(event["downtime"] or 0)
        moment = _parse_ts(event["ts"])
        if device is None or moment is None or downtime <= 0:
            continue
        started = moment - timedelta(seconds=downtime)
        # Clip to both boundaries. If an outage extends beyond the window,
        # show it through the window end, not through its later recovery.
        add(device, max(started, since), min(moment, now), False, started < since)

    for device in devices.values():
        if device["status"] != "offline":
            continue
        changed = _parse_ts(device["status_changed_at"]) or since
        add(device, max(changed, since), now, True, changed < since)

    result.sort(key=lambda row: row["start"], reverse=True)
    return result


def bucket_step(hours: int) -> int:
    """
    Return the duration of one availability-chart bucket, in seconds.

    Choose the step based on the window; otherwise the chart can become
    unreadable. An hourly report with hourly buckets showed only two bars with
    empty space between them, which looked broken rather than informative.
    """
    if hours <= 3:
        return 300
    if hours <= 48:
        return 3600
    return 86400


def availability_buckets(hours: int = 24, scope: Scope = NO_SCOPE,
                         until: datetime | None = None) -> list[dict[str, Any]]:
    """
    Return fleet availability in time buckets: hourly for one day, daily otherwise.

    Calculate the share of possible device-seconds that were online. One
    device down all day in a fleet of fifty yields 98 percent availability for
    the day. That is intentional: each bar represents the overall impact, not
    a count of devices.

    Bucket boundaries use local time rather than UTC: people read the report,
    and August 5 begins at local midnight.

    Bucket capacity includes only devices that had already been added by that
    date. Otherwise, a device added today would retrospectively improve the
    whole month: it would add seconds to the denominator without any chance of
    having an outage during that time. Do not draw buckets before any device
    was observed; a 100-percent bar there would imply a measurement.
    """
    window = max(1, hours) * 3600
    now = until or datetime.now(timezone.utc)
    since = now - timedelta(seconds=window)

    # When each device became observable. A missing date is from an older row
    # without a creation timestamp, so treat it as having always been observed.
    watched = [
        max(since, _parse_ts(row["created_at"]) or since)
        for row in query(
            f"SELECT d.created_at FROM devices d WHERE d.enabled = 1{scope[0]}",
            tuple(scope[1]),
        )
    ]
    if not watched:
        return []

    step = bucket_step(hours)
    local_now = now.astimezone()
    if step == 86400:
        edge = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif step == 3600:
        edge = local_now.replace(minute=0, second=0, microsecond=0)
    else:
        # Align five-minute buckets to their boundaries; otherwise labels look
        # arbitrary, such as 21:19, 21:24, and 21:29.
        minute = (local_now.minute // 5) * 5
        edge = local_now.replace(minute=minute, second=0, microsecond=0)

    edges: list[datetime] = []
    while edge > since:
        edges.append(edge)
        edge = edge - timedelta(seconds=step)
    edges.append(edge)
    edges.reverse()

    intervals = outage_intervals(hours, scope, until)
    buckets: list[dict[str, Any]] = []

    for index, start in enumerate(edges):
        end = edges[index + 1] if index + 1 < len(edges) else local_now
        start = max(start, since.astimezone())
        if end <= start:
            continue
        down = 0.0
        for row in intervals:
            overlap = (min(row["end"], end) - max(row["start"], start)).total_seconds()
            if overlap > 0:
                down += overlap
        capacity = sum(max(0.0, (end - max(start, moment)).total_seconds())
                       for moment in watched)
        if capacity <= 0:
            # No device had been observed yet, so there is nothing to divide by
            # and nothing to draw.
            continue
        percent = round(100.0 * max(0.0, capacity - down) / capacity, 3)
        buckets.append({
            "start": start,
            "end": end,
            "label": start.strftime("%d/%m/%Y" if step == 86400 else "%H:%M"),
            "percent": percent,
            "down_seconds": int(down),
        })

    return buckets


def _parse_ts(value: Any) -> datetime | None:
    """Convert a database timestamp string to a UTC datetime."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def summary(scope: Scope = NO_SCOPE) -> dict[str, Any]:
    """Return a fleet summary for the monitoring page."""
    row = query_one(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN status='online'  THEN 1 ELSE 0 END) AS online, "
        "SUM(CASE WHEN status='offline' THEN 1 ELSE 0 END) AS offline, "
        "SUM(CASE WHEN status='unknown' THEN 1 ELSE 0 END) AS unknown, "
        "SUM(CASE WHEN fail_streak > 0 AND status='online' THEN 1 ELSE 0 END) AS shaky "
        f"FROM devices d WHERE enabled = 1{scope[0]}",
        tuple(scope[1]),
    )
    data = dict(row) if row else {}
    events_24h = query_one(
        "SELECT COUNT(*) AS c FROM status_events WHERE ts > datetime('now', '-24 hours')"
        + (" AND device_id IN (SELECT d.id FROM devices d WHERE 1=1%s)" % scope[0] if scope[0] else ""),
        tuple(scope[1]),
    )
    data["events_24h"] = events_24h["c"] if events_24h else 0
    return data


def status_map(
    scope: Scope = NO_SCOPE, problems_only: bool = False
) -> list[dict[str, Any]]:
    """
    Return grouped devices for the status map.

    Within each group, show problematic devices first so they are not missed.
    When ``problems_only`` is set, include only offline, unknown, or
    intermittently failing devices.
    """
    problem_filter = (
        " AND (COALESCE(d.status, 'unknown') <> 'online' "
        "OR COALESCE(d.fail_streak, 0) > 0)"
        if problems_only
        else ""
    )
    devices = query(
        "SELECT d.id, d.name, d.host, d.status, d.fail_streak, d.status_changed_at, "
        "d.ros_version, d.last_error, g.name AS group_name, g.color AS group_color "
        "FROM devices d LEFT JOIN groups g ON g.id = d.group_id "
        f"WHERE d.enabled = 1{scope[0]}{problem_filter}",
        tuple(scope[1]),
    )
    order = {"offline": 0, "unknown": 1, "online": 2}
    groups: dict[str, dict[str, Any]] = {}
    for device in devices:
        key = device["group_name"] or "No group"
        group = groups.setdefault(key, {
            "name": key,
            "color": device["group_color"] or "slate",
            "devices": [],
            "online": 0,
            "offline": 0,
        })
        group["devices"].append(dict(device))
        if device["status"] == "online":
            group["online"] += 1
        elif device["status"] == "offline":
            group["offline"] += 1

    for group in groups.values():
        group["devices"].sort(
            key=lambda d: (order.get(d["status"], 3), (d["name"] or "").lower())
        )

    # Put groups with problems first.
    return sorted(groups.values(), key=lambda g: (-g["offline"], g["name"].lower()))


def latency_history(device_id: int, hours: int = 24) -> dict[str, list[Any]]:
    """
    Return latency samples for each target during the period, for charts.

    Hide targets removed from settings; otherwise their old lines would remain
    on the chart for another day after the list changes.
    """
    device = query_one("SELECT id, latency_targets, gateway FROM devices WHERE id = ?", (device_id,))
    active = {t for t, _ in _latency_targets(dict(device))} if device else set()

    rows = query(
        "SELECT target, label, ts, loss, rtt_avg FROM latency_samples "
        "WHERE device_id = ? AND ts > datetime('now', ?) ORDER BY ts",
        (device_id, f"-{max(1, hours)} hours"),
    )
    by_target: dict[str, list[Any]] = {}
    for row in rows:
        if row["target"] not in active:
            continue
        key = f"{row['target']}" + (f" ({row['label']})" if row["label"] else "")
        by_target.setdefault(key, []).append(row)
    return by_target


def metrics_history(device_id: int, hours: int = 24) -> list[Any]:
    """Return the CPU-load and free-memory time series."""
    return query(
        "SELECT ts, cpu_load, free_memory FROM device_metrics "
        "WHERE device_id = ? AND ts > datetime('now', ?) ORDER BY ts",
        (device_id, f"-{max(1, hours)} hours"),
    )


def latency_summary(hours: int = 24, scope: Scope = NO_SCOPE) -> dict[str, list[Any]]:
    """
    Return a latency summary for the monitoring page.

    The result has two distinct parts:

    * ``problems`` — targets that respond but have packet loss or high latency.
      These indicate actual link degradation.
    * ``mute`` — targets that have **never** responded. This is not a network
      problem; the address simply does not answer ICMP, which is common for
      provider gateways. Do not mix them with the first group: constant 100%
      packet loss would obscure real problems.
    """
    rows = query(
        "SELECT s.device_id, d.name AS device_name, d.host, s.target, s.label, "
        "       COUNT(*) AS samples, "
        "       SUM(CASE WHEN s.received > 0 THEN 1 ELSE 0 END) AS answered, "
        "       ROUND(AVG(s.rtt_avg), 1) AS rtt, "
        "       ROUND(MAX(s.rtt_avg), 1) AS rtt_max, "
        "       ROUND(AVG(s.loss), 1) AS loss "
        "FROM latency_samples s JOIN devices d ON d.id = s.device_id "
        f"WHERE s.ts > datetime('now', ?) AND s.error = ''{scope[0]} "
        "GROUP BY s.device_id, s.target",
        (f"-{max(1, hours)} hours", *scope[1]),
    )

    # Hide samples for targets no longer present in settings. Otherwise, after
    # LATENCY_TARGETS changes or gateway pinging is disabled, old rows would
    # remain until the period ends and make it look as if the setting had not
    # taken effect.
    active = _configured_targets()
    result: list[dict[str, Any]] = []
    for row in rows:
        key = (row["device_id"], row["target"])
        if key not in active:
            continue
        item = dict(row)
        item["label"] = active[key]      # Use the current configured label, not a stale sample.
        result.append(item)

    problems = [r for r in result if r["answered"]]
    mute = [r for r in result if not r["answered"]]

    # Show every device instead of only the "worst N": the table can be sorted
    # by clicking, and silently omitting half the fleet would be confusing.
    problems.sort(key=lambda r: (-(r["loss"] or 0), -(r["rtt"] or 0)))
    mute.sort(key=lambda r: (r["device_name"] or "").lower())
    return {"problems": problems, "mute": mute}


def _configured_targets() -> dict[tuple[int, str], str]:
    """
    Return configured ping targets as (device, address) -> label mappings.

    This filters report samples for targets removed from configuration and
    supplies the current label. Read labels from settings rather than samples:
    older samples may predate labels, which would make the same address appear
    differently in the table.
    """
    result: dict[tuple[int, str], str] = {}
    for device in query(
        "SELECT id, latency_targets, gateway FROM devices WHERE enabled = 1"
    ):
        for target, label in _latency_targets(dict(device)):
            result[(device["id"], target)] = label
    return result


def device_timeline(device_id: int, limit: int = 60) -> list[dict[str, Any]]:
    """
    Return a unified timeline for one device.

    Combine status changes, completed operations, and backups in one feed so,
    for example, it is easy to see whether outages began after an update.
    """
    entries: list[dict[str, Any]] = []

    for row in query(
        "SELECT status, reason, downtime, ts FROM status_events WHERE device_id = ? "
        "ORDER BY id DESC LIMIT ?", (device_id, limit)
    ):
        entries.append({
            "ts": row["ts"],
            "kind": "status",
            "status": row["status"],
            "title": "Device came back" if row["status"] == "online" else "Device unreachable",
            "details": row["reason"] or "",
            "downtime": row["downtime"],
        })

    for row in query(
        "SELECT ji.status, ji.result, ji.finished_at, j.action_label, j.username "
        "FROM job_items ji JOIN jobs j ON j.id = ji.job_id "
        "WHERE ji.device_id = ? AND ji.finished_at IS NOT NULL "
        "ORDER BY ji.id DESC LIMIT ?", (device_id, limit)
    ):
        entries.append({
            "ts": row["finished_at"],
            "kind": "job",
            "status": row["status"],
            "title": row["action_label"],
            "details": row["result"] or "",
            "who": row["username"],
        })

    for row in query(
        "SELECT kind, filename, size, created_at FROM backups WHERE device_id = ? "
        "ORDER BY id DESC LIMIT ?", (device_id, limit)
    ):
        entries.append({
            "ts": row["created_at"],
            "kind": "backup",
            "status": "ok",
            "title": "Backup taken" + (" (binary)" if row["kind"] == "binary" else " (export)"),
            "details": str(row["filename"]).split("/")[-1],
        })

    entries.sort(key=lambda e: str(e["ts"] or ""), reverse=True)
    return entries[:limit]


def flapping_devices(hours: int = 24, min_events: int = 4,
                     scope: Scope = NO_SCOPE, limit: int = 10) -> list[Any]:
    """
    Return devices with the most status changes during the last day.

    This helps distinguish a flapping link from failed equipment.
    """
    return query(
        "SELECT device_id, device_name, device_host, COUNT(*) AS events, "
        "SUM(short) AS flaps "
        "FROM status_events WHERE ts > datetime('now', ?) "
        + (f"AND device_id IN (SELECT d.id FROM devices d WHERE 1=1{scope[0]}) " if scope[0] else "")
        + "GROUP BY device_id HAVING events >= ? ORDER BY events DESC LIMIT ?",
        (f"-{hours} hours", *scope[1], min_events, limit),
    )
