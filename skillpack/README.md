# skillpack: reusable Opinionated AI skill/router and dual-DB pack engine

`skillpack/` implements the Opinionated AI dual-database skill architecture as a pack-agnostic engine and generator for custom domain skill packs.

## Architecture

A rendered pack pairs one lean core `SKILL.md` with compact task-named action-card routers (`routers/<name>/SKILL.md`), a reversible user `install.sh`, and a zero-dependency Python 3 stdlib CLI (`<skill_name>/scripts/<cli_name>`) backed by two SQLite FTS5 databases and an optional pack registry:

1. `upstream.db` (`<skill_name>/data/upstream.db`, read-only `DELETE` journal mode): rebuilt atomically by `skillpack/build_upstream.py` from `problems.jsonl`, `categories.json`, indexed skill directories, embedded assets, and `pack.json` metadata (`pack_id`, `pack_name`, `pack_description`, `upstream_repo`, `git_commit`, `corpus_sha256`, `expected_routers_json`). Opening with `mode=ro&immutable=1` avoids WAL sidecar files on read-only mounts.
2. `local.db` (`~/.local/share/<local_dir_name>/local.db`, `<ENV_PREFIX>_LOCAL_DIR`, or `OPINIONATED_LOCAL_DIR`): canonical persistent SQLite WAL database (`busy_timeout = 5000`, `0o600` file in `0o700` dir, serialized via `flock` on `local.lock`). Stores `override`, `device`, `env`, and `logbook` rows along with optional `source_slug` and `relation` (`override`, `clone`, `note`) links back to upstream records, plus `local_meta` markers (`schema_version = '2'`, `fts_rowid_synced = '1'`, `storage_mode = 'sqlite'`). When `local.db` is first created or migrated, a pre-existing legacy `local.jsonl` is imported once automatically (tracked by `local_meta['imported_jsonl_sha256']`), whereas an existing canonical SQLite database without that marker ignores `local.jsonl` with a warning. Normal writes never create or modify `local.jsonl`.
3. `registry.db` (`~/.local/share/opinionated/registry.db`, `OPINIONATED_REGISTRY_DB`, or `$XDG_DATA_HOME/opinionated/registry.db`): SQLite WAL pack registry (`packs` table with absolute DB paths, `pack_root`, and `repo_dir`) populated by `<cli_name> register-pack` (enforcing single `pack_id` parity with upstream metadata and non-aliased paths) and automatically invoked by `install.sh` (outside `--dry-run`).

## Design invariants

- Active `override` rows in `local.db` surface first on default `search` and with `--source corpus` or `--source skill` (outside the `--limit` result budget, printing `[OVERRIDE]` lines, while `--source override` queries overrides directly). Named `skill <name>` and upstream `get` commands print `!! ACTIVE LOCAL OVERRIDES` banners ahead of matching results, while bare `skill` lists indexed skills without that banner.
- `get corpus:<slug>` displays an active `LOCAL LINKS` section when local entries carry matching `source_slug` links, and `get local:<id>` displays `source: <source_slug> (<relation>)` and `[ARCHIVED]` for deactivated entries.
- `<cli_name> local` provides full CRUD (`list [--kind ...] [--all]`, `edit`, `archive`, `restore`, `delete`), upstream cloning (`clone <slug|skill:name[/file]>`), and SQLite dump (`export-sql`).
- `<cli_name> status [--json] [--check-upstream]` inspects `upstream.db` and `local.db` (using a consistent read-only SQLite snapshot for the WAL-backed local SHA-256) integrity, local counts, installed CLI/router links, and optional remote commit checks when `upstream_repo` is configured. `<cli_name> update [--check | --apply [--pull] [--no-install] [--builder <path>]] [--json]` checks or rebuilds `upstream.db` into a verified staging file before publishing and refreshes the user install.
- `build_upstream.py` strictly validates published corpus records (`schema/corpus-record.schema.json`), requiring `slug`, `symptom`, `fix`, `audit_status` (`ok`, `corrected`, `unaudited`, `gapfill-unaudited`), and at least one HTTP(S) source URL for `ok` or `corrected` records, while rejecting raw extraction skips, `injection_suspected: true`, unknown keys, or unknown categories.
- `get <id>` keeps `audit_status`, `audit_confidence`, `audit_note`, `cause_reconciled`, `checked_against`, and `danger` warnings visible regardless of `audit_status`, trimming `audit_note` past 395 characters unless `-v` is passed.
- Companion skill markdown docs larger than 30 KB (UTF-8 bytes) print a section index in `skill <name> <topic>` unless `--full` is passed, and embedded binary or template assets extract atomically via `asset` (using `O_NOFOLLOW` descriptor traversal and refusing hardlinked inputs). On filesystems without hardlink support, `asset` falls back to `O_CREAT | O_EXCL | O_NOFOLLOW` direct writes and deletes partial targets on write failure, which provides weaker atomicity than hardlink publication.
- `import-local` previews entries (and full replacement rules) in read-only mode without creating `local.db` or `local.jsonl` on disk, and requires `--yes` to upsert and deactivate entries directly in `local.db`.
- `build_upstream.py` rewrites sibling markdown links (such as `topic.md` inside a skill) and declarative `retool_rules` into live `<cli_name> skill` commands while rejecting symlinks, hardlinks, and root escapes.
- When a pack bundles `luddite-scout/scout`, `pack.json` must provide a 64-hex `sha256`, which `render_pack.py` stamps into the rendered CLI (along with the trusted CLI name and pack defaults) so `<cli_name> scout` verifies an independent pin before running `python3 -I -S` in agent mode. `<cli_name> scout --dir <path>` scans offline by default with OSV queries disabled unless `--allow-osv` is explicitly passed.
- `render_pack.py` excludes `pack.dispatch[].command` cells and inline backticked code spans when checking banned prose punctuation, publishes rendered files transactionally with backup rollback on partial failure, copies `build_upstream.py` into `--out` when `--build-db` is passed so standalone `update --apply --no-install` works outside the source repo, and tracks generated router checksums in `.skillpack-manifest.json` so re-rendering removes only unmodified dropped routers (pre-manifest output directories preserve existing router files).
- `install.sh` tracks replaced stock skill symlinks in owner-verified regular `.displaced` files and installed routers in `.routers` files (rejecting symlinks and hardlinks), removes dropped routers when re-run while leaving dangling links from pruned routers cleanly removable by re-install or `--uninstall`, registers the pack via `register-pack`, and preserves unrestored entries with warnings when restoration cannot complete. Legacy two-column `.displaced` entries lacking a recorded variable name can also be restored with `--stock-skills <dir>` or `SKILLPACK_STOCK_SKILLS=<dir>` if `stock_skills_env` is removed.

## Pack Configuration (`pack.json`)

[schema/skill-pack.schema.json](../schema/skill-pack.schema.json) defines the declarative `pack.json` format validated by `build_upstream.validate_pack` and consumed by `skillpack/render_pack.py`:

- Identity and paths: `pack_id`, `product`, `display_name`, `product_version`, `upstream_repo`, `skill_name`, `cli_name`, `env_prefix`, `local_dir_name`, `default_skill`.
- Core `SKILL.md` content: `description`, `dispatch` table (using `{cli_var}` for `$<ENV_PREFIX>` or `{cli}` for `<cli_name>`), and `invariants`.
- Retooling and routing: `skill_aliases`, `topic_aliases`, `retool_companion_links`, `retool_rules`, `routers`, `replaces_skills`, `stock_skills_env`, and `frontmatter_budget_bytes`.
- Embedded assets and discovery: `assets` (safe relative filenames, optional `source_dir`, `sha256` verification), `asset_hints`, `asset_companions`, and `discover_probes` (allowlisted probe IDs only: `python_version`, `python_executable`, `git_version`, `bash_version`, `rustc_version`, `cargo_version`, `node_version`, `os_uname`).

## Commands

Render a skill pack and build its `upstream.db` (pass `--git-commit <40-hex>` if overriding the detected commit):

```bash
python3 skillpack/render_pack.py \
  --pack path/to/pack.json \
  --out path/to/output-pack \
  --build-db \
  --corpus path/to/problems.jsonl \
  --categories path/to/categories.json \
  --skills-dir path/to/skills
```

Rebuild `upstream.db` alone (pass `--git-commit <40-hex>` or `--pack-dir <dir>` optionally):

```bash
python3 skillpack/build_upstream.py \
  --pack path/to/pack.json \
  --corpus path/to/problems.jsonl \
  --categories path/to/categories.json \
  --skills-dir path/to/skills \
  --out path/to/upstream.db
```

Run all Python tests (zero network, Python 3 stdlib only):

```bash
bash tests/run.sh
```

## Audit, Observed Mirror, Import, and Cleanup (`skillpack/audit.py`)

`skillpack/audit.py` scans user, OS stock, plugin, and vendor built-in skill directories read-only, mirrors observed skills into the headless `installed-skills` pack with SQLite WAL overrides and drift diffs, scaffolds custom user packs, imports verified standalone skills (with Luddite Scout pre-flight when `scout` is installed), and performs reversible cleanup and restore.

`sync-observed`, `import-skill`, and `cleanup` default to dry-run preview mode unless `--apply` is passed (`pack-init` and `restore` execute immediately):

```bash
# Scan installed skill directories and report 4-tier token overhead
python3 -m skillpack.audit audit --json

# Preview, then mirror observed skills into the headless installed-skills pack
python3 -m skillpack.audit sync-observed
python3 -m skillpack.audit sync-observed --apply

# Diff live installed skills against snapshot-manifest.json, imported sources, and displaced slots
python3 -m skillpack.audit diff-observed --json --context 3

# Print compact skill drift counts across observed mirror, imported sources, and displaced slots
python3 -m skillpack.audit drift-summary --json

# Initialize a user-owned custom pack in registry.db
python3 -m skillpack.audit pack-init my-pack --name "My Custom Pack" --description "Custom notes"

# Preview import and Scout check (returns source_sha256), then apply with digest verification
python3 -m skillpack.audit import-skill ~/.agents/skills/example-skill --pack my-pack --json
python3 -m skillpack.audit import-skill ~/.agents/skills/example-skill --pack my-pack --apply --expected-source-sha256 "$SOURCE_SHA256"

# Preview reversible cleanup (returns plan_sha256), apply with --json (returns manifest_path), then restore
python3 -m skillpack.audit cleanup --pack my-pack --json
python3 -m skillpack.audit cleanup --pack my-pack --apply --expected-plan-sha256 "$PLAN_SHA256" --json
python3 -m skillpack.audit restore "$MANIFEST_PATH"

# Replace imported skills with minimal 1:1 thin real-directory SKILL.md stubs (reversible via restore)
python3 -m skillpack.audit cleanup --pack my-pack --mode stub --json
```

Additional `skillpack.audit` CLI options:

- Shared environment and scan flags (`audit`, `sync-observed`, `diff-observed`, `cleanup`, plus `--home`, `--data-root`, `--registry`, `--json` on `pack-init` and `import-skill`): `--home <dir>`, `--data-root <dir>`, `--registry <path>`, `--extra-root <dir>` (repeatable), `--project <dir>`, `--json`.
- `diff-observed`: `--context <lines>` (unified diff context lines, default `3`).
- `pack-init`: `--name <label>`, `--description <text>`.
- `import-skill`: `--slug <slug>`, `--include-os-stock` (allow importing OS stock symlinks and direct directories), `--scout-bin <path>`, `--skip-scout`, `--allow-scout-findings`, `--expected-source-sha256 <sha256>` (checked on `--apply`), `--apply`.
- `cleanup`: `--pack <id>`, `--include-os-stock` (allow displacement of matching OS stock symlinks and direct directories), `--mode {displace,stub}` (`displace` by default; `stub` backs up the original entry and writes a minimal real-directory `SKILL.md` with `.opinionated-stub.json` recognized as `managed-opinionated`), `--expected-plan-sha256 <sha256>` (checked on `--apply` and bound to `--mode`), `--apply`. For `user-actionable` and `os-stock` entries, symlinks are unlinked when their target Markdown tree matches an imported pack skill, while direct directories with extra non-Markdown files or scanner warnings are excluded.
- `restore`: `--force` (overwrite existing destination paths; matching `.opinionated-stub.json` directories restore cleanly without `--force`), `--json`. Stamps `restored_at` on the manifest after completion.
- `drift-summary`: emits compact counts (`added_count`, `modified_count`, `removed_count`, `source_drift_count`, `reappeared_count`, `override_review_needed_count`, `total_drift_count`) across `snapshot-manifest.json`, each user pack's `imported-sources.json`, and un-restored cleanup manifests.

## Agent Memory Audit, Reader, Lint, and Reversible Purge (`skillpack/memory_audit.py`)

`skillpack/memory_audit.py` inspects out-of-repo agent memory stores read-only across Markdown directories and SQLite databases (`mode=ro`), decodes Claude Code project paths with a filesystem-aware resolver (flagging orphaned directories), reports allowlisted memory toggle keys, runs tiered sensitive-data lint without returning matched secret values, reversibly purges Markdown memory files with `plan_sha256` checks and restore manifests, promotes entries into a registered pack's `local.db`, and exports redacted Markdown.

```bash
python3 -m skillpack.memory_audit audit --json
python3 -m skillpack.memory_audit read "$ENTRY_ID" --json
python3 -m skillpack.memory_audit purge "$MEMORY_MD_PATH" --json
python3 -m skillpack.memory_audit purge "$MEMORY_MD_PATH" --apply --expected-plan-sha256 "$PLAN_SHA256" --json
python3 -m skillpack.memory_audit restore "$MANIFEST_PATH"
python3 -m skillpack.memory_audit promote "$ENTRY_ID" --pack my-pack --kind logbook --apply --json
python3 -m skillpack.memory_audit export "$ENTRY_ID" --json
```
