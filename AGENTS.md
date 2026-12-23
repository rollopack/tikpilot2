# Agent instructions

## Project

Tikpilot² is a self-hosted FastAPI application for managing MikroTik routers.
It runs as a single Python process, uses SQLite directly, and has a Jinja2
interface with plain JavaScript and CSS.

## Production installation

- The production installation on `webdev` is
  `/mnt/server/Progetti/Mikrotik/tikpilot2`.
- Treat its configured `DATA_DIR` as live production data. Keep tests isolated
  from it as described below.

## Repository map

- `app/main.py`: application entry point, lifespan, middleware, and route setup.
- `app/routes/`: HTTP routes; `app/` also contains domain services and workers.
- `app/database.py`: SQLite access and schema.
- `templates/`, `static/`: Jinja2 pages and browser assets. There is no frontend
  build step.
- `app/locales/`, `app/i18n.py`: current localization behavior and catalogs.
- `tests/`: pytest suite and the fake RouterOS/FTP/SSH services.

## Workflow

- For behavior, data, API, authorization, routing, or accessibility changes,
  add a regression test before the fix. Preserve existing API response shapes
  and backward compatibility unless the request explicitly changes them.
- Prefer a focused test run while iterating, then run the full checks before
  handoff when practical.
- When development needs exploratory or temporary tests, put them in a
  branch-specific test file rather than growing a shared test module such as
  `tests/test_app.py`. Before finalizing the branch, remove development-only
  tests and keep only tests that protect accepted behavior, security,
  compatibility, or other lasting requirements. Do not remove unrelated
  existing tests.

## Plans and TODO

- Project plans and backlog live in `plan/`. Add or update project TODOs in
  `plan/tikpilot-TODO.md`; do not create a separate root `TODO.md`.

## Development and verification

Run commands from the repository root:

For debugging and manual test runs in this environment, use
`/home/rollopack/.venvs/tikpilot/bin/python` rather than the system Python.
Keep `DATA_DIR` isolated and set `MONITOR_ENABLED=0`.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

./check.sh                 # fast checks; skips tests marked slow
./check.sh --all           # full pytest suite, including real-time waits
/home/rollopack/.venvs/tikpilot/bin/python -m pytest -q tests/test_app.py::test_name
```

`./check.sh` uses a temporary `DATA_DIR`, disables loading `.env`, and turns off
the monitor for tests. The full suite is also run in CI on Python 3.10, 3.12,
and 3.13. Tests use `tests/fake_router.py`; a physical router is not required.

When running tests manually, keep `DATA_DIR` isolated and set
`MONITOR_ENABLED=0`; never point tests at a live or valuable database. Some
settings are read when `app.config` is imported.

## Data and security boundaries

- The runtime database and router backups live under `DATA_DIR` (default:
  `data/`). Device passwords are encrypted with a persisted key. Treat the
  database, keys, `.env`, and panel archives as sensitive.
- Never log or expose router credentials or key material. Do not place secrets
  in templates, browser code, tests, or documentation.
- Panel archives can include sensitive configuration. Tests for archive
  contents must use a synthetic code root and temporary data directory, not the
  repository's real `.env` or runtime data.
- Preserve existing device/user text and stored operational history. For
  localization, translate application-authored messages only; do not translate
  arbitrary names, user-entered comments, RouterOS output, or unknown stored
  values.
- Treat SQLite schema and existing data as compatibility surfaces. Any schema
  or persisted-data change needs an explicit migration strategy and regression
  coverage.

## Localization

- `app/i18n.py` defines the current language behavior: English is the source
  language and Italian is the additional selectable language.
- Add current Italian translations to `app/locales/it.json`. Known Russian
  system messages from older installations belong in the non-selectable
  compatibility map `app/legacy_messages.json`; Russian is not an active
  locale.
- Preserve substitution placeholders and dynamic-pattern behavior. Use the
  translation-coverage checks in `./check.sh`.
- Some existing README/contributor guidance may lag behind this migration;
  follow the active code and catalogs for current locale behavior.
- When editing source files, translate Russian code comments and docstrings in
  those files into English. Do not translate test prose or user/device data,
  and respect an active specification that explicitly defers this cleanup.

## Implementation conventions

- Python: 4-space indentation, standard-library conventions, and type hints
  where useful. Comments should explain why, not restate what the code does.
- Keep Jinja templates focused on presentation. Browser code is plain
  JavaScript; avoid adding a framework, bundler, external CDN, or heavyweight
  runtime dependency without an explicit requirement.
- The panel is designed to work without third-party assets or internet access
  at runtime. Preserve that property.

## Development Workflow

1. **Branch**
   - `main`: versione stabile.
   - `feature/*`: nuove funzionalità.
   - `fix/*`: correzioni.
   - Piccole modifiche documentali direttamente su `main`.

2. **Fine del lavoro su un branch**
   - Aggiornare TODO e ROADMAP per riflettere ciò che è stato completato e ciò
     che resta; aggiornare `CHANGELOG.md` e mantenere `VERSION` e
     `app.__version__` sincronizzati.
   - Prima di ogni commit, leggere `VERSION` e proporre un bump patch/minor;
     chiedere approvazione prima di modificare la versione.
   - Eseguire i controlli pertinenti e ispezionare stato e diff, verificando che
     non includano segreti o file estranei.
   - Usare Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`,
     `chore:`) sul branch dedicato.

3. **Merge**
   - Sviluppare e testare sul branch dedicato.
   - Integrare in `main` con `git merge --no-ff`.
   - Verificare il merge, poi eliminare il branch di lavoro.
   - Non effettuare push fino al completamento della release.

4. **Release**
   - Aggiornare `CHANGELOG.md` raggruppando Added, Changed, Fixed e Removed.
   - Aggiornare la versione secondo Semantic Versioning.
   - Push di `main`, creare tag `vX.Y.Z` e pubblicare la GitHub Release.

**Regola:** `main` deve rimanere stabile; ogni release deve essere verificata, documentata e versionata.
