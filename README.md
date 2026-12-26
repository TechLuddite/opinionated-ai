# Opinionated AI

![License: MIT](docs/badges/license-mit.svg)
![Python: 3.11+ stdlib](docs/badges/python-stdlib.svg)
![Desktop: Qt 6 Quick](docs/badges/qt6-quick.svg)
![Storage: SQLite WAL + FTS5](docs/badges/sqlite-wal-fts5.svg)

Opinionated AI manages dual-database agent knowledge packs (`upstream.db` plus `local.db`), four-tier installed skill audits across coding agents, read-only observed skill mirrors with drift detection, and reversible skill cleanup. Upstream troubleshooting corpora and skill documents stay immutable in `upstream.db`, while machine-specific overrides, environment notes, and device logs live separately in writable `local.db`.

## Why Opinionated AI?

AI coding agents discover installed `SKILL.md` metadata at startup or skill enumeration time. Keeping dozens of standalone skills installed across agent directories increases frontmatter overhead and mixes upstream updates with local customizations when files are edited in place.

Opinionated AI separates storage into two SQLite FTS5 databases per pack:

1. **Immutable `upstream.db`**: Stores validated troubleshooting records, indexed skill documents, and embedded assets in read-only `DELETE` journal mode (`mode=ro&immutable=1`). Companion docs and full records stay indexed behind one or more compact action-card router skills instead of keeping every standalone skill directory installed.
2. **Writable `local.db`**: Stores local `override`, `device`, `env`, and `logbook` entries in WAL mode with optimistic concurrency checks and `flock` advisory file locking (`local.lock`). Local overrides attach to upstream records or observed skills without modifying upstream databases or vendor skill trees, and surface ahead of upstream results during search.

## Desktop Application

The C++17 and Qt 6 Quick desktop application ([app/README.md](app/README.md)) provides four views backed by SQLite search (FTS5 for corpus records, substring metadata matching for skills and assets), live Omarchy theme and Hyprland corner integration, Markdown and syntax-highlighted code rendering, and a multi-pack SQLite registry (`registry.db`).

### Upstream Browser & Markdown Rendering

Inspect read-only corpus records, companion skills, and bundled assets with FTS5 corpus search, rendered Markdown tables, syntax-highlighted fenced blocks, and cross-linked local overrides.

![Upstream browser with Markdown and syntax-highlighted code blocks](docs/screenshots/upstream-markdown.png)

### Local Overrides & SQLite Editor

Create linked overrides, cloned troubleshooting records, environment entries, device notes, and logbook entries stored atomically in `local.db` without altering upstream databases.

![Local SQLite override editor with optimistic concurrency protection](docs/screenshots/local-overrides.png)

### Four-Tier Installed Skills Audit

Scan installed skill directories across user coding agents and estimate frontmatter and total token overhead heuristically (4 bytes per token) across active locations versus reclaimable standalone skills.

![Four-tier installed skill audit and token breakdown](docs/screenshots/skills-audit.png)

### Observed Mirror & Drift Diff Review

Index read-only snapshots of vendor built-ins, OS stock symlinks, plugins, and standalone skills into the headless `installed-skills` pack, attach SQLite overrides without mutating external trees, and review drift summaries for added or removed skills plus colorized unified diffs whenever modified Markdown skill files change on disk.

![Observed skill drift diff viewer with override review alerts](docs/screenshots/observed-drift.png)

## Skill Classification Tiers

`skillpack/audit.py` inspects agent skill directories read-only and classifies each resolved real directory (`SKILL.md` must be a regular file, otherwise it is classified as `broken-symlink`) in precedence order: `managed-opinionated`, then `os-stock`, then `plugin-managed` or `vendor-builtin`, and otherwise `user-actionable`:

| Tier | Source | Mutability | Cleanup Eligibility |
| --- | --- | --- | --- |
| `managed-opinionated` | Symlinked or rooted inside a pack `pack_root` registered in `registry.db` | Read-only on disk (customizable via `local.db` overrides) | Not eligible |
| `os-stock` | Resolved path inside an OS-managed stock prefix (symlinked or direct) | Excluded from import by default, `--include-os-stock` allows importing symlinks or direct directories | Excluded by default, `--include-os-stock` enables unlinking matching symlinks or moving matching direct directories (unless extra files or warnings exist) |
| `plugin-managed` / `vendor-builtin` | Resolved path inside synced plugin directories or built-in agent skill trees | Read-only, mirrored into `installed-skills` for `local.db` overrides | Never displaced |
| `user-actionable` | Standalone user skill directory not matched above | Mutable and importable into a custom user pack | Eligible when Markdown tree matches an imported pack skill (real directories with extra non-Markdown files or warnings are excluded, symlinks are unlinked) |

## Prerequisites

- **OS & Runtime Tools**: Linux (`/proc/self/fd` descriptor checks in the desktop backend), Bash, Git, Python 3.11 or newer (standard library only, zero external Python packages), and SQLite 3 with FTS5 (`unicode61` tokenizer).
- **Build toolchain**: CMake 3.21 or newer and a C++17 compiler (`g++` or `clang++`, with `ninja` used automatically by `app/bin/build` when installed).
- **Qt 6**: Qt 6.9 or newer (`backend.cpp` pins `QChar::Unicode_14_0` for cross-runtime parity across Python 3.11+ and Qt 6.9+, CI targets Qt 6.9 through 6.12, verified locally on Qt 6.12.1) with components `Core`, `Gui`, `Network`, `Qml`, `Quick`, `QuickControls2`, `DBus`, `Sql`, and `Test`, plus the Qt SQLite driver and Qt Quick Controls / Layouts / Templates QML runtime modules.
- **Optional integrations**: Omarchy theme and Hyprland shell environment (`~/.local/state/omarchy/current/theme/colors.toml`, `theme/shell.toml`, and `hyprctl`) for live palette, font, and corner radius matching, and Luddite Scout (`scout`) for pre-flight security checks before importing standalone skills.

## Architecture & Repository Layout

- **Dual-DB Runtime (`skillpack/engine.py`, `skillpack/build_upstream.py`, `skillpack/render_pack.py`)**: Builds staged, atomically published read-only `upstream.db` SQLite databases with FTS5 virtual tables alongside writable WAL-mode `local.db` databases serialized via `flock` advisory file locks (`local.lock`). See [skillpack/README.md](skillpack/README.md).
- **Skill Audit & Observed Mirror (`skillpack/audit.py`)**: Classifies installed skills into four tiers, builds the headless `installed-skills` observed mirror, detects drift against `snapshot-manifest.json`, imported sources, and displaced slots, scaffolds custom packs, and performs reversible displacement or thin-stub cleanup and restore.
- **Agent Memory Audit & Reader (`skillpack/memory_audit.py`)**: Scans out-of-repo agent memory stores read-only (Markdown and `mode=ro` SQLite), decodes project paths, flags orphaned memories, audits allowlisted memory toggles, runs tiered sensitive-data lint without emitting raw secrets, performs reversible Markdown purge/restore, promotes entries to `local.db`, and exports redacted Markdown.
- **Desktop App (`app/`)**: C++17 and Qt 6 Quick interface using `python3 -I` for `skillpack/audit.py` operations, path and symlink validation, English and Danish translations (`en.json`, `da.json`), and keyboard navigation (`1`/`2`/`3`/`4`, `/`, `Ctrl+K`, `Ctrl+N`, `Ctrl+S`). See [app/README.md](app/README.md).
- **Omarchy Shell Plugin (`plugin/`)**: Companion QML bar widget (`io.github.techluddite.opinionated`) tracking registered pack health and upstream update status from `registry.db`. See [plugin/README.md](plugin/README.md).
- **Schemas (`schema/`)**: JSON Schemas for `skill-pack.schema.json` and `corpus-record.schema.json`.

```text
opinionated-ai/
├── .github/workflows/  # CI workflow (Python 3.11-3.15 unittest matrix, Qt 6.9-6.12 offscreen build/test matrix, diff check)
├── app/                # C++17 + Qt 6 Quick desktop application and offscreen tests
├── docs/
│   ├── badges/         # Local SVG badges
│   └── screenshots/    # Synthetic offscreen UI screenshots
├── plugin/             # Omarchy shell bar widget
├── schema/             # JSON Schemas for packs and corpus records
├── skillpack/          # Stdlib Python CLI, builder, renderer, and skill auditor
└── tests/              # Python unittest suite (runtime, plugin, and skill audit)
```

## Quickstart

### Build and Install the Desktop App

```bash
./app/bin/build
./app/build/opinionated
```

Install the binary, desktop entry, icon, and companion `skillpack` Python modules under `~/.local`:

```bash
cmake --install app/build --prefix ~/.local
```

Launch directly on a specific pack or tab:

```bash
opinionated --pack "my-pack" --tab upstream
opinionated --tab audit
opinionated --tab drift
```

### Audit Installed Skills and Observed Mirror from CLI

```bash
# 1. Estimate frontmatter and total tokens across installed agent skill roots
python3 -m skillpack.audit audit --json

# 2. Preview, then mirror observed skills into the headless installed-skills dual-DB pack
python3 -m skillpack.audit sync-observed
python3 -m skillpack.audit sync-observed --apply

# 3. Diff live installed Markdown snapshots against snapshot-manifest.json
python3 -m skillpack.audit diff-observed --json

# 4. Initialize a custom user pack, preview importing a skill (read source_sha256 from JSON), and apply
python3 -m skillpack.audit pack-init my-tools --name "My Tools"
python3 -m skillpack.audit import-skill ~/.agents/skills/example-skill --pack my-tools --json
python3 -m skillpack.audit import-skill ~/.agents/skills/example-skill --pack my-tools --apply --expected-source-sha256 "$SOURCE_SHA256"

# 5. Preview cleanup (read plan_sha256), apply with --json (returns manifest_path), then restore if needed
python3 -m skillpack.audit cleanup --pack my-tools --json
python3 -m skillpack.audit cleanup --pack my-tools --apply --expected-plan-sha256 "$PLAN_SHA256" --json
python3 -m skillpack.audit restore "$MANIFEST_PATH"
```

### Create a Custom Pack (`pack.json` + `render_pack.py`)

For full source-controlled packs with routers, embedded assets, and a corpus (`problems.jsonl` and `categories.json`), define a `pack.json` validated against `schema/skill-pack.schema.json` and render the pack alongside its `upstream.db`:

```bash
python3 skillpack/render_pack.py \
  --pack path/to/pack.json \
  --out path/to/output-pack \
  --build-db \
  --corpus path/to/problems.jsonl \
  --categories path/to/categories.json \
  --skills-dir path/to/skills
```

See [skillpack/README.md](skillpack/README.md) for the full `pack.json` schema fields and CLI subcommands.

## Security Model Summary

- **Fail-closed `registry.db` validation**: Both `skillpack` and the C++ backend inspect `registry.db` tables, indexes, primary keys, and column schemas before enabling WAL or executing writes, rejecting unexpected SQLite objects. Registry reads in the Python engine and pack loading in the desktop backend reject relative stored `upstream_db` or `local_db` paths, and registry reads, loads, and registration reject aliased database files across `upstream.db`, `local.db`, and `registry.db`.
- **Symlink and traversal defenses**: Critical file and directory operations open handles with `O_NOFOLLOW` and `O_DIRECTORY`, reject hardlinked asset inputs, verify script ownership and permissions before execution, and validate relative asset and backup paths against traversal.
- **Isolated Python for audit calls**: The desktop backend removes seven `PYTHON*` override environment variables (`PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONINSPECT`, `PYTHONUSERBASE`, `PYTHONEXECUTABLE`, `PYTHONOPTIMIZE`) and invokes `skillpack/audit.py` using `python3 -I` (whose `-I` flag ignores `PYTHON*` environment variables and user site-packages). Registered pack maintenance CLIs execute directly via `#!/usr/bin/env python3` after ownership, permission, and symlink checks.
- **Dry-run defaults and optional CLI digest pins**: `sync-observed`, `import-skill`, and `cleanup` default to read-only dry-run previews unless `--apply` is passed (`pack-init` and `restore` execute directly). The desktop app automatically enforces preview `source_sha256` and `plan_sha256` digests, and the CLI enforces `--expected-source-sha256` and `--expected-plan-sha256` during `--apply` when supplied. `import-skill` runs Luddite Scout when a `scout` binary is available unless `--skip-scout` is passed, or reports `unavailable` when no `scout` binary is installed.

## Testing

Run the Python unittest suite (zero network, standard library only):

```bash
bash tests/run.sh
```

Build and run the Qt 6 C++ and QML offscreen test suite (run separately from the Python suite so CPU timing checks stay deterministic):

```bash
(cd app && ./bin/test -V)
```

## Documentation & Governance

- [app/README.md](app/README.md): Desktop application views, CLI flags, Markdown highlighting, and shortcuts.
- [skillpack/README.md](skillpack/README.md): Dual-DB runtime invariants, `pack.json` configuration, and `audit.py` CLI reference.
- [plugin/README.md](plugin/README.md): Omarchy shell bar widget installation and behavior.
- [CHANGELOG.md](CHANGELOG.md): Release notes and component history.
- [CONTRIBUTING.md](CONTRIBUTING.md): Development workflow, translation parity checks, and test requirements.
- [SECURITY.md](SECURITY.md): Security boundaries and private vulnerability reporting policy.
- [LICENSE](LICENSE): MIT License.
