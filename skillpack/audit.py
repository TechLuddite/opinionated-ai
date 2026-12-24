"""Installed-skill audit, read-only observed mirror, drift diff, import, and reversible cleanup.

Pure Python 3 standard library module shared by the Opinionated AI CLI, agent workflows,
and desktop backend. All mutating operations default to dry-run preview unless apply=True
(or --apply) is passed, and vendor built-ins / plugin-managed skills remain read-only.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

try:
    from skillpack import build_upstream, engine, render_pack
except ImportError:
    _PKG_PARENT = str(Path(__file__).resolve().parent.parent)
    if _PKG_PARENT not in sys.path:
        sys.path.insert(0, _PKG_PARENT)
    from skillpack import build_upstream, engine, render_pack


AUDIT_SCHEMA_VERSION = 1
OBSERVED_PACK_ID = "installed-skills"
OBSERVED_PACK_NAME = "Opinionated AI: Installed Skills (Observed)"
OBSERVED_PACK_DESC = (
    "Read-only mirror of installed vendor built-in, OS stock, plugin, and standalone skills "
    "with SQLite WAL local overrides and drift tracking."
)

TIER_MANAGED = "managed-opinionated"
TIER_USER = "user-actionable"
TIER_OS_STOCK = "os-stock"
TIER_PLUGIN = "plugin-managed"
TIER_VENDOR = "vendor-builtin"
TIER_BROKEN = "broken-symlink"

ACTIVE_OBSERVED_TIERS = {TIER_USER, TIER_OS_STOCK, TIER_PLUGIN, TIER_VENDOR}
NON_MUTABLE_TIERS = {TIER_VENDOR, TIER_PLUGIN, TIER_MANAGED}

MAX_SKILL_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB per markdown file
MAX_STUB_MARKER_BYTES = 16384
MAX_MANIFEST_JSON_BYTES = 16 * 1024 * 1024
MAX_AUX_MANIFEST_BYTES = 4 * 1024 * 1024
STUB_MARKER_FILE = ".opinionated-stub.json"
IMPORTED_SOURCES_FILE = "imported-sources.json"
CLEANUP_MODES = ("displace", "stub")
_DEFAULT_OS_STOCK_PREFIXES = ("/usr/share/omarchy",)
_NON_SLUG_CHARS_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

_TOOL_PREFIX_MAP = {
    "shared-agents": "agents",
    "claude-user": "claude",
    "claude-plugins-synced": "claude-plugin",
    "claude-skills-synced": "claude-synced",
    "codex-user": "codex",
    "codex-system": "codex-sys",
    "gemini-user": "gemini",
    "gemini-skills": "gemini",
    "antigravity-builtin": "agy",
    "pi-agent": "pi",
    "opencode": "opencode",
    "hermes": "hermes",
    "hermes-profile": "hermes-profile",
    "grok-user": "grok",
    "grok-bundled": "grok-bundled",
    "cursor": "cursor",
    "copilot": "copilot",
    "project-agents": "proj",
    "project-claude": "proj-claude",
    "extra": "user",
}


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _estimate_tokens(byte_count: int) -> int:
    return (max(0, int(byte_count)) + 3) // 4


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_no_nul(value: str, label: str = "path") -> None:
    if "\x00" in value:
        raise ValueError(f"{label} contains NUL byte")


def _abs_no_deref(path: Path | str) -> Path:
    """Return absolute path without resolving a final symlink component."""
    raw = str(path)
    _validate_no_nul(raw)
    return Path(os.path.abspath(os.path.expanduser(raw)))


def default_data_root(home_dir: Path | None = None) -> Path:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg and home_dir is None:
        return _abs_no_deref(xdg) / "opinionated"
    base_home = _abs_no_deref(home_dir) if home_dir is not None else Path.home()
    return base_home / ".local" / "share" / "opinionated"


def default_registry_path(data_root: Path | None = None, home_dir: Path | None = None) -> Path:
    env_reg = os.environ.get("OPINIONATED_REGISTRY_DB", "").strip()
    if env_reg and data_root is None and home_dir is None:
        return _abs_no_deref(env_reg)
    root = _abs_no_deref(data_root) if data_root is not None else default_data_root(home_dir=home_dir)
    return root / "registry.db"


def _resolve_env_paths(
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Resolve home, data_root, and registry_path respecting XDG_DATA_HOME and OPINIONATED_REGISTRY_DB."""
    home = _abs_no_deref(home_dir) if home_dir is not None else Path.home()
    if data_root is not None:
        droot = _abs_no_deref(data_root)
    elif home_dir is not None:
        droot = home / ".local" / "share" / "opinionated"
    else:
        droot = default_data_root(home_dir=None)

    if registry_path is not None:
        reg = _abs_no_deref(registry_path)
    elif data_root is not None or home_dir is not None:
        reg = droot / "registry.db"
    else:
        reg = default_registry_path(data_root=None, home_dir=None)
    return home, droot, reg


def _lookup_registered_local_db(registry_path: Path, pack_id: str) -> Path | None:
    if not registry_path.is_file() or registry_path.is_symlink():
        return None
    try:
        conn = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return None
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(packs)").fetchall()}
        if "id" not in cols or "local_db" not in cols:
            return None
        row = conn.execute("SELECT local_db FROM packs WHERE id = ? LIMIT 1", (pack_id,)).fetchone()
        if row and isinstance(row[0], str) and row[0].strip():
            return _abs_no_deref(row[0].strip())
        return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _user_pack_local_dir(
    home_dir: Path,
    pack_id: str,
    *,
    pack_cfg: dict | None = None,
    env_prefix: str | None = None,
    local_dir_name: str | None = None,
) -> Path:
    """Resolve canonical user-pack local directory matching render_pack.py and engine.local_dir_path()."""
    cfg = pack_cfg or {}
    if env_prefix:
        ep = env_prefix.strip()
    elif cfg.get("env_prefix"):
        ep = str(cfg["env_prefix"]).strip()
    elif cfg.get("cli_name"):
        ep = build_upstream.derive_env_prefix(str(cfg["cli_name"]))
    else:
        ep = _env_prefix_for_pack(pack_id)

    if ep and ep != "OPINIONATED":
        env_dir = os.environ.get(f"{ep}_LOCAL_DIR", "").strip()
        if env_dir:
            return engine._safe_expanduser(env_dir, "local directory")

    shared_dir = os.environ.get("OPINIONATED_LOCAL_DIR", "").strip()
    if shared_dir:
        return engine._safe_expanduser(shared_dir, "local directory")

    raw_dir = (
        local_dir_name
        or cfg.get("local_dir_name")
        or cfg.get("skill_name")
        or pack_id
    )
    dname = engine._safe_local_dir_name(str(raw_dir).strip())
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = engine._safe_expanduser(xdg, "XDG_DATA_HOME") if xdg else (home_dir / ".local" / "share")
    return base / dname


def _migrate_legacy_local_db(
    legacy_db: Path,
    target_local_dir: Path,
    up_db: Path,
    reg_db: Path,
    pack_cfg: dict,
) -> None:
    """Validate and migrate legacy local_entries into canonical local.db without orphaning rows."""
    try:
        st = engine._check_safe_regular_file(legacy_db, label="legacy local.db", allow_missing=True)
        if st is None:
            return
        for suf in ("-wal", "-shm", "-journal"):
            engine._check_safe_regular_file(
                legacy_db.with_name(f"{legacy_db.name}{suf}"),
                label=f"legacy local.db{suf}",
                allow_missing=True,
            )
    except OSError as exc:
        raise RuntimeError(f"unsafe legacy local.db ({legacy_db}): {exc}") from exc

    target_db = target_local_dir / "local.db"
    if target_db.exists() and legacy_db.resolve() == target_db.resolve():
        return

    src_conn = None
    rows = []
    try:
        src_conn = sqlite3.connect(
            f"file:{legacy_db}?mode=ro",
            uri=True,
            timeout=2.0,
            isolation_level=None,
        )
        src_conn.row_factory = sqlite3.Row
        src_conn.execute("BEGIN")
        has_table = src_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'local_entries'"
        ).fetchone()
        if not has_table:
            raise RuntimeError(f"unsupported legacy local.db ({legacy_db}): missing local_entries table")
        qc = [tuple(r) for r in src_conn.execute("PRAGMA quick_check(local_entries)").fetchall()]
        if qc != [("ok",)]:
            raise RuntimeError(f"corrupt legacy local.db ({legacy_db}): {qc}")
        cols = {r[1] for r in src_conn.execute("PRAGMA table_info(local_entries)").fetchall()}
        if not {"id", "kind", "title", "body", "created_at", "updated_at", "active"} <= cols:
            raise RuntimeError(f"unsupported legacy local_entries schema in {legacy_db}: missing required columns")

        conds = [
            "typeof(id) != 'text' OR trim(id) = ''",
            "typeof(kind) != 'text' OR kind NOT IN ('override', 'device', 'env', 'logbook')",
            "typeof(title) != 'text' OR typeof(body) != 'text'",
            "typeof(created_at) != 'text' OR trim(created_at) = '' OR typeof(updated_at) != 'text' OR trim(updated_at) = ''",
            "typeof(active) != 'integer' OR active NOT IN (0, 1)",
        ]
        if "summary" in cols:
            conds.append("(summary IS NOT NULL AND typeof(summary) != 'text')")
        if "tags" in cols:
            conds.append("(tags IS NOT NULL AND typeof(tags) != 'text')")
        if "supersedes" in cols:
            conds.append("(supersedes IS NOT NULL AND typeof(supersedes) != 'text')")
        if "source_slug" in cols:
            conds.append("typeof(source_slug) != 'text'")
        if "relation" in cols:
            conds.append("(typeof(relation) != 'text' OR relation NOT IN ('', 'override', 'clone', 'note'))")

        bad_row = src_conn.execute(
            f"SELECT 1 FROM local_entries WHERE {' OR '.join(conds)} LIMIT 1"
        ).fetchone()
        if bad_row is not None:
            raise RuntimeError(f"corrupt or unsupported row in legacy local.db ({legacy_db})")

        summary_expr = "COALESCE(summary, '')" if "summary" in cols else "''"
        tags_expr = "COALESCE(tags, '[]')" if "tags" in cols else "'[]'"
        sup_expr = "COALESCE(supersedes, '')" if "supersedes" in cols else "''"
        ss_expr = "COALESCE(source_slug, '')" if "source_slug" in cols else "''"
        rel_expr = "relation" if "relation" in cols else "''"
        rows = src_conn.execute(
            f"SELECT id, kind, title, {summary_expr} AS summary, body, {tags_expr} AS tags, "
            f"{sup_expr} AS supersedes, {ss_expr} AS source_slug, {rel_expr} AS relation, "
            "created_at, updated_at, active "
            "FROM local_entries ORDER BY rowid"
        ).fetchall()
    except sqlite3.Error as exc:
        raise RuntimeError(f"failed reading legacy local.db ({legacy_db}) for migration: {exc}") from exc
    finally:
        if src_conn is not None:
            if src_conn.in_transaction:
                try:
                    src_conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            src_conn.close()

    if not rows:
        return

    with _scoped_engine_env(up_db, target_local_dir, reg_db):
        with engine._local_lock(target_local_dir):
            with engine._local_db_tx_locked(target_local_dir, meta=pack_cfg) as (conn, _):
                for row in rows:
                    if conn.execute("SELECT 1 FROM local_entries WHERE id = ?", (row["id"],)).fetchone() is not None:
                        continue
                    cur = conn.execute(
                        "INSERT INTO local_entries "
                        "(id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            row["id"],
                            row["kind"],
                            row["title"],
                            row["summary"],
                            row["body"],
                            row["tags"],
                            row["supersedes"],
                            row["source_slug"],
                            row["relation"],
                            row["created_at"],
                            row["updated_at"],
                            int(row["active"]),
                        ),
                    )
                    engine._sync_fts_row_by_rowid(
                        conn,
                        None,
                        cur.lastrowid,
                        row["id"],
                        row["title"],
                        row["summary"],
                        row["supersedes"],
                        row["tags"],
                        row["body"],
                        int(row["active"]),
                    )


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _default_skill_roots(
    home_dir: Path,
    *,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
) -> list[dict]:
    roots = [
        {"tool": "shared-agents", "tier_hint": TIER_USER, "path": home_dir / ".agents" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "claude-user", "tier_hint": TIER_USER, "path": home_dir / ".claude" / "skills", "recursive": False, "skip": {".trash", "synced"}},
        {"tool": "codex-user", "tier_hint": TIER_USER, "path": home_dir / ".codex" / "skills", "recursive": False, "skip": {".system", ".trash"}},
        {"tool": "gemini-user", "tier_hint": TIER_USER, "path": home_dir / ".gemini" / "config" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "gemini-skills", "tier_hint": TIER_USER, "path": home_dir / ".gemini" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "pi-agent", "tier_hint": TIER_USER, "path": home_dir / ".pi" / "agent" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "opencode", "tier_hint": TIER_USER, "path": home_dir / ".config" / "opencode" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "hermes", "tier_hint": TIER_USER, "path": home_dir / ".hermes" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "grok-user", "tier_hint": TIER_USER, "path": home_dir / ".grok" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "cursor", "tier_hint": TIER_USER, "path": home_dir / ".cursor" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "copilot", "tier_hint": TIER_USER, "path": home_dir / ".copilot" / "skills", "recursive": False, "skip": {".trash"}},
        {"tool": "claude-plugins-synced", "tier_hint": TIER_PLUGIN, "path": home_dir / ".claude" / "plugins" / "synced", "recursive": True, "skip": {".trash"}},
        {"tool": "claude-skills-synced", "tier_hint": TIER_PLUGIN, "path": home_dir / ".claude" / "skills" / "synced", "recursive": True, "skip": {".trash"}},
        {"tool": "codex-system", "tier_hint": TIER_VENDOR, "path": home_dir / ".codex" / "skills" / ".system", "recursive": True, "skip": {".trash"}},
        {"tool": "antigravity-builtin", "tier_hint": TIER_VENDOR, "path": home_dir / ".gemini" / "antigravity-cli" / "builtin" / "skills", "recursive": True, "skip": {".trash"}},
        {"tool": "grok-bundled", "tier_hint": TIER_VENDOR, "path": home_dir / ".grok" / "bundled" / "skills", "recursive": True, "skip": {".trash"}},
    ]
    hermes_profiles = home_dir / ".hermes" / "profiles"
    if hermes_profiles.is_dir() and not hermes_profiles.is_symlink():
        try:
            for prof in sorted(hermes_profiles.iterdir()):
                if prof.name.startswith(".") or prof.is_symlink() or not prof.is_dir():
                    continue
                roots.append({
                    "tool": f"hermes-profile-{_slug_part(prof.name)}",
                    "tier_hint": TIER_USER,
                    "path": prof / "skills",
                    "recursive": False,
                    "skip": {".trash"},
                })
        except OSError:
            pass
    if project_dir is not None:
        proj = _abs_no_deref(project_dir)
        roots.append({"tool": "project-agents", "tier_hint": TIER_USER, "path": proj / ".agents" / "skills", "recursive": False, "skip": {".trash"}})
        roots.append({"tool": "project-claude", "tier_hint": TIER_USER, "path": proj / ".claude" / "skills", "recursive": False, "skip": {".trash", "synced"}})
    for idx, er in enumerate(extra_roots):
        roots.append({"tool": f"extra-{idx}" if idx else "extra", "tier_hint": TIER_USER, "path": _abs_no_deref(er), "recursive": False, "skip": {".trash"}})
    return roots


def _load_registry_pack_roots(registry_path: Path) -> list[dict]:
    if not registry_path.is_file() or registry_path.is_symlink():
        return []
    try:
        conn = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        return []
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(packs)").fetchall()}
        if "pack_root" not in cols or "id" not in cols:
            return []
        rows = conn.execute(
            "SELECT id, pack_root, upstream_db, local_db FROM packs ORDER BY id"
        ).fetchall()
        out = []
        for pid, proot, up_db, loc_db in rows:
            if isinstance(proot, str) and proot.strip():
                try:
                    resolved_root = str(Path(proot).resolve())
                except OSError:
                    resolved_root = os.path.abspath(proot)
            else:
                resolved_root = ""
            out.append({
                "id": pid or "",
                "pack_root": resolved_root,
                "upstream_db": up_db or "",
                "local_db": loc_db or "",
            })
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _parse_skill_meta(skill_md_bytes: bytes) -> tuple[dict, int, int]:
    text = skill_md_bytes.decode("utf-8", errors="replace")
    fm_bytes = 0
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            fm_bytes = len(text[: end + 4].encode("utf-8"))
    body_bytes = max(0, len(skill_md_bytes) - fm_bytes)
    try:
        meta, _ = build_upstream.parse_frontmatter(text)
    except Exception:
        meta = {}
    return meta, fm_bytes, body_bytes


def _read_safe_md_tree(
    skill_dir: Path,
    *,
    root_boundary: Path | None = None,
) -> tuple[dict[str, str], dict[str, str], list[str], list[str]]:
    """Read verified regular .md files inside skill_dir (refusing nested symlinks/escapes/oversized files).

    Returns (docs_by_flat_name, md_hashes_by_rel_path, warnings, non_md_rel_paths).
    """
    resolved_dir = skill_dir.resolve()
    boundary = root_boundary.resolve() if root_boundary is not None else resolved_dir
    if not resolved_dir.is_relative_to(boundary):
        raise ValueError(f"skill directory escapes root boundary: {skill_dir}")

    raw_entries: list[tuple[Path, str, bytes]] = []
    non_md_paths: list[str] = []
    warnings: list[str] = []

    for cur_root, dirs, files in os.walk(resolved_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        kept_dirs = []
        for d in sorted(dirs):
            if d in {".git", "__pycache__", ".trash"}:
                excluded_dir = cur_path / d
                rel_dir = excluded_dir.relative_to(resolved_dir).as_posix() + "/"
                non_md_paths.append(rel_dir)
                warnings.append(f"skipped excluded directory {excluded_dir}")
                continue
            cand = cur_path / d
            if cand.is_symlink():
                warnings.append(f"skipped symlink subdirectory {cand}")
                continue
            if not cand.resolve().is_relative_to(resolved_dir):
                warnings.append(f"skipped escaping subdirectory {cand}")
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fn in sorted(files):
            fpath = cur_path / fn
            rel = fpath.relative_to(resolved_dir).as_posix()
            if fpath.is_symlink():
                warnings.append(f"skipped symlink file {fpath}")
                continue
            if not fpath.is_file():
                continue
            if not fpath.resolve().is_relative_to(resolved_dir):
                warnings.append(f"skipped escaping file {fpath}")
                continue
            if not fn.endswith(".md"):
                non_md_paths.append(rel)
                continue
            st = fpath.stat()
            if st.st_size > MAX_SKILL_FILE_BYTES:
                warnings.append(f"skipped oversized markdown file {fpath} ({st.st_size} bytes)")
                continue
            raw = fpath.read_bytes()
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                warnings.append(f"skipped non-UTF-8 file {fpath}")
                continue
            raw_entries.append((fpath, rel, raw))

    docs: dict[str, str] = {}
    hashes: dict[str, str] = {}
    used_names: set[str] = set()

    def _flatten_name(rel_posix: str, digest: str) -> str:
        if rel_posix == "SKILL.md":
            return "SKILL.md"
        candidate = rel_posix.replace("/", "--")
        if candidate not in used_names:
            return candidate
        stem = candidate[:-3] if candidate.endswith(".md") else candidate
        for cand in (f"{stem}-{digest[:6]}.md", f"{stem}-{digest[:12]}.md"):
            if cand not in used_names:
                return cand
        idx = 2
        while True:
            cand = f"{stem}-{digest[:6]}-{idx}.md"
            if cand not in used_names:
                return cand
            idx += 1

    raw_entries.sort(key=lambda item: (0 if item[1] == "SKILL.md" else 1, item[1].count("/"), item[1]))
    for _fpath, rel, raw in raw_entries:
        digest = _sha256_bytes(raw)
        flat = _flatten_name(rel, digest)
        assert flat not in docs, f"flattened collision on {flat}"
        used_names.add(flat)
        docs[flat] = raw.decode("utf-8")
        hashes[rel] = digest

    return docs, hashes, warnings, non_md_paths


def _find_skill_dirs_under(
    root_path: Path,
    *,
    recursive: bool,
    skip_names: set[str],
) -> list[tuple[Path, bool, str]]:
    """Return list of (entry_path, is_symlink, rel_name) for skills under root_path."""
    if not root_path.is_dir():
        return []
    found: list[tuple[Path, bool, str]] = []
    if not recursive:
        for child in sorted(root_path.iterdir()):
            if child.name in skip_names or child.name.startswith("."):
                continue
            is_sym = child.is_symlink()
            if is_sym:
                found.append((child, True, child.name))
            elif child.is_dir():
                if (child / "SKILL.md").is_file() or (child / "SKILL.md").is_symlink():
                    found.append((child, False, child.name))
        return found

    for cur_root, dirs, files in os.walk(root_path, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        dirs[:] = sorted(
            d for d in dirs
            if not d.startswith(".") and d not in skip_names and d not in {".git", "__pycache__", ".trash"}
        )
        for d in list(dirs):
            cand = cur_path / d
            if cand.is_symlink():
                rel = cand.relative_to(root_path).as_posix()
                found.append((cand, True, rel))
                dirs.remove(d)
        if cur_path != root_path and ("SKILL.md" in files):
            rel = cur_path.relative_to(root_path).as_posix()
            found.append((cur_path, False, rel))
            dirs[:] = []
    return found


def _count_excluded_cache_entries(home_dir: Path) -> int:
    count = 0
    for trash_dir in (
        home_dir / ".claude" / "skills" / ".trash",
        home_dir / ".claude" / "plugins" / ".trash",
    ):
        if trash_dir.is_dir() and not trash_dir.is_symlink():
            count += sum(1 for _ in trash_dir.rglob("SKILL.md"))
    mkt_dir = home_dir / ".claude" / "plugins" / "marketplaces"
    if mkt_dir.is_dir() and not mkt_dir.is_symlink():
        count += sum(1 for _ in mkt_dir.rglob("SKILL.md"))
    return count


def _read_stub_marker(skill_dir: Path) -> dict | None:
    """Safely read .opinionated-stub.json from a non-symlink directory, or return None."""
    marker = skill_dir / STUB_MARKER_FILE
    try:
        st = os.lstat(marker)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > MAX_STUB_MARKER_BYTES:
        return None
    try:
        raw = marker.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema_version") != AUDIT_SCHEMA_VERSION:
        return None
    pid = str(data.get("pack_id") or "").strip()
    slug = str(data.get("slug") or "").strip()
    if not build_upstream.PACK_ID_RE.fullmatch(pid) or not build_upstream.SLUG_RE.fullmatch(slug):
        return None
    return data


def _read_safe_json_file(path: Path, max_bytes: int = MAX_AUX_MANIFEST_BYTES) -> dict | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _render_thin_stub_md(name: str, slug: str, cli_name: str) -> bytes:
    """Render a minimal 1:1 thin real-directory SKILL.md stub dispatching to <cli_name> skill <slug>."""
    clean_slug = _slug_part(slug)
    clean_cli = _slug_part(cli_name)
    clean_name = re.sub(r"[\x00-\x1f\x7f\r\n]+", " ", str(name or clean_slug)).strip()
    if not clean_name:
        clean_name = clean_slug
    fm_name = clean_slug if build_upstream.SLUG_RE.fullmatch(clean_name) else json.dumps(clean_name)
    desc = f"Run `{clean_cli} skill {clean_slug}` for the indexed {clean_slug} workflow."
    text = (
        f"---\n"
        f"name: {fm_name}\n"
        f"description: {json.dumps(desc)}\n"
        f"---\n\n"
        f"Run `{clean_cli} skill {clean_slug}` before acting.\n"
    )
    return text.encode("utf-8")


def _classify_entry(
    entry_path: Path,
    is_sym: bool,
    tier_hint: str,
    pack_roots: list[dict],
    os_stock_prefixes: tuple[str, ...],
    *,
    home_dir: Path | None = None,
) -> tuple[str, str, Path | None, str]:
    """Classify a skill entry consistently for both symlinks and direct paths."""
    raw_target = ""
    if is_sym:
        try:
            raw_target = os.readlink(entry_path)
        except OSError:
            raw_target = ""

    try:
        resolved = entry_path.resolve(strict=True)
    except OSError:
        return TIER_BROKEN, "", None, raw_target

    skill_md_cand = resolved / "SKILL.md"
    if not resolved.is_dir() or skill_md_cand.is_symlink() or not skill_md_cand.is_file():
        return TIER_BROKEN, "", None, raw_target

    res_path = Path(resolved)
    if not is_sym:
        stub_meta = _read_stub_marker(res_path)
        if stub_meta is not None:
            stub_pid = str(stub_meta["pack_id"])
            if any(pr.get("id") == stub_pid for pr in pack_roots):
                return TIER_MANAGED, stub_pid, resolved, raw_target

    for pr in pack_roots:
        proot = pr["pack_root"]
        if proot:
            proot_p = Path(proot)
            try:
                proot_path = proot_p.resolve(strict=True) if proot_p.exists() else proot_p
            except OSError:
                proot_path = proot_p
            if res_path == proot_path or res_path.is_relative_to(proot_path):
                return TIER_MANAGED, pr["id"], resolved, raw_target

    for prefix in os_stock_prefixes:
        pref_p = Path(os.path.abspath(prefix))
        try:
            norm_pref = pref_p.resolve(strict=True) if pref_p.exists() else pref_p
        except OSError:
            norm_pref = pref_p
        if res_path == norm_pref or res_path.is_relative_to(norm_pref):
            return TIER_OS_STOCK, "", resolved, raw_target

    if home_dir is not None:
        for rspec in _default_skill_roots(home_dir):
            if rspec["tier_hint"] in {TIER_VENDOR, TIER_PLUGIN}:
                rroot = Path(rspec["path"])
                try:
                    rroot_res = rroot.resolve(strict=True) if rroot.exists() else rroot
                except OSError:
                    rroot_res = rroot
                if res_path == rroot_res or res_path.is_relative_to(rroot_res):
                    return rspec["tier_hint"], "", resolved, raw_target

    return tier_hint, "", resolved, raw_target


def scan_installed_skills(
    *,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
) -> dict:
    """Scan agent skill directories across all 4 tiers without mutating any file."""
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    pack_roots = _load_registry_pack_roots(reg)
    roots = _default_skill_roots(home, extra_roots=extra_roots, project_dir=project_dir)

    by_canonical: dict[str, dict] = {}
    broken_entries: list[dict] = []
    per_tool_totals: dict[str, dict] = {}
    scanned_roots: list[dict] = []

    for root_spec in roots:
        tool = root_spec["tool"]
        tier_hint = root_spec["tier_hint"]
        rpath = _abs_no_deref(root_spec["path"])
        exists = rpath.is_dir()
        scanned_roots.append({
            "tool": tool,
            "tier_hint": tier_hint,
            "path": str(rpath),
            "exists": exists,
            "recursive": root_spec["recursive"],
        })
        if not exists:
            continue

        entries = _find_skill_dirs_under(
            rpath,
            recursive=root_spec["recursive"],
            skip_names=root_spec["skip"],
        )
        tool_stat = per_tool_totals.setdefault(tool, {
            "tool": tool,
            "path": str(rpath),
            "entries": 0,
            "frontmatter_bytes": 0,
            "body_bytes": 0,
            "total_bytes": 0,
            "estimated_tokens": 0,
        })

        for entry_path, is_sym, rel_name in entries:
            abs_entry = _abs_no_deref(entry_path)
            tier, managed_pid, resolved_dir, link_target = _classify_entry(
                abs_entry, is_sym, tier_hint, pack_roots, os_stock_prefixes, home_dir=home
            )
            is_stub = (
                tier == TIER_MANAGED
                and not is_sym
                and resolved_dir is not None
                and _read_stub_marker(resolved_dir) is not None
            )
            loc_record = {
                "tool": tool,
                "root": str(rpath),
                "entry_path": str(abs_entry),
                "rel_name": rel_name,
                "is_symlink": is_sym,
                "symlink_target": link_target,
                "tier": tier,
                "is_stub": is_stub,
            }
            if tier == TIER_BROKEN or resolved_dir is None:
                broken_entries.append({
                    "name": abs_entry.name,
                    "tier": TIER_BROKEN,
                    **loc_record,
                })
                continue

            try:
                docs, file_hashes, tree_warnings, non_md_paths = _read_safe_md_tree(
                    resolved_dir, root_boundary=resolved_dir
                )
            except (OSError, ValueError) as exc:
                broken_entries.append({
                    "name": abs_entry.name,
                    "tier": TIER_BROKEN,
                    "error": str(exc),
                    **loc_record,
                })
                continue

            if "SKILL.md" not in docs:
                broken_entries.append({
                    "name": abs_entry.name,
                    "tier": TIER_BROKEN,
                    "warnings": tree_warnings,
                    **loc_record,
                })
                continue

            skill_md_bytes = docs["SKILL.md"].encode("utf-8")
            meta, fm_bytes, skill_body_bytes = _parse_skill_meta(skill_md_bytes)
            md_sha = file_hashes["SKILL.md"]

            companion_bytes = sum(
                len(txt.encode("utf-8")) for fn, txt in docs.items() if fn != "SKILL.md"
            )
            total_bytes = len(skill_md_bytes) + companion_bytes

            tool_stat["entries"] += 1
            tool_stat["frontmatter_bytes"] += fm_bytes
            tool_stat["body_bytes"] += skill_body_bytes + companion_bytes
            tool_stat["total_bytes"] += total_bytes
            tool_stat["estimated_tokens"] += _estimate_tokens(total_bytes)

            canon_key = f"{tier}:{resolved_dir}"
            if canon_key not in by_canonical:
                raw_name = str(meta.get("name") or "").strip() or abs_entry.name
                raw_desc = str(meta.get("description") or "").strip()
                by_canonical[canon_key] = {
                    "canonical_key": canon_key,
                    "name": abs_entry.name,
                    "frontmatter_name": raw_name,
                    "description": raw_desc,
                    "tier": tier,
                    "managed_pack_id": managed_pid,
                    "is_stub": is_stub,
                    "primary_tool": tool,
                    "resolved_dir": str(resolved_dir),
                    "skill_md_sha256": md_sha,
                    "file_hashes": file_hashes,
                    "flat_file_hashes": {fn: _sha256_bytes(txt.encode("utf-8")) for fn, txt in docs.items()},
                    "non_md_files": non_md_paths,
                    "file_count": len(docs),
                    "frontmatter_bytes": fm_bytes,
                    "body_bytes": skill_body_bytes,
                    "companion_bytes": companion_bytes,
                    "total_bytes": total_bytes,
                    "frontmatter_tokens": _estimate_tokens(fm_bytes),
                    "total_tokens": _estimate_tokens(total_bytes),
                    "locations": [loc_record],
                    "warnings": tree_warnings,
                }
            else:
                existing = by_canonical[canon_key]
                if is_stub:
                    existing["is_stub"] = True
                existing["locations"].append(loc_record)

    skills_list = sorted(by_canonical.values(), key=lambda s: (s["tier"], s["primary_tool"], s["name"], s["resolved_dir"]))

    tier_totals = {}
    for t in (TIER_MANAGED, TIER_USER, TIER_OS_STOCK, TIER_PLUGIN, TIER_VENDOR):
        items = [s for s in skills_list if s["tier"] == t]
        fm_sum = sum(s["frontmatter_bytes"] for s in items)
        tot_sum = sum(s["total_bytes"] for s in items)
        tier_totals[t] = {
            "unique_skills": len(items),
            "install_locations": sum(len(s["locations"]) for s in items),
            "frontmatter_bytes": fm_sum,
            "total_bytes": tot_sum,
            "frontmatter_tokens": _estimate_tokens(fm_sum),
            "total_tokens": _estimate_tokens(tot_sum),
        }

    active_fm_bytes = sum(t["frontmatter_bytes"] for t in per_tool_totals.values())
    active_total_bytes = sum(t["total_bytes"] for t in per_tool_totals.values())

    reclaimable_user_fm = sum(
        s["frontmatter_bytes"] * len(s["locations"]) for s in skills_list if s["tier"] == TIER_USER
    )
    reclaimable_user_total = sum(
        s["total_bytes"] * len(s["locations"]) for s in skills_list if s["tier"] == TIER_USER
    )
    baseline_non_reclaimable_fm = max(0, active_fm_bytes - reclaimable_user_fm - sum(
        s["frontmatter_bytes"] * len(s["locations"]) for s in skills_list if s["tier"] == TIER_MANAGED
    ))

    excluded_cache = _count_excluded_cache_entries(home)

    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "scanned_at": _now_utc_iso(),
        "home_dir": str(home),
        "data_root": str(droot),
        "registry_db": str(reg),
        "scanned_roots": scanned_roots,
        "skills": skills_list,
        "broken_symlinks": broken_entries,
        "per_tool": sorted(per_tool_totals.values(), key=lambda x: x["tool"]),
        "tier_totals": tier_totals,
        "summary": {
            "unique_skills": len(skills_list),
            "total_install_locations": sum(len(s["locations"]) for s in skills_list),
            "broken_symlink_count": len(broken_entries),
            "excluded_cache_entries": excluded_cache,
            "active_session_frontmatter_bytes": active_fm_bytes,
            "active_session_frontmatter_tokens": _estimate_tokens(active_fm_bytes),
            "active_session_total_bytes": active_total_bytes,
            "active_session_total_tokens": _estimate_tokens(active_total_bytes),
            "reclaimable_user_frontmatter_bytes": reclaimable_user_fm,
            "reclaimable_user_frontmatter_tokens": _estimate_tokens(reclaimable_user_fm),
            "reclaimable_user_total_bytes": reclaimable_user_total,
            "reclaimable_user_total_tokens": _estimate_tokens(reclaimable_user_total),
            "baseline_non_reclaimable_frontmatter_bytes": baseline_non_reclaimable_fm,
            "baseline_non_reclaimable_frontmatter_tokens": _estimate_tokens(baseline_non_reclaimable_fm),
        },
    }


def _slug_part(text: str) -> str:
    lowered = text.lower().strip()
    cleaned = _MULTI_DASH_RE.sub("-", _NON_SLUG_CHARS_RE.sub("-", lowered)).strip("-")
    return cleaned or "skill"


def _assign_stable_slugs(
    candidates: list[dict],
    prev_slug_by_canon: dict[str, str],
) -> dict[str, str]:
    """Assign deterministic, collision-stable slugs independent of sibling removal."""
    assigned: dict[str, str] = {}
    used_slugs: set[str] = set()

    # Preserve existing slugs for surviving canonical keys first so removing a neighbor never mutates a slug.
    for item in candidates:
        ckey = item["canonical_key"]
        prev = prev_slug_by_canon.get(ckey)
        if prev and prev not in used_slugs and build_upstream.SLUG_RE.fullmatch(prev):
            assigned[ckey] = prev
            used_slugs.add(prev)

    # Detect normalized-base collisions among unassigned + preserved slugs so colliding shapes get hash suffixes.
    remaining = [item for item in candidates if item["canonical_key"] not in assigned]
    base_counts: dict[str, int] = {}
    for item in candidates:
        prefix = _TOOL_PREFIX_MAP.get(item["primary_tool"], _slug_part(item["primary_tool"]))
        base = f"{prefix}--{_slug_part(item['name'])}"
        base_counts[base] = base_counts.get(base, 0) + 1

    for item in remaining:
        ckey = item["canonical_key"]
        prefix = _TOOL_PREFIX_MAP.get(item["primary_tool"], _slug_part(item["primary_tool"]))
        base = f"{prefix}--{_slug_part(item['name'])}"
        if base_counts[base] == 1 and base not in used_slugs and build_upstream.SLUG_RE.fullmatch(base):
            assigned[ckey] = base
            used_slugs.add(base)
            continue
        # If multiple skills share a normalized base (e.g., foo-bar and foo_bar), give exact lowercase-hyphen form
        # priority when unique, and give non-canonical forms a stable hash of their canonical_key.
        is_exact_slug = f"{prefix}--{item['name']}" == base
        if is_exact_slug and base not in used_slugs and build_upstream.SLUG_RE.fullmatch(base):
            assigned[ckey] = base
            used_slugs.add(base)
            continue
        suffix = _sha256_bytes(ckey.encode("utf-8"))[:6]
        cand = f"{base}-{suffix}"
        while cand in used_slugs:
            suffix = _sha256_bytes((ckey + cand).encode("utf-8"))[:6]
            cand = f"{base}-{suffix}"
        assigned[ckey] = cand
        used_slugs.add(cand)

    return assigned


@contextmanager
def _scoped_engine_env(up_db: Path, local_dir: Path, reg_db: Path):
    keys = ("OPINIONATED_UPSTREAM_DB", "OPINIONATED_LOCAL_DIR", "OPINIONATED_REGISTRY_DB")
    prev = {k: os.environ.get(k) for k in keys}
    os.environ["OPINIONATED_UPSTREAM_DB"] = str(up_db)
    os.environ["OPINIONATED_LOCAL_DIR"] = str(local_dir)
    os.environ["OPINIONATED_REGISTRY_DB"] = str(reg_db)
    try:
        yield
    finally:
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _ensure_local_db_initialized(up_db: Path, local_dir: Path, reg_db: Path, meta: dict) -> Path:
    with engine._open_safe_dir_fd(local_dir, label="local directory", create=True, mode=0o700):
        pass
    with _scoped_engine_env(up_db, local_dir, reg_db):
        with engine._local_lock(local_dir):
            with engine._local_db_tx_locked(local_dir, meta=meta):
                pass
    return local_dir / "local.db"


def _finalize_headless_upstream(up_db: Path) -> None:
    conn = sqlite3.connect(str(up_db), timeout=5.0)
    try:
        conn.execute("UPDATE meta SET value = '[]' WHERE key = 'expected_routers_json'")
        conn.execute("UPDATE meta SET value = '' WHERE key = 'cli_name'")
        conn.commit()
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("VACUUM")
    finally:
        conn.close()
    os.chmod(up_db, 0o644)


def _assert_expected_reg_row(
    pack_id: str,
    reg_abs: Path,
    rid: str,
    r_up: str | None,
    r_loc: str | None,
    r_proot: str | None,
    expected_existing_row: dict,
) -> None:
    """Verify all four identity/path fields of a live registry row match expected_existing_row unconditionally."""
    exp_id = expected_existing_row.get("id")
    if not isinstance(exp_id, str) or not exp_id or exp_id != pack_id or rid != pack_id:
        raise ValueError(f"target user pack {pack_id!r} registration ID mismatch during import in {reg_abs}")
    try:
        live_root = str(Path(r_proot).resolve()) if isinstance(r_proot, str) and r_proot.strip() else ""
    except OSError:
        live_root = os.path.abspath(r_proot) if isinstance(r_proot, str) and r_proot.strip() else ""
    exp_root = expected_existing_row.get("pack_root")
    exp_up_raw = expected_existing_row.get("upstream_db")
    exp_loc_raw = expected_existing_row.get("local_db")
    if (
        not isinstance(exp_root, str) or not exp_root.strip()
        or not isinstance(exp_up_raw, str) or not exp_up_raw.strip()
        or not isinstance(exp_loc_raw, str) or not exp_loc_raw.strip()
    ):
        raise ValueError(f"target user pack {pack_id!r} expected registration row is incomplete")
    live_up = str(_abs_no_deref(r_up)) if isinstance(r_up, str) and r_up.strip() else ""
    live_loc = str(_abs_no_deref(r_loc)) if isinstance(r_loc, str) and r_loc.strip() else ""
    exp_up = str(_abs_no_deref(exp_up_raw))
    exp_loc = str(_abs_no_deref(exp_loc_raw))
    if not live_root or live_root != exp_root or live_up != exp_up or live_loc != exp_loc:
        raise ValueError(f"target user pack {pack_id!r} registration changed during import in {reg_abs}")


def _register_pack_locked(
    reg_db: Path,
    pack_id: str,
    name: str,
    description: str,
    up_db: Path,
    local_db: Path,
    *,
    cli_path: str = "",
    pack_root: str = "",
    repo_dir: str = "",
    upstream_repo: str = "",
    expected_routers: str = "",
    fail_if_exists: bool = False,
    expected_existing_row: dict | None = None,
) -> None:
    """Register or update a pack entry in registry.db inside an exclusive lock + IMMEDIATE tx."""
    up_abs = _abs_no_deref(up_db)
    loc_abs = _abs_no_deref(local_db)
    reg_abs = _abs_no_deref(reg_db)
    engine._assert_distinct_db_paths([
        ("upstream_db", up_abs),
        ("local_db", loc_abs),
        ("registry_db", reg_abs),
    ])
    now_iso = _now_utc_iso()
    with engine._open_safe_dir_fd(reg_abs.parent, label="registry directory", create=True, mode=0o700) as dfd:
        with engine._acquire_dir_lock(dfd, reg_abs.parent, f"{reg_abs.name}.lock", label="registry lock"):
            for fname in (reg_abs.name, f"{reg_abs.name}-wal", f"{reg_abs.name}-shm", f"{reg_abs.name}-journal"):
                engine._check_safe_file_in_dir(dfd, fname, label=fname, display_path=reg_abs.with_name(fname))
            if expected_existing_row is not None:
                st_open = engine._check_safe_file_in_dir(dfd, reg_abs.name, label="registry.db", display_path=reg_abs)
                if st_open is None or st_open.st_size == 0:
                    raise ValueError(f"target user pack {pack_id!r} registry missing or empty at {reg_abs}")
                existed_nonempty = True
            else:
                existed_nonempty = False
                try:
                    dfd_reg = engine._open_safe_file_in_dir(
                        dfd,
                        reg_abs.name,
                        os.O_RDWR | os.O_CREAT | os.O_EXCL,
                        mode=0o600,
                        label="registry.db",
                        display_path=reg_abs,
                    )
                    os.fchmod(dfd_reg, 0o600)
                    st_open = os.fstat(dfd_reg)
                    os.close(dfd_reg)
                except FileExistsError:
                    st_open = engine._check_safe_file_in_dir(dfd, reg_abs.name, label="registry.db", display_path=reg_abs)
                    if st_open is None:
                        raise FileNotFoundError(f"registry.db not found at {reg_abs}")
                    existed_nonempty = st_open.st_size > 0
            conn = engine._open_verified_sqlite_rw(dfd, reg_abs.parent, reg_abs.name, st_open, timeout=5.0)
            try:
                if existed_nonempty:
                    engine._validate_registry_conn(conn, reg_abs)
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                if existed_nonempty:
                    engine._validate_registry_conn(conn, reg_abs)
                conn.execute(engine.REGISTRY_SCHEMA_SQL)
                reg_cols = {r[1] for r in conn.execute("PRAGMA table_info(packs)").fetchall()}
                if "pack_root" not in reg_cols:
                    conn.execute("ALTER TABLE packs ADD COLUMN pack_root TEXT NOT NULL DEFAULT ''")
                existing_rows = conn.execute("SELECT id, upstream_db, local_db, pack_root FROM packs").fetchall()
                matched_expected = False
                for rid, r_up, r_loc, r_proot in existing_rows:
                    if rid == pack_id:
                        if fail_if_exists:
                            raise FileExistsError(f"pack {pack_id!r} is already registered in {reg_abs}")
                        if expected_existing_row is not None:
                            _assert_expected_reg_row(pack_id, reg_abs, rid, r_up, r_loc, r_proot, expected_existing_row)
                            matched_expected = True
                        continue
                    pair = [("upstream_db", up_abs), ("local_db", loc_abs), ("registry_db", reg_abs)]
                    if r_up:
                        pair.append((f"registered_upstream:{rid}", Path(r_up)))
                    if r_loc:
                        pair.append((f"registered_local:{rid}", Path(r_loc)))
                    engine._assert_distinct_db_paths(pair)
                if expected_existing_row is not None and not matched_expected:
                    raise ValueError(f"target user pack {pack_id!r} was removed from {reg_abs} during import")
                engine._upgrade_registry_rows_tx(conn, pack_id)
                conn.execute(
                    """INSERT INTO packs(
                        id, name, description, upstream_db, local_db, cli_path,
                        pack_root, repo_dir, upstream_repo, expected_routers, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        description = excluded.description,
                        upstream_db = excluded.upstream_db,
                        local_db = excluded.local_db,
                        cli_path = excluded.cli_path,
                        pack_root = excluded.pack_root,
                        repo_dir = excluded.repo_dir,
                        upstream_repo = excluded.upstream_repo,
                        expected_routers = excluded.expected_routers,
                        updated_at = excluded.updated_at""",
                    (
                        pack_id,
                        name,
                        description,
                        str(up_abs),
                        str(loc_abs),
                        cli_path,
                        pack_root,
                        repo_dir,
                        upstream_repo,
                        expected_routers,
                        now_iso,
                    ),
                )
                conn.commit()
            finally:
                conn.close()


def _register_headless_pack(
    reg_db: Path,
    pack_id: str,
    name: str,
    description: str,
    up_db: Path,
    local_db: Path,
) -> None:
    """Register a data-only pack (no CLI symlink or routers in ~/.agents/skills) in registry.db."""
    _register_pack_locked(reg_db, pack_id, name, description, up_db, local_db)


def _observed_pack_config() -> dict:
    return {
        "pack_id": OBSERVED_PACK_ID,
        "product": "opinionated-observed",
        "display_name": OBSERVED_PACK_NAME,
        "product_version": "1.0.0",
        "skill_name": "installed-skills-overview",
        "cli_name": "installed-skills-cli",
        "env_prefix": "OBSERVED_SKILLS",
        "local_dir_name": OBSERVED_PACK_ID,
        "description": OBSERVED_PACK_DESC,
        "invariants": [
            "Observed mirror is read-only toward source skill directories; user overrides stay in SQLite WAL local.db."
        ],
        "dispatch": [
            {"task": "Browse installed skills", "command": "{cli} skill"}
        ],
    }


def _load_snapshot_manifest(manifest_path: Path) -> tuple[dict, dict[str, dict], dict[str, str]]:
    """Return (raw_snap, skills_by_slug, slug_by_canonical_key)."""
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return {}, {}, {}
    try:
        snap = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}, {}
    by_slug: dict[str, dict] = {}
    by_canon: dict[str, str] = {}
    for entry in snap.get("skills") or []:
        if not isinstance(entry, dict):
            continue
        sl = entry.get("slug")
        ck = entry.get("canonical_key")
        if sl:
            by_slug[sl] = entry
        if sl and ck:
            by_canon[ck] = sl
    return snap, by_slug, by_canon


def _collect_observed_skills(
    report: dict,
    prev_slug_by_canon: dict[str, str] | None = None,
) -> tuple[list[dict], list[str]]:
    """Prepare normalized observed skill entries with stable deterministic slugs and docs."""
    collected: list[dict] = []
    warnings: list[str] = []

    candidates = [s for s in report["skills"] if s["tier"] in ACTIVE_OBSERVED_TIERS]
    candidates.sort(key=lambda s: (s["tier"], s["primary_tool"], s["name"], s["resolved_dir"]))
    slug_map = _assign_stable_slugs(candidates, prev_slug_by_canon or {})

    for item in candidates:
        slug = slug_map[item["canonical_key"]]
        rdir = Path(item["resolved_dir"])
        try:
            docs, file_hashes, doc_warns, _ = _read_safe_md_tree(rdir, root_boundary=rdir)
            warnings.extend(doc_warns)
        except (OSError, ValueError) as exc:
            warnings.append(f"skipped {rdir}: {exc}")
            continue
        if "SKILL.md" not in docs:
            warnings.append(f"skipped {rdir}: missing readable SKILL.md")
            continue
        raw_skill_md = docs["SKILL.md"]
        if not raw_skill_md.lstrip().startswith("---"):
            desc = item.get("description") or f"Observed {item['tier']} skill ({item['primary_tool']})"
            docs["SKILL.md"] = f"---\nname: {slug}\ndescription: {json.dumps(desc)}\n---\n\n{raw_skill_md}"
        collected.append({
            "slug": slug,
            "name": item["name"],
            "tier": item["tier"],
            "primary_tool": item["primary_tool"],
            "resolved_dir": item["resolved_dir"],
            "canonical_key": item["canonical_key"],
            "description": item["description"],
            "skill_md_sha256": item["skill_md_sha256"],
            "file_hashes": file_hashes,
            "docs": docs,
            "frontmatter_bytes": item["frontmatter_bytes"],
            "total_bytes": item["total_bytes"],
            "locations": item["locations"],
        })
    return collected, warnings


def _prepare_observed_snapshot(
    home: Path,
    droot: Path,
    reg: Path,
    manifest_path: Path,
    pack_dir: Path,
    up_db: Path,
    local_db: Path,
    *,
    extra_roots: tuple[Path, ...] | list[Path],
    project_dir: Path | None,
    os_stock_prefixes: tuple[str, ...],
    apply: bool,
) -> tuple[dict, list[dict], dict]:
    prev_snap, _, prev_canon_slugs = _load_snapshot_manifest(manifest_path)

    report = scan_installed_skills(
        home_dir=home,
        data_root=droot,
        registry_path=reg,
        extra_roots=extra_roots,
        project_dir=project_dir,
        os_stock_prefixes=os_stock_prefixes,
    )
    collected, warnings = _collect_observed_skills(report, prev_slug_by_canon=prev_canon_slugs)

    diff_preview = diff_observed_pack(
        home_dir=home,
        data_root=droot,
        registry_path=reg,
        extra_roots=extra_roots,
        project_dir=project_dir,
        os_stock_prefixes=os_stock_prefixes,
        report=report,
        collected=collected,
    )

    result = {
        "pack_id": OBSERVED_PACK_ID,
        "apply": bool(apply),
        "pack_dir": str(pack_dir),
        "upstream_db": str(up_db),
        "local_db": str(local_db),
        "registry_db": str(reg),
        "manifest_path": str(manifest_path),
        "skill_count": len(collected),
        "warnings": warnings,
        "had_previous_snapshot": bool(prev_snap),
        "diff": {
            "added_count": len(diff_preview["added"]),
            "removed_count": len(diff_preview["removed"]),
            "modified_count": len(diff_preview["modified"]),
            "unchanged_count": diff_preview["unchanged_count"],
            "override_review_needed_count": diff_preview["override_review_needed_count"],
        },
        "skills": [
            {
                "slug": item["slug"],
                "name": item["name"],
                "tier": item["tier"],
                "primary_tool": item["primary_tool"],
                "file_count": len(item["docs"]),
                "skill_md_sha256": item["skill_md_sha256"],
            }
            for item in collected
        ],
    }
    return prev_snap, collected, result


def sync_observed_pack(
    *,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
    apply: bool = False,
) -> dict:
    """Mirror all observed skills into the headless installed-skills dual-DB pack."""
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    pack_dir = droot / "packs" / OBSERVED_PACK_ID
    up_db = pack_dir / "upstream.db"
    local_dir = pack_dir / "local"
    local_db = local_dir / "local.db"
    manifest_path = pack_dir / "snapshot-manifest.json"

    if not apply:
        _, _, result = _prepare_observed_snapshot(
            home,
            droot,
            reg,
            manifest_path,
            pack_dir,
            up_db,
            local_db,
            extra_roots=extra_roots,
            project_dir=project_dir,
            os_stock_prefixes=os_stock_prefixes,
            apply=False,
        )
        return result

    with engine._open_safe_dir_fd(droot, label="data root", create=True, mode=0o700):
        pass
    with engine._open_safe_dir_fd(pack_dir, label="observed pack directory", create=True, mode=0o700) as pack_dfd:
        with engine._acquire_dir_lock(pack_dfd, pack_dir, ".sync.lock", label="observed sync lock"):
            _, collected, result = _prepare_observed_snapshot(
                home,
                droot,
                reg,
                manifest_path,
                pack_dir,
                up_db,
                local_db,
                extra_roots=extra_roots,
                project_dir=project_dir,
                os_stock_prefixes=os_stock_prefixes,
                apply=True,
            )

            pack_cfg = _observed_pack_config()
            if collected:
                pack_cfg["default_skill"] = collected[0]["slug"]

            work_dir = Path(tempfile.mkdtemp(dir=pack_dir, prefix=".stage-observed."))
            try:
                stage = work_dir / "stage"
                skills_stage = stage / "skills"
                skills_stage.mkdir(parents=True)
                for item in collected:
                    sdir = skills_stage / item["slug"]
                    sdir.mkdir()
                    for fn, content in item["docs"].items():
                        (sdir / fn).write_text(content, encoding="utf-8")

                cats_path = stage / "categories.json"
                cats_path.write_text(json.dumps({
                    TIER_VENDOR: "Vendor Built-In Skills",
                    TIER_OS_STOCK: "OS Stock Skills",
                    TIER_PLUGIN: "Plugin-Managed Skills",
                    TIER_USER: "User Standalone Skills",
                }), encoding="utf-8")

                corpus_path = stage / "problems.jsonl"
                corpus_path.write_text("", encoding="utf-8")

                staged_up = stage / "upstream.db"
                build_summary = build_upstream.build(
                    corpus_path,
                    cats_path,
                    staged_up,
                    skills_dirs=[skills_stage],
                    pack=pack_cfg,
                    product_version="1.0.0",
                    git_commit="",
                )
                _finalize_headless_upstream(staged_up)

                meta_for_local = {
                    "pack_id": OBSERVED_PACK_ID,
                    "local_dir_name": OBSERVED_PACK_ID,
                }
                _ensure_local_db_initialized(staged_up, local_dir, reg, meta_for_local)

                snapshot_payload = {
                    "schema_version": AUDIT_SCHEMA_VERSION,
                    "synced_at": _now_utc_iso(),
                    "pack_id": OBSERVED_PACK_ID,
                    "upstream_db": str(up_db),
                    "skills": [
                        {
                            "slug": item["slug"],
                            "name": item["name"],
                            "tier": item["tier"],
                            "primary_tool": item["primary_tool"],
                            "resolved_dir": item["resolved_dir"],
                            "canonical_key": item["canonical_key"],
                            "description": item["description"],
                            "skill_md_sha256": item["skill_md_sha256"],
                            "file_hashes": item["file_hashes"],
                            "doc_map": {fn: item["docs"][fn] for fn in sorted(item["docs"])},
                        }
                        for item in collected
                    ],
                }
                snapshot_text = json.dumps(snapshot_payload, indent=2) + "\n"

                had_prev_up = up_db.exists() and not up_db.is_symlink()
                prev_up_backup = work_dir / "prev-upstream.db"
                if had_prev_up:
                    shutil.copy2(up_db, prev_up_backup)

                had_prev_manifest = manifest_path.exists() and not manifest_path.is_symlink()
                prev_manifest_text = manifest_path.read_text(encoding="utf-8") if had_prev_manifest else ""
            except BaseException:
                shutil.rmtree(work_dir, ignore_errors=True)
                raise

            try:
                os.replace(staged_up, up_db)
                _atomic_write_text(manifest_path, snapshot_text, mode=0o600)
                _register_headless_pack(reg, OBSERVED_PACK_ID, OBSERVED_PACK_NAME, OBSERVED_PACK_DESC, up_db, local_db)
            except BaseException:
                rollback_ok = True
                try:
                    if had_prev_up and prev_up_backup.exists():
                        os.replace(prev_up_backup, up_db)
                    elif not had_prev_up and (up_db.exists() or up_db.is_symlink()):
                        up_db.unlink()
                except OSError:
                    rollback_ok = False
                try:
                    if had_prev_manifest:
                        _atomic_write_text(manifest_path, prev_manifest_text, mode=0o600)
                    elif not had_prev_manifest and (manifest_path.exists() or manifest_path.is_symlink()):
                        manifest_path.unlink()
                except OSError:
                    rollback_ok = False
                if rollback_ok:
                    shutil.rmtree(work_dir, ignore_errors=True)
                raise

            shutil.rmtree(work_dir, ignore_errors=True)
            build_summary["out"] = str(up_db)
            build_summary["sha256"] = _sha256_bytes(up_db.read_bytes())
            build_summary["size_bytes"] = up_db.stat().st_size
            result["build_summary"] = build_summary
            return result


def _load_active_local_overrides(local_db: Path) -> list[dict]:
    if not local_db.is_file() or local_db.is_symlink():
        return []
    try:
        conn = sqlite3.connect(f"file:{local_db}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT id, kind, title, source_slug, relation, updated_at "
            "FROM local_entries WHERE active = 1 AND kind = 'override' ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _matching_override_ids(slug: str, active_overrides: list[dict]) -> list[str]:
    prefix_slash = f"skill:{slug}/"
    prefix_hash = f"skill:{slug}#"
    exact_skill = f"skill:{slug}"
    matched = []
    for ov in active_overrides:
        src = str(ov.get("source_slug") or "").strip()
        if src == slug or src == exact_skill or src.startswith(prefix_slash) or src.startswith(prefix_hash):
            matched.append(str(ov["id"]))
    return matched


def _unified_text_diff(old_txt: str, cur_txt: str, fromfile: str, tofile: str, context_lines: int) -> str:
    old_lines = old_txt.splitlines(keepends=True)
    cur_lines = cur_txt.splitlines(keepends=True)
    out_lines: list[str] = []
    for line in difflib.unified_diff(
        old_lines,
        cur_lines,
        fromfile=fromfile,
        tofile=tofile,
        n=context_lines,
    ):
        if line.endswith("\n"):
            out_lines.append(line[:-1])
        else:
            out_lines.append(line)
            out_lines.append("\\ No newline at end of file")
    return "\n".join(out_lines)


def _collect_source_drifts(
    droot: Path,
    reg: Path,
    *,
    context_lines: int = 3,
    displaced_dirs: set[tuple[str, str, str]] | None = None,
) -> list[dict]:
    """Detect upstream edits or removals for skills recorded in <pack_dir>/imported-sources.json."""
    packs_dir = droot / "packs"
    if not packs_dir.is_dir():
        return []
    reg_by_id = {pr["id"]: pr for pr in _load_registry_pack_roots(reg) if pr.get("id")}
    skip_displaced = displaced_dirs or set()
    drifts: list[dict] = []
    for pdir in sorted(packs_dir.iterdir()):
        if pdir.name == OBSERVED_PACK_ID or _verified_user_pack_entry(pdir, reg_by_id) is None:
            continue
        src_manifest_path = pdir / IMPORTED_SOURCES_FILE
        src_manifest = _read_safe_json_file(src_manifest_path, max_bytes=MAX_MANIFEST_JSON_BYTES)
        if not src_manifest:
            continue
        skills_map = src_manifest.get("skills")
        if not isinstance(skills_map, dict):
            continue
        for slug in sorted(skills_map.keys()):
            rec = skills_map.get(slug)
            if not isinstance(rec, dict):
                continue
            raw_res_dir = str(rec.get("resolved_dir") or "").strip()
            source_path = str(rec.get("source_path") or raw_res_dir)
            source_tier = str(rec.get("source_tier") or TIER_USER)
            old_hashes = rec.get("file_hashes") if isinstance(rec.get("file_hashes"), dict) else {}
            old_docs = rec.get("doc_map") if isinstance(rec.get("doc_map"), dict) else {}
            if not raw_res_dir or not os.path.isabs(raw_res_dir):
                continue
            if (raw_res_dir, pdir.name, slug) in skip_displaced:
                continue
            res_dir = Path(raw_res_dir)
            try:
                if not res_dir.is_dir() or res_dir.is_symlink() or not (res_dir / "SKILL.md").is_file() or (res_dir / "SKILL.md").is_symlink():
                    drifts.append({
                        "pack_id": pdir.name,
                        "slug": slug,
                        "name": slug,
                        "source_path": source_path,
                        "resolved_dir": raw_res_dir,
                        "source_tier": source_tier,
                        "status": "removed",
                        "byte_delta": -sum(len(str(v).encode("utf-8")) for v in old_docs.values()),
                        "file_diffs": [],
                    })
                    continue
                stub_meta = _read_stub_marker(res_dir)
                if stub_meta is not None and stub_meta.get("pack_id") == pdir.name and stub_meta.get("slug") == slug:
                    continue
                cur_docs, cur_hashes, _, _ = _read_safe_md_tree(res_dir, root_boundary=res_dir)
            except (OSError, ValueError):
                drifts.append({
                    "pack_id": pdir.name,
                    "slug": slug,
                    "name": slug,
                    "source_path": source_path,
                    "resolved_dir": raw_res_dir,
                    "source_tier": source_tier,
                    "status": "removed",
                    "byte_delta": -sum(len(str(v).encode("utf-8")) for v in old_docs.values()),
                    "file_diffs": [],
                })
                continue
            if "SKILL.md" not in cur_docs:
                drifts.append({
                    "pack_id": pdir.name,
                    "slug": slug,
                    "name": slug,
                    "source_path": source_path,
                    "resolved_dir": raw_res_dir,
                    "source_tier": source_tier,
                    "status": "removed",
                    "byte_delta": -sum(len(str(v).encode("utf-8")) for v in old_docs.values()),
                    "file_diffs": [],
                })
                continue
            if cur_hashes == old_hashes and set(cur_docs.keys()) == set(old_docs.keys()):
                continue
            file_diffs: list[dict] = []
            for fn in sorted(set(old_docs) | set(cur_docs)):
                in_old = fn in old_docs
                in_cur = fn in cur_docs
                old_txt = str(old_docs.get(fn, ""))
                cur_txt = str(cur_docs.get(fn, ""))
                if in_old == in_cur and old_txt == cur_txt:
                    continue
                fstatus = "modified" if (in_old and in_cur) else ("added" if in_cur else "removed")
                udiff = _unified_text_diff(
                    old_txt,
                    cur_txt,
                    f"imported/{pdir.name}/{slug}/{fn}" if in_old else "/dev/null",
                    f"source/{pdir.name}/{slug}/{fn}" if in_cur else "/dev/null",
                    context_lines,
                )
                file_diffs.append({
                    "file": fn,
                    "status": fstatus,
                    "old_bytes": len(old_txt.encode("utf-8")),
                    "new_bytes": len(cur_txt.encode("utf-8")),
                    "unified_diff": udiff,
                })
            old_total = sum(len(str(v).encode("utf-8")) for v in old_docs.values())
            cur_total = sum(len(str(v).encode("utf-8")) for v in cur_docs.values())
            drifts.append({
                "pack_id": pdir.name,
                "slug": slug,
                "name": slug,
                "source_path": source_path,
                "resolved_dir": raw_res_dir,
                "source_tier": source_tier,
                "status": "modified",
                "byte_delta": cur_total - old_total,
                "file_diffs": file_diffs,
            })
    return drifts


def _collect_latest_displaced_records(droot: Path) -> dict[str, dict]:
    displaced_root = droot / "displaced"
    if not displaced_root.is_dir() or displaced_root.is_symlink():
        return {}
    latest_by_entry: dict[str, dict] = {}
    batches = sorted(
        (b for b in displaced_root.iterdir() if b.is_dir() and not b.is_symlink()),
        key=lambda p: p.name,
    )
    for batch in batches:
        mdata = _read_safe_json_file(batch / "manifest.json", max_bytes=MAX_AUX_MANIFEST_BYTES)
        if not mdata or mdata.get("status") != "committed":
            continue
        if mdata.get("restored_at"):
            continue
        records = mdata.get("records")
        if not isinstance(records, list):
            continue
        for rec in records:
            if not isinstance(rec, dict):
                continue
            ep = str(rec.get("entry_path") or "").strip()
            pid = str(rec.get("imported_pack_id") or "").strip()
            slug = str(rec.get("imported_slug") or "").strip()
            if not ep or not os.path.isabs(ep) or not pid or not slug:
                continue
            latest_by_entry[ep] = rec
    return latest_by_entry


def _collect_reappeared_slots(
    droot: Path,
    reg: Path,
    *,
    latest_by_entry: dict[str, dict] | None = None,
) -> list[dict]:
    """Detect displaced or stubbed skill slots overwritten back by an external updater."""
    if latest_by_entry is None:
        latest_by_entry = _collect_latest_displaced_records(droot)
    if not latest_by_entry:
        return []
    reg_by_id = {pr["id"]: pr for pr in _load_registry_pack_roots(reg) if pr.get("id")}

    reappeared: list[dict] = []
    for ep in sorted(latest_by_entry.keys()):
        rec = latest_by_entry[ep]
        pid = str(rec["imported_pack_id"])
        slug = str(rec["imported_slug"])
        pdir = droot / "packs" / pid
        if _verified_user_pack_entry(pdir, reg_by_id) is None:
            continue
        if not (pdir / "source" / "skills" / slug / "SKILL.md").is_file():
            continue
        entry_p = Path(ep)
        try:
            st = os.lstat(entry_p)
        except OSError:
            continue
        sym_target = ""
        is_reappeared = False
        if stat.S_ISLNK(st.st_mode):
            try:
                sym_target = os.readlink(entry_p)
            except OSError:
                sym_target = ""
            is_reappeared = True
        elif stat.S_ISDIR(st.st_mode):
            stub_meta = _read_stub_marker(entry_p)
            skill_md = entry_p / "SKILL.md"
            if stub_meta is None and skill_md.is_file() and not skill_md.is_symlink():
                is_reappeared = True
        if is_reappeared:
            reappeared.append({
                "entry_path": ep,
                "tool": str(rec.get("tool") or ""),
                "name": str(rec.get("name") or slug),
                "tier": str(rec.get("tier") or TIER_USER),
                "pack_id": pid,
                "slug": slug,
                "replacement_kind": str(rec.get("replacement_kind") or "displace"),
                "symlink_target": sym_target,
            })
    return reappeared


def diff_observed_pack(
    *,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
    context_lines: int = 3,
    report: dict | None = None,
    collected: list[dict] | None = None,
) -> dict:
    """Compare live installed skills against the installed-skills snapshot and surface override reviews."""
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    pack_dir = droot / "packs" / OBSERVED_PACK_ID
    manifest_path = pack_dir / "snapshot-manifest.json"
    local_db = pack_dir / "local" / "local.db"

    snap, prev_skills, prev_canon_slugs = _load_snapshot_manifest(manifest_path)
    synced_at = str(snap.get("synced_at") or "")

    if report is None:
        report = scan_installed_skills(
            home_dir=home,
            data_root=droot,
            registry_path=reg,
            extra_roots=extra_roots,
            project_dir=project_dir,
            os_stock_prefixes=os_stock_prefixes,
        )
    if collected is None:
        collected, _ = _collect_observed_skills(report, prev_slug_by_canon=prev_canon_slugs)

    active_overrides = _load_active_local_overrides(local_db)
    live_by_slug = {item["slug"]: item for item in collected}

    added: list[dict] = []
    removed: list[dict] = []
    modified: list[dict] = []
    unchanged_count = 0

    for slug in sorted(set(live_by_slug) - set(prev_skills)):
        cur = live_by_slug[slug]
        ov_ids = _matching_override_ids(slug, active_overrides)
        added.append({
            "slug": slug,
            "name": cur["name"],
            "tier": cur["tier"],
            "primary_tool": cur["primary_tool"],
            "total_bytes": cur["total_bytes"],
            "active_override_ids": ov_ids,
        })

    for slug in sorted(set(prev_skills) - set(live_by_slug)):
        old = prev_skills[slug]
        ov_ids = _matching_override_ids(slug, active_overrides)
        removed.append({
            "slug": slug,
            "name": old.get("name", slug),
            "tier": old.get("tier", ""),
            "primary_tool": old.get("primary_tool", ""),
            "has_active_override": bool(ov_ids),
            "active_override_ids": ov_ids,
            "override_review_needed": bool(ov_ids),
        })

    for slug in sorted(set(live_by_slug) & set(prev_skills)):
        cur = live_by_slug[slug]
        old = prev_skills[slug]
        old_docs = old.get("doc_map") or {}
        cur_docs = cur.get("docs") or {}
        old_hashes = old.get("file_hashes") or {}
        cur_hashes = cur.get("file_hashes") or {}
        if (
            old_hashes == cur_hashes
            and old.get("skill_md_sha256") == cur.get("skill_md_sha256")
            and set(old_docs.keys()) == set(cur_docs.keys())
        ):
            unchanged_count += 1
            continue

        file_diffs: list[dict] = []
        all_files = sorted(set(old_docs) | set(cur_docs))
        for fn in all_files:
            in_old = fn in old_docs
            in_cur = fn in cur_docs
            old_txt = old_docs.get(fn, "")
            cur_txt = cur_docs.get(fn, "")
            if in_old == in_cur and old_txt == cur_txt:
                continue
            status = "modified" if (in_old and in_cur) else ("added" if in_cur else "removed")
            udiff = _unified_text_diff(
                old_txt,
                cur_txt,
                f"snapshot/{slug}/{fn}" if in_old else "/dev/null",
                f"live/{slug}/{fn}" if in_cur else "/dev/null",
                context_lines,
            )
            file_diffs.append({
                "file": fn,
                "status": status,
                "old_bytes": len(old_txt.encode("utf-8")),
                "new_bytes": len(cur_txt.encode("utf-8")),
                "unified_diff": udiff,
            })

        old_total = sum(len(v.encode("utf-8")) for v in old_docs.values())
        cur_total = sum(len(v.encode("utf-8")) for v in cur_docs.values())
        ov_ids = _matching_override_ids(slug, active_overrides)
        modified.append({
            "slug": slug,
            "name": cur["name"],
            "tier": cur["tier"],
            "primary_tool": cur["primary_tool"],
            "byte_delta": cur_total - old_total,
            "has_active_override": bool(ov_ids),
            "active_override_ids": ov_ids,
            "override_review_needed": bool(ov_ids),
            "file_diffs": file_diffs,
        })

    override_review_needed_count = sum(1 for m in modified if m["override_review_needed"]) + sum(
        1 for r in removed if r["override_review_needed"]
    )
    latest_displaced = _collect_latest_displaced_records(droot)
    displaced_dirs = {
        (ep, str(rec.get("imported_pack_id") or ""), str(rec.get("imported_slug") or ""))
        for ep, rec in latest_displaced.items()
        if rec.get("kind") == "directory"
    }
    source_drifts = _collect_source_drifts(droot, reg, context_lines=context_lines, displaced_dirs=displaced_dirs)
    reappeared_slots = _collect_reappeared_slots(droot, reg, latest_by_entry=latest_displaced)
    total_drift_count = (
        len(added) + len(removed) + len(modified) + len(source_drifts) + len(reappeared_slots)
    )

    return {
        "pack_id": OBSERVED_PACK_ID,
        "has_snapshot": bool(prev_skills),
        "synced_at": synced_at,
        "checked_at": _now_utc_iso(),
        "added": added,
        "removed": removed,
        "modified": modified,
        "source_drifts": source_drifts,
        "reappeared_slots": reappeared_slots,
        "unchanged_count": unchanged_count,
        "override_review_needed_count": override_review_needed_count,
        "total_drift_count": total_drift_count,
    }


def drift_summary(
    *,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
) -> dict:
    """Return compact skill drift counts across observed mirror, imported sources, and displaced slots."""
    diff = diff_observed_pack(
        home_dir=home_dir,
        data_root=data_root,
        registry_path=registry_path,
        extra_roots=extra_roots,
        project_dir=project_dir,
        os_stock_prefixes=os_stock_prefixes,
    )
    return {
        "has_snapshot": diff["has_snapshot"],
        "added_count": len(diff["added"]),
        "removed_count": len(diff["removed"]),
        "modified_count": len(diff["modified"]),
        "source_drift_count": len(diff["source_drifts"]),
        "reappeared_count": len(diff["reappeared_slots"]),
        "override_review_needed_count": diff["override_review_needed_count"],
        "total_drift_count": diff["total_drift_count"],
        "checked_at": diff["checked_at"],
    }


def _env_prefix_for_pack(pack_id: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9]+", "_", pack_id.upper()).strip("_") or "OPINIONATED_PACK"
    if cleaned[0].isdigit():
        cleaned = f"PACK_{cleaned}"
    return cleaned


def _rebuild_user_pack(
    pack_dir: Path,
    pack_cfg: dict,
    local_dir: Path,
    reg_db: Path,
    *,
    fail_if_registered: bool = False,
    expected_existing_row: dict | None = None,
) -> dict:
    src_dir = pack_dir / "source"
    rendered_dir = pack_dir / "rendered"

    if expected_existing_row is not None:
        live_rows = {pr["id"]: pr for pr in _load_registry_pack_roots(reg_db) if pr.get("id")}
        live_row = live_rows.get(pack_cfg["pack_id"])
        if live_row is None:
            raise ValueError(f"target user pack {pack_cfg['pack_id']!r} was removed from {reg_db} during import")
        _assert_expected_reg_row(
            pack_cfg["pack_id"],
            _abs_no_deref(reg_db),
            live_row["id"],
            live_row.get("upstream_db"),
            live_row.get("local_db"),
            live_row.get("pack_root"),
            expected_existing_row,
        )
    summary = render_pack.render_pack(
        pack_cfg,
        rendered_dir,
        build_db=True,
        corpus_path=src_dir / "problems.jsonl",
        categories_path=src_dir / "categories.json",
        skills_dirs=[src_dir / "skills"],
        pack_dir=src_dir,
        pack_path=src_dir / "pack.json",
        git_commit="",
    )
    up_db = rendered_dir / pack_cfg["skill_name"] / "data" / "upstream.db"
    cli_path = rendered_dir / pack_cfg["skill_name"] / "scripts" / pack_cfg["cli_name"]
    if expected_existing_row is not None:
        prev_registered_local = _abs_no_deref(expected_existing_row["local_db"])
    elif fail_if_registered:
        prev_registered_local = None
    else:
        prev_registered_local = _lookup_registered_local_db(reg_db, pack_cfg["pack_id"])
    local_db = _ensure_local_db_initialized(up_db, local_dir, reg_db, pack_cfg)
    if prev_registered_local is not None:
        _migrate_legacy_local_db(prev_registered_local, local_dir, up_db, reg_db, pack_cfg)
    routers_str = ",".join(
        r["name"] for r in (pack_cfg.get("routers") or []) if isinstance(r, dict) and r.get("name")
    )
    if fail_if_registered or expected_existing_row is not None:
        _register_pack_locked(
            reg_db,
            pack_cfg["pack_id"],
            pack_cfg["display_name"],
            pack_cfg["description"],
            up_db,
            local_db,
            cli_path=str(cli_path),
            pack_root=str(rendered_dir),
            repo_dir="",
            upstream_repo=pack_cfg.get("upstream_repo", ""),
            expected_routers=routers_str,
            fail_if_exists=fail_if_registered,
            expected_existing_row=expected_existing_row,
        )
    else:
        engine.register_pack(
            pack_id=pack_cfg["pack_id"],
            name=pack_cfg["display_name"],
            description=pack_cfg["description"],
            upstream_db=str(up_db),
            local_db=str(local_db),
            cli_path=str(cli_path),
            pack_root=str(rendered_dir),
            repo_dir="",
            upstream_repo=pack_cfg.get("upstream_repo", ""),
            reg_path=str(reg_db),
        )
    return {
        "render_summary": summary,
        "upstream_db": str(up_db),
        "local_db": str(local_db),
        "cli_path": str(cli_path),
    }


def _registry_pack_exists(registry_path: Path, pack_id: str) -> bool:
    reg = _abs_no_deref(registry_path)
    st = engine._check_safe_regular_file(reg, label="registry.db", allow_missing=True)
    if st is None:
        return False
    conn = sqlite3.connect(f"file:{reg}?mode=ro", uri=True, timeout=5.0)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(packs)").fetchall()}
        if "id" not in cols:
            return False
        row = conn.execute("SELECT 1 FROM packs WHERE id = ? LIMIT 1", (pack_id,)).fetchone()
        return row is not None
    finally:
        conn.close()


def init_user_pack(
    pack_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
) -> dict:
    """Scaffold a user-owned custom pack/corpus, build its dual DBs, and register it."""
    if not isinstance(pack_id, str) or not build_upstream.PACK_ID_RE.fullmatch(pack_id):
        raise ValueError(f"invalid pack_id {pack_id!r} (expected lowercase slug matching ^[a-z0-9][a-z0-9-]{{0,127}}$)")
    if pack_id == OBSERVED_PACK_ID:
        raise ValueError(f"pack_id {OBSERVED_PACK_ID!r} is reserved for the observed mirror pack")

    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    if _registry_pack_exists(reg, pack_id):
        raise FileExistsError(f"pack {pack_id!r} is already registered in {reg}")

    display_name = (name or f"Custom Pack: {pack_id}").strip()
    desc = (description or f"User-managed Opinionated AI pack ({pack_id}).").strip()
    cli_name = f"{pack_id}-cli" if not pack_id.endswith("-cli") else pack_id
    pack_cfg = {
        "pack_id": pack_id,
        "product": pack_id,
        "display_name": display_name,
        "product_version": "0.1.0",
        "skill_name": pack_id,
        "cli_name": cli_name,
        "env_prefix": _env_prefix_for_pack(pack_id),
        "local_dir_name": pack_id,
        "description": desc,
        "invariants": [
            "Keep troubleshooting facts grounded in verified local notes or cited sources.",
            "Record host-specific overrides in local.db rather than editing upstream.db.",
        ],
        "dispatch": [
            {"task": "Search pack corpus and skills", "command": "{cli} search \"query\""},
            {"task": "Inspect a skill or record", "command": "{cli} get <id>"},
        ],
        "routers": [],
    }
    build_upstream.validate_pack(pack_cfg)
    local_dir = _user_pack_local_dir(home, pack_id, pack_cfg=pack_cfg)

    with engine._open_safe_dir_fd(droot, label="data root", create=True, mode=0o700):
        pass
    packs_root = droot / "packs"
    with engine._open_safe_dir_fd(packs_root, label="packs root", create=True, mode=0o700) as packs_dfd:
        with engine._acquire_dir_lock(packs_dfd, packs_root, ".pack-init.lock", label="pack init lock"):
            if _registry_pack_exists(reg, pack_id):
                raise FileExistsError(f"pack {pack_id!r} is already registered in {reg}")

            pack_dir = packs_root / pack_id
            src_dir = pack_dir / "source"
            skills_dir = src_dir / "skills"
            if (src_dir / "pack.json").exists():
                raise FileExistsError(f"pack {pack_id!r} already exists at {pack_dir}")

            existed_pack_dir = pack_dir.exists() or pack_dir.is_symlink()
            committed_registry = False
            try:
                skills_dir.mkdir(parents=True, exist_ok=True)
                with engine._open_safe_dir_fd(local_dir, label="local directory", create=True, mode=0o700):
                    pass

                _atomic_write_text(src_dir / "pack.json", json.dumps(pack_cfg, indent=2) + "\n", mode=0o644)
                _atomic_write_text(src_dir / "categories.json", json.dumps({"general": "General"}, indent=2) + "\n", mode=0o644)
                _atomic_write_text(src_dir / "problems.jsonl", "", mode=0o644)

                built = _rebuild_user_pack(pack_dir, pack_cfg, local_dir, reg, fail_if_registered=True)
                committed_registry = True
            except BaseException:
                is_reg = committed_registry
                if not is_reg:
                    try:
                        is_reg = _registry_pack_exists(reg, pack_id)
                    except (OSError, sqlite3.Error, ValueError):
                        is_reg = True
                if not is_reg and not existed_pack_dir and pack_dir.exists() and not pack_dir.is_symlink():
                    shutil.rmtree(pack_dir, ignore_errors=True)
                raise
    return {
        "pack_id": pack_id,
        "name": display_name,
        "pack_dir": str(pack_dir),
        "source_dir": str(src_dir),
        "registry_db": str(reg),
        **built,
    }


def _find_default_scout_bin(explicit: Path | str | None = None) -> Path | None:
    if explicit:
        cand = Path(os.path.expanduser(str(explicit)))
        return cand if cand.is_file() and os.access(cand, os.X_OK) else None
    found = shutil.which("scout")
    if found:
        return Path(found)
    home_cand = Path.home() / "Projects" / "Public" / "Luddite-Scout" / "bin" / "scout"
    if home_cand.is_file() and os.access(home_cand, os.X_OK):
        return home_cand
    return None


def _run_scout_preflight(
    target_dir: Path,
    *,
    scout_bin: Path | str | None = None,
    skip_scout: bool = False,
    allow_findings: bool = False,
) -> dict:
    if skip_scout:
        return {"status": "skipped", "exit_code": None, "summary": "skipped by flag", "findings": False}
    exe = _find_default_scout_bin(scout_bin)
    if exe is None:
        return {"status": "unavailable", "exit_code": None, "summary": "luddite-scout binary not found", "findings": False}
    proc = subprocess.run(
        [str(exe), "--agent", "--dir", str(target_dir)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part).strip()
    if proc.returncode == 0:
        return {"status": "clean", "exit_code": 0, "summary": combined or "clean", "findings": False}
    if not allow_findings:
        raise ValueError(
            f"Luddite Scout blocked import of {target_dir} (exit {proc.returncode}): {combined or 'findings detected'}"
        )
    return {"status": "findings-allowed", "exit_code": proc.returncode, "summary": combined, "findings": True}


def _verified_user_pack_entry(pdir: Path, reg_by_id: dict[str, dict]) -> dict | None:
    """Return verified registry row iff pdir is an active, un-aliased user pack matching its registered root."""
    if not pdir.is_dir() or pdir.is_symlink() or pdir.name == OBSERVED_PACK_ID:
        return None
    reg_row = reg_by_id.get(pdir.name)
    if not reg_row or not reg_row.get("pack_root"):
        return None
    rendered_dir = pdir / "rendered"
    if not rendered_dir.is_dir() or rendered_dir.is_symlink():
        return None
    try:
        expected_rendered = str(rendered_dir.resolve(strict=True))
    except OSError:
        return None
    if reg_row["pack_root"] != expected_rendered:
        return None
    pack_json = pdir / "source" / "pack.json"
    if not pack_json.is_file() or pack_json.is_symlink():
        return None
    return reg_row


def _compute_import_source_sha256(
    resolved_dir: Path,
    file_hashes: dict[str, str],
    non_md_paths: list[str],
    warnings: list[str],
    *,
    target_pack_reg: dict | None = None,
) -> str:
    """Compute a deterministic digest covering regular files, symlink targets, excluded dirs, and warnings."""
    del non_md_paths  # Direct os.walk below covers every regular file, symlink, and excluded subdir.
    entries: list[list[str]] = []
    for cur_root, dirs, files in os.walk(resolved_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            cand = cur_path / d
            rel_dir = cand.relative_to(resolved_dir).as_posix() + "/"
            if cand.is_symlink():
                try:
                    entries.append([rel_dir, "symlink_dir", os.readlink(cand)])
                except OSError:
                    entries.append([rel_dir, "symlink_dir", ""])
                continue
            if d in {".git", "__pycache__", ".trash"}:
                entries.append([rel_dir, "excluded_dir", ""])
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for fn in sorted(files):
            cand = cur_path / fn
            rel = cand.relative_to(resolved_dir).as_posix()
            try:
                st_cand = cand.lstat()
            except OSError:
                entries.append([rel, "missing", ""])
                continue
            if stat.S_ISLNK(st_cand.st_mode):
                try:
                    entries.append([rel, "symlink_file", os.readlink(cand)])
                except OSError:
                    entries.append([rel, "symlink_file", ""])
            elif stat.S_ISREG(st_cand.st_mode):
                if rel in file_hashes:
                    entries.append([rel, "md", file_hashes[rel]])
                else:
                    try:
                        h = hashlib.sha256()
                        with cand.open("rb") as fh:
                            while True:
                                chunk = fh.read(65536)
                                if not chunk:
                                    break
                                h.update(chunk)
                        entries.append([rel, "file", h.hexdigest()])
                    except OSError:
                        entries.append([rel, "unreadable", ""])
            else:
                entries.append([rel, "other", str(stat.S_IFMT(st_cand.st_mode))])
    entries.sort()
    canonical = json.dumps(
        {
            "entries": entries,
            "warnings": sorted(warnings),
            "target_pack": (
                {
                    "id": target_pack_reg.get("id", ""),
                    "pack_root": target_pack_reg.get("pack_root", ""),
                    "upstream_db": target_pack_reg.get("upstream_db", ""),
                    "local_db": target_pack_reg.get("local_db", ""),
                }
                if target_pack_reg is not None
                else {}
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(canonical)


def import_skill_to_pack(
    skill_path: Path | str,
    pack_id: str,
    *,
    slug: str | None = None,
    include_os_stock: bool = False,
    apply: bool = False,
    expected_source_sha256: str | None = None,
    scout_bin: Path | str | None = None,
    skip_scout: bool = False,
    allow_scout_findings: bool = False,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
) -> dict:
    """Import an actionable installed skill directory into a user-owned pack."""
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    cand = _abs_no_deref(skill_path)
    if not cand.exists() and not cand.is_symlink():
        raise FileNotFoundError(f"skill path not found: {cand}")

    reg_rows = _load_registry_pack_roots(reg)
    reg_by_id = {pr["id"]: pr for pr in reg_rows if pr.get("id")}
    is_sym = cand.is_symlink()
    tier, managed_pid, resolved, _ = _classify_entry(
        cand,
        is_sym,
        TIER_USER,
        reg_rows,
        os_stock_prefixes,
        home_dir=home,
    )
    if tier == TIER_BROKEN or resolved is None:
        raise ValueError(f"refusing invalid or broken skill path: {cand}")
    if tier == TIER_MANAGED:
        raise ValueError(f"refusing managed Opinionated AI skill from pack {managed_pid!r}: {cand}")
    if tier in {TIER_VENDOR, TIER_PLUGIN}:
        raise ValueError(f"refusing read-only {tier} skill: {cand}")
    if tier == TIER_OS_STOCK and not include_os_stock:
        raise ValueError(f"refusing OS stock skill without include_os_stock=True: {cand}")

    if pack_id == OBSERVED_PACK_ID:
        raise ValueError(f"cannot import directly into {OBSERVED_PACK_ID!r}; use sync-observed or choose a user pack")
    pack_dir = droot / "packs" / pack_id
    src_dir = pack_dir / "source"
    pack_json = src_dir / "pack.json"
    verified_reg = _verified_user_pack_entry(pack_dir, reg_by_id)
    if verified_reg is None:
        raise ValueError(
            f"target user pack {pack_id!r} is missing, unregistered, or does not match registered pack_root in {reg}"
        )

    docs, file_hashes, warnings, non_md_paths = _read_safe_md_tree(resolved, root_boundary=resolved)
    if "SKILL.md" not in docs:
        raise ValueError(f"missing readable SKILL.md inside {resolved}")

    source_sha256 = _compute_import_source_sha256(
        resolved,
        file_hashes,
        non_md_paths,
        warnings,
        target_pack_reg=verified_reg,
    )
    if apply and expected_source_sha256 is not None:
        exp_src = expected_source_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp_src):
            raise ValueError(f"invalid expected_source_sha256 {expected_source_sha256!r} (expected 64-char hex digest)")
        if exp_src != source_sha256:
            raise ValueError(
                f"import source changed since preview (expected {exp_src}, current {source_sha256}); run preview again"
            )

    target_slug = _slug_part(slug or cand.name)
    if not build_upstream.SLUG_RE.fullmatch(target_slug):
        raise ValueError(f"invalid target skill slug: {target_slug!r}")

    scout_result = _run_scout_preflight(
        resolved,
        scout_bin=scout_bin,
        skip_scout=skip_scout,
        allow_findings=allow_scout_findings,
    )

    skill_md_raw = docs["SKILL.md"].encode("utf-8")
    meta, fm_bytes, _ = _parse_skill_meta(skill_md_raw)
    dest_skill_dir = src_dir / "skills" / target_slug

    res_payload = {
        "pack_id": pack_id,
        "source_path": str(cand),
        "resolved_dir": str(resolved),
        "source_tier": tier,
        "target_slug": target_slug,
        "target_dir": str(dest_skill_dir),
        "apply": bool(apply),
        "file_count": len(docs),
        "files": sorted(docs.keys()),
        "non_md_files": non_md_paths,
        "skill_md_sha256": file_hashes["SKILL.md"],
        "source_sha256": source_sha256,
        "frontmatter_bytes": fm_bytes,
        "total_bytes": sum(len(v.encode("utf-8")) for v in docs.values()),
        "scout": scout_result,
        "warnings": warnings,
    }
    if not apply:
        return res_payload

    prev_pack_json_text = pack_json.read_text(encoding="utf-8")
    pack_cfg = json.loads(prev_pack_json_text)
    local_dir = _user_pack_local_dir(home, pack_id, pack_cfg=pack_cfg)

    # Stage new skill and snapshot rendered output BEFORE moving dest_skill_dir.
    work_dir = Path(tempfile.mkdtemp(dir=pack_dir, prefix=f".stage-import-{target_slug}."))
    staged_skill = work_dir / "new-skill"
    backup_skill = work_dir / "prev-skill"
    rendered_dir = pack_dir / "rendered"
    backup_rendered = work_dir / "prev-rendered"
    try:
        staged_skill.mkdir()
        for fn, text in docs.items():
            (staged_skill / fn).write_text(text, encoding="utf-8")
            os.chmod(staged_skill / fn, 0o644)

        had_existing = dest_skill_dir.exists() or dest_skill_dir.is_symlink()
        had_rendered = rendered_dir.exists()
        if had_rendered:
            shutil.copytree(rendered_dir, backup_rendered, symlinks=True)
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise

    try:
        if had_existing:
            os.replace(dest_skill_dir, backup_skill)
        os.replace(staged_skill, dest_skill_dir)
        if not pack_cfg.get("default_skill"):
            pack_cfg["default_skill"] = target_slug
            _atomic_write_text(pack_json, json.dumps(pack_cfg, indent=2) + "\n", mode=0o644)
        built = _rebuild_user_pack(
            pack_dir,
            pack_cfg,
            local_dir,
            reg,
            expected_existing_row=verified_reg,
        )
    except BaseException:
        rollback_ok = True
        try:
            if had_existing:
                if backup_skill.exists() or backup_skill.is_symlink():
                    if dest_skill_dir.exists() or dest_skill_dir.is_symlink():
                        if dest_skill_dir.is_symlink() or dest_skill_dir.is_file():
                            dest_skill_dir.unlink()
                        else:
                            shutil.rmtree(dest_skill_dir)
                    os.replace(backup_skill, dest_skill_dir)
            elif dest_skill_dir.exists() or dest_skill_dir.is_symlink():
                if dest_skill_dir.is_symlink() or dest_skill_dir.is_file():
                    dest_skill_dir.unlink()
                else:
                    shutil.rmtree(dest_skill_dir)
        except OSError:
            rollback_ok = False
        try:
            _atomic_write_text(pack_json, prev_pack_json_text, mode=0o644)
        except OSError:
            rollback_ok = False
        try:
            if had_rendered and backup_rendered.exists():
                if rendered_dir.exists():
                    failed_rendered = work_dir / "failed-rendered"
                    os.replace(rendered_dir, failed_rendered)
                os.replace(backup_rendered, rendered_dir)
            elif not had_rendered and rendered_dir.exists():
                shutil.rmtree(rendered_dir)
        except OSError:
            rollback_ok = False
        if rollback_ok:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise

    shutil.rmtree(work_dir, ignore_errors=True)

    # Record imported source metadata so external updates to displaced OS stock / user sources stay visible.
    src_manifest_path = pack_dir / IMPORTED_SOURCES_FILE
    existing_src = _read_safe_json_file(src_manifest_path, max_bytes=MAX_MANIFEST_JSON_BYTES) or {}
    existing_skills = existing_src.get("skills") if isinstance(existing_src.get("skills"), dict) else {}
    existing_skills[target_slug] = {
        "slug": target_slug,
        "source_path": str(cand),
        "resolved_dir": str(resolved),
        "source_tier": tier,
        "imported_at": _now_utc_iso(),
        "skill_md_sha256": file_hashes["SKILL.md"],
        "file_hashes": dict(file_hashes),
        "doc_map": dict(docs),
    }
    _atomic_write_text(
        src_manifest_path,
        json.dumps(
            {
                "schema_version": AUDIT_SCHEMA_VERSION,
                "pack_id": pack_id,
                "updated_at": _now_utc_iso(),
                "skills": existing_skills,
            },
            indent=2,
        ) + "\n",
        mode=0o600,
    )

    res_payload.update(built)
    res_payload["meta_name"] = meta.get("name", target_slug)
    return res_payload


def _find_imported_skill_trees(
    droot: Path,
    pack_id: str | None,
    *,
    registry_path: Path | None = None,
) -> list[dict]:
    """Return full markdown file-hash trees for imported skills across eligible registered user packs."""
    packs_dir = droot / "packs"
    out: list[dict] = []
    if not packs_dir.is_dir():
        return out
    reg = registry_path if registry_path is not None else (droot / "registry.db")
    reg_by_id = {pr["id"]: pr for pr in _load_registry_pack_roots(reg) if pr.get("id")}
    targets = [packs_dir / pack_id] if pack_id else sorted(packs_dir.iterdir())
    for pdir in targets:
        if _verified_user_pack_entry(pdir, reg_by_id) is None:
            continue
        skills_src = pdir / "source" / "skills"
        if not skills_src.is_dir() or skills_src.is_symlink():
            continue
        for sdir in sorted(skills_src.iterdir()):
            if not sdir.is_dir() or sdir.is_symlink():
                continue
            try:
                docs, _, _, _ = _read_safe_md_tree(sdir, root_boundary=skills_src)
            except (OSError, ValueError):
                continue
            if "SKILL.md" not in docs:
                continue
            flat_hashes = {fn: _sha256_bytes(txt.encode("utf-8")) for fn, txt in docs.items()}
            out.append({
                "pack_id": pdir.name,
                "slug": sdir.name,
                "skill_md_sha256": flat_hashes["SKILL.md"],
                "flat_file_hashes": flat_hashes,
            })
    return out


def _entry_overlap_spec(
    raw_path: Path | str,
    *,
    max_hops: int = 40,
    virtual_symlinks: dict[Path, str] | None = None,
) -> tuple[list[Path], list[Path]]:
    """Return (targets, symlink_deps) using left-to-right POSIX parent resolution without premature normpath."""
    raw_str = str(raw_path)
    if not os.path.isabs(raw_str):
        raw_str = os.path.join(os.getcwd(), raw_str)
    raw_parts = [seg for seg in raw_str.split(os.sep) if seg and seg != "."]
    if not raw_parts:
        root_p = Path(os.sep)
        return [root_p], []
    leaf = raw_parts[-1]
    parent_queue = list(raw_parts[:-1])

    cur = Path(os.sep)
    deps: list[Path] = []
    seen_deps: set[Path] = set()
    vlinks = virtual_symlinks or {}
    hops = 0

    while parent_queue:
        seg = parent_queue.pop(0)
        if not seg or seg == ".":
            continue
        if seg == "..":
            if cur != Path(os.sep) and cur not in seen_deps:
                seen_deps.add(cur)
                deps.append(cur)
            if cur.parent != cur:
                cur = cur.parent
            continue
        cand = cur / seg
        vtarget = vlinks.get(cand)
        is_sym = cand.is_symlink() or vtarget is not None
        if is_sym:
            if cand not in seen_deps:
                seen_deps.add(cand)
                deps.append(cand)
            if hops >= max_hops:
                cur = cand
                break
            if vtarget is not None:
                target = vtarget
            else:
                try:
                    target = os.readlink(cand)
                except OSError:
                    cur = cand
                    continue
            hops += 1
            t_segs = [s for s in target.split(os.sep) if s and s != "."]
            if os.path.isabs(target):
                cur = Path(os.sep)
            parent_queue = t_segs + parent_queue
            continue
        cur = cand

    canon_entry = cur / leaf
    targets: list[Path] = [canon_entry]
    if ".." not in raw_parts:
        lex_entry = Path(os.sep).joinpath(*raw_parts)
        if lex_entry != canon_entry:
            targets.insert(0, lex_entry)
    return targets, deps


def _find_entry_conflict(
    spec: tuple[list[Path], list[Path]],
    seen_specs: list[tuple[list[Path], list[Path]]],
) -> Path | None:
    new_targets, new_deps = spec
    for prev_targets, prev_deps in seen_specs:
        for nt in new_targets:
            for pt in prev_targets:
                if nt == pt or nt.is_relative_to(pt) or pt.is_relative_to(nt):
                    return pt
            for pd in prev_deps:
                if pd == nt or pd.is_relative_to(nt):
                    return pd
        for pt in prev_targets:
            for nd in new_deps:
                if nd == pt or nd.is_relative_to(pt):
                    return pt
    return None


def plan_cleanup(
    *,
    pack_id: str | None = None,
    include_os_stock: bool = False,
    mode: str = "displace",
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
) -> dict:
    """Plan reversible displacement or 1:1 thin stub replacement of standalone installed skills."""
    if mode not in CLEANUP_MODES:
        raise ValueError(f"unsupported cleanup mode {mode!r}; expected one of {CLEANUP_MODES}")
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    if pack_id == OBSERVED_PACK_ID:
        raise ValueError(f"cannot displace skills against read-only pack {OBSERVED_PACK_ID!r}")

    report = scan_installed_skills(
        home_dir=home,
        data_root=droot,
        registry_path=reg,
        extra_roots=extra_roots,
        project_dir=project_dir,
        os_stock_prefixes=os_stock_prefixes,
    )
    imported_trees = _find_imported_skill_trees(droot, pack_id, registry_path=reg)
    cli_name_by_pack: dict[str, str] = {}
    for tree in imported_trees:
        tpid = tree["pack_id"]
        if tpid in cli_name_by_pack:
            continue
        pcfg = _read_safe_json_file(droot / "packs" / tpid / "source" / "pack.json")
        raw_cli = str((pcfg or {}).get("cli_name") or "").strip()
        cli_name_by_pack[tpid] = raw_cli if build_upstream.SLUG_RE.fullmatch(raw_cli) else tpid

    eligible_tiers = {TIER_USER}
    if include_os_stock:
        eligible_tiers.add(TIER_OS_STOCK)

    displaceable: list[dict] = []
    skipped: list[dict] = []
    planned_specs: list[tuple[list[Path], list[Path]]] = []
    saved_fm_bytes = 0
    saved_total_bytes = 0

    for item in report["skills"]:
        tier = item["tier"]
        if tier in NON_MUTABLE_TIERS or (tier == TIER_OS_STOCK and not include_os_stock):
            skipped.append({
                "name": item["name"],
                "tier": tier,
                "reason": "protected read-only tier",
            })
            continue

        # Symlink cleanup leaves target untouched, so symlink cleanup only requires exact tree match;
        # directory cleanup also refuses if live directory contains non-markdown files or warnings.
        live_flat_hashes = item.get("flat_file_hashes") or {}
        tree_match = next(
            (t for t in imported_trees if t["flat_file_hashes"] == live_flat_hashes),
            None,
        )
        if tree_match is None:
            reason = (
                "companion markdown files differ from imported pack"
                if any(t["skill_md_sha256"] == item["skill_md_sha256"] for t in imported_trees)
                else "not imported into target user pack"
            )
            skipped.append({
                "name": item["name"],
                "tier": tier,
                "reason": reason,
            })
            continue

        stub_cli = cli_name_by_pack.get(tree_match["pack_id"], tree_match["pack_id"])
        stub_md_bytes = _render_thin_stub_md(item["name"], tree_match["slug"], stub_cli) if mode == "stub" else b""
        stub_fm_bytes = _parse_skill_meta(stub_md_bytes)[1] if mode == "stub" else 0
        stub_total_bytes = len(stub_md_bytes) if mode == "stub" else 0

        for loc in item["locations"]:
            if loc["tier"] not in eligible_tiers:
                continue
            if not loc["is_symlink"] and (item.get("non_md_files") or item.get("warnings")):
                skipped.append({
                    "name": item["name"],
                    "tier": loc["tier"],
                    "entry_path": loc["entry_path"],
                    "reason": "live skill directory contains non-markdown files or skipped entries not imported",
                })
                continue
            abs_entry = _abs_no_deref(loc["entry_path"])
            entry_spec = _entry_overlap_spec(abs_entry)
            overlap = _find_entry_conflict(entry_spec, planned_specs)
            if overlap is not None:
                skipped.append({
                    "name": item["name"],
                    "tier": loc["tier"],
                    "entry_path": str(abs_entry),
                    "reason": f"entry path overlaps another planned displacement ({overlap})",
                })
                continue
            planned_specs.append(entry_spec)
            entry_payload = {
                "name": item["name"],
                "tier": loc["tier"],
                "tool": loc["tool"],
                "entry_path": str(abs_entry),
                "is_symlink": loc["is_symlink"],
                "symlink_target": loc["symlink_target"],
                "imported_pack_id": tree_match["pack_id"],
                "imported_slug": tree_match["slug"],
                "skill_md_sha256": item["skill_md_sha256"],
                "flat_file_hashes": item.get("flat_file_hashes", {}),
                "frontmatter_bytes": item["frontmatter_bytes"],
                "total_bytes": item["total_bytes"],
                "source_resolved_dir": item["resolved_dir"],
            }
            if mode == "stub":
                entry_payload["stub_cli_name"] = stub_cli
                entry_payload["stub_frontmatter_bytes"] = stub_fm_bytes
                entry_payload["stub_total_bytes"] = stub_total_bytes
            displaceable.append(entry_payload)
            saved_fm_bytes += max(0, item["frontmatter_bytes"] - stub_fm_bytes)
            saved_total_bytes += max(0, item["total_bytes"] - stub_total_bytes)

    plan_canonical = json.dumps(
        {
            "mode": mode,
            "entries": [
                {
                    "entry_path": d["entry_path"],
                    "tier": d["tier"],
                    "is_symlink": bool(d["is_symlink"]),
                    "symlink_target": d["symlink_target"],
                    "imported_pack_id": d["imported_pack_id"],
                    "imported_slug": d["imported_slug"],
                    "skill_md_sha256": d["skill_md_sha256"],
                    "flat_file_hashes": d["flat_file_hashes"],
                    "frontmatter_bytes": d["frontmatter_bytes"],
                    "total_bytes": d["total_bytes"],
                    "stub_cli_name": d.get("stub_cli_name", ""),
                }
                for d in displaceable
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    plan_sha256 = _sha256_bytes(plan_canonical)

    return {
        "pack_id": pack_id or "*",
        "include_os_stock": bool(include_os_stock),
        "mode": mode,
        "displaceable": displaceable,
        "skipped": skipped,
        "saved_frontmatter_bytes": saved_fm_bytes,
        "saved_frontmatter_tokens": _estimate_tokens(saved_fm_bytes),
        "saved_total_bytes": saved_total_bytes,
        "saved_total_tokens": _estimate_tokens(saved_total_bytes),
        "plan_sha256": plan_sha256,
    }


def _rollback_displaced_records(records: list[dict], batch_dir: Path) -> bool:
    all_restored = True
    for rec in reversed(records):
        dest = Path(rec["entry_path"])
        try:
            if rec.get("replacement_kind") == "stub" and dest.is_dir() and not dest.is_symlink():
                if (dest / STUB_MARKER_FILE).is_file() and not (dest / STUB_MARKER_FILE).is_symlink():
                    shutil.rmtree(dest)
            if rec.get("kind") == "symlink":
                starget = rec.get("symlink_target") or ""
                if dest.is_symlink():
                    if os.readlink(dest) != starget:
                        all_restored = False
                elif dest.exists():
                    all_restored = False
                elif starget:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.symlink(starget, dest)
                else:
                    all_restored = False
            else:
                bpath = batch_dir / rec["backup_rel"]
                if bpath.exists():
                    if dest.exists() or dest.is_symlink():
                        all_restored = False
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(bpath), str(dest))
        except OSError:
            all_restored = False
    return all_restored


def apply_cleanup(
    *,
    pack_id: str | None = None,
    include_os_stock: bool = False,
    mode: str = "displace",
    apply: bool = False,
    expected_plan_sha256: str | None = None,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
    extra_roots: tuple[Path, ...] | list[Path] = (),
    project_dir: Path | None = None,
    os_stock_prefixes: tuple[str, ...] = _DEFAULT_OS_STOCK_PREFIXES,
) -> dict:
    """Reversibly displace or replace imported skills with thin stubs using an atomic recovery manifest."""
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)

    plan = plan_cleanup(
        pack_id=pack_id,
        include_os_stock=include_os_stock,
        mode=mode,
        home_dir=home,
        data_root=droot,
        registry_path=reg,
        extra_roots=extra_roots,
        project_dir=project_dir,
        os_stock_prefixes=os_stock_prefixes,
    )
    if not apply:
        return {"apply": False, **plan}

    if expected_plan_sha256 is not None:
        exp_sha = expected_plan_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp_sha):
            raise ValueError(f"invalid expected_plan_sha256: {expected_plan_sha256!r}")
        if plan["plan_sha256"] != exp_sha:
            raise ValueError("cleanup plan changed since preview; re-run preview before applying")

    planned_records: list[dict] = []
    seen_specs: list[tuple[list[Path], list[Path]]] = []
    for idx, item in enumerate(plan["displaceable"]):
        src = _abs_no_deref(item["entry_path"])
        src_spec = _entry_overlap_spec(src)
        overlap = _find_entry_conflict(src_spec, seen_specs)
        if overlap is not None:
            raise ValueError(f"conflicting overlapping entry_path in cleanup plan: {src} vs {overlap}")
        seen_specs.append(src_spec)
        if not (src.exists() or src.is_symlink()):
            continue
        if item["is_symlink"]:
            starget = os.readlink(src)
            planned_records.append({
                **item,
                "entry_path": str(src),
                "kind": "symlink",
                "replacement_kind": mode,
                "symlink_target": starget,
                "backup_rel": "",
            })
        else:
            bname = f"{idx:03d}-{_slug_part(item['tool'])}-{_slug_part(item['name'])}"
            planned_records.append({
                **item,
                "entry_path": str(src),
                "kind": "directory",
                "replacement_kind": mode,
                "backup_rel": bname,
            })

    displaced_root = droot / "displaced"
    with engine._open_safe_dir_fd(droot, label="data root", create=True, mode=0o700):
        pass
    with engine._open_safe_dir_fd(displaced_root, label="displaced directory", create=True, mode=0o700):
        pass

    slug_suffix = pack_id or "all"
    batch_dir = displaced_root / f"{_now_stamp()}-{_slug_part(slug_suffix)}"
    suffix_idx = 1
    while batch_dir.exists():
        batch_dir = displaced_root / f"{_now_stamp()}-{_slug_part(slug_suffix)}-{suffix_idx}"
        suffix_idx += 1
    batch_dir.mkdir(mode=0o700)
    manifest_path = batch_dir / "manifest.json"

    # Write in-progress recovery manifest BEFORE mutating any skill entry, and rollback on failure.
    _atomic_write_text(
        manifest_path,
        json.dumps(
            {
                "schema_version": AUDIT_SCHEMA_VERSION,
                "created_at": _now_utc_iso(),
                "status": "in-progress",
                "mode": mode,
                "pack_id": pack_id or "*",
                "records": planned_records,
            },
            indent=2,
        ) + "\n",
        mode=0o600,
    )

    completed: list[dict] = []
    try:
        for rec in planned_records:
            src = Path(rec["entry_path"])
            if not (src.exists() or src.is_symlink()):
                continue
            if rec["kind"] == "symlink":
                src.unlink()
            else:
                backup_path = batch_dir / rec["backup_rel"]
                shutil.move(str(src), str(backup_path))
            if mode == "stub":
                stub_cli = str(rec.get("stub_cli_name") or rec["imported_pack_id"])
                stub_md = _render_thin_stub_md(rec["name"], rec["imported_slug"], stub_cli)
                src.mkdir(mode=0o755)
                os.chmod(src, 0o755)
                (src / "SKILL.md").write_bytes(stub_md)
                os.chmod(src / "SKILL.md", 0o644)
                marker_payload = {
                    "schema_version": AUDIT_SCHEMA_VERSION,
                    "pack_id": rec["imported_pack_id"],
                    "slug": rec["imported_slug"],
                    "cli_name": stub_cli,
                    "source_resolved_dir": str(rec.get("source_resolved_dir") or ""),
                    "created_at": _now_utc_iso(),
                }
                (src / STUB_MARKER_FILE).write_text(
                    json.dumps(marker_payload, indent=2) + "\n",
                    encoding="utf-8",
                )
                os.chmod(src / STUB_MARKER_FILE, 0o644)
            completed.append(rec)

        _atomic_write_text(
            manifest_path,
            json.dumps(
                {
                    "schema_version": AUDIT_SCHEMA_VERSION,
                    "created_at": _now_utc_iso(),
                    "status": "committed",
                    "mode": mode,
                    "pack_id": pack_id or "*",
                    "records": completed,
                },
                indent=2,
            ) + "\n",
            mode=0o600,
        )
    except BaseException:
        rollback_ok = _rollback_displaced_records(planned_records, batch_dir)
        has_backups = any(p.name != "manifest.json" for p in batch_dir.iterdir()) if batch_dir.exists() else False
        if rollback_ok and not has_backups:
            shutil.rmtree(batch_dir, ignore_errors=True)
        raise

    return {
        "apply": True,
        "batch_dir": str(batch_dir),
        "manifest_path": str(manifest_path),
        "displaced_count": len(completed),
        **plan,
    }


def restore_cleanup(
    manifest_path: Path | str,
    *,
    force: bool = False,
) -> dict:
    """Restore displaced directories and symlinks recorded in a cleanup manifest.json."""
    mpath = _abs_no_deref(manifest_path)
    if not mpath.is_file() or mpath.is_symlink():
        raise FileNotFoundError(f"cleanup manifest not found: {mpath}")
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    batch_dir = mpath.parent
    mstatus = manifest.get("status")
    if mstatus not in (None, "committed", "in-progress"):
        raise ValueError(f"unsupported cleanup manifest status: {mstatus!r}")
    records = manifest.get("records")
    if not isinstance(records, list):
        raise ValueError(f"invalid manifest records in {mpath}")

    # Preflight every record before mutating any destination path, rejecting conflicts/duplicates.
    sym_records: list[tuple[str, str]] = []
    for rec in records:
        if isinstance(rec, dict) and rec.get("kind") == "symlink":
            ep = rec.get("entry_path")
            st = rec.get("symlink_target")
            if isinstance(ep, str) and ep and os.path.isabs(ep) and isinstance(st, str) and st:
                sym_records.append((ep, st))

    virtual_symlinks: dict[Path, str] = {}
    for _ in range(max(1, len(sym_records) + 1)):
        changed = False
        for ep, st in sym_records:
            sym_targets, _ = _entry_overlap_spec(ep, virtual_symlinks=virtual_symlinks)
            for tp in sym_targets:
                if tp not in virtual_symlinks:
                    virtual_symlinks[tp] = st
                    changed = True
        if not changed:
            break

    validated_entries: list[tuple[dict, Path]] = []
    seen_specs: list[tuple[list[Path], list[Path]]] = []
    seen_backups: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            raise ValueError("manifest record must be an object")
        raw_dest = rec.get("entry_path")
        if not isinstance(raw_dest, str) or not raw_dest:
            raise ValueError("manifest record missing entry_path")
        _validate_no_nul(raw_dest, "entry_path")
        if not os.path.isabs(raw_dest):
            raise ValueError(f"refusing relative entry_path in manifest: {raw_dest!r}")
        dest = Path(raw_dest)
        dest_spec = _entry_overlap_spec(raw_dest, virtual_symlinks=virtual_symlinks)
        overlap = _find_entry_conflict(dest_spec, seen_specs)
        if overlap is not None:
            raise ValueError(f"conflicting duplicate/overlapping entry_path in manifest: {raw_dest!r} vs {overlap}")
        seen_specs.append(dest_spec)

        kind = rec.get("kind")
        is_matching_stub = False
        if rec.get("replacement_kind") == "stub" and dest.is_dir() and not dest.is_symlink():
            stub_meta = _read_stub_marker(dest)
            if (
                stub_meta is not None
                and stub_meta.get("pack_id") == rec.get("imported_pack_id")
                and stub_meta.get("slug") == rec.get("imported_slug")
            ):
                is_matching_stub = True
        if kind == "symlink":
            starget = rec.get("symlink_target")
            if not isinstance(starget, str) or not starget:
                raise ValueError(f"manifest symlink record missing symlink_target for {dest}")
            _validate_no_nul(starget, "symlink_target")
            if mstatus == "in-progress" and dest.is_symlink() and os.readlink(dest) == starget:
                continue
        elif kind == "directory":
            rel = str(rec.get("backup_rel") or "")
            if not rel or "/" in rel or "\\" in rel or rel in {".", ".."}:
                raise ValueError(f"invalid backup_rel in manifest: {rel!r}")
            if rel in seen_backups:
                raise ValueError(f"duplicate backup_rel in manifest: {rel!r}")
            seen_backups.add(rel)
            bpath = batch_dir / rel
            if bpath.is_symlink():
                raise ValueError(f"refusing symlinked backup directory in manifest: {bpath}")
            if mstatus == "in-progress" and not bpath.exists() and dest.exists() and not dest.is_symlink() and not is_matching_stub:
                continue
            if (dest.exists() or dest.is_symlink()) and not (force or is_matching_stub):
                raise FileExistsError(f"destination already exists (pass force=True to overwrite): {dest}")
            if not bpath.is_dir():
                raise FileNotFoundError(f"backup directory missing: {bpath}")
            validated_entries.append((rec, dest, is_matching_stub))
            continue
        else:
            raise ValueError(f"invalid cleanup record kind: {kind!r}")

        if (dest.exists() or dest.is_symlink()) and not (force or is_matching_stub):
            raise FileExistsError(f"destination already exists (pass force=True to overwrite): {dest}")
        validated_entries.append((rec, dest, is_matching_stub))

    restored: list[str] = []
    undo_ops: list[tuple[dict, Path, dict]] = []
    force_stage: Path | None = None
    try:
        for idx, (rec, dest, is_matching_stub) in enumerate(validated_entries):
            dest.parent.mkdir(parents=True, exist_ok=True)
            st_op: dict = {"prev_backup": None, "prev_kind": "", "restoring_started": False}
            undo_ops.append((rec, dest, st_op))
            if (dest.exists() or dest.is_symlink()) and (force or is_matching_stub):
                if force_stage is None:
                    force_stage = Path(tempfile.mkdtemp(dir=batch_dir, prefix=".restore-stage-"))
                prev_backup = force_stage / f"prev-{idx:03d}"
                if dest.is_symlink():
                    st_op["prev_kind"] = "symlink"
                    st_op["prev_backup"] = prev_backup
                    st_link = os.readlink(dest)
                    os.symlink(st_link, prev_backup)
                    dest.unlink()
                else:
                    st_op["prev_kind"] = "file" if dest.is_file() else "dir"
                    st_op["prev_backup"] = prev_backup
                    shutil.move(str(dest), str(prev_backup))
            st_op["restoring_started"] = True
            if rec["kind"] == "symlink":
                os.symlink(rec["symlink_target"], dest)
            else:
                bpath = batch_dir / rec["backup_rel"]
                shutil.move(str(bpath), str(dest))
            restored.append(str(dest))
    except BaseException:
        rollback_clean = True
        for rec, dest, st_op in reversed(undo_ops):
            prev_backup = st_op["prev_backup"]
            prev_kind = st_op["prev_kind"]
            try:
                if st_op["restoring_started"]:
                    if rec["kind"] == "symlink":
                        if dest.is_symlink() and os.readlink(dest) == rec["symlink_target"]:
                            dest.unlink()
                    else:
                        bpath = batch_dir / rec["backup_rel"]
                        if dest.exists() and not dest.is_symlink() and not bpath.exists():
                            shutil.move(str(dest), str(bpath))
                if prev_backup is not None and (prev_backup.exists() or prev_backup.is_symlink()):
                    if not (dest.exists() or dest.is_symlink()):
                        if prev_kind == "symlink":
                            os.symlink(os.readlink(prev_backup), dest)
                            prev_backup.unlink()
                        else:
                            shutil.move(str(prev_backup), str(dest))
                    elif not st_op["restoring_started"] and prev_kind == "symlink":
                        prev_backup.unlink()
                    else:
                        rollback_clean = False
            except OSError:
                rollback_clean = False
        if force_stage is not None and rollback_clean and not any(force_stage.iterdir()):
            shutil.rmtree(force_stage, ignore_errors=True)
        raise

    if force_stage is not None:
        shutil.rmtree(force_stage, ignore_errors=True)

    manifest["restored_at"] = _now_utc_iso()
    _atomic_write_text(mpath, json.dumps(manifest, indent=2) + "\n", mode=0o600)

    return {
        "manifest_path": str(mpath),
        "restored_count": len(restored),
        "restored": restored,
    }


def _format_audit_table(report: dict) -> str:
    s = report["summary"]
    lines = [
        f"Opinionated AI Skill Audit ({report['scanned_at']})",
        f"Active session frontmatter: {s['active_session_frontmatter_bytes']:,} B (~{s['active_session_frontmatter_tokens']:,} tok)",
        f"Reclaimable user skills:    {s['reclaimable_user_frontmatter_bytes']:,} B (~{s['reclaimable_user_frontmatter_tokens']:,} tok)",
        f"Non-reclaimable baseline:   {s['baseline_non_reclaimable_frontmatter_bytes']:,} B (~{s['baseline_non_reclaimable_frontmatter_tokens']:,} tok)",
        f"Excluded inactive caches:   {s['excluded_cache_entries']} SKILL.md entries (.trash / marketplaces)",
        "",
        "Tiers:",
    ]
    for tier, stats in report["tier_totals"].items():
        lines.append(
            f"  {tier:20s} unique={stats['unique_skills']:3d} locations={stats['install_locations']:3d} "
            f"fm={stats['frontmatter_bytes']:,} B (~{stats['frontmatter_tokens']:,} tok)"
        )
    if report["per_tool"]:
        lines.append("")
        lines.append("Per-tool active session overhead:")
        for t in report["per_tool"]:
            lines.append(
                f"  {t['tool']:22s} entries={t['entries']:3d} fm={t['frontmatter_bytes']:,} B (~{ _estimate_tokens(t['frontmatter_bytes']):,} tok)"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skillpack-audit", description="Audit, mirror, diff, import, and clean up installed agent skills.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _add_env_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--home", type=Path, default=None, help="Override home directory.")
        p.add_argument("--data-root", type=Path, default=None, help="Override Opinionated AI data root.")
        p.add_argument("--registry", type=Path, default=None, help="Override registry.db path.")
        p.add_argument("--extra-root", type=Path, action="append", default=[], help="Additional user skill directory.")
        p.add_argument("--project", type=Path, default=None, help="Optional project directory to scan .agents/skills.")
        p.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_audit = sub.add_parser("audit", help="Scan installed skills and report 4-tier token overhead.")
    _add_env_flags(p_audit)

    p_sync = sub.add_parser("sync-observed", help="Mirror observed skills into installed-skills pack.")
    _add_env_flags(p_sync)
    p_sync.add_argument("--apply", action="store_true", help="Write observed mirror database (dry-run by default).")

    p_diff = sub.add_parser("diff-observed", help="Diff live installed skills against observed snapshot.")
    _add_env_flags(p_diff)
    p_diff.add_argument("--context", type=int, default=3, help="Unified diff context lines.")

    p_dsum = sub.add_parser("drift-summary", help="Print compact skill drift counts across mirror, sources, and displaced slots.")
    _add_env_flags(p_dsum)

    p_init = sub.add_parser("pack-init", help="Create a new user-owned custom pack.")
    p_init.add_argument("pack_id", help="Lowercase pack slug ID.")
    p_init.add_argument("--name", default=None, help="Human display name.")
    p_init.add_argument("--description", default=None, help="Pack description.")
    p_init.add_argument("--home", type=Path, default=None)
    p_init.add_argument("--data-root", type=Path, default=None)
    p_init.add_argument("--registry", type=Path, default=None)
    p_init.add_argument("--json", action="store_true")

    p_imp = sub.add_parser("import-skill", help="Import an actionable standalone skill into a user pack.")
    p_imp.add_argument("skill_path", type=Path, help="Path to standalone skill directory.")
    p_imp.add_argument("--pack", required=True, help="Target user pack ID.")
    p_imp.add_argument("--slug", default=None, help="Override target skill slug.")
    p_imp.add_argument("--include-os-stock", action="store_true", help="Allow importing OS stock symlinked skills.")
    p_imp.add_argument("--scout-bin", type=Path, default=None, help="Path to luddite-scout CLI.")
    p_imp.add_argument("--skip-scout", action="store_true", help="Skip Luddite Scout check.")
    p_imp.add_argument("--allow-scout-findings", action="store_true", help="Proceed despite Scout findings.")
    p_imp.add_argument("--expected-source-sha256", default=None, help="Expected preview source SHA-256 digest before applying.")
    p_imp.add_argument("--apply", action="store_true", help="Perform import and rebuild pack (dry-run by default).")
    p_imp.add_argument("--home", type=Path, default=None)
    p_imp.add_argument("--data-root", type=Path, default=None)
    p_imp.add_argument("--registry", type=Path, default=None)
    p_imp.add_argument("--json", action="store_true")

    p_clean = sub.add_parser("cleanup", help="Reversibly displace or stub imported standalone skills.")
    _add_env_flags(p_clean)
    p_clean.add_argument("--pack", default=None, help="Restrict cleanup to skills matching this pack.")
    p_clean.add_argument("--include-os-stock", action="store_true", help="Allow displacing OS stock symlinks.")
    p_clean.add_argument("--mode", choices=CLEANUP_MODES, default="displace", help="Replace action: displace or stub.")
    p_clean.add_argument("--apply", action="store_true", help="Perform displacement (dry-run by default).")
    p_clean.add_argument("--expected-plan-sha256", default=None, help="Expected preview plan SHA-256 digest before applying.")

    p_rest = sub.add_parser("restore", help="Restore displaced skills from a cleanup manifest.json.")
    p_rest.add_argument("manifest", type=Path, help="Path to manifest.json.")
    p_rest.add_argument("--force", action="store_true", help="Overwrite existing paths on restore.")
    p_rest.add_argument("--json", action="store_true")

    class _CancelledBySignal(BaseException):
        pass

    args = parser.parse_args(argv)

    prev_sigterm = None
    has_sigterm = hasattr(signal, "SIGTERM")
    if has_sigterm:
        def _on_sigterm(signum, frame):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            raise _CancelledBySignal("cancelled by SIGTERM")
        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        if args.cmd == "audit":
            out = scan_installed_skills(
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
                extra_roots=args.extra_root,
                project_dir=args.project,
            )
            print(json.dumps(out, indent=2) if args.json else _format_audit_table(out))
            return 0

        if args.cmd == "sync-observed":
            out = sync_observed_pack(
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
                extra_roots=args.extra_root,
                project_dir=args.project,
                apply=args.apply,
            )
            print(json.dumps(out, indent=2) if args.json else f"{'Synced' if args.apply else 'Dry-run'} observed pack ({out['skill_count']} skills).")
            return 0

        if args.cmd == "diff-observed":
            out = diff_observed_pack(
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
                extra_roots=args.extra_root,
                project_dir=args.project,
                context_lines=args.context,
            )
            if args.json:
                print(json.dumps(out, indent=2))
            else:
                print(
                    f"Observed diff: added={len(out['added'])} removed={len(out['removed'])} "
                    f"modified={len(out['modified'])} source_drifts={len(out['source_drifts'])} "
                    f"reappeared={len(out['reappeared_slots'])} unchanged={out['unchanged_count']} "
                    f"override_reviews={out['override_review_needed_count']}"
                )
            return 0

        if args.cmd == "drift-summary":
            out = drift_summary(
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
                extra_roots=args.extra_root,
                project_dir=args.project,
            )
            if args.json:
                print(json.dumps(out, indent=2))
            else:
                print(
                    f"Skill drift: total={out['total_drift_count']} added={out['added_count']} "
                    f"modified={out['modified_count']} removed={out['removed_count']} "
                    f"source_drifts={out['source_drift_count']} reappeared={out['reappeared_count']} "
                    f"override_reviews={out['override_review_needed_count']}"
                )
            return 0

        if args.cmd == "pack-init":
            out = init_user_pack(
                args.pack_id,
                name=args.name,
                description=args.description,
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
            )
            print(json.dumps(out, indent=2) if args.json else f"Initialized user pack {out['pack_id']} at {out['pack_dir']}")
            return 0

        if args.cmd == "import-skill":
            out = import_skill_to_pack(
                args.skill_path,
                args.pack,
                slug=args.slug,
                include_os_stock=args.include_os_stock,
                apply=args.apply,
                expected_source_sha256=args.expected_source_sha256,
                scout_bin=args.scout_bin,
                skip_scout=args.skip_scout,
                allow_scout_findings=args.allow_scout_findings,
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
            )
            print(json.dumps(out, indent=2) if args.json else f"{'Imported' if args.apply else 'Dry-run import'} {out['target_slug']} -> {out['pack_id']} (scout={out['scout']['status']})")
            return 0

        if args.cmd == "cleanup":
            out = apply_cleanup(
                pack_id=args.pack,
                include_os_stock=args.include_os_stock,
                mode=args.mode,
                apply=args.apply,
                expected_plan_sha256=args.expected_plan_sha256,
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
                extra_roots=args.extra_root,
                project_dir=args.project,
            )
            verb = "Stubbed" if args.mode == "stub" else "Displaced"
            print(json.dumps(out, indent=2) if args.json else f"{verb if args.apply else 'Dry-run cleanup'} {len(out['displaceable'])} entries (~{out['saved_frontmatter_tokens']} fm tokens saved)")
            return 0

        if args.cmd == "restore":
            out = restore_cleanup(args.manifest, force=args.force)
            print(json.dumps(out, indent=2) if args.json else f"Restored {out['restored_count']} entries from {out['manifest_path']}")
            return 0
    except _CancelledBySignal as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 143
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if has_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
