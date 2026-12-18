# Opinionated AI

![License: MIT](docs/badges/license-mit.svg)
![Python: 3.11+ stdlib](docs/badges/python-stdlib.svg)
![Desktop: Qt 6 Quick](docs/badges/qt6-quick.svg)
![Storage: SQLite WAL + FTS5](docs/badges/sqlite-wal-fts5.svg)

Opinionated AI manages dual-database agent knowledge packs (`upstream.db` plus `local.db`), installed skill audits across agent harnesses, read-only observed skill mirrors with drift detection, and reversible skill cleanup. Upstream troubleshooting corpora and skill documents remain immutable in `upstream.db`, while machine-specific overrides, environment notes, and device logs live separately in writable `local.db`.

## Desktop Application

The Qt 6 Quick desktop application (`app/`) provides four views backed by SQLite FTS5 search, live Omarchy theme integration, Markdown and diff syntax highlighting, and a multi-pack registry (`registry.db`).

### Upstream Browser & Markdown Rendering

Inspect read-only corpus records, companion skills, and bundled assets with FTS5 search, rendered Markdown tables, syntax-highlighted fenced blocks, and cross-linked local overrides.

![Upstream browser with Markdown and syntax-highlighted code blocks](docs/screenshots/upstream-markdown.png)

### Local Overrides & SQLite Editor

Create linked overrides, cloned troubleshooting records, environment entries, device notes, and logbook entries stored atomically in `local.db` without altering upstream databases.

![Local SQLite override editor with optimistic concurrency protection](docs/screenshots/local-overrides.png)

### Four-Tier Installed Skills Audit

Scan installed harness directories across user agents and measure active-session frontmatter token overhead versus reclaimable standalone skills.

![Four-tier installed skill audit and token breakdown](docs/screenshots/skills-audit.png)

### Observed Mirror & Drift Diff Review

Index read-only snapshots of vendor built-ins, OS stock symlinks, plugins, and standalone skills into the headless `installed-skills` pack, attach SQLite overrides without mutating external trees, and review colorized unified diffs whenever upstream harness skills change on disk.

![Observed skill drift diff viewer with override review alerts](docs/screenshots/observed-drift.png)

## Architecture

- **Dual-DB Runtime (`skillpack/engine.py`, `skillpack/build_upstream.py`, `skillpack/render_pack.py`)**: Builds reproducible read-only `upstream.db` SQLite databases with FTS5 virtual tables alongside writable WAL-mode `local.db` databases serialized via advisory directory locks.
- **Skill Audit & Observed Mirror (`skillpack/audit.py`)**: Classifies installed skills into four tiers (`managed-opinionated`, `user-actionable`, `os-stock`, and `plugin-managed` or `vendor-builtin`), builds the headless `installed-skills` observed mirror, detects drift against `snapshot-manifest.json`, scaffolds custom packs, and performs reversible backup-manifest cleanup and restore.
- **Desktop App (`app/`)**: C++17 and Qt 6 Quick interface using isolated `python3 -I` subprocess invocations, strict path and symlink validation, localized catalogs (`en.json`, `da.json`), and keyboard navigation (`1`/`2`/`3`/`4`, `/`, `Ctrl+K`, `Ctrl+N`, `Ctrl+S`).
- **Omarchy Shell Plugin (`plugin/`)**: Companion QML bar widget (`io.github.techluddite.opinionated`) tracking registered pack health and upstream update status from `registry.db`.
- **Schemas (`schema/`)**: JSON Schemas for `skill-pack.schema.json` and `corpus-record.schema.json`.

## Repository Layout

```text
opinionated-ai/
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

### Build and Run the Desktop App

```bash
./app/bin/build
./app/build/opinionated
```

Install the binary, desktop entry, icon, and companion `skillpack` Python modules under `~/.local`:

```bash
cmake --install app/build --prefix ~/.local
```

Start directly on a specific pack or tab:

```bash
opinionated --pack my-pack --tab upstream
opinionated --tab audit
```

### Audit Installed Skills and Observed Mirror from CLI

```bash
# 1. Measure active-session frontmatter and total tokens across installed agent roots
python3 -m skillpack.audit audit

# 2. Mirror observed harness skills into the headless installed-skills dual-DB pack
python3 -m skillpack.audit sync-observed --apply

# 3. Diff live installed skills against the snapshot and flag overrides needing review
python3 -m skillpack.audit diff-observed

# 4. Initialize a custom user pack, preview importing a skill, and apply once verified
python3 -m skillpack.audit pack-init my-tools --name "My Tools"
python3 -m skillpack.audit import-skill ~/.claude/skills/example-skill --pack my-tools
python3 -m skillpack.audit import-skill ~/.claude/skills/example-skill --pack my-tools --apply

# 5. Preview cleanup, apply to create a manifest, then restore if needed
python3 -m skillpack.audit cleanup --pack my-tools
python3 -m skillpack.audit cleanup --pack my-tools --apply
python3 -m skillpack.audit restore "$HOME/.local/share/opinionated/displaced/<timestamp>-my-tools/manifest.json"
```

See [skillpack/README.md](skillpack/README.md) for the core engine documentation (`python3 -m skillpack.audit <subcommand> --help` prints flags for each subcommand) and [plugin/README.md](plugin/README.md) for bar widget setup.

## Testing

Run the full Python test suite:

```bash
bash tests/run.sh
```

Build and run the Qt 6 C++ and QML offscreen test suite:

```bash
cd app && ./bin/test -V
```

## License

Released under the [MIT License](LICENSE).
