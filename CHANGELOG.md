# Changelog

All notable changes to Opinionated AI are documented in this file.

## [0.1.0]

### Added

- **Dual-database pack runtime (`skillpack/`)**:
  - `skillpack/build_upstream.py`: Builds staged, atomically published read-only SQLite `upstream.db` databases (`DELETE` journal mode, `mode=ro&immutable=1`) with FTS5 full-text search, strict `corpus-record.schema.json` validation, sibling Markdown link rewriting, declarative `retool_rules`, and verified asset embedding.
  - `skillpack/render_pack.py`: Renders pack-agnostic `SKILL.md` routers, `install.sh` installers with `.displaced` and `.routers` tracking, `.skillpack-manifest.json` pruning, optional Luddite Scout SHA-256 pinning, and standalone Python 3 stdlib pack CLIs.
  - `skillpack/engine.py`: Manages writable WAL-mode `local.db` databases (`override`, `device`, `env`, and `logbook` entries with `source_slug` links and `flock` advisory locking on `local.lock`) plus the SQLite `registry.db` multi-pack registry.
- **Four-tier skill audit, observed mirror, drift alerts, import, and cleanup (`skillpack/audit.py`)**:
  - Read-only scanner classifying installed agent skills (including Grok and Hermes roots) into `managed-opinionated`, `user-actionable`, `os-stock`, and `plugin-managed` or `vendor-builtin` tiers with heuristic frontmatter and total token accounting.
  - Headless `installed-skills` observed mirror (`sync-observed`), live-versus-snapshot diffing (`diff-observed`), imported source tracking (`imported-sources.json`), and compact cross-source drift summaries (`drift-summary`) with override review alerts.
  - Custom user pack scaffolding (`pack-init`), skill importing (`import-skill` with Luddite Scout pre-flight when installed and optional CLI `--expected-source-sha256` digest check), reversible backup-manifest displacement or thin real-directory stub replacement (`cleanup --mode {displace,stub}` writing `.opinionated-stub.json`, with optional CLI `--expected-plan-sha256` digest check), and restore (`restore`).
- **Agent memory audit and reader (`skillpack/memory_audit.py`)**:
  - Pure stdlib read-only adapters for Claude, Codex, Grok, Antigravity, OpenCode, Hermes, Copilot, and Cursor memory stores (Markdown files and `mode=ro` SQLite databases).
  - Project-path decoding with orphan detection, allowlisted toggle inspector and storage inventory, tiered sensitive-data lint without emitting raw secrets, reversible Markdown purge and restore (`plan_sha256`), promotion into `local.db`, and redacted Markdown export.
- **Qt 6 Quick desktop application (`app/`)**:
  - Five-view interface (`1` Upstream RO, `2` Local RW, `3` Maintenance, `4` Skills Audit with `Skills`, `Observed Drift`, and `Cleanup` sub-tabs, `5` Memory with `Reader`, `Toggles & Storage`, and `Purge` sub-tabs) with `--pack` and `--tab` startup flags (including `--tab memory`).
  - Upstream RO ordered as `Skills` (default), `Assets`, and `Corpora`, with vendor/source prefix filtering, doc-scope filtering (`All docs`, `SKILL.md only`, `Linked local`), `snapshot-manifest.json`-backed tier badges and tier filtering for observed packs, and FTS5 `skill_sections_fts` body search ranked after metadata matches.
  - Rendered Markdown view with tables, blockquotes, links, and syntax-highlighted code blocks alongside a Raw view toggle, plus `UiWheelScroll` kinetic wheel and touchpad scrolling across list and flickable views.
  - Live Omarchy theme (`colors.toml`, `shell.toml`), Hyprland corner rounding (`hyprctl`), and English and Danish localization (`en.json`, `da.json`).
  - Offscreen C++ and QML test suite (`app/tests/opinionated_tests.cpp`).
- **Omarchy shell bar widget (`plugin/`)**:
  - Companion `io.github.techluddite.opinionated` QML widget monitoring registered pack health, clickable `skills-drift` alert banners, opt-in upstream update checks stored in `plugin-prefs.db`, and direct app launching.
  - Widened `KeyboardPanel` popup (`Style.space(500)`) with wrapping `ColumnLayout` cards and standard outside-click, multi-monitor, and `Escape` dismissal.
- **Schemas and test suite (`schema/`, `tests/`)**:
  - JSON Schemas for `skill-pack.schema.json` and `corpus-record.schema.json`, plus Python standard-library unit tests covering the runtime, plugin backend, skill audit engine, and memory audit engine (`tests/test_memory_audit.py`).
