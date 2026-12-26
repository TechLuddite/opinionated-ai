#!/usr/bin/env python3
"""Read-only multi-pack status helper for the Opinionated AI bar plugin.

Reads ~/.local/share/opinionated/registry.db (auto-discovering installed
Opinionated AI packs via environment variables and ~/.agents/skills/*/data/upstream.db
if no registry entries exist yet), inspects each pack's upstream.db and local.db,
and stores the user's opt-in auto-check interval in SQLite (plugin-prefs.db).
"""

import argparse
import base64
from bisect import bisect_right
import contextlib
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import stat
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

VALID_INTERVALS = (0, 30, 360, 1440)
LOCAL_KINDS = ("override", "device", "env", "logbook")
PACK_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,127}\Z")
SLUG_RE = re.compile(r"\A[a-z0-9][a-z0-9-]*\Z")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GIT_COMMIT_META_RE = re.compile(r"\A[0-9a-f]{40}\Z")
SQLITE_TIMEOUT = 5.0
HEALTH_RANK = {
    "healthy": 0,
    "skills-drift": 1,
    "rebuild-needed": 2,
    "update-available": 3,
    "incomplete-install": 4,
    "degraded": 5,
}
_STUB_MARKER_FILE = ".opinionated-stub.json"
_IMPORTED_SOURCES_FILE = "imported-sources.json"
_OBSERVED_PACK_ID = "installed-skills"
_MAX_SKILL_FILE_BYTES = 2 * 1024 * 1024
_MAX_STUB_MARKER_BYTES = 16384
_MAX_SNAPSHOT_MANIFEST_BYTES = 16 * 1024 * 1024
_MAX_AUX_MANIFEST_BYTES = 4 * 1024 * 1024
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
}


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def xdg_data_dir():
    env = os.environ.get("XDG_DATA_HOME")
    return Path(env) if env else (Path.home() / ".local" / "share")


def xdg_state_dir():
    env = os.environ.get("XDG_STATE_HOME")
    return Path(env) if env else (Path.home() / ".local" / "state")


def registry_db_path():
    env = os.environ.get("OPINIONATED_REGISTRY_DB")
    return Path(env) if env else (xdg_data_dir() / "opinionated" / "registry.db")


def prefs_db_path():
    env = os.environ.get("OPINIONATED_PREFS_DB")
    return Path(env) if env else (xdg_state_dir() / "opinionated" / "plugin-prefs.db")


def sqlite_ro_uri(path, immutable=False):
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    if immutable:
        uri += "&immutable=1"
    return uri


def sanitize_text(val, limit=120):
    s = re.sub(r"[<>\r\n\t]+", " ", str(val or "")).strip()
    return s[:limit] if limit is not None else s


def _norm_sql(sql_text):
    collapsed = re.sub(r"\s+", " ", (sql_text or "").strip().rstrip(";"))
    collapsed = re.sub(r"\bcreate\s+(table|index)\s+if\s+not\s+exists\b", r"create \1", collapsed, flags=re.I)
    collapsed = re.sub(
        r"\bcreate\s+virtual\s+table\s+if\s+not\s+exists\b",
        "create virtual table",
        collapsed,
        flags=re.I,
    )

    def _norm_part(m):
        tok = m.group(0)
        if tok[0] in ("'", '"'):
            return tok
        lowered = tok.lower()
        return re.sub(r"\s*([(),=])\s*", r"\1", lowered)

    normed = re.sub(r"'[^']*'|\"[^\"]*\"|[^'\"]+", _norm_part, collapsed)
    normed = re.sub(r"\s*([(),=])\s*", r"\1", normed)
    normed = re.sub(r"tokenize='([^']*)'", r'tokenize="\1"', normed)
    return normed


def _norm_index_sql(sql_text):
    return re.sub(r'"([A-Za-z_][A-Za-z0-9_]*)"', r"\1", _norm_sql(sql_text))


_UPSTREAM_PROBLEMS_FTS_SQL = """CREATE VIRTUAL TABLE problems_fts USING fts5(
    symptom,
    title,
    cause,
    fix,
    tags,
    problem_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
)"""

_UPSTREAM_SKILL_SECTIONS_FTS_SQL = """CREATE VIRTUAL TABLE skill_sections_fts USING fts5(
    heading,
    skill_name,
    filename,
    body,
    section_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
)"""

_LOCAL_FTS_SQL = """CREATE VIRTUAL TABLE local_fts USING fts5(
    title,
    summary,
    supersedes,
    tags,
    body,
    entry_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
)"""

_ALLOWED_UPSTREAM_TABLES = {
    "meta",
    "categories",
    "problems",
    "problem_tags",
    "problem_sources",
    "problems_fts",
    "problems_fts_data",
    "problems_fts_idx",
    "problems_fts_docsize",
    "problems_fts_config",
    "problems_fts_content",
    "skills",
    "skill_docs",
    "skill_sections",
    "skill_sections_fts",
    "skill_sections_fts_data",
    "skill_sections_fts_idx",
    "skill_sections_fts_docsize",
    "skill_sections_fts_config",
    "skill_sections_fts_content",
    "assets",
    "sqlite_sequence",
    "sqlite_stat1",
    "sqlite_stat2",
    "sqlite_stat3",
    "sqlite_stat4",
}


def _is_valid_fs_str(val):
    return isinstance(val, str) and "\x00" not in val


def _collect_registered_db_targets(strict=False):
    targets = []
    reg = registry_db_path()
    try:
        reg_exists = reg.exists() or reg.is_symlink()
    except OSError as exc:
        if strict:
            raise ValueError(f"cannot inspect registry.db for prefs validation: {exc}") from exc
        reg_exists = False
    if reg_exists:
        if not reg.is_file() or reg.is_symlink() or not _is_safe_local_file(reg):
            if strict:
                raise ValueError(f"refusing prefs validation against unsafe registry.db: {reg}")
            return []
        try:
            conn = sqlite3.connect(sqlite_ro_uri(reg), uri=True, timeout=SQLITE_TIMEOUT)
            try:
                rows = conn.execute("SELECT upstream_db, local_db FROM packs").fetchall()
                for up_val, loc_val in rows:
                    if isinstance(up_val, str) and up_val.strip():
                        targets.append((up_val.strip(), "upstream"))
                    if isinstance(loc_val, str) and loc_val.strip():
                        targets.append((loc_val.strip(), "local"))
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            if strict:
                raise ValueError(f"cannot read registered pack paths from registry.db: {exc}") from exc
            return []
    for disc_up in _collect_discoverable_upstreams():
        if isinstance(disc_up, str) and disc_up.strip():
            targets.append((disc_up.strip(), "upstream"))
    for env_key in ("OPINIONATED_LOCAL_DIR", "TDOS_LOCAL_DIR"):
        ldir = os.environ.get(env_key, "").strip()
        if ldir and _is_valid_fs_str(ldir):
            targets.append((str(Path(ldir) / "local.db"), "local"))
    return targets


def _validate_prefs_db_target(p, *, for_write=False):
    raw = os.fspath(p)
    if not _is_valid_fs_str(raw):
        raise ValueError("prefs db path contains NUL byte")
    if p.name in ("local.db", "upstream.db", "registry.db"):
        raise ValueError(f"refusing prefs db targeting protected database name: {p.name}")
    if _same_db_family(raw, registry_db_path(), a_role="generic", b_role="registry"):
        raise ValueError("refusing prefs db aliased with registry.db")
    for target_path, target_role in _collect_registered_db_targets(strict=for_write):
        if _same_db_family(raw, target_path, a_role="generic", b_role=target_role):
            raise ValueError(f"refusing prefs db aliased with registered {target_role}_db")
    if not _validate_dir_ancestry(p.parent):
        raise OSError(f"refusing unsafe prefs directory ancestry: {p.parent}")
    if not _is_safe_local_db_and_sidecars(p):
        raise ValueError(f"refusing unsafe prefs db path: {p}")
    canon_p = Path(os.path.realpath(os.path.expanduser(str(p.parent)))) / p.name
    if canon_p.exists():
        if not canon_p.is_file():
            raise ValueError(f"prefs db path is not a regular file: {canon_p}")
        if canon_p.stat().st_size > 0:
            conn = sqlite3.connect(sqlite_ro_uri(canon_p), uri=True, timeout=SQLITE_TIMEOUT)
            try:
                rows = conn.execute(
                    "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger')"
                ).fetchall()
                if rows:
                    allowed = {
                        "prefs",
                        "sqlite_sequence",
                        "sqlite_stat1",
                        "sqlite_stat2",
                        "sqlite_stat3",
                        "sqlite_stat4",
                    }
                    has_prefs = False
                    prefs_sql = ""
                    for name, typ, sql_text in rows:
                        if typ in ("view", "trigger"):
                            raise sqlite3.DatabaseError(f"prefs db has unexpected {typ}: {name}")
                        if typ == "index" and not str(name).startswith("sqlite_autoindex_prefs_"):
                            raise sqlite3.DatabaseError(f"prefs db has unexpected index: {name}")
                        if typ == "table":
                            if name == "prefs":
                                has_prefs = True
                                prefs_sql = sql_text or ""
                            elif name not in allowed:
                                raise sqlite3.DatabaseError(f"prefs db contains non-prefs table: {name}")
                    if not has_prefs:
                        raise sqlite3.DatabaseError("non-empty prefs db missing prefs table")
                    if _norm_index_sql(prefs_sql) != "create table prefs(key text primary key,value text not null)":
                        raise sqlite3.DatabaseError("prefs table DDL invalid or contains unsupported constraints")
                    pinfo = conn.execute("PRAGMA table_info(prefs)").fetchall()
                    pcols = {r[1] for r in pinfo}
                    pk_cols = [r[1] for r in sorted(pinfo, key=lambda r: r[5]) if r[5] > 0]
                    if pcols != {"key", "value"} or pk_cols != ["key"]:
                        raise sqlite3.DatabaseError("prefs table schema invalid")
                    for idx_row in conn.execute("PRAGMA index_list(prefs)").fetchall():
                        # Reject any non-PK index or UNIQUE constraint on prefs.
                        if len(idx_row) < 4 or idx_row[3] != "pk":
                            raise sqlite3.DatabaseError("prefs table has unexpected index or UNIQUE constraint")
            finally:
                conn.close()


def read_auto_check_minutes():
    try:
        p = prefs_db_path()
        _validate_prefs_db_target(p)
        canon_p = Path(os.path.realpath(os.path.expanduser(str(p.parent)))) / p.name
        if not canon_p.is_file():
            return 0
        conn = sqlite3.connect(sqlite_ro_uri(canon_p), uri=True, timeout=SQLITE_TIMEOUT)
        try:
            row = conn.execute("SELECT value FROM prefs WHERE key = 'auto_check_minutes'").fetchone()
            val = int(row[0]) if row else 0
            return val if val in VALID_INTERVALS else 0
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, OSError):
        return 0


def _ensure_private_dir_tree(target_dir, mode=0o700):
    raw = os.fspath(target_dir)
    if not _is_valid_fs_str(raw):
        raise ValueError("directory path contains NUL byte")
    expanded = os.path.expanduser(raw)
    if not expanded:
        raise ValueError("invalid directory path")
    if not _validate_dir_ancestry(expanded):
        raise OSError(f"refusing unsafe directory ancestry: {expanded}")
    abs_dir = os.path.realpath(expanded)
    if not abs_dir:
        raise ValueError("invalid directory path")
    if not _validate_dir_ancestry(abs_dir):
        raise OSError(f"refusing unsafe directory ancestry: {abs_dir}")
    my_uid = os.geteuid() if hasattr(os, "geteuid") else 0

    def _check_leaf_dir(path_str):
        st = os.lstat(path_str)
        if stat.S_ISLNK(st.st_mode):
            raise OSError(f"refusing symlink directory: {path_str}")
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"path is not a directory: {path_str}")
        if hasattr(os, "geteuid") and st.st_uid != my_uid:
            raise OSError(f"refusing directory not owned by current user: {path_str}")
        if (st.st_mode & 0o022) != 0:
            raise OSError(f"refusing group- or world-writable directory: {path_str}")

    try:
        os.lstat(abs_dir)
    except FileNotFoundError:
        parts = [p for p in Path(abs_dir).parts if p not in ("/", "")]
        cur = "/"
        for part in parts:
            cur = os.path.join(cur, part)
            try:
                st = os.lstat(cur)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    raise OSError(f"unsafe directory ancestor: {cur}")
                continue
            except FileNotFoundError:
                pass
            created_now = False
            try:
                os.mkdir(cur, mode)
                created_now = True
            except FileExistsError:
                pass
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                raise OSError(f"unsafe directory path: {cur}")
            if created_now:
                os.chmod(cur, mode)
    _check_leaf_dir(abs_dir)


@contextlib.contextmanager
def _registry_advisory_lock(timeout=SQLITE_TIMEOUT):
    reg = registry_db_path()
    lock_path = Path(str(reg) + ".lock")
    _ensure_private_dir_tree(lock_path.parent, mode=0o700)
    deadline = time.monotonic() + float(timeout)
    while True:
        fd = os.open(
            str(lock_path),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        locked = False
        keep_open = False
        try:
            st = os.fstat(fd)
            my_uid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (st.st_uid != my_uid and st.st_uid != 0):
                raise OSError(f"unsafe registry lock file: {lock_path}")
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Lock busy on {lock_path} after {timeout}s") from exc
                    time.sleep(0.025)
            try:
                st_after = os.lstat(str(lock_path))
            except FileNotFoundError:
                st_after = None
            if st_after is not None and (
                stat.S_ISLNK(st_after.st_mode)
                or not stat.S_ISREG(st_after.st_mode)
                or (st_after.st_uid != my_uid and st_after.st_uid != 0)
            ):
                raise OSError(f"unsafe registry lock file: {lock_path}")
            if st_after is None or st_after.st_dev != st.st_dev or st_after.st_ino != st.st_ino or st_after.st_nlink != 1:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Lock file replaced on {lock_path} after {timeout}s")
                continue
            keep_open = True
            break
        finally:
            if not keep_open:
                if locked:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                os.close(fd)
    try:
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def write_auto_check_minutes(minutes):
    val = int(minutes)
    if val not in VALID_INTERVALS:
        raise ValueError(f"unsupported interval: {minutes}")
    p = prefs_db_path()
    _validate_prefs_db_target(p, for_write=True)
    with _registry_advisory_lock():
        _ensure_private_dir_tree(p.parent, mode=0o700)
        _validate_prefs_db_target(p, for_write=True)
        canon_p = Path(os.path.realpath(os.path.expanduser(str(p.parent)))) / p.name
        conn = sqlite3.connect(str(canon_p), timeout=SQLITE_TIMEOUT)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO prefs(key, value) VALUES ('auto_check_minutes', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(val),),
            )
            conn.commit()
        finally:
            conn.close()
    return val


def file_sha256_prefix(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def quick_check(path):
    try:
        conn = sqlite3.connect(sqlite_ro_uri(path), uri=True, timeout=SQLITE_TIMEOUT)
        try:
            row = conn.execute("PRAGMA quick_check").fetchone()
            return bool(row and row[0] == "ok")
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False


def safe_int(val, default=0):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _is_valid_pack_id(val):
    return isinstance(val, str) and len(val) <= 128 and bool(PACK_ID_RE.fullmatch(val))


def _is_valid_slug(val):
    return isinstance(val, str) and bool(SLUG_RE.fullmatch(val))


def _same_file_or_path(a, b):
    try:
        sa_raw = os.fspath(a) if a is not None else ""
        sb_raw = os.fspath(b) if b is not None else ""
    except (TypeError, ValueError):
        return False
    if not _is_valid_fs_str(sa_raw) or not _is_valid_fs_str(sb_raw) or not sa_raw or not sb_raw:
        return False
    try:
        pa = Path(sa_raw)
        pb = Path(sb_raw)
        if pa.resolve() == pb.resolve():
            return True
    except (OSError, ValueError):
        pass
    try:
        sa = os.stat(sa_raw)
        sb = os.stat(sb_raw)
        if (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino):
            return True
    except (OSError, ValueError):
        pass
    return False


def _is_safe_local_file(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        return False
    return True


def _validate_dir_ancestry(dir_path):
    raw = os.fspath(dir_path)
    if not _is_valid_fs_str(raw) or not raw:
        return False
    expanded = os.path.expanduser(str(raw))
    if not expanded:
        return False
    if not os.path.isabs(expanded):
        expanded = os.path.join(os.getcwd(), expanded)
    my_uid = os.geteuid()

    def _walk_components(path_str, *, reject_dotdot_traversal=False):
        raw_parts = [p for p in Path(path_str).parts if p not in ("/", "", ".")]
        if not raw_parts:
            return True
        cur = "/"
        saw_symlink = False
        saw_missing = False
        for idx, part in enumerate(raw_parts):
            if part == "..":
                if reject_dotdot_traversal and (saw_symlink or saw_missing):
                    return False
                cur = os.path.join(cur, part)
                continue
            cur = os.path.join(cur, part)
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                saw_missing = True
                continue
            except OSError:
                return False
            if stat.S_ISLNK(st.st_mode):
                saw_symlink = True
                if idx == len(raw_parts) - 1:
                    return False
                if st.st_uid != 0 or st.st_uid == my_uid:
                    return False
                continue
            if not stat.S_ISDIR(st.st_mode):
                return False
            if st.st_uid not in (0, my_uid):
                return False
            if (st.st_mode & 0o022) != 0 and not (st.st_mode & stat.S_ISVTX):
                return False
        return True

    if not _walk_components(expanded, reject_dotdot_traversal=True):
        return False
    try:
        real_dir = os.path.realpath(expanded)
    except OSError:
        return False
    return _walk_components(real_dir, reject_dotdot_traversal=False)


def _is_safe_local_db_and_sidecars(db_path):
    if not db_path or not _is_valid_fs_str(str(db_path)):
        return False
    raw = os.path.expanduser(str(db_path))
    if not raw:
        return False
    if not os.path.isabs(raw):
        raw = os.path.join(os.getcwd(), raw)
    raw_norm = raw.rstrip("/")
    if not raw_norm:
        return False
    slash = raw_norm.rfind("/")
    parent = raw_norm[:slash] if slash > 0 else "/"
    leaf_name = raw_norm[slash + 1:]
    if leaf_name in ("", ".", ".."):
        return False
    if not _validate_dir_ancestry(parent):
        return False
    try:
        real_parent = os.path.realpath(parent)
    except OSError:
        return False
    if not _validate_dir_ancestry(real_parent):
        return False
    my_uid = os.geteuid()
    try:
        p_st = os.lstat(real_parent)
        if stat.S_ISLNK(p_st.st_mode) or not stat.S_ISDIR(p_st.st_mode):
            return False
        if p_st.st_uid != my_uid or (p_st.st_mode & 0o022) != 0:
            return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    abs_db = os.path.join(real_parent, leaf_name)
    for sfx in ("", "-wal", "-shm", "-journal"):
        cand = abs_db + sfx
        try:
            st = os.lstat(cand)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_uid != my_uid:
            return False
    return True


def _expand_db_family(path_val, is_local=False, role=""):
    try:
        raw = os.fspath(path_val) if path_val is not None else ""
    except (TypeError, ValueError):
        return []
    if not _is_valid_fs_str(raw) or not raw:
        return []
    raw_abs = os.path.abspath(os.path.expanduser(raw))
    try:
        real_p = os.path.realpath(raw_abs)
    except OSError:
        real_p = raw_abs
    bases = [raw_abs]
    if real_p != raw_abs:
        bases.append(real_p)
    out = []
    seen = set()

    def _add(item):
        if item not in seen:
            seen.add(item)
            out.append(item)

    effective_role = role or ("local" if is_local else "upstream")
    for bstr in bases:
        p = Path(bstr)
        _add(bstr)
        _add(bstr + "-wal")
        _add(bstr + "-shm")
        _add(bstr + "-journal")
        if effective_role == "local":
            _add(str(p.parent / "local.lock"))
            _add(str(p.parent / "local.jsonl"))
        elif effective_role == "registry":
            _add(bstr + ".lock")
    return out


def _same_db_family(a, b, a_is_local=False, b_is_local=False, a_role="", b_role=""):
    fam_a = _expand_db_family(a, is_local=a_is_local, role=a_role)
    fam_b = _expand_db_family(b, is_local=b_is_local, role=b_role)
    for fa in fam_a:
        for fb in fam_b:
            if _same_file_or_path(fa, fb):
                return True
    return False


_GIT_OVERRIDE_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_NAMESPACE",
    "GIT_SUPER_PREFIX",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_PREFIX",
)


def _sanitized_git_env():
    env = dict(os.environ)
    for key in _GIT_OVERRIDE_ENV_KEYS:
        env.pop(key, None)
    for key in list(env):
        if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(key, None)
    return env


def git_head(repo_dir):
    if not repo_dir or not (Path(repo_dir) / ".git").exists():
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=4, check=False, env=_sanitized_git_env(),
        )
        out = res.stdout.strip()
        return out if res.returncode == 0 and len(out) == 40 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _detect_git_top_dir(start_dir):
    if not start_dir or not _is_valid_fs_str(start_dir):
        return "", False
    p = Path(start_dir)
    if not p.exists() or not p.is_dir():
        return "", False
    try:
        canon_start = str(p.resolve())
    except OSError:
        return "", False
    try:
        res = subprocess.run(
            ["git", "-C", canon_start, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, check=False, env=_sanitized_git_env(),
        )
    except subprocess.TimeoutExpired:
        return "", True
    except (OSError, subprocess.SubprocessError):
        return "", False
    if res.returncode == 0:
        top = res.stdout.strip()
        if top and Path(top).is_dir():
            try:
                return str(Path(top).resolve()), False
            except OSError:
                return "", False
    return "", False


def _detect_source_repo_dir_for_pack(canon_root, mf_id):
    if canon_root is None or mf_id.get("manifest_invalid"):
        return "", False, True
    pack_dir = mf_id.get("pack_dir", "") if mf_id.get("loaded") else ""
    if pack_dir:
        top, timed_out = _detect_git_top_dir(pack_dir)
        unresolved = (not timed_out) and (not top) and (
            not os.path.isdir(pack_dir) or _dir_or_ancestor_has_git_marker(pack_dir)
        )
        return top, timed_out, unresolved
    top, timed_out = _detect_git_top_dir(str(canon_root))
    unresolved = (not timed_out) and (not top) and _dir_or_ancestor_has_git_marker(canon_root)
    return top, timed_out, unresolved


_STRICT_HOST_FORBIDDEN_CHARS = set('/\\?#@%&=,;()[]{}\'"<>\u3002\uff0e\uff61')
_CRED_SYNTAX_HEX_RE = re.compile(r"%(?:25|3[0-9]|4[1-6]|6[1-6])")
_CRED_SYNTAX_DS_RE = re.compile(r"(?::|%(?:25)*3[Aa])(?:/|%(?:25)*2[Ff])(?:/|%(?:25)*2[Ff])")
_CRED_SYNTAX_SLASH2_RE = re.compile(r"(?:/|%(?:25)*2[Ff])(?:/|%(?:25)*2[Ff])")
_CRED_SYNTAX_COLON_RE = re.compile(r"%(?:25)*3[Aa]")
_CRED_SYNTAX_AT_RE = re.compile(r"%(?:25)*40")
_SINGLE_ENCODED_SLASH_RE = re.compile(r"%2[Ff]")
_SINGLE_ENCODED_LBRACK_RE = re.compile(r"%5[Bb]")
_SINGLE_ENCODED_RBRACK_RE = re.compile(r"%5[Dd]")


def _decode_cred_syntax_only(text):
    if "%" not in text:
        return text
    out = text
    for _ in range(16):
        nxt = _CRED_SYNTAX_HEX_RE.sub(lambda m: chr(int(m.group(0)[1:], 16)), out)
        if nxt == out:
            break
        out = nxt
    out = _CRED_SYNTAX_DS_RE.sub("://", out)
    out = _CRED_SYNTAX_SLASH2_RE.sub("//", out)
    out = _CRED_SYNTAX_COLON_RE.sub(":", out)
    return _CRED_SYNTAX_AT_RE.sub("@", out)


_STRICT_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


_UNICODE14_ASSIGNED_B85 = (
    "c-mD|OK4q17(Vkq=6TM!H?N!Ao12@2o8Fk*q$aURn#9s)no<pFwKgcFptYh4H`$2=i>QTG#ELGg1"
    "+fcP7TwrT?4ndf3SCI4B3i`9LQrufb)o1#H&*lvGjnGC=X~@1^Q^kb$gClO4mgRh0Vfe)##NZpmj"
    "D*<aA6)NFo#}D!0Q?)^OFLD3cEmz2+_(vx`Y)F_J}R>x=h6;MkH&X#3CfN7yv8)tjh_V`~xOM#9+"
    "1j-trq|(XS}C{I&%JOrlCk5>=!KC@{qxOiWVf)TvmPpn%akS{1#bq-DEW`!4!hml!2B4pbg3rXc2"
    "9z_QG3)Ggr>)RZtw6k{AhHpkUQj7iWfV+lz{Mu#}K1a)pe9dbw;AB&1k@b{Qcgc9*K=>z|+a@Z{6"
    "4(zA0*^i8GGOgGy-|aiHn1;#@qBG8v&59k>i=hUA11B_sls36+JZ-^kP(?2~8P=xmrj4-b7AU6$J"
    "Br?o>eooTZjf#yUTihoB$;K%(2f!F!w|3nDGd|{iYFAm&J|yJHOGGV8uVBz`B|$9-Co20+tGR%R<"
    "i4=H}F>2k4N+<9EAI`jqvjiie~&*&~;w9D@wO8D$kQMvu@D^vzqqNGI$<<8J`JWN6O+s^5a&71wJ"
    "YVK6@Z5@dW>}3!fO)8R;@abR%z`Y5Ndy+9rb|W(wK?<?dgIT)L>J<wOW2ZUSL|vd9(WnAM-wz+-e"
    "k4w+1hKc}iRQS9Zq@6)5Y4~95vo>3CC&UGGkccek!iA3}3^R5rTcLh^s7y-MRC00{-mS72%oSl>q"
    "dVnfA**?o1I4LV5*H%SfXRX~j*x=x&sfra{wwUSr_H3TYr|h_M??6o)0;+q4-AH$NxVNk1mnEs4A"
    ";BK&%qD1a4Sxta(l%)BXpu$o@n&8-ga0iDaIqXB*|ipm(n<9&Q2&xdP}8`fzAJSm?VK}iwt_jAE~"
    "tga_GLzDz=(05)M4;$$>2Ep>XO@+?>R1%7=tWSsb3;wdt;0yMewb2hGia-&eolWo;8&eC-XPV<4*"
    "ylm(|tINAhzP?5F*o(1o3AWNYB~UT~%lIV=Vz`F85|_xYhCdwH`hZl_cgZr<*$yQckd5nHEu8#W3"
    "p-3ffY{YjmYwGPdVp>Ztv)h)lN(7;Qow0K%|WDokD<LUv}9UqeT%s>!?G;EV%GBWoHT0$A&!ZpCN"
    "fET$)kbh=t-zg16YytPV8Y3Yft4mO8pVP^=PK%W=20l_)7`=-{bV~1BzVou+TM<Dbcke_+s>md~U"
    "QO`N{;d{Q@hI5Rb5NAWi=a5IUWO(=n&ndPIShq&)m$}ivX#o>)9MSO3zX7owqm8Yi-Bha>S5O><h"
    "TY|h9sZ%Rq~pHlh;T4QwnAp?nV2}RTx|wus0MQ8!x;!|5nc#`aWD~od2?!^dCB=epRphfq(vmvHu"
    "M<8IXJ"
)
_UNICODE14_ASSIGNED_RANGES = None


def _load_unicode14_assigned_ranges():
    """Decode the Unicode 14.0.0 assigned codepoint ranges (U+0080..U+10FFFF)."""
    global _UNICODE14_ASSIGNED_RANGES
    raw = zlib.decompress(base64.b85decode(_UNICODE14_ASSIGNED_B85))
    starts = []
    ends = []
    idx = 0
    prev = 0
    n = len(raw)
    while idx < n:
        vals = []
        for _ in range(2):
            val = 0
            shift = 0
            while True:
                b = raw[idx]
                idx += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            vals.append(val)
        start = prev + vals[0]
        end = start + vals[1]
        starts.append(start)
        ends.append(end)
        prev = end
    _UNICODE14_ASSIGNED_RANGES = (tuple(starts), tuple(ends))
    return _UNICODE14_ASSIGNED_RANGES


def _is_unicode14_assigned(cp):
    """Return True if cp is assigned in Unicode 14.0.0 (matching Qt QChar::Unicode_14_0)."""
    if cp < 0x80:
        return cp >= 0
    ranges = _UNICODE14_ASSIGNED_RANGES
    if ranges is None:
        ranges = _load_unicode14_assigned_ranges()
    starts, ends = ranges
    idx = bisect_right(starts, cp) - 1
    return idx >= 0 and cp <= ends[idx]


def _is_forbidden_host_label_char(ch):
    cp = ord(ch)
    if cp < 0x80:
        return not (0x30 <= cp <= 0x39 or 0x41 <= cp <= 0x5A or 0x61 <= cp <= 0x7A or cp == 0x2D)
    cat = unicodedata.category(ch)
    if cat in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp", "Zs"):
        return True
    if not _is_unicode14_assigned(cp):
        return True
    if (
        (0xFE00 <= cp <= 0xFE0F)
        or (0xE0100 <= cp <= 0xE01EF)
        or (0x180B <= cp <= 0x180F)
        or (0x2FF0 <= cp <= 0x2FFF)
        or (0xFDD0 <= cp <= 0xFDEF)
        or (cp & 0xFFFE) == 0xFFFE
        or (0x105C0 <= cp <= 0x105FF)
        or (0x11080 <= cp <= 0x110CF)
        or (0x11100 <= cp <= 0x1114F)
        or (0x11300 <= cp <= 0x113FF)
        or (0x11480 <= cp <= 0x114DF)
        or (0x11580 <= cp <= 0x115FF)
        or (0x11900 <= cp <= 0x1195F)
        or (0x16100 <= cp <= 0x1613F)
        or (0x16D40 <= cp <= 0x16D7F)
        or (0x1D100 <= cp <= 0x1D1FF)
    ):
        return True
    return cp in (
        0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x1806,
        0x3002, 0x3164, 0x31EF, 0xFFA0, 0xFF0E, 0xFF61, 0xFFFC, 0xFFFD,
    )


def _uts46_map_host_label(lbl):
    return unicodedata.normalize(
        "NFC",
        "".join(
            "\u00df" if ch in ("\u00df", "\u1e9e")
            else ("\u03c2" if ch == "\u03c2" else unicodedata.normalize("NFKC", ch).casefold())
            for ch in lbl
        ),
    )


def _host_label_bidi_dir(ch):
    # U+1171E changed from NSM (Unicode 14.0-15.1) to L (Unicode 16.0+).
    if ord(ch) == 0x1171E:
        return "L"
    return unicodedata.bidirectional(ch)


def _is_valid_host_label_bidi(lbl):
    dirs = [_host_label_bidi_dir(ch) for ch in lbl]
    if not any(d in ("R", "AL", "AN") for d in dirs):
        return True
    if dirs[0] in ("R", "AL"):
        if any(d not in ("R", "AL", "AN", "EN", "ES", "CS", "ET", "ON", "BN", "NSM") for d in dirs):
            return False
        if "EN" in dirs and "AN" in dirs:
            return False
        return dirs[-1] in ("R", "AL")
    return False


def _raw_host_from_netloc(netloc):
    host_port = netloc.rsplit("@", 1)[-1]
    if host_port.startswith("["):
        end = host_port.find("]")
        return host_port[1:end] if end >= 0 else ""
    return host_port.partition(":")[0]


def _sanitize_strict_host(host):
    if not host:
        return ""
    if ":" in host:
        candidate = host[1:-1] if (host.startswith("[") and host.endswith("]")) else host
        try:
            ipaddress.IPv6Address(candidate)
        except ValueError:
            return ""
        return f"[{candidate}]"
    trailing_dot = host.endswith(".") and len(host) > 1
    core = host[:-1] if trailing_dot else host
    if not core or ".." in core or core.startswith(".") or core.endswith("."):
        return ""
    host_has_non_ascii = any(ord(ch) >= 0x80 for ch in core)
    raw_lbls = core.split(".")
    ascii_lbls = []
    for raw_lbl in raw_lbls:
        if (
            not raw_lbl
            or raw_lbl.startswith("-")
            or raw_lbl.endswith("-")
            or any(_is_forbidden_host_label_char(ch) for ch in raw_lbl)
        ):
            return ""
        norm_lbl = unicodedata.normalize("NFKC", raw_lbl)
        if (
            not norm_lbl
            or norm_lbl.startswith("-")
            or norm_lbl.endswith("-")
            or "." in norm_lbl
            or unicodedata.category(norm_lbl[0]).startswith("M")
            or any(_is_forbidden_host_label_char(ch) for ch in norm_lbl)
            or not _is_valid_host_label_bidi(norm_lbl)
        ):
            return ""
        if norm_lbl.lower().startswith("xn--"):
            albl = norm_lbl.lower()
            if not _STRICT_HOST_LABEL_RE.fullmatch(albl):
                return ""
            try:
                mapped_lbl = albl[4:].encode("ascii").decode("punycode")
            except (UnicodeError, OverflowError):
                return ""
            if (
                not mapped_lbl
                or not any(ord(c) >= 0x80 for c in mapped_lbl)
                or mapped_lbl != _uts46_map_host_label(mapped_lbl)
                or mapped_lbl.startswith("-")
                or mapped_lbl.endswith("-")
                or unicodedata.category(mapped_lbl[0]).startswith("M")
                or any(_is_forbidden_host_label_char(ch) for ch in mapped_lbl)
                or not _is_valid_host_label_bidi(mapped_lbl)
            ):
                return ""
            try:
                re_albl = "xn--" + mapped_lbl.encode("punycode").decode("ascii")
                u16 = mapped_lbl.encode("utf-16-be")
            except (UnicodeError, OverflowError):
                return ""
            if re_albl != albl or (len(u16) >= 8 and u16[4:8] == b"\x00-\x00-"):
                return ""
            ascii_lbls.append(albl)
        else:
            mapped_lbl = _uts46_map_host_label(raw_lbl)
            if (
                not mapped_lbl
                or mapped_lbl.startswith("-")
                or mapped_lbl.endswith("-")
                or unicodedata.category(mapped_lbl[0]).startswith("M")
                or any(_is_forbidden_host_label_char(ch) for ch in mapped_lbl)
                or not _is_valid_host_label_bidi(mapped_lbl)
            ):
                return ""
            if host_has_non_ascii:
                try:
                    u16 = mapped_lbl.encode("utf-16-be")
                except UnicodeError:
                    return ""
                if len(u16) >= 8 and u16[4:8] == b"\x00-\x00-":
                    return ""
            if any(ord(c) >= 0x80 for c in mapped_lbl):
                try:
                    albl = "xn--" + mapped_lbl.encode("punycode").decode("ascii")
                except (UnicodeError, OverflowError):
                    return ""
            else:
                albl = mapped_lbl
            if not _STRICT_HOST_LABEL_RE.fullmatch(albl):
                return ""
            ascii_lbls.append(albl)
    ascii_core = ".".join(ascii_lbls)
    if len(ascii_core) > 253:
        return ""
    return host


def _url_percent_decode_variants(text, max_rounds=16):
    yield text
    cur = text
    for _ in range(max_rounds):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        yield nxt
        cur = nxt


def _cred_decode_variants(text):
    for v in _url_percent_decode_variants(text):
        yield v
        syn = _decode_cred_syntax_only(v)
        if syn != v:
            yield syn


def _url_has_embedded_creds(part, *, is_path=False):
    if is_path and ("://" in part or "//" in part):
        return True
    if "@" not in part and "//" not in part:
        return False
    host_stop = {"/", "?", "#", "&", ";", ",", " ", "\t", "\r", "\n"}
    n = len(part)
    if is_path:
        boundary = {"/", "?", "#", " ", "\t", "\r", "\n"}
        seg_start = 0
        first_colon = -1
        last_sep = -1
        for i, ch in enumerate(part):
            if ch in boundary:
                seg_start = i + 1
                first_colon = -1
                last_sep = -1
                continue
            if ch in (",", ";"):
                last_sep = i
                continue
            if ch == ":" and first_colon < 0:
                first_colon = i
                continue
            if ch == "@" and i + 1 < n and part[i + 1] not in host_stop:
                if seg_start > 0 and last_sep >= seg_start and i > last_sep + 1:
                    return True
                if seg_start <= first_colon < i - 1:
                    return True
        return False
    boundary = {"/", "?", "#", " ", "\t", "\r", "\n"}
    seg_start = 0
    last_eq = -1
    first_colon = -1
    eq_before_colon = -1
    saw_non_colon_after_colon = False
    saw_dslash = False
    saw_at_host = False
    for i, ch in enumerate(part):
        if ch == "/" and i > 0 and part[i - 1] == "/":
            saw_dslash = True
            if saw_at_host:
                return True
        if ch in boundary:
            seg_start = i + 1
            last_eq = -1
            first_colon = -1
            eq_before_colon = -1
            saw_non_colon_after_colon = False
            if ch != "/":
                saw_dslash = False
                saw_at_host = False
            continue
        if ch == "=":
            last_eq = i
            if first_colon >= 0:
                saw_non_colon_after_colon = True
            continue
        if ch == ":":
            if first_colon < 0:
                first_colon = i
                eq_before_colon = last_eq
                saw_non_colon_after_colon = False
            continue
        if ch == "@":
            if i + 1 < n and part[i + 1] not in host_stop:
                if saw_dslash:
                    return True
                saw_at_host = True
                if first_colon >= 0:
                    user_start = (eq_before_colon + 1) if eq_before_colon >= seg_start else seg_start
                    if (user_start < first_colon < i - 1) or (
                        user_start == first_colon < i - 1 and saw_non_colon_after_colon
                    ):
                        return True
            continue
        if first_colon >= 0:
            saw_non_colon_after_colon = True
    return False


def _frag_piece_safe_end(piece):
    if not any(":" in v for v in _url_percent_decode_variants(piece)):
        return True
    if "=" not in piece:
        return False
    raw_k, _, raw_v = piece.partition("=")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", raw_k):
        return False
    val_variants = list(_url_percent_decode_variants(raw_v))
    if any("@" in v for v in _cred_decode_variants(raw_v)):
        return False
    dec_v = val_variants[-1]
    if ":" not in dec_v or re.fullmatch(r"\d+(?::\d+)+", dec_v):
        return True
    cred_v = _SINGLE_ENCODED_RBRACK_RE.sub(
        "]",
        _SINGLE_ENCODED_LBRACK_RE.sub(
            "[", _SINGLE_ENCODED_SLASH_RE.sub("/", _decode_cred_syntax_only(raw_v))
        ),
    )
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", cred_v) or cred_v.startswith("//"):
        try:
            pc = urllib.parse.urlsplit(cred_v if "://" in cred_v else f"https:{cred_v}")
            p_port = pc.port if ":" in pc.netloc else None
        except ValueError:
            return False
        if ":" in pc.netloc and (
            "%" in pc.netloc or pc.username or pc.password or not pc.hostname or (p_port is not None and p_port > 65535)
        ):
            return False
    saw_url_variant = False
    for v in val_variants:
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", v) or v.startswith("//"):
            saw_url_variant = True
            try:
                p = urllib.parse.urlsplit(v if "://" in v else f"https:{v}")
                port = p.port
            except ValueError:
                return False
            if not (
                p.hostname
                and "%" not in p.netloc
                and not p.username
                and not p.password
                and (port is None or port <= 65535)
                and ":" not in p.path
                and ":" not in p.query
                and ":" not in p.fragment
                and "%3a" not in p.path.lower()
                and "%3a" not in p.query.lower()
                and "%3a" not in p.fragment.lower()
            ):
                return False
    return saw_url_variant


def _piece_has_unterminated_url_authority(piece):
    if "=" in piece:
        raw_k, _, raw_v = piece.partition("=")
        raw_val = raw_v if re.fullmatch(r"[A-Za-z0-9._-]+", raw_k) else piece
    else:
        raw_val = piece
    src_variants = list(_url_percent_decode_variants(raw_val))
    m_raw = re.match(
        r"^(?:[A-Za-z][A-Za-z0-9+.-]*(?::|%(?:25)*3[Aa]))?(?:/|%(?:25)*2[Ff])(?:/|%(?:25)*2[Ff])",
        raw_val,
    )
    raw_has_lit_delim = bool(m_raw and any(c in raw_val[m_raw.end():] for c in ("/", "?", "#")))
    unterm = False
    all_fqdn = True
    for cand in src_variants:
        if not (re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", cand) or cand.startswith("//")):
            continue
        try:
            p = urllib.parse.urlsplit(cand if "://" in cand else f"https:{cand}")
            _ = p.port
        except ValueError:
            unterm = True
            all_fqdn = False
            continue
        if p.hostname:
            decoded_unterm = not p.path and not p.query and not p.fragment
            if decoded_unterm or not raw_has_lit_delim:
                unterm = True
                if decoded_unterm and "." not in p.hostname and ":" not in p.hostname:
                    all_fqdn = False
    return unterm, all_fqdn


def _split_raw_kv_params(raw_text):
    pieces = raw_text.split("&")
    n = len(pieces)
    if n <= 1:
        return pieces
    suf_any_at = [False] * (n + 1)
    suf_non_email_at = [False] * (n + 1)
    for k in range(n - 1, -1, -1):
        has_at = False
        has_non_email_at = False
        for v in _cred_decode_variants(pieces[k]):
            if "@" in v:
                has_at = True
                before_at, _, after_at = v.partition("@")
                if "=" not in before_at or not re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", after_at
                ):
                    has_non_email_at = True
        suf_any_at[k] = has_at or suf_any_at[k + 1]
        suf_non_email_at[k] = has_non_email_at or suf_non_email_at[k + 1]
    out = []
    cur = [pieces[0]]
    for idx in range(1, n):
        nxt = pieces[idx]
        can_split = re.match(r"^[A-Za-z0-9._-]+=", nxt) and len(cur) == 1 and _frag_piece_safe_end(cur[0])
        if can_split:
            unterm, host_is_fqdn = _piece_has_unterminated_url_authority(cur[0])
            if unterm and (suf_non_email_at[idx] if host_is_fqdn else suf_any_at[idx]):
                can_split = False
        if can_split:
            out.append(cur[0])
            cur = [nxt]
        else:
            cur.append(nxt)
    out.append("&".join(cur))
    return out


def _is_valid_problem_source_url(url):
    if not isinstance(url, str) or not url or url != url.strip():
        return False
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    if not re.fullmatch(r"https?://\S+", url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
        if "[" in parsed.netloc:
            if not parsed.hostname:
                return False
            ipaddress.IPv6Address(parsed.hostname)
    except ValueError:
        return False
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or "@" in parsed.netloc
        or "\\" in parsed.netloc
        or "%" in parsed.netloc
        or not _sanitize_strict_host(_raw_host_from_netloc(parsed.netloc))
        or (port is not None and port > 65535)
    ):
        return False
    if any(
        _url_has_embedded_creds(v, is_path=True)
        for v in _cred_decode_variants(parsed.path)
    ):
        return False
    if parsed.query:
        for raw_item in _split_raw_kv_params(parsed.query):
            if not raw_item:
                continue
            cands = [raw_item]
            if "=" in raw_item:
                rk, _, rv = raw_item.partition("=")
                if re.fullmatch(r"[A-Za-z0-9._-]+", rk):
                    cands.extend((rk, rv))
            for cand in cands:
                if cand and any(
                    _url_has_embedded_creds(v, is_path=False)
                    for v in _cred_decode_variants(cand)
                ):
                    return False
    if parsed.fragment:
        for raw_frag in _split_raw_kv_params(parsed.fragment):
            if not raw_frag:
                continue
            cands = [raw_frag]
            if "=" in raw_frag:
                rk, _, rv = raw_frag.partition("=")
                if re.fullmatch(r"[A-Za-z0-9._-]+", rk):
                    cands.extend((rk, rv))
            for cand in cands:
                if cand and any(
                    _url_has_embedded_creds(v, is_path=False)
                    for v in _cred_decode_variants(cand)
                ):
                    return False
    return True


def fetch_remote_head(upstream_repo):
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", upstream_repo or ""):
        return "", ""
    url = f"https://api.github.com/repos/{upstream_repo}/commits/main"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "opinionated-plugin/0.1"},
    )
    max_remote_bytes = 262144
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read(max_remote_bytes + 1)
        if len(raw) > max_remote_bytes:
            return "", "remote response too large"
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            return "", "invalid sha"
        sha = payload.get("sha")
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha, ""
        return "", "invalid sha"
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, ValueError, OSError) as exc:
        return "", sanitize_text(exc, 80)


def parse_expected_routers_json(raw_json):
    if not isinstance(raw_json, str) or not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    out = []
    seen = set()
    for item in parsed:
        if not isinstance(item, str):
            continue
        val = item.strip()
        if _is_valid_slug(val) and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _table_cols(conn, table_name):
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()}


def read_upstream_meta_and_validate(path, *, require_full_schema=False):
    try:
        conn = sqlite3.connect(sqlite_ro_uri(path), uri=True, timeout=SQLITE_TIMEOUT)
        try:
            qc_rows = conn.execute("PRAGMA quick_check(1)").fetchall()
            if len(qc_rows) != 1 or qc_rows[0][0] != "ok":
                return None, False, "upstream.db failed quick_check"
            conn.execute("DROP TABLE IF EXISTS temp._v_p_vocab")
            conn.execute("DROP TABLE IF EXISTS temp._v_s_vocab")
            conn.execute("DROP TABLE IF EXISTS temp._v_tok_v")
            conn.execute("DROP TABLE IF EXISTS temp._v_tok")

            tok_state = {"ready": False}

            def _sqlite_has_tokens(txt):
                if not tok_state["ready"]:
                    conn.execute(
                        'CREATE VIRTUAL TABLE temp._v_tok USING fts5(txt, tokenize = "unicode61 remove_diacritics 2")'
                    )
                    conn.execute("CREATE VIRTUAL TABLE temp._v_tok_v USING fts5vocab(temp, _v_tok, row)")
                    tok_state["ready"] = True
                conn.execute("DELETE FROM temp._v_tok")
                conn.execute("INSERT INTO temp._v_tok(txt) VALUES (?)", (txt,))
                return conn.execute("SELECT 1 FROM temp._v_tok_v LIMIT 1").fetchone() is not None

            master = {}
            master_sql = {}
            for row in conn.execute("SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')").fetchall():
                if isinstance(row[0], str):
                    if row[1] in ("view", "trigger"):
                        return None, False, f"upstream.db has unexpected {row[1]} '{row[0]}'"
                    if row[1] == "table" and row[0] not in _ALLOWED_UPSTREAM_TABLES:
                        return None, False, f"upstream.db has unexpected table '{row[0]}'"
                    master[row[0]] = row[1]
                    master_sql[row[0]] = row[2] or ""
            if master.get("meta") != "table":
                return None, False, "upstream.db missing meta table"
            if _table_cols(conn, "meta") != {"key", "value"}:
                return None, False, "upstream.db meta table schema invalid"

            if conn.execute("SELECT 1 FROM meta WHERE typeof(key) != 'text' OR typeof(value) != 'text' LIMIT 1").fetchone() is not None:
                return None, False, "upstream.db meta contains non-text row"
            meta = {}
            try:
                meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
            except (sqlite3.OperationalError, UnicodeDecodeError):
                return None, False, "upstream.db meta contains invalid UTF-8 text"
            for k, v in meta_rows:
                if not isinstance(k, str) or not isinstance(v, str):
                    return None, False, "upstream.db meta contains non-string row"
                try:
                    k.encode("utf-8", "strict")
                    v.encode("utf-8", "strict")
                except UnicodeEncodeError:
                    return None, False, "upstream.db meta contains invalid UTF-8 text"
                meta[k] = v

            if meta.get("schema_version") != "1":
                return meta, False, "unsupported or missing upstream schema_version"

            meta_repo = meta.get("upstream_repo") or ""
            if meta_repo and not REPO_RE.fullmatch(meta_repo):
                return meta, False, "upstream.db meta['upstream_repo'] is invalid"
            raw_commit = (meta.get("git_commit") or "").strip().lower()
            if raw_commit and not GIT_COMMIT_META_RE.fullmatch(raw_commit):
                return meta, False, "upstream.db meta['git_commit'] is invalid"
            if "git_commit" in meta:
                meta["git_commit"] = raw_commit
            if meta.get("expected_routers_json"):
                try:
                    routers_val = json.loads(meta["expected_routers_json"])
                except (ValueError, TypeError, RecursionError):
                    return meta, False, "upstream.db meta['expected_routers_json'] is invalid"
                if not isinstance(routers_val, list) or not all(isinstance(r, str) and SLUG_RE.fullmatch(r) for r in routers_val):
                    return meta, False, "upstream.db meta['expected_routers_json'] contains invalid router slug"
            for dict_key in ("aliases_json", "asset_hints_json"):
                if meta.get(dict_key):
                    try:
                        parsed_meta = json.loads(meta[dict_key])
                    except (ValueError, TypeError, RecursionError):
                        return meta, False, f"upstream.db meta[{dict_key!r}] is invalid JSON"
                    if not isinstance(parsed_meta, dict) or not all(
                        isinstance(mk, str) and isinstance(mv, str) for mk, mv in parsed_meta.items()
                    ):
                        return meta, False, f"upstream.db meta[{dict_key!r}] must be a string map"
            for list_key in ("topic_aliases_json", "discover_probes_json"):
                if meta.get(list_key):
                    try:
                        parsed_meta = json.loads(meta[list_key])
                    except (ValueError, TypeError, RecursionError):
                        return meta, False, f"upstream.db meta[{list_key!r}] is invalid JSON"
                    if not isinstance(parsed_meta, list) or not all(isinstance(mv, str) for mv in parsed_meta):
                        return meta, False, f"upstream.db meta[{list_key!r}] must be a string list"
            if meta.get("asset_companions_json"):
                try:
                    parsed_meta = json.loads(meta["asset_companions_json"])
                except (ValueError, TypeError, RecursionError):
                    return meta, False, "upstream.db meta['asset_companions_json'] is invalid JSON"
                if not isinstance(parsed_meta, dict) or not all(
                    isinstance(mk, str) and isinstance(mv, list) and all(isinstance(item, str) for item in mv)
                    for mk, mv in parsed_meta.items()
                ):
                    return meta, False, "upstream.db meta['asset_companions_json'] must be a map of string lists"

            corpus_tables = ("categories", "problems", "problem_tags", "problem_sources", "problems_fts")
            skill_tables = ("skills", "skill_docs", "skill_sections", "skill_sections_fts")
            has_corpus = require_full_schema or any(t in master for t in corpus_tables)
            has_skills = require_full_schema or any(t in master for t in skill_tables)
            has_assets = require_full_schema or ("assets" in master)
            if not (has_corpus or has_skills or has_assets):
                return meta, False, "upstream.db contains no corpus, skills, or assets tables"

            if has_corpus:
                for t in corpus_tables:
                    if master.get(t) != "table":
                        return meta, False, f"upstream.db missing {t} table"
                if not {"key", "label"} <= _table_cols(conn, "categories"):
                    return meta, False, "upstream.db categories table missing required columns"
                req_problems = {
                    "id", "slug", "title", "category", "symptom", "cause", "fix", "verify",
                    "severity", "frequency", "danger", "audit_status", "audit_confidence",
                    "audit_note", "cause_reconciled", "checked_against",
                }
                if not req_problems <= _table_cols(conn, "problems"):
                    return meta, False, "upstream.db problems table missing required columns"
                if not {"problem_id", "tag"} <= _table_cols(conn, "problem_tags"):
                    return meta, False, "upstream.db problem_tags table missing required columns"
                if not {"problem_id", "url"} <= _table_cols(conn, "problem_sources"):
                    return meta, False, "upstream.db problem_sources table missing required columns"
                if _norm_index_sql(master_sql.get("problems_fts", "")) != _norm_index_sql(_UPSTREAM_PROBLEMS_FTS_SQL):
                    return meta, False, "upstream.db problems_fts schema invalid"
                if _table_cols(conn, "problems_fts") != {"symptom", "title", "cause", "fix", "tags", "problem_id"}:
                    return meta, False, "upstream.db problems_fts columns invalid"
                conn.execute("SELECT problem_id, bm25(problems_fts) FROM problems_fts WHERE problems_fts MATCH 'opinionatedprobeunlikelytoken' LIMIT 1")
                if conn.execute(
                    "SELECT 1 FROM categories WHERE typeof(key) != 'text' OR typeof(label) != 'text' LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db categories contains invalid column storage type"
                if conn.execute(
                    "SELECT 1 FROM problems WHERE typeof(id) != 'integer' "
                    "OR typeof(slug) != 'text' OR typeof(symptom) != 'text' OR typeof(fix) != 'text' "
                    "OR typeof(title) NOT IN ('text','null') OR typeof(category) NOT IN ('text','null') "
                    "OR typeof(cause) NOT IN ('text','null') OR typeof(verify) NOT IN ('text','null') "
                    "OR typeof(severity) NOT IN ('text','null') OR typeof(frequency) NOT IN ('text','null') "
                    "OR typeof(danger) NOT IN ('text','null') OR typeof(audit_status) NOT IN ('text','null') "
                    "OR typeof(audit_confidence) NOT IN ('text','null') OR typeof(audit_note) NOT IN ('text','null') "
                    "OR typeof(cause_reconciled) NOT IN ('text','null') OR typeof(checked_against) NOT IN ('text','null') LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problems contains invalid column storage type"
                if conn.execute(
                    "SELECT 1 FROM problem_tags WHERE typeof(problem_id) != 'integer' OR typeof(tag) NOT IN ('text','null') LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problem_tags contains invalid column storage type"
                if conn.execute(
                    "SELECT 1 FROM problem_sources WHERE typeof(problem_id) != 'integer' OR typeof(url) != 'text' LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problem_sources contains invalid column storage type"
                if conn.execute(
                    "SELECT 1 FROM problem_tags t LEFT JOIN problems p ON p.id = t.problem_id WHERE p.id IS NULL LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problem_tags contains orphan problem_id"
                for _ in conn.execute("SELECT key, label FROM categories"):
                    pass
                for _ in conn.execute(
                    "SELECT slug, title, category, symptom, cause, fix, verify, severity, frequency, "
                    "danger, audit_status, audit_confidence, audit_note, cause_reconciled, checked_against FROM problems"
                ):
                    pass
                for _ in conn.execute("SELECT tag FROM problem_tags"):
                    pass
                for (src_url,) in conn.execute("SELECT url FROM problem_sources"):
                    if not isinstance(src_url, str) or not src_url.strip():
                        return meta, False, "upstream.db problem_sources contains blank url"
                    if not _is_valid_problem_source_url(src_url):
                        return meta, False, "upstream.db problem_sources contains invalid url"
                if conn.execute(
                    "SELECT 1 FROM problem_sources s LEFT JOIN problems p ON p.id = s.problem_id WHERE p.id IS NULL LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problem_sources contains orphan problem_id"
                if conn.execute(
                    "SELECT 1 FROM problems WHERE audit_status IS NULL "
                    "OR (audit_status COLLATE BINARY) NOT IN ('ok', 'corrected', 'unaudited', 'gapfill-unaudited') LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problems contains missing or invalid audit_status"
                if conn.execute(
                    "SELECT 1 FROM problems p WHERE (p.audit_status COLLATE BINARY) IN ('ok', 'corrected') "
                    "AND NOT EXISTS (SELECT 1 FROM problem_sources s WHERE s.problem_id = p.id) LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db audited problem missing problem_sources citation"
                for _ in conn.execute("SELECT symptom, title, cause, fix, tags, problem_id FROM problems_fts"):
                    pass
                if conn.execute(
                    "SELECT 1 FROM problems_fts WHERE typeof(symptom) NOT IN ('text','null') "
                    "OR typeof(title) NOT IN ('text','null') OR typeof(cause) NOT IN ('text','null') "
                    "OR typeof(fix) NOT IN ('text','null') OR typeof(tags) NOT IN ('text','null') LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problems_fts contains non-text value"

                p_cnt = conn.execute("SELECT count(*) FROM problems").fetchone()[0]
                p_fts_cnt, p_fts_dist = conn.execute("SELECT count(*), count(DISTINCT problem_id) FROM problems_fts").fetchone()
                if p_fts_cnt != p_cnt or p_fts_dist != p_cnt:
                    return meta, False, "upstream.db problems_fts count mismatch"
                if conn.execute(
                    "SELECT id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems "
                    "EXCEPT "
                    "SELECT problem_id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems_fts LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problems_fts content mismatch with problems"
                if conn.execute(
                    "SELECT problem_id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems_fts "
                    "EXCEPT "
                    "SELECT id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db problems_fts references mismatched or nonexistent problem"

                expected_tags = {}
                for t_pid, t_val in conn.execute("SELECT problem_id, tag FROM problem_tags"):
                    bucket = expected_tags.setdefault(t_pid, set())
                    for tok in str(t_val or "").split():
                        bucket.add(tok)
                seen_fts_pids = set()
                for f_pid, f_tags in conn.execute("SELECT problem_id, COALESCE(tags, '') FROM problems_fts"):
                    seen_fts_pids.add(f_pid)
                    if set(str(f_tags or "").split()) != expected_tags.get(f_pid, set()):
                        return meta, False, "upstream.db problems_fts tags mismatch"
                if any(pid not in seen_fts_pids for pid in expected_tags):
                    return meta, False, "upstream.db problem_tags references unindexed problem_id"

                conn.execute("CREATE VIRTUAL TABLE temp._v_p_vocab USING fts5vocab(main, problems_fts, instance)")
                vrow = conn.execute("SELECT term, doc FROM temp._v_p_vocab LIMIT 1").fetchone()
                if vrow is not None:
                    q_term = '"' + str(vrow[0]).replace('"', '""') + '"'
                    hit = conn.execute(
                        "SELECT rowid, bm25(problems_fts) FROM problems_fts WHERE problems_fts MATCH ? AND rowid = ? LIMIT 1",
                        (q_term, vrow[1]),
                    ).fetchone()
                    if hit is None:
                        return meta, False, "upstream.db problems_fts real search probe failed"
                else:
                    conn.execute("SELECT rowid, bm25(problems_fts) FROM problems_fts WHERE problems_fts MATCH 'probe' LIMIT 1")
                p_indexed_cols = set(conn.execute("SELECT DISTINCT doc, col FROM temp._v_p_vocab"))
                p_col_names = ("symptom", "title", "cause", "fix", "tags")
                for f_row in conn.execute(
                    "SELECT rowid, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,''), COALESCE(tags,'') FROM problems_fts"
                ):
                    rid = f_row[0]
                    for ci, cname in enumerate(p_col_names):
                        txt = f_row[ci + 1]
                        if txt and (rid, cname) not in p_indexed_cols and _sqlite_has_tokens(txt):
                            return meta, False, "upstream.db problems_fts missing FTS5 postings for searchable content"

            if has_skills:
                for t in skill_tables:
                    if master.get(t) != "table":
                        return meta, False, f"upstream.db missing {t} table"
                if not {"name", "description", "files_json"} <= _table_cols(conn, "skills"):
                    return meta, False, "upstream.db skills table missing required columns"
                if not {"id", "skill_name", "filename", "title", "body"} <= _table_cols(conn, "skill_docs"):
                    return meta, False, "upstream.db skill_docs table missing required columns"
                if not {"id", "section_id", "skill_name", "filename", "heading", "level", "seq", "body"} <= _table_cols(conn, "skill_sections"):
                    return meta, False, "upstream.db skill_sections table missing required columns"
                if _norm_index_sql(master_sql.get("skill_sections_fts", "")) != _norm_index_sql(_UPSTREAM_SKILL_SECTIONS_FTS_SQL):
                    return meta, False, "upstream.db skill_sections_fts schema invalid"
                if _table_cols(conn, "skill_sections_fts") != {"heading", "skill_name", "filename", "body", "section_id"}:
                    return meta, False, "upstream.db skill_sections_fts columns invalid"
                conn.execute("SELECT section_id, bm25(skill_sections_fts) FROM skill_sections_fts WHERE skill_sections_fts MATCH 'opinionatedprobeunlikelytoken' LIMIT 1")
                if conn.execute(
                    "SELECT 1 FROM skills WHERE typeof(name) != 'text' "
                    "OR typeof(description) != 'text' "
                    "OR typeof(files_json) != 'text' LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db skills contains invalid column storage type"
                if conn.execute(
                    "SELECT 1 FROM skill_docs WHERE typeof(id) != 'integer' "
                    "OR typeof(skill_name) != 'text' OR typeof(filename) != 'text' "
                    "OR typeof(title) NOT IN ('text','null') OR typeof(body) != 'text' LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db skill_docs contains invalid column storage type"
                for _ in conn.execute("SELECT name, description, files_json FROM skills"):
                    pass
                doc_keys = {
                    (r[0], r[1])
                    for r in conn.execute("SELECT skill_name, filename, title, body FROM skill_docs").fetchall()
                }
                for sname, raw_fj in conn.execute("SELECT name, files_json FROM skills").fetchall():
                    try:
                        parsed_fj = json.loads(raw_fj)
                    except (ValueError, TypeError, RecursionError):
                        return meta, False, f"upstream.db skills.files_json invalid JSON for {sanitize_text(sname, 40)}"
                    if not isinstance(parsed_fj, list) or not all(isinstance(x, str) for x in parsed_fj):
                        return meta, False, f"upstream.db skills.files_json must be a string list for {sanitize_text(sname, 40)}"
                    if "SKILL.md" not in parsed_fj:
                        return meta, False, f"upstream.db skill {sanitize_text(sname, 40)} files_json missing SKILL.md"
                    if (sname, "SKILL.md") not in doc_keys:
                        return meta, False, f"upstream.db skill {sanitize_text(sname, 40)} missing required SKILL.md document"
                    for fn in parsed_fj:
                        if (sname, fn) not in doc_keys:
                            return meta, False, f"upstream.db skill {sanitize_text(sname, 40)} missing document {sanitize_text(fn, 40)}"
                if conn.execute(
                    "SELECT 1 FROM skill_sections WHERE typeof(id) != 'integer' "
                    "OR typeof(level) != 'integer' OR level NOT IN (1, 2, 3) "
                    "OR typeof(seq) NOT IN ('integer', 'null') "
                    "OR typeof(section_id) != 'text' "
                    "OR typeof(heading) NOT IN ('text','null') "
                    "OR typeof(skill_name) NOT IN ('text','null') OR typeof(filename) NOT IN ('text','null') "
                    "OR typeof(body) NOT IN ('text','null') LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db skill_sections contains invalid column storage type or heading level"
                if conn.execute(
                    "SELECT 1 FROM skill_sections_fts WHERE typeof(section_id) != 'text' "
                    "OR typeof(heading) NOT IN ('text','null') "
                    "OR typeof(skill_name) NOT IN ('text','null') OR typeof(filename) NOT IN ('text','null') "
                    "OR typeof(body) NOT IN ('text','null') LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db skill_sections_fts contains non-text value"
                for _ in conn.execute("SELECT section_id, skill_name, filename, heading, body FROM skill_sections"):
                    pass
                for _ in conn.execute("SELECT heading, skill_name, filename, body, section_id FROM skill_sections_fts"):
                    pass

                s_cnt = conn.execute("SELECT count(*) FROM skill_sections").fetchone()[0]
                s_fts_cnt, s_fts_dist = conn.execute("SELECT count(*), count(DISTINCT section_id) FROM skill_sections_fts").fetchone()
                if s_fts_cnt != s_cnt or s_fts_dist != s_cnt:
                    return meta, False, "upstream.db skill_sections_fts count mismatch"
                if conn.execute(
                    "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections "
                    "EXCEPT "
                    "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db skill_sections_fts content mismatch with skill_sections"
                if conn.execute(
                    "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts "
                    "EXCEPT "
                    "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db skill_sections_fts references mismatched or nonexistent section"

                conn.execute("CREATE VIRTUAL TABLE temp._v_s_vocab USING fts5vocab(main, skill_sections_fts, instance)")
                svrow = conn.execute("SELECT term, doc FROM temp._v_s_vocab LIMIT 1").fetchone()
                if svrow is not None:
                    q_term = '"' + str(svrow[0]).replace('"', '""') + '"'
                    hit = conn.execute(
                        "SELECT rowid, bm25(skill_sections_fts) FROM skill_sections_fts WHERE skill_sections_fts MATCH ? AND rowid = ? LIMIT 1",
                        (q_term, svrow[1]),
                    ).fetchone()
                    if hit is None:
                        return meta, False, "upstream.db skill_sections_fts real search probe failed"
                else:
                    conn.execute("SELECT rowid, bm25(skill_sections_fts) FROM skill_sections_fts WHERE skill_sections_fts MATCH 'probe' LIMIT 1")
                s_indexed_cols = set(conn.execute("SELECT DISTINCT doc, col FROM temp._v_s_vocab"))
                s_col_names = ("heading", "skill_name", "filename", "body")
                for f_row in conn.execute(
                    "SELECT rowid, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts"
                ):
                    rid = f_row[0]
                    for ci, cname in enumerate(s_col_names):
                        txt = f_row[ci + 1]
                        if txt and (rid, cname) not in s_indexed_cols and _sqlite_has_tokens(txt):
                            return meta, False, "upstream.db skill_sections_fts missing FTS5 postings for searchable content"

            if has_assets:
                if master.get("assets") != "table":
                    return meta, False, "upstream.db assets is not a table"
                if not {"name", "skill_name", "filename", "mode", "sha256", "size", "content"} <= _table_cols(conn, "assets"):
                    return meta, False, "upstream.db assets table missing required columns"
                if conn.execute(
                    "SELECT 1 FROM assets WHERE typeof(name) != 'text' "
                    "OR typeof(skill_name) != 'text' OR typeof(filename) != 'text' "
                    "OR typeof(sha256) NOT IN ('text', 'null') "
                    "OR typeof(mode) NOT IN ('integer', 'null') "
                    "OR (mode IS NOT NULL AND (mode < 0 OR mode > 511)) "
                    "OR typeof(size) NOT IN ('integer', 'null') "
                    "OR (size IS NOT NULL AND size < 0) "
                    "OR typeof(content) != 'blob' LIMIT 1"
                ).fetchone() is not None:
                    return meta, False, "upstream.db assets contains invalid column storage type"
                for _ in conn.execute("SELECT name, skill_name, filename, sha256 FROM assets"):
                    pass
                for a_name, a_sha, a_size, a_content in conn.execute(
                    "SELECT name, sha256, size, content FROM assets"
                ):
                    if a_size is None or a_size != len(a_content):
                        return meta, False, f"upstream.db asset {sanitize_text(a_name, 40)} size mismatch"
                    exp_sha = hashlib.sha256(a_content).hexdigest()
                    if not a_sha or a_sha.lower() != exp_sha:
                        return meta, False, f"upstream.db asset {sanitize_text(a_name, 40)} sha256 mismatch"

            return meta, True, ""
        finally:
            try:
                conn.execute("DROP TABLE IF EXISTS temp._v_p_vocab")
                conn.execute("DROP TABLE IF EXISTS temp._v_s_vocab")
                conn.execute("DROP TABLE IF EXISTS temp._v_tok_v")
                conn.execute("DROP TABLE IF EXISTS temp._v_tok")
            except sqlite3.Error:
                pass
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        return None, False, sanitize_text(exc, 80)


def read_upstream_meta(path):
    meta, valid, _ = read_upstream_meta_and_validate(path)
    return meta if valid else None


def _slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


def _is_rendered_pack_root(pack_root):
    if not isinstance(pack_root, str) or not pack_root:
        return False
    root = Path(pack_root)
    try:
        canon_root = root.resolve()
    except OSError:
        return False
    if not canon_root.is_dir():
        return False
    mf = canon_root / ".skillpack-manifest.json"
    return os.path.lexists(mf)


def _is_valid_pack_root(pack_root):
    if not _is_rendered_pack_root(pack_root):
        return False
    root = Path(pack_root)
    try:
        canon_root = root.resolve()
    except OSError:
        return False
    mf = canon_root / ".skillpack-manifest.json"
    inst = canon_root / "install.sh"
    try:
        if not mf.is_file() or mf.is_symlink():
            return False
        if not inst.is_file() or inst.is_symlink() or not _is_safe_local_file(inst):
            return False
        if inst.resolve() != canon_root / "install.sh":
            return False
    except OSError:
        return False
    return True


def _find_ancestor_rendered_pack_root(start_path, checked_dirs=None):
    if not start_path:
        return ""
    p = Path(start_path)
    for cand in p.parents:
        cand_key = os.path.normpath(str(cand))
        if checked_dirs is not None:
            if cand_key in checked_dirs:
                break
            checked_dirs.add(cand_key)
        if _is_rendered_pack_root(cand_key):
            try:
                return str(cand.resolve())
            except OSError:
                return ""
        if cand == cand.parent:
            break
    return ""


def _find_rendered_pack_root_from_upstream(upstream_db):
    if not upstream_db or not _is_valid_fs_str(str(upstream_db)):
        return ""
    up_path = Path(os.path.abspath(str(upstream_db)))
    checked_dirs = set()
    try:
        if up_path.exists():
            canon_up = up_path.resolve()
            found = _find_ancestor_rendered_pack_root(canon_up, checked_dirs)
            if found:
                return found
    except OSError:
        pass
    for anc in up_path.parents:
        anc_key = os.path.normpath(str(anc))
        if anc_key not in checked_dirs:
            checked_dirs.add(anc_key)
            if _is_rendered_pack_root(anc_key):
                try:
                    return str(anc.resolve())
                except OSError:
                    return ""
        try:
            canon_anc = anc.resolve()
        except OSError:
            canon_anc = None
        if canon_anc is not None:
            found = _find_ancestor_rendered_pack_root(canon_anc / "_probe_", checked_dirs)
            if found:
                return found
        if anc == anc.parent:
            break
    return ""


def _find_pack_root(skill_dir):
    try:
        canon_skill = skill_dir.resolve()
    except OSError:
        return ""
    cand = canon_skill.parent
    if cand == canon_skill:
        return ""
    try:
        canon_root = cand.resolve()
    except OSError:
        return ""
    if canon_skill.parent != canon_root:
        return ""
    return str(canon_root) if _is_valid_pack_root(str(canon_root)) else ""


def _find_cli_path(skill_dir, cli_name):
    if not _is_valid_slug(cli_name):
        return ""
    try:
        canon_skill = skill_dir.resolve()
    except OSError:
        return ""
    if not _find_pack_root(canon_skill):
        return ""
    local_cli = canon_skill / "scripts" / cli_name
    if local_cli.is_file() and os.access(local_cli, os.X_OK):
        try:
            canon_cli = local_cli.resolve()
            if canon_cli == canon_skill / "scripts" / cli_name:
                return str(canon_cli)
        except OSError:
            pass
    return ""


_ENV_PREFIX_RE = re.compile(r"\A[A-Z_][A-Z0-9_]*\Z")
_MAX_MANIFEST_JSON_BYTES = 1048576


def _derive_env_prefix(name):
    raw = re.sub(r"[^A-Z0-9]+", "_", str(name or "").upper()).strip("_")
    if not raw:
        return "OPSKILL"
    if raw[0].isdigit():
        return "_" + raw
    return raw


def _read_safe_pack_json_bytes(pp_raw):
    if not isinstance(pp_raw, str) or not pp_raw or "\x00" in pp_raw or not pp_raw.startswith("/") or pp_raw.endswith("/"):
        return None
    parts = pp_raw[1:].split("/")
    if not parts:
        return None
    for comp in parts:
        if not comp or comp in (".", ".."):
            return None
    my_uid = os.geteuid()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    dir_fd = -1
    file_fd = -1
    try:
        dir_fd = os.open("/", dir_flags)
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, my_uid):
            return None
        if (st.st_mode & 0o022) and not (st.st_mode & stat.S_ISVTX):
            return None
        for comp in parts[:-1]:
            nxt = os.open(comp, dir_flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = nxt
            st = os.fstat(dir_fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, my_uid):
                return None
            if (st.st_mode & 0o022) and not (st.st_mode & stat.S_ISVTX):
                return None
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        file_fd = os.open(parts[-1], file_flags, dir_fd=dir_fd)
        os.close(dir_fd)
        dir_fd = -1
        st = os.fstat(file_fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_uid != my_uid
            or st.st_size < 0
            or st.st_size > _MAX_MANIFEST_JSON_BYTES
        ):
            return None
        with os.fdopen(file_fd, "rb") as fh:
            file_fd = -1
            raw_bytes = fh.read(_MAX_MANIFEST_JSON_BYTES + 1)
        if len(raw_bytes) > _MAX_MANIFEST_JSON_BYTES:
            return None
        return raw_bytes
    except OSError:
        return None
    finally:
        if file_fd >= 0:
            try:
                os.close(file_fd)
            except OSError:
                pass
        if dir_fd >= 0:
            try:
                os.close(dir_fd)
            except OSError:
                pass


def _derive_pack_id_from_cfg(pack_cfg):
    if isinstance(pack_cfg, dict):
        if "pack_id" in pack_cfg:
            val = pack_cfg["pack_id"]
            if not isinstance(val, str) or not _is_valid_pack_id(val):
                return ""
            return val
        for key in ("product", "skill_name"):
            cand_raw = pack_cfg.get(key)
            if isinstance(cand_raw, str) and cand_raw.strip():
                cand = re.sub(r"[^a-z0-9]+", "-", cand_raw.lower()).strip("-")[:128].strip("-")
                if cand and _is_valid_pack_id(cand):
                    return cand
        return "opinionated-pack"
    return ""


def _extract_pack_cfg_identity(cfg):
    if not isinstance(cfg, dict):
        return None, "pack config is not a JSON object"
    sk = cfg.get("skill_name")
    cl = cfg.get("cli_name")
    if not isinstance(sk, str) or not _is_valid_slug(sk):
        return None, "pack config skill_name missing or invalid"
    if not isinstance(cl, str) or not _is_valid_slug(cl):
        return None, "pack config cli_name missing or invalid"
    if "pack_id" in cfg:
        raw_pid = cfg["pack_id"]
        if not isinstance(raw_pid, str) or not _is_valid_pack_id(raw_pid):
            return None, "pack config pack_id invalid"
        pid = raw_pid
    else:
        pid = _derive_pack_id_from_cfg(cfg)
        if not pid:
            return None, "pack config pack_id derivation failed"
    if "env_prefix" in cfg:
        ep = cfg["env_prefix"]
        if not isinstance(ep, str) or not _ENV_PREFIX_RE.fullmatch(ep):
            return None, "pack config env_prefix invalid"
    else:
        ep = _derive_env_prefix(cl)
    ur = ""
    if "upstream_repo" in cfg and cfg["upstream_repo"] is not None:
        raw_ur = cfg["upstream_repo"]
        if not isinstance(raw_ur, str):
            return None, "pack config upstream_repo invalid"
        trimmed_ur = raw_ur.strip()
        if trimmed_ur:
            if not REPO_RE.fullmatch(trimmed_ur):
                return None, "pack config upstream_repo invalid"
            ur = trimmed_ur
    return {"pack_id": pid, "skill_name": sk, "cli_name": cl, "env_prefix": ep, "upstream_repo": ur}, ""


def _read_pack_manifest_identity(pack_root):
    out = {
        "loaded": False,
        "has_pack_config": False,
        "manifest_invalid": False,
        "error": "",
        "pack_id": "",
        "skill_name": "",
        "cli_name": "",
        "env_prefix": "",
        "upstream_repo": "",
        "pack_dir": "",
    }
    if not pack_root or not _is_valid_fs_str(pack_root):
        out["manifest_invalid"] = True
        out["error"] = "invalid pack_root path"
        return out
    try:
        canon_root = Path(pack_root).resolve()
    except OSError:
        out["manifest_invalid"] = True
        out["error"] = "unresolvable pack_root"
        return out
    mf = canon_root / ".skillpack-manifest.json"
    try:
        if not mf.is_file() or mf.is_symlink() or not _is_safe_local_file(mf):
            out["manifest_invalid"] = True
            out["error"] = "pack manifest missing or unsafe"
            return out
        if mf.stat().st_size > _MAX_MANIFEST_JSON_BYTES:
            out["manifest_invalid"] = True
            out["error"] = "pack manifest exceeds maximum size"
            return out
        data = json.loads(mf.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            out["manifest_invalid"] = True
            out["error"] = "pack manifest root is not a JSON object"
            return out
        out["loaded"] = True

        # UI F76: Mirror core _validate_manifest_data().
        if "schema_version" in data:
            sv = data["schema_version"]
            if isinstance(sv, bool) or not isinstance(sv, (int, float)) or sv != 1:
                out["manifest_invalid"] = True
                out["error"] = "invalid pack manifest schema_version"
                return out
        if "routers" in data:
            routers = data["routers"]
            if not isinstance(routers, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in routers.items()
            ):
                out["manifest_invalid"] = True
                out["error"] = "invalid pack manifest routers"
                return out
        bc = None
        if "build_config" in data:
            bc = data["build_config"]
            if not isinstance(bc, dict):
                out["manifest_invalid"] = True
                out["error"] = "invalid pack manifest build_config"
                return out
            for opt_str_key in ("builder", "pack_path", "corpus", "categories", "pack_dir"):
                val = bc.get(opt_str_key)
                if val is not None and (not isinstance(val, str) or not val):
                    out["manifest_invalid"] = True
                    out["error"] = f"invalid pack manifest build_config.{opt_str_key}"
                    return out
            if bc.get("pack") is not None and not isinstance(bc.get("pack"), dict):
                out["manifest_invalid"] = True
                out["error"] = "invalid pack manifest build_config.pack"
                return out
            if "skills_dirs" in bc:
                sdirs = bc["skills_dirs"]
                if not isinstance(sdirs, list) or not all(isinstance(s, str) and s for s in sdirs):
                    out["manifest_invalid"] = True
                    out["error"] = "invalid pack manifest build_config.skills_dirs"
                    return out

        # UI F77 + F78: Validate pack_path verbatim even when inline pack exists, check agreement, and reject conflicting top-level fields.
        path_ident = None
        inline_ident = None
        if isinstance(bc, dict):
            if bc.get("pack_path") is not None:
                pp_raw = bc["pack_path"]
                raw_bytes = _read_safe_pack_json_bytes(pp_raw)
                if raw_bytes is None:
                    out["manifest_invalid"] = True
                    out["error"] = "unreadable or unsafe build_config.pack_path"
                    return out
                try:
                    pdata = json.loads(raw_bytes.decode("utf-8"))
                except (ValueError, UnicodeDecodeError, RecursionError):
                    out["manifest_invalid"] = True
                    out["error"] = "malformed JSON in build_config.pack_path"
                    return out
                path_ident, p_err = _extract_pack_cfg_identity(pdata)
                if path_ident is None:
                    out["manifest_invalid"] = True
                    out["error"] = p_err
                    return out
            if bc.get("pack") is not None:
                inline_ident, i_err = _extract_pack_cfg_identity(bc["pack"])
                if inline_ident is None:
                    out["manifest_invalid"] = True
                    out["error"] = i_err
                    return out
            if path_ident is not None and inline_ident is not None and path_ident != inline_ident:
                out["manifest_invalid"] = True
                out["error"] = "conflicting build_config.pack and build_config.pack_path identities"
                return out

        top_vals = {}
        for key in ("pack_id", "skill_name", "cli_name", "env_prefix"):
            if key in data:
                v = data[key]
                if not isinstance(v, str):
                    out["manifest_invalid"] = True
                    out["error"] = f"pack manifest {key} must be a string"
                    return out
                if key == "env_prefix":
                    if not _ENV_PREFIX_RE.fullmatch(v):
                        out["manifest_invalid"] = True
                        out["error"] = "pack manifest env_prefix invalid"
                        return out
                elif key == "pack_id":
                    if not _is_valid_pack_id(v):
                        out["manifest_invalid"] = True
                        out["error"] = "pack manifest pack_id invalid"
                        return out
                elif not _is_valid_slug(v):
                    out["manifest_invalid"] = True
                    out["error"] = f"pack manifest {key} invalid"
                    return out
                top_vals[key] = v

        cfg_ident = path_ident if path_ident is not None else inline_ident
        if isinstance(bc, dict) and isinstance(bc.get("pack_dir"), str):
            out["pack_dir"] = bc["pack_dir"]
        if cfg_ident is not None:
            for key, tv in top_vals.items():
                if tv != cfg_ident[key]:
                    out["manifest_invalid"] = True
                    out["error"] = f"conflicting top-level and build_config {key}"
                    return out
            out["has_pack_config"] = True
            out.update(cfg_ident)
        else:
            out["pack_id"] = top_vals.get("pack_id", "")
            out["skill_name"] = top_vals.get("skill_name", "")
            out["cli_name"] = top_vals.get("cli_name", "")
            out["env_prefix"] = top_vals.get("env_prefix", "")
            if not out["env_prefix"] and out["cli_name"]:
                out["env_prefix"] = _derive_env_prefix(out["cli_name"])
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        out["manifest_invalid"] = True
        if not out["error"]:
            out["error"] = "pack manifest unreadable or malformed JSON"
        return out
    return out


def _verify_registered_cli_path(
    cli_path, pack_root, upstream_db, meta_skill_name="", meta_cli_name="", meta_env_prefix="", meta_pack_id="",
    preloaded_up_meta=None, expected_pack_id="",
):
    if not isinstance(cli_path, str) or not cli_path:
        return True, pack_root or "", ""
    if not _is_valid_fs_str(cli_path):
        return False, "", "cli_path contains NUL byte"
    p = Path(cli_path)
    if not p.is_absolute():
        return False, "", "relative cli_path refused"
    if not p.is_file() or not os.access(p, os.X_OK):
        return False, "", "missing or non-executable cli_path"
    try:
        canon_cli = p.resolve()
    except OSError:
        return False, "", "unresolvable cli_path"
    if canon_cli.parent.name != "scripts":
        return False, "", "cli_path outside <pack_root>/<skill>/scripts/"
    canon_skill = canon_cli.parent.parent
    derived_root = _find_pack_root(canon_skill)
    if not derived_root:
        return False, "", "cli_path lacks verified pack_root"
    if not _is_valid_slug(canon_cli.name):
        return False, "", "invalid cli filename"
    if pack_root:
        if not _is_valid_pack_root(pack_root):
            return False, "", "invalid pack_root"
        try:
            if Path(pack_root).resolve() != Path(derived_root):
                return False, "", "cli_path does not match pack_root"
        except OSError:
            return False, "", "unresolvable pack_root"
    if meta_skill_name and canon_skill.name != meta_skill_name:
        return False, "", "cli_path skill folder mismatch"
    if meta_cli_name and canon_cli.name != meta_cli_name:
        return False, "", "cli_path filename does not match meta.cli_name"
    mf_id = _read_pack_manifest_identity(derived_root)
    if not mf_id.get("loaded") or mf_id.get("manifest_invalid"):
        return False, "", mf_id.get("error") or "pack manifest unreadable or invalid"
    if not mf_id["pack_id"] or not _is_valid_pack_id(mf_id["pack_id"]):
        return False, "", "pack manifest missing or invalid pack_id"
    if expected_pack_id and expected_pack_id != mf_id["pack_id"]:
        return False, "", f"registered pack_id '{expected_pack_id}' does not match manifest pack_id '{mf_id['pack_id']}'"
    if meta_pack_id and meta_pack_id != mf_id["pack_id"]:
        return False, "", "upstream.db pack_id does not match manifest pack_id"
    if mf_id["skill_name"] and canon_skill.name != mf_id["skill_name"]:
        return False, "", "cli_path skill folder does not match manifest skill_name"
    if mf_id["cli_name"] and canon_cli.name != mf_id["cli_name"]:
        return False, "", "cli_path filename does not match manifest cli_name"

    env_prefixes = []
    for candidate_prefix in (meta_env_prefix, mf_id["env_prefix"]):
        p = str(candidate_prefix or "")
        if p and _ENV_PREFIX_RE.fullmatch(p) and p not in env_prefixes:
            env_prefixes.append(p)

    def _matches_authorized_env_override(up_path_str):
        env_keys = ["OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB"] + [f"{ep}_UPSTREAM_DB" for ep in env_prefixes]
        for ek in env_keys:
            ev = os.environ.get(ek, "").strip()
            if ev and _same_file_or_path(up_path_str, ev):
                return True
        return False

    if preloaded_up_meta is not None and upstream_db:
        up_meta = preloaded_up_meta
        up_pid = up_meta.get("pack_id", "")
        up_skill = up_meta.get("skill_name", "")
        up_cli = up_meta.get("cli_name", "")
        if not up_pid or not _is_valid_pack_id(up_pid):
            return False, "", "upstream.db meta missing or invalid pack_id"
        if mf_id["pack_id"] and up_pid != mf_id["pack_id"]:
            return False, "", "upstream.db pack_id does not match manifest pack_id"
        if not up_skill or not up_cli or not _is_valid_slug(up_skill) or not _is_valid_slug(up_cli):
            return False, "", "upstream.db meta missing or invalid skill_name or cli_name"
        if canon_skill.name != up_skill:
            return False, "", "cli_path skill folder does not match upstream skill_name"
        if canon_cli.name != up_cli:
            return False, "", "cli_path filename does not match upstream cli_name"
        up_ep = up_meta.get("env_prefix", "")
        if up_ep and _ENV_PREFIX_RE.fullmatch(up_ep) and up_ep not in env_prefixes:
            env_prefixes.append(up_ep)
        try:
            canon_up = Path(upstream_db).resolve()
            expected_up = canon_skill / "data" / "upstream.db"
            if canon_up != expected_up and not _matches_authorized_env_override(upstream_db):
                return False, "", "cli_path does not own exact upstream.db"
        except (OSError, ValueError):
            return False, "", "unresolvable upstream_db"
    elif upstream_db and _is_valid_fs_str(upstream_db) and Path(upstream_db).exists():
        up_meta, up_meta_ok, _ = read_upstream_meta_and_validate(upstream_db)
        if not up_meta_ok or up_meta is None:
            return False, "", "upstream.db meta unreadable for CLI verification"
        up_pid = up_meta.get("pack_id", "")
        up_skill = up_meta.get("skill_name", "")
        up_cli = up_meta.get("cli_name", "")
        if not up_pid or not _is_valid_pack_id(up_pid):
            return False, "", "upstream.db meta missing or invalid pack_id"
        if mf_id["pack_id"] and up_pid != mf_id["pack_id"]:
            return False, "", "upstream.db pack_id does not match manifest pack_id"
        if not up_skill or not up_cli or not _is_valid_slug(up_skill) or not _is_valid_slug(up_cli):
            return False, "", "upstream.db meta missing or invalid skill_name or cli_name"
        if canon_skill.name != up_skill:
            return False, "", "cli_path skill folder does not match upstream skill_name"
        if canon_cli.name != up_cli:
            return False, "", "cli_path filename does not match upstream cli_name"
        up_ep = up_meta.get("env_prefix", "")
        if up_ep and _ENV_PREFIX_RE.fullmatch(up_ep) and up_ep not in env_prefixes:
            env_prefixes.append(up_ep)
        try:
            canon_up = Path(upstream_db).resolve()
            expected_up = canon_skill / "data" / "upstream.db"
            if canon_up != expected_up and not _matches_authorized_env_override(upstream_db):
                return False, "", "cli_path does not own exact upstream.db"
        except (OSError, ValueError):
            return False, "", "unresolvable upstream_db"
    else:
        resolved_skill = meta_skill_name or mf_id["skill_name"]
        resolved_cli = meta_cli_name or mf_id["cli_name"]
        if not resolved_skill or not resolved_cli:
            return False, "", "cannot verify executable identity when upstream.db is absent and manifest lacks skill_name/cli_name"
        if upstream_db and _is_valid_fs_str(upstream_db):
            try:
                expected_up = canon_skill / "data" / "upstream.db"
                if os.path.normpath(os.path.abspath(upstream_db)) != str(expected_up) and not _matches_authorized_env_override(upstream_db):
                    return False, "", "cli_path does not own expected upstream.db"
            except (OSError, ValueError):
                return False, "", "unresolvable upstream_db"
    return True, derived_root, ""


def _dir_or_ancestor_has_git_marker(start_dir):
    try:
        p = Path(start_dir).resolve()
    except (OSError, ValueError):
        return False
    if not p.is_dir():
        return False
    for cand in (p, *p.parents):
        if os.path.lexists(cand / ".git"):
            return True
        if cand == cand.parent:
            break
    return False


def _resolve_discovered_repo_dir(skill_dir, rendered_root=""):
    try:
        canon_skill = skill_dir.resolve()
    except OSError:
        return "", "unresolvable skill directory"
    if rendered_root:
        try:
            canon_root = str(Path(rendered_root).resolve())
        except OSError:
            return "", "unresolvable pack root"
    else:
        canon_root = _find_pack_root(canon_skill)
    if canon_root:
        mf_id = _read_pack_manifest_identity(str(canon_root))
        if not mf_id.get("loaded") or mf_id.get("manifest_invalid"):
            return "", mf_id.get("error") or "invalid pack manifest"
        pack_dir = mf_id.get("pack_dir", "")
        if pack_dir:
            top, timed_out = _detect_git_top_dir(pack_dir)
            if timed_out:
                return "", "git repository verification timed out"
            if not top and (not os.path.isdir(pack_dir) or _dir_or_ancestor_has_git_marker(pack_dir)):
                return "", "declared build_config.pack_dir is a broken or missing git checkout"
            return top, ""
        top, timed_out = _detect_git_top_dir(str(canon_root))
        if timed_out:
            return "", "git repository verification timed out"
        if not top and _dir_or_ancestor_has_git_marker(canon_root):
            return "", "broken git checkout at pack root"
        return top, ""
    top, timed_out = _detect_git_top_dir(str(canon_skill))
    if timed_out:
        return "", "git repository verification timed out"
    if not top and _dir_or_ancestor_has_git_marker(canon_skill):
        return "", "broken git checkout at pack root"
    return top, ""


def _find_repo_dir(skill_dir):
    return _resolve_discovered_repo_dir(skill_dir)[0]


def _collect_discoverable_upstreams():
    found = []
    for env_key in ("OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB"):
        val = os.environ.get(env_key, "").strip()
        if val:
            found.append(val)
    skills_root = Path.home() / ".agents" / "skills"
    try:
        if skills_root.is_dir():
            for up_file in sorted(skills_root.glob("*/data/upstream.db")):
                found.append(str(up_file))
    except OSError:
        pass
    return found


def _collect_discoverable_rendered_roots():
    roots = {}
    for cand_path in _collect_discoverable_upstreams():
        try:
            p = Path(cand_path)
            if not p.is_file():
                continue
            canon = str(p.resolve())
            if canon not in roots or not roots[canon]:
                found_root = _find_rendered_pack_root_from_upstream(cand_path)
                if found_root:
                    roots[canon] = found_root
        except OSError:
            continue
    return roots


def load_registered_packs(warnings_out=None):
    reg = registry_db_path()
    packs = []
    str_fields = (
        "id", "name", "upstream_db", "local_db", "cli_path",
        "pack_root", "repo_dir", "upstream_repo", "expected_routers",
    )
    if reg.exists():
        if not reg.is_file() or reg.is_symlink():
            return [], f"registry.db invalid file: {sanitize_text(reg, 80)}"
        try:
            conn = sqlite3.connect(sqlite_ro_uri(reg), uri=True, timeout=SQLITE_TIMEOUT)
            conn.row_factory = sqlite3.Row
            try:
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(packs)").fetchall()
                    if len(row) > 1
                }
                if "pack_root" in cols:
                    rows = conn.execute(
                        "SELECT id, name, upstream_db, local_db, cli_path, pack_root, repo_dir, upstream_repo, expected_routers "
                        "FROM packs ORDER BY name ASC, id ASC"
                    ).fetchall()
                    for r in rows:
                        d = dict(r)
                        packs.append(d)
                else:
                    rows = conn.execute(
                        "SELECT id, name, upstream_db, local_db, cli_path, repo_dir, upstream_repo, expected_routers "
                        "FROM packs ORDER BY name ASC, id ASC"
                    ).fetchall()
                    for r in rows:
                        d = dict(r)
                        d["pack_root"] = ""
                        packs.append(d)
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            return [], f"registry.db unreadable: {sanitize_text(exc, 80)}"
        if packs:
            rendered_root_by_canon = _collect_discoverable_rendered_roots()
            for d in packs:
                bad = [f for f in str_fields if not _is_valid_fs_str(d.get(f))]
                if bad:
                    d["_row_error"] = f"malformed or NUL-containing registry field: {', '.join(bad)}"
                    continue
                if not _is_valid_pack_id(d["id"]):
                    d["_row_error"] = f"invalid or oversized pack id refused (len={len(d['id'])})"
                    continue
                for path_f in ("upstream_db", "local_db"):
                    if not d[path_f] or not Path(d[path_f]).is_absolute():
                        d["_row_error"] = f"relative or empty {path_f} refused"
                        break
                if "_row_error" in d:
                    continue
                for opt_f in ("cli_path", "pack_root", "repo_dir"):
                    if d[opt_f] and not Path(d[opt_f]).is_absolute():
                        d["_row_error"] = f"relative {opt_f} refused"
                        break
                if "_row_error" not in d and not d["pack_root"] and d["cli_path"]:
                    try:
                        ok_cli, rec_root, _ = _verify_registered_cli_path(
                            d["cli_path"], "", d["upstream_db"], expected_pack_id=d["id"]
                        )
                    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
                        ok_cli, rec_root = False, ""
                    if ok_cli and rec_root:
                        d["pack_root"] = rec_root
                if "_row_error" not in d and not d["pack_root"] and d["upstream_db"]:
                    recovered = _find_rendered_pack_root_from_upstream(d["upstream_db"])
                    if not recovered:
                        try:
                            up_p = Path(d["upstream_db"])
                            if up_p.is_file():
                                recovered = rendered_root_by_canon.get(str(up_p.resolve()), "")
                        except OSError:
                            recovered = ""
                    d["pack_root"] = recovered
            return packs, ""

    # Generic auto-discovery from env vars and installed skills when registry is absent or empty.
    candidates = []
    op_up = os.environ.get("OPINIONATED_UPSTREAM_DB", "").strip()
    if op_up:
        candidates.append((op_up, os.environ.get("OPINIONATED_LOCAL_DIR", "").strip()))
    td_up = os.environ.get("TDOS_UPSTREAM_DB", "").strip()
    if td_up:
        candidates.append((td_up, os.environ.get("TDOS_LOCAL_DIR", "").strip()))

    skills_root = Path.home() / ".agents" / "skills"
    try:
        if skills_root.is_dir():
            for up_file in sorted(skills_root.glob("*/data/upstream.db")):
                candidates.append((str(up_file), ""))
    except OSError as exc:
        if warnings_out is not None:
            warnings_out.append(f"skills scan failed: {sanitize_text(exc, 80)}")

    # F82: Collect rendered pack identity from every alias before canonical deduplication.
    rendered_root_by_canon = {}
    for cand_path, _env_local_dir in candidates:
        try:
            p = Path(cand_path)
            if not p.is_file():
                continue
            canon = str(p.resolve())
            if canon not in rendered_root_by_canon or not rendered_root_by_canon[canon]:
                found_root = _find_rendered_pack_root_from_upstream(cand_path)
                if found_root:
                    rendered_root_by_canon[canon] = found_root
        except OSError:
            continue

    discoverable_upstreams = _collect_discoverable_upstreams()
    seen_paths = set()
    seen_ids = set()
    for cand_path, env_local_dir in candidates:
        try:
            p = Path(cand_path)
            if not p.is_file():
                if warnings_out is not None and p.exists():
                    warnings_out.append(f"rejected candidate (not regular file): {sanitize_text(cand_path, 80)}")
                continue
            canon = str(p.resolve())
            if canon in seen_paths:
                continue
            if not quick_check(canon):
                if warnings_out is not None:
                    warnings_out.append(f"rejected candidate (quick_check failed): {sanitize_text(cand_path, 80)}")
                continue
            cand_pack_root = rendered_root_by_canon.get(canon) or _find_rendered_pack_root_from_upstream(cand_path)
            meta, meta_ok, meta_err = read_upstream_meta_and_validate(
                canon, require_full_schema=bool(cand_pack_root)
            )
            if not meta_ok or meta is None:
                if warnings_out is not None:
                    warnings_out.append(f"rejected candidate ({meta_err or 'invalid meta'}): {sanitize_text(cand_path, 80)}")
                continue

            skill_dir = Path(canon).parent.parent
            cand_cli_path = _find_cli_path(skill_dir, meta.get("cli_name", ""))
            if not cand_pack_root and cand_cli_path:
                meta, meta_ok, meta_err = read_upstream_meta_and_validate(canon, require_full_schema=True)
                if not meta_ok or meta is None:
                    if warnings_out is not None:
                        warnings_out.append(f"rejected candidate ({meta_err or 'invalid meta'}): {sanitize_text(cand_path, 80)}")
                    continue
            dir_skill_name = skill_dir.name
            meta_pack_id = meta.get("pack_id", "")
            if meta_pack_id:
                if not _is_valid_pack_id(meta_pack_id):
                    if warnings_out is not None:
                        warnings_out.append(f"rejected candidate (invalid pack_id): {sanitize_text(cand_path, 80)}")
                    continue
                pack_id = meta_pack_id
            else:
                pack_id = _slugify(meta.get("skill_name") or dir_skill_name)[:128].rstrip("-")
                if not _is_valid_pack_id(pack_id):
                    if warnings_out is not None:
                        warnings_out.append(f"rejected candidate (invalid derived pack_id): {sanitize_text(cand_path, 80)}")
                    continue
            # F97 + F117 + F160: Validate checkout rules from rendered pack root before reserving pack_id/seen_paths.
            cand_repo_dir, repo_reject = _resolve_discovered_repo_dir(skill_dir, rendered_root=cand_pack_root)
            if repo_reject:
                if warnings_out is not None:
                    warnings_out.append(f"rejected candidate ({repo_reject}): {sanitize_text(cand_path, 80)}")
                continue

            if pack_id in seen_ids:
                if warnings_out is not None:
                    warnings_out.append(f"rejected duplicate pack_id '{pack_id}': {sanitize_text(cand_path, 80)}")
                continue

            meta_local_dir = meta.get("local_dir_name", "").strip()
            if meta_local_dir:
                if not _is_valid_slug(meta_local_dir):
                    if warnings_out is not None:
                        warnings_out.append(f"rejected candidate (invalid local_dir_name): {sanitize_text(cand_path, 80)}")
                    continue
                local_dir_name = meta_local_dir
            else:
                skill_slug = meta.get("skill_name", "")
                local_dir_name = skill_slug if _is_valid_slug(skill_slug) else pack_id

            if env_local_dir:
                local_db = str(Path(env_local_dir) / "local.db")
            else:
                local_db = str(xdg_data_dir() / local_dir_name / "local.db")

            cross_pack_alias = any(
                _same_db_family(canon, prev["upstream_db"], a_is_local=False, b_is_local=False, a_role="upstream", b_role="upstream")
                or _same_db_family(canon, prev["local_db"], a_is_local=False, b_is_local=True, a_role="upstream", b_role="local")
                or _same_db_family(local_db, prev["local_db"], a_is_local=True, b_is_local=True, a_role="local", b_role="local")
                or _same_db_family(local_db, prev["upstream_db"], a_is_local=True, b_is_local=False, a_role="local", b_role="upstream")
                for prev in packs
            )
            discoverable_up_alias = any(
                _same_db_family(local_db, d_up, a_is_local=True, b_is_local=False, a_role="local", b_role="upstream")
                for d_up in discoverable_upstreams
                if isinstance(d_up, str) and d_up
            )
            if (
                cross_pack_alias
                or discoverable_up_alias
                or _same_db_family(canon, local_db, a_role="upstream", b_role="local")
                or _same_db_family(canon, reg, a_role="upstream", b_role="registry")
                or _same_db_family(local_db, reg, a_role="local", b_role="registry")
            ):
                if warnings_out is not None:
                    warnings_out.append(f"rejected candidate (aliased DB path): {sanitize_text(cand_path, 80)}")
                continue

            # F97: Validate full local_db path, parent dir ancestry, ownership, and SQLite sidecars before reserving pack_id/path.
            loc_p = Path(local_db)
            if loc_p.name != "local.db" or not _is_safe_local_db_and_sidecars(loc_p):
                if warnings_out is not None:
                    warnings_out.append(f"rejected candidate (unsafe local_db): {sanitize_text(cand_path, 80)}")
                continue

            seen_paths.add(canon)
            seen_ids.add(pack_id)
            pack_name = (meta.get("pack_name") or pack_id).strip() or pack_id
            upstream_repo = meta.get("upstream_repo", "").strip()
            expected_routers = ",".join(parse_expected_routers_json(meta.get("expected_routers_json", "")))

            packs.append({
                "id": pack_id,
                "name": pack_name,
                "upstream_db": canon,
                "local_db": local_db,
                "cli_path": cand_cli_path,
                "pack_root": cand_pack_root,
                "repo_dir": cand_repo_dir,
                "upstream_repo": upstream_repo,
                "expected_routers": expected_routers,
            })
        except Exception as exc:
            if warnings_out is not None:
                warnings_out.append(f"rejected candidate ({sanitize_text(exc, 60)}): {sanitize_text(cand_path, 60)}")
            continue

    packs.sort(key=lambda item: (item["name"].lower(), item["id"]))
    return packs, ""


def _degraded_pack(pid, pname, error_msg, launchable=False):
    return {
        "id": pid,
        "name": pname,
        "launchable": bool(launchable),
        "health": "degraded",
        "upstreamOk": False,
        "upstreamSha": "",
        "corpusSha256": "",
        "corpusCount": 0,
        "skillCount": 0,
        "localActive": 0,
        "localOverrides": 0,
        "routersInstalled": 0,
        "routersExpected": 0,
        "updateState": "error",
        "localUpdateState": "unchecked",
        "remoteUpdateState": "unchecked",
        "builtCommit": "",
        "remoteCommit": "",
        "updateError": sanitize_text(error_msg, 100),
    }


def inspect_pack(pack, check_upstream=False, all_packs=None, discovered_upstreams=None):
    raw_id = pack.get("id")
    if isinstance(raw_id, str) and _is_valid_pack_id(raw_id):
        pid = raw_id
        id_valid = True
    elif isinstance(raw_id, str) and raw_id:
        suffix = hashlib.sha256(raw_id.encode("utf-8", errors="replace")).hexdigest()[:12]
        base = re.sub(r"[^a-z0-9-]+", "-", raw_id.lower()).strip("-")[:80] or "invalid"
        pid = f"invalid:{base}-{suffix}"
        id_valid = False
    else:
        pid = "invalid:unknown"
        id_valid = False
    raw_name = pack.get("name")
    pname = sanitize_text(raw_name if isinstance(raw_name, str) else pid, 120) or pid
    if pack.get("_row_error"):
        return _degraded_pack(pid, pname, pack["_row_error"], launchable=False)
    if not id_valid:
        return _degraded_pack(pid, pname, "invalid or oversized pack id refused", launchable=False)
    try:
        return _inspect_pack_inner(
            pack, pid, pname,
            check_upstream=check_upstream,
            all_packs=all_packs,
            discovered_upstreams=discovered_upstreams,
        )
    except Exception as exc:
        return _degraded_pack(pid, pname, str(exc), launchable=False)


def _inspect_pack_inner(pack, pid, pname, check_upstream=False, all_packs=None, discovered_upstreams=None):
    up_raw = pack.get("upstream_db") or ""
    loc_raw = pack.get("local_db") or ""
    if not _is_valid_fs_str(up_raw) or not _is_valid_fs_str(loc_raw):
        return _degraded_pack(pid, pname, "invalid database path string")
    up_path = Path(up_raw)
    loc_path = Path(loc_raw)
    reg_path = registry_db_path()

    aliased = (
        _same_db_family(up_raw, loc_raw, a_is_local=False, b_is_local=True, a_role="upstream", b_role="local")
        or _same_db_family(up_raw, reg_path, a_is_local=False, b_is_local=False, a_role="upstream", b_role="registry")
        or _same_db_family(loc_raw, reg_path, a_is_local=True, b_is_local=False, a_role="local", b_role="registry")
    )
    if not aliased and discovered_upstreams:
        for d_up in discovered_upstreams:
            if isinstance(d_up, str) and _same_db_family(loc_raw, d_up, a_is_local=True, b_is_local=False, a_role="local", b_role="upstream"):
                aliased = True
                break
    if not aliased and all_packs:
        for other in all_packs:
            if other is pack or other.get("_row_error") or other.get("id") == pack.get("id"):
                continue
            o_up = other.get("upstream_db")
            o_loc = other.get("local_db")
            if not isinstance(o_up, str) or not isinstance(o_loc, str):
                continue
            if (
                _same_db_family(loc_raw, o_loc, a_is_local=True, b_is_local=True, a_role="local", b_role="local")
                or _same_db_family(loc_raw, o_up, a_is_local=True, b_is_local=False, a_role="local", b_role="upstream")
                or _same_db_family(up_raw, o_loc, a_is_local=False, b_is_local=True, a_role="upstream", b_role="local")
                or _same_db_family(up_raw, o_up, a_is_local=False, b_is_local=False, a_role="upstream", b_role="upstream")
            ):
                aliased = True
                break

    # F98: Read quick_check, SHA-256, schema/meta, and CLI verification from one consistent upstream.db stat generation.
    reg_cli = pack.get("cli_path") or ""
    init_pack_root = pack.get("pack_root") or ""
    if not init_pack_root and up_raw:
        init_pack_root = _find_rendered_pack_root_from_upstream(up_raw)
        if not init_pack_root:
            try:
                if up_path.is_file():
                    init_pack_root = _collect_discoverable_rendered_roots().get(str(up_path.resolve()), "")
            except OSError:
                init_pack_root = ""

    up_exists = False
    up_quick = False
    up_sha = ""
    meta = None
    up_schema_ok = False
    up_schema_err = ""
    cli_ok = True
    cli_err = ""
    if up_raw:
        consistent = False
        for _attempt in range(3):
            try:
                pre_exists = up_path.is_file()
                if not pre_exists:
                    up_exists = up_path.exists() or up_path.is_symlink()
                    up_quick = False
                    up_sha = ""
                    meta = {}
                    up_schema_ok = False
                    cli_ok, _, cli_err = _verify_registered_cli_path(
                        reg_cli, init_pack_root, up_raw, expected_pack_id=pid
                    )
                    consistent = True
                    break
                st_pre = os.stat(up_path)
                cand_quick = quick_check(up_path)
                cand_sha = file_sha256_prefix(up_path)
                cand_meta = None
                cand_schema_ok = False
                cand_schema_err = ""
                if cand_quick:
                    cand_meta, cand_schema_ok, cand_schema_err = read_upstream_meta_and_validate(
                        up_path, require_full_schema=bool(init_pack_root or reg_cli)
                    )
                c_meta_dict = cand_meta or {}
                cand_cli_ok, _, cand_cli_err = _verify_registered_cli_path(
                    reg_cli, init_pack_root, up_raw,
                    c_meta_dict.get("skill_name", ""), c_meta_dict.get("cli_name", ""),
                    c_meta_dict.get("env_prefix", ""), c_meta_dict.get("pack_id", ""),
                    preloaded_up_meta=c_meta_dict if cand_schema_ok else None,
                    expected_pack_id=pid,
                )
                st_post = os.stat(up_path)
                if (st_pre.st_dev, st_pre.st_ino, st_pre.st_size, st_pre.st_mtime_ns) == (
                    st_post.st_dev, st_post.st_ino, st_post.st_size, st_post.st_mtime_ns
                ):
                    up_exists = True
                    up_quick = cand_quick
                    up_sha = cand_sha
                    meta = cand_meta
                    up_schema_ok = cand_schema_ok
                    up_schema_err = cand_schema_err
                    cli_ok = cand_cli_ok
                    cli_err = cand_cli_err
                    consistent = True
                    break
            except OSError:
                continue
        if not consistent:
            up_exists = up_path.exists() or up_path.is_symlink()
            up_quick = False
            up_sha = ""
            meta = {}
            up_schema_ok = False
            up_schema_err = "upstream.db changed during status check"
            cli_ok = False
            cli_err = up_schema_err
    else:
        cli_ok, _, cli_err = _verify_registered_cli_path(
            reg_cli, init_pack_root, up_raw, expected_pack_id=pid
        )
    up_ok = up_quick and up_schema_ok
    meta = meta or {}

    loc_exists = bool(loc_raw) and (loc_path.exists() or loc_path.is_symlink())
    loc_safe = _is_safe_local_db_and_sidecars(loc_path) if loc_raw else True
    loc_name_ok = (not loc_raw) or (loc_path.name == "local.db")
    loc_ok = loc_safe and loc_name_ok and (not aliased)
    local_active = 0
    local_overrides = 0
    local_err = ""
    if loc_exists and loc_ok:
        try:
            conn = sqlite3.connect(sqlite_ro_uri(loc_path), uri=True, timeout=SQLITE_TIMEOUT, isolation_level=None)
            in_tx = False
            try:
                conn.execute("BEGIN DEFERRED")
                in_tx = True
                qc_rows = conn.execute("PRAGMA quick_check").fetchall()
                if [tuple(r) for r in qc_rows] != [("ok",)]:
                    loc_ok = False
                    local_err = "local.db integrity quick_check failed"
                else:
                    ent_cols = {r[1] for r in conn.execute("PRAGMA table_info(local_entries)").fetchall() if len(r) > 1}
                    bad_row = conn.execute(
                        "SELECT 1 FROM local_entries WHERE "
                        "typeof(id) != 'text' OR typeof(kind) != 'text' OR typeof(title) != 'text' "
                        "OR typeof(body) != 'text' OR typeof(created_at) != 'text' OR typeof(updated_at) != 'text' "
                        "OR (summary IS NOT NULL AND typeof(summary) != 'text') "
                        "OR (tags IS NOT NULL AND typeof(tags) != 'text') "
                        "OR (supersedes IS NOT NULL AND typeof(supersedes) != 'text') "
                        "OR typeof(active) != 'integer' OR active NOT IN (0, 1) "
                        "OR kind NOT IN ('override', 'device', 'env', 'logbook') LIMIT 1"
                    ).fetchone()
                    if bad_row is None and "source_slug" in ent_cols:
                        bad_row = conn.execute(
                            "SELECT 1 FROM local_entries WHERE typeof(source_slug) != 'text' LIMIT 1"
                        ).fetchone()
                    if bad_row is None and "relation" in ent_cols:
                        bad_row = conn.execute(
                            "SELECT 1 FROM local_entries WHERE typeof(relation) != 'text' LIMIT 1"
                        ).fetchone()
                    has_meta_tbl = (
                        conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_meta' LIMIT 1"
                        ).fetchone() is not None
                    )
                    if bad_row is None and has_meta_tbl:
                        bad_row = conn.execute(
                            "SELECT 1 FROM local_meta WHERE typeof(key) != 'text' OR typeof(value) != 'text' LIMIT 1"
                        ).fetchone()
                    if bad_row is None:
                        text_cols = ["id", "kind", "title", "summary", "body", "tags", "supersedes", "created_at", "updated_at"]
                        if "source_slug" in ent_cols:
                            text_cols.append("source_slug")
                        if "relation" in ent_cols:
                            text_cols.append("relation")
                        for _ in conn.execute(f"SELECT {', '.join(text_cols)} FROM local_entries"):
                            pass
                        if has_meta_tbl:
                            for _ in conn.execute("SELECT key, value FROM local_meta"):
                                pass
                    meta_invalid = False
                    if bad_row is None and has_meta_tbl:
                        meta_rows = dict(conn.execute("SELECT key, value FROM local_meta").fetchall())
                        sv = meta_rows.get("schema_version")
                        sm = meta_rows.get("storage_mode")
                        if sv is not None and sv not in ("1", "2"):
                            meta_invalid = True
                            local_err = f"unsupported local.db schema_version: {sanitize_text(sv, 40)}"
                        elif sm is not None and sm not in ("sqlite", "jsonl-cache"):
                            meta_invalid = True
                            local_err = f"unsupported local.db storage_mode: {sanitize_text(sm, 40)}"
                    if bad_row is not None:
                        loc_ok = False
                        local_err = "local.db contains invalid storage types, kind, or active value"
                    elif meta_invalid:
                        loc_ok = False
                    else:
                        placeholders = ",".join("?" for _ in LOCAL_KINDS)
                        local_active = conn.execute(
                            f"SELECT count(*) FROM local_entries WHERE active = 1 AND kind IN ({placeholders})",
                            LOCAL_KINDS,
                        ).fetchone()[0]
                        local_overrides = conn.execute(
                            "SELECT count(*) FROM local_entries WHERE active = 1 AND kind = 'override'"
                        ).fetchone()[0]
                        # UI F87 + F109: Verify local_fts canonical FTS5 DDL, columns, MATCH probe, and bidirectional EXCEPT parity.
                        fts_row = conn.execute(
                            "SELECT type, sql FROM sqlite_master WHERE name='local_fts' LIMIT 1"
                        ).fetchone()
                        if not fts_row or fts_row[0] != "table":
                            loc_ok = False
                            local_err = "local_fts table is missing from local.db"
                        elif _norm_sql(fts_row[1] or "") != _norm_sql(_LOCAL_FTS_SQL):
                            loc_ok = False
                            local_err = "local_fts schema does not match canonical FTS5 definition"
                        else:
                            fts_cols = {
                                r[1]
                                for r in conn.execute("PRAGMA table_info(local_fts)").fetchall()
                                if len(r) > 1
                            }
                            req_fts_cols = {"title", "summary", "supersedes", "tags", "body", "entry_id"}
                            if fts_cols != req_fts_cols:
                                loc_ok = False
                                local_err = "local_fts columns do not match canonical FTS5 schema"
                            else:
                                conn.execute("SELECT entry_id FROM local_fts WHERE local_fts MATCH 'probe' LIMIT 0")
                                fts_count = conn.execute("SELECT count(*) FROM local_fts").fetchone()[0]
                                all_active = conn.execute("SELECT count(*) FROM local_entries WHERE active = 1").fetchone()[0]
                                fts_desynced = (fts_count != all_active)
                                if not fts_desynced:
                                    fts_desynced = (
                                        conn.execute(
                                            "SELECT 1 FROM local_entries e "
                                            "LEFT JOIN local_fts f ON f.rowid = e.rowid AND f.entry_id = e.id "
                                            "WHERE e.active = 1 AND f.rowid IS NULL LIMIT 1"
                                        ).fetchone() is not None
                                    )
                                if not fts_desynced:
                                    fts_desynced = (
                                        conn.execute(
                                            "SELECT rowid, id, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body "
                                            "FROM local_entries WHERE active = 1 "
                                            "EXCEPT "
                                            "SELECT rowid, entry_id, COALESCE(title, ''), COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), COALESCE(body, '') "
                                            "FROM local_fts LIMIT 1"
                                        ).fetchone() is not None
                                    )
                                if not fts_desynced:
                                    fts_desynced = (
                                        conn.execute(
                                            "SELECT rowid, entry_id, COALESCE(title, ''), COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), COALESCE(body, '') "
                                            "FROM local_fts "
                                            "EXCEPT "
                                            "SELECT rowid, id, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body "
                                            "FROM local_entries WHERE active = 1 LIMIT 1"
                                        ).fetchone() is not None
                                    )
                                if fts_desynced:
                                    loc_ok = False
                                    local_err = "local_fts index is out of sync with local_entries"
            finally:
                if in_tx:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            loc_ok = False
            local_err = sanitize_text(exc, 80)
        if not loc_ok:
            local_active = 0
            local_overrides = 0

    expected = [r.strip() for r in str(pack.get("expected_routers") or "").split(",") if _is_valid_slug(r.strip())]
    if not expected and meta.get("expected_routers_json"):
        expected = parse_expected_routers_json(meta.get("expected_routers_json", ""))
    skills_dir = Path.home() / ".agents" / "skills"
    pack_root = init_pack_root
    rendered_pack_root = _is_rendered_pack_root(pack_root)
    verified_pack_root = _is_valid_pack_root(pack_root)
    canon_root = None
    if rendered_pack_root or verified_pack_root:
        try:
            canon_root = Path(pack_root).resolve()
        except OSError:
            canon_root = None
    main_skill = meta.get("skill_name", "")
    cli_name = meta.get("cli_name", "")
    meta_pack_id = meta.get("pack_id", "")
    pack_id_ok = (not meta_pack_id) or (meta_pack_id == pid)
    manifest_match_ok = not bool(pack_root)
    manifest_err = ""
    mf_id = {}
    if rendered_pack_root and canon_root is not None:
        mf_id = _read_pack_manifest_identity(str(canon_root))
        if not mf_id.get("loaded") or mf_id.get("manifest_invalid"):
            manifest_match_ok = False
            manifest_err = mf_id.get("error") or "pack manifest unreadable or invalid"
        else:
            manifest_match_ok = True
            # UI F82: Any pack with .skillpack-manifest.json is a rendered pack and requires non-empty valid identity in meta.
            if not meta_pack_id or not _is_valid_pack_id(meta_pack_id) or meta_pack_id != pid:
                manifest_match_ok = False
                manifest_err = f"upstream.db meta pack_id '{meta_pack_id}' missing, invalid, or mismatched with '{pid}'"
            elif not main_skill or not _is_valid_slug(main_skill) or not (canon_root / main_skill).is_dir() or (canon_root / main_skill).is_symlink():
                manifest_match_ok = False
                manifest_err = f"upstream.db meta skill_name '{main_skill}' missing or missing directory under pack_root"
            elif not cli_name or not _is_valid_slug(cli_name):
                manifest_match_ok = False
                manifest_err = f"upstream.db meta cli_name '{cli_name}' missing or invalid"
            elif not mf_id["pack_id"] or not _is_valid_pack_id(mf_id["pack_id"]):
                manifest_match_ok = False
                manifest_err = "pack manifest missing or invalid pack_id"
            elif meta_pack_id != mf_id["pack_id"] or pid != mf_id["pack_id"]:
                manifest_match_ok = False
                manifest_err = f"upstream.db pack_id '{meta_pack_id}' does not match manifest pack_id '{mf_id['pack_id']}'"
            elif mf_id["skill_name"] and main_skill != mf_id["skill_name"]:
                manifest_match_ok = False
                manifest_err = f"upstream.db skill_name '{main_skill}' does not match manifest skill_name '{mf_id['skill_name']}'"
            elif mf_id["cli_name"] and cli_name != mf_id["cli_name"]:
                manifest_match_ok = False
                manifest_err = f"upstream.db cli_name '{cli_name}' does not match manifest cli_name '{mf_id['cli_name']}'"
            elif up_exists:
                try:
                    canon_up = up_path.resolve()
                    if canon_up.is_relative_to(canon_root) and canon_up != canon_root / main_skill / "data" / "upstream.db":
                        manifest_match_ok = False
                        manifest_err = "upstream.db skill folder under pack_root does not match upstream.db meta.skill_name"
                except (OSError, ValueError):
                    manifest_match_ok = False
                    manifest_err = "unresolvable upstream.db path"
    elif pack_root:
        manifest_err = "invalid pack_root"

    routers_installed = 0
    for r in expected:
        router_file = skills_dir / r / "SKILL.md"
        if not verified_pack_root or canon_root is None or not router_file.exists():
            continue
        try:
            canon_target = router_file.resolve()
            ok_target = (
                canon_target == canon_root / "routers" / r / "SKILL.md"
                or (bool(main_skill) and r == main_skill and canon_target == canon_root / main_skill / "SKILL.md")
            )
            if ok_target:
                routers_installed += 1
        except OSError:
            continue

    cli_link_ok = True
    if cli_name and _is_valid_slug(cli_name):
        home_bin = Path.home() / ".local" / "bin" / cli_name
        if not verified_pack_root or canon_root is None or not home_bin.exists():
            cli_link_ok = False
        else:
            try:
                canon_bin = home_bin.resolve()
                if main_skill:
                    cli_link_ok = (canon_bin == canon_root / main_skill / "scripts" / cli_name)
                elif reg_cli:
                    cli_link_ok = (canon_bin == Path(reg_cli).resolve())
                else:
                    cli_link_ok = canon_bin.is_relative_to(canon_root) and canon_bin.name == cli_name and canon_bin.parent.name == "scripts"
            except OSError:
                cli_link_ok = False

    raw_built = sanitize_text(meta.get("git_commit", ""), 40).strip().lower()
    built_commit = raw_built if GIT_COMMIT_META_RE.fullmatch(raw_built) else ""
    reg_repo_dir = (pack.get("repo_dir") or "").strip()
    resolved_repo_dir = ""
    repo_dir_match_ok = True
    repo_dir_err = ""
    if pack_root or reg_cli:
        if not rendered_pack_root or canon_root is None or not mf_id.get("loaded") or mf_id.get("manifest_invalid"):
            if reg_repo_dir or rendered_pack_root:
                repo_dir_match_ok = False
                repo_dir_err = manifest_err or mf_id.get("error") or "pack manifest is missing or invalid"
        else:
            resolved_repo_dir, repo_timed_out, repo_unresolved = _detect_source_repo_dir_for_pack(canon_root, mf_id)
            if repo_timed_out:
                repo_dir_match_ok = False
                repo_dir_err = "git repository verification timed out"
            elif repo_unresolved:
                repo_dir_match_ok = False
                repo_dir_err = "pack checkout verification failed (broken or non-git source directory)"
            elif reg_repo_dir:
                try:
                    reg_real = os.path.realpath(reg_repo_dir) if os.path.isdir(reg_repo_dir) else ""
                    res_real = os.path.realpath(resolved_repo_dir) if resolved_repo_dir else ""
                except OSError:
                    reg_real = ""
                    res_real = ""
                if not res_real or not reg_real or reg_real != res_real:
                    repo_dir_match_ok = False
                    repo_dir_err = (
                        f"registered repo_dir '{reg_repo_dir}' does not match verified '{resolved_repo_dir}'"
                    )
    effective_repo_dir = reg_repo_dir or resolved_repo_dir
    repo_commit = git_head(effective_repo_dir) if (repo_dir_match_ok and manifest_match_ok) else ""
    remote_commit = ""
    local_update_state = "rebuild-needed" if (repo_commit and built_commit and repo_commit != built_commit) else "unchecked"
    remote_update_state = "unchecked"
    reg_upstream_repo = (pack.get("upstream_repo") or "").strip()
    verified_upstream_repo = None
    if rendered_pack_root and canon_root is not None and mf_id.get("loaded") and not mf_id.get("manifest_invalid") and mf_id.get("has_pack_config"):
        verified_upstream_repo = mf_id.get("upstream_repo", "")
    elif up_exists and up_ok and meta.get("upstream_repo", "").strip():
        verified_upstream_repo = meta.get("upstream_repo", "").strip()
    upstream_repo_match_ok = (
        verified_upstream_repo is None or reg_upstream_repo == verified_upstream_repo
    )
    update_error = local_err or cli_err or manifest_err or repo_dir_err
    if not upstream_repo_match_ok and not update_error:
        update_error = (
            f"registered upstream_repo '{reg_upstream_repo}' does not match verified '{verified_upstream_repo}'"
        )
    if not pack_id_ok and not update_error:
        update_error = f"pack id mismatch with upstream.db meta pack_id ({meta_pack_id})"

    if check_upstream and manifest_match_ok and upstream_repo_match_ok and repo_dir_match_ok:
        remote_commit, remote_err = fetch_remote_head(pack.get("upstream_repo", ""))
        if remote_err:
            update_error = remote_err
            remote_update_state = "check-failed"
        elif remote_commit:
            if local_update_state == "rebuild-needed":
                remote_update_state = "update-available" if (repo_commit and remote_commit != repo_commit) else "up-to-date"
            elif not built_commit and not repo_commit:
                remote_update_state = "unknown"
            elif (built_commit and remote_commit != built_commit) or (repo_commit and remote_commit != repo_commit):
                remote_update_state = "update-available"
            else:
                remote_update_state = "up-to-date"

    if remote_update_state == "update-available":
        update_state = "update-available"
    elif local_update_state == "rebuild-needed":
        update_state = "rebuild-needed"
    elif remote_update_state in ("check-failed", "unknown", "up-to-date"):
        update_state = remote_update_state
    else:
        update_state = "unchecked"

    if (
        aliased
        or not up_exists
        or not up_ok
        or not pack_id_ok
        or not loc_ok
        or not cli_ok
        or not manifest_match_ok
        or not upstream_repo_match_ok
        or not repo_dir_match_ok
    ):
        health = "degraded"
        if not update_error and not up_schema_ok and up_quick:
            update_error = up_schema_err or "unsupported or incomplete upstream database"
    elif (expected and routers_installed < len(expected)) or not cli_link_ok:
        health = "incomplete-install"
    elif update_state in ("update-available", "rebuild-needed"):
        health = update_state
    else:
        health = "healthy"

    launchable = (
        health != "degraded"
        and not aliased
        and loc_name_ok
        and bool(up_raw)
        and bool(loc_raw)
        and up_path.is_absolute()
        and loc_path.is_absolute()
    )

    return {
        "id": pid,
        "name": pname,
        "launchable": launchable,
        "health": health,
        "upstreamOk": up_ok,
        "upstreamSha": up_sha,
        "corpusSha256": sanitize_text(meta.get("corpus_sha256", ""), 64),
        "corpusCount": safe_int(meta.get("corpus_count")),
        "skillCount": safe_int(meta.get("skill_count")),
        "localActive": int(local_active),
        "localOverrides": int(local_overrides),
        "routersInstalled": int(routers_installed),
        "routersExpected": len(expected),
        "updateState": update_state,
        "localUpdateState": local_update_state,
        "remoteUpdateState": remote_update_state,
        "builtCommit": built_commit[:10],
        "repoCommit": repo_commit[:10],
        "remoteCommit": remote_commit[:10],
        "upstreamRepo": sanitize_text(pack.get("upstream_repo", ""), limit=None),
        "updateError": update_error,
    }


def _drift_slug_part(text):
    lowered = str(text or "").lower().strip()
    cleaned = _MULTI_DASH_RE.sub("-", _NON_SLUG_CHARS_RE.sub("-", lowered)).strip("-")
    return cleaned or "skill"


def _drift_read_json(path, max_bytes=_MAX_AUX_MANIFEST_BYTES):
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
        return None
    try:
        data = json.loads(Path(path).read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _drift_read_stub_marker(skill_dir):
    data = _drift_read_json(Path(skill_dir) / _STUB_MARKER_FILE, max_bytes=_MAX_STUB_MARKER_BYTES)
    if not data or data.get("schema_version") != 1:
        return None
    pid = str(data.get("pack_id") or "").strip()
    slug = str(data.get("slug") or "").strip()
    if not _is_valid_pack_id(pid) or not _is_valid_slug(slug):
        return None
    return data


def _drift_default_skill_roots(home_dir):
    roots = [
        ("shared-agents", "user-actionable", home_dir / ".agents" / "skills", False),
        ("claude-user", "user-actionable", home_dir / ".claude" / "skills", False),
        ("codex-user", "user-actionable", home_dir / ".codex" / "skills", False),
        ("gemini-user", "user-actionable", home_dir / ".gemini" / "config" / "skills", False),
        ("gemini-skills", "user-actionable", home_dir / ".gemini" / "skills", False),
        ("pi-agent", "user-actionable", home_dir / ".pi" / "agent" / "skills", False),
        ("opencode", "user-actionable", home_dir / ".config" / "opencode" / "skills", False),
        ("hermes", "user-actionable", home_dir / ".hermes" / "skills", False),
        ("grok-user", "user-actionable", home_dir / ".grok" / "skills", False),
        ("cursor", "user-actionable", home_dir / ".cursor" / "skills", False),
        ("copilot", "user-actionable", home_dir / ".copilot" / "skills", False),
        ("claude-plugins-synced", "plugin-managed", home_dir / ".claude" / "plugins" / "synced", True),
        ("claude-skills-synced", "plugin-managed", home_dir / ".claude" / "skills" / "synced", True),
        ("codex-system", "vendor-builtin", home_dir / ".codex" / "skills" / ".system", True),
        ("antigravity-builtin", "vendor-builtin", home_dir / ".gemini" / "antigravity-cli" / "builtin" / "skills", True),
        ("grok-bundled", "vendor-builtin", home_dir / ".grok" / "bundled" / "skills", True),
    ]
    hermes_profiles = home_dir / ".hermes" / "profiles"
    try:
        if hermes_profiles.is_dir() and not hermes_profiles.is_symlink():
            for prof in sorted(hermes_profiles.iterdir()):
                if prof.name.startswith(".") or prof.is_symlink() or not prof.is_dir():
                    continue
                roots.append((f"hermes-profile-{_drift_slug_part(prof.name)}", "user-actionable", prof / "skills", False))
    except OSError:
        pass
    return roots


def _drift_hash_md_tree(resolved_dir):
    hashes = {}
    try:
        res_dir = Path(resolved_dir).resolve(strict=True)
    except OSError:
        return None
    for cur_root, dirs, files in os.walk(res_dir, topdown=True, followlinks=False):
        cur_path = Path(cur_root)
        kept = []
        for d in sorted(dirs):
            if d in {".git", "__pycache__", ".trash"}:
                continue
            cand = cur_path / d
            try:
                if cand.is_symlink() or not cand.resolve().is_relative_to(res_dir):
                    continue
            except OSError:
                continue
            kept.append(d)
        dirs[:] = kept
        for fn in sorted(files):
            if not fn.endswith(".md"):
                continue
            fpath = cur_path / fn
            try:
                if fpath.is_symlink() or not fpath.is_file() or not fpath.resolve().is_relative_to(res_dir):
                    continue
                st = fpath.stat()
                if st.st_size > _MAX_SKILL_FILE_BYTES:
                    continue
                raw = fpath.read_bytes()
                raw.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            rel = fpath.relative_to(res_dir).as_posix()
            hashes[rel] = hashlib.sha256(raw).hexdigest()
    return hashes if "SKILL.md" in hashes else None


def _drift_assign_slugs(candidates, prev_slug_by_canon):
    assigned = {}
    used = set()
    for item in candidates:
        ck = item["canonical_key"]
        prev = prev_slug_by_canon.get(ck)
        if prev and prev not in used and _is_valid_slug(prev):
            assigned[ck] = prev
            used.add(prev)
    base_counts = {}
    for item in candidates:
        prefix = _TOOL_PREFIX_MAP.get(item["primary_tool"], _drift_slug_part(item["primary_tool"]))
        base = f"{prefix}--{_drift_slug_part(item['name'])}"
        base_counts[base] = base_counts.get(base, 0) + 1
    for item in candidates:
        ck = item["canonical_key"]
        if ck in assigned:
            continue
        prefix = _TOOL_PREFIX_MAP.get(item["primary_tool"], _drift_slug_part(item["primary_tool"]))
        base = f"{prefix}--{_drift_slug_part(item['name'])}"
        if base_counts[base] == 1 and base not in used and _is_valid_slug(base):
            assigned[ck] = base
            used.add(base)
            continue
        if f"{prefix}--{item['name']}" == base and base not in used and _is_valid_slug(base):
            assigned[ck] = base
            used.add(base)
            continue
        suffix = hashlib.sha256(ck.encode("utf-8")).hexdigest()[:6]
        cand = f"{base}-{suffix}"
        while cand in used:
            suffix = hashlib.sha256((ck + cand).encode("utf-8")).hexdigest()[:6]
            cand = f"{base}-{suffix}"
        assigned[ck] = cand
        used.add(cand)
    return assigned


def _drift_active_override_slugs(local_db):
    p = Path(local_db)
    try:
        st = os.lstat(p)
    except OSError:
        return []
    if not stat.S_ISREG(st.st_mode):
        return []
    try:
        conn = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT source_slug FROM local_entries WHERE active = 1 AND kind = 'override'"
            ).fetchall()
            return [str(r[0] or "").strip() for r in rows if r and r[0]]
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return []


def _drift_has_matching_override(slug, override_sources):
    p_slash = f"skill:{slug}/"
    p_hash = f"skill:{slug}#"
    exact = f"skill:{slug}"
    return any(s == slug or s == exact or s.startswith(p_slash) or s.startswith(p_hash) for s in override_sources)


def _resolve_drift_data_root():
    env_droot = os.environ.get("OPINIONATED_DATA_ROOT", "").strip()
    if env_droot and _is_valid_fs_str(env_droot):
        cand = Path(os.path.abspath(os.path.expanduser(env_droot)))
        if _validate_dir_ancestry(cand):
            return cand
        return None
    return registry_db_path().parent


def inspect_skill_drift(all_packs=None):
    empty = {
        "hasSnapshot": False,
        "added": 0,
        "removed": 0,
        "modified": 0,
        "sourceDrifts": 0,
        "reappeared": 0,
        "overrideReviews": 0,
        "totalChanges": 0,
    }
    try:
        droot = _resolve_drift_data_root()
        if droot is None:
            return empty
        packs_dir = droot / "packs"
        obs_dir = packs_dir / _OBSERVED_PACK_ID
        snap_path = obs_dir / "snapshot-manifest.json"
        has_snap_file = False
        try:
            st = os.lstat(snap_path)
            has_snap_file = stat.S_ISREG(st.st_mode)
        except OSError:
            has_snap_file = False

        src_files = []
        try:
            if packs_dir.is_dir() and not packs_dir.is_symlink():
                for pdir in sorted(packs_dir.iterdir()):
                    if pdir.name == _OBSERVED_PACK_ID or not pdir.is_dir() or pdir.is_symlink():
                        continue
                    sf = pdir / _IMPORTED_SOURCES_FILE
                    try:
                        if stat.S_ISREG(os.lstat(sf).st_mode):
                            src_files.append((pdir, sf))
                    except OSError:
                        continue
        except OSError:
            pass

        displaced_root = droot / "displaced"
        batch_manifests = []
        try:
            if displaced_root.is_dir() and not displaced_root.is_symlink():
                for bdir in sorted(displaced_root.iterdir(), key=lambda p: p.name):
                    if not bdir.is_dir() or bdir.is_symlink():
                        continue
                    mf = bdir / "manifest.json"
                    try:
                        if stat.S_ISREG(os.lstat(mf).st_mode):
                            batch_manifests.append(mf)
                    except OSError:
                        continue
        except OSError:
            pass

        if not has_snap_file and not src_files and not batch_manifests:
            return empty

        pack_roots = []
        registered_ids = set()
        for p in (all_packs or []):
            pid = str(p.get("id") or "").strip()
            if pid:
                registered_ids.add(pid)
            proot = str(p.get("pack_root") or "").strip()
            if proot:
                try:
                    resolved_pr = Path(proot).resolve()
                except OSError:
                    resolved_pr = Path(os.path.abspath(proot))
                pack_roots.append((pid, resolved_pr))

        added = 0
        removed = 0
        modified = 0
        override_reviews = 0
        has_snapshot = False

        if has_snap_file:
            snap = _drift_read_json(snap_path, max_bytes=_MAX_SNAPSHOT_MANIFEST_BYTES)
            if snap and isinstance(snap.get("skills"), list):
                prev_skills = {}
                prev_canon = {}
                for entry in snap["skills"]:
                    if not isinstance(entry, dict):
                        continue
                    sl = entry.get("slug")
                    ck = entry.get("canonical_key")
                    if sl:
                        prev_skills[str(sl)] = entry
                    if sl and ck:
                        prev_canon[str(ck)] = str(sl)
                if prev_skills:
                    has_snapshot = True
                    home = Path.home()
                    roots = _drift_default_skill_roots(home)
                    vp_roots = []
                    for _t, th, rp, _rec in roots:
                        if th in ("vendor-builtin", "plugin-managed"):
                            try:
                                vp_roots.append((th, rp.resolve(strict=True) if rp.exists() else rp))
                            except OSError:
                                vp_roots.append((th, rp))
                    os_prefixes = []
                    for pref in _DEFAULT_OS_STOCK_PREFIXES:
                        pp = Path(os.path.abspath(pref))
                        try:
                            os_prefixes.append(pp.resolve(strict=True) if pp.exists() else pp)
                        except OSError:
                            os_prefixes.append(pp)

                    by_canon = {}
                    for tool, tier_hint, rpath, recursive in roots:
                        try:
                            if not rpath.is_dir():
                                continue
                            entries = []
                            if not recursive:
                                for child in sorted(rpath.iterdir()):
                                    if child.name == ".trash" or child.name.startswith("."):
                                        continue
                                    is_sym = child.is_symlink()
                                    if is_sym or (child.is_dir() and ((child / "SKILL.md").is_file() or (child / "SKILL.md").is_symlink())):
                                        entries.append((child, is_sym))
                            else:
                                for cur_root, dirs, files in os.walk(rpath, topdown=True, followlinks=False):
                                    cur_p = Path(cur_root)
                                    dirs[:] = sorted(
                                        d for d in dirs
                                        if not d.startswith(".") and d not in {".git", "__pycache__", ".trash"}
                                    )
                                    for d in list(dirs):
                                        cand = cur_p / d
                                        if cand.is_symlink():
                                            entries.append((cand, True))
                                            dirs.remove(d)
                                    if cur_p != rpath and "SKILL.md" in files:
                                        entries.append((cur_p, False))
                                        dirs[:] = []
                        except OSError:
                            continue

                        for entry_p, is_sym in entries:
                            try:
                                resolved = entry_p.resolve(strict=True)
                            except OSError:
                                continue
                            smd = resolved / "SKILL.md"
                            if not resolved.is_dir() or smd.is_symlink() or not smd.is_file():
                                continue
                            tier = tier_hint
                            if not is_sym:
                                sm = _drift_read_stub_marker(resolved)
                                if sm is not None and sm["pack_id"] in registered_ids:
                                    continue
                            is_managed = False
                            for _pid, pr_path in pack_roots:
                                if resolved == pr_path or resolved.is_relative_to(pr_path):
                                    is_managed = True
                                    break
                            if is_managed:
                                continue
                            is_os = False
                            for pref_p in os_prefixes:
                                if resolved == pref_p or resolved.is_relative_to(pref_p):
                                    tier = "os-stock"
                                    is_os = True
                                    break
                            if not is_os:
                                for vth, vrp in vp_roots:
                                    if resolved == vrp or resolved.is_relative_to(vrp):
                                        tier = vth
                                        break
                            ck = f"{tier}:{resolved}"
                            if ck not in by_canon:
                                by_canon[ck] = {
                                    "canonical_key": ck,
                                    "name": entry_p.name,
                                    "tier": tier,
                                    "primary_tool": tool,
                                    "resolved_dir": str(resolved),
                                }

                    candidates = sorted(
                        by_canon.values(),
                        key=lambda s: (s["tier"], s["primary_tool"], s["name"], s["resolved_dir"]),
                    )
                    slug_map = _drift_assign_slugs(candidates, prev_canon)
                    live_by_slug = {}
                    for item in candidates:
                        hashes = _drift_hash_md_tree(item["resolved_dir"])
                        if hashes is None:
                            continue
                        sl = slug_map[item["canonical_key"]]
                        live_by_slug[sl] = {
                            "file_hashes": hashes,
                            "skill_md_sha256": hashes["SKILL.md"],
                        }

                    ov_sources = _drift_active_override_slugs(obs_dir / "local" / "local.db")
                    added = len(set(live_by_slug) - set(prev_skills))
                    removed_slugs = set(prev_skills) - set(live_by_slug)
                    removed = len(removed_slugs)
                    override_reviews += sum(1 for sl in removed_slugs if _drift_has_matching_override(sl, ov_sources))
                    for sl in (set(live_by_slug) & set(prev_skills)):
                        old = prev_skills[sl]
                        cur = live_by_slug[sl]
                        if (
                            (old.get("file_hashes") or {}) != cur["file_hashes"]
                            or old.get("skill_md_sha256") != cur["skill_md_sha256"]
                        ):
                            modified += 1
                            if _drift_has_matching_override(sl, ov_sources):
                                override_reviews += 1

        latest_displaced = {}
        for mf in batch_manifests:
            mdata = _drift_read_json(mf, max_bytes=_MAX_AUX_MANIFEST_BYTES)
            if not mdata or mdata.get("status") != "committed" or mdata.get("restored_at"):
                continue
            recs = mdata.get("records")
            if not isinstance(recs, list):
                continue
            for rec in recs:
                if not isinstance(rec, dict):
                    continue
                ep = str(rec.get("entry_path") or "").strip()
                pid = str(rec.get("imported_pack_id") or "").strip()
                slug = str(rec.get("imported_slug") or "").strip()
                kind = str(rec.get("kind") or "")
                if ep and os.path.isabs(ep) and pid and slug:
                    latest_displaced[ep] = (pid, slug, kind)
        displaced_dirs = {
            (ep, pid, slug)
            for ep, (pid, slug, kind) in latest_displaced.items()
            if kind == "directory"
        }

        source_drifts = 0
        for pdir, sf in src_files:
            if pdir.name not in registered_ids:
                continue
            sdata = _drift_read_json(sf, max_bytes=_MAX_SNAPSHOT_MANIFEST_BYTES)
            if not sdata or not isinstance(sdata.get("skills"), dict):
                continue
            for _slug, rec in sdata["skills"].items():
                if not isinstance(rec, dict):
                    continue
                raw_res = str(rec.get("resolved_dir") or "").strip()
                if not raw_res or not os.path.isabs(raw_res):
                    continue
                if (raw_res, pdir.name, _slug) in displaced_dirs:
                    continue
                res_p = Path(raw_res)
                old_hashes = rec.get("file_hashes") if isinstance(rec.get("file_hashes"), dict) else {}
                try:
                    if not res_p.is_dir() or res_p.is_symlink() or not (res_p / "SKILL.md").is_file() or (res_p / "SKILL.md").is_symlink():
                        source_drifts += 1
                        continue
                except OSError:
                    source_drifts += 1
                    continue
                sm = _drift_read_stub_marker(res_p)
                if sm is not None and sm.get("pack_id") == pdir.name and sm.get("slug") == _slug:
                    continue
                cur_hashes = _drift_hash_md_tree(res_p)
                if cur_hashes is None or cur_hashes != old_hashes:
                    source_drifts += 1

        reappeared = 0
        for ep, (pid, slug, _kind) in latest_displaced.items():
            if pid not in registered_ids:
                continue
            if not (packs_dir / pid / "source" / "skills" / slug / "SKILL.md").is_file():
                continue
            entry_p = Path(ep)
            try:
                st = os.lstat(entry_p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                reappeared += 1
            elif stat.S_ISDIR(st.st_mode):
                if _drift_read_stub_marker(entry_p) is None:
                    smd = entry_p / "SKILL.md"
                    if smd.is_file() and not smd.is_symlink():
                        reappeared += 1

        total = added + removed + modified + source_drifts + reappeared
        return {
            "hasSnapshot": has_snapshot,
            "added": added,
            "removed": removed,
            "modified": modified,
            "sourceDrifts": source_drifts,
            "reappeared": reappeared,
            "overrideReviews": override_reviews,
            "totalChanges": total,
        }
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        return empty


def collect_all(check_upstream=False):
    warnings = []
    raw_packs, reg_error = load_registered_packs(warnings_out=warnings)
    if reg_error:
        return {
            "overallHealth": "degraded",
            "checkedAt": utc_now(),
            "autoCheckMinutes": read_auto_check_minutes(),
            "error": reg_error,
            "warnings": warnings,
            "packs": [_degraded_pack("invalid:registry", "Registry", reg_error, launchable=False)],
            "skillDrift": inspect_skill_drift(all_packs=[]),
        }
    discovered_upstreams = _collect_discoverable_upstreams()
    results = [
        inspect_pack(
            p, check_upstream=check_upstream, all_packs=raw_packs, discovered_upstreams=discovered_upstreams
        )
        for p in raw_packs
    ]
    skill_drift = inspect_skill_drift(all_packs=raw_packs)
    overall = "healthy"
    for r in results:
        if HEALTH_RANK.get(r["health"], 0) > HEALTH_RANK.get(overall, 0):
            overall = r["health"]
    if skill_drift.get("totalChanges", 0) > 0 and HEALTH_RANK["skills-drift"] > HEALTH_RANK.get(overall, 0):
        overall = "skills-drift"
    out = {
        "overallHealth": overall,
        "checkedAt": utc_now(),
        "autoCheckMinutes": read_auto_check_minutes(),
        "packs": results,
        "skillDrift": skill_drift,
    }
    if warnings:
        out["warnings"] = warnings
    return out


def main():
    ap = argparse.ArgumentParser(description="Multi-pack status helper for Opinionated AI plugin.")
    ap.add_argument("--check-upstream", action="store_true")
    ap.add_argument("--set-interval", type=int, default=None)
    args = ap.parse_args()

    if args.set_interval is not None:
        write_auto_check_minutes(args.set_interval)
    print(json.dumps(collect_all(check_upstream=args.check_upstream)))


if __name__ == "__main__":
    main()
