# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.1.x` | Yes |

## Security Boundaries and Invariants

Opinionated AI treats third-party skill trees, unverified Markdown corpora, and external pack configurations as untrusted inputs:

- **Fail-closed `registry.db` validation**: Both `skillpack` and the C++ backend inspect SQLite tables, indexes, primary keys, and column schemas before enabling WAL or performing writes, rejecting unexpected SQLite objects. Registry reads in the Python engine and pack loading in the desktop backend reject relative stored `upstream_db` or `local_db` paths, and registry reads, loads, and registration reject aliased paths across `upstream.db`, `local.db`, and `registry.db`.
- **Symlink, hardlink, and path traversal defenses**: Critical filesystem operations open directories and files with `O_NOFOLLOW` and `O_DIRECTORY`, reject hardlinked asset inputs, verify script ownership and write permissions before execution, and enforce relative path validation for embedded assets and cleanup restore manifests.
- **Isolated Python for audit calls**: The desktop app removes seven `PYTHON*` override environment variables (`PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP`, `PYTHONINSPECT`, `PYTHONUSERBASE`, `PYTHONEXECUTABLE`, `PYTHONOPTIMIZE`) before invoking `skillpack/audit.py` and `skillpack/memory_audit.py` under `python3 -I` (whose `-I` flag ignores `PYTHON*` environment variables and user site-packages). Registered pack maintenance CLIs run directly via `#!/usr/bin/env python3` after ownership, permission, and symlink verification.
- **Read-only memory audit and redacted export**: `skillpack/memory_audit.py` opens internal agent SQLite stores strictly with `mode=ro`, emits tiered lint findings without raw secret values, redacts sensitive matches during Markdown export, and confines reversible purges to Markdown files backed by restore manifests.
- **Bounded observed manifest loading**: When reading observed skill tiers, the desktop backend rejects symlinked or oversized `snapshot-manifest.json` files (16 MiB cap) and verifies `pack_id` matches the loaded pack.
- **Dry-run defaults and digest checks**: `sync-observed`, `import-skill`, `cleanup`, and `memory_audit purge` default to read-only previews unless `--apply` is passed (`pack-init` and `restore` execute directly). The desktop app enforces preview `source_sha256` and `plan_sha256` digests automatically, and the CLI enforces `--expected-source-sha256` and `--expected-plan-sha256` during `--apply` when supplied. `import-skill` runs Luddite Scout when a `scout` binary is installed unless `--skip-scout` is requested, and reports `unavailable` if no `scout` binary is found.
- **HTML and Markdown sanitization**: The desktop Markdown renderer escapes HTML, validates HTTP and HTTPS link schemes, and enforces input size and table complexity bounds before rendering.

## Reporting a Vulnerability

Do not open public issues or pull requests for security vulnerabilities. Report suspected vulnerabilities privately through GitHub private vulnerability reporting on the repository (`Security` -> `Advisories` -> `Report a vulnerability` when enabled), or contact the repository maintainer through a private channel before disclosing details publicly.

Please include:

- Affected component (`skillpack`, `app`, `plugin`, or `schema`) and version or commit.
- Reproduction steps, proof-of-concept inputs, or expected versus observed boundary behavior.
- Any relevant OS, Qt 6, or Python version details.
