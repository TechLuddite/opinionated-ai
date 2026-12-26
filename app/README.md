# Opinionated AI (Desktop App)

Standalone C++17 and Qt 6 (6.9+) Quick desktop interface for browsing read-only Opinionated AI knowledge packs (`upstream.db`), managing writable local SQLite entries (`local.db`, covering `override`, `device`, `env`, and `logbook`), inspecting four-tier installed skill audits, reviewing observed mirror drift diffs, auditing out-of-repo agent memories, and creating or cleaning up custom user packs.

Follows Omarchy's active theme (`~/.local/state/omarchy/current/theme/colors.toml`, `theme/shell.toml`, light and dark), Hyprland corner rounding, and language settings live (`en.json` and `da.json`), and supports multiple registered dual-DB packs via `~/.local/share/opinionated/registry.db` (auto-discovering packs from `$OPINIONATED_UPSTREAM_DB` and `~/.agents/skills/*/data/upstream.db` on startup when `registry.db` has no registered packs).

## Build, Test, and Install Locally

```sh
(cd app && ./bin/test -V)
cmake --install app/build --prefix ~/.local
```

Launch from the app launcher (`Opinionated AI`) or from a terminal:

```sh
opinionated                        # open default active pack
opinionated --pack "$PACK_ID"      # open a specific registered pack
opinionated --tab upstream         # open directly on Upstream (RO)
opinionated --tab local            # open directly on Local (RW)
opinionated --tab maintenance      # open directly on Maintenance
opinionated --tab audit            # open directly on Skills Audit
opinionated --tab drift            # open directly on Skills Audit -> Observed Drift
opinionated --tab memory           # open directly on Memory Audit & Reader
```

## Views and Features

1. **Upstream (RO) (`1`)**: Search read-only `upstream.db` records ordered as **Skills** (default, with vendor/source, tier badge and filter for observed skill packs, and doc-scope filtering plus metadata and FTS5 section-body search), **Assets** (case-insensitive substring matching for composite `skill/filename` names), and **Corpora** (FTS5 full-text search for corpus records). List and document panes use `UiWheelScroll` for accelerated touchpad scrolling and kinetic mouse wheel coasting. Toggle between Rendered and Raw views for Markdown tables, blockquotes, links, and syntax-highlighted fenced code blocks (supporting shell, Python, C/C++, QML, JS/TS, Go, Rust, SQL, JSON/JSONC, YAML/TOML/INI/Hyprland configs, unified diffs, markup, and CSS), and create linked overrides, clones, or notes directly into `local.db`.
2. **Local (RW) (`2`)**: Create, edit, archive, restore, and delete `override`, `device`, `env`, and `logbook` entries in `local.db` with optimistic concurrency checks, Markdown preview, and `source_slug` linking back to upstream or observed entries.
3. **Maintenance (`3`)**: Inspect pack integrity and SHA-256 digests, refresh the host device snapshot, run upstream update checks and rebuilds, install skill routers, register existing packs, and unregister packs from `registry.db`.
4. **Skills Audit (`4`)**:
   - **Skills sub-tab**: Scans installed agent skill roots read-only across `managed-opinionated`, `user-actionable`, `os-stock`, and `plugin-managed` / `vendor-builtin` tiers, creates custom user packs (`+ New Pack`), and previews Luddite Scout checks and imports standalone skills (`Import Skill to Pack`, automatically passing `source_sha256` on apply).
   - **Observed Drift sub-tab**: Syncs read-only snapshots into the headless `installed-skills` pack, compares live installed Markdown skill trees against `snapshot-manifest.json`, lists summary entries for added or removed skills, highlights active overrides needing review, and displays colorized unified diffs per changed file for modified skills.
   - **Cleanup sub-tab**: Previews reversible displacement or thin real-directory stub replacement plans, applies cleanup with verified `plan_sha256` digests to create a backup `manifest.json`, and restores displaced backups (`Restore Last Batch`).
5. **Memory (`5`)**:
   - **Reader sub-tab**: Scans installed agent memory stores read-only (Markdown memories and internal SQLite stores opened `mode=ro`), groups entries by project path (highlighting orphaned paths), surfaces tiered sensitive-data lint counts without exposing raw secret text, renders Markdown bodies, promotes entries to `local.db`, copies redacted Markdown, and stages Markdown files for reversible purge.
   - **Toggles & Storage sub-tab**: Reports allowlisted memory toggle status, controlling config file/key, disable instructions, and shallow storage inventories per agent.
   - **Purge sub-tab**: Previews reversible Markdown purge plans (`plan_sha256`), moves staged files into `purged-memories/` with a restore manifest, and restores purged batches.

## Keyboard Shortcuts

| Key | Action |
| --- | --- |
| `1` / `2` / `3` / `4` / `5` | Switch between Upstream (RO), Local (RW), Maintenance, Skills Audit, and Memory |
| `/` or `Ctrl+K` | Focus the search or audit filter field |
| `Up` / `Down` | Move through the active Upstream or Local list |
| `Ctrl+N` | Create a new local entry |
| `Ctrl+S` | Save the active local entry |
| `Esc` | Cancel a draft or close the compact detail view |
| `?` or `F1` | Show the shortcuts popup |
| `Q` or `Ctrl+Q` | Quit |

See [the repository README](../README.md) for architecture details and [skillpack/README.md](../skillpack/README.md) for CLI engine documentation.
