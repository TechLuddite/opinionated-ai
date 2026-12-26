# Contributing to Opinionated AI

## Development Setup

Opinionated AI uses Python 3.11+ (standard library only) with SQLite 3 FTS5 support for `skillpack/`, `plugin/backend/`, and `tests/`, and C++17 with Qt 6.9+ (`Core`, `Gui`, `Network`, `Qml`, `Quick`, `QuickControls2`, `DBus`, `Sql`, `Test`) and CMake 3.21+ on Linux for `app/`.

## Core Invariants

- **Pack-agnostic repository**: Keep `skillpack/`, `app/`, `plugin/`, `schema/`, `tests/`, and all documentation free of domain-specific pack names, hostnames, emails, and real user skill paths (preserving existing backward-compatibility identifiers such as the `io.github.techluddite.opinionated` plugin module ID).
- **Zero external Python runtime dependencies**: `skillpack/` and `plugin/backend/` must run with the Python 3 standard library only so isolated `python3 -I` subprocess calls work without virtual environments.
- **Fail-closed safety and dry-run defaults**: Mutating `skillpack.audit` and `skillpack.memory_audit` workflows (`sync-observed`, `import-skill`, `cleanup`, `purge`) must default to dry-run previews unless `--apply` is explicitly provided, `memory_audit.py` must open agent SQLite stores read-only (`mode=ro`) without emitting raw secret values in lint or export output, and file or SQLite boundary checks must reject symlinks, hardlinks, relative registry paths, and aliased databases.
- **Localization parity**: Every `qsTr(...)` string in `app/src/` must have matching keys in both [app/src/i18n/en.json](app/src/i18n/en.json) and [app/src/i18n/da.json](app/src/i18n/da.json), and every plugin string key must match across [plugin/i18n/en.json](plugin/i18n/en.json) and [plugin/i18n/da.json](plugin/i18n/da.json).

## Testing and Verification

Run the Python and Qt test suites sequentially from the repository root (never concurrently, so CPU timing assertions stay deterministic):

```bash
# 1. Python standard-library suite
bash tests/run.sh

# 2. C++17 and Qt 6 QML offscreen suite
(cd app && ./bin/test -V)

# 3. Whitespace and patch hygiene check
git diff --check

# 4. Localization key parity check
python3 -c '
import json
from pathlib import Path
for en, da in [
    ("app/src/i18n/en.json", "app/src/i18n/da.json"),
    ("plugin/i18n/en.json", "plugin/i18n/da.json"),
]:
    diff = set(json.loads(Path(en).read_text())) ^ set(json.loads(Path(da).read_text()))
    assert not diff, f"i18n key mismatch in {en} vs {da}: {diff}"
print("i18n parity OK")
'
```

## Branch and Pull Request Workflow

1. Create a focused branch from `main`.
2. Keep changes scoped to the task and preserve existing docstrings and comments unrelated to your change.
3. Run `bash tests/run.sh`, `(cd app && ./bin/test -V)`, `git diff --check`, and the localization parity check after your final edit.
4. Open a pull request against `main` summarizing the behavior change and observed test results.
