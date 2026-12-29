# Development

For end-user operation, see the [Operator guide](operator-guide.md). For
installation and configuration, see [Deployment and configuration](deployment.md).

## Tests

Tests use `tests/fake_router.py`; no physical router is required for the normal
suite. Install development dependencies and run:

```bash
pip install -r requirements-dev.txt
./check.sh
./check.sh --all
```

The second command includes tests marked slow. For manual pytest runs, isolate
`DATA_DIR` and disable dotenv loading so tests cannot touch real panel data:

`check.sh` uses pytest-xdist with automatic worker selection by default. Set
`CHECK_WORKERS` to a worker count to control parallelism, or to `0` to run
serially.

```bash
test_data=$(mktemp -d)
PYTHON_DOTENV_DISABLED=1 DATA_DIR="$test_data" MONITOR_ENABLED=0 \
    pytest -q
```

## Project structure

| Path | Responsibility |
|---|---|
| `app/main.py` | Startup, middleware, and route setup. |
| `app/database.py` | SQLite schema and data access. |
| `app/routes/` | HTTP routes. |
| `app/actions.py` | Registered bulk actions. |
| `app/worker.py`, `app/monitor.py` | Background jobs and monitoring. |
| `app/locales/`, `app/i18n.py` | Interface translations. |
| `templates/`, `static/` | Jinja templates, CSS, and plain JavaScript. |
| `tests/` | Pytest suite and fake RouterOS services. |

The app uses English as the source language and Italian as the additional
locale. Add translations to `app/locales/it.json`; `./check.sh` checks coverage.

## Add a bulk action

Register the action in `app/actions.py`; the panel builds its form and invokes
the function:

```python
@register(
    name="disable_wifi",
    label="Disable Wi-Fi",
    description="Disables all wireless interfaces",
    dangerous=True,
    params=[ActionParam("band", "Band", "select",
                        options=[("all", "All"), ("2ghz", "2.4 GHz")])],
)
def act_disable_wifi(mt, device, params):
    for iface in mt.cmd("/interface/wireless/print"):
        mt.cmd("/interface/wireless/set",
               **{".id": iface[".id"], "disabled": "yes"})
    return "Wi-Fi disabled"
```

Use `mt.cmd()` for RouterOS commands, `mt.cmd_fire_and_forget()` for commands
that end the connection, and `DeviceError` for a readable per-device failure.
Write interface text in English and add Italian translations.

## Compare the fake router with real hardware

`tools/reality_check.py` compares response fields from a real device with the
test stub; it does not compare values. Use a non-destructive account:

```bash
ROUTER_HOST=10.0.0.1 ROUTER_USER=tikpilot ROUTER_PASSWORD=secret \
    python tools/reality_check.py
python tools/reality_check.py --all check-fleet.txt
```

The tool restricts commands to read-only `print`, `monitor`, and `export`.
Reports do not display or store decrypted passwords.
