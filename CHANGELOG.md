# Changelog

All notable changes to Opinionated AI are documented in this file.

## [0.1.0]

### Added

- **Dual-database pack runtime (`skillpack/`)**:
  - `skillpack/build_upstream.py`: Builds staged, atomically published read-only SQLite `upstream.db` databases (`DELETE` journal mode, `mode=ro&immutable=1`) with FTS5 full-text search, strict `corpus-record.schema.json` validation, sibling Markdown link rewriting, declarative `retool_rules`, and verified asset embedding.
  - `skillpack/render_pack.py`: Renders pack-agnostic `SKILL.md` routers, `install.sh` installers with `.displaced` and `.routers` tracking, `.skillpack-manifest.json` pruning, optional Luddite Scout SHA-256 pinning, and standalone Python 3 stdlib pack CLIs.
  - `skillpack/engine.py`: Manages writable WAL-mode `local.db` databases (`override`, `device`, `env`, and `logbook` entries with `source_slug` links and `flock` advisory locking on `local.lock`) plus the SQLite `registry.db` multi-pack registry.
- **Four-tier skill audit, observed mirror, import, and cleanup (`skillpack/audit.py`)**:
  - Read-only scanner classifying installed agent skills into `managed-opinionated`, `user-actionable`, `os-stock`, and `plugin-managed` or `vendor-builtin` tiers with heuristic frontmatter and total token accounting.
  - Headless `installed-skills` observed mirror (`sync-observed`) and live-versus-snapshot diffing (`diff-observed`) with override review alerts.
  - Custom user pack scaffolding (`pack-init`), skill importing (`import-skill` with Luddite Scout pre-flight when installed and optional CLI `--expected-source-sha256` digest check), reversible backup-manifest displacement (`cleanup` with optional CLI `--expected-plan-sha256` digest check), and restore (`restore`).
- **Qt 6 Quick desktop application (`app/`)**:
  - Four-view interface (`1` Upstream RO, `2` Local RW, `3` Maintenance, `4` Skills Audit with `Skills`, `Observed Drift`, and `Cleanup` sub-tabs) with `--pack` and `--tab` startup flags.
  - Rendered Markdown view with tables, blockquotes, links, and syntax-highlighted code blocks alongside a Raw view toggle.
  - Live Omarchy theme (`colors.toml`, `shell.toml`), Hyprland corner rounding (`hyprctl`), and English and Danish localization (`en.json`, `da.json`).
  - Offscreen C++ and QML test suite (`app/tests/opinionated_tests.cpp`).
- **Omarchy shell bar widget (`plugin/`)**:
  - Companion `io.github.techluddite.opinionated` QML widget monitoring registered pack health, opt-in upstream update checks stored in `plugin-prefs.db`, and direct app launching.
- **Schemas and test suite (`schema/`, `tests/`)**:
  - JSON Schemas for `skill-pack.schema.json` and `corpus-record.schema.json`, plus Python standard-library unit tests covering the runtime, plugin backend, and skill audit engine.
