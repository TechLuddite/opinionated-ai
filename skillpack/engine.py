#!/usr/bin/env python3
"""Dual-DB knowledge CLI for Opinionated AI skill packs.

Searches two SQLite+FTS5 stores through one interface:
  1. upstream.db (read-only, replaceable): audited corpus records, skill
     guides (section-chunked + full docs), and embedded scaffold/tool assets.
  2. local.db (persistent SQLite WAL): local device/env profile, override rules
     that supersede upstream guidance, dated logbook, and links/clones/notes
     attached to upstream records.

Runtime configuration (pack identity, CLI name, aliases, asset hints, discovery
probes) is read from upstream.db's meta table. Zero external dependencies
(Python 3.11+ stdlib only).
"""

import argparse
import base64
from bisect import bisect_left, bisect_right
import datetime
import errno
import fcntl
import hashlib
import inspect
import ipaddress
import json
import os
import platform
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_UPSTREAM_DB = SKILL_DIR / "data" / "upstream.db"

# Stamped at render time when a pack bundles luddite-scout/scout or sets pack defaults.
PINNED_SCOUT_SHA256 = ""
DEFAULT_LOCAL_DIR_NAME = ""
DEFAULT_ENV_PREFIX = ""
DEFAULT_CLI_NAME = ""
DEFAULT_PACK_ID = ""
DEFAULT_PACK_NAME = ""
DEFAULT_UPSTREAM_REPO = ""
DEFAULT_EXPECTED_ROUTERS_JSON = "[]"

EXPECTED_UPSTREAM_SCHEMA_VERSION = "1"
LOCAL_SCHEMA_VERSION = "2"
LOCAL_FTS_SYNCED_KEY = "fts_rowid_synced"
LOCAL_STORAGE_MODE_KEY = "storage_mode"
LOCAL_STORAGE_MODE_VALUE = "sqlite"

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
ENV_PREFIX_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GIT_COMMIT_META_RE = re.compile(r"\A[0-9a-f]{40}\Z")
VALID_RELATIONS = ("", "override", "clone", "note")
LOCAL_KINDS = ("override", "device", "env", "logbook")

LOCAL_META_SQL = """CREATE TABLE IF NOT EXISTS local_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);"""

LOCAL_ENTRIES_SQL = """CREATE TABLE IF NOT EXISTS local_entries (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')),
    title       TEXT NOT NULL,
    summary     TEXT,
    body        TEXT NOT NULL,
    tags        TEXT,
    supersedes  TEXT,
    source_slug TEXT NOT NULL DEFAULT '',
    relation    TEXT NOT NULL DEFAULT '' CHECK (relation IN ('', 'override', 'clone', 'note')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1
);"""

LOCAL_ENTRIES_IDX_SQL = "CREATE INDEX IF NOT EXISTS idx_local_kind_active ON local_entries(kind, active);"
LOCAL_SOURCE_IDX_SQL = "CREATE INDEX IF NOT EXISTS idx_local_source_slug ON local_entries(source_slug);"

LOCAL_FTS_SQL = """CREATE VIRTUAL TABLE IF NOT EXISTS local_fts USING fts5(
    title,
    summary,
    supersedes,
    tags,
    body,
    entry_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
);"""

LOCAL_TABLES_SQL = "\n\n".join((LOCAL_META_SQL, LOCAL_ENTRIES_SQL, LOCAL_ENTRIES_IDX_SQL, LOCAL_FTS_SQL))
LOCAL_SCHEMA_SQL = "\n\n".join(
    (LOCAL_META_SQL, LOCAL_ENTRIES_SQL, LOCAL_ENTRIES_IDX_SQL, LOCAL_SOURCE_IDX_SQL, LOCAL_FTS_SQL)
)

REGISTRY_SCHEMA_SQL = """CREATE TABLE IF NOT EXISTS packs (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    upstream_db      TEXT NOT NULL,
    local_db         TEXT NOT NULL,
    cli_path         TEXT NOT NULL DEFAULT '',
    pack_root        TEXT NOT NULL DEFAULT '',
    repo_dir         TEXT NOT NULL DEFAULT '',
    upstream_repo    TEXT NOT NULL DEFAULT '',
    expected_routers TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL
);"""

UPSTREAM_CORPUS_TABLES = {"problems", "problems_fts", "categories", "problem_tags", "problem_sources"}
UPSTREAM_SKILL_TABLES = {"skills", "skill_docs", "skill_sections", "skill_sections_fts"}
_ALLOWED_UPSTREAM_TABLES = {
    "meta",
    "categories",
    "problems",
    "problem_tags",
    "problem_sources",
    "problems_fts",
    "problems_fts_data",
    "problems_fts_idx",
    "problems_fts_content",
    "problems_fts_docsize",
    "problems_fts_config",
    "skills",
    "skill_docs",
    "skill_sections",
    "skill_sections_fts",
    "skill_sections_fts_data",
    "skill_sections_fts_idx",
    "skill_sections_fts_content",
    "skill_sections_fts_docsize",
    "skill_sections_fts_config",
    "assets",
    "sqlite_sequence",
    "sqlite_stat1",
    "sqlite_stat2",
    "sqlite_stat3",
    "sqlite_stat4",
}
UPSTREAM_PROBLEMS_FTS_SQL = """CREATE VIRTUAL TABLE problems_fts USING fts5(
    symptom,
    title,
    cause,
    fix,
    tags,
    problem_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
);"""
UPSTREAM_SKILL_SECTIONS_FTS_SQL = """CREATE VIRTUAL TABLE skill_sections_fts USING fts5(
    heading,
    skill_name,
    filename,
    body,
    section_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
);"""

STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "get", "has", "have", "how", "in", "into", "is", "it",
    "its", "me", "my", "not", "of", "on", "or", "should", "that", "the",
    "their", "this", "to", "use", "was", "what", "when", "where", "which",
    "why", "will", "with", "you", "your",
}

PROBLEM_WEIGHTS = (10.0, 6.0, 3.0, 0.7, 2.0)
SECTION_WEIGHTS = (8.0, 5.0, 3.0, 1.0)
LOCAL_WEIGHTS = (10.0, 6.0, 9.0, 3.0, 1.0)


def _derive_env_prefix(name):
    prefix = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")
    if not prefix:
        return "OPSKILL"
    if prefix[0].isdigit():
        return "_" + prefix
    return prefix


def _argv_env_prefix():
    if DEFAULT_ENV_PREFIX:
        return DEFAULT_ENV_PREFIX
    prog = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "opskill"
    if prog.endswith(".py"):
        prog = prog[:-3]
    return _derive_env_prefix(prog)


def _safe_expanduser(raw, label):
    try:
        return Path(raw).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"invalid {label} path: unresolvable home directory") from exc


def upstream_db_path():
    for key in (f"{_argv_env_prefix()}_UPSTREAM_DB", "OPINIONATED_UPSTREAM_DB"):
        val = os.environ.get(key)
        if val:
            return _safe_expanduser(val, "upstream DB")
    return DEFAULT_UPSTREAM_DB


def _safe_local_dir_name(raw_name):
    if isinstance(raw_name, str) and SLUG_RE.fullmatch(raw_name):
        return raw_name
    fallback = re.sub(r"[^a-z0-9-]+", "-", (SKILL_DIR.name or "this-skill").lower()).strip("-")
    return fallback if SLUG_RE.fullmatch(fallback) else "this-skill"


def local_dir_path(meta=None):
    meta = meta or {}
    candidates = []
    if DEFAULT_ENV_PREFIX:
        candidates.append(f"{DEFAULT_ENV_PREFIX}_LOCAL_DIR")
    argv_dir_env = f"{_argv_env_prefix()}_LOCAL_DIR"
    if argv_dir_env not in candidates:
        candidates.append(argv_dir_env)
    if not DEFAULT_ENV_PREFIX:
        db_prefix = meta.get("env_prefix")
        if (
            isinstance(db_prefix, str)
            and ENV_PREFIX_RE.fullmatch(db_prefix)
            and db_prefix != "OPINIONATED"
            and f"{db_prefix}_LOCAL_DIR" not in candidates
        ):
            candidates.append(f"{db_prefix}_LOCAL_DIR")
    candidates.append("OPINIONATED_LOCAL_DIR")
    for key in candidates:
        val = os.environ.get(key)
        if val:
            return _safe_expanduser(val, "local directory")
    xdg = os.environ.get("XDG_DATA_HOME")
    base = _safe_expanduser(xdg, "XDG_DATA_HOME") if xdg else (Path.home() / ".local" / "share")
    dir_name = _safe_local_dir_name(
        DEFAULT_LOCAL_DIR_NAME
        or meta.get("local_dir_name")
        or meta.get("skill_name")
        or SKILL_DIR.name
    )
    return base / dir_name


def registry_db_path():
    env = os.environ.get("OPINIONATED_REGISTRY_DB")
    if env:
        return _safe_expanduser(env, "registry DB")
    xdg = os.environ.get("XDG_DATA_HOME")
    base = _safe_expanduser(xdg, "XDG_DATA_HOME") if xdg else (Path.home() / ".local" / "share")
    return base / "opinionated" / "registry.db"


def _sqlite_ro_uri(path, immutable=False):
    uri = f"{Path(path).resolve().as_uri()}?mode=ro"
    if immutable:
        uri += "&immutable=1"
    return uri


def file_sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "entry"


def _ca(value):
    ver, _, day = (value or "").rpartition(" ")
    return f"{ver} on {day}" if ver else value


def _is_safe_filename(name):
    return (
        isinstance(name, str)
        and bool(name)
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
        and name not in (".", "..")
    )


_TERM_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_TERM_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")


def _sanitize_terminal_text(text, single_line=False):
    if not text:
        return ""
    pat = _TERM_CTRL_SINGLE_RE if single_line else _TERM_CTRL_MULTI_RE
    return pat.sub(
        lambda m: f"\\x{ord(m.group(0)):02x}" if ord(m.group(0)) <= 0xFF else f"\\u{ord(m.group(0)):04x}",
        text,
    )


def _s1(text):
    return _sanitize_terminal_text(text, single_line=True)


def _die(msg):
    sys.exit(_s1(_redact_url_credentials(str(msg))))


def _warn(msg):
    print(_s1(str(msg)), file=sys.stderr)


def _validate_asset_mode(mode, asset_name):
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > 0o777:
        _die(f"unsafe asset mode in upstream.db for {asset_name}: {mode!r}")
    return mode


def _validate_asset_content(content, asset_name):
    if not isinstance(content, (bytes, bytearray, memoryview)):
        _die(
            f"unsafe asset content type in upstream.db for {asset_name}: "
            f"expected bytes, got {type(content).__name__}"
        )
    return content


def _is_valid_utf8(text):
    try:
        text.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def query_tokens(text):
    raw = [t for t in re.findall(r"[\w./+-]+", text) if any(ch.isalnum() for ch in t)]
    filtered = [t for t in raw if t.lower() not in STOP_WORDS]
    return filtered or raw


def fts_match_expr(tokens, op="OR"):
    cleaned = [t.replace("\x00", "") for t in tokens]
    cleaned = [t for t in cleaned if t]
    if not cleaned:
        return None
    return f" {op} ".join('"' + t.replace('"', '""') + '"' for t in cleaned)


PREFIX_MIN_STEM = 4
PREFIX_MAX_TERMS = 6
_PREFIX_SUFFIXES = ("ings", "ing", "ers", "er", "es", "s")


def prefix_terms(tokens):
    """Lowercase alphanumeric stems for the prefix fallback, in query order without duplicates."""
    terms = []
    for tok in tokens:
        for term in re.findall(r"[^\W_]+", tok.lower()):
            for suffix in _PREFIX_SUFFIXES:
                if term.endswith(suffix) and len(term) - len(suffix) >= PREFIX_MIN_STEM:
                    term = term[: -len(suffix)]
                    break
            if len(term) >= PREFIX_MIN_STEM and term not in terms:
                terms.append(term)
                if len(terms) >= PREFIX_MAX_TERMS:
                    return terms
    return terms


def fts_prefix_expr(tokens):
    terms = prefix_terms(tokens)
    if not terms:
        return None
    return " OR ".join(f'"{t}"*' for t in terms)


def query_fts_ranked(conn, sql_template, tokens, extra_params, limit, *, prefix_fallback=False):
    """Try strict AND first for multi-token queries, then top up with OR.

    Returns (rows, used_prefix). With prefix_fallback=True, an empty AND+OR result
    is retried with fts_prefix_expr, and used_prefix is True when those rows are returned.
    """
    if limit <= 0:
        return [], False
    seen = set()
    rows = []
    if len(tokens) >= 2:
        and_expr = fts_match_expr(tokens, "AND")
        if and_expr:
            for r in conn.execute(sql_template, [and_expr, *extra_params, limit]):
                key = r[0]
                if key not in seen:
                    seen.add(key)
                    rows.append(r)
    if len(rows) < limit:
        or_expr = fts_match_expr(tokens, "OR")
        if or_expr:
            for r in conn.execute(sql_template, [or_expr, *extra_params, limit]):
                key = r[0]
                if key not in seen:
                    seen.add(key)
                    rows.append(r)
                    if len(rows) >= limit:
                        break
    if not rows and prefix_fallback:
        prefix_expr = fts_prefix_expr(tokens)
        if prefix_expr:
            rows = conn.execute(sql_template, [prefix_expr, *extra_params, limit]).fetchall()
            return rows, bool(rows)
    return rows, False


def _check_safe_ancestry(dpath, label="directory"):
    raw_abs = Path(os.path.abspath(os.path.expanduser(str(dpath))))
    cur = Path(raw_abs.anchor) if raw_abs.anchor else Path("/")
    my_uid = os.geteuid() if hasattr(os, "geteuid") else None
    for part in raw_abs.parts[1:-1]:
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(st.st_mode):
            if my_uid is None or st.st_uid == my_uid:
                raise OSError(f"refusing symlink in {label} path: {cur}")
            if st.st_uid != 0:
                raise OSError(f"refusing untrusted symlink in {label} path: {cur}")
            continue
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"refusing non-directory in {label} path: {cur}")
        if my_uid is not None and st.st_uid not in (0, my_uid):
            raise OSError(f"refusing untrusted owner on {label} ancestor: {cur}")
        if (st.st_mode & 0o022) != 0 and not (st.st_mode & stat.S_ISVTX):
            raise OSError(f"refusing group/world-writable {label} ancestor: {cur}")


def _check_safe_dir(dpath, label="directory"):
    _check_safe_ancestry(dpath, label=label)
    try:
        st = dpath.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"refusing symlink {label}: {dpath}")
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"refusing non-directory {label}: {dpath}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise OSError(f"refusing {label} not owned by current user: {dpath}")
    if (st.st_mode & 0o022) != 0:
        raise OSError(f"refusing group/world-writable {label}: {dpath}")
    return st


def _ensure_private_dir_tree(dpath, label="directory", mode=0o700):
    _check_safe_ancestry(dpath, label=label)
    if _check_safe_dir(dpath, label=label) is not None:
        return
    raw_abs = Path(os.path.abspath(os.path.expanduser(str(dpath))))
    missing = []
    cur = raw_abs
    while not cur.exists():
        missing.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    for idx, p in enumerate(reversed(missing)):
        try:
            target_mode = mode if idx == len(missing) - 1 else 0o700
            os.mkdir(p, target_mode)
            os.chmod(p, target_mode)
        except FileExistsError:
            pass
    _check_safe_dir(dpath, label=label)


def _check_safe_regular_file(fpath, label="file", allow_missing=True):
    _check_safe_ancestry(fpath, label=label)
    try:
        st = fpath.lstat()
    except FileNotFoundError:
        if allow_missing:
            return None
        raise
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"refusing symlink {label}: {fpath}")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"refusing non-regular {label}: {fpath}")
    if st.st_nlink > 1:
        raise OSError(f"refusing hardlinked {label}: {fpath}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise OSError(f"refusing {label} not owned by current user: {fpath}")
    return st


def _db_family_paths(path_obj, role=""):
    raw_abs = Path(os.path.abspath(os.path.expanduser(str(path_obj))))
    real_p = Path(os.path.realpath(raw_abs))
    candidates = []
    for base in (raw_abs, real_p):
        bstr = str(base)
        candidates.extend([base, Path(bstr + "-wal"), Path(bstr + "-shm"), Path(bstr + "-journal")])
        if role == "local_db" or role.startswith("registered_local:"):
            candidates.append(base.parent / "local.lock")
            candidates.append(base.parent / "local.jsonl")
        elif role == "registry_db":
            candidates.append(base.with_name(base.name + ".lock"))
    return candidates


def _assert_distinct_db_paths(named_paths):
    seen_paths = {}
    seen_inodes = {}
    for role, path_obj in named_paths:
        if path_obj is None:
            continue
        for cand in _db_family_paths(path_obj, role=role):
            norm = os.path.normcase(os.path.abspath(str(cand)))
            prev_role = seen_paths.get(norm)
            if prev_role is not None and prev_role != role:
                raise ValueError(f"refusing aliased database path between {prev_role} and {role}: {cand}")
            seen_paths[norm] = role
            try:
                st = cand.lstat()
            except FileNotFoundError:
                continue
            ino_key = (st.st_dev, st.st_ino)
            prev_ino_role = seen_inodes.get(ino_key)
            if prev_ino_role is not None and prev_ino_role != role:
                raise ValueError(f"refusing aliased database inode between {prev_ino_role} and {role}: {cand}")
            seen_inodes[ino_key] = role


@contextmanager
def _open_safe_dir_fd(dpath, label="directory", create=False, mode=0o700):
    if create:
        _ensure_private_dir_tree(dpath, label=label, mode=mode)
    else:
        _check_safe_dir(dpath, label=label)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(dpath, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise OSError(f"refusing unsafe {label}: {dpath}") from exc
        raise
    try:
        st = os.fstat(dfd)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(f"refusing non-directory {label}: {dpath}")
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise OSError(f"refusing {label} not owned by current user: {dpath}")
        if (st.st_mode & 0o022) != 0:
            raise OSError(f"refusing group/world-writable {label}: {dpath}")
        yield dfd
    finally:
        os.close(dfd)


def _open_safe_file_in_dir(dfd, filename, flags, mode=0o600, label="file", display_path=None):
    open_flags = flags | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(filename, open_flags, mode, dir_fd=dfd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OSError(f"refusing symlink {label}: {display_path or filename}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"refusing non-regular {label}: {display_path or filename}")
        if st.st_nlink > 1:
            raise OSError(f"refusing hardlinked {label}: {display_path or filename}")
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise OSError(f"refusing {label} not owned by current user: {display_path or filename}")
    except Exception:
        os.close(fd)
        raise
    return fd


def _check_safe_file_in_dir(dfd, filename, label="file", display_path=None):
    try:
        st = os.lstat(filename, dir_fd=dfd)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"refusing symlink {label}: {display_path or filename}")
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"refusing non-regular {label}: {display_path or filename}")
    if st.st_nlink > 1:
        raise OSError(f"refusing hardlinked {label}: {display_path or filename}")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise OSError(f"refusing {label} not owned by current user: {display_path or filename}")
    return st


def _snapshot_proc_fds():
    proc_fd = Path("/proc/self/fd")
    if not proc_fd.is_dir():
        return None
    out = {}
    try:
        names = os.listdir(proc_fd)
    except OSError:
        return None
    for name in names:
        try:
            fd = int(name)
        except ValueError:
            continue
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        try:
            lnk = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            lnk = ""
        out[fd] = (st.st_dev, st.st_ino, st.st_mode, lnk)
    return out


def _diff_proc_fds(before_fds, after_fds):
    if before_fds is None or after_fds is None:
        return None
    return {fd: info for fd, info in after_fds.items() if before_fds.get(fd) != info}


def _verify_sqlite_conn_identity(
    conn,
    dfd,
    dir_path,
    db_filename,
    schema_name="main",
    expected_file_st=None,
    new_fds=None,
    before_fds=None,
):
    if schema_name not in ("main", "local"):
        raise ValueError(f"unsupported SQLite schema name: {schema_name!r}")
    st_dfd = os.fstat(dfd)
    st_dir_now = dir_path.lstat()
    if stat.S_ISLNK(st_dir_now.st_mode) or not stat.S_ISDIR(st_dir_now.st_mode):
        raise OSError(f"refusing unsafe directory: {dir_path}")
    if hasattr(os, "geteuid") and st_dir_now.st_uid != os.geteuid():
        raise OSError(f"refusing directory not owned by current user: {dir_path}")
    if (st_dir_now.st_mode & 0o022) != 0:
        raise OSError(f"refusing group/world-writable directory: {dir_path}")
    if (st_dir_now.st_dev, st_dir_now.st_ino) != (st_dfd.st_dev, st_dfd.st_ino):
        raise OSError(f"directory inode changed during open: {dir_path}")

    db_rows = conn.execute("PRAGMA database_list").fetchall()
    opened_file = None
    for r in db_rows:
        if r[1] == schema_name:
            opened_file = r[2]
            break
    if not opened_file:
        raise OSError(f"SQLite schema {schema_name!r} has no backing file")
    expected_path = os.path.normcase(os.path.abspath(str(dir_path / db_filename)))
    if os.path.normcase(os.path.abspath(opened_file)) != expected_path:
        raise OSError(f"SQLite opened unexpected path {opened_file!r} (expected {expected_path!r})")

    conn.execute(f"PRAGMA {schema_name}.schema_version").fetchone()
    cur_proc_fds = _snapshot_proc_fds()

    st_dir_entry = _check_safe_file_in_dir(
        dfd,
        db_filename,
        label=db_filename,
        display_path=dir_path / db_filename,
    )
    if st_dir_entry is None:
        raise FileNotFoundError(f"{db_filename} not found at {dir_path / db_filename}")
    st_opened = os.lstat(opened_file)
    if (st_opened.st_dev, st_opened.st_ino) != (st_dir_entry.st_dev, st_dir_entry.st_ino):
        raise OSError(f"database inode mismatch between directory entry and opened file: {opened_file}")
    if expected_file_st is not None and (st_dir_entry.st_dev, st_dir_entry.st_ino) != (
        expected_file_st.st_dev,
        expected_file_st.st_ino,
    ):
        raise OSError(f"database inode changed while opening: {opened_file}")

    dir_ino_key = (st_dir_entry.st_dev, st_dir_entry.st_ino)
    sidecar_names = (f"{db_filename}-wal", f"{db_filename}-shm", f"{db_filename}-journal")

    def _matches_target_link(lnk_val, candidate_name):
        clean = lnk_val[:-10] if lnk_val.endswith(" (deleted)") else lnk_val
        if not clean:
            return False
        cand_abs = os.path.normcase(os.path.abspath(str(dir_path / candidate_name)))
        cand_real = os.path.normcase(os.path.realpath(str(dir_path / candidate_name)))
        return os.path.normcase(os.path.abspath(clean)) in (cand_abs, cand_real)

    if new_fds is not None:
        found_new_db_fd = False
        for sdev, sino, smode, lnk in new_fds.values():
            if not stat.S_ISREG(smode):
                continue
            if lnk.endswith(" (deleted)") and (
                _matches_target_link(lnk, db_filename)
                or any(_matches_target_link(lnk, sc) for sc in sidecar_names)
            ):
                raise OSError(f"SQLite opened deleted file descriptor for {db_filename}: {lnk}")
            matched_sc = next((sc for sc in sidecar_names if _matches_target_link(lnk, sc)), None)
            if matched_sc is not None:
                sc_st = _check_safe_file_in_dir(
                    dfd, matched_sc, label=matched_sc, display_path=dir_path / matched_sc
                )
                if sc_st is None or (sdev, sino) != (sc_st.st_dev, sc_st.st_ino):
                    raise OSError(f"SQLite sidecar descriptor mismatch for {matched_sc}")
                continue
            if (sdev, sino) == dir_ino_key:
                found_new_db_fd = True
            else:
                raise OSError(f"SQLite opened descriptor inode mismatch for {db_filename}: {lnk or (sdev, sino)}")
        if not found_new_db_fd:
            reused_existing_fd = before_fds is not None and any(
                stat.S_ISREG(smode)
                and not lnk.endswith(" (deleted)")
                and (sdev, sino) == dir_ino_key
                and _matches_target_link(lnk, db_filename)
                for sdev, sino, smode, lnk in before_fds.values()
            )
            if not reused_existing_fd:
                raise OSError(f"SQLite did not open expected descriptor for {db_filename}")
    if cur_proc_fds is not None:
        found_db_fd = False
        for sdev, sino, smode, lnk in cur_proc_fds.values():
            if not stat.S_ISREG(smode):
                continue
            if lnk.endswith(" (deleted)") and (
                _matches_target_link(lnk, db_filename)
                or any(_matches_target_link(lnk, sc) for sc in sidecar_names)
            ):
                raise OSError(f"SQLite holds deleted descriptor for {db_filename}: {lnk}")
            if (sdev, sino) == dir_ino_key:
                found_db_fd = True
        if not found_db_fd:
            raise OSError(f"SQLite holds no matching descriptor for {db_filename}")
    return st_dir_entry


def _open_verified_sqlite_ro(
    db_path,
    *,
    label="database",
    dir_label="directory",
    immutable=False,
    timeout=3.0,
    isolation_level="DEFERRED",
    expected_file_st=None,
):
    db_p = Path(db_path)
    with _open_safe_dir_fd(db_p.parent, label=dir_label, create=False) as dfd:
        st_open = _check_safe_file_in_dir(dfd, db_p.name, label=label, display_path=db_p)
        if st_open is None:
            raise FileNotFoundError(f"{label} not found at {db_p}")
        if expected_file_st is not None and (st_open.st_dev, st_open.st_ino) != (
            expected_file_st.st_dev,
            expected_file_st.st_ino,
        ):
            raise OSError(f"{label} inode changed before opening: {db_p}")
        before_fds = _snapshot_proc_fds()
        conn = sqlite3.connect(
            _sqlite_ro_uri(db_p, immutable=immutable),
            uri=True,
            timeout=timeout,
            isolation_level=isolation_level,
        )
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA schema_version").fetchone()
            after_fds = _snapshot_proc_fds()
            _verify_sqlite_conn_identity(
                conn,
                dfd,
                db_p.parent,
                db_p.name,
                schema_name="main",
                expected_file_st=st_open,
                new_fds=_diff_proc_fds(before_fds, after_fds),
                before_fds=before_fds,
            )
            return conn
        except BaseException:
            conn.close()
            raise


def _open_verified_sqlite_rw(dfd, dir_path, db_filename, expected_file_st, timeout=5.0):
    db_p = Path(dir_path) / db_filename
    before_fds = _snapshot_proc_fds()
    conn = sqlite3.connect(str(db_p), timeout=timeout, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA schema_version").fetchone()
        after_fds = _snapshot_proc_fds()
        _verify_sqlite_conn_identity(
            conn,
            dfd,
            dir_path,
            db_filename,
            schema_name="main",
            expected_file_st=expected_file_st,
            new_fds=_diff_proc_fds(before_fds, after_fds),
            before_fds=before_fds,
        )
        return conn
    except BaseException:
        conn.close()
        raise


def _attach_verified_sqlite_ro(conn, dfd, dir_path, db_filename, schema_name="local"):
    db_p = Path(dir_path) / db_filename
    st_open = _check_safe_file_in_dir(dfd, db_filename, label=db_filename, display_path=db_p)
    if st_open is None:
        raise FileNotFoundError(f"{db_filename} not found at {db_p}")
    before_fds = _snapshot_proc_fds()
    conn.execute(f"ATTACH DATABASE ? AS {schema_name}", (_sqlite_ro_uri(db_p),))
    conn.execute(f"PRAGMA {schema_name}.schema_version").fetchone()
    after_fds = _snapshot_proc_fds()
    _verify_sqlite_conn_identity(
        conn,
        dfd,
        dir_path,
        db_filename,
        schema_name=schema_name,
        expected_file_st=st_open,
        new_fds=_diff_proc_fds(before_fds, after_fds),
        before_fds=before_fds,
    )


def _open_verified_upstream_ro(up_path, *, immutable=True, timeout=3.0):
    up = Path(up_path)
    st_expected = up.stat()
    if not stat.S_ISREG(st_expected.st_mode):
        raise OSError(f"refusing non-regular upstream.db: {up}")
    before_fds = _snapshot_proc_fds()
    conn = sqlite3.connect(_sqlite_ro_uri(up, immutable=immutable), uri=True, timeout=timeout)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA schema_version").fetchone()
        after_fds = _snapshot_proc_fds()
        new_fds = _diff_proc_fds(before_fds, after_fds)
        if new_fds is not None:
            exp_key = (st_expected.st_dev, st_expected.st_ino)
            found_new = False
            for sdev, sino, smode, lnk in new_fds.values():
                if not stat.S_ISREG(smode):
                    continue
                if lnk.endswith(" (deleted)"):
                    raise OSError(f"SQLite opened deleted file descriptor for {up.name}: {lnk}")
                if (sdev, sino) == exp_key:
                    found_new = True
                else:
                    raise OSError(f"SQLite descriptor mismatch for {up}: {lnk or (sdev, sino)}")
            if not found_new:
                raise OSError(f"SQLite descriptor mismatch for {up}")
        return conn
    except BaseException:
        conn.close()
        raise


@contextmanager
def _acquire_dir_lock(dfd, dir_path, lock_name, label="lock"):
    lock_path = dir_path / lock_name
    for _ in range(3):
        try:
            lfd = _open_safe_file_in_dir(
                dfd,
                lock_name,
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                mode=0o600,
                label=label,
                display_path=lock_path,
            )
            os.fchmod(lfd, 0o600)
        except FileExistsError:
            lfd = _open_safe_file_in_dir(
                dfd,
                lock_name,
                os.O_RDWR,
                mode=0o600,
                label=label,
                display_path=lock_path,
            )
        fh = os.fdopen(lfd, "a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            st_fd = os.fstat(fh.fileno())
            st_dir = _check_safe_file_in_dir(dfd, lock_name, label=label, display_path=lock_path)
            if st_dir is not None and (st_fd.st_dev, st_fd.st_ino) == (st_dir.st_dev, st_dir.st_ino):
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
    raise OSError(f"lock file replaced while acquiring {label}: {lock_path}")


@contextmanager
def _advisory_lock_file(lock_path, label="lock", create_mode=0o700):
    lp = Path(lock_path)
    with _open_safe_dir_fd(lp.parent, label=f"{label} directory", create=True, mode=create_mode) as dfd:
        with _acquire_dir_lock(dfd, lp.parent, lp.name, label=label):
            yield dfd


@contextmanager
def _local_lock(ldir):
    with _open_safe_dir_fd(ldir, label="local directory", create=True, mode=0o700) as dfd:
        with _acquire_dir_lock(dfd, ldir, "local.lock", label="local lock"):
            yield


def _validate_local_record(rec):
    if not isinstance(rec, dict):
        return False
    rid = rec.get("id")
    kind = rec.get("kind")
    title = rec.get("title")
    body = rec.get("body")
    if (
        not isinstance(rid, str)
        or not rid
        or not _is_valid_utf8(rid)
        or kind not in LOCAL_KINDS
        or not isinstance(title, str)
        or not _is_valid_utf8(title)
        or not isinstance(body, str)
        or not _is_valid_utf8(body)
    ):
        return False
    for opt_key in ("summary", "supersedes", "source_slug", "relation", "created_at", "updated_at"):
        val = rec.get(opt_key)
        if val is not None and (not isinstance(val, str) or not _is_valid_utf8(val)):
            return False
    rel = rec.get("relation")
    if rel is not None and rel not in VALID_RELATIONS:
        return False
    tags = rec.get("tags")
    if tags is not None:
        if isinstance(tags, str):
            if not _is_valid_utf8(tags):
                return False
        elif isinstance(tags, list):
            if not all(isinstance(t, str) and _is_valid_utf8(t) for t in tags):
                return False
        else:
            return False
    if "active" in rec and not isinstance(rec["active"], bool):
        return False
    return True


def _read_safe_jsonl_and_sha256(jsonl_path):
    with _open_safe_dir_fd(jsonl_path.parent, label="local directory", create=False) as dfd:
        fd = _open_safe_file_in_dir(
            dfd,
            jsonl_path.name,
            os.O_RDONLY,
            label="legacy local.jsonl",
            display_path=jsonl_path,
        )
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
    return hashlib.sha256(raw).hexdigest(), raw.decode("utf-8", errors="replace")


def _parse_local_jsonl_text(text, jsonl_path):
    records = {}
    phys_lines = [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]
    for line_no, line in enumerate(phys_lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, ValueError, RecursionError):
            _warn(f"warning: skipping corrupt JSON at {jsonl_path}:{line_no}")
            continue
        if not _validate_local_record(rec):
            _warn(f"warning: skipping invalid local entry at {jsonl_path}:{line_no}")
            continue
        rid = rec["id"]
        if rid in records:
            del records[rid]
        records[rid] = rec
    return records


def load_local_jsonl(jsonl_path):
    """Replay legacy append-only local.jsonl into {id: latest_record}, skipping corrupt entries."""
    if _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is None:
        return {}
    _, text = _read_safe_jsonl_and_sha256(jsonl_path)
    return _parse_local_jsonl_text(text, jsonl_path)


def _encode_single_tag(raw_tag):
    t = str(raw_tag).strip()
    if not t:
        return ""
    if t.startswith("import-file:"):
        fname = t[len("import-file:"):]
        return f"import-file:{urllib.parse.quote(fname, safe='A-Za-z0-9._-')}"
    return t.lower()


def _decode_single_tag(raw_tag):
    t = str(raw_tag)
    if t.startswith("import-file:"):
        return "import-file:" + urllib.parse.unquote(t[len("import-file:"):])
    return t


def _normalize_tags(tags_val):
    if isinstance(tags_val, list):
        return " ".join(tok for tok in (_encode_single_tag(t) for t in tags_val) if tok)
    return " ".join(
        tok
        for tok in (_encode_single_tag(t) for t in re.split(r"[\s,]+", str(tags_val or "")))
        if tok
    )


def _tags_to_list(tags_val):
    if isinstance(tags_val, list):
        return [str(t) for t in tags_val if str(t)]
    return [_decode_single_tag(t) for t in str(tags_val or "").split() if t]


BASE_LOCAL_ENTRY_COLS = {
    "id",
    "kind",
    "title",
    "summary",
    "body",
    "tags",
    "supersedes",
    "created_at",
    "updated_at",
    "active",
}

REQUIRED_LOCAL_ENTRY_COLS = BASE_LOCAL_ENTRY_COLS | {"source_slug", "relation"}

REQUIRED_LOCAL_FTS_COLS = {
    "title",
    "summary",
    "supersedes",
    "tags",
    "body",
    "entry_id",
}


_CURRENT_KIND_CHECK = "check(kind in('override','device','env','logbook'))"
_LEGACY_KIND_CHECK = "check(kind in('override','device','logbook'))"
_RELATION_CHECK = "check(relation in('','override','clone','note'))"
_ALLOWED_LOCAL_TABLES = {
    "local_meta",
    "local_entries",
    "local_fts",
    "local_fts_data",
    "local_fts_idx",
    "local_fts_docsize",
    "local_fts_config",
    "local_fts_content",
    "sqlite_stat1",
    "sqlite_stat2",
    "sqlite_stat3",
    "sqlite_stat4",
}
_ALLOWED_LOCAL_INDEXES = {"idx_local_kind_active", "idx_local_source_slug"}
_EXPECTED_LOCAL_KIND_IDX_NORM = "create index idx_local_kind_active on local_entries(kind,active)"
_EXPECTED_LOCAL_SOURCE_IDX_NORM = "create index idx_local_source_slug on local_entries(source_slug)"


def _norm_index_sql(sql_text):
    normed = _norm_sql(sql_text)
    return re.sub(r'"([A-Za-z_][A-Za-z0-9_]*)"', r"\1", normed)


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


def _split_sql_clauses(inner_sql):
    clauses = []
    cur = []
    depth = 0
    quote = None
    i = 0
    n = len(inner_sql)
    while i < n:
        ch = inner_sql[i]
        if quote is not None:
            cur.append(ch)
            if ch == quote:
                if i + 1 < n and inner_sql[i + 1] == quote:
                    cur.append(inner_sql[i + 1])
                    i += 1
                else:
                    quote = None
        else:
            if ch in ("'", '"'):
                quote = ch
                cur.append(ch)
            elif ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return None
                cur.append(ch)
            elif ch == "," and depth == 0:
                part = "".join(cur).strip()
                if not part:
                    return None
                clauses.append(part)
                cur = []
                i += 1
                continue
            else:
                cur.append(ch)
        i += 1
    if depth != 0 or quote is not None:
        return None
    tail = "".join(cur).strip()
    if not tail:
        return None
    clauses.append(tail)
    return clauses


def _validate_local_entries_ddl(ent_sql, tinfo):
    cols = {r[1]: r for r in tinfo}
    col_names = set(cols.keys())
    if not BASE_LOCAL_ENTRY_COLS.issubset(col_names) or not col_names.issubset(REQUIRED_LOCAL_ENTRY_COLS):
        return False, False, False
    pk_cols = [r[1] for r in sorted(tinfo, key=lambda row: row[5]) if r[5] > 0]
    if pk_cols != ["id"]:
        return False, False, False

    norm_ent = _norm_sql(ent_sql)
    matched_prefix = next(
        (p for p in ('create table "local_entries"(', "create table local_entries(") if norm_ent.startswith(p)),
        None,
    )
    if matched_prefix is None or not norm_ent.endswith(")"):
        return False, False, False
    clauses = _split_sql_clauses(norm_ent[len(matched_prefix):-1])
    if not clauses:
        return False, False, False

    allowed_col_defs = {
        "id": {"id text primary key", "id text not null primary key", "id text"},
        "kind": {
            f"kind text not null {_CURRENT_KIND_CHECK}",
            f"kind text not null {_LEGACY_KIND_CHECK}",
        },
        "title": {"title text not null"},
        "summary": {"summary text"},
        "body": {"body text not null"},
        "tags": {"tags text"},
        "supersedes": {"supersedes text"},
        "source_slug": {"source_slug text not null default ''"},
        "relation": {
            f"relation text not null default '' {_RELATION_CHECK}",
            "relation text not null default ''",
        },
        "created_at": {"created_at text not null"},
        "updated_at": {"updated_at text not null"},
        "active": {"active integer not null default 1", "active integer default 1"},
    }
    seen_cols = set()
    has_pk_clause = False
    has_current_kind = False
    has_rel_check = False
    for clause in clauses:
        if clause == "primary key(id)":
            if has_pk_clause:
                return False, False, False
            has_pk_clause = True
            continue
        col_name = clause.split(" ", 1)[0]
        if col_name not in allowed_col_defs or col_name in seen_cols:
            return False, False, False
        if clause not in allowed_col_defs[col_name]:
            return False, False, False
        seen_cols.add(col_name)
        if col_name == "kind":
            has_current_kind = clause == f"kind text not null {_CURRENT_KIND_CHECK}"
        elif col_name == "relation":
            has_rel_check = clause == f"relation text not null default '' {_RELATION_CHECK}"
    if seen_cols != col_names:
        return False, False, False
    return True, has_current_kind, has_rel_check


def _validate_local_meta_ddl(meta_sql, meta_info):
    meta_cols = {r[1]: r for r in meta_info}
    meta_pk = [r[1] for r in sorted(meta_info, key=lambda row: row[5]) if r[5] > 0]
    if set(meta_cols.keys()) != {"key", "value"} or meta_pk != ["key"]:
        return False
    norm_meta = _norm_sql(meta_sql)
    matched_prefix = next(
        (p for p in ('create table "local_meta"(', "create table local_meta(") if norm_meta.startswith(p)),
        None,
    )
    if matched_prefix is None or not norm_meta.endswith(")"):
        return False
    clauses = _split_sql_clauses(norm_meta[len(matched_prefix):-1])
    if not clauses:
        return False
    allowed_clauses = {
        "key text primary key",
        "key text not null primary key",
        "key text",
        "value text not null",
        "primary key(key)",
    }
    seen_cols = set()
    has_pk_clause = False
    for clause in clauses:
        if clause == "primary key(key)":
            if has_pk_clause:
                return False
            has_pk_clause = True
            continue
        if clause not in allowed_clauses:
            return False
        col_name = clause.split(" ", 1)[0]
        if col_name in seen_cols:
            return False
        seen_cols.add(col_name)
    return seen_cols == {"key", "value"}


def _is_local_fts_desynced(conn):
    try:
        qc_rows = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
        if qc_rows != [("ok",)]:
            return any(
                ("local_fts" in str(r[0]) or "fts5" in str(r[0]).lower())
                for r in qc_rows
            )
        fts_count = conn.execute("SELECT count(*) FROM local_fts").fetchone()[0]
        active_count = conn.execute("SELECT count(*) FROM local_entries WHERE active = 1").fetchone()[0]
        if fts_count != active_count:
            return True
        if conn.execute(
            "SELECT 1 FROM local_entries e "
            "LEFT JOIN local_fts f ON f.rowid = e.rowid AND f.entry_id = e.id "
            "WHERE e.active = 1 AND f.rowid IS NULL LIMIT 1"
        ).fetchone() is not None:
            return True
        if conn.execute(
            "SELECT rowid, id, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body "
            "FROM local_entries WHERE active = 1 "
            "EXCEPT "
            "SELECT rowid, entry_id, COALESCE(title, ''), COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), COALESCE(body, '') "
            "FROM local_fts LIMIT 1"
        ).fetchone() is not None:
            return True
        if conn.execute(
            "SELECT rowid, entry_id, COALESCE(title, ''), COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), COALESCE(body, '') "
            "FROM local_fts "
            "EXCEPT "
            "SELECT rowid, id, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body "
            "FROM local_entries WHERE active = 1 LIMIT 1"
        ).fetchone() is not None:
            return True

        tok_ready = False
        try:
            conn.execute("CREATE VIRTUAL TABLE temp._v_local_vocab USING fts5vocab(main, local_fts, instance)")
            v_probe = conn.execute("SELECT term, doc FROM temp._v_local_vocab LIMIT 1").fetchone()
            if v_probe is not None:
                q_term = '"' + str(v_probe[0]).replace('"', '""') + '"'
                hit = conn.execute(
                    "SELECT rowid, bm25(local_fts) FROM local_fts WHERE local_fts MATCH ? AND rowid = ? LIMIT 1",
                    (q_term, v_probe[1]),
                ).fetchone()
                if hit is None:
                    return True
            else:
                conn.execute(
                    "SELECT entry_id, bm25(local_fts) FROM local_fts WHERE local_fts MATCH 'probe' LIMIT 1"
                ).fetchall()

            text_cols = ("title", "summary", "supersedes", "tags", "body")
            union_parts = [
                f"SELECT rowid, {col} FROM local_fts "
                f"WHERE COALESCE({col}, '') != '' "
                f"AND rowid NOT IN (SELECT DISTINCT doc FROM temp._v_local_vocab WHERE col = '{col}')"
                for col in text_cols
            ]
            missing_rows = conn.execute(" UNION ALL ".join(union_parts)).fetchall()
            if missing_rows:
                conn.execute(
                    'CREATE VIRTUAL TABLE temp._v_local_tok USING fts5(txt, tokenize="unicode61 remove_diacritics 2")'
                )
                conn.execute("CREATE VIRTUAL TABLE temp._v_local_tok_v USING fts5vocab(temp, _v_local_tok, row)")
                tok_ready = True
                for _rowid_val, txt_val in missing_rows:
                    if not isinstance(txt_val, str):
                        return True
                    conn.execute("DELETE FROM temp._v_local_tok")
                    conn.execute("INSERT INTO temp._v_local_tok(txt) VALUES (?)", (txt_val,))
                    if conn.execute("SELECT 1 FROM temp._v_local_tok_v LIMIT 1").fetchone() is not None:
                        return True
        finally:
            for tmp_tbl in ("_v_local_tok_v", "_v_local_tok", "_v_local_vocab"):
                if tmp_tbl in ("_v_local_tok_v", "_v_local_tok") and not tok_ready:
                    continue
                try:
                    conn.execute(f"DROP TABLE IF EXISTS temp.{tmp_tbl}")
                except sqlite3.Error:
                    pass
    except sqlite3.Error:
        return True
    return False


def _is_legacy_jsonl_cache_meta(meta_rows, cols=None):
    if meta_rows.get(LOCAL_STORAGE_MODE_KEY) == LOCAL_STORAGE_MODE_VALUE or "imported_jsonl_sha256" in meta_rows:
        return False
    if meta_rows.get(LOCAL_STORAGE_MODE_KEY) == "jsonl-cache":
        return True
    if "jsonl_size" in meta_rows or "jsonl_mtime_ns" in meta_rows:
        if cols is None or not REQUIRED_LOCAL_ENTRY_COLS.issubset(cols):
            return True
    return False


def _inspect_local_db_conn(conn):
    master_rows = conn.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger')"
    ).fetchall()
    if not master_rows:
        return "initializing", {}
    master = {}
    for name, mtype, msql in master_rows:
        if mtype in ("view", "trigger"):
            return "invalid", {}
        if mtype == "table" and name not in _ALLOWED_LOCAL_TABLES:
            return "invalid", {}
        if mtype == "index":
            if name.startswith("sqlite_autoindex_"):
                pass
            elif name == "idx_local_kind_active":
                if _norm_index_sql(msql) != _EXPECTED_LOCAL_KIND_IDX_NORM:
                    return "invalid", {}
            elif name == "idx_local_source_slug":
                if _norm_index_sql(msql) != _EXPECTED_LOCAL_SOURCE_IDX_NORM:
                    return "invalid", {}
            else:
                return "invalid", {}
        master[name] = (mtype, msql or "")
    ent = master.get("local_entries")
    if not ent or ent[0] != "table":
        return "invalid", {}
    tinfo = conn.execute("PRAGMA table_info(local_entries)").fetchall()
    valid_ddl, has_current_kind, has_rel_check = _validate_local_entries_ddl(ent[1], tinfo)
    if not valid_ddl:
        return "invalid", {}
    cols = {r[1] for r in tinfo}

    meta_rows = {}
    has_meta = "local_meta" in master
    if has_meta:
        if master["local_meta"][0] != "table":
            return "invalid", {}
        meta_info = conn.execute("PRAGMA table_info(local_meta)").fetchall()
        if not _validate_local_meta_ddl(master["local_meta"][1], meta_info):
            return "invalid", {}
        try:
            meta_rows = dict(conn.execute("SELECT key, value FROM local_meta").fetchall())
        except (sqlite3.Error, UnicodeDecodeError):
            return "corrupt", {}
        sv = meta_rows.get("schema_version")
        if sv is not None and sv not in ("1", LOCAL_SCHEMA_VERSION):
            return "invalid", {}
        sm = meta_rows.get(LOCAL_STORAGE_MODE_KEY)
        if sm is not None and sm not in (LOCAL_STORAGE_MODE_VALUE, "jsonl-cache"):
            return "invalid", {}

    try:
        if [tuple(r) for r in conn.execute("PRAGMA quick_check(local_entries)").fetchall()] != [("ok",)]:
            return "corrupt", meta_rows
        if has_meta and [tuple(r) for r in conn.execute("PRAGMA quick_check(local_meta)").fetchall()] != [("ok",)]:
            return "corrupt", meta_rows
        qc_all = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
        if qc_all != [("ok",)]:
            if not all(("local_fts" in str(r[0]) or "fts5" in str(r[0]).lower()) for r in qc_all):
                return "corrupt", meta_rows
        if conn.execute(
            "SELECT 1 FROM local_entries WHERE "
            "typeof(id) != 'text' OR typeof(kind) != 'text' OR typeof(title) != 'text' "
            "OR typeof(body) != 'text' OR typeof(created_at) != 'text' OR typeof(updated_at) != 'text' "
            "OR (summary IS NOT NULL AND typeof(summary) != 'text') "
            "OR (tags IS NOT NULL AND typeof(tags) != 'text') "
            "OR (supersedes IS NOT NULL AND typeof(supersedes) != 'text') "
            "OR typeof(active) != 'integer' OR active NOT IN (0, 1) "
            "OR kind NOT IN ('override', 'device', 'env', 'logbook') "
            "LIMIT 1"
        ).fetchone() is not None:
            return "corrupt", meta_rows
        if "relation" in cols and conn.execute(
            "SELECT 1 FROM local_entries WHERE typeof(relation) != 'text' LIMIT 1"
        ).fetchone() is not None:
            return "corrupt", meta_rows
        if has_rel_check and conn.execute(
            "SELECT 1 FROM local_entries WHERE relation NOT IN ('', 'override', 'clone', 'note') LIMIT 1"
        ).fetchone() is not None:
            return "corrupt", meta_rows
        if "source_slug" in cols and conn.execute(
            "SELECT 1 FROM local_entries WHERE typeof(source_slug) != 'text' LIMIT 1"
        ).fetchone() is not None:
            return "corrupt", meta_rows
        if has_meta and conn.execute(
            "SELECT 1 FROM local_meta WHERE typeof(key) != 'text' OR typeof(value) != 'text' LIMIT 1"
        ).fetchone() is not None:
            return "corrupt", meta_rows
        local_cols = [c for c in ("id", "kind", "title", "summary", "body", "tags", "supersedes") if c in cols]
        for opt_c in ("source_slug", "relation"):
            if opt_c in cols:
                local_cols.append(opt_c)
        local_cols.extend(["created_at", "updated_at"])
        for _ in conn.execute(f"SELECT {', '.join(local_cols)} FROM local_entries"):
            pass
        if has_meta:
            for _ in conn.execute("SELECT key, value FROM local_meta"):
                pass
    except (sqlite3.Error, UnicodeDecodeError):
        return "corrupt", meta_rows

    has_fts = "local_fts" in master
    fts_desynced = True
    if has_fts:
        if master["local_fts"][0] != "table":
            return "invalid", {}
        if _norm_sql(master["local_fts"][1]) != _norm_sql(LOCAL_FTS_SQL):
            return "invalid", {}
        fts_cols = {r[1] for r in conn.execute("PRAGMA table_info(local_fts)").fetchall()}
        if fts_cols != REQUIRED_LOCAL_FTS_COLS:
            return "invalid", {}
        conn.execute("SELECT entry_id FROM local_fts WHERE local_fts MATCH 'probe' LIMIT 0")
        fts_desynced = _is_local_fts_desynced(conn)

    if _is_legacy_jsonl_cache_meta(meta_rows, cols):
        return "legacy_cache", meta_rows

    needs_rebuild = not (
        has_current_kind
        and REQUIRED_LOCAL_ENTRY_COLS.issubset(cols)
        and has_rel_check
    )
    if needs_rebuild:
        return "needs_rebuild", meta_rows
    needs_upgrade = not (
        has_meta
        and has_fts
        and not fts_desynced
        and "idx_local_kind_active" in master
        and "idx_local_source_slug" in master
        and meta_rows.get("schema_version") == LOCAL_SCHEMA_VERSION
        and meta_rows.get(LOCAL_FTS_SYNCED_KEY) == "1"
        and meta_rows.get(LOCAL_STORAGE_MODE_KEY) == LOCAL_STORAGE_MODE_VALUE
    )
    return ("needs_upgrade" if needs_upgrade else "ok"), meta_rows


def _migrate_local_schema_tx(conn, status, meta_rows):
    master = {
        r[0]: (r[1], r[2] or "")
        for r in conn.execute(
            "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger')"
        ).fetchall()
    }
    had_entries = "local_entries" in master
    had_fts = "local_fts" in master
    prev_sv = meta_rows.get("schema_version")
    prev_synced = meta_rows.get(LOCAL_FTS_SYNCED_KEY)

    conn.execute(LOCAL_META_SQL)
    rebuilt_entries = False
    if status == "legacy_cache":
        if had_fts:
            conn.execute("DROP TABLE local_fts")
            had_fts = False
        conn.execute("DROP TABLE local_entries")
        conn.execute(LOCAL_ENTRIES_SQL)
        conn.execute("SAVEPOINT env_check")
        conn.execute(
            "INSERT INTO local_entries(id, kind, title, body, created_at, updated_at, active) "
            "VALUES ('__migration_env_probe__', 'env', 'probe', 'probe', "
            "'1970-01-01T00:00:00Z', '1970-01-01T00:00:00Z', 0)"
        )
        conn.execute("ROLLBACK TO SAVEPOINT env_check")
        conn.execute("RELEASE SAVEPOINT env_check")
        rebuilt_entries = True
    elif not had_entries:
        conn.execute(LOCAL_ENTRIES_SQL)
        conn.execute("SAVEPOINT env_check")
        conn.execute(
            "INSERT INTO local_entries(id, kind, title, body, created_at, updated_at, active) "
            "VALUES ('__migration_env_probe__', 'env', 'probe', 'probe', "
            "'1970-01-01T00:00:00Z', '1970-01-01T00:00:00Z', 0)"
        )
        conn.execute("ROLLBACK TO SAVEPOINT env_check")
        conn.execute("RELEASE SAVEPOINT env_check")
    elif status == "needs_rebuild":
        cols = {r[1] for r in conn.execute("PRAGMA table_info(local_entries)").fetchall()}
        ss_expr = "COALESCE(source_slug, '')" if "source_slug" in cols else "''"
        rel_expr = (
            "CASE WHEN relation IN ('', 'override', 'clone', 'note') THEN relation ELSE '' END"
            if "relation" in cols
            else "''"
        )
        new_table_sql = LOCAL_ENTRIES_SQL.replace(
            "CREATE TABLE IF NOT EXISTS local_entries",
            "CREATE TABLE local_entries_new",
            1,
        )
        conn.execute(new_table_sql)
        conn.execute("SAVEPOINT env_check")
        conn.execute(
            "INSERT INTO local_entries_new(id, kind, title, body, created_at, updated_at, active) "
            "VALUES ('__migration_env_probe__', 'env', 'probe', 'probe', "
            "'1970-01-01T00:00:00Z', '1970-01-01T00:00:00Z', 0)"
        )
        conn.execute("ROLLBACK TO SAVEPOINT env_check")
        conn.execute("RELEASE SAVEPOINT env_check")
        conn.execute(
            f"""INSERT INTO local_entries_new(
                rowid, id, kind, title, summary, body, tags, supersedes,
                source_slug, relation, created_at, updated_at, active
            )
            SELECT rowid, id, kind, title, summary, body, tags, supersedes,
                   {ss_expr}, {rel_expr}, created_at, updated_at, active
            FROM local_entries ORDER BY rowid ASC"""
        )
        conn.execute("DROP TABLE local_entries")
        conn.execute("ALTER TABLE local_entries_new RENAME TO local_entries")
        rebuilt_entries = True

    conn.execute(LOCAL_ENTRIES_IDX_SQL)
    conn.execute(LOCAL_SOURCE_IDX_SQL)

    fts_desynced = True
    if had_fts and not rebuilt_entries:
        fts_desynced = _is_local_fts_desynced(conn)

    if not had_fts or rebuilt_entries or prev_sv != LOCAL_SCHEMA_VERSION or prev_synced != "1" or fts_desynced:
        if had_fts:
            conn.execute("DROP TABLE local_fts")
        conn.execute(LOCAL_FTS_SQL)
        conn.execute(
            """INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
            SELECT rowid, title, COALESCE(summary, ''), COALESCE(supersedes, ''),
                   COALESCE(tags, ''), body, id
            FROM local_entries WHERE active = 1 ORDER BY rowid ASC"""
        )

    conn.execute("DELETE FROM local_meta WHERE key IN ('jsonl_size', 'jsonl_mtime_ns')")
    conn.execute(
        "INSERT INTO local_meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (LOCAL_SCHEMA_VERSION,),
    )
    conn.execute(
        "INSERT INTO local_meta(key, value) VALUES (?, '1') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (LOCAL_FTS_SYNCED_KEY,),
    )
    conn.execute(
        "INSERT INTO local_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (LOCAL_STORAGE_MODE_KEY, LOCAL_STORAGE_MODE_VALUE),
    )
    qc_post = [tuple(r) for r in conn.execute("PRAGMA quick_check").fetchall()]
    if qc_post != [("ok",)]:
        raise sqlite3.DatabaseError(f"local.db failed PRAGMA quick_check after migration: {qc_post!r}")


def _check_local_db_links(ldir):
    _check_safe_dir(ldir, label="local directory")
    for fname in ("local.db", "local.db-wal", "local.db-shm", "local.db-journal"):
        _check_safe_regular_file(ldir / fname, label=fname, allow_missing=True)


def _resolve_current_pack_id_for_ownership(meta=None):
    if meta:
        try:
            return _resolve_pack_info(meta)["pack_id"]
        except ValueError:
            pass
    up = upstream_db_path()
    up_meta = _read_upstream_meta_ro(up) if up.is_file() else {}
    return _resolve_pack_info(up_meta)["pack_id"]


def _assert_local_db_ownership(ldir, meta=None):
    reg_path = registry_db_path()
    if _check_safe_regular_file(reg_path, label="registry.db", allow_missing=True) is None:
        return
    ldb = Path(ldir) / "local.db"
    _assert_distinct_db_paths([("local_db", ldb), ("registry_db", reg_path)])
    current_id = _resolve_current_pack_id_for_ownership(meta)
    conn = _open_verified_sqlite_ro(reg_path, label="registry.db", dir_label="registry directory", timeout=3.0)
    try:
        _validate_registry_conn(conn, reg_path)
        for rid, r_up, r_loc in conn.execute("SELECT id, upstream_db, local_db FROM packs").fetchall():
            if not isinstance(rid, str) or not isinstance(r_up, str) or not isinstance(r_loc, str):
                raise ValueError("registry.db contains non-text pack entry")
            if rid == current_id:
                continue
            pair = [("local_db", ldb), ("registry_db", reg_path)]
            if r_loc:
                if not os.path.isabs(r_loc):
                    raise ValueError(
                        f"registry.db entry {rid!r} has relative local_db {r_loc!r}; re-register pack first"
                    )
                pair.append((f"registered_local:{rid}", Path(r_loc)))
            if r_up:
                if not os.path.isabs(r_up):
                    raise ValueError(
                        f"registry.db entry {rid!r} has relative upstream_db {r_up!r}; re-register pack first"
                    )
                pair.append((f"registered_upstream:{rid}", Path(r_up)))
            _assert_distinct_db_paths(pair)
    finally:
        conn.close()


@contextmanager
def _local_db_tx_locked(ldir, meta=None):
    """Open local.db inside an existing _local_lock(ldir) in a single atomic transaction."""
    ldir = Path(ldir)
    _assert_local_db_ownership(ldir, meta=meta)
    _assert_distinct_db_paths([
        ("upstream_db", upstream_db_path()),
        ("local_db", ldir / "local.db"),
        ("registry_db", registry_db_path()),
    ])
    _check_local_db_links(ldir)
    db_path = ldir / "local.db"
    existed_nonempty = False
    with _open_safe_dir_fd(ldir, label="local directory", create=False) as dfd:
        dir_st = os.fstat(dfd)
        if (dir_st.st_mode & 0o077) != 0:
            os.fchmod(dfd, dir_st.st_mode & 0o700)
        for fname in ("local.db", "local.db-wal", "local.db-shm", "local.db-journal"):
            st_side = _check_safe_file_in_dir(dfd, fname, label=fname, display_path=ldir / fname)
            if st_side is not None and (st_side.st_mode & 0o077) != 0:
                sfd = _open_safe_file_in_dir(
                    dfd,
                    fname,
                    os.O_RDONLY,
                    mode=0o600,
                    label=fname,
                    display_path=ldir / fname,
                )
                try:
                    os.fchmod(sfd, st_side.st_mode & 0o600)
                finally:
                    os.close(sfd)
        try:
            fd = _open_safe_file_in_dir(
                dfd,
                "local.db",
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                mode=0o600,
                label="local.db",
                display_path=db_path,
            )
            os.fchmod(fd, 0o600)
            st_open = os.fstat(fd)
            os.close(fd)
        except FileExistsError:
            fd = _open_safe_file_in_dir(
                dfd,
                "local.db",
                os.O_RDWR,
                mode=0o600,
                label="local.db",
                display_path=db_path,
            )
            try:
                st_open = os.fstat(fd)
                if (st_open.st_mode & 0o077) != 0:
                    os.fchmod(fd, st_open.st_mode & 0o600)
                    st_open = os.fstat(fd)
            finally:
                os.close(fd)
            existed_nonempty = st_open.st_size > 0

        conn = _open_verified_sqlite_rw(dfd, ldir, "local.db", st_open, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            if existed_nonempty:
                status_pre, _ = _inspect_local_db_conn(conn)
                if status_pre in ("invalid", "corrupt"):
                    raise sqlite3.DatabaseError(f"local.db schema {status_pre} at {db_path}")
            conn.execute("PRAGMA journal_mode = WAL")
            for fname in ("local.db-wal", "local.db-shm", "local.db-journal"):
                st_wal = _check_safe_file_in_dir(dfd, fname, label=fname, display_path=ldir / fname)
                if st_wal is not None and (st_wal.st_mode & 0o077) != 0:
                    wfd = _open_safe_file_in_dir(
                        dfd,
                        fname,
                        os.O_RDONLY,
                        mode=0o600,
                        label=fname,
                        display_path=ldir / fname,
                    )
                    try:
                        os.fchmod(wfd, st_wal.st_mode & 0o600)
                    finally:
                        os.close(wfd)
            conn.execute("BEGIN IMMEDIATE")
            status, meta_rows = _inspect_local_db_conn(conn)
            if status in ("invalid", "corrupt"):
                raise sqlite3.DatabaseError(f"local.db schema {status} at {db_path}")
            if status != "ok":
                _migrate_local_schema_tx(conn, status, meta_rows)
            yield conn, db_path
            if conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()


def _sync_fts_row_by_rowid(conn, old_rowid, new_rowid, entry_id, title, summary, supersedes, tags_str, body, active):
    if old_rowid is not None:
        conn.execute("DELETE FROM local_fts WHERE rowid = ?", (old_rowid,))
    if active:
        conn.execute(
            """INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (new_rowid, title, summary, supersedes, tags_str, body, entry_id),
        )


def _load_auto_allocated_ids(conn):
    row = conn.execute("SELECT value FROM local_meta WHERE key = 'auto_allocated_ids'").fetchone()
    if not row or not row[0]:
        return set()
    try:
        parsed = json.loads(row[0])
    except (ValueError, TypeError, RecursionError):
        return set()
    if not isinstance(parsed, list):
        return set()
    return {x for x in parsed if isinstance(x, str)}


def _save_auto_allocated_ids(conn, auto_ids):
    conn.execute(
        "INSERT INTO local_meta(key, value) VALUES ('auto_allocated_ids', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (json.dumps(sorted(auto_ids)),),
    )


def _upsert_entries_tx(conn, entries, *, preserve_existing_id=False, preserve_verbatim=False):
    now = utc_now()
    auto_ids = _load_auto_allocated_ids(conn)
    auto_ids_dirty = False
    for entry in entries:
        kind = entry.get("kind")
        if kind not in LOCAL_KINDS:
            raise ValueError(f"invalid local record kind: {kind!r}")
        raw_id = entry.get("id")
        if not isinstance(raw_id, str) or not raw_id or not _is_valid_utf8(raw_id):
            raise ValueError(f"invalid local record id: {raw_id!r}")
        allow_existing = preserve_existing_id or bool(entry.get("_allow_existing_id"))
        prev_raw = conn.execute("SELECT rowid, * FROM local_entries WHERE id = ?", (raw_id,)).fetchone()
        if not (allow_existing and (preserve_existing_id or prev_raw is not None)):
            if raw_id != raw_id.strip() or _TERM_CTRL_SINGLE_RE.search(raw_id):
                raise ValueError(f"invalid local record id: {raw_id!r}")
        title = entry.get("title")
        body = entry.get("body")
        if not isinstance(title, str) or not _is_valid_utf8(title):
            raise ValueError(f"invalid local record title for {raw_id!r}")
        if not isinstance(body, str) or not _is_valid_utf8(body):
            raise ValueError(f"invalid local record body for {raw_id!r}")
        keep_ws = preserve_verbatim or bool(entry.get("_preserve_whitespace"))
        norm_title = title if keep_ws else title.strip()
        incoming_src = (
            entry["source_slug"].strip()
            if "source_slug" in entry and entry["source_slug"] is not None
            else None
        )
        incoming_rel = (
            entry["relation"].strip()
            if "relation" in entry and entry["relation"] is not None
            else None
        )
        if entry.get("_auto_id"):
            base_id = raw_id
            cmp_src = incoming_src or ""
            cmp_rel = incoming_rel or ""
            cand = None
            if kind != "logbook":
                like_escaped = (
                    base_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                )
                candidates = conn.execute(
                    "SELECT id FROM local_entries "
                    "WHERE kind = ? AND title = ? AND COALESCE(source_slug, '') = ? "
                    "AND COALESCE(relation, '') = ? AND (id = ? OR id LIKE ? ESCAPE '\\')",
                    (kind, norm_title or raw_id, cmp_src, cmp_rel, base_id, f"{like_escaped}-%"),
                ).fetchall()
                exact_match = None
                numbered_matches = []
                prefix_dash = f"{base_id}-"
                for row_c in candidates:
                    cid = row_c["id"]
                    if cid == base_id:
                        exact_match = cid
                        break
                    if cid.startswith(prefix_dash):
                        suffix_part = cid[len(prefix_dash) :]
                        if (
                            suffix_part.isascii()
                            and suffix_part.isdigit()
                            and not suffix_part.startswith("0")
                            and int(suffix_part) >= 2
                            and cid in auto_ids
                        ):
                            numbered_matches.append((int(suffix_part), cid))
                if exact_match is not None:
                    cand = exact_match
                elif numbered_matches:
                    numbered_matches.sort()
                    cand = numbered_matches[0][1]
            if cand is None:
                cand = base_id
                n = 2
                while conn.execute("SELECT 1 FROM local_entries WHERE id = ?", (cand,)).fetchone() is not None:
                    cand = f"{base_id}-{n}"
                    n += 1
            entry["id"] = cand
        rid = entry["id"]
        prev = conn.execute("SELECT rowid, * FROM local_entries WHERE id = ?", (rid,)).fetchone()
        if prev is not None and not entry.get("_allow_kind_change") and prev["kind"] != kind:
            raise ValueError(
                f"local:{rid} already exists as {prev['kind']}. Cannot overwrite as {kind}."
            )
        summary = (entry.get("summary") or "") if keep_ws else (entry.get("summary") or "").strip()
        body_clean = body if keep_ws else body.strip()
        if entry.get("_preserve_tags") and isinstance(entry.get("tags"), str):
            tags_str = entry["tags"]
        else:
            tags_str = _normalize_tags(entry.get("tags"))
        supersedes = (entry.get("supersedes") or "") if keep_ws else (entry.get("supersedes") or "").strip()
        source_slug = (
            entry["source_slug"].strip()
            if "source_slug" in entry and entry["source_slug"] is not None
            else (prev["source_slug"] if prev and "source_slug" in prev.keys() else "")
        )
        relation = (
            entry["relation"].strip()
            if "relation" in entry and entry["relation"] is not None
            else (prev["relation"] if prev and "relation" in prev.keys() else "")
        )
        if relation not in VALID_RELATIONS:
            raise ValueError(f"invalid relation: {relation!r}")
        for txt in (summary, body_clean, tags_str, supersedes, source_slug):
            if not _is_valid_utf8(txt):
                raise ValueError(f"invalid or non-UTF-8 local record: {rid!r}")
        created_at = (prev["created_at"] if prev else None) or entry.get("created_at") or now
        if preserve_verbatim:
            updated_at = entry.get("updated_at") or entry.get("created_at") or now
        else:
            updated_at = entry.get("updated_at") or now
        raw_active = entry.get("active", True)
        if isinstance(raw_active, bool):
            active = 1 if raw_active else 0
        elif isinstance(raw_active, int) and raw_active in (0, 1):
            active = raw_active
        else:
            raise ValueError(f"invalid active value for {rid!r}: {raw_active!r}")
        old_rowid = prev["rowid"] if prev is not None else None
        if prev is not None:
            conn.execute("DELETE FROM local_fts WHERE rowid = ?", (old_rowid,))
            conn.execute("DELETE FROM local_entries WHERE id = ?", (rid,))
        cur = conn.execute(
            """INSERT INTO local_entries(
                id, kind, title, summary, body, tags, supersedes,
                source_slug, relation, created_at, updated_at, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                rid, kind, norm_title or rid, summary, body_clean, tags_str, supersedes,
                source_slug, relation, created_at, updated_at, active,
            ),
        )
        new_rowid = cur.lastrowid
        _sync_fts_row_by_rowid(
            conn, None, new_rowid, rid, norm_title or rid, summary, supersedes, tags_str, body_clean, active
        )
        if entry.get("_auto_id"):
            if rid not in auto_ids:
                auto_ids.add(rid)
                auto_ids_dirty = True
        elif not entry.get("_preserve_auto_id") and rid in auto_ids:
            auto_ids.discard(rid)
            auto_ids_dirty = True
    if auto_ids_dirty:
        _save_auto_allocated_ids(conn, auto_ids)


def _inspect_local_db_detail(db_path):
    try:
        _check_safe_dir(db_path.parent, label="local directory")
        for fname in ("local.db", "local.db-wal", "local.db-shm", "local.db-journal"):
            st = _check_safe_regular_file(db_path.parent / fname, label=fname, allow_missing=True)
            if fname == "local.db" and st is None:
                return "missing", {}, ""
            if fname == "local.db" and st.st_size == 0:
                return "initializing", {}, "local.db is empty"
    except OSError as exc:
        return "invalid", {}, str(exc)
    conn = None
    try:
        conn = _open_verified_sqlite_ro(db_path, label="local.db", dir_label="local directory", timeout=2.0)
        status, meta_rows = _inspect_local_db_conn(conn)
        err = (
            "local.db is corrupt"
            if status == "corrupt"
            else ("local.db schema invalid" if status == "invalid" else "")
        )
        return status, meta_rows, err
    except (sqlite3.Error, OSError) as exc:
        return "invalid", {}, str(exc)
    finally:
        if conn is not None:
            conn.close()


def _inspect_local_db_ro(db_path):
    status, meta_rows, _ = _inspect_local_db_detail(db_path)
    return status, meta_rows


def _classify_existing_local_db_for_jsonl(db_path):
    """Return ('empty_or_legacy' | 'canonical_imported' | 'canonical_unmarked', meta_rows)."""
    if _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None:
        return "empty_or_legacy", {}
    if db_path.lstat().st_size == 0:
        return "empty_or_legacy", {}
    conn = _open_verified_sqlite_ro(db_path, label="local.db", dir_label="local directory", timeout=2.0)
    try:
        status, meta_rows = _inspect_local_db_conn(conn)
        if status in ("invalid", "corrupt"):
            raise sqlite3.DatabaseError(f"local.db {status} at {db_path}")
        if status in ("initializing", "legacy_cache"):
            return "empty_or_legacy", meta_rows
        if "imported_jsonl_sha256" in meta_rows:
            return "canonical_imported", meta_rows
        if meta_rows.get(LOCAL_STORAGE_MODE_KEY) == LOCAL_STORAGE_MODE_VALUE:
            return "canonical_unmarked", meta_rows
        entry_count = conn.execute("SELECT count(*) FROM local_entries").fetchone()[0]
        if entry_count == 0:
            return "empty_or_legacy", meta_rows
        return "canonical_unmarked", meta_rows
    finally:
        conn.close()


def _import_legacy_jsonl_locked(ldir, meta=None):
    _assert_local_db_ownership(ldir, meta=meta)
    jsonl_path = ldir / "local.jsonl"
    db_path = ldir / "local.db"
    if _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is None:
        return False
    j_sha, text = _read_safe_jsonl_and_sha256(jsonl_path)
    pre_status, pre_meta, pre_err = _inspect_local_db_detail(db_path)
    if pre_status in ("invalid", "corrupt"):
        raise sqlite3.DatabaseError(pre_err or f"local.db {pre_status} at {db_path}")
    cls, cls_meta = _classify_existing_local_db_for_jsonl(db_path)
    if cls == "canonical_imported":
        if cls_meta.get("imported_jsonl_sha256") != j_sha:
            _warn(
                f"warning: ignoring modified legacy local.jsonl ({jsonl_path}); "
                "local.db already imported a prior snapshot."
            )
        return False
    if cls == "canonical_unmarked":
        _warn(
            f"warning: ignoring legacy local.jsonl ({jsonl_path}); "
            "local.db already contains canonical SQLite entries."
        )
        if cls_meta.get(LOCAL_STORAGE_MODE_KEY) != LOCAL_STORAGE_MODE_VALUE:
            with _local_db_tx_locked(ldir, meta=meta):
                pass
        return False
    with _local_db_tx_locked(ldir, meta=meta) as (conn, _):
        records = _parse_local_jsonl_text(text, jsonl_path)
        conn.execute("DELETE FROM local_fts")
        conn.execute("DELETE FROM local_entries")
        _upsert_entries_tx(conn, records.values(), preserve_existing_id=True, preserve_verbatim=True)
        conn.execute("DELETE FROM local_meta WHERE key IN ('jsonl_size', 'jsonl_mtime_ns')")
        conn.execute(
            "INSERT INTO local_meta(key, value) VALUES ('imported_jsonl_sha256', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (j_sha,),
        )
        conn.execute(
            "INSERT INTO local_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (LOCAL_STORAGE_MODE_KEY, LOCAL_STORAGE_MODE_VALUE),
        )
    return True


def _probe_local_db(meta=None, ldir=None):
    ldir = Path(ldir) if ldir else local_dir_path(meta)
    jsonl_path = ldir / "local.jsonl"
    db_path = ldir / "local.db"
    try:
        _assert_local_db_ownership(ldir, meta=meta)
        _assert_distinct_db_paths([
            ("upstream_db", upstream_db_path()),
            ("local_db", db_path),
            ("registry_db", registry_db_path()),
        ])
        _check_safe_dir(ldir, label="local directory")
        db_st = _check_safe_regular_file(db_path, label="local.db", allow_missing=True)
        jsonl_st = _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        return None, "error", _s1(_redact_url_credentials(str(exc)))

    if db_st is None and jsonl_st is None:
        return None, "missing", ""

    try:
        if db_st is not None:
            status, meta_rows, detail = _inspect_local_db_detail(db_path)
            if status == "ok":
                if jsonl_st is None:
                    return db_path, "ok", ""
                j_sha, _ = _read_safe_jsonl_and_sha256(jsonl_path)
                if "imported_jsonl_sha256" in meta_rows:
                    if meta_rows["imported_jsonl_sha256"] != j_sha:
                        _warn(
                            f"warning: ignoring modified legacy local.jsonl ({jsonl_path}); "
                            "local.db already imported a prior snapshot."
                        )
                    return db_path, "ok", ""
                if meta_rows.get(LOCAL_STORAGE_MODE_KEY) == LOCAL_STORAGE_MODE_VALUE:
                    _warn(
                        f"warning: ignoring legacy local.jsonl ({jsonl_path}); "
                        "local.db already contains canonical SQLite entries."
                    )
                    return db_path, "ok", ""
        with _local_lock(ldir):
            status, meta_rows, detail = _inspect_local_db_detail(db_path)
            if status in ("invalid", "corrupt"):
                return None, status, detail or f"local.db {status} at {db_path}"
            jsonl_st_locked = _check_safe_regular_file(
                jsonl_path, label="legacy local.jsonl", allow_missing=True
            )
            if jsonl_st_locked is None and status == "legacy_cache":
                return None, "missing", ""
            if status == "initializing" and jsonl_st_locked is None:
                return None, "invalid", f"local.db schema incomplete at {db_path}"
            if jsonl_st_locked is not None:
                _import_legacy_jsonl_locked(ldir, meta=meta)
                status2, _, detail2 = _inspect_local_db_detail(db_path)
                if status2 in ("invalid", "corrupt"):
                    return None, status2, detail2 or f"local.db {status2} at {db_path}"
                if status2 in ("needs_upgrade", "needs_rebuild", "legacy_cache", "initializing"):
                    with _local_db_tx_locked(ldir, meta=meta):
                        pass
            elif status in ("needs_upgrade", "needs_rebuild", "initializing"):
                with _local_db_tx_locked(ldir, meta=meta):
                    pass
            post_status, _, post_detail = _inspect_local_db_detail(db_path)
            if post_status != "ok":
                fail_state = post_status if post_status in ("corrupt", "invalid") else "invalid"
                return None, fail_state, post_detail or f"local.db failed post-repair verification ({post_status}) at {db_path}"
        if _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is not None:
            return db_path, "ok", ""
        return None, "missing", ""
    except (OSError, sqlite3.Error, ValueError) as exc:
        return None, "error", str(exc)


def ensure_local_db(meta=None, ldir=None):
    try:
        ldir = Path(ldir) if ldir else local_dir_path(meta)
    except ValueError as exc:
        _warn(f"warning: failed to resolve local directory ({exc}). Local overrides could not be loaded.")
        return None
    db_path = ldir / "local.db"
    resolved, state, err = _probe_local_db(meta=meta, ldir=ldir)
    if state == "ok":
        return resolved
    if state == "missing":
        return None
    _warn(f"warning: failed to open local.db ({db_path}): {err}. Local overrides could not be loaded.")
    return None


def upsert_local_records(entries, meta=None, ldir=None):
    ldir = Path(ldir) if ldir else local_dir_path(meta)
    _assert_local_db_ownership(ldir, meta=meta)
    with _local_lock(ldir):
        if _check_safe_regular_file(ldir / "local.jsonl", label="legacy local.jsonl", allow_missing=True) is not None:
            _import_legacy_jsonl_locked(ldir, meta=meta)
        with _local_db_tx_locked(ldir, meta=meta) as (conn, db_path):
            _upsert_entries_tx(conn, entries)
        return db_path


def append_local_records(entries, meta=None, ldir=None):
    return upsert_local_records(entries, meta=meta, ldir=ldir)


def set_local_active(entry_id, active, meta=None, ldir=None, expected_kind=None):
    ldir = Path(ldir) if ldir else local_dir_path(meta)
    _assert_local_db_ownership(ldir, meta=meta)
    db_path = ldir / "local.db"
    jsonl_path = ldir / "local.jsonl"
    if (
        _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None
        and _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is None
    ):
        return False
    with _local_lock(ldir):
        if _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is not None:
            _import_legacy_jsonl_locked(ldir, meta=meta)
        if _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None:
            return False
        with _local_db_tx_locked(ldir, meta=meta) as (conn, _):
            row = conn.execute("SELECT rowid, * FROM local_entries WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                return False
            if expected_kind is not None and row["kind"] != expected_kind:
                raise ValueError(f"local:{entry_id} is {row['kind']}, not an {expected_kind}")
            act_val = 1 if active else 0
            conn.execute(
                "UPDATE local_entries SET active = ?, updated_at = ? WHERE id = ?",
                (act_val, utc_now(), entry_id),
            )
            _sync_fts_row_by_rowid(
                conn,
                row["rowid"],
                row["rowid"],
                row["id"],
                row["title"],
                row["summary"] or "",
                row["supersedes"] or "",
                row["tags"] or "",
                row["body"],
                act_val,
            )
            return True


def delete_local_entry(entry_id, meta=None, ldir=None):
    ldir = Path(ldir) if ldir else local_dir_path(meta)
    _assert_local_db_ownership(ldir, meta=meta)
    db_path = ldir / "local.db"
    jsonl_path = ldir / "local.jsonl"
    if (
        _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None
        and _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is None
    ):
        return False
    with _local_lock(ldir):
        if _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is not None:
            _import_legacy_jsonl_locked(ldir, meta=meta)
        if _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None:
            return False
        with _local_db_tx_locked(ldir, meta=meta) as (conn, _):
            row = conn.execute("SELECT rowid FROM local_entries WHERE id = ?", (entry_id,)).fetchone()
            if not row:
                return False
            old_rowid = row["rowid"]
            cur = conn.execute("DELETE FROM local_entries WHERE id = ?", (entry_id,))
            if conn.execute(
                "SELECT 1 FROM local_fts WHERE rowid = ? AND entry_id = ?", (old_rowid, entry_id)
            ).fetchone():
                conn.execute("DELETE FROM local_fts WHERE rowid = ?", (old_rowid,))
            else:
                conn.execute("DELETE FROM local_fts WHERE entry_id = ?", (entry_id,))
            if cur.rowcount > 0:
                auto_ids = _load_auto_allocated_ids(conn)
                if entry_id in auto_ids:
                    auto_ids.discard(entry_id)
                    _save_auto_allocated_ids(conn, auto_ids)
            return cur.rowcount > 0


def load_meta(conn):
    try:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {
            r[0]: r[1]
            for r in rows
            if isinstance(r[0], str) and isinstance(r[1], str)
        }
    except sqlite3.Error:
        return {}


def _meta_json(meta, key, default):
    raw = meta.get(key)
    if not raw:
        return default
    try:
        val = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return default
    if not isinstance(val, type(default)):
        return default
    return val


def _read_upstream_meta_ro(up_path=None):
    up = Path(up_path) if up_path else upstream_db_path()
    if not up.is_file():
        return {}
    try:
        conn = _open_verified_upstream_ro(up, immutable=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            return load_meta(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}


def _rendered_pack_identity():
    has_defaults = bool(DEFAULT_PACK_ID or DEFAULT_CLI_NAME or DEFAULT_LOCAL_DIR_NAME)
    mpath = SKILL_DIR.parent / ".skillpack-manifest.json"
    has_manifest = mpath.is_file()
    if not has_defaults and not has_manifest:
        return None
    exp_pack_id = DEFAULT_PACK_ID or ""
    exp_cli = DEFAULT_CLI_NAME or ""
    exp_skill = SKILL_DIR.name if (has_manifest or (SKILL_DIR / "SKILL.md").is_file()) else ""
    if has_manifest:
        try:
            mdata = _validate_manifest_data(json.loads(mpath.read_text(encoding="utf-8")), mpath)
            bc = mdata.get("build_config")
            if isinstance(bc, dict):
                pk = bc.get("pack")
                if not isinstance(pk, dict) and bc.get("pack_path"):
                    pp = Path(bc["pack_path"])
                    if pp.is_file():
                        pk = json.loads(pp.read_text(encoding="utf-8"))
                if isinstance(pk, dict):
                    if not exp_pack_id and isinstance(pk.get("pack_id"), str):
                        exp_pack_id = pk["pack_id"]
                    if not exp_cli and isinstance(pk.get("cli_name"), str):
                        exp_cli = pk["cli_name"]
                    if not exp_skill and isinstance(pk.get("skill_name"), str):
                        exp_skill = pk["skill_name"]
        except (OSError, ValueError, TypeError, RecursionError, json.JSONDecodeError):
            pass
    return {
        "pack_id": exp_pack_id,
        "cli_name": exp_cli,
        "skill_name": exp_skill,
    }


def _verify_rendered_upstream_identity(meta):
    ident = _rendered_pack_identity()
    if ident is None:
        return None
    info = _resolve_pack_info(meta)
    exp_pid = ident["pack_id"]
    exp_cli = ident["cli_name"]
    exp_skill = ident["skill_name"]
    if exp_pid:
        meta_pid = meta.get("pack_id") or ""
        if meta_pid != exp_pid:
            raise ValueError(
                f"upstream pack_id {meta_pid!r} does not match rendered pack_id {exp_pid!r}"
            )
    if exp_cli:
        meta_cli = meta.get("cli_name") or ""
        if meta_cli != exp_cli:
            raise ValueError(
                f"upstream cli_name {meta_cli!r} does not match rendered cli_name {exp_cli!r}"
            )
    if exp_skill:
        meta_skill = meta.get("skill_name") or ""
        if meta_skill != exp_skill:
            raise ValueError(
                f"upstream skill_name {meta_skill!r} does not match rendered skill_name {exp_skill!r}"
            )
    return info


def _read_pack_upstream_meta_or_die(up_path=None):
    try:
        up = Path(up_path) if up_path else upstream_db_path()
        if not up.is_file():
            return {}
        meta = _read_upstream_meta_validated(up, require_full_schema=False)
        _verify_rendered_upstream_identity(meta)
        return meta
    except (sqlite3.Error, OSError, ValueError) as exc:
        _die(str(exc))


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


def _validate_upstream_conn(
    conn, *, require_full_schema=False, expected_pack_id=None, allow_legacy_source_urls=False
):
    master_rows = conn.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')"
    ).fetchall()
    master = {}
    master_sql = {}
    for name, mtype, msql in master_rows:
        if mtype in ("view", "trigger"):
            raise sqlite3.DatabaseError(f"unexpected {mtype} {name!r} in upstream.db")
        if mtype == "table" and name not in _ALLOWED_UPSTREAM_TABLES:
            raise sqlite3.DatabaseError(f"unexpected table {name!r} in upstream.db")
        master[name] = mtype
        master_sql[name] = msql or ""
    if master.get("meta") != "table":
        raise sqlite3.DatabaseError("upstream.db missing meta table")
    meta_cols = {r[1] for r in conn.execute("PRAGMA table_info(meta)").fetchall()}
    if meta_cols != {"key", "value"}:
        raise sqlite3.DatabaseError("upstream.db meta table schema invalid")
    if conn.execute(
        "SELECT 1 FROM meta WHERE typeof(key) != 'text' OR typeof(value) != 'text' LIMIT 1"
    ).fetchone() is not None:
        raise sqlite3.DatabaseError("upstream.db meta contains non-text key or value")
    meta = {}
    try:
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
    except (sqlite3.OperationalError, UnicodeDecodeError) as exc:
        raise sqlite3.DatabaseError("upstream.db meta contains invalid UTF-8 text") from exc
    for k, v in meta_rows:
        if not isinstance(k, str) or not isinstance(v, str) or not _is_valid_utf8(k) or not _is_valid_utf8(v):
            raise sqlite3.DatabaseError(f"upstream.db meta contains non-text entry for {k!r}")
        meta[k] = v
    schema_ver = meta.get("schema_version")
    if schema_ver != EXPECTED_UPSTREAM_SCHEMA_VERSION:
        raise sqlite3.DatabaseError(
            f"unsupported upstream.db schema_version {schema_ver!r} "
            f"(expected {EXPECTED_UPSTREAM_SCHEMA_VERSION!r})"
        )
    if expected_pack_id is not None:
        meta_pid = meta.get("pack_id") or ""
        if not meta_pid or meta_pid != expected_pack_id:
            raise sqlite3.DatabaseError(
                f"upstream.db pack_id {meta.get('pack_id')!r} does not match expected {expected_pack_id!r}"
            )
    meta_repo = meta.get("upstream_repo") or ""
    if meta_repo and not REPO_RE.fullmatch(meta_repo):
        raise sqlite3.DatabaseError("upstream.db meta['upstream_repo'] is invalid")
    raw_commit = (meta.get("git_commit") or "").strip().lower()
    if raw_commit and not GIT_COMMIT_META_RE.fullmatch(raw_commit):
        raise sqlite3.DatabaseError("upstream.db meta['git_commit'] is invalid")
    if "git_commit" in meta:
        meta["git_commit"] = raw_commit
    if meta.get("expected_routers_json"):
        try:
            _validate_routers(json.loads(meta["expected_routers_json"]))
        except (ValueError, TypeError, RecursionError) as exc:
            raise sqlite3.DatabaseError("upstream.db meta['expected_routers_json'] is invalid") from exc
    for dict_key in ("aliases_json", "asset_hints_json"):
        if meta.get(dict_key):
            try:
                parsed_meta = json.loads(meta[dict_key])
            except (ValueError, TypeError, RecursionError) as exc:
                raise sqlite3.DatabaseError(f"upstream.db meta[{dict_key!r}] is invalid JSON") from exc
            if not isinstance(parsed_meta, dict) or not all(
                isinstance(mk, str) and isinstance(mv, str) for mk, mv in parsed_meta.items()
            ):
                raise sqlite3.DatabaseError(f"upstream.db meta[{dict_key!r}] must be a string map")
    for list_key in ("topic_aliases_json", "discover_probes_json"):
        if meta.get(list_key):
            try:
                parsed_meta = json.loads(meta[list_key])
            except (ValueError, TypeError, RecursionError) as exc:
                raise sqlite3.DatabaseError(f"upstream.db meta[{list_key!r}] is invalid JSON") from exc
            if not isinstance(parsed_meta, list) or not all(isinstance(mv, str) for mv in parsed_meta):
                raise sqlite3.DatabaseError(f"upstream.db meta[{list_key!r}] must be a string list")
    if meta.get("asset_companions_json"):
        try:
            parsed_meta = json.loads(meta["asset_companions_json"])
        except (ValueError, TypeError, RecursionError) as exc:
            raise sqlite3.DatabaseError("upstream.db meta['asset_companions_json'] is invalid JSON") from exc
        if not isinstance(parsed_meta, dict) or not all(
            isinstance(mk, str)
            and isinstance(mv, list)
            and all(isinstance(item, str) for item in mv)
            for mk, mv in parsed_meta.items()
        ):
            raise sqlite3.DatabaseError("upstream.db meta['asset_companions_json'] must be a map of string lists")

    def _check_table_utf8(table_name, cols_sql):
        try:
            for _ in conn.execute(f"SELECT {cols_sql} FROM {table_name}"):
                pass
        except (sqlite3.OperationalError, UnicodeDecodeError) as exc:
            raise sqlite3.DatabaseError(f"upstream.db {table_name} contains invalid UTF-8 text") from exc

    def _require_cols(table_name, required_cols):
        if master.get(table_name) != "table":
            raise sqlite3.DatabaseError(f"upstream.db missing {table_name} table")
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
        missing = sorted(required_cols - cols)
        if missing:
            raise sqlite3.DatabaseError(f"upstream.db {table_name} table missing columns: {missing}")

    tok_state = {"ready": False}

    def _check_fts_vocab_integrity(vocab_table, fts_table, id_col, text_cols):
        conn.execute(f"CREATE VIRTUAL TABLE temp.{vocab_table} USING fts5vocab(main, {fts_table}, instance)")
        v_probe = conn.execute(f"SELECT term, doc FROM temp.{vocab_table} LIMIT 1").fetchone()
        if v_probe is not None:
            q_term = '"' + str(v_probe[0]).replace('"', '""') + '"'
            hit = conn.execute(
                f"SELECT rowid, bm25({fts_table}) FROM {fts_table} WHERE {fts_table} MATCH ? AND rowid = ? LIMIT 1",
                (q_term, v_probe[1]),
            ).fetchone()
            if hit is None:
                raise sqlite3.DatabaseError(f"upstream.db {fts_table} MATCH probe failed for doc {v_probe[1]}")
        else:
            conn.execute(
                f"SELECT {id_col}, bm25({fts_table}) FROM {fts_table} WHERE {fts_table} MATCH 'probe' LIMIT 1"
            ).fetchall()

        union_parts = [
            f"SELECT rowid, {col} FROM {fts_table} "
            f"WHERE COALESCE({col}, '') != '' "
            f"AND rowid NOT IN (SELECT DISTINCT doc FROM temp.{vocab_table} WHERE col = '{col}')"
            for col in text_cols
        ]
        missing_rows = conn.execute(" UNION ALL ".join(union_parts)).fetchall()
        if not missing_rows:
            return
        if not tok_state["ready"]:
            conn.execute(
                'CREATE VIRTUAL TABLE temp._v_tok USING fts5(txt, tokenize="unicode61 remove_diacritics 2")'
            )
            conn.execute("CREATE VIRTUAL TABLE temp._v_tok_v USING fts5vocab(temp, _v_tok, row)")
            tok_state["ready"] = True
        for rowid_val, txt_val in missing_rows:
            if not isinstance(txt_val, str):
                raise sqlite3.DatabaseError(f"upstream.db {fts_table} contains non-text data at rowid {rowid_val}")
            conn.execute("DELETE FROM temp._v_tok")
            conn.execute("INSERT INTO temp._v_tok(txt) VALUES (?)", (txt_val,))
            if conn.execute("SELECT 1 FROM temp._v_tok_v LIMIT 1").fetchone() is not None:
                raise sqlite3.DatabaseError(
                    f"upstream.db {fts_table} has unindexed searchable content at rowid {rowid_val}"
                )

    def _check_corpus_tables():
        _require_cols("categories", {"key", "label"})
        _require_cols(
            "problems",
            {
                "id", "slug", "title", "category", "symptom", "cause", "fix", "verify",
                "severity", "frequency", "danger", "audit_status", "audit_confidence",
                "audit_note", "cause_reconciled", "checked_against",
            },
        )
        _require_cols("problem_tags", {"problem_id", "tag"})
        _require_cols("problem_sources", {"problem_id", "url"})
        if conn.execute(
            "SELECT 1 FROM categories WHERE typeof(key) != 'text' OR typeof(label) != 'text' LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db categories contains non-text key or label")
        if master.get("problems_fts") != "table":
            raise sqlite3.DatabaseError("upstream.db missing problems_fts table")
        if _norm_index_sql(master_sql.get("problems_fts", "")) != _norm_index_sql(UPSTREAM_PROBLEMS_FTS_SQL):
            raise sqlite3.DatabaseError("upstream.db problems_fts schema invalid")
        p_fts_cols = {r[1] for r in conn.execute("PRAGMA table_info(problems_fts)").fetchall()}
        if p_fts_cols != {"symptom", "title", "cause", "fix", "tags", "problem_id"}:
            raise sqlite3.DatabaseError("upstream.db problems_fts columns invalid")
        if conn.execute(
            "SELECT 1 FROM problems WHERE typeof(id) != 'integer' "
            "OR typeof(slug) != 'text' OR typeof(symptom) != 'text' OR typeof(fix) != 'text' "
            "OR typeof(title) NOT IN ('text', 'null') "
            "OR typeof(category) NOT IN ('text', 'null') "
            "OR typeof(cause) NOT IN ('text', 'null') "
            "OR typeof(verify) NOT IN ('text', 'null') "
            "OR typeof(severity) NOT IN ('text', 'null') "
            "OR typeof(frequency) NOT IN ('text', 'null') "
            "OR typeof(danger) NOT IN ('text', 'null') "
            "OR typeof(audit_status) NOT IN ('text', 'null') "
            "OR typeof(audit_confidence) NOT IN ('text', 'null') "
            "OR typeof(audit_note) NOT IN ('text', 'null') "
            "OR typeof(cause_reconciled) NOT IN ('text', 'null') "
            "OR typeof(checked_against) NOT IN ('text', 'null') LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problems contains invalid column storage type")
        if conn.execute(
            "SELECT 1 FROM problem_tags WHERE typeof(problem_id) != 'integer' "
            "OR typeof(tag) NOT IN ('text', 'null') LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problem_tags contains invalid column storage type")
        if conn.execute(
            "SELECT 1 FROM problem_sources WHERE typeof(problem_id) != 'integer' "
            "OR typeof(url) != 'text' LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problem_sources contains invalid column storage type")
        _check_table_utf8("categories", "key, label")
        _check_table_utf8(
            "problems",
            "slug, title, category, symptom, cause, fix, verify, severity, frequency, "
            "danger, audit_status, audit_confidence, audit_note, cause_reconciled, checked_against",
        )
        _check_table_utf8("problem_tags", "tag")
        _check_table_utf8("problem_sources", "url")
        for (src_url,) in conn.execute("SELECT url FROM problem_sources"):
            if not isinstance(src_url, str) or not src_url.strip():
                raise sqlite3.DatabaseError("upstream.db problem_sources contains blank url")
            if not allow_legacy_source_urls and not _is_valid_problem_source_url(src_url):
                raise sqlite3.DatabaseError("upstream.db problem_sources contains invalid url")
        _check_table_utf8("problems_fts", "symptom, title, cause, fix, tags, problem_id")
        if conn.execute(
            "SELECT 1 FROM problem_tags t LEFT JOIN problems p ON p.id = t.problem_id WHERE p.id IS NULL LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problem_tags contains orphan problem_id")
        if conn.execute(
            "SELECT 1 FROM problem_sources s LEFT JOIN problems p ON p.id = s.problem_id WHERE p.id IS NULL LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problem_sources contains orphan problem_id")
        if require_full_schema and conn.execute(
            "SELECT 1 FROM problems WHERE audit_status IS NULL "
            "OR (audit_status COLLATE BINARY) NOT IN ('ok', 'corrected', 'unaudited', 'gapfill-unaudited') LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problems contains missing or invalid audit_status")
        if require_full_schema and conn.execute(
            "SELECT 1 FROM problems p WHERE (p.audit_status COLLATE BINARY) IN ('ok', 'corrected') "
            "AND NOT EXISTS (SELECT 1 FROM problem_sources s WHERE s.problem_id = p.id) LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db audited problem missing problem_sources citation")
        if conn.execute(
            "SELECT 1 FROM problems_fts WHERE typeof(symptom) NOT IN ('text', 'null') "
            "OR typeof(title) NOT IN ('text', 'null') OR typeof(cause) NOT IN ('text', 'null') "
            "OR typeof(fix) NOT IN ('text', 'null') OR typeof(tags) NOT IN ('text', 'null') LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problems_fts contains non-text FTS column value")
        p_cnt = conn.execute("SELECT count(*) FROM problems").fetchone()[0]
        p_fts_cnt = conn.execute("SELECT count(*) FROM problems_fts").fetchone()[0]
        p_fts_distinct = conn.execute("SELECT count(DISTINCT problem_id) FROM problems_fts").fetchone()[0]
        if p_cnt != p_fts_cnt or p_fts_distinct != p_cnt:
            raise sqlite3.DatabaseError(
                f"upstream.db problems_fts count ({p_fts_cnt}/{p_fts_distinct}) does not match problems ({p_cnt})"
            )
        if conn.execute(
            "SELECT id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems "
            "EXCEPT "
            "SELECT problem_id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems_fts "
            "LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problems_fts content mismatch against problems")
        if conn.execute(
            "SELECT problem_id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems_fts "
            "EXCEPT "
            "SELECT id, COALESCE(symptom,''), COALESCE(title,''), COALESCE(cause,''), COALESCE(fix,'') FROM problems "
            "LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db problems_fts references mismatched or nonexistent problem row")
        tags_by_pid = defaultdict(set)
        for pid_val, tag_val in conn.execute("SELECT problem_id, tag FROM problem_tags"):
            if tag_val:
                for tok in tag_val.split():
                    tags_by_pid[pid_val].add(tok)
        for pid_val, fts_tags in conn.execute("SELECT problem_id, COALESCE(tags, '') FROM problems_fts"):
            if {t for t in fts_tags.split() if t} != tags_by_pid.get(pid_val, set()):
                raise sqlite3.DatabaseError(f"upstream.db problems_fts tags mismatch for problem_id {pid_val}")
        _check_fts_vocab_integrity("_v_p_vocab", "problems_fts", "problem_id", ("symptom", "title", "cause", "fix", "tags"))

    def _check_skill_tables():
        _require_cols("skills", {"name", "description", "files_json"})
        _require_cols("skill_docs", {"id", "skill_name", "filename", "title", "body"})
        _require_cols(
            "skill_sections",
            {"id", "section_id", "skill_name", "filename", "heading", "level", "seq", "body"},
        )
        if master.get("skill_sections_fts") != "table":
            raise sqlite3.DatabaseError("upstream.db missing skill_sections_fts table")
        if _norm_index_sql(master_sql.get("skill_sections_fts", "")) != _norm_index_sql(UPSTREAM_SKILL_SECTIONS_FTS_SQL):
            raise sqlite3.DatabaseError("upstream.db skill_sections_fts schema invalid")
        s_fts_cols = {r[1] for r in conn.execute("PRAGMA table_info(skill_sections_fts)").fetchall()}
        if s_fts_cols != {"heading", "skill_name", "filename", "body", "section_id"}:
            raise sqlite3.DatabaseError("upstream.db skill_sections_fts columns invalid")
        if conn.execute(
            "SELECT 1 FROM skills WHERE typeof(name) != 'text' "
            "OR typeof(description) != 'text' "
            "OR typeof(files_json) != 'text' LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db skills contains invalid column storage type")
        if conn.execute(
            "SELECT 1 FROM skill_docs WHERE typeof(id) != 'integer' "
            "OR typeof(skill_name) != 'text' OR typeof(filename) != 'text' "
            "OR typeof(title) NOT IN ('text', 'null') OR typeof(body) != 'text' LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db skill_docs contains invalid column storage type")
        if conn.execute(
            "SELECT 1 FROM skill_sections WHERE typeof(id) != 'integer' "
            "OR typeof(level) != 'integer' OR level NOT IN (1, 2, 3) "
            "OR typeof(seq) NOT IN ('integer', 'null') "
            "OR typeof(section_id) != 'text' "
            "OR typeof(heading) NOT IN ('text', 'null') OR typeof(skill_name) NOT IN ('text', 'null') "
            "OR typeof(filename) NOT IN ('text', 'null') OR typeof(body) NOT IN ('text', 'null') LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db skill_sections contains invalid column storage type")
        if conn.execute(
            "SELECT 1 FROM skill_sections_fts WHERE typeof(section_id) != 'text' "
            "OR typeof(heading) NOT IN ('text', 'null') OR typeof(skill_name) NOT IN ('text', 'null') "
            "OR typeof(filename) NOT IN ('text', 'null') OR typeof(body) NOT IN ('text', 'null') LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db skill_sections_fts contains non-text FTS column value")
        _check_table_utf8("skills", "name, description, files_json")
        doc_keys = {
            (r[0], r[1])
            for r in conn.execute("SELECT skill_name, filename FROM skill_docs").fetchall()
        }
        for sname, raw_fj in conn.execute("SELECT name, files_json FROM skills").fetchall():
            if raw_fj is not None:
                try:
                    parsed_fj = json.loads(raw_fj)
                except (ValueError, TypeError, RecursionError) as exc:
                    raise sqlite3.DatabaseError(f"upstream.db skills.files_json invalid JSON for {sname!r}") from exc
                if not isinstance(parsed_fj, list) or not all(isinstance(x, str) for x in parsed_fj):
                    raise sqlite3.DatabaseError(
                        f"upstream.db skills.files_json must be a JSON list of strings for {sname!r}"
                    )
                if "SKILL.md" not in parsed_fj:
                    raise sqlite3.DatabaseError(
                        f"upstream.db skill {sname!r} files_json must include 'SKILL.md'"
                    )
                if (sname, "SKILL.md") not in doc_keys:
                    raise sqlite3.DatabaseError(
                        f"upstream.db skill {sname!r} missing required skill_docs row SKILL.md"
                    )
                for fn in parsed_fj:
                    if (sname, fn) not in doc_keys:
                        raise sqlite3.DatabaseError(
                            f"upstream.db skill {sname!r} files_json references missing skill_docs row {fn!r}"
                        )
            else:
                raise sqlite3.DatabaseError(f"upstream.db skills.files_json must be non-null for {sname!r}")
        _check_table_utf8("skill_docs", "skill_name, filename, title, body")
        _check_table_utf8("skill_sections", "section_id, skill_name, filename, heading, body")
        _check_table_utf8("skill_sections_fts", "heading, skill_name, filename, body, section_id")
        s_cnt = conn.execute("SELECT count(*) FROM skill_sections").fetchone()[0]
        s_fts_cnt = conn.execute("SELECT count(*) FROM skill_sections_fts").fetchone()[0]
        s_fts_distinct = conn.execute("SELECT count(DISTINCT section_id) FROM skill_sections_fts").fetchone()[0]
        if s_cnt != s_fts_cnt or s_fts_distinct != s_cnt:
            raise sqlite3.DatabaseError(
                f"upstream.db skill_sections_fts count ({s_fts_cnt}/{s_fts_distinct}) does not match skill_sections ({s_cnt})"
            )
        if conn.execute(
            "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections "
            "EXCEPT "
            "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts "
            "LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db skill_sections_fts content mismatch against skill_sections")
        if conn.execute(
            "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections_fts "
            "EXCEPT "
            "SELECT section_id, COALESCE(heading,''), COALESCE(skill_name,''), COALESCE(filename,''), COALESCE(body,'') FROM skill_sections "
            "LIMIT 1"
        ).fetchone() is not None:
            raise sqlite3.DatabaseError("upstream.db skill_sections_fts references mismatched or nonexistent section row")
        _check_fts_vocab_integrity("_v_s_vocab", "skill_sections_fts", "section_id", ("heading", "skill_name", "filename", "body"))

    def _check_assets_table():
        _require_cols("assets", {"name", "skill_name", "filename", "mode", "sha256", "size", "content"})
        if require_full_schema:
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
                raise sqlite3.DatabaseError("upstream.db assets contains invalid column storage type")
            for a_name, a_sha, a_size, a_content in conn.execute(
                "SELECT name, sha256, size, content FROM assets"
            ):
                if a_size is None or a_size != len(a_content):
                    raise sqlite3.DatabaseError(f"upstream.db asset {a_name!r} size does not match stored content")
                exp_sha = hashlib.sha256(a_content).hexdigest()
                if not a_sha or a_sha.lower() != exp_sha:
                    raise sqlite3.DatabaseError(f"upstream.db asset {a_name!r} sha256 does not match stored content")
        else:
            if conn.execute(
                "SELECT 1 FROM assets WHERE typeof(name) != 'text' "
                "OR typeof(skill_name) != 'text' OR typeof(filename) != 'text' "
                "OR typeof(sha256) NOT IN ('text', 'null') "
                "OR typeof(mode) NOT IN ('integer', 'text', 'null') "
                "OR typeof(size) NOT IN ('integer', 'text', 'null') "
                "OR typeof(content) NOT IN ('blob', 'text', 'null') LIMIT 1"
            ).fetchone() is not None:
                raise sqlite3.DatabaseError("upstream.db assets contains invalid column storage type")
        _check_table_utf8(
            "assets",
            "name, skill_name, filename, sha256, "
            "CASE WHEN typeof(mode) = 'text' THEN mode ELSE NULL END, "
            "CASE WHEN typeof(size) = 'text' THEN size ELSE NULL END, "
            "CASE WHEN typeof(content) = 'text' THEN content ELSE NULL END",
        )

    try:
        if require_full_schema:
            _check_corpus_tables()
            _check_skill_tables()
            _check_assets_table()
        else:
            has_corpus = any(t in master for t in UPSTREAM_CORPUS_TABLES)
            has_skills = any(t in master for t in UPSTREAM_SKILL_TABLES)
            has_assets = "assets" in master
            if not (has_corpus or has_skills or has_assets):
                raise sqlite3.DatabaseError("upstream.db contains no corpus, skills, or assets tables")
            if has_corpus:
                _check_corpus_tables()
            if has_skills:
                _check_skill_tables()
            if has_assets:
                _check_assets_table()
    finally:
        for tmp_tbl in ("_v_tok_v", "_v_tok", "_v_p_vocab", "_v_s_vocab"):
            try:
                conn.execute(f"DROP TABLE IF EXISTS temp.{tmp_tbl}")
            except sqlite3.Error:
                pass
    qc_rows = [tuple(r) for r in conn.execute("PRAGMA quick_check(1)").fetchall()]
    if qc_rows != [("ok",)]:
        raise sqlite3.DatabaseError(f"upstream.db failed PRAGMA quick_check(1): {qc_rows!r}")
    return meta


def connect(need_upstream=True):
    try:
        up = upstream_db_path()
    except ValueError as exc:
        _die(str(exc))
    if need_upstream and not up.is_file():
        _die(f"upstream.db not found at {up}")
    opened_upstream = False
    if up.is_file():
        try:
            conn = _open_verified_upstream_ro(up, immutable=True)
            opened_upstream = True
        except (sqlite3.Error, OSError) as exc:
            _die(str(exc))
    else:
        conn = sqlite3.connect("file::memory:", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    if opened_upstream:
        try:
            meta = _validate_upstream_conn(conn)
            _verify_rendered_upstream_identity(meta)
        except (sqlite3.Error, ValueError) as exc:
            conn.close()
            _die(str(exc))
    else:
        meta = load_meta(conn)

    has_local = False
    ldb = ensure_local_db(meta)
    if ldb is not None:
        try:
            with _open_safe_dir_fd(ldb.parent, label="local directory", create=False) as dfd:
                _check_safe_file_in_dir(dfd, ldb.name, label="local.db", display_path=ldb)
                _attach_verified_sqlite_ro(conn, dfd, ldb.parent, ldb.name, schema_name="local")
                has_local = True
        except (sqlite3.Error, OSError) as exc:
            _warn(f"warning: failed to attach local.db ({ldb}): {exc}")
            has_local = False
    return conn, has_local, meta


def _trusted_cli_name():
    if isinstance(DEFAULT_CLI_NAME, str) and SLUG_RE.fullmatch(DEFAULT_CLI_NAME):
        return DEFAULT_CLI_NAME
    prog = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ""
    if prog.endswith(".py"):
        prog = prog[:-3]
    if SLUG_RE.fullmatch(prog):
        return prog
    return "opskill"


def _cli_name(meta):
    if isinstance(DEFAULT_CLI_NAME, str) and SLUG_RE.fullmatch(DEFAULT_CLI_NAME):
        return DEFAULT_CLI_NAME
    cand = meta.get("cli_name") or (Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "opskill")
    if isinstance(cand, str) and SLUG_RE.fullmatch(cand):
        return cand
    return "opskill"


def active_overrides(conn, has_local, tokens=None, prefix=False):
    if not has_local:
        return []
    if not tokens:
        return conn.execute(
            "SELECT * FROM local.local_entries WHERE kind = 'override' AND active = 1 ORDER BY id"
        ).fetchall()
    clean_tokens = [t for t in tokens if t]
    if not clean_tokens:
        return []
    if prefix:
        match = " OR ".join('"' + t.replace('"', '""') + '"*' for t in clean_tokens)
    else:
        match = fts_match_expr(clean_tokens, "OR")
    if not match:
        return []
    try:
        return conn.execute(
            "SELECT DISTINCT e.* FROM local.local_fts f "
            "JOIN local.local_entries e ON e.id = f.entry_id "
            "WHERE local_fts MATCH ? AND e.kind = 'override' AND e.active = 1 "
            "ORDER BY e.id",
            (match,),
        ).fetchall()
    except sqlite3.Error:
        return []


def first_line(text, limit=110):
    for line in (text or "").splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            return s[:limit] + ("..." if len(s) > limit else "")
    return ""


def print_override_banner(overrides, cli_name="opskill", stream=None):
    if not overrides:
        return
    out = stream or sys.stdout
    print("!! ACTIVE LOCAL OVERRIDES (these supersede upstream skill and corpus advice):", file=out)
    for r in overrides:
        sup = f" [overrides: {_s1(r['supersedes'])}]" if r["supersedes"] else ""
        print(f"  local:{_s1(r['id'])}  {_s1(r['title'])}{sup}", file=out)
        if r["summary"]:
            print(f"    {_s1(r['summary'])}", file=out)
    print(f"  Read details: {cli_name} get local:<id>\n", file=out)


def cmd_search(args):
    if args.limit < 1:
        sys.exit("--limit must be >= 1")
    read_count = getattr(args, "read", 0)
    if read_count < 0:
        sys.exit("--read must be >= 0")
    conn, has_local, meta = connect()
    cli = _cli_name(meta)
    query = " ".join(args.query).strip()
    tokens = query_tokens(query)
    match = fts_match_expr(tokens)
    source = args.source

    if not match and not args.category and not args.tag:
        sys.exit("provide a search query (with alphanumeric terms), --category, or --tag")

    printed = 0
    banner_overrides_shown = 0
    seen_local = set()
    matched_items = []

    # 1. Surface active overrides as a notice outside the --limit budget unless --source override.
    if has_local and source != "override":
        all_overrides = active_overrides(conn, has_local)
        if all_overrides:
            matching_ov = active_overrides(conn, has_local, tokens) if tokens else all_overrides
            for r in matching_ov:
                seen_local.add(r["id"])
                sup = f" (overrides: {_s1(r['supersedes'])})" if r["supersedes"] else ""
                print(f"[OVERRIDE] local:{_s1(r['id'])}  {_s1(r['title'])}{sup}")
                if r["summary"]:
                    print(f"           {_s1(r['summary'][:120])}")
                banner_overrides_shown += 1
            unshown = len(all_overrides) - len(matching_ov)
            if unshown > 0:
                print(f"[OVERRIDE] {unshown} additional active override(s) exist. Run `{cli} override list`.")
                banner_overrides_shown += 1

    # 2. Local FTS matches (deduplicated before SQL LIMIT; excluded on corpus --category/--tag filters).
    if has_local and source not in ("upstream", "skill", "corpus") and not args.category and not args.tag and match and printed < args.limit:
        local_kinds = (source,) if source in ("override", "device", "env", "logbook") else None
        sql = (
            f"SELECT e.*, bm25(local_fts, {','.join(str(w) for w in LOCAL_WEIGHTS)}) AS rank "
            "FROM local.local_fts JOIN local.local_entries e ON e.id = local_fts.entry_id "
            "WHERE local_fts MATCH ? AND e.active = 1"
        )
        params = [match]
        if local_kinds:
            sql += " AND e.kind = ?"
            params.append(local_kinds[0])
        elif source != "override":
            sql += " AND e.kind != 'override'"
        if seen_local:
            placeholders = ",".join("?" for _ in seen_local)
            sql += f" AND e.id NOT IN ({placeholders})"
            params.extend(sorted(seen_local))
        sql += (
            " ORDER BY CASE e.kind WHEN 'override' THEN 0 WHEN 'device' THEN 1 "
            "WHEN 'env' THEN 1 ELSE 2 END, rank LIMIT ?"
        )
        params.append(args.limit - printed)
        try:
            local_rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            _die(f"invalid search query: {exc}")
        for r in local_rows:
            if printed >= args.limit:
                break
            seen_local.add(r["id"])
            tag = r["kind"].upper()
            extra = ""
            if r["kind"] == "override" and r["supersedes"]:
                extra = f" (overrides: {_s1(r['supersedes'])})"
            elif r["kind"] == "logbook":
                extra = f" [{_s1((r['updated_at'] or '')[:10])}]"
            print(f"[{tag}] local:{_s1(r['id'])}  {_s1(r['title'])}{extra}")
            raw_snip = r["summary"] or first_line(r["body"])
            if raw_snip:
                print(f"         {_s1(raw_snip[:120])}")
            matched_items.append(("local", r))
            printed += 1

    # 3. Upstream indexed skill sections.
    want_skills = source in (None, "upstream", "skill") and not args.category and not args.tag and bool(match)
    want_corpus = source in (None, "upstream", "corpus")

    remaining = max(0, args.limit - printed)
    skill_limit = remaining if source == "skill" else min(remaining, max(1, args.limit // 2))

    skill_sql = (
        f"SELECT s.section_id, s.*, bm25(skill_sections_fts, {','.join(str(w) for w in SECTION_WEIGHTS)}) AS rank "
        "FROM skill_sections_fts f JOIN skill_sections s ON s.section_id = f.section_id "
        "WHERE skill_sections_fts MATCH ? ORDER BY rank LIMIT ?"
    )
    corpus_fts_head = (
        f"SELECT p.id, p.*, bm25(problems_fts, {','.join(str(w) for w in PROBLEM_WEIGHTS)}) AS rank "
        "FROM problems_fts f JOIN problems p ON p.id = f.problem_id "
        "WHERE problems_fts MATCH ?"
    )

    def print_corpus_row(r, used_prefix):
        flags = []
        if r["danger"]:
            flags.append("DANGER")
        if r["audit_status"] not in ("ok", "corrected"):
            flags.append("UNAUDITED")
        else:
            flags.append(f"audit:{_s1(r['audit_status'])}")
        checked_parts = (r["checked_against"] or "").split()
        if checked_parts:
            flags.append(f"checked:{_s1(checked_parts[0])}")
        if r["severity"]:
            flags.append(_s1(r["severity"]))
        title = _s1(r["title"] or first_line(r["symptom"], 90))
        tag = "[CORPUS~]" if used_prefix else "[CORPUS]"
        print(f"{tag} corpus:{_s1(r['slug'])}  [{' | '.join(flags)}] {title}")

    def print_skill_row(r, used_prefix):
        skill_tag = "[SKILL~]" if used_prefix else "[SKILL] "
        print(f"{skill_tag} {_s1(r['section_id'])}  ({_s1(r['skill_name'])}/{_s1(r['filename'])}) {_s1(r['heading'])}")

    def fetch_fts_expr(sql_template, fts_expr, extra_params, limit, seen):
        if not fts_expr or limit <= 0:
            return []
        out = []
        for r in conn.execute(sql_template, [fts_expr, *extra_params, limit + len(seen)]):
            key = r[0]
            if key not in seen:
                seen.add(key)
                out.append(r)
                if len(out) >= limit:
                    break
        return out

    skill_and, skill_or, skill_pfx = [], [], []
    corpus_and, corpus_or, corpus_pfx = [], [], []
    seen_skill, seen_corpus = set(), set()

    if not want_corpus:
        if want_skills and skill_limit > 0:
            try:
                rows, is_pfx = query_fts_ranked(
                    conn, skill_sql, tokens, [], skill_limit, prefix_fallback=True
                )
            except sqlite3.OperationalError as exc:
                _die(f"invalid search query: {exc}")
            if is_pfx:
                skill_pfx = rows
            else:
                skill_and = rows
    elif not want_skills:
        corpus_where, corpus_params = [], []
        if match:
            sql_head = corpus_fts_head
            order = "ORDER BY rank"
        else:
            sql_head = "SELECT p.id, p.*, 0 AS rank FROM problems p"
            order = (
                "ORDER BY CASE p.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                "WHEN 'medium' THEN 2 ELSE 3 END, p.slug"
            )
        if args.category:
            corpus_where.append("p.category = ?")
            corpus_params.append(args.category)
        for t in args.tag:
            corpus_where.append("EXISTS (SELECT 1 FROM problem_tags pt WHERE pt.problem_id = p.id AND pt.tag = ?)")
            corpus_params.append(t.lower())
        corpus_sql = sql_head
        if corpus_where:
            corpus_sql += (" AND " if match else " WHERE ") + " AND ".join(corpus_where)
        corpus_sql += f" {order} LIMIT ?"
        if remaining > 0:
            try:
                if match:
                    rows, is_pfx = query_fts_ranked(
                        conn, corpus_sql, tokens, corpus_params, remaining, prefix_fallback=True
                    )
                    if is_pfx:
                        corpus_pfx = rows
                    else:
                        corpus_and = rows
                else:
                    corpus_and = conn.execute(corpus_sql, [*corpus_params, remaining]).fetchall()
            except sqlite3.OperationalError as exc:
                _die(f"invalid search query: {exc}")
    else:
        corpus_sql = corpus_fts_head + " ORDER BY rank LIMIT ?"
        and_expr = fts_match_expr(tokens, "AND") if len(tokens) >= 2 else match
        or_expr = fts_match_expr(tokens, "OR") if len(tokens) >= 2 else ""
        try:
            # Tier 1: strict AND (or single-token exact) across both skills and corpus.
            if want_skills and skill_limit > 0:
                skill_and = fetch_fts_expr(skill_sql, and_expr, [], skill_limit, seen_skill)
            cap = max(0, remaining - len(skill_and))
            if cap > 0:
                corpus_and = fetch_fts_expr(corpus_sql, and_expr, [], cap, seen_corpus)

            # Tier 2: OR top-up for multi-token queries after AND matches finish across both sources.
            free = remaining - len(skill_and) - len(corpus_and)
            if free > 0 and or_expr:
                if want_skills:
                    sk_cap = min(max(0, skill_limit - len(skill_and)), free)
                    skill_or = fetch_fts_expr(skill_sql, or_expr, [], sk_cap, seen_skill)
                    free -= len(skill_or)
                if free > 0:
                    corpus_or = fetch_fts_expr(corpus_sql, or_expr, [], free, seen_corpus)
                    free -= len(corpus_or)

            # Tier 3: prefix fallback only for sources with zero exact hits.
            free = remaining - (len(skill_and) + len(skill_or) + len(corpus_and) + len(corpus_or))
            if free > 0:
                p_expr = fts_prefix_expr(tokens)
                if p_expr:
                    if want_skills and not (skill_and or skill_or) and skill_limit > 0:
                        skill_pfx = fetch_fts_expr(skill_sql, p_expr, [], min(skill_limit, free), seen_skill)
                        free -= len(skill_pfx)
                    if free > 0 and not (corpus_and or corpus_or):
                        corpus_pfx = fetch_fts_expr(corpus_sql, p_expr, [], free, seen_corpus)
        except sqlite3.OperationalError as exc:
            _die(f"invalid search query: {exc}")

    # Emit exact AND -> exact OR -> prefix fallback so partial/prefix rows never push down exact hits.
    for is_pfx, kind, row in [
        *[(False, "skill", r) for r in skill_and],
        *[(False, "corpus", r) for r in corpus_and],
        *[(False, "skill", r) for r in skill_or],
        *[(False, "corpus", r) for r in corpus_or],
        *[(True, "skill", r) for r in skill_pfx],
        *[(True, "corpus", r) for r in corpus_pfx],
    ]:
        if printed >= args.limit:
            break
        if kind == "skill":
            print_skill_row(row, is_pfx)
        else:
            print_corpus_row(row, is_pfx)
        matched_items.append((kind, row))
        printed += 1

    # --source skill with no skill hits: print corpus hits for the same query.
    if source == "skill" and want_skills and not (skill_and or skill_or or skill_pfx) and printed == 0:
        try:
            fb_rows, fb_prefix = query_fts_ranked(
                conn, corpus_fts_head + " ORDER BY rank LIMIT ?", tokens, [], args.limit, prefix_fallback=True
            )
        except sqlite3.OperationalError as exc:
            _die(f"invalid search query: {exc}")
        if fb_rows:
            print("no skill sections matched. corpus matches:")
            for r in fb_rows:
                if printed >= args.limit:
                    break
                print_corpus_row(r, fb_prefix)
                matched_items.append(("corpus", r))
                printed += 1

    # --source corpus with no hits: report how many skill sections the same query matches.
    skill_hint_shown = False
    if source == "corpus" and printed == 0 and match and not args.category and not args.tag:
        count_sql = "SELECT COUNT(*) FROM skill_sections_fts WHERE skill_sections_fts MATCH ?"
        try:
            n_skill = conn.execute(count_sql, (match,)).fetchone()[0]
            prefix_expr = fts_prefix_expr(tokens)
            if not n_skill and prefix_expr:
                n_skill = conn.execute(count_sql, (prefix_expr,)).fetchone()[0]
        except sqlite3.OperationalError as exc:
            _die(f"invalid search query: {exc}")
        if n_skill:
            print(f"no corpus matches; {n_skill} skill section(s) match without --source.")
            skill_hint_shown = True

    if printed == 0 and banner_overrides_shown == 0:
        if not skill_hint_shown:
            print("no matches. Try fewer words or drop --source/--category/--tag.")
    else:
        if printed == 0 and not skill_hint_shown:
            print("no matching upstream or local FTS results.")
        if read_count > 0 and matched_items:
            to_read = matched_items[:read_count]
            print(f"\n--- FULL RECORDS (top {len(to_read)}) ---")
            for r_idx, (r_kind, r_row) in enumerate(to_read):
                if r_idx > 0:
                    print()
                if r_kind == "local":
                    show_local_entry(r_row)
                elif r_kind == "skill":
                    _show_skill_section(r_row, meta)
                else:
                    show_problem(conn, r_row, meta, verbose=False, has_local=has_local)
        if not (read_count > 0 and matched_items and len(matched_items) <= read_count):
            print(f"\nNext: {cli} get <id> | {cli} skill <name> [topic] | {cli} asset --list")


def _trim_audit_note(note, verbose):
    if verbose or len(note) <= 395:
        return note
    return note[:357].rstrip() + "... (pass -v for full audit note)"


def show_problem(conn, row, meta, verbose=False, has_local=False):
    display_name = _s1(meta.get("display_name") or meta.get("product") or "Upstream")
    tags = [r[0] for r in conn.execute(
        "SELECT tag FROM problem_tags WHERE problem_id = ? ORDER BY tag", (row["id"],)
    )]
    srcs = [
        r[0]
        for r in conn.execute("SELECT url FROM problem_sources WHERE problem_id = ?", (row["id"],))
        if isinstance(r[0], str) and r[0].strip()
    ]
    bits = [_s1(b) for b in (row["severity"], row["frequency"], row["category"]) if b]
    print(f"# {_s1(row['title'] or row['slug'])}")
    print(f"id: corpus:{_s1(row['slug'])}" + (f"  [{' | '.join(bits)}]" if bits else ""))
    if tags:
        clean_tags = [_s1(t) for t in tags]
        print(f"applies_to: {', '.join(clean_tags)}")
    if has_local:
        links = conn.execute(
            "SELECT id, kind, relation, title FROM local.local_entries "
            "WHERE active = 1 AND source_slug IN (?, ?) ORDER BY kind, id",
            (row["slug"], f"corpus:{row['slug']}"),
        ).fetchall()
        if links:
            print("\nLOCAL LINKS")
            for lk in links:
                rel = f" ({_s1(lk['relation'])})" if lk["relation"] else ""
                print(f"  local:{_s1(lk['id'])}  [{_s1(lk['kind'].upper())}{rel}] {_s1(lk['title'])}")
    print(f"\nSYMPTOM\n{_sanitize_terminal_text(row['symptom'])}")
    if row["cause"]:
        print(f"\nCAUSE\n{_sanitize_terminal_text(row['cause'])}")

    status = row["audit_status"]
    status_label = _s1(status) if status else "missing"
    conf = f", confidence: {_s1(row['audit_confidence'])}" if row["audit_confidence"] else ""
    note = _sanitize_terminal_text(row["audit_note"]) if row["audit_note"] else ""
    reconciled = _sanitize_terminal_text(row["cause_reconciled"]) if row["cause_reconciled"] else ""

    if status == "corrected":
        if not srcs:
            print(f"\nAUDIT (corrected{conf}): fix marked corrected (NO CITED SOURCES ATTACHED: verify before running)")
        elif note:
            print(f"\nAUDIT (corrected{conf}): {_trim_audit_note(note, verbose)}")
        else:
            print(f"\nAUDIT (corrected{conf}): fix corrected from cited sources")
        if note and not srcs:
            print(f"AUDIT NOTE: {_trim_audit_note(note, verbose)}")
        if reconciled:
            print(f"  (CAUSE above rewritten {reconciled} to match this audit. FIX corrected.)")
        else:
            print("  (CAUSE above was not rewritten. FIX below is corrected.)")
    elif status == "ok":
        if srcs:
            print(f"\nAUDIT: ok{conf} (matches cited sources. Check against installed {display_name} version)")
        else:
            print(f"\nAUDIT: ok{conf} (NO CITED SOURCES ATTACHED: verify before running)")
        if note:
            print(f"AUDIT NOTE: {_trim_audit_note(note, verbose)}")
        if reconciled:
            print(f"  (CAUSE above rewritten {reconciled} to match this audit)")
    else:
        print(
            f"\n!! NOT INDEPENDENTLY AUDITED (status: {status_label}{conf}): "
            "verify against sources before running"
        )
        if note:
            print(f"AUDIT NOTE: {_trim_audit_note(note, verbose)}")
        if reconciled:
            print(f"  (CAUSE above rewritten {reconciled} to match this audit)")

    if row["checked_against"]:
        checked = _sanitize_terminal_text(row["checked_against"], single_line=True)
        print(f"CHECKED: {display_name} {_ca(checked)}")
    if row["danger"]:
        print(f"\n!! DANGER: {_sanitize_terminal_text(row['danger'])}")
    print(f"\nFIX\n{_sanitize_terminal_text(row['fix'])}")
    if row["verify"]:
        print(f"\nVERIFY\n{_sanitize_terminal_text(row['verify'])}")
    if srcs and (verbose or row["danger"] or status not in ("ok", "corrected")):
        print("\nSOURCES")
        for u in srcs:
            print(f"  {_sanitize_terminal_text(u, single_line=True)}")


def show_local_entry(row):
    inactive_prefix = "INACTIVE " if not row["active"] else ""
    archived_suffix = " [ARCHIVED]" if not row["active"] else ""
    print(f"# [{inactive_prefix}{_s1(row['kind'].upper())}]{archived_suffix} {_s1(row['title'])}")
    print(f"id: local:{_s1(row['id'])}  updated: {_s1(row['updated_at'])}")
    if not row["active"]:
        print("status: inactive (archived)")
    if "source_slug" in row.keys() and row["source_slug"]:
        rel = f" ({_s1(row['relation'])})" if row["relation"] else ""
        print(f"source: {_s1(row['source_slug'])}{rel}")
    if row["supersedes"]:
        print(f"overrides: {_s1(row['supersedes'])}")
    if row["tags"]:
        print(f"tags: {_s1(row['tags'])}")
    if row["summary"]:
        print(f"summary: {_s1(row['summary'])}")
    print(f"\n{_sanitize_terminal_text(row['body'])}")


def asset_hint_for_skill(skill_name, meta):
    hints = _meta_json(meta, "asset_hints_json", {})
    hint = hints.get(skill_name)
    if hint:
        return "\n" + hint.strip("\n")
    return ""


def _show_skill_section(row, meta):
    print(f"id: {_s1(row['section_id'])}  ({_s1(row['skill_name'])}/{_s1(row['filename'])})\n")
    print(_sanitize_terminal_text(row["body"]))
    hint = asset_hint_for_skill(row["skill_name"], meta)
    if hint:
        print(_sanitize_terminal_text(hint))


def cmd_get(args):
    conn, has_local, meta = connect()
    cli = _cli_name(meta)
    raw_ids = list(getattr(args, "ids", None) or [getattr(args, "id", "")])
    banner_printed = False

    for idx, item in enumerate(raw_ids):
        if idx > 0:
            print()
        if item.startswith("local:"):
            lid = item[len("local:"):]
            if not has_local:
                _die(f"no local database found: cannot fetch {item}")
            row = conn.execute("SELECT * FROM local.local_entries WHERE id = ?", (lid,)).fetchone()
            if not row:
                _die(f"no local entry: {lid}")
            show_local_entry(row)
            continue

        raw_id = item.strip()

        if raw_id.startswith("skill:"):
            row = conn.execute("SELECT * FROM skill_sections WHERE section_id = ?", (raw_id,)).fetchone()
            if not row:
                _die(f"no skill section: {raw_id}")
            if not banner_printed:
                overrides = active_overrides(conn, has_local)
                print_override_banner(overrides, cli_name=cli)
                banner_printed = True
            _show_skill_section(row, meta)
            continue

        slug = raw_id[len("corpus:"):] if raw_id.startswith("corpus:") else raw_id
        if not raw_id.startswith("corpus:") and has_local:
            lrow = conn.execute("SELECT * FROM local.local_entries WHERE id = ? AND active = 1", (slug,)).fetchone()
            if lrow:
                show_local_entry(lrow)
                continue

        prow = conn.execute("SELECT * FROM problems WHERE slug = ?", (slug,)).fetchone()
        if prow:
            if not banner_printed:
                overrides = active_overrides(conn, has_local)
                print_override_banner(overrides, cli_name=cli)
                banner_printed = True
            show_problem(conn, prow, meta, verbose=args.verbose, has_local=has_local)
            continue

        _die(f"not found: {raw_id}")


def _topic_display_name(fn):
    stem = fn[:-3] if fn.endswith(".md") else fn
    return fn if stem.endswith(".md") else stem


def _fmt_skill_cmd(cli, skill_name, topic=None, toc=False):
    q_skill = shlex.quote(_s1(skill_name))
    if toc:
        if skill_name.startswith("-"):
            return f"{cli} skill --toc -- {q_skill}"
        return f"{cli} skill {q_skill} --toc"
    if topic is None:
        if skill_name.startswith("-"):
            return f"{cli} skill -- {q_skill} <topic>"
        return f"{cli} skill {q_skill} -- <topic>"
    q_topic = shlex.quote(_s1(topic))
    if skill_name.startswith("-"):
        return f"{cli} skill -- {q_skill} {q_topic} <name>"
    if topic.startswith("-"):
        return f"{cli} skill {q_skill} -- {q_topic} <name>"
    return f"{cli} skill {q_skill} {q_topic} -- <name>"


def _match_skill_sections(rows, query_text):
    q_low = (query_text or "").strip().lower()
    frag_target = q_low.lstrip("#")
    has_alnum = bool(re.search(r"[a-z0-9]", frag_target))
    frag_slug = slugify(frag_target) if has_alnum else ""
    frag_slug_48 = frag_slug[:48].rstrip("-") if frag_slug else ""

    def _sec_frag(r):
        sid = (r["section_id"] or "").lower()
        return sid.rpartition("#")[2] if "#" in sid else ""

    def _head_slug(r):
        h = r["heading"] or ""
        return slugify(h) if re.search(r"[a-z0-9]", h.lower()) else ""

    exact = [
        r for r in rows
        if frag_target and _sec_frag(r) == frag_target
    ]
    if exact:
        return exact
    heading_or_slug = [
        r for r in rows
        if frag_target and (
            (r["heading"] or "").strip().lower() == q_low
            or (frag_slug and _head_slug(r) == frag_slug)
        )
    ]
    if heading_or_slug:
        return heading_or_slug
    return [
        r for r in rows
        if (
            (frag_target and frag_target in _sec_frag(r))
            or (frag_slug and frag_slug in _sec_frag(r))
            or (frag_slug and frag_slug in _head_slug(r))
            or q_low in (r["heading"] or "").lower()
        )
    ]


def cmd_skill(args):
    conn, has_local, meta = connect()
    cli = _cli_name(meta)
    if not args.name:
        rows = conn.execute("SELECT name, description, files_json FROM skills ORDER BY name").fetchall()
        for r in rows:
            files = json.loads(r["files_json"])
            topics = [_s1(_topic_display_name(f)) for f in files if f != "SKILL.md"]
            topic_str = f"  topics: {', '.join(topics)}" if topics else ""
            print(f"{_s1(r['name']):<24}{topic_str}")
            print(f"  {_s1((r['description'] or '')[:130])}")
        return

    skill_aliases = {k.lower(): v for k, v in _meta_json(meta, "aliases_json", {}).items()}
    topic_aliases = {t.lower() for t in _meta_json(meta, "topic_aliases_json", [])}
    default_skill = meta.get("default_skill") or ""

    req_name = args.name.strip()
    req_topic = args.topic
    req_section = args.section
    skill_row = conn.execute("SELECT * FROM skills WHERE name = ?", (req_name,)).fetchone()
    if not skill_row:
        if req_name.lower() in topic_aliases and default_skill:
            if req_topic and not req_section:
                req_section = req_topic
            req_topic = req_name
            req_name = default_skill
            skill_row = conn.execute("SELECT * FROM skills WHERE name = ?", (req_name,)).fetchone()
        elif req_name.lower() in skill_aliases:
            req_name = skill_aliases[req_name.lower()]
            skill_row = conn.execute("SELECT * FROM skills WHERE name = ?", (req_name,)).fetchone()

    if not skill_row:
        sys.exit(f"unknown skill: {_s1(args.name)}. Run `{cli} skill` to list available skills.")

    files = json.loads(skill_row["files_json"])

    overrides = active_overrides(conn, has_local)
    print_override_banner(overrides, cli_name=cli)

    if args.toc:
        clean_files = [_s1(f) for f in files]
        print(f"Skill: {_s1(skill_row['name'])}  files: {', '.join(clean_files)}")
        rows = conn.execute(
            "SELECT section_id, filename, heading, level FROM skill_sections WHERE skill_name = ? ORDER BY filename, seq",
            (skill_row["name"],),
        ).fetchall()
        for r in rows:
            lvl = r["level"] if isinstance(r["level"], int) else 1
            indent = "  " * max(0, min(lvl, 3) - 1)
            print(f"{indent}{_s1(r['section_id'])}  {_s1(r['heading'])}")
        hint = asset_hint_for_skill(skill_row["name"], meta)
        if hint:
            print(_sanitize_terminal_text(hint))
        return

    target = req_topic
    if not target:
        doc = conn.execute(
            "SELECT * FROM skill_docs WHERE skill_name = ? AND filename = 'SKILL.md'",
            (skill_row["name"],),
        ).fetchone()
        if not doc or doc["body"] is None:
            _die(f"upstream.db missing SKILL.md document for {skill_row['name']}")
        print(_sanitize_terminal_text(doc["body"]))
        extras = [f for f in files if f != "SKILL.md"]
        if extras:
            names = ", ".join(_s1(_topic_display_name(f)) for f in extras)
            print(f"\n[TOPICS] Companion guides for {_s1(skill_row['name'])}: {names}")
            print(f"  Read one: {_fmt_skill_cmd(cli, skill_row['name'])}")
        hint = asset_hint_for_skill(skill_row["name"], meta)
        if hint:
            print(_sanitize_terminal_text(hint))
        return

    stem_fn = f"{target}.md"
    matched_fn = None
    for cand_fn in (target, stem_fn):
        exact = [fn for fn in files if fn == cand_fn]
        if exact:
            matched_fn = exact[0]
            break
    if matched_fn is None:
        for cand_fn in (target, stem_fn):
            ci = [fn for fn in files if fn.lower() == cand_fn.lower()]
            if len(ci) > 1:
                _die(f"ambiguous topic {target!r} in {skill_row['name']}: matches {', '.join(ci)}. Specify exact case.")
            if len(ci) == 1:
                matched_fn = ci[0]
                break
    if matched_fn is not None:
        fn = matched_fn
        doc = conn.execute(
            "SELECT * FROM skill_docs WHERE skill_name = ? AND filename = ?",
            (skill_row["name"], fn),
        ).fetchone()
        if not doc or doc["body"] is None:
            _die(f"upstream.db missing skill document {skill_row['name']}/{fn}")
        sub_filter = (req_section or "").strip()
        if sub_filter:
            all_rows = conn.execute(
                "SELECT * FROM skill_sections WHERE skill_name = ? AND filename = ? ORDER BY seq",
                (skill_row["name"], fn),
            ).fetchall()
            rows = _match_skill_sections(all_rows, sub_filter)
            if not rows:
                _die(f"no section matching {sub_filter!r} in {skill_row['name']}/{fn}")
            for r in rows:
                print(f"--- {_s1(r['section_id'])} ---")
                print(_sanitize_terminal_text(r["body"]))
                print()
            return
        body_bytes = len(doc["body"].encode("utf-8"))
        if not args.full and body_bytes > 30000:
            rows = conn.execute(
                "SELECT section_id, heading FROM skill_sections WHERE skill_name = ? AND filename = ? ORDER BY seq",
                (skill_row["name"], fn),
            ).fetchall()
            print(f"{_s1(skill_row['name'])}/{_s1(fn)} is {body_bytes:,} bytes ({len(rows)} sections). Sections:")
            for r in rows:
                print(f"  {_s1(r['section_id'])}  {_s1(r['heading'])}")
            topic_disp = _topic_display_name(fn)
            print(f"\nFetch one section: {_fmt_skill_cmd(cli, skill_row['name'], topic=topic_disp)}  (or pass --full)")
            return
        print(_sanitize_terminal_text(doc["body"]))
        hint = asset_hint_for_skill(skill_row["name"], meta)
        if hint:
            print(_sanitize_terminal_text(hint))
        return

    all_rows = conn.execute(
        "SELECT * FROM skill_sections WHERE skill_name = ? ORDER BY filename, seq",
        (skill_row["name"],),
    ).fetchall()
    rows = _match_skill_sections(all_rows, target)
    if rows:
        for r in rows:
            print(f"--- {_s1(r['section_id'])} ({_s1(r['filename'])}) ---")
            print(_sanitize_terminal_text(r["body"]))
            print()
        return

    _die(
        f"no topic or section matching {target!r} in {skill_row['name']}. "
        f"Run `{_fmt_skill_cmd(cli, skill_row['name'], toc=True)}`."
    )


def _verified_anchor(abs_dir):
    cwd_lex = Path(os.path.abspath(Path.cwd()))
    home_lex = Path(os.path.abspath(Path.home()))
    tmp_lex = Path(os.path.abspath(tempfile.gettempdir()))
    for candidate in (cwd_lex, home_lex, tmp_lex):
        if abs_dir == candidate or abs_dir.is_relative_to(candidate):
            return candidate.resolve(), abs_dir.relative_to(candidate)
    return Path("/"), abs_dir.relative_to("/")


def _open_verified_dir(target_dir, create=False):
    abs_dir = Path(os.path.abspath(target_dir))
    anchor, rel = _verified_anchor(abs_dir)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY
    cur_fd = os.open(anchor, dir_flags)
    cur_path = anchor
    nofollow_flags = dir_flags | os.O_NOFOLLOW
    try:
        for part in rel.parts:
            cur_path = cur_path / part
            try:
                next_fd = os.open(part, nofollow_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                except OSError as exc:
                    _die(f"cannot create directory {cur_path}: {exc}")
                try:
                    next_fd = os.open(part, nofollow_flags, dir_fd=cur_fd)
                except OSError as exc:
                    _die(f"refusing unsafe path component {cur_path}: {exc}")
            except OSError as exc:
                try:
                    lst = os.lstat(part, dir_fd=cur_fd)
                    if stat.S_ISLNK(lst.st_mode):
                        _die(f"refusing symlink path component: {cur_path}")
                    if not stat.S_ISDIR(lst.st_mode):
                        _die(f"path component is not a directory: {cur_path}")
                except OSError:
                    pass
                _die(f"unsafe directory component {cur_path}: {exc}")
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def _stage_asset_fd(row, parent_fd, seq=0, pin_fds_out=None, pinned_id_out=None, target_display=None):
    asset_label = row["name"] if "name" in row.keys() else row["filename"]
    if not _is_safe_filename(row["filename"]):
        _die(f"unsafe embedded asset filename: {row['filename']!r}")
    mode = _validate_asset_mode(row["mode"], asset_label)
    _validate_asset_content(row["content"], asset_label)

    wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    tfd = None
    pfd = None
    tid = None
    tmp_name = ""
    for _attempt in range(8):
        cand = f".sp.{os.getpid()}.{seq}.{os.urandom(4).hex()}.tmp"
        try:
            tfd = os.open(cand, wflags, 0o600, dir_fd=parent_fd)
            tmp_name = cand
            break
        except FileExistsError:
            continue
    if tfd is None:
        _die(f"failed to allocate temporary staging file for {asset_label}")

    staged_ok = False
    try:
        try:
            view = memoryview(row["content"])
            written = 0
            while written < len(view):
                written += os.write(tfd, view[written:])
            os.fsync(tfd)
            tst = os.fstat(tfd)
            tid = (tst.st_dev, tst.st_ino)
            if pin_fds_out is not None:
                if (tst.st_mode & 0o400) == 0:
                    os.fchmod(tfd, 0o600)
                pfd = os.open(tmp_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
                pst = os.fstat(pfd)
                if (pst.st_dev, pst.st_ino) != tid:
                    _die(f"staged asset changed during staging: {asset_label}")
            os.fchmod(tfd, mode)
            fd_to_close = tfd
            tfd = None
            os.close(fd_to_close)
            if pfd is not None:
                pin_fds_out.append(pfd)
                pfd = None
            if pinned_id_out is not None:
                pinned_id_out[:] = [tid]
            staged_ok = True
            return tmp_name, mode
        finally:
            if not staged_ok:
                tmp_disp_path = (target_display.parent / tmp_name) if target_display is not None else None
                tmp_disp = str(tmp_disp_path) if tmp_disp_path is not None else tmp_name
                if tid is None and tfd is not None:
                    try:
                        tst = os.fstat(tfd)
                        tid = (tst.st_dev, tst.st_ino)
                    except OSError:
                        pass
                if tid is not None and (tfd is not None or pfd is not None or pin_fds_out is None):
                    try:
                        removed = _unlink_if_owned_fd(parent_fd, tmp_name, {tid}, target_display=tmp_disp_path)
                        if not removed:
                            still_there = True
                            try:
                                os.lstat(tmp_name, dir_fd=parent_fd)
                            except FileNotFoundError:
                                still_there = False
                            except OSError:
                                still_there = True
                            if still_there:
                                try:
                                    _warn(f"preserving unverified staging entry at {tmp_disp} after staging failure")
                                except Exception:
                                    pass
                    except OSError as ul_exc:
                        try:
                            _warn(f"failed to remove staging file {tmp_disp} ({ul_exc})")
                        except Exception:
                            pass
                else:
                    try:
                        _warn(
                            f"could not verify ownership of staging file {tmp_disp} after staging failure; "
                            f"preserving entry to avoid deleting unowned data"
                        )
                    except Exception:
                        pass
    finally:
        for fd_var in (tfd, pfd):
            if fd_var is not None:
                try:
                    os.close(fd_var)
                except OSError:
                    pass
        tfd = None
        pfd = None


def _unlink_if_owned_fd(dir_fd, leaf_name, expected_ids, target_display=None):
    """Isolate leaf_name before verifying ownership so concurrent foreign files are not unlinked."""
    if not expected_ids:
        return False
    try:
        st = os.lstat(leaf_name, dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    if (st.st_dev, st.st_ino) not in expected_ids:
        return False
    claim_name = None
    for _ in range(16):
        cand = f".sp-rm-{os.getpid()}-{os.urandom(6).hex()}"
        try:
            os.lstat(cand, dir_fd=dir_fd)
        except FileNotFoundError:
            claim_name = cand
            break
    if claim_name is None:
        _die(f"could not allocate rollback claim name for {leaf_name}")
    try:
        os.rename(leaf_name, claim_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    claim_path = (target_display.parent / claim_name) if target_display is not None else claim_name
    try:
        cst = os.lstat(claim_name, dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    except OSError as exc:
        try:
            _warn(f"preserving unverified claim at {claim_path} after inspection failure ({exc})")
        except Exception:
            pass
        return False
    if (cst.st_dev, cst.st_ino) in expected_ids:
        try:
            os.unlink(claim_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            try:
                _warn(f"failed to remove claimed entry at {claim_path} ({exc}); retaining claim")
            except Exception:
                pass
            return False
        return True
    try:
        os.link(claim_name, leaf_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        try:
            os.unlink(claim_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    except OSError as exc:
        try:
            _warn(f"preserving unowned entry at {claim_path} after rollback race ({exc})")
        except Exception:
            pass
    return False


def _publish_staged_asset_fd(
    row,
    mode,
    tmp_name,
    parent_fd,
    leaf_name,
    target_display,
    force=False,
    created_id_out=None,
    pin_fds_out=None,
    expected_tmp_id=None,
    pin_fd=None,
):
    wflags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

    def _cleanup_staged_tmp():
        if expected_tmp_id is not None:
            try:
                _unlink_if_owned_fd(
                    parent_fd, tmp_name, {expected_tmp_id}, target_display=target_display.parent / tmp_name
                )
            except OSError:
                pass
        else:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass

    def _verify_staged_tmp():
        if expected_tmp_id is None:
            return
        tst = os.lstat(tmp_name, dir_fd=parent_fd)
        if (tst.st_dev, tst.st_ino) != expected_tmp_id:
            _die(f"staged asset changed before publication: {target_display}")

    def _verify_published_dest():
        if expected_tmp_id is None:
            return
        dst = os.lstat(leaf_name, dir_fd=parent_fd)
        if (dst.st_dev, dst.st_ino) != expected_tmp_id:
            _die(f"staged asset changed during publication: {target_display}")

    try:
        if force:
            try:
                cur_st = os.lstat(leaf_name, dir_fd=parent_fd)
                if stat.S_ISLNK(cur_st.st_mode):
                    _die(f"refusing symlink destination: {target_display}")
                if stat.S_ISDIR(cur_st.st_mode):
                    _die(f"destination is a directory: {target_display}")
            except FileNotFoundError:
                pass
            _verify_staged_tmp()
            os.replace(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            _verify_published_dest()
        else:
            try:
                _verify_staged_tmp()
                linked = False
                if pin_fd is not None:
                    try:
                        os.link(f"/proc/self/fd/{pin_fd}", leaf_name, dst_dir_fd=parent_fd, follow_symlinks=True)
                        linked = True
                    except FileExistsError:
                        _die(f"destination exists (pass --force to overwrite): {target_display}")
                    except OSError:
                        linked = False
                if not linked:
                    _verify_staged_tmp()
                    try:
                        os.link(tmp_name, leaf_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                        linked = True
                    except FileExistsError:
                        _die(f"destination exists (pass --force to overwrite): {target_display}")
                    except OSError as exc:
                        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTSUP):
                            raise
                        if created_id_out is not None:
                            created_id_out[:] = []
                        dfd = None
                        opened_ok = False
                        fallback_ids = set()
                        pinned_fallback = False
                        succeeded = False
                        try:
                            try:
                                dfd = os.open(leaf_name, wflags, mode, dir_fd=parent_fd)
                            except FileExistsError:
                                _die(f"destination exists (pass --force to overwrite): {target_display}")
                            opened_ok = True
                            fst = os.fstat(dfd)
                            fid = (fst.st_dev, fst.st_ino)
                            fallback_ids.add(fid)
                            if pin_fds_out is not None:
                                try:
                                    pin_fds_out.append(os.dup(dfd))
                                    pinned_fallback = True
                                except OSError:
                                    pass
                            if created_id_out is not None:
                                created_id_out[:] = [fid] if (pin_fds_out is None or pinned_fallback) else []
                            view = memoryview(row["content"])
                            written = 0
                            while written < len(view):
                                written += os.write(dfd, view[written:])
                            os.fsync(dfd)
                            os.fchmod(dfd, mode)
                            if pin_fds_out is not None and not pinned_fallback:
                                pin_fds_out.append(dfd)
                                dfd = None
                                pinned_fallback = True
                            else:
                                fd_to_close = dfd
                                dfd = None
                                os.close(fd_to_close)
                            if created_id_out is not None:
                                created_id_out[:] = [fid] if (pin_fds_out is None or pinned_fallback) else []
                            dst = os.lstat(leaf_name, dir_fd=parent_fd)
                            if (dst.st_dev, dst.st_ino) != fid:
                                _die(f"destination changed during fallback write: {target_display}")
                            succeeded = True
                        finally:
                            was_opened = opened_ok or (dfd is not None)
                            try:
                                if dfd is not None and not succeeded:
                                    if not fallback_ids:
                                        try:
                                            fst = os.fstat(dfd)
                                            fid = (fst.st_dev, fst.st_ino)
                                            fallback_ids.add(fid)
                                        except OSError:
                                            pass
                                    if fallback_ids and not pinned_fallback and pin_fds_out is not None:
                                        try:
                                            pin_fds_out.append(os.dup(dfd))
                                            pinned_fallback = True
                                        except OSError:
                                            pass
                            finally:
                                try:
                                    if not succeeded:
                                        if fallback_ids and (pin_fds_out is None or pinned_fallback or dfd is not None):
                                            removed = _unlink_if_owned_fd(
                                                parent_fd, leaf_name, fallback_ids, target_display=target_display
                                            )
                                            if removed and created_id_out is not None:
                                                created_id_out[:] = []
                                            elif (
                                                not removed
                                                and created_id_out is not None
                                                and (pin_fds_out is None or pinned_fallback)
                                            ):
                                                created_id_out[:] = list(fallback_ids)
                                        else:
                                            if created_id_out is not None:
                                                created_id_out[:] = []
                                            if was_opened:
                                                try:
                                                    _warn(
                                                        f"could not verify ownership of {target_display} after fallback failure; "
                                                        f"preserving entry to avoid deleting unowned data"
                                                    )
                                                except Exception:
                                                    pass
                                finally:
                                    fd_to_close = dfd
                                    dfd = None
                                    if fd_to_close is not None:
                                        try:
                                            os.close(fd_to_close)
                                        except OSError:
                                            pass
                if linked:
                    _verify_published_dest()
            finally:
                _cleanup_staged_tmp()
    except BaseException:
        _cleanup_staged_tmp()
        raise


def _safe_write_asset_fd(row, parent_fd, leaf_name, target_display, force=False):
    if not _is_safe_filename(row["filename"]) or not _is_safe_filename(leaf_name):
        _die(f"unsafe embedded asset filename: {row['filename']!r}")
    asset_label = row["name"] if "name" in row.keys() else row["filename"]
    _validate_asset_mode(row["mode"], asset_label)
    _validate_asset_content(row["content"], asset_label)

    try:
        st = os.lstat(leaf_name, dir_fd=parent_fd)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            _die(f"refusing symlink destination: {target_display}")
        if stat.S_ISDIR(st.st_mode):
            _die(f"destination is a directory: {target_display}")
        if not force:
            _die(f"destination exists (pass --force to overwrite): {target_display}")

    pin_fds = []
    pinned_id = []
    try:
        tmp_name, mode = _stage_asset_fd(
            row, parent_fd, seq=0, pin_fds_out=pin_fds, pinned_id_out=pinned_id, target_display=target_display
        )
        _publish_staged_asset_fd(
            row,
            mode,
            tmp_name,
            parent_fd,
            leaf_name,
            target_display,
            force=force,
            expected_tmp_id=pinned_id[0] if pinned_id else None,
            pin_fd=pin_fds[-1] if pin_fds else None,
        )
    finally:
        while pin_fds:
            pfd = pin_fds.pop()
            try:
                os.close(pfd)
            except OSError:
                pass


def _print_safe(text):
    """Print a line without failing on non-UTF-8 stdout locales."""
    enc = sys.stdout.encoding or "utf-8"
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode(enc, errors="backslashreplace").decode(enc, errors="strict"))


def _open_pin_fd(leaf_name, dir_fd):
    """Open a pinned fd for leaf_name, falling back to O_PATH on EACCES where supported."""
    try:
        return os.open(leaf_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd), False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _die(f"refusing symlink destination: {leaf_name}")
        if exc.errno == errno.EACCES and hasattr(os, "O_PATH"):
            try:
                return os.open(leaf_name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dir_fd), True
            except OSError as path_exc:
                if path_exc.errno == errno.ELOOP:
                    _die(f"refusing symlink destination: {leaf_name}")
                raise
        raise


def _backup_existing_fd(
    dir_fd,
    leaf_name,
    seq,
    pin_fds_out=None,
    backups_out=None,
    preserved_backups_out=None,
    target_display=None,
    backup_ids_out=None,
    backup_fds_out=None,
):
    """Back up an existing regular destination file in dir_fd before --force overwrite."""
    try:
        st = os.lstat(leaf_name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, None
    if stat.S_ISLNK(st.st_mode):
        _die(f"refusing symlink destination: {leaf_name}")
    if stat.S_ISDIR(st.st_mode):
        _die(f"refusing directory destination: {leaf_name}")
    if not stat.S_ISREG(st.st_mode):
        _die(f"refusing non-regular destination: {leaf_name}")
    try:
        orig_pfd, orig_is_opath = _open_pin_fd(leaf_name, dir_fd)
    except FileNotFoundError:
        return None, None
    try:
        orig_st = os.fstat(orig_pfd)
        if stat.S_ISLNK(orig_st.st_mode):
            _die(f"refusing symlink destination: {leaf_name}")
        if stat.S_ISDIR(orig_st.st_mode):
            _die(f"refusing directory destination: {leaf_name}")
        if not stat.S_ISREG(orig_st.st_mode):
            _die(f"refusing non-regular destination: {leaf_name}")
        orig_id = (orig_st.st_dev, orig_st.st_ino)
        for _ in range(16):
            bak_name = f".sp-bak-{os.getpid()}-{seq}-{os.urandom(6).hex()}"
            bak_disp = str(target_display.parent / bak_name) if target_display is not None else bak_name
            try:
                os.link(leaf_name, bak_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
                if preserved_backups_out is not None:
                    preserved_backups_out.add(bak_name)
                if backups_out is not None:
                    backups_out.append(bak_name)
                try:
                    bst = os.lstat(bak_name, dir_fd=dir_fd)
                except BaseException as exc:
                    try:
                        _warn(f"failed to stat backup {bak_disp} ({exc}); preserving backup")
                    except Exception:
                        pass
                    raise
                if (bst.st_dev, bst.st_ino) != orig_id:
                    try:
                        _warn(f"backup file changed during backup at {bak_disp}; preserving entry")
                    except Exception:
                        pass
                    _die(f"backup file changed during backup: {bak_disp}")
                if pin_fds_out is not None:
                    kept_fd = orig_pfd
                    pin_fds_out.append(kept_fd)
                    orig_pfd = None
                    if backup_fds_out is not None:
                        backup_fds_out[bak_name] = kept_fd
                if backup_ids_out is not None:
                    backup_ids_out[bak_name] = orig_id
                return bak_name, orig_id
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOTSUP):
                    raise
                if orig_is_opath:
                    src_fd = os.open(leaf_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                    try:
                        src_st = os.fstat(src_fd)
                        if not stat.S_ISREG(src_st.st_mode) or (src_st.st_dev, src_st.st_ino) != orig_id:
                            _die(f"destination changed during backup: {leaf_name}")
                        chunks = []
                        while True:
                            chunk = os.read(src_fd, 65536)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        orig_data = b"".join(chunks)
                        orig_mode = stat.S_IMODE(src_st.st_mode)
                    finally:
                        fd_to_close = src_fd
                        src_fd = None
                        if fd_to_close is not None:
                            try:
                                os.close(fd_to_close)
                            except OSError:
                                pass
                else:
                    os.lseek(orig_pfd, 0, os.SEEK_SET)
                    chunks = []
                    while True:
                        chunk = os.read(orig_pfd, 65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    orig_data = b"".join(chunks)
                    orig_mode = stat.S_IMODE(orig_st.st_mode)
                bak_disp_path = (target_display.parent / bak_name) if target_display is not None else None
                dst_fd = os.open(bak_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
                bak_pfd = None
                bak_id = None
                bak_ok = False
                try:
                    try:
                        view = memoryview(orig_data)
                        written = 0
                        while written < len(view):
                            written += os.write(dst_fd, view[written:])
                        os.fsync(dst_fd)
                        dst_st = os.fstat(dst_fd)
                        bak_id = (dst_st.st_dev, dst_st.st_ino)
                        if (dst_st.st_mode & 0o400) == 0:
                            os.fchmod(dst_fd, 0o600)
                        bak_pfd = os.open(bak_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                        bp_st = os.fstat(bak_pfd)
                        if (bp_st.st_dev, bp_st.st_ino) != bak_id:
                            _die(f"backup file changed during copy: {bak_disp}")
                        os.fchmod(dst_fd, orig_mode)
                        fd_to_close = dst_fd
                        dst_fd = None
                        os.close(fd_to_close)
                        pst = os.lstat(bak_name, dir_fd=dir_fd)
                        if (pst.st_dev, pst.st_ino) != bak_id:
                            _die(f"backup file changed during copy: {bak_disp}")
                        if pin_fds_out is not None and bak_pfd is not None:
                            kept_bak_fd = bak_pfd
                            pin_fds_out.append(kept_bak_fd)
                            bak_pfd = None
                            if backup_fds_out is not None:
                                backup_fds_out[bak_name] = kept_bak_fd
                        if pin_fds_out is not None and orig_pfd is not None:
                            pin_fds_out.append(orig_pfd)
                            orig_pfd = None
                        bak_ok = True
                    finally:
                        if not bak_ok:
                            if bak_id is None and dst_fd is not None:
                                try:
                                    dst_st = os.fstat(dst_fd)
                                    bak_id = (dst_st.st_dev, dst_st.st_ino)
                                except OSError:
                                    pass
                            if bak_id is not None and (dst_fd is not None or bak_pfd is not None):
                                try:
                                    removed = _unlink_if_owned_fd(dir_fd, bak_name, {bak_id}, target_display=bak_disp_path)
                                    if not removed:
                                        still_there = True
                                        try:
                                            os.lstat(bak_name, dir_fd=dir_fd)
                                        except FileNotFoundError:
                                            still_there = False
                                        except OSError:
                                            still_there = True
                                        if still_there:
                                            try:
                                                _warn(f"preserving unverified backup entry at {bak_disp} after copy-backup failure")
                                            except Exception:
                                                pass
                                except OSError as ul_exc:
                                    if ul_exc.errno != errno.ENOENT:
                                        try:
                                            _warn(f"failed to remove incomplete backup {bak_disp} ({ul_exc})")
                                        except Exception:
                                            pass
                            else:
                                try:
                                    _warn(
                                        f"could not verify ownership of backup {bak_disp} after copy-backup failure; "
                                        f"preserving entry to avoid deleting unowned data"
                                    )
                                except Exception:
                                    pass
                finally:
                    for fd_var in (dst_fd, bak_pfd):
                        if fd_var is not None:
                            try:
                                os.close(fd_var)
                            except OSError:
                                pass
                    dst_fd = None
                    bak_pfd = None
                if preserved_backups_out is not None:
                    preserved_backups_out.add(bak_name)
                if backups_out is not None:
                    backups_out.append(bak_name)
                if backup_ids_out is not None:
                    backup_ids_out[bak_name] = bak_id
                return bak_name, orig_id
        _die(f"could not allocate backup file for {leaf_name}")
    finally:
        fd_to_close = orig_pfd
        orig_pfd = None
        if fd_to_close is not None:
            try:
                os.close(fd_to_close)
            except OSError:
                pass


def _restore_backup_if_owned_fd(
    dir_fd, pub_name, bak_name, orig_id, expected_ids, target_display, bak_id=None, bak_fd=None
):
    """Restore backed-up file only if pub_name is still absent or owned; return True if backup can be removed."""
    def _backup_matches_expected():
        if bak_id is None:
            return True
        try:
            bst = os.lstat(bak_name, dir_fd=dir_fd)
        except OSError:
            return False
        return (bst.st_dev, bst.st_ino) == bak_id

    try:
        st = os.lstat(pub_name, dir_fd=dir_fd)
    except FileNotFoundError:
        st = None
    if st is not None:
        cur_id = (st.st_dev, st.st_ino)
        if cur_id == orig_id:
            return True
        if cur_id not in expected_ids:
            try:
                _warn(
                    f"refusing to overwrite foreign entry at {target_display} during rollback; "
                    f"preserving backup at {target_display.parent / bak_name}"
                )
            except Exception:
                pass
            return False
    if not _backup_matches_expected():
        try:
            _warn(
                f"refusing to restore unverified backup at {target_display.parent / bak_name} for {target_display}; "
                f"preserving backup"
            )
        except Exception:
            pass
        return False
    if st is not None:
        if not _unlink_if_owned_fd(dir_fd, pub_name, expected_ids, target_display=target_display):
            try:
                _warn(
                    f"failed to restore {target_display} during rollback; "
                    f"preserving backup at {target_display.parent / bak_name}"
                )
            except Exception:
                pass
            return False
    if not _backup_matches_expected():
        try:
            _warn(
                f"refusing to restore unverified backup at {target_display.parent / bak_name} for {target_display}; "
                f"preserving backup"
            )
        except Exception:
            pass
        return False
    if bak_fd is not None:
        try:
            os.link(f"/proc/self/fd/{bak_fd}", pub_name, dst_dir_fd=dir_fd, follow_symlinks=True)
        except OSError as exc:
            if not _backup_matches_expected():
                try:
                    _warn(
                        f"refusing to restore unverified backup at {target_display.parent / bak_name} for {target_display}; "
                        f"preserving backup"
                    )
                except Exception:
                    pass
                return False
            if exc.errno not in (
                errno.ENOENT,
                errno.ENOSYS,
                errno.EPERM,
                errno.EOPNOTSUPP,
                errno.ENOTSUP,
                errno.EXDEV,
                errno.EINVAL,
            ):
                raise
            rdf = None
            rpin_fd = None
            rfid = None
            opened_rdf = False
            cp_ok = False
            try:
                try:
                    try:
                        os.lseek(bak_fd, 0, os.SEEK_SET)
                        chunks = []
                        while True:
                            chunk = os.read(bak_fd, 65536)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        bak_data = b"".join(chunks)
                        bak_mode = stat.S_IMODE(os.fstat(bak_fd).st_mode)
                        rdf = os.open(pub_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
                        opened_rdf = True
                        rfst = os.fstat(rdf)
                        rfid = (rfst.st_dev, rfst.st_ino)
                        if (rfst.st_mode & 0o400) == 0:
                            os.fchmod(rdf, 0o600)
                        rpin_fd = os.open(pub_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                        rpst = os.fstat(rpin_fd)
                        if (rpst.st_dev, rpst.st_ino) != rfid:
                            try:
                                _warn(
                                    f"restored {target_display} changed during restore; "
                                    f"preserving backup at {target_display.parent / bak_name}"
                                )
                            except Exception:
                                pass
                            return False
                        view = memoryview(bak_data)
                        written = 0
                        while written < len(view):
                            written += os.write(rdf, view[written:])
                        os.fsync(rdf)
                        os.fchmod(rdf, bak_mode)
                        fd_to_close = rdf
                        rdf = None
                        os.close(fd_to_close)
                        dst_st = os.lstat(pub_name, dir_fd=dir_fd)
                        if (dst_st.st_dev, dst_st.st_ino) != rfid:
                            try:
                                _warn(
                                    f"restored {target_display} changed during restore; "
                                    f"preserving backup at {target_display.parent / bak_name}"
                                )
                            except Exception:
                                pass
                            return False
                        cp_ok = True
                        return True
                    finally:
                        if not cp_ok and opened_rdf:
                            if rfid is None and rdf is not None:
                                try:
                                    rfst = os.fstat(rdf)
                                    rfid = (rfst.st_dev, rfst.st_ino)
                                except OSError:
                                    pass
                            if rfid is not None and (rdf is not None or rpin_fd is not None):
                                try:
                                    removed = _unlink_if_owned_fd(
                                        dir_fd, pub_name, {rfid}, target_display=target_display
                                    )
                                    if not removed:
                                        still_there = True
                                        try:
                                            os.lstat(pub_name, dir_fd=dir_fd)
                                        except FileNotFoundError:
                                            still_there = False
                                        except OSError:
                                            still_there = True
                                        if still_there:
                                            try:
                                                _warn(
                                                    f"preserving unverified destination at {target_display} "
                                                    f"after failed restore"
                                                )
                                            except Exception:
                                                pass
                                except OSError as ul_exc:
                                    try:
                                        _warn(f"failed to remove partial restore {target_display} ({ul_exc})")
                                    except Exception:
                                        pass
                            else:
                                try:
                                    _warn(
                                        f"could not verify ownership of {target_display} after failed restore; "
                                        f"preserving entry to avoid deleting unowned data"
                                    )
                                except Exception:
                                    pass
                finally:
                    for fd_var in (rdf, rpin_fd):
                        if fd_var is not None:
                            try:
                                os.close(fd_var)
                            except OSError:
                                pass
                    rdf = None
                    rpin_fd = None
            except OSError as cp_exc:
                try:
                    _warn(
                        f"failed to restore {target_display} via descriptor ({cp_exc}); "
                        f"preserving backup at {target_display.parent / bak_name}"
                    )
                except Exception:
                    pass
                return False
            except BaseException as cp_exc:
                try:
                    _warn(
                        f"interrupted restoring {target_display} via descriptor ({cp_exc}); "
                        f"preserving backup at {target_display.parent / bak_name}"
                    )
                except Exception:
                    pass
                raise
        if bak_id is not None:
            try:
                rst = os.lstat(pub_name, dir_fd=dir_fd)
            except OSError:
                rst = None
            if rst is None or (rst.st_dev, rst.st_ino) != bak_id:
                try:
                    _warn(
                        f"restored {target_display} did not match verified backup at {target_display.parent / bak_name}; "
                        f"preserving backup"
                    )
                except Exception:
                    pass
                return False
        return True
    if bak_id is not None:
        try:
            _warn(
                f"refusing to restore unverified backup at {target_display.parent / bak_name} without descriptor; "
                f"preserving backup"
            )
        except Exception:
            pass
        return False
    os.link(bak_name, pub_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
    return True


def cmd_asset(args):
    conn, _, meta = connect()
    cli = _cli_name(meta)
    if args.list or not args.name:
        rows = conn.execute("SELECT name, mode, size, sha256 FROM assets ORDER BY name").fetchall()
        for r in rows:
            mode_val = r["mode"]
            mode_str = (
                oct(mode_val)[2:]
                if not isinstance(mode_val, bool) and isinstance(mode_val, int) and 0 <= mode_val <= 0o777
                else f"!{mode_val!r}"
            )
            _print_safe(
                f"{_s1(r['name']):<36} mode={_s1(mode_str):>4}  "
                f"{_s1(str(r['size'])):>7} B  {_s1(str(r['sha256'])[:12])}"
            )
        return

    if not args.dest:
        sys.exit(f"usage: {cli} asset <name> <dest> [--force]")

    row = conn.execute("SELECT * FROM assets WHERE name = ?", (args.name,)).fetchone()
    if not row:
        _die(f"unknown asset: {args.name}. Run `{cli} asset --list`.")
    if not _is_safe_filename(row["filename"]):
        _die(f"unsafe asset filename in upstream.db: {row['filename']!r}")
    _validate_asset_mode(row["mode"], row["name"])
    _validate_asset_content(row["content"], row["name"])

    companions = _meta_json(meta, "asset_companions_json", {})
    comp_rows = []
    for comp_name in companions.get(row["name"], ()):
        comp = conn.execute("SELECT * FROM assets WHERE name = ?", (comp_name,)).fetchone()
        if not comp:
            _die(f"missing companion asset in upstream.db: {comp_name}")
        if not _is_safe_filename(comp["filename"]):
            _die(f"unsafe companion filename in upstream.db: {comp['filename']!r}")
        _validate_asset_mode(comp["mode"], comp["name"])
        _validate_asset_content(comp["content"], comp["name"])
        comp_rows.append(comp)
    conn.close()

    dest = Path(args.dest).expanduser()
    abs_dest = Path(os.path.abspath(dest))
    if abs_dest == Path("/"):
        sys.exit("destination cannot be root directory")

    prelim_write_name = (
        row["filename"]
        if (abs_dest.exists() and not abs_dest.is_symlink() and abs_dest.is_dir())
        else abs_dest.name
    )
    seen_names = {prelim_write_name: row["name"]}
    for comp in comp_rows:
        if comp["filename"] in seen_names:
            sys.exit(
                f"destination filename collision: {_s1(comp['filename'])!r} is targeted by both "
                f"{_s1(seen_names[comp['filename']])} and {_s1(comp['name'])}"
            )
        seen_names[comp["filename"]] = comp["name"]

    parent_fd = _open_verified_dir(abs_dest.parent, create=True)
    try:
        target_dir_fd = None
        try:
            leaf = abs_dest.name
            try:
                st = os.lstat(leaf, dir_fd=parent_fd)
            except FileNotFoundError:
                st = None
            if st is not None and stat.S_ISLNK(st.st_mode):
                sys.exit(f"refusing symlink destination: {_s1(str(dest))}")
            if st is not None and stat.S_ISDIR(st.st_mode):
                target_dir_fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                write_fd = target_dir_fd
                write_name = row["filename"]
                target_display = dest / write_name
            else:
                write_fd = parent_fd
                write_name = leaf
                target_display = dest

            planned = [(row, write_name, target_display, None)]
            seen_actual = {write_name: row["name"]}
            for comp in comp_rows:
                if comp["filename"] in seen_actual:
                    sys.exit(
                        f"destination filename collision: {_s1(comp['filename'])!r} is targeted by both "
                        f"{_s1(seen_actual[comp['filename']])} and {_s1(comp['name'])}"
                    )
                seen_actual[comp["filename"]] = comp["name"]
                planned.append((comp, comp["filename"], target_display.parent / comp["filename"], row["name"]))

            staged = []
            published = []
            backups = []
            backup_ids = {}
            backup_fds = {}
            preserved_backups = set()
            pin_fds = []
            committed = False
            try:
                try:
                    for idx, (item_row, item_write_name, item_display, primary_name) in enumerate(planned):
                        _validate_asset_mode(item_row["mode"], item_row["name"])
                        _validate_asset_content(item_row["content"], item_row["name"])
                        if not _is_safe_filename(item_write_name):
                            _die(f"unsafe embedded asset filename: {item_write_name!r}")
                        try:
                            ist = os.lstat(item_write_name, dir_fd=write_fd)
                        except FileNotFoundError:
                            ist = None
                        if ist is not None:
                            if stat.S_ISLNK(ist.st_mode):
                                _die(f"refusing symlink destination: {item_display}")
                            if stat.S_ISDIR(ist.st_mode):
                                _die(f"refusing directory destination: {item_display}")
                            if not args.force:
                                _die(f"destination already exists: {item_display} (pass --force to overwrite)")
                        pin_before = len(pin_fds)
                        stage_params = inspect.signature(_stage_asset_fd).parameters
                        if "pinned_id_out" in stage_params:
                            pinned_id_holder = []
                            tmp_name, mode = _stage_asset_fd(
                                item_row,
                                write_fd,
                                seq=idx,
                                pin_fds_out=pin_fds,
                                pinned_id_out=pinned_id_holder,
                                target_display=item_display,
                            )
                            if len(pin_fds) <= pin_before or not pinned_id_holder:
                                _die(f"failed to pin staged asset: {item_display}")
                            pinned_tmp_id = pinned_id_holder[0]
                            staged_pin_fd = pin_fds[-1]
                        else:
                            if "pin_fds_out" in stage_params:
                                tmp_name, mode = _stage_asset_fd(item_row, write_fd, seq=idx, pin_fds_out=pin_fds)
                            else:
                                tmp_name, mode = _stage_asset_fd(item_row, write_fd, seq=idx)
                            try:
                                if len(pin_fds) <= pin_before:
                                    pfd = os.open(tmp_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=write_fd)
                                    pin_fds.append(pfd)
                                pst = os.fstat(pin_fds[-1])
                            except BaseException as pin_exc:
                                try:
                                    _warn(
                                        f"could not verify ownership of staging file {item_display.parent / tmp_name} "
                                        f"after pin failure ({pin_exc}); preserving entry"
                                    )
                                except Exception:
                                    pass
                                raise
                            pinned_tmp_id = (pst.st_dev, pst.st_ino)
                            staged_pin_fd = pin_fds[-1]
                        staged.append(
                            (
                                item_row,
                                mode,
                                tmp_name,
                                item_write_name,
                                item_display,
                                primary_name,
                                pinned_tmp_id,
                                staged_pin_fd,
                            )
                        )

                    try:
                        for (
                            item_row,
                            mode,
                            tmp_name,
                            item_write_name,
                            item_display,
                            primary_name,
                            pinned_tmp_id,
                            staged_pin_fd,
                        ) in staged:
                            tmp_st = os.lstat(tmp_name, dir_fd=write_fd)
                            path_tmp_id = (tmp_st.st_dev, tmp_st.st_ino)
                            if pinned_tmp_id is not None and path_tmp_id != pinned_tmp_id:
                                _die(f"staged asset changed before publication: {item_display}")
                            tmp_id = pinned_tmp_id
                            bak_name = None
                            orig_id = None
                            created_id = None
                            if args.force:
                                bak_sig = inspect.signature(_backup_existing_fd)
                                bak_params = bak_sig.parameters
                                bak_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in bak_params.values())
                                if bak_kwargs or "backup_fds_out" in bak_params:
                                    bak_name, orig_id = _backup_existing_fd(
                                        write_fd,
                                        item_write_name,
                                        seq=len(published),
                                        pin_fds_out=pin_fds,
                                        backups_out=backups,
                                        preserved_backups_out=preserved_backups,
                                        target_display=item_display,
                                        backup_ids_out=backup_ids,
                                        backup_fds_out=backup_fds,
                                    )
                                elif "backup_ids_out" in bak_params:
                                    bak_name, orig_id = _backup_existing_fd(
                                        write_fd,
                                        item_write_name,
                                        seq=len(published),
                                        pin_fds_out=pin_fds,
                                        backups_out=backups,
                                        preserved_backups_out=preserved_backups,
                                        target_display=item_display,
                                    )
                                else:
                                    bak_name, orig_id = _backup_existing_fd(
                                        write_fd, item_write_name, seq=len(published), pin_fds_out=pin_fds
                                    )
                                if bak_name is not None:
                                    preserved_backups.add(bak_name)
                                    if bak_name not in backups:
                                        backups.append(bak_name)
                                    if bak_name not in backup_ids and orig_id is not None:
                                        backup_ids[bak_name] = orig_id
                                    expected_ids = {orig_id}
                                    if tmp_id is not None:
                                        expected_ids.add(tmp_id)
                                    published.append((item_write_name, bak_name, item_display, orig_id, expected_ids))
                            if bak_name is None:
                                created_id = [tmp_id] if tmp_id is not None else []
                                published.append((item_write_name, None, item_display, None, created_id))
                            _publish_staged_asset_fd(
                                item_row,
                                mode,
                                tmp_name,
                                write_fd,
                                item_write_name,
                                item_display,
                                force=args.force,
                                created_id_out=created_id,
                                pin_fds_out=pin_fds,
                                expected_tmp_id=pinned_tmp_id,
                                pin_fd=staged_pin_fd,
                            )
                    except BaseException:
                        for _, bak_name, _, _, _ in published:
                            if bak_name is not None:
                                preserved_backups.add(bak_name)
                        for pub_name, bak_name, pub_display, orig_id, expected_ids in reversed(published):
                            try:
                                if bak_name is not None:
                                    if _restore_backup_if_owned_fd(
                                        write_fd,
                                        pub_name,
                                        bak_name,
                                        orig_id,
                                        expected_ids,
                                        pub_display,
                                        bak_id=backup_ids.get(bak_name),
                                        bak_fd=backup_fds.get(bak_name),
                                    ):
                                        preserved_backups.discard(bak_name)
                                else:
                                    _unlink_if_owned_fd(
                                        write_fd, pub_name, set(expected_ids or ()), target_display=pub_display
                                    )
                            except OSError as rb_exc:
                                try:
                                    if bak_name is not None:
                                        _warn(
                                            f"failed to restore {pub_display} during rollback ({rb_exc}); "
                                            f"preserving backup at {pub_display.parent / bak_name}"
                                        )
                                    else:
                                        _warn(f"failed to remove {pub_display} during rollback ({rb_exc})")
                                except Exception:
                                    pass
                        raise
                    else:
                        committed = True
                finally:
                    for bak_name in backups:
                        if not committed and bak_name in preserved_backups:
                            continue
                        bid = backup_ids.get(bak_name)
                        if bid is not None:
                            try:
                                _unlink_if_owned_fd(
                                    write_fd,
                                    bak_name,
                                    {bid},
                                    target_display=target_display.parent / bak_name,
                                )
                            except OSError:
                                pass
                    for _, _, tmp_name, _, item_display, _, pinned_tmp_id, _ in staged:
                        if pinned_tmp_id is not None:
                            try:
                                _unlink_if_owned_fd(
                                    write_fd,
                                    tmp_name,
                                    {pinned_tmp_id},
                                    target_display=item_display.parent / tmp_name,
                                )
                            except OSError:
                                pass
            finally:
                while pin_fds:
                    pfd = pin_fds.pop()
                    try:
                        os.close(pfd)
                    except OSError:
                        pass
            for item_row, _, _, _, item_display, primary_name, _, _ in staged:
                if primary_name is None:
                    mode_str = oct(item_row["mode"])[2:] if isinstance(item_row["mode"], int) else str(item_row["mode"])
                    _print_safe(
                        f"extracted {_s1(item_row['name'])} -> {_s1(str(item_display))} "
                        f"({_s1(str(item_row['size']))} bytes, mode {_s1(mode_str)})"
                    )
                else:
                    _print_safe(
                        f"extracted {_s1(item_row['name'])} -> {_s1(str(item_display))} "
                        f"(companion of {_s1(primary_name)})"
                    )
        finally:
            if target_dir_fd is not None:
                os.close(target_dir_fd)
    finally:
        os.close(parent_fd)


_LOCAL_SCOUT_OFFLINE_GUARD = r"""
def _install_offline_guard(mod, allow_osv):
    if allow_osv == "1":
        return
    import urllib.request
    scan_err = getattr(mod, "ScanError", RuntimeError)
    msg = "offline mode: OSV lookup disabled (pass --allow-osv to query api.osv.dev)"
    def _blocked(*_args, **_kwargs):
        raise scan_err(msg)
    urllib.request.urlopen = _blocked
    opener_cls = getattr(urllib.request, "OpenerDirector", None)
    if opener_cls is not None and hasattr(opener_cls, "open"):
        opener_cls.open = _blocked
    net_cls = getattr(mod, "Net", None)
    if net_cls is None or not hasattr(net_cls, "_request"):
        raise RuntimeError("offline guard failed: missing Net._request transport")
    for attr in ("_request", "api", "raw", "get", "get_json", "post_json", "request"):
        if hasattr(net_cls, attr):
            setattr(net_cls, attr, _blocked)
"""

_LOCAL_SCOUT_AGENT_SHIM = _LOCAL_SCOUT_OFFLINE_GUARD + r"""
import importlib.machinery, importlib.util, inspect, json, os, sys
scout_path, target_dir, human_cmd, allow_osv = sys.argv[1:5]
loader = importlib.machinery.SourceFileLoader("luddite_scout_mod", scout_path)
spec = importlib.util.spec_from_loader("luddite_scout_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
try:
    _install_offline_guard(mod, allow_osv)
    if not os.path.isdir(target_dir):
        out, code = mod.agent_error("dir-unreadable"), 1
    else:
        report = mod.scan_dir(target_dir, "local/checkout", "0" * 40)
        params = inspect.signature(mod.agent_report).parameters
        if len(params) >= 3:
            out = mod.agent_report(report, human_cmd, {"name": None, "commit": None})
        else:
            out = mod.agent_report(report, human_cmd)
        code = 0
except mod.AgentGuardError:
    out, code = mod.agent_error("guard"), 1
except ValueError:
    out, code = mod.agent_error("scan-failed"), 2
except Exception:
    key = "dir-unreadable" if not os.path.isdir(target_dir) else "scan-failed"
    out, code = mod.agent_error(key), 1
print(json.dumps(out, indent=2, ensure_ascii=True))
sys.exit(code)
"""

_LOCAL_SCOUT_FULL_SHIM = _LOCAL_SCOUT_OFFLINE_GUARD + r"""
import importlib.machinery, importlib.util, inspect, sys
scout_path, target_dir, allow_osv, json_flag = sys.argv[1:5]
loader = importlib.machinery.SourceFileLoader("luddite_scout_mod", scout_path)
spec = importlib.util.spec_from_loader("luddite_scout_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
_install_offline_guard(mod, allow_osv)
argv = ["--dir", target_dir]
if json_flag == "1":
    argv.append("--json")
sys.argv = [scout_path, *argv]
params = inspect.signature(mod.main).parameters
rc = mod.main(argv) if len(params) >= 1 else mod.main()
sys.exit(0 if rc is None else int(rc))
"""

_SCOUT_REPORT_REQUIRED = {
    "tool", "version", "mode", "repository", "commit",
    "highest_severity", "complete", "checks", "full_report",
}
_SCOUT_REPORT_KEYS = _SCOUT_REPORT_REQUIRED | {"notice", "handoff"}
_SCOUT_ERROR_KEYS = {"tool", "version", "mode", "error", "message"}
_SCOUT_CHECK_REQUIRED = {"id", "name", "status", "counts", "rules"}
_SCOUT_CHECK_KEYS = _SCOUT_CHECK_REQUIRED | {
    "scorecard", "hidden_characters", "hidden_lines", "hidden_detail_truncated",
}
_SCOUT_SEVS = {"high", "medium", "low", "info"}
_SCOUT_RULE_KEYS = {"rule", "severity", "count", "description"}
_SCOUT_HIDDEN_CHAR_KEYS = {
    "file", "line", "column", "code_point", "unicode_name",
    "kind", "context", "in_regex_class", "in_regex_range",
}
_SCOUT_HIDDEN_LINE_KEYS = {"file", "line", "sampled", "unicode_escapes", "bidi_balanced"}
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


def _is_nonbool_int(val):
    return isinstance(val, int) and not isinstance(val, bool)


def _validate_scout_agent_payload(payload, is_dir=False):
    if not isinstance(payload, dict):
        return False
    if payload.get("tool") != "luddite-scout" or payload.get("mode") != "agent":
        return False
    if "error" in payload:
        if not set(payload).issubset(_SCOUT_ERROR_KEYS):
            return False
        if not isinstance(payload.get("error"), str) or not payload["error"]:
            return False
        return all(isinstance(payload[k], str) for k in ("version", "message") if k in payload)
    if not _SCOUT_REPORT_REQUIRED.issubset(payload) or not set(payload).issubset(_SCOUT_REPORT_KEYS):
        return False
    if not isinstance(payload["version"], str) or not isinstance(payload["full_report"], str):
        return False
    if "notice" in payload and not isinstance(payload["notice"], str):
        return False
    if "handoff" in payload and payload["handoff"] is not None and not isinstance(payload["handoff"], str):
        return False
    repo = payload["repository"]
    if repo is not None:
        if not isinstance(repo, str):
            return False
        if not (REPO_RE.fullmatch(repo) or (is_dir and repo == "local-checkout")):
            return False
    if payload["commit"] is not None and (
        not isinstance(payload["commit"], str) or not _SHA40_RE.fullmatch(payload["commit"])
    ):
        return False
    sev = payload["highest_severity"]
    if sev is not None and (not isinstance(sev, str) or sev not in _SCOUT_SEVS):
        return False
    if not isinstance(payload["complete"], bool):
        return False
    checks = payload["checks"]
    if not isinstance(checks, list):
        return False
    for chk in checks:
        if not isinstance(chk, dict) or not _SCOUT_CHECK_REQUIRED.issubset(chk) or not set(chk).issubset(_SCOUT_CHECK_KEYS):
            return False
        if not all(isinstance(chk[k], str) for k in ("id", "name", "status")):
            return False
        counts = chk["counts"]
        if not isinstance(counts, dict) or set(counts) != _SCOUT_SEVS or not all(
            _is_nonbool_int(v) and v >= 0 for v in counts.values()
        ):
            return False
        rules = chk["rules"]
        if not isinstance(rules, list):
            return False
        for rule in rules:
            if not isinstance(rule, dict) or not set(rule).issubset(_SCOUT_RULE_KEYS):
                return False
            if (
                not isinstance(rule.get("rule"), str)
                or not isinstance(rule.get("severity"), str)
                or rule["severity"] not in _SCOUT_SEVS
            ):
                return False
            if not _is_nonbool_int(rule.get("count")) or rule["count"] < 0:
                return False
            if "description" in rule and not isinstance(rule["description"], str):
                return False
        if "scorecard" in chk and (
            isinstance(chk["scorecard"], bool) or not isinstance(chk["scorecard"], (int, float))
        ):
            return False
        if "hidden_detail_truncated" in chk and not isinstance(chk["hidden_detail_truncated"], bool):
            return False
        if "hidden_characters" in chk:
            if not isinstance(chk["hidden_characters"], list):
                return False
            for item in chk["hidden_characters"]:
                if not isinstance(item, dict) or not set(item).issubset(_SCOUT_HIDDEN_CHAR_KEYS):
                    return False
                if not all(_is_nonbool_int(item.get(k)) for k in ("file", "line", "column")):
                    return False
                if not all(isinstance(item.get(k), str) for k in ("code_point", "unicode_name", "kind", "context")):
                    return False
                if not all(isinstance(item.get(k), bool) for k in ("in_regex_class", "in_regex_range")):
                    return False
        if "hidden_lines" in chk:
            if not isinstance(chk["hidden_lines"], list):
                return False
            for item in chk["hidden_lines"]:
                if not isinstance(item, dict) or not set(item).issubset(_SCOUT_HIDDEN_LINE_KEYS):
                    return False
                if not all(_is_nonbool_int(item.get(k)) for k in ("file", "line", "sampled", "unicode_escapes")):
                    return False
                if "bidi_balanced" in item and item["bidi_balanced"] is not None and not isinstance(item["bidi_balanced"], bool):
                    return False
    return True


def _expected_scout_sha256():
    if PINNED_SCOUT_SHA256:
        return PINNED_SCOUT_SHA256
    for key in (f"{_argv_env_prefix()}_SCOUT_SHA256", "OPINIONATED_SCOUT_SHA256"):
        val = os.environ.get(key)
        if val:
            return val.strip().lower()
    return ""


def cmd_scout(args):
    conn, has_local, meta = connect()
    cli = _trusted_cli_name()
    row = conn.execute("SELECT * FROM assets WHERE name = 'luddite-scout/scout'").fetchone()
    if not row:
        sys.exit("upstream.db does not contain luddite-scout/scout asset")

    expected_sha = _expected_scout_sha256()
    if not SHA256_RE.fullmatch(expected_sha):
        sys.exit("refusing to execute luddite-scout/scout without an independent SHA-256 pin")
    scout_content = _validate_asset_content(row["content"], "luddite-scout/scout")
    actual_sha = hashlib.sha256(scout_content).hexdigest()
    if actual_sha != expected_sha or row["sha256"] != expected_sha:
        sys.exit(
            f"luddite-scout/scout SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
        )

    has_dir = args.dir is not None
    has_target = args.target is not None
    if has_dir and not args.dir.strip():
        sys.exit("--dir requires a non-empty directory path")
    if has_target and not args.target.strip():
        sys.exit("scout target must be non-empty")
    if not has_dir and not has_target:
        sys.exit(f"usage: {cli} scout [--dir <path> [--allow-osv] | <owner/repo>] [--gh-token] [--full]")
    if has_dir and has_target:
        sys.exit("pass either --dir <path> or <owner/repo>, not both")
    if args.allow_osv and not has_dir:
        sys.exit("--allow-osv is only supported with --dir")
    if has_target and args.target.startswith("-"):
        _die(f"invalid scout target: {args.target!r} (must not start with '-')")
    scout_mode = _validate_asset_mode(row["mode"], "luddite-scout/scout")

    all_overrides = active_overrides(conn, has_local)
    overrides = (
        active_overrides(conn, has_local, ["security", "scout", "plugin", "repo"], prefix=True)
        if all_overrides
        else []
    )
    if all_overrides and not args.json_only:
        out_stream = sys.stdout if args.full else sys.stderr
        if overrides:
            print_override_banner(overrides, cli_name=cli, stream=out_stream)
        unshown = len(all_overrides) - len(overrides)
        if unshown > 0:
            print(
                f"[OVERRIDE] {unshown} additional active override(s) exist. Run `{cli} override list`.\n",
                file=out_stream,
            )
        out_stream.flush()
    sys.stdout.flush()

    with tempfile.TemporaryDirectory(prefix=f"{cli}-scout-") as tmp:
        scout_path = Path(tmp) / "scout"
        scout_path.write_bytes(row["content"])
        os.chmod(scout_path, scout_mode)

        if args.full:
            if has_dir:
                cmd = [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    _LOCAL_SCOUT_FULL_SHIM,
                    str(scout_path),
                    str(Path(args.dir).expanduser()),
                    "1" if args.allow_osv else "0",
                    "1" if args.json_only else "0",
                ]
            else:
                cmd = [sys.executable, "-I", "-S", str(scout_path)]
                if args.json_only:
                    cmd.append("--json")
                if args.gh_token:
                    cmd.append("--gh-token")
                cmd.append(args.target)
            res = subprocess.run(cmd, check=False)
            sys.exit(res.returncode)

        if has_dir:
            target_dir = str(Path(args.dir).expanduser())
            human_cmd = f"{cli} scout --full --dir PATH" + (" --allow-osv" if args.allow_osv else "")
            cmd = [
                sys.executable,
                "-I",
                "-S",
                "-c",
                _LOCAL_SCOUT_AGENT_SHIM,
                str(scout_path),
                target_dir,
                human_cmd,
                "1" if args.allow_osv else "0",
            ]
        else:
            cmd = [sys.executable, "-I", "-S", str(scout_path), "--agent"]
            if args.gh_token:
                cmd.append("--gh-token")
            cmd.append(args.target)

        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        if not res.stdout:
            sys.exit("scout agent failed (no JSON output)")
        try:
            payload = json.loads(res.stdout)
        except (json.JSONDecodeError, ValueError):
            sys.exit("scout agent output was not valid JSON")
        if not _validate_scout_agent_payload(payload, is_dir=has_dir):
            sys.exit("scout agent output failed schema validation")
        if "full_report" in payload:
            if has_dir:
                payload["full_report"] = human_cmd
            else:
                repo = payload.get("repository")
                safe_repo = repo if isinstance(repo, str) and REPO_RE.fullmatch(repo) else "OWNER/REPO"
                payload["full_report"] = f"{cli} scout --full {safe_repo}"
        print(json.dumps(payload, indent=2, ensure_ascii=True))
        sys.exit(res.returncode)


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


def _run_ro(argv, timeout=5, *, raise_on_timeout=False):
    try:
        res = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            env=_sanitized_git_env() if (argv and argv[0] == "git") else None,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except subprocess.TimeoutExpired:
        if raise_on_timeout:
            raise
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _read_os_release():
    p = Path("/etc/os-release")
    if not p.is_file():
        return platform.platform()
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return platform.platform()


def _probe_first_line(argv):
    out = _run_ro(argv)
    return out.splitlines()[0].strip() if out else ""


BUILTIN_DISCOVER_PROBES = {
    "python_version": lambda: platform.python_version(),
    "python_executable": lambda: sys.executable,
    "os_uname": lambda: " ".join(platform.uname()),
    "git_version": lambda: _probe_first_line(["git", "--version"]),
    "bash_version": lambda: _probe_first_line(["bash", "--version"]),
    "rustc_version": lambda: _probe_first_line(["rustc", "--version"]),
    "cargo_version": lambda: _probe_first_line(["cargo", "--version"]),
    "node_version": lambda: _probe_first_line(["node", "--version"]),
}


def collect_discovery(meta=None):
    meta = meta or {}
    info = {
        "collected_at": utc_now(),
        "hostname": platform.node(),
        "arch": platform.machine(),
        "kernel": platform.release(),
        "os_release": _read_os_release(),
        "python_version": platform.python_version(),
    }

    probes = _meta_json(meta, "discover_probes_json", [])
    if probes:
        probe_out = {}
        for probe_id in probes:
            if not isinstance(probe_id, str) or probe_id not in BUILTIN_DISCOVER_PROBES:
                _warn(f"warning: ignoring unsupported discover probe {probe_id!r}")
                continue
            val = BUILTIN_DISCOVER_PROBES[probe_id]()
            if val:
                probe_out[probe_id] = val
        if probe_out:
            info["probes"] = probe_out

    return info


def cmd_discover(args):
    disc_conn, _, meta = connect(need_upstream=False)
    disc_conn.close()
    info = collect_discovery(meta)
    if args.save:
        lines = [
            f"Hostname: {info['hostname']}",
            f"Architecture: {info['arch']}",
            f"Kernel: {info['kernel']}",
            f"OS: {info['os_release']}",
            f"Python: {info['python_version']}",
        ]
        for k, v in (info.get("probes") or {}).items():
            lines.append(f"{k}: {v}")
        summary = f"{info['hostname']} ({info['arch']}, {info['os_release']})"
        try:
            append_local_records([{
                "id": "host-snapshot",
                "kind": "device",
                "title": f"Host discovery snapshot ({info['hostname']})",
                "summary": summary,
                "body": "\n".join(lines),
                "tags": ["discover", "hardware", "host", info["arch"]],
            }], meta=meta)
        except (ValueError, OSError, sqlite3.Error) as exc:
            _die(str(exc))

    if args.json:
        print(json.dumps(info, indent=2))
    else:
        print(f"Host: {_s1(info['hostname'])} | arch={_s1(info['arch'])} | kernel={_s1(info['kernel'])} | {_s1(info['os_release'])}")
        for k, v in (info.get("probes") or {}).items():
            print(f"{_s1(str(k))}: {_s1(str(v))}")
        if args.save:
            print(f"Saved local:host-snapshot to {_s1(str(local_dir_path(meta) / 'local.db'))}")


def _strip_frontmatter(text):
    if not text.startswith("---"):
        return text
    lines = text.splitlines()
    if lines[0] != "---":
        return text
    for i in range(1, len(lines)):
        if lines[i] == "---":
            return "\n".join(lines[i + 1:]).lstrip("\n")
    return text


def _read_import_file_fd(path, root):
    if path.is_symlink():
        _die(f"refusing symlink during import: {path}")
    root_resolved = root.resolve()
    rel = path.relative_to(root)
    if not rel.parts:
        _die(f"invalid import file path: {path}")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    cur_fd = os.open(root, dir_flags)
    try:
        for part in rel.parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                _die(f"unsafe directory during import ({path}): {exc}")
            os.close(cur_fd)
            cur_fd = next_fd
        try:
            ffd = os.open(rel.parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            _die(f"refusing unsafe file during import ({path}): {exc}")
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                _die(f"expected regular file: {path}")
            if st.st_nlink > 1:
                _die(f"refusing hardlinked file during import: {path}")
            chunks = []
            while True:
                chunk = os.read(ffd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            if not path.resolve().is_relative_to(root_resolved):
                _die(f"file escapes import directory: {path}")
            return b"".join(chunks).decode("utf-8")
        finally:
            os.close(ffd)
    finally:
        os.close(cur_fd)


def _split_md_table_cells(line):
    lead = 0
    for ch in line:
        if ch == " ":
            lead += 1
        elif ch == "\t":
            lead += 4
        else:
            break
        if lead >= 4:
            return []
    s = line.lstrip(" \t")
    if not s.startswith("|"):
        return []
    cells = []
    buf = []
    i = 1
    n = len(s)
    last_unescaped_pipe = False
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "|":
                buf.append("|")
            else:
                buf.append(ch)
                buf.append(nxt)
            i += 2
            last_unescaped_pipe = False
            continue
        if ch == "|":
            cells.append("".join(buf))
            buf = []
            last_unescaped_pipe = True
            i += 1
            continue
        buf.append(ch)
        if ch not in (" ", "\t"):
            last_unescaped_pipe = False
        i += 1
    if not last_unescaped_pipe:
        cells.append("".join(buf))
    return cells


def _step_fence_state(line, in_fence, fence_char, fence_len):
    stripped = line.rstrip("\r\n")
    if not in_fence:
        m = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", stripped)
        if m:
            marker, info = m.group(1), m.group(2)
            if not (marker[0] == "`" and "`" in info):
                return True, marker[0], len(marker), True
        return False, "", 0, False
    m = re.match(r"^ {0,3}(`{3,}|~{3,})[ \t]*$", stripped)
    if m:
        marker = m.group(1)
        if marker[0] == fence_char and len(marker) >= fence_len:
            return False, "", 0, True
    return True, fence_char, fence_len, False


def _split_import_h2_sections(body):
    sections = []
    cur_lines = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in body.splitlines():
        in_fence, fence_char, fence_len, is_marker = _step_fence_state(
            line, in_fence, fence_char, fence_len
        )
        if not is_marker and not in_fence and line.startswith("## "):
            sections.append("\n".join(cur_lines))
            cur_lines = [line]
            continue
        cur_lines.append(line)
    sections.append("\n".join(cur_lines))
    return sections


_OVERRIDE_CODE_RE = re.compile(r"^T\d+$")
_OVERRIDE_SEP_RE = re.compile(r"^:?-{1,}:?$")
_ID_SUFFIX_RE = re.compile(r"^(.*?)-(\d+)$")
_LEGACY_OVERRIDE_CODE_RE = re.compile(r"^td-[0-9a-f]+-(t\d+)(?:-\d+)?$")
_OV_HDR_CODE_RE = re.compile(r"\b(?:code|id|rule|override)\b")
_OV_HDR_UPSTREAM_RE = re.compile(
    r"\b(?:upstream|stock|default|omarchy|says|instead\s+of|replaces?|supersedes?|original|base)\b"
)
_OV_HDR_LOCAL_RE = re.compile(
    r"\b(?:local|device|machine|this\s+(?:device|machine|host|os)|override|replacement|rule|custom|use\s+instead)\b|^use$"
)


def _natural_id_sort_key(rid):
    m = _ID_SUFFIX_RE.match(rid)
    if m:
        return (m.group(1), int(m.group(2)), rid)
    return (rid, 1, rid)


def _is_override_table_header(line):
    cells = [c.strip().lower() for c in _split_md_table_cells(line)]
    if len(cells) < 3:
        return False
    h0, h1, h2 = cells[0], cells[1], cells[2]
    return bool(
        _OV_HDR_CODE_RE.search(h0)
        and _OV_HDR_UPSTREAM_RE.search(h1)
        and _OV_HDR_LOCAL_RE.search(h2)
    )


def _parse_override_table_line(line, headers=None):
    cells = _split_md_table_cells(line)
    if len(cells) < 3:
        return None
    code = cells[0].strip()
    if not _OVERRIDE_CODE_RE.fullmatch(code):
        return None
    stock_rule = cells[1].strip()
    device_rule = cells[2].strip()
    if not stock_rule or not device_rule:
        return None
    if _OVERRIDE_SEP_RE.fullmatch(stock_rule) or _OVERRIDE_SEP_RE.fullmatch(device_rule):
        return None
    extra_cols = []
    for idx in range(3, len(cells)):
        val = cells[idx].strip()
        if not val or _OVERRIDE_SEP_RE.fullmatch(val):
            continue
        label = (
            headers[idx].strip()
            if headers and idx < len(headers) and headers[idx].strip()
            else f"Column {idx + 1}"
        )
        extra_cols.append((label, val))
    return (code, stock_rule, device_rule, extra_cols)


def _is_md_table_separator(line):
    cells = _split_md_table_cells(line)
    return bool(cells) and all(_OVERRIDE_SEP_RE.fullmatch(c.strip()) for c in cells)


def _extract_overrides_and_clean(section_text, is_overview=False):
    raw_lines = section_text.splitlines()
    out_lines = []
    extracted = []
    removed_any = False
    in_fence = False
    fence_char = ""
    fence_len = 0
    i = 0
    n = len(raw_lines)
    while i < n:
        line = raw_lines[i]
        next_in_fence, next_fc, next_fl, is_marker = _step_fence_state(
            line, in_fence, fence_char, fence_len
        )
        if is_marker or next_in_fence:
            in_fence, fence_char, fence_len = next_in_fence, next_fc, next_fl
            out_lines.append((line, True))
            i += 1
            continue
        in_fence, fence_char, fence_len = next_in_fence, next_fc, next_fl
        if _split_md_table_cells(line):
            run = []
            while i < n:
                rline = raw_lines[i]
                r_in_fence, r_fc, r_fl, r_marker = _step_fence_state(
                    rline, in_fence, fence_char, fence_len
                )
                if r_marker or r_in_fence or not _split_md_table_cells(rline):
                    break
                in_fence, fence_char, fence_len = r_in_fence, r_fc, r_fl
                run.append(rline)
                i += 1
            hdr_cells = _split_md_table_cells(run[0])
            sep_cells = _split_md_table_cells(run[1]) if len(run) >= 2 else []
            is_ov_table = (
                len(run) >= 2
                and len(hdr_cells) == len(sep_cells)
                and _is_override_table_header(run[0])
                and _is_md_table_separator(run[1])
            )
            if not is_ov_table:
                for r in run:
                    out_lines.append((r, False))
                continue
            headers = [c.strip() for c in _split_md_table_cells(run[0])]
            kept_body = []
            table_removed = False
            for r in run[2:]:
                parsed = _parse_override_table_line(r, headers=headers)
                if parsed is not None:
                    extracted.append(parsed)
                    table_removed = True
                    removed_any = True
                else:
                    kept_body.append(r)
            if not table_removed:
                for r in run:
                    out_lines.append((r, False))
            elif any(not _is_md_table_separator(r) for r in kept_body):
                out_lines.append((run[0], False))
                out_lines.append((run[1], False))
                for r in kept_body:
                    out_lines.append((r, False))
            continue
        out_lines.append((line, False))
        i += 1

    if not removed_any:
        if is_overview and not section_text.strip():
            return extracted, None
        return extracted, section_text

    collapsed = []
    blank_run = 0
    for text, inside_fence in out_lines:
        if inside_fence:
            collapsed.append(text)
            blank_run = 0
            continue
        if not text.strip():
            blank_run += 1
            if blank_run <= 1:
                collapsed.append("")
        else:
            blank_run = 0
            collapsed.append(text)
    while collapsed and not collapsed[-1].strip():
        collapsed.pop()
    check_lines = collapsed if is_overview else collapsed[1:]
    if not any(l.strip() for l in check_lines):
        return extracted, None
    return extracted, "\n".join(collapsed)


def _parse_override_table_rows(body):
    return [(c, s, d) for c, s, d, _ in _extract_overrides_and_clean(body, is_overview=True)[0]]


def _read_local_rows_to_dict(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(local_entries)").fetchall()}
    has_source = "source_slug" in cols and "relation" in cols
    existing = {}
    for row in conn.execute("SELECT * FROM local_entries ORDER BY rowid ASC").fetchall():
        existing[row["id"]] = {
            "id": row["id"],
            "kind": row["kind"],
            "title": row["title"],
            "summary": row["summary"] or "",
            "body": row["body"],
            "tags": _tags_to_list(row["tags"]),
            "supersedes": row["supersedes"] or "",
            "source_slug": row["source_slug"] if has_source else "",
            "relation": row["relation"] if has_source else "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "active": bool(row["active"]),
        }
    return existing


def _load_existing_local_ro(ldir, meta=None):
    """Read existing local.db and any unmigrated local.jsonl in memory without touching disk."""
    existing = {}
    db_path = ldir / "local.db"
    jsonl_path = ldir / "local.jsonl"
    try:
        _assert_local_db_ownership(ldir, meta=meta)
        _check_safe_dir(ldir, label="local directory")
        db_st = _check_safe_regular_file(db_path, label="local.db", allow_missing=True)
        jsonl_st = _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True)
    except (OSError, ValueError, sqlite3.Error) as exc:
        _die(str(exc))
    db_cls = "empty_or_legacy"
    imported_sha = ""
    if db_st is not None:
        try:
            db_cls, meta_rows = _classify_existing_local_db_for_jsonl(db_path)
        except sqlite3.Error as exc:
            _die(str(exc))
        imported_sha = meta_rows.get("imported_jsonl_sha256", "")
        status, _, detail = _inspect_local_db_detail(db_path)
        if status in ("invalid", "corrupt"):
            _die(detail or f"local.db {status} at {db_path}")
        if status not in ("initializing", "legacy_cache"):
            try:
                conn = _open_verified_sqlite_ro(db_path, label="local.db", dir_label="local directory", timeout=2.0)
            except (sqlite3.Error, OSError) as exc:
                _die(str(exc))
            conn.row_factory = sqlite3.Row
            try:
                existing = _read_local_rows_to_dict(conn)
            finally:
                conn.close()
    if jsonl_st is not None:
        j_sha, text = _read_safe_jsonl_and_sha256(jsonl_path)
        if db_cls == "canonical_imported":
            if j_sha != imported_sha:
                _warn(
                    f"warning: ignoring modified legacy local.jsonl ({jsonl_path}); "
                    "local.db already imported a prior snapshot."
                )
        elif db_cls == "canonical_unmarked":
            _warn(
                f"warning: ignoring legacy local.jsonl ({jsonl_path}); "
                "local.db already contains canonical SQLite entries."
            )
        else:
            existing = {}
            for rid, rec in _parse_local_jsonl_text(text, jsonl_path).items():
                norm_rec = dict(rec)
                norm_rec["tags"] = _tags_to_list(rec.get("tags"))
                if not norm_rec.get("updated_at") and norm_rec.get("created_at"):
                    norm_rec["updated_at"] = norm_rec["created_at"]
                if rid in existing:
                    del existing[rid]
                existing[rid] = norm_rec
    return existing


def cmd_import_local(args):
    meta = _read_pack_upstream_meta_or_die()
    display_name = meta.get("display_name") or meta.get("product") or "Upstream"
    raw_dir = Path(args.dir).expanduser()
    if raw_dir.is_symlink():
        _die(f"refusing symlink import directory: {raw_dir}")
    src_dir = raw_dir.resolve()
    if not src_dir.is_dir():
        _die(f"import directory not found: {src_dir}")

    skill_md = src_dir / "SKILL.md"
    if not skill_md.exists():
        _die(f"SKILL.md not found in {src_dir}")
    raw_skill_text = _read_import_file_fd(skill_md, src_dir)

    body = _strip_frontmatter(raw_skill_text)
    full_hash = hashlib.sha256(str(src_dir).encode("utf-8")).hexdigest()
    src_hash = full_hash[:8]
    src_tag = f"source:{full_hash}"
    short8_src_tag = f"source:{src_hash}"
    legacy_src_tag = f"source:{full_hash[:12]}"
    src_dir_str = str(src_dir)
    imported_at = utc_now()
    parts = _split_import_h2_sections(body)
    override_rows = []
    clean_overview = None
    if parts and parts[0].strip():
        ov_rows0, clean_overview = _extract_overrides_and_clean(parts[0], is_overview=True)
        override_rows.extend(ov_rows0)
    clean_sections = []
    for part in parts[1:]:
        sec_ov, clean_sec = _extract_overrides_and_clean(part, is_overview=False)
        override_rows.extend(sec_ov)
        if clean_sec is not None:
            clean_sections.append(clean_sec)
    companion_sheets = []
    for md in sorted(src_dir.glob("*.md")):
        if md.name == "SKILL.md":
            continue
        sheet_raw = _read_import_file_fd(md, src_dir)
        companion_sheets.append((md, _strip_frontmatter(sheet_raw).strip()))

    def _has_corroborating_provenance(rec):
        body_text = rec.get("body") or ""
        non_empty = [ln for ln in body_text.splitlines() if ln.strip()]
        body_src = None
        if non_empty:
            m = re.match(r"^Source:\s+(.+?)\s+\(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\)$", non_empty[-1])
            if m:
                body_src = m.group(1)
        summary = rec.get("summary") or ""
        summary_matches = False
        summary_conflicts = False
        m_sum = re.fullmatch(r"(?:Imported from|Local section from) .+/SKILL\.md \((.+)\)", summary)
        if m_sum:
            if m_sum.group(1) == src_dir_str:
                summary_matches = True
            else:
                summary_conflicts = True
        elif summary.startswith("Local companion sheet (") and summary.endswith(")"):
            suffix = f", {src_dir_str})"
            if summary.endswith(suffix):
                fname = summary[len("Local companion sheet ("):-len(suffix)]
                if _is_safe_filename(fname) and fname.endswith(".md") and fname != "SKILL.md":
                    summary_matches = True
                else:
                    summary_conflicts = True
            else:
                summary_conflicts = True
        if body_src is not None and body_src != src_dir_str:
            return False
        if summary_conflicts:
            return False
        return (body_src == src_dir_str) or summary_matches

    def _owned_by_src(rec):
        tags = rec.get("tags") or []
        if not isinstance(tags, list):
            return False
        if src_tag in tags:
            return True
        if short8_src_tag not in tags and legacy_src_tag not in tags:
            return False
        full_src_prefix = f"source:{full_hash}"
        for t in tags:
            if isinstance(t, str) and t.startswith("source:") and not full_src_prefix.startswith(t):
                return False
        return _has_corroborating_provenance(rec)

    def _record_occ(rec):
        for t in rec.get("tags") or ():
            if isinstance(t, str) and t.startswith("import-occ:"):
                val = t[len("import-occ:"):]
                if val.isdigit():
                    return (0, int(val))
        return None

    def build_import_entries(existing):
        legacy_src_hash = full_hash[:12]
        owned = [
            (replay_idx, rid, rec)
            for replay_idx, (rid, rec) in enumerate(existing.items())
            if _owned_by_src(rec)
        ]

        def _owned_sort_key(item):
            replay_idx, rid, rec = item
            occ = _record_occ(rec)
            active_rank = 0 if rec.get("active", True) else 1
            if occ is not None:
                return (0, occ[1], active_rank, replay_idx, _natural_id_sort_key(rid))
            return (1, active_rank, replay_idx, _natural_id_sort_key(rid))

        owned.sort(key=_owned_sort_key)

        override_ids_by_code = defaultdict(deque)
        overview_ids = deque()
        section_ids_by_title = defaultdict(deque)
        sheet_ids_by_filename = defaultdict(deque)
        sheet_ids_legacy_by_slug = defaultdict(deque)

        for _replay_idx, rid, rec in owned:
            tags = rec.get("tags") or []
            kind = rec.get("kind")
            summary = rec.get("summary") or ""
            if "import-role:override" in tags:
                role = "override"
            elif "import-role:overview" in tags:
                role = "overview"
            elif "import-role:section" in tags:
                role = "section"
            elif "import-role:sheet" in tags:
                role = "sheet"
            elif kind == "override":
                role = "override"
            elif kind == "device":
                if summary.startswith("Local section from "):
                    role = "section"
                elif summary.startswith("Imported from "):
                    role = "overview"
                elif summary.startswith("Local companion sheet ("):
                    role = "sheet"
                else:
                    is_overview_id = any(
                        rid == f"td-{h}-overview" or re.fullmatch(rf"td-{re.escape(h)}-overview-\d+", rid)
                        for h in (src_hash, legacy_src_hash)
                    )
                    is_sheet_named_id = any(
                        rid.startswith(f"td-{h}-sheet-")
                        and not re.fullmatch(rf"td-{re.escape(h)}-sheet-\d+", rid)
                        for h in (src_hash, legacy_src_hash)
                    )
                    title_str = rec.get("title") or ""
                    if "overview" in tags and is_overview_id:
                        role = "overview"
                    elif "sheet" in tags and (
                        is_sheet_named_id
                        or (": " in title_str and title_str.split(": ", 1)[0].endswith(".md"))
                    ):
                        role = "sheet"
                    else:
                        role = "section"
            else:
                continue

            if role == "override":
                code_tag = next((t for t in tags if isinstance(t, str) and re.fullmatch(r"t\d+", t)), None)
                if code_tag is None:
                    m = _LEGACY_OVERRIDE_CODE_RE.match(rid)
                    if m:
                        code_tag = m.group(1)
                if code_tag:
                    override_ids_by_code[code_tag].append(rid)
            elif role == "overview":
                overview_ids.append(rid)
            elif role == "section":
                section_ids_by_title[rec.get("title") or ""].append(rid)
            elif role == "sheet":
                fname = next(
                    (
                        t[len("import-file:"):]
                        for t in tags
                        if isinstance(t, str) and t.startswith("import-file:")
                    ),
                    None,
                )
                if fname is None:
                    comp_prefix = "Local companion sheet ("
                    comp_suffix = f", {src_dir})"
                    if summary.startswith(comp_prefix) and summary.endswith(comp_suffix):
                        cand_fname = summary[len(comp_prefix):-len(comp_suffix)]
                        if _is_safe_filename(cand_fname) and cand_fname.endswith(".md") and cand_fname != "SKILL.md":
                            fname = cand_fname
                    elif summary.startswith(comp_prefix) and summary.endswith(")") and ", " in summary:
                        cand_fname = summary[len(comp_prefix):-1].rsplit(", ", 1)[0]
                        if _is_safe_filename(cand_fname) and cand_fname.endswith(".md") and cand_fname != "SKILL.md":
                            fname = cand_fname
                    else:
                        title_str = rec.get("title") or ""
                        if ": " in title_str and title_str.split(": ", 1)[0].endswith(".md"):
                            cand_fname = title_str.split(": ", 1)[0]
                            if _is_safe_filename(cand_fname) and cand_fname != "SKILL.md":
                                fname = cand_fname
                if fname:
                    sheet_ids_by_filename[fname].append(rid)
                else:
                    ignored_tags = {"local-import", "sheet", src_tag, short8_src_tag, legacy_src_tag}
                    slug_tag = next(
                        (
                            t
                            for t in tags
                            if isinstance(t, str)
                            and t not in ignored_tags
                            and not t.startswith(("import-role:", "import-file:", "import-occ:", "source:"))
                        ),
                        None,
                    )
                    if slug_tag:
                        sheet_ids_legacy_by_slug[slug_tag].append(rid)

        entries = []
        used_ids = set()
        next_suffix = {}
        ov_occ = defaultdict(int)
        sec_occ = defaultdict(int)
        sheet_occ = defaultdict(int)

        def _pop_unused(dq):
            while dq:
                cand = dq.popleft()
                if cand not in used_ids:
                    used_ids.add(cand)
                    return cand
            return None

        def alloc_new_id(base_id):
            if base_id not in used_ids and base_id not in existing:
                used_ids.add(base_id)
                return base_id
            n = next_suffix.get(base_id, 2)
            while True:
                cand = f"{base_id}-{n}"
                n += 1
                if cand not in used_ids and cand not in existing:
                    next_suffix[base_id] = n
                    used_ids.add(cand)
                    return cand

        preview_replacements = {}
        for code, stock_rule, device_rule, extra_cols in override_rows:
            code_l = code.lower()
            occ = ov_occ[code_l]
            ov_occ[code_l] = occ + 1
            eid = _pop_unused(override_ids_by_code.get(code_l)) or alloc_new_id(f"td-{src_hash}-{code_l}")
            detail = (
                f"{device_rule} ({', '.join(f'{lbl}: {val}' for lbl, val in extra_cols)})"
                if extra_cols
                else device_rule
            )
            preview_replacements[eid] = detail
            body_parts = [
                f"{display_name} says:\n{stock_rule}",
                f"Local rule:\n{device_rule}",
            ]
            for lbl, val in extra_cols:
                body_parts.append(f"{lbl}:\n{val}")
            body_parts.append(f"Source: {src_dir} ({imported_at})")
            entries.append({
                "id": eid,
                "kind": "override",
                "title": f"{code}: overrides {stock_rule[:72]}",
                "summary": detail[:140],
                "supersedes": stock_rule,
                "body": "\n\n".join(body_parts),
                "tags": ["local-import", src_tag, "import-role:override", f"import-occ:{occ}", "override", code_l],
            })

        if clean_overview is not None:
            first_title = first_line(clean_overview, 80) or "Local overview"
            ov_id = _pop_unused(overview_ids) or alloc_new_id(f"td-{src_hash}-overview")
            entries.append({
                "id": ov_id,
                "kind": "device",
                "title": first_title,
                "summary": f"Imported from {src_dir.name}/SKILL.md ({src_dir})",
                "body": f"{clean_overview.strip()}\n\nSource: {src_dir} ({imported_at})",
                "tags": ["local-import", src_tag, "import-role:overview", "import-occ:0", "overview"],
            })
        for cleaned_part in clean_sections:
            heading = first_line(cleaned_part, 80)
            occ = sec_occ[heading]
            sec_occ[heading] = occ + 1
            sec_id = _pop_unused(section_ids_by_title.get(heading)) or alloc_new_id(
                f"td-{src_hash}-sec-{slugify(heading)[:28]}"
            )
            entries.append({
                "id": sec_id,
                "kind": "device",
                "title": heading,
                "summary": f"Local section from {src_dir.name}/SKILL.md ({src_dir})",
                "body": f"{cleaned_part.strip()}\n\nSource: {src_dir} ({imported_at})",
                "tags": ["local-import", src_tag, "import-role:section", f"import-occ:{occ}", slugify(heading)],
            })

        for md, sheet_body in companion_sheets:
            sheet_title = first_line(sheet_body, 80) or md.stem
            sheet_slug = slugify(md.stem)
            occ = sheet_occ[md.name]
            sheet_occ[md.name] = occ + 1
            sheet_id = (
                _pop_unused(sheet_ids_by_filename.get(md.name))
                or _pop_unused(sheet_ids_legacy_by_slug.get(sheet_slug))
                or alloc_new_id(f"td-{src_hash}-sheet-{sheet_slug}")
            )
            entries.append({
                "id": sheet_id,
                "kind": "device",
                "title": f"{md.name}: {sheet_title}",
                "summary": f"Local companion sheet ({md.name}, {src_dir})",
                "body": f"{sheet_body}\n\nSource: {src_dir} ({imported_at})",
                "tags": [
                    "local-import",
                    src_tag,
                    "import-role:sheet",
                    f"import-file:{md.name}",
                    f"import-occ:{occ}",
                    "sheet",
                    sheet_slug,
                ],
            })
        return entries, preview_replacements

    ldir = local_dir_path(meta)

    def compute_deactivations(existing, new_ids):
        deacts = []
        for rid, rec in existing.items():
            if not rec.get("active", True):
                continue
            if _owned_by_src(rec) and rid not in new_ids:
                deact = dict(rec)
                deact["active"] = False
                deact["_allow_existing_id"] = True
                deacts.append(deact)
        return deacts

    if args.dry_run or not args.yes:
        existing = _load_existing_local_ro(ldir, meta=meta)
        entries, preview_replacements = build_import_entries(existing)
        deactivations = compute_deactivations(existing, {e["id"] for e in entries})
        print(
            f"Preview: {len(entries)} entries ({len(override_rows)} overrides, "
            f"{len(deactivations)} deactivations) from {_s1(str(src_dir))}:"
        )
        for e in entries:
            sup = f" [overrides: {_s1(e['supersedes'])}]" if e.get("supersedes") else ""
            print(f"  + local:{_s1(e['id'])} [{_s1(e['kind'])}] {_s1(e['title'])}{sup}")
            preview_detail = preview_replacements.get(e["id"]) or e.get("summary")
            if preview_detail:
                print(f"      -> {_s1(preview_detail)}")
        for d in deactivations:
            print(f"  - local:{_s1(d['id'])} [{_s1(d['kind'])}] {_s1(d['title'])} (deactivate)")
        if not args.dry_run:
            print("Preview only (no changes written). Re-run with --yes to apply.")
        return

    try:
        _assert_local_db_ownership(ldir, meta=meta)
        with _local_lock(ldir):
            if _check_safe_regular_file(ldir / "local.jsonl", label="legacy local.jsonl", allow_missing=True) is not None:
                _import_legacy_jsonl_locked(ldir, meta=meta)
            with _local_db_tx_locked(ldir, meta=meta) as (conn, out):
                existing = _read_local_rows_to_dict(conn)
                entries, _ = build_import_entries(existing)
                for e in entries:
                    if e["id"] in existing:
                        e["_allow_existing_id"] = True
                deactivations = compute_deactivations(existing, {e["id"] for e in entries})
                _upsert_entries_tx(conn, [*entries, *deactivations])
    except (OSError, sqlite3.Error, ValueError) as exc:
        _die(str(exc))
    print(
        f"imported {len(entries)} entries ({len(override_rows)} overrides, "
        f"{len(deactivations)} deactivated) from {_s1(str(src_dir))} -> {_s1(str(out))}"
    )


def cmd_override(args):
    conn, has_local, meta = connect(need_upstream=False)
    if args.action == "list":
        if not has_local:
            print("no local overrides.")
            return
        rows = conn.execute(
            "SELECT * FROM local.local_entries WHERE kind = 'override' AND active = 1 ORDER BY id"
        ).fetchall()
        if not rows:
            print("no local overrides.")
            return
        for r in rows:
            sup = f" (overrides: {_s1(r['supersedes'])})" if r["supersedes"] else ""
            print(f"local:{_s1(r['id'])}  {_s1(r['title'])}{sup}")
        return

    if args.action == "add":
        conn.close()
        source_slug = (getattr(args, "source_slug", None) or "").strip()
        rel_arg = getattr(args, "relation", None)
        relation = (rel_arg if rel_arg is not None else ("override" if source_slug else "")).strip()
        entry = {
            "id": args.id if args.id is not None else f"override-{slugify(args.title)[:36]}",
            "kind": "override",
            "title": args.title,
            "summary": args.summary or first_line(args.body, 140),
            "supersedes": args.supersedes or "",
            "source_slug": source_slug,
            "relation": relation,
            "body": args.body,
            "tags": sorted(set([t.strip().lower() for t in (args.tags or "").split(",") if t.strip()] + ["override"])),
            "_auto_id": args.id is None,
        }
        try:
            upsert_local_records([entry], meta=meta)
        except (ValueError, OSError, sqlite3.Error) as exc:
            _die(str(exc))
        print(f"saved local:{_s1(entry['id'])}")
        return

    if args.action == "remove":
        conn.close()
        try:
            ok = set_local_active(args.id, False, meta=meta, expected_kind="override")
        except (ValueError, OSError, sqlite3.Error) as exc:
            _die(str(exc))
        if not ok:
            _die(f"no local entry: {args.id}")
        print(f"deactivated local:{_s1(args.id)}")


def cmd_log(args):
    conn, has_local, meta = connect(need_upstream=False)
    if args.action == "list":
        if args.limit < 1:
            sys.exit("--limit must be >= 1")
        if not has_local:
            print("no logbook entries.")
            return
        rows = conn.execute(
            "SELECT * FROM local.local_entries WHERE kind = 'logbook' AND active = 1 ORDER BY updated_at DESC, rowid DESC LIMIT ?",
            (args.limit,),
        ).fetchall()
        if not rows:
            print("no logbook entries.")
            return
        for r in rows:
            print(f"local:{_s1(r['id'])}  [{_s1((r['updated_at'] or '')[:10])}] {_s1(r['title'])}")
        return

    if args.action == "add":
        conn.close()
        day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        tags = [t.strip().lower() for t in (args.tags or "").split(",") if t.strip()]
        source_slug = (getattr(args, "source_slug", None) or "").strip()
        rel_arg = getattr(args, "relation", None)
        relation = (rel_arg if rel_arg is not None else ("note" if source_slug else "")).strip()
        entry = {
            "id": args.id if args.id is not None else f"log-{day}-{slugify(args.title)[:32]}",
            "kind": "logbook",
            "title": args.title,
            "summary": args.summary or first_line(args.body, 140),
            "source_slug": source_slug,
            "relation": relation,
            "body": args.body,
            "tags": sorted(set(tags + ["logbook"])),
            "_auto_id": args.id is None,
        }
        try:
            upsert_local_records([entry], meta=meta)
        except (ValueError, OSError, sqlite3.Error) as exc:
            _die(str(exc))
        print(f"logged local:{_s1(entry['id'])}")


def _cmd_fact_kind(args, kind, label):
    conn, has_local, meta = connect(need_upstream=False)
    if args.action == "list":
        if not has_local:
            print(f"no {label} entries.")
            return
        rows = conn.execute(
            "SELECT * FROM local.local_entries WHERE kind = ? AND active = 1 ORDER BY id",
            (kind,),
        ).fetchall()
        if not rows:
            print(f"no {label} entries.")
            return
        for r in rows:
            print(f"local:{_s1(r['id'])}  {_s1(r['title'])}")
        return

    if args.action == "set":
        conn.close()
        tags = [t.strip().lower() for t in (args.tags or "").split(",") if t.strip()]
        source_slug = (getattr(args, "source_slug", None) or "").strip()
        rel_arg = getattr(args, "relation", None)
        relation = (rel_arg if rel_arg is not None else ("clone" if source_slug else "")).strip()
        entry = {
            "id": args.id if args.id is not None else f"{kind}-{slugify(args.title)[:36]}",
            "kind": kind,
            "title": args.title,
            "summary": args.summary or first_line(args.body, 140),
            "source_slug": source_slug,
            "relation": relation,
            "body": args.body,
            "tags": sorted(set(tags + [kind])),
            "_auto_id": args.id is None,
        }
        try:
            upsert_local_records([entry], meta=meta)
        except (ValueError, OSError, sqlite3.Error) as exc:
            _die(str(exc))
        print(f"saved local:{_s1(entry['id'])}")


def cmd_device(args):
    _cmd_fact_kind(args, "device", "device")


def cmd_env(args):
    _cmd_fact_kind(args, "env", "env")


def cmd_local(args):
    if args.action == "list":
        conn, has_local, _ = connect(need_upstream=False)
        if not has_local:
            print("no local entries.")
            return
        where, params = [], []
        if not args.all:
            where.append("active = 1")
        if args.kind:
            where.append("kind = ?")
            params.append(args.kind)
        sql = "SELECT * FROM local.local_entries"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY active DESC, updated_at DESC, id ASC"
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            print("no local entries.")
            return
        for r in rows:
            st = "" if r["active"] else " [ARCHIVED]"
            src = f" -> {_s1(r['source_slug'])}" if r["source_slug"] else ""
            print(f"[{_s1(r['kind'].upper())}]{st} local:{_s1(r['id'])}  {_s1(r['title'])}{src}")
        return

    if args.action == "edit":
        meta = _read_pack_upstream_meta_or_die()
        try:
            ldir = local_dir_path(meta)
            db_path = ldir / "local.db"
            jsonl_path = ldir / "local.jsonl"
            _assert_local_db_ownership(ldir, meta=meta)
            _check_safe_dir(ldir, label="local directory")
            if (
                _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None
                and _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is None
            ):
                _die(f"no local entry: {args.id}")
            with _local_lock(ldir):
                if _check_safe_regular_file(jsonl_path, label="legacy local.jsonl", allow_missing=True) is not None:
                    _import_legacy_jsonl_locked(ldir, meta=meta)
                if _check_safe_regular_file(db_path, label="local.db", allow_missing=True) is None:
                    _die(f"no local entry: {args.id}")
                with _local_db_tx_locked(ldir, meta=meta) as (conn, _):
                    row = conn.execute("SELECT * FROM local_entries WHERE id = ?", (args.id,)).fetchone()
                    if not row:
                        _die(f"no local entry: {args.id}")
                    updated = {
                        "id": row["id"],
                        "kind": args.kind or row["kind"],
                        "title": args.title.strip() if args.title is not None else row["title"],
                        "summary": args.summary.strip() if args.summary is not None else (row["summary"] or ""),
                        "body": args.body.strip() if args.body is not None else row["body"],
                        "tags": args.tags if args.tags is not None else row["tags"],
                        "supersedes": args.supersedes.strip() if args.supersedes is not None else (row["supersedes"] or ""),
                        "source_slug": args.source_slug.strip() if args.source_slug is not None else None,
                        "relation": args.relation.strip() if args.relation is not None else None,
                        "created_at": row["created_at"],
                        "active": bool(row["active"]),
                        "_allow_existing_id": True,
                        "_allow_kind_change": True,
                        "_preserve_whitespace": True,
                        "_preserve_tags": args.tags is None,
                        "_preserve_auto_id": True,
                    }
                    _upsert_entries_tx(conn, [updated])
        except (OSError, sqlite3.Error, ValueError) as exc:
            _die(str(exc))
        print(f"updated local:{_s1(args.id)}")
        return

    if args.action == "archive":
        meta = _read_pack_upstream_meta_or_die()
        try:
            ok = set_local_active(args.id, False, meta=meta)
        except (OSError, sqlite3.Error, ValueError) as exc:
            _die(str(exc))
        if not ok:
            _die(f"no local entry: {args.id}")
        print(f"archived local:{_s1(args.id)}")
        return

    if args.action == "restore":
        meta = _read_pack_upstream_meta_or_die()
        try:
            ok = set_local_active(args.id, True, meta=meta)
        except (OSError, sqlite3.Error, ValueError) as exc:
            _die(str(exc))
        if not ok:
            _die(f"no local entry: {args.id}")
        print(f"restored local:{_s1(args.id)}")
        return

    if args.action == "delete":
        meta = _read_pack_upstream_meta_or_die()
        try:
            ok = delete_local_entry(args.id, meta=meta)
        except (OSError, sqlite3.Error, ValueError) as exc:
            _die(str(exc))
        if not ok:
            _die(f"no local entry: {args.id}")
        print(f"deleted local:{_s1(args.id)}")
        return

    if args.action == "clone":
        conn, _, meta = connect(need_upstream=True)
        raw = args.source.strip()
        kind = args.kind or "device"
        if raw.startswith("skill:"):
            parts = raw[len("skill:"):].split("/", 1)
            skill_name = parts[0]
            filename = parts[1] if len(parts) > 1 else "SKILL.md"
            doc = conn.execute(
                "SELECT * FROM skill_docs WHERE skill_name = ? AND filename = ?",
                (skill_name, filename),
            ).fetchone()
            if not doc:
                _die(f"upstream skill doc not found: {raw}")
            source_slug = f"skill:{skill_name}/{filename}"
            default_id = f"clone-{slugify(skill_name + '-' + Path(filename).stem)[:36]}"
            title = args.title or f"Local copy: {skill_name}/{filename}"
            summary = f"Cloned from {source_slug}"
            body = doc["body"]
            tags = [kind, "clone", slugify(skill_name)]
            supersedes = skill_name if kind == "override" else ""
        else:
            slug = raw[len("corpus:"):] if raw.startswith("corpus:") else raw
            prow = conn.execute("SELECT * FROM problems WHERE slug = ?", (slug,)).fetchone()
            if not prow:
                _die(f"upstream corpus record not found: {raw}")
            srcs = [
                r[0]
                for r in conn.execute(
                    "SELECT url FROM problem_sources WHERE problem_id = ?", (prow["id"],)
                ).fetchall()
                if isinstance(r[0], str) and r[0]
            ]
            source_slug = slug
            default_id = f"clone-{slug[:38]}"
            title = args.title or (prow["title"] or slug)
            if prow["danger"]:
                summary = f"[DANGER] {first_line(prow['danger'], 60)} | {first_line(prow['symptom'], 68)}"[:140]
            else:
                summary = first_line(prow["symptom"], 140)
            body_parts = [f"SYMPTOM\n{prow['symptom']}"]
            if prow["cause"]:
                body_parts.append(f"CAUSE\n{prow['cause']}")
            audit_status = prow["audit_status"] or "missing"
            conf = f", confidence: {prow['audit_confidence']}" if prow["audit_confidence"] else ""
            audit_lines = [f"status: {audit_status}{conf}"]
            if prow["audit_note"]:
                audit_lines.append(f"note: {prow['audit_note']}")
            if prow["cause_reconciled"]:
                audit_lines.append(f"cause_reconciled: {prow['cause_reconciled']}")
            if prow["checked_against"]:
                audit_lines.append(f"checked_against: {prow['checked_against']}")
            body_parts.append("AUDIT\n" + "\n".join(audit_lines))
            if prow["danger"]:
                body_parts.append(f"DANGER\n{prow['danger']}")
            body_parts.append(f"FIX\n{prow['fix']}")
            if prow["verify"]:
                body_parts.append(f"VERIFY\n{prow['verify']}")
            if srcs:
                body_parts.append("SOURCES\n" + "\n".join(srcs))
            body = "\n\n".join(body_parts)
            tags = [kind, "clone", prow["category"] or "corpus"]
            supersedes = slug if kind == "override" else ""
        conn.close()
        rid = args.id if args.id is not None else default_id
        entry = {
            "id": rid,
            "kind": kind,
            "title": title,
            "summary": summary,
            "body": body,
            "tags": sorted(set(tags)),
            "supersedes": supersedes,
            "source_slug": source_slug,
            "relation": "clone",
            "_auto_id": args.id is None,
        }
        try:
            upsert_local_records([entry], meta=meta)
        except (OSError, sqlite3.Error, ValueError) as exc:
            _die(str(exc))
        print(f"cloned {_s1(source_slug)} -> local:{_s1(entry['id'])}")
        return

    if args.action == "export-sql":
        meta = _read_pack_upstream_meta_or_die()
        ldb, state, err = _probe_local_db(meta)
        if state == "missing":
            _die("no local database found")
        if state != "ok" or ldb is None:
            _die(err or "local database is invalid")

        def _sql_text_literal(val):
            if val is None:
                return "NULL"
            s = str(val)
            if _TERM_CTRL_SINGLE_RE.search(s):
                return f"CAST(X'{s.encode('utf-8').hex().upper()}' AS TEXT)"
            return "'" + s.replace("'", "''") + "'"

        try:
            conn = _open_verified_sqlite_ro(
                ldb,
                label="local.db",
                dir_label="local directory",
                timeout=5.0,
                isolation_level=None,
            )
        except (sqlite3.Error, OSError) as exc:
            _die(str(exc))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            meta_rows = conn.execute("SELECT key, value FROM local_meta ORDER BY key ASC").fetchall()
            entry_rows = conn.execute(
                "SELECT rowid, id, kind, title, summary, body, tags, supersedes, "
                "source_slug, relation, created_at, updated_at, active "
                "FROM local_entries ORDER BY rowid ASC"
            ).fetchall()
            conn.execute("COMMIT")
        finally:
            conn.close()
        print("PRAGMA foreign_keys=OFF;")
        print("BEGIN TRANSACTION;")
        print(LOCAL_META_SQL)
        print(LOCAL_ENTRIES_SQL)
        print(LOCAL_ENTRIES_IDX_SQL)
        print(LOCAL_SOURCE_IDX_SQL)
        print(LOCAL_FTS_SQL)
        for mr in meta_rows:
            print(
                f"INSERT INTO local_meta(key, value) "
                f"VALUES ({_sql_text_literal(mr['key'])}, {_sql_text_literal(mr['value'])}) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;"
            )
        for er in entry_rows:
            vals = ", ".join([
                str(int(er["rowid"])),
                _sql_text_literal(er["id"]),
                _sql_text_literal(er["kind"]),
                _sql_text_literal(er["title"]),
                _sql_text_literal(er["summary"]),
                _sql_text_literal(er["body"]),
                _sql_text_literal(er["tags"]),
                _sql_text_literal(er["supersedes"]),
                _sql_text_literal(er["source_slug"]),
                _sql_text_literal(er["relation"]),
                _sql_text_literal(er["created_at"]),
                _sql_text_literal(er["updated_at"]),
                str(int(er["active"])),
            ])
            print(
                "INSERT INTO local_entries("
                "rowid, id, kind, title, summary, body, tags, supersedes, "
                "source_slug, relation, created_at, updated_at, active"
                f") VALUES ({vals});"
            )
        print(
            "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
            "SELECT rowid, title, COALESCE(summary, ''), COALESCE(supersedes, ''), "
            "COALESCE(tags, ''), body, id FROM local_entries WHERE active = 1 ORDER BY rowid ASC;"
        )
        print("COMMIT;")
        return


def _validate_routers(routers):
    if not isinstance(routers, list) or not all(isinstance(r, str) and SLUG_RE.fullmatch(r) for r in routers):
        raise ValueError("invalid expected_routers metadata")
    return routers


def _resolve_pack_info(meta=None):
    meta = meta or {}
    cli_name = _cli_name(meta)
    rendered_id = DEFAULT_PACK_ID
    meta_id = meta.get("pack_id") or ""
    if rendered_id:
        if not PACK_ID_RE.fullmatch(rendered_id):
            raise ValueError(f"invalid rendered pack_id: {rendered_id!r}")
        if meta_id and meta_id != rendered_id:
            raise ValueError(f"upstream pack_id {meta_id!r} conflicts with rendered pack_id {rendered_id!r}")
        pack_id = rendered_id
    elif meta_id:
        if not PACK_ID_RE.fullmatch(meta_id):
            raise ValueError(f"invalid pack_id in upstream metadata: {meta_id!r}")
        pack_id = meta_id
    else:
        raw_fb = _safe_local_dir_name(
            meta.get("product")
            or meta.get("skill_name")
            or DEFAULT_LOCAL_DIR_NAME
            or SKILL_DIR.name
        )[:128].strip("-")
        pack_id = raw_fb if PACK_ID_RE.fullmatch(raw_fb) else "opinionated-pack"

    pack_name = (
        DEFAULT_PACK_NAME
        or meta.get("pack_name")
        or meta.get("display_name")
        or meta.get("product")
        or pack_id
    )
    pack_description = meta.get("pack_description") or ""
    if DEFAULT_UPSTREAM_REPO:
        meta_repo = meta.get("upstream_repo") or ""
        if meta_repo and not REPO_RE.fullmatch(meta_repo):
            raise ValueError("upstream.db meta['upstream_repo'] is invalid")
        if meta_repo and meta_repo != DEFAULT_UPSTREAM_REPO:
            raise ValueError("upstream.db meta['upstream_repo'] conflicts with rendered upstream_repo")
        if not REPO_RE.fullmatch(DEFAULT_UPSTREAM_REPO):
            raise ValueError("rendered DEFAULT_UPSTREAM_REPO is invalid")
        upstream_repo = DEFAULT_UPSTREAM_REPO
    else:
        upstream_repo = meta.get("upstream_repo", "")
        if upstream_repo and not REPO_RE.fullmatch(upstream_repo):
            raise ValueError("upstream.db meta['upstream_repo'] is invalid")
    meta_gc = (meta.get("git_commit") or "").strip().lower()
    if meta_gc and not GIT_COMMIT_META_RE.fullmatch(meta_gc):
        raise ValueError("upstream.db meta['git_commit'] is invalid")

    expected_routers = None
    rendered_routers = []
    if DEFAULT_EXPECTED_ROUTERS_JSON and DEFAULT_EXPECTED_ROUTERS_JSON != "[]":
        try:
            rendered_routers = _validate_routers(json.loads(DEFAULT_EXPECTED_ROUTERS_JSON))
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            raise ValueError("invalid rendered expected_routers_json") from exc
    if "expected_routers_json" in meta and meta.get("expected_routers_json"):
        try:
            meta_routers = _validate_routers(json.loads(meta["expected_routers_json"]))
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            raise ValueError("invalid expected_routers_json in upstream metadata") from exc
        if rendered_routers and meta_routers != rendered_routers:
            raise ValueError("upstream expected_routers_json conflicts with rendered routers")
        expected_routers = meta_routers
    elif rendered_routers:
        expected_routers = rendered_routers
    else:
        sname = meta.get("skill_name") or SKILL_DIR.name
        if sname and SLUG_RE.fullmatch(sname):
            expected_routers = [sname]
        else:
            expected_routers = []
    return {
        "pack_id": pack_id,
        "pack_name": pack_name,
        "pack_description": pack_description,
        "upstream_repo": upstream_repo,
        "expected_routers": expected_routers,
        "cli_name": cli_name,
    }


def _detect_pack_root():
    cand = SKILL_DIR.parent
    if (
        (cand / ".skillpack-manifest.json").is_file()
        or (cand / "install.sh").is_file()
        or (cand / "build_upstream.py").is_file()
    ):
        return cand
    return None


def _detect_repo_root(start_dir=None, *, fail_on_timeout=False, require_git=False):
    cand = Path(start_dir) if start_dir else SKILL_DIR.parent
    if not cand.is_dir():
        return None
    try:
        top = _run_ro(
            ["git", "-C", str(cand), "rev-parse", "--show-toplevel"],
            raise_on_timeout=fail_on_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"git repository discovery timed out in {cand}") from exc
    if top:
        p = Path(top)
        if p.is_dir():
            return p
    return None


def _validate_manifest_data(data, mpath):
    if not isinstance(data, dict):
        raise ValueError(f"invalid pack manifest at {mpath}: expected JSON object")
    if "schema_version" in data and (isinstance(data["schema_version"], bool) or data["schema_version"] != 1):
        raise ValueError(f"invalid pack manifest schema_version at {mpath}")
    if "routers" in data:
        routers = data["routers"]
        if not isinstance(routers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in routers.items()
        ):
            raise ValueError(f"invalid pack manifest routers at {mpath}")
    if "build_config" in data:
        bc = data["build_config"]
        if not isinstance(bc, dict):
            raise ValueError(f"invalid pack manifest build_config at {mpath}")
        for opt_str_key in ("builder", "pack_path", "corpus", "categories", "pack_dir"):
            val = bc.get(opt_str_key)
            if val is not None and (not isinstance(val, str) or not val):
                raise ValueError(f"invalid pack manifest build_config.{opt_str_key} at {mpath}")
        if bc.get("pack") is not None and not isinstance(bc["pack"], dict):
            raise ValueError(f"invalid pack manifest build_config.pack at {mpath}")
        if "skills_dirs" in bc:
            sdirs = bc["skills_dirs"]
            if not isinstance(sdirs, list) or not all(isinstance(s, str) and s for s in sdirs):
                raise ValueError(f"invalid pack manifest build_config.skills_dirs at {mpath}")
    return data


def _read_pack_manifest():
    pack_root = SKILL_DIR.parent
    _check_safe_dir(SKILL_DIR, label="skill directory")
    _check_safe_dir(pack_root, label="pack root")
    mpath = pack_root / ".skillpack-manifest.json"
    st = _check_safe_regular_file(mpath, label="pack manifest", allow_missing=True)
    if st is None:
        return pack_root, {}
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"invalid pack manifest {mpath}") from exc
    return pack_root, _validate_manifest_data(data, mpath)


def _detect_source_repo_dir(pack_root=None, *, fail_on_timeout=False, require_git=False):
    proot = Path(pack_root) if pack_root is not None else (_detect_pack_root() or SKILL_DIR.parent)
    mpath = proot / ".skillpack-manifest.json"
    try:
        if _check_safe_regular_file(mpath, label="pack manifest", allow_missing=True) is not None:
            mdata = _validate_manifest_data(json.loads(mpath.read_text(encoding="utf-8")), mpath)
            bc = mdata.get("build_config")
            if isinstance(bc, dict) and bc.get("pack_dir"):
                return _detect_repo_root(
                    bc["pack_dir"], fail_on_timeout=fail_on_timeout, require_git=require_git
                )
    except TimeoutError:
        raise
    except (OSError, ValueError, TypeError, RecursionError, json.JSONDecodeError):
        if require_git:
            return None
    return _detect_repo_root(proot, fail_on_timeout=fail_on_timeout, require_git=require_git)


def _read_upstream_meta_validated(
    up_path,
    *,
    require_full_schema=False,
    expected_pack_id=None,
    expected_file_st=None,
    allow_legacy_source_urls=False,
):
    up = Path(up_path)
    if expected_file_st is None and not up.is_file():
        raise FileNotFoundError(f"upstream.db not found at {up}")
    if expected_file_st is not None:
        conn = _open_verified_sqlite_ro(
            up,
            label="upstream.db",
            dir_label="upstream db directory",
            immutable=True,
            timeout=3.0,
            expected_file_st=expected_file_st,
        )
    else:
        conn = _open_verified_upstream_ro(up, immutable=True, timeout=3.0)
    try:
        return _validate_upstream_conn(
            conn,
            require_full_schema=require_full_schema,
            expected_pack_id=expected_pack_id,
            allow_legacy_source_urls=allow_legacy_source_urls,
        )
    finally:
        conn.close()


_ALLOWED_REGISTRY_TABLES = {
    "packs",
    "sqlite_stat1",
    "sqlite_stat2",
    "sqlite_stat3",
    "sqlite_stat4",
}
_EXPECTED_REGISTRY_COLS = {
    "id", "name", "description", "upstream_db", "local_db", "cli_path",
    "pack_root", "repo_dir", "upstream_repo", "expected_routers", "updated_at",
}
_REQUIRED_REGISTRY_BASE_COLS = _EXPECTED_REGISTRY_COLS - {"pack_root"}


def _validate_registry_conn(conn, reg_path):
    master_rows = conn.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table', 'view', 'index', 'trigger')"
    ).fetchall()
    if not master_rows:
        return
    master = {}
    for name, mtype, msql in master_rows:
        if mtype in ("view", "trigger"):
            raise sqlite3.DatabaseError(f"invalid registry.db object {name!r} ({mtype}) at {reg_path}")
        if mtype == "table" and name not in _ALLOWED_REGISTRY_TABLES:
            raise sqlite3.DatabaseError(f"unexpected table {name!r} in registry.db at {reg_path}")
        if mtype == "index" and not name.startswith("sqlite_autoindex_packs_"):
            raise sqlite3.DatabaseError(f"unexpected index {name!r} in registry.db at {reg_path}")
        master[name] = (mtype, msql or "")
    if master.get("packs", (None,))[0] != "table":
        raise sqlite3.DatabaseError(f"registry.db missing packs table at {reg_path}")
    pinfo = conn.execute("PRAGMA table_info(packs)").fetchall()
    pcols = {r[1] for r in pinfo}
    pk_cols = [r[1] for r in sorted(pinfo, key=lambda row: row[5]) if r[5] > 0]
    if not _REQUIRED_REGISTRY_BASE_COLS.issubset(pcols) or not pcols.issubset(_EXPECTED_REGISTRY_COLS):
        raise sqlite3.DatabaseError(f"registry.db packs columns invalid at {reg_path}")
    if pk_cols != ["id"]:
        raise sqlite3.DatabaseError(f"registry.db packs primary key invalid at {reg_path}")


def _recover_pack_root_from_cli(cli_str, up_str):
    if not cli_str or not os.path.isabs(cli_str):
        return ""
    cli_p = Path(cli_str)
    if cli_p.parent.name != "scripts":
        return ""
    skill_dir = cli_p.parent.parent
    cand_root = skill_dir.parent
    cand_manifest = cand_root / ".skillpack-manifest.json"
    cand_up = skill_dir / "data" / "upstream.db"
    if not cand_manifest.is_file() or not cand_up.is_file():
        return ""
    if up_str and os.path.isabs(up_str):
        if os.path.normcase(os.path.realpath(up_str)) != os.path.normcase(os.path.realpath(cand_up)):
            return ""
    return os.path.abspath(str(cand_root))


def _upgrade_registry_rows_tx(conn, current_id):
    rows = conn.execute("SELECT id, upstream_db, local_db, cli_path, pack_root FROM packs").fetchall()
    for rid, r_up, r_loc, r_cli, r_proot in rows:
        if rid == current_id:
            continue
        if not isinstance(r_up, str) or not isinstance(r_loc, str):
            continue
        if not r_proot and isinstance(r_cli, str):
            rec_root = _recover_pack_root_from_cli(r_cli, r_up)
            if rec_root:
                conn.execute("UPDATE packs SET pack_root = ? WHERE id = ?", (rec_root, rid))


def register_pack(
    pack_id=None,
    name=None,
    description=None,
    upstream_db=None,
    local_db=None,
    cli_path=None,
    pack_root=None,
    repo_dir=None,
    upstream_repo=None,
    expected_routers=None,
    reg_path=None,
):
    up = Path(os.path.abspath(os.path.expanduser(str(upstream_db or upstream_db_path()))))
    meta = _read_upstream_meta_validated(up)
    _verify_rendered_upstream_identity(meta)
    info = _resolve_pack_info(meta)

    resolved_id = pack_id if pack_id is not None else info["pack_id"]
    if not isinstance(resolved_id, str) or not PACK_ID_RE.fullmatch(resolved_id):
        raise ValueError(f"invalid pack_id: {resolved_id!r}")
    if pack_id is not None and resolved_id != info["pack_id"]:
        raise ValueError(
            f"pack_id {resolved_id!r} conflicts with pack upstream pack_id {info['pack_id']!r}"
        )
    resolved_name = name if name is not None else info["pack_name"]
    resolved_desc = description if description is not None else info["pack_description"]
    resolved_upstream_repo = upstream_repo if upstream_repo is not None else info["upstream_repo"]
    if resolved_upstream_repo and not REPO_RE.fullmatch(resolved_upstream_repo):
        raise ValueError(f"invalid upstream_repo: {resolved_upstream_repo!r}")
    resolved_routers = expected_routers if expected_routers is not None else info["expected_routers"]
    if isinstance(resolved_routers, (list, tuple)):
        router_list = list(resolved_routers)
    else:
        router_list = [r for r in str(resolved_routers or "").split(",") if r]
    _validate_routers(router_list)
    routers_str = ",".join(router_list)

    reg = Path(os.path.abspath(os.path.expanduser(str(reg_path or registry_db_path()))))
    ldb = Path(os.path.abspath(os.path.expanduser(str(local_db or (local_dir_path(meta) / "local.db")))))
    cli = Path(os.path.abspath(os.path.expanduser(str(cli_path or Path(__file__).resolve()))))
    if DEFAULT_CLI_NAME and meta.get("cli_name") and meta.get("cli_name") != DEFAULT_CLI_NAME:
        raise ValueError(
            f"upstream cli_name {meta.get('cli_name')!r} conflicts with rendered cli_name {DEFAULT_CLI_NAME!r}"
        )
    if DEFAULT_PACK_ID and (SKILL_DIR / "SKILL.md").is_file() and meta.get("skill_name") and meta.get("skill_name") != SKILL_DIR.name:
        raise ValueError(
            f"upstream skill_name {meta.get('skill_name')!r} conflicts with skill directory {SKILL_DIR.name!r}"
        )
    if pack_root is not None:
        proot_str = os.path.abspath(os.path.expanduser(str(pack_root))) if str(pack_root) else ""
    else:
        detected_root = _detect_pack_root()
        proot_str = os.path.abspath(str(detected_root)) if detected_root is not None else ""
    if repo_dir is not None:
        rdir_str = os.path.abspath(os.path.expanduser(str(repo_dir))) if str(repo_dir) else ""
    else:
        detected_repo = _detect_source_repo_dir(proot_str or None)
        rdir_str = os.path.abspath(str(detected_repo)) if detected_repo is not None else ""

    _assert_distinct_db_paths([
        ("upstream_db", up),
        ("local_db", ldb),
        ("registry_db", reg),
    ])

    with _open_safe_dir_fd(reg.parent, label="registry directory", create=True, mode=0o700) as dfd:
        lock_name = f"{reg.name}.lock"
        with _acquire_dir_lock(dfd, reg.parent, lock_name, label="registry lock"):
            for fname in (reg.name, f"{reg.name}-wal", f"{reg.name}-shm", f"{reg.name}-journal"):
                _check_safe_file_in_dir(dfd, fname, label=fname, display_path=reg.with_name(fname))
            existed_nonempty = False
            try:
                dfd_reg = _open_safe_file_in_dir(
                    dfd, reg.name, os.O_RDWR | os.O_CREAT | os.O_EXCL, mode=0o600,
                    label="registry.db", display_path=reg,
                )
                os.fchmod(dfd_reg, 0o600)
                st_open = os.fstat(dfd_reg)
                os.close(dfd_reg)
            except FileExistsError:
                st_open = _check_safe_file_in_dir(dfd, reg.name, label="registry.db", display_path=reg)
                if st_open is None:
                    raise FileNotFoundError(f"registry.db not found at {reg}")
                existed_nonempty = st_open.st_size > 0
            conn = _open_verified_sqlite_rw(dfd, reg.parent, reg.name, st_open, timeout=5.0)
            try:
                if existed_nonempty:
                    _validate_registry_conn(conn, reg)
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("BEGIN IMMEDIATE")
                if existed_nonempty:
                    _validate_registry_conn(conn, reg)
                conn.execute(REGISTRY_SCHEMA_SQL)
                reg_cols = {r[1] for r in conn.execute("PRAGMA table_info(packs)").fetchall()}
                if "pack_root" not in reg_cols:
                    conn.execute("ALTER TABLE packs ADD COLUMN pack_root TEXT NOT NULL DEFAULT ''")
                existing_rows = conn.execute("SELECT id, upstream_db, local_db FROM packs").fetchall()
                for rid, r_up, r_loc in existing_rows:
                    if not isinstance(rid, str) or not isinstance(r_up, str) or not isinstance(r_loc, str):
                        raise ValueError("registry.db contains non-text pack entry")
                    if rid == resolved_id:
                        continue
                    pair = [("upstream_db", up), ("local_db", ldb), ("registry_db", reg)]
                    if r_up:
                        pair.append((f"registered_upstream:{rid}", Path(r_up)))
                    if r_loc:
                        pair.append((f"registered_local:{rid}", Path(r_loc)))
                    _assert_distinct_db_paths(pair)
                _upgrade_registry_rows_tx(conn, resolved_id)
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
                        resolved_id,
                        resolved_name,
                        resolved_desc,
                        str(up),
                        str(ldb),
                        str(cli),
                        proot_str,
                        rdir_str,
                        resolved_upstream_repo,
                        routers_str,
                        utc_now(),
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                conn.close()
    return reg


def cmd_register_pack(args):
    meta = _read_pack_upstream_meta_or_die()
    try:
        info = _resolve_pack_info(meta)
        resolved_id = args.id if args.id is not None else info["pack_id"]
        reg = register_pack(
            pack_id=resolved_id,
            name=args.name,
            description=args.description,
            reg_path=args.registry,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        _die(str(exc))
    print(f"registered pack {_s1(resolved_id)} in {_s1(str(reg))}")


def _quick_check(db_path):
    try:
        conn = _open_verified_upstream_ro(db_path, immutable=False, timeout=3.0)
        try:
            res = conn.execute("PRAGMA quick_check").fetchone()
            return bool(res and res[0] == "ok")
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False


def _sqlite_snapshot_and_counts(db_path):
    counts = {"override": 0, "device": 0, "env": 0, "logbook": 0, "archived": 0, "linked": 0}
    with tempfile.TemporaryDirectory() as td:
        snap = Path(td) / "snapshot.db"
        src = _open_verified_sqlite_ro(db_path, label="local.db", dir_label="local directory", timeout=3.0)
        try:
            dst = sqlite3.connect(str(snap))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        sha = file_sha256(snap)
        chk = _open_verified_upstream_ro(snap, immutable=True, timeout=3.0)
        try:
            res = chk.execute("PRAGMA quick_check").fetchone()
            if not (res and res[0] == "ok"):
                raise sqlite3.DatabaseError("local.db snapshot failed PRAGMA quick_check")
            for k, cnt in chk.execute(
                "SELECT kind, count(*) FROM local_entries WHERE active = 1 GROUP BY kind"
            ):
                counts[k] = cnt
            counts["archived"] = chk.execute(
                "SELECT count(*) FROM local_entries WHERE active = 0"
            ).fetchone()[0]
            counts["linked"] = chk.execute(
                "SELECT count(*) FROM local_entries WHERE active = 1 AND source_slug != ''"
            ).fetchone()[0]
        finally:
            chk.close()
    return sha, counts


def _check_remote_commit(upstream_repo):
    if not REPO_RE.fullmatch(upstream_repo or ""):
        return None, "invalid upstream repo slug"
    url = f"https://api.github.com/repos/{upstream_repo}/commits/main"
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "opinionated-ai/1.0"},
    )
    max_remote_bytes = 262144
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            raw = resp.read(max_remote_bytes + 1)
        if len(raw) > max_remote_bytes:
            return None, f"remote response exceeded {max_remote_bytes} byte limit"
        payload = json.loads(raw.decode("utf-8", "strict"))
        if not isinstance(payload, dict):
            return None, "unexpected response format"
        sha = str(payload.get("sha") or "").strip().lower()
        if GIT_COMMIT_META_RE.fullmatch(sha):
            return sha, ""
        return None, "unexpected response format"
    except (urllib.error.URLError, TimeoutError, ValueError, UnicodeDecodeError, OSError) as exc:
        return None, _redact_url_credentials(str(exc))


def _router_installed_ok(agents_dir, router_name, main_skill_name):
    if not SLUG_RE.fullmatch(router_name or ""):
        return False
    target_md = agents_dir / router_name / "SKILL.md"
    if not target_md.is_file():
        return False
    try:
        resolved = target_md.resolve()
    except OSError:
        return False
    expected_targets = set()
    if router_name == main_skill_name:
        expected_targets.add((SKILL_DIR / "SKILL.md").resolve())
    expected_targets.add((SKILL_DIR.parent / "routers" / router_name / "SKILL.md").resolve())
    return resolved in expected_targets


def _cli_bin_installed_ok(cli_bin, cli_name):
    if not cli_bin.exists():
        return False
    expected_cli = (SKILL_DIR / "scripts" / cli_name).resolve()
    try:
        return cli_bin.resolve() == expected_cli
    except OSError:
        return False


def collect_status(check_upstream=False, include_local=True):
    up = None
    meta = {}
    up_info = {
        "path": "",
        "exists": False,
        "size_bytes": 0,
        "sha256": "",
        "integrity_ok": False,
        "error": "",
        "meta": {},
    }
    try:
        up = upstream_db_path()
        up_info["path"] = str(up)
        reg_p = registry_db_path()
        _assert_distinct_db_paths([
            ("upstream_db", up),
            ("local_db", local_dir_path() / "local.db"),
            ("registry_db", reg_p),
        ])
        for reg_id, _reg_up, reg_loc in _collect_registered_pack_paths(reg_p):
            if reg_loc is not None:
                _assert_distinct_db_paths([
                    ("upstream_db", up),
                    ("registry_db", reg_p),
                    (f"registered_local:{reg_id}", reg_loc),
                ])
        st_up_chk = _check_safe_regular_file(up, label="upstream.db", allow_missing=True)
        if st_up_chk is not None:
            up_info["exists"] = True
            up_info["size_bytes"] = st_up_chk.st_size
            with _open_safe_dir_fd(up.parent, label="upstream db directory", create=False) as dfd:
                ufd = _open_safe_file_in_dir(dfd, up.name, os.O_RDONLY, label="upstream.db", display_path=up)
                try:
                    st_snap = os.fstat(ufd)
                    up_info["size_bytes"] = st_snap.st_size
                    h = hashlib.sha256()
                    while True:
                        chunk = os.read(ufd, 65536)
                        if not chunk:
                            break
                        h.update(chunk)
                    up_info["sha256"] = h.hexdigest()
                finally:
                    os.close(ufd)
                conn = _open_verified_sqlite_ro(
                    up,
                    label="upstream.db",
                    dir_label="upstream db directory",
                    immutable=True,
                    timeout=3.0,
                    expected_file_st=st_snap,
                )
                try:
                    qc_res = conn.execute("PRAGMA quick_check").fetchone()
                    if not (qc_res and qc_res[0] == "ok"):
                        raise sqlite3.DatabaseError(f"upstream.db failed PRAGMA quick_check: {up}")
                    snap_meta = _validate_upstream_conn(conn, require_full_schema=True)
                finally:
                    conn.close()
                st_after = os.stat(up.name, dir_fd=dfd, follow_symlinks=False)
                if not stat.S_ISREG(st_after.st_mode) or (st_after.st_dev, st_after.st_ino) != (
                    st_snap.st_dev,
                    st_snap.st_ino,
                ):
                    raise OSError(f"upstream.db changed during status snapshot: {up}")
                _verify_rendered_upstream_identity(snap_meta)
                up_info["meta"] = snap_meta
                meta = dict(snap_meta)
                up_info["integrity_ok"] = True
    except (OSError, sqlite3.Error, ValueError) as exc:
        if up is not None:
            try:
                up_info["exists"] = up.is_file() or up.is_symlink()
            except OSError:
                up_info["exists"] = False
        up_info["integrity_ok"] = False
        up_info["meta"] = {}
        up_info["error"] = _s1(_redact_url_credentials(str(exc)))

    meta_err = "" if up_info["integrity_ok"] else up_info["error"]
    try:
        info = _resolve_pack_info(up_info["meta"] or meta)
    except ValueError as exc:
        meta_err = _s1(_redact_url_credentials(str(exc)))
        up_info["integrity_ok"] = False
        if not up_info["error"]:
            up_info["error"] = meta_err
        fallback_cli = _trusted_cli_name()
        fallback_id = DEFAULT_PACK_ID or _safe_local_dir_name(SKILL_DIR.name)
        fallback_repo = DEFAULT_UPSTREAM_REPO if (DEFAULT_UPSTREAM_REPO and REPO_RE.fullmatch(DEFAULT_UPSTREAM_REPO)) else ""
        info = {
            "pack_id": fallback_id,
            "pack_name": DEFAULT_PACK_NAME or fallback_id,
            "pack_description": "",
            "upstream_repo": fallback_repo,
            "expected_routers": [],
            "cli_name": fallback_cli,
        }

    local_meta_hint = {} if meta_err else meta
    local_target = None
    local_info = {
        "path": "",
        "exists": False,
        "state": "unchecked",
        "size_bytes": 0,
        "sha256": "",
        "integrity_ok": True,
        "error": "",
        "counts": {"override": 0, "device": 0, "env": 0, "logbook": 0, "archived": 0, "linked": 0},
    }
    try:
        local_target = local_dir_path(local_meta_hint) / "local.db"
        local_info["path"] = str(local_target)
        if include_local:
            ldb, local_state, local_err = _probe_local_db(local_meta_hint)
            local_exists = local_state == "ok" and ldb is not None and ldb.is_file()
            if not local_exists and local_state in ("invalid", "corrupt", "error"):
                local_exists = local_target.exists() or local_target.is_symlink()
            local_size = 0
            if local_state == "ok" and ldb is not None and ldb.is_file():
                local_size = ldb.stat().st_size
            elif local_exists:
                try:
                    local_size = local_target.lstat().st_size
                except OSError:
                    local_size = 0
            local_info["exists"] = local_exists
            local_info["state"] = local_state
            local_info["size_bytes"] = local_size
            local_info["integrity_ok"] = local_state in ("ok", "missing")
            local_info["error"] = _s1(_redact_url_credentials(local_err)) if local_err else ""
            if local_state == "ok" and ldb is not None:
                try:
                    sha_snap, counts_snap = _sqlite_snapshot_and_counts(ldb)
                    local_info["sha256"] = sha_snap
                    local_info["counts"] = counts_snap
                except (sqlite3.Error, OSError) as exc:
                    local_info["integrity_ok"] = False
                    local_info["state"] = "error"
                    local_info["error"] = _s1(_redact_url_credentials(str(exc)))
                    local_info["sha256"] = ""
    except (OSError, sqlite3.Error, ValueError) as exc:
        local_info["integrity_ok"] = False
        local_info["state"] = "error"
        local_info["error"] = _s1(_redact_url_credentials(str(exc)))
        local_info["sha256"] = ""

    cli_name = info["cli_name"]
    expected_routers = info["expected_routers"]
    main_skill_name = meta.get("skill_name") or SKILL_DIR.name
    cli_bin = Path.home() / ".local" / "bin" / cli_name
    agents_dir = Path.home() / ".agents" / "skills"
    routers_present = [r for r in expected_routers if _router_installed_ok(agents_dir, r, main_skill_name)]
    install_info = {
        "cli_bin": str(cli_bin),
        "cli_bin_ok": _cli_bin_installed_ok(cli_bin, cli_name),
        "skills_dir": str(agents_dir),
        "routers_installed": len(routers_present),
        "routers_expected": len(expected_routers),
        "missing_routers": [r for r in expected_routers if r not in routers_present],
    }

    repo_root = _detect_source_repo_dir()
    raw_repo_head = (_run_ro(["git", "-C", str(repo_root), "rev-parse", "HEAD"]) if repo_root else "").strip().lower()
    repo_head = raw_repo_head if GIT_COMMIT_META_RE.fullmatch(raw_repo_head) else ""
    raw_bc = (up_info["meta"].get("git_commit") or "").strip().lower()
    built_commit = raw_bc if GIT_COMMIT_META_RE.fullmatch(raw_bc) else ""
    raw_ur = info["upstream_repo"]
    upstream_repo = raw_ur if (not raw_ur or REPO_RE.fullmatch(raw_ur)) else ""

    update_info = {
        "checked": bool(check_upstream),
        "repo_dir": str(repo_root) if repo_root else "",
        "upstream_repo": upstream_repo,
        "built_commit": built_commit,
        "local_repo_head": repo_head,
        "remote_head": "",
        "state": "unchecked",
        "error": meta_err,
    }
    if not up_info["exists"] or (not up_info["integrity_ok"] and not built_commit):
        update_info["state"] = "rebuild-needed"
    elif repo_root and built_commit and repo_head and built_commit != repo_head:
        update_info["state"] = "rebuild-needed"
    if check_upstream:
        if not upstream_repo:
            if update_info["state"] == "unchecked":
                update_info["state"] = "no-upstream-repo"
        elif not REPO_RE.fullmatch(upstream_repo):
            update_info["error"] = "invalid upstream repo slug"
            if update_info["state"] == "unchecked":
                update_info["state"] = "check-failed"
        else:
            remote_sha, err = _check_remote_commit(upstream_repo)
            remote_sha = (remote_sha or "").strip().lower()
            if not err and not GIT_COMMIT_META_RE.fullmatch(remote_sha):
                err = "unexpected response format"
                remote_sha = ""
            if err:
                update_info["error"] = _s1(_redact_url_credentials(err))
                if update_info["state"] == "unchecked":
                    update_info["state"] = "check-failed"
            else:
                update_info["remote_head"] = remote_sha
                if update_info["state"] == "rebuild-needed":
                    if repo_head and remote_sha != repo_head:
                        update_info["state"] = "update-available"
                elif not built_commit and not repo_head:
                    if update_info["state"] == "unchecked":
                        update_info["state"] = "unknown"
                elif built_commit and remote_sha != built_commit:
                    update_info["state"] = "update-available"
                elif repo_head and remote_sha != repo_head:
                    update_info["state"] = "update-available"
                elif update_info["state"] != "rebuild-needed":
                    update_info["state"] = "up-to-date"

    if meta_err or not up_info["exists"] or not up_info["integrity_ok"] or not local_info["integrity_ok"]:
        health = "degraded"
    elif install_info["routers_installed"] < install_info["routers_expected"] or not install_info["cli_bin_ok"]:
        health = "incomplete-install"
    elif update_info["state"] in ("update-available", "rebuild-needed"):
        health = update_info["state"]
    else:
        health = "healthy"

    return {
        "pack_id": info["pack_id"],
        "pack_name": info["pack_name"],
        "cli_name": cli_name,
        "health": health,
        "checked_at": utc_now(),
        "upstream": up_info,
        "local": local_info,
        "install": install_info,
        "update": update_info,
    }


def cmd_status(args):
    st = collect_status(check_upstream=args.check_upstream)
    if args.json:
        print(json.dumps(st, indent=2))
        return
    up = st["upstream"]
    lc = st["local"]
    ins = st["install"]
    upd = st["update"]
    print(f"Pack:     {_s1(st['pack_name'])} ({_s1(st['pack_id'])})  health={_s1(st['health'])}")
    if up["exists"]:
        meta = up["meta"]
        prod = _s1(meta.get("product", "?"))
        pver = _s1(meta.get("product_version", "?"))
        print(
            f"Upstream: {_s1(up['path'])} ({up['size_bytes']:,} B)  sha256={up['sha256'][:16]}  "
            f"integrity={'ok' if up['integrity_ok'] else 'FAIL'}"
            + (f"  error={up['error']}" if up.get("error") else "")
        )
        print(
            f"          product={prod} ({pver})  corpus={_s1(str(meta.get('corpus_count', '?')))}  "
            f"skills={_s1(str(meta.get('skill_count', '?')))}  commit={_s1((meta.get('git_commit') or 'n/a')[:10])}  "
            f"built={_s1(str(meta.get('built_at', '?')))}"
        )
    else:
        print(f"Upstream: MISSING ({_s1(up['path'])})")
    c = lc["counts"]
    sha_bit = f"  sha256={lc['sha256'][:16]}" if lc.get("sha256") else ""
    err_bit = f"  error={lc['error']}" if lc.get("error") else ""
    print(
        f"Local:    {_s1(lc['path'])} ({lc['size_bytes']:,} B){sha_bit}  "
        f"state={_s1(lc['state'])}  integrity={'ok' if lc['integrity_ok'] else 'FAIL'}  "
        f"overrides={c['override']}  device={c['device']}  env={c['env']}  logbook={c['logbook']}  "
        f"linked={c['linked']}  archived={c['archived']}{err_bit}"
    )
    missing_str = ", ".join(_s1(r) for r in ins["missing_routers"])
    print(
        f"Install:  {_s1(st['cli_name'])}_bin={'ok' if ins['cli_bin_ok'] else 'missing'}  "
        f"routers={ins['routers_installed']}/{ins['routers_expected']}"
        + (f" (missing: {missing_str})" if ins["missing_routers"] else "")
    )
    if upd["checked"] or upd["state"] != "unchecked":
        print(
            f"Update:   state={_s1(upd['state'])}  built={_s1((upd['built_commit'] or 'n/a')[:10])}  "
            f"repo={_s1((upd['local_repo_head'] or 'n/a')[:10])}  remote={_s1((upd['remote_head'] or 'n/a')[:10])}"
            + (f"  error={_s1(upd['error'])}" if upd["error"] else "")
        )


_TYPO_QUOTES = "\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u00ab\u00bb\u2039\u203a\u300c\u300d\u300e\u300f"
_SUFFIX_STRIP_CHARS = ".,;:'\"`|" + _TYPO_QUOTES
_WRAP_PREFIX_CHARS = "'(`|" + _TYPO_QUOTES
_WRAP_SCAN_CHARS = "'(`*_~|" + _TYPO_QUOTES
_SEP_SPLIT_CHARS = ",;'|" + _TYPO_QUOTES
_IPV6_LITERAL_AT_RE = re.compile(r"\[([0-9a-fA-F:.]+)\]")


def _is_ipv6_bracket_at(s, pos):
    m = _IPV6_LITERAL_AT_RE.match(s, pos)
    if not m or ":" not in m.group(1):
        return False
    try:
        ipaddress.IPv6Address(m.group(1))
        return True
    except ValueError:
        return False


def _split_url_suffix(raw_token):
    p_bal = raw_token.count(")") - raw_token.count("(")
    b_bal = raw_token.count("]") - raw_token.count("[")
    end = len(raw_token)
    while end > 0:
        last = raw_token[end - 1]
        if last in _SUFFIX_STRIP_CHARS:
            end -= 1
        elif last == ")" and p_bal > 0:
            p_bal -= 1
            end -= 1
        elif last == "]" and b_bal > 0:
            b_bal -= 1
            end -= 1
        else:
            break
    return raw_token[:end], raw_token[end:]


def _split_url_affixes(raw_token):
    token = raw_token
    prefix = ""
    tlen = len(token)
    idx = 0
    while idx < tlen:
        if token[idx] in _WRAP_PREFIX_CHARS:
            idx += 1
        elif token[idx] == "[" and not _is_ipv6_bracket_at(token, idx):
            idx += 1
        else:
            break
    if idx > 0:
        prefix = token[:idx]
        token = token[idx:]
    token, suffix = _split_url_suffix(token)
    eq_idx = token.find("=")
    if eq_idx > 0:
        limit = min(
            [i for i in (token.find("?"), token.find("#"), token.find("://"), token.find("@")) if i >= 0],
            default=len(token),
        )
        head = token[:eq_idx]
        if eq_idx < limit and re.fullmatch(r"[A-Za-z0-9._-]+", head):
            prefix += token[:eq_idx + 1]
            token = token[eq_idx + 1:]
            tlen2 = len(token)
            idx2 = 0
            while idx2 < tlen2:
                if token[idx2] in _WRAP_PREFIX_CHARS:
                    idx2 += 1
                elif token[idx2] == "[" and not _is_ipv6_bracket_at(token, idx2):
                    idx2 += 1
                else:
                    break
            if idx2 > 0:
                prefix += token[:idx2]
                token = token[idx2:]
            token, sfx2 = _split_url_suffix(token)
            suffix = sfx2 + suffix
    m_lbl = re.match(r"^([A-Za-z0-9._-]+:)((?:https?|ssh|git)://.*)$", token, re.IGNORECASE)
    if m_lbl:
        prefix += m_lbl.group(1)
        token = m_lbl.group(2)
    return prefix, token, suffix


_STRICT_HOST_FORBIDDEN_CHARS = set('/\\?#@%&=,;()[]{}\'"<>\u3002\uff0e\uff61')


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


def _netloc_has_decoded_control_or_delim(raw_netloc):
    if "%" not in raw_netloc:
        return False
    cur = raw_netloc
    for _ in range(16):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return any(c in cur for c in ("?", "#", "/", "\\", "%")) or any(
        c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in cur
    )


def _sanitize_parsed_netloc_for_redaction(raw_netloc, host, port):
    """Strip any raw or percent-encoded credentials from parsed netloc without leaking secrets."""
    if _netloc_has_decoded_control_or_delim(raw_netloc):
        return "<redacted>"
    has_pct = ("%" in host) or ("@" not in raw_netloc and "%" in raw_netloc)
    if not has_pct:
        raw_host = _raw_host_from_netloc(raw_netloc)
        clean_host = _sanitize_strict_host(raw_host)
        if not clean_host:
            return "<redacted>"
        if clean_host.isascii():
            clean_host = clean_host.lower()
        return f"{clean_host}:{port}" if port else clean_host
    cur = host
    for _ in range(5):
        nxt = urllib.parse.unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    if any(c in cur for c in ("?", "#", "/", "\\", "%")) or any(
        c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in cur
    ):
        return "<redacted>"
    if "@" in cur:
        after = cur.rsplit("@", 1)[1]
        clean_host = _sanitize_strict_host(after)
        if not clean_host:
            return "<redacted>"
        try:
            checked = urllib.parse.urlsplit(f"https://{clean_host}")
        except ValueError:
            return "<redacted>"
        if (
            not checked.hostname
            or checked.username
            or checked.password
            or checked.path
            or checked.query
            or checked.fragment
        ):
            return "<redacted>"
        return f"{clean_host}:{port}" if port else clean_host
    return "<redacted>"


def _sanitize_raw_host_part_for_redaction(host_part):
    if not host_part or "%" in host_part or _netloc_has_decoded_control_or_delim(host_part):
        return "<redacted>"
    if "@" in host_part:
        host_part = host_part.rsplit("@", 1)[1]
    host = host_part
    port = ""
    if host.startswith("["):
        close_idx = host.find("]")
        if close_idx < 0:
            return "<redacted>"
        rest = host[close_idx + 1:]
        if rest:
            if not re.fullmatch(r":[0-9]{1,5}", rest) or int(rest[1:]) > 65535:
                return "<redacted>"
            port = rest
        host = host[:close_idx + 1]
    elif ":" in host:
        base, colon, ppart = host.rpartition(":")
        if not colon or not re.fullmatch(r"[0-9]{1,5}", ppart) or int(ppart) > 65535:
            return "<redacted>"
        host = base
        port = f":{ppart}"
    clean_host = _sanitize_strict_host(host)
    if not clean_host:
        return "<redacted>"
    return f"{clean_host}{port}"


def _redact_url_core(token):
    if not token:
        return ""
    if token.startswith("//"):
        try:
            parsed = urllib.parse.urlsplit(f"https:{token}")
        except ValueError:
            no_qf = token.split("?", 1)[0].split("#", 1)[0]
            rest = no_qf[2:]
            host_part, slash, path_part = rest.partition("/")
            if _netloc_has_decoded_control_or_delim(host_part):
                return "//<redacted>"
            host_part = _sanitize_raw_host_part_for_redaction(host_part)
            return f"//{host_part}{slash}{path_part}"
        if parsed.netloc:
            if _netloc_has_decoded_control_or_delim(parsed.netloc):
                return "//<redacted>"
            try:
                host = parsed.hostname or ""
                port = parsed.port
            except ValueError:
                netloc = _sanitize_raw_host_part_for_redaction(parsed.netloc)
            else:
                netloc = _sanitize_parsed_netloc_for_redaction(parsed.netloc, host, port)
            try:
                clean = urllib.parse.urlunsplit(("https", netloc, parsed.path, "", ""))
                return clean[len("https:"):] if clean.startswith("https:") else f"//{netloc}{parsed.path}"
            except ValueError:
                return f"//{netloc}{parsed.path}"
        return token.split("?", 1)[0].split("#", 1)[0]
    has_scheme = bool(re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", token))
    if has_scheme:
        try:
            parsed = urllib.parse.urlsplit(token)
        except ValueError:
            scheme, sep, rest = token.partition("://")
            if sep:
                auth_and_path = rest.split("?", 1)[0].split("#", 1)[0]
                host_part, slash, path_part = auth_and_path.partition("/")
                if _netloc_has_decoded_control_or_delim(host_part):
                    return f"{scheme}://<redacted>"
                host_part = _sanitize_raw_host_part_for_redaction(host_part)
                return f"{scheme}://{host_part}{slash}{path_part}"
            no_qf = token.split("?", 1)[0].split("#", 1)[0]
            auth_part, slash, path_part = no_qf.partition("/")
            if _netloc_has_decoded_control_or_delim(auth_part):
                return "<redacted>"
            if "@" in auth_part or "%" in auth_part:
                return f"{_sanitize_raw_host_part_for_redaction(auth_part)}{slash}{path_part}"
            return no_qf
        if parsed.scheme and parsed.netloc:
            if _netloc_has_decoded_control_or_delim(parsed.netloc):
                return f"{parsed.scheme}://<redacted>"
            try:
                host = parsed.hostname or ""
                port = parsed.port
            except ValueError:
                netloc = _sanitize_raw_host_part_for_redaction(parsed.netloc)
            else:
                netloc = _sanitize_parsed_netloc_for_redaction(parsed.netloc, host, port)
            try:
                return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
            except ValueError:
                return f"{parsed.scheme}://{netloc}{parsed.path}"
        if parsed.scheme:
            if parsed.path.startswith("/"):
                return f"{parsed.scheme}://{parsed.path}"
            try:
                return urllib.parse.urlunsplit((parsed.scheme, "", parsed.path, "", ""))
            except ValueError:
                return f"{parsed.scheme}:{parsed.path}"
        return token
    q_idx = token.find("?")
    h_idx = token.find("#")
    split_candidates = [i for i in (q_idx, h_idx) if i >= 0]
    has_qf = bool(split_candidates)
    if has_qf:
        cut = min(split_candidates)
        no_qf = token[:cut]
        qf_part = token[cut:]
    else:
        no_qf = token
        qf_part = ""
    scp_m = re.fullmatch(r"([^@\s/:]+)@([^:\s/]+):([^\s]+)", no_qf)
    if scp_m:
        user, host, path = scp_m.group(1), scp_m.group(2), scp_m.group(3)
        prefix = "git@" if user.lower() == "git" else "<redacted>@"
        return f"{prefix}{host}:{path}"
    auth_part, slash, path_part = no_qf.partition("/")
    if "@" in auth_part:
        user_part, _, host_part = auth_part.rpartition("@")
        if user_part and (":" in user_part or slash == "/" or has_qf):
            return f"<redacted>@{host_part}{slash}{path_part}"
    if has_qf and no_qf and not no_qf.startswith("/") and len(qf_part) > 1:
        if (
            qf_part.startswith("#")
            and "?" not in token
            and re.fullmatch(r"#\d+", qf_part)
            and re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9._-]+", no_qf)
        ):
            return token
        if (
            "=" in qf_part
            or "@" in qf_part
            or "/" in no_qf
            or ":" in no_qf
            or re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", no_qf)
        ):
            return no_qf
    return token


_SCHEME_START_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_CRED_AUTH_START_RE = re.compile(r"^[^/\s?#]+@[^/\s?#]+")
_SCHEME_START_AT_RE = _SCHEME_START_RE
_CRED_AUTH_AT_RE = re.compile(r"[^/\s?#]+@[^/\s?#]+")
_STOP_CHAR_RE = re.compile(r"[/\s?#]")
_WS_RE = re.compile(r"\s")
_IPV6_HOST_PORT_RE = re.compile(r"\[[^\]]+\](?::\d+)?")


def _compute_bracket_matches(s):
    matches = {}
    stack = []
    for idx, ch in enumerate(s):
        if ch == "[":
            stack.append(idx)
        elif ch == "]" and stack:
            matches[stack.pop()] = idx
    return matches


_MD_TAIL_FORBID_RE = re.compile(r'[\s,;"]')
_EQ_WRAP_AT_RE = re.compile(r"[A-Za-z0-9._-]+=")
_COLON_LBL_WRAP_AT_RE = re.compile(r"[A-Za-z0-9._-]+:")
_FN_WRAP_AT_RE = re.compile(r"[^\s()/?#,;|@:\[\]'`" + re.escape(_TYPO_QUOTES) + r"]+\(")
_STRICT_HOST_PORT_RE = re.compile(
    r"(?:\[[0-9a-fA-F:]+\](?::([0-9]{1,5}))?|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?:([0-9]{1,5}))"
)


def _outer_wrapper_closers(wrapper_prefix):
    stack = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    for ch in wrapper_prefix:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in (")", "]", "}"):
            if stack and stack[-1] == ch:
                stack.pop()
        elif ch in ("'", '"', "`"):
            if stack and stack[-1] == ch:
                stack.pop()
            else:
                stack.append(ch)
    return stack


def _unmatched_outer_closer_in_rem(rem_full, closer):
    if closer in (")", "]"):
        opener = "(" if closer == ")" else "["
        bal = 0
        for ch in rem_full:
            if ch == opener:
                bal += 1
            elif ch == closer:
                bal -= 1
                if bal < 0:
                    return True
        return False
    if closer in ("'", '"', "`"):
        return rem_full.count(closer) % 2 == 1
    return False


def _build_delim_index(body, initial_suffix):
    full = body + initial_suffix
    m = len(full)
    paren_bal = [0] * (m + 1)
    brack_bal = [0] * (m + 1)
    q_s = [0] * (m + 1)
    q_d = [0] * (m + 1)
    q_b = [0] * (m + 1)
    colon_cnt = [0] * (m + 1)
    pb = bb = ps = pd = pbt = cc = 0
    for idx, ch in enumerate(full, 1):
        if ch == "(":
            pb += 1
        elif ch == ")":
            pb -= 1
        elif ch == "[":
            bb += 1
        elif ch == "]":
            bb -= 1
        elif ch == "'":
            ps ^= 1
        elif ch == '"':
            pd ^= 1
        elif ch == "`":
            pbt ^= 1
        elif ch == ":":
            cc += 1
        paren_bal[idx] = pb
        brack_bal[idx] = bb
        q_s[idx] = ps
        q_d[idx] = pd
        q_b[idx] = pbt
        colon_cnt[idx] = cc
    paren_suf_min = [0] * (m + 1)
    brack_suf_min = [0] * (m + 1)
    pmin = paren_bal[m]
    bmin = brack_bal[m]
    paren_suf_min[m] = pmin
    brack_suf_min[m] = bmin
    for idx in range(m - 1, -1, -1):
        if paren_bal[idx] < pmin:
            pmin = paren_bal[idx]
        if brack_bal[idx] < bmin:
            bmin = brack_bal[idx]
        paren_suf_min[idx] = pmin
        brack_suf_min[idx] = bmin
    return (paren_bal, paren_suf_min, brack_bal, brack_suf_min, {"'": q_s, '"': q_d, "`": q_b}, colon_cnt)


def _authority_closed_by_outer_delim(auth_slice, outer_stack, rem_full, expected_close=None):
    if not outer_stack or not auth_slice:
        return False
    if expected_close is None:
        expected_close = "".join(reversed(outer_stack))
    if not auth_slice.endswith(expected_close):
        return False
    needed_parens = expected_close.count(")")
    if needed_parens and (auth_slice.count("(") - auth_slice.count(")")) > -needed_parens:
        return False
    for closer in set(outer_stack):
        if _unmatched_outer_closer_in_rem(rem_full, closer):
            return False
    inner_auth = auth_slice[: -len(expected_close)]
    if ":" in inner_auth:
        m_hp = _STRICT_HOST_PORT_RE.fullmatch(inner_auth)
        if not m_hp:
            return False
        port_s = m_hp.group(1) or m_hp.group(2)
        if port_s is not None:
            if port_s.startswith("0") or not (1 <= int(port_s) <= 65535):
                return False
    return True


def _check_authority_closed(
    body,
    auth_start,
    i,
    rem_pos,
    outer_stack,
    initial_suffix,
    expected_close=None,
    outer_closers=None,
    delim_idx_box=None,
):
    if not outer_stack or i <= auth_start:
        return False
    if expected_close is None:
        expected_close = "".join(reversed(outer_stack))
    if not expected_close or i - auth_start < len(expected_close) or body[i - 1] != expected_close[-1]:
        return False
    if not body.endswith(expected_close, auth_start, i):
        return False
    if delim_idx_box is not None:
        didx = delim_idx_box[0]
        if didx is None:
            didx = _build_delim_index(body, initial_suffix)
            delim_idx_box[0] = didx
        paren_bal, paren_suf_min, brack_bal, brack_suf_min, q_pref, colon_cnt = didx
        needed_parens = expected_close.count(")")
        if needed_parens and (paren_bal[i] - paren_bal[auth_start]) > -needed_parens:
            return False
        closers = outer_closers if outer_closers is not None else frozenset(outer_stack)
        for closer in closers:
            if closer == ")":
                if paren_suf_min[rem_pos] < paren_bal[rem_pos]:
                    return False
            elif closer == "]":
                if brack_suf_min[rem_pos] < brack_bal[rem_pos]:
                    return False
            elif closer in q_pref:
                q_arr = q_pref[closer]
                if (q_arr[-1] ^ q_arr[rem_pos]) == 1:
                    return False
        inner_end = i - len(expected_close)
        if colon_cnt[inner_end] > colon_cnt[auth_start]:
            m_hp = _STRICT_HOST_PORT_RE.fullmatch(body, auth_start, inner_end)
            if not m_hp:
                return False
            port_s = m_hp.group(1) or m_hp.group(2)
            if port_s is not None:
                if port_s.startswith("0") or not (1 <= int(port_s) <= 65535):
                    return False
        return True
    return _authority_closed_by_outer_delim(
        body[auth_start:i], outer_stack, body[rem_pos:] + initial_suffix, expected_close=expected_close
    )


def _scan_leading_wrappers(
    text,
    start=0,
    *,
    next_md_closer=None,
    next_md_forbid=None,
    next_lparen=None,
    next_dslash=None,
    next_at=None,
    next_stop=None,
    next_ws=None,
    bracket_matches=None,
    dead_starts=None,
):
    n = len(text)
    if start >= n or (dead_starts is not None and start in dead_starts):
        return start, []

    if next_dslash is None:
        next_dslash = text.find("//", start)
    elif 0 <= next_dslash < start:
        next_dslash = text.find("//", start)

    if next_at is None:
        next_at = text.find("@", start)
    elif 0 <= next_at < start:
        next_at = text.find("@", start)

    if next_ws is None:
        m_ws = _WS_RE.search(text, start)
        next_ws = m_ws.start() if m_ws else -1
    elif 0 <= next_ws < start:
        m_ws = _WS_RE.search(text, start)
        next_ws = m_ws.start() if m_ws else -1

    ws_limit = next_ws if next_ws >= start else n
    if not (start <= next_dslash < ws_limit) and not (start <= next_at < ws_limit):
        return start, []

    if next_md_closer is None:
        next_md_closer = text.find("](", start)
    elif 0 <= next_md_closer < start:
        next_md_closer = text.find("](", start)

    if next_lparen is None:
        next_lparen = text.find("(", start)
    elif 0 <= next_lparen < start:
        next_lparen = text.find("(", start)

    pos = start
    ops = []
    colon_indices = []
    paren_indices = []
    if next_md_closer >= start:
        if next_md_forbid is None or (0 <= next_md_forbid < start):
            m_forbid = _MD_TAIL_FORBID_RE.search(text, start)
            next_md_forbid = m_forbid.start() if m_forbid else -1
    else:
        next_md_forbid = -1

    while pos < n:
        if _SCHEME_START_AT_RE.match(text, pos) or text.startswith("//", pos):
            break
        if text[pos] == "[" and next_md_closer >= pos:
            if bracket_matches is None:
                bracket_matches = _compute_bracket_matches(text)
            if 0 <= next_ws < pos:
                m_ws = _WS_RE.search(text, pos)
                next_ws = m_ws.start() if m_ws else -1
            md_end = bracket_matches.get(pos, -1)
            if (
                md_end >= 0
                and md_end + 2 < n
                and text[md_end + 1] == "("
                and not (0 <= next_ws < md_end)
            ):
                ops.append(("md_label", pos, md_end + 2))
                pos = md_end + 2
                if 0 <= next_md_closer < pos:
                    next_md_closer = text.find("](", pos)
                if 0 <= next_lparen < pos:
                    next_lparen = text.find("(", pos)
                if 0 <= next_dslash < pos:
                    next_dslash = text.find("//", pos)
                continue
        if 0 <= next_dslash < pos:
            next_dslash = text.find("//", pos)
        if 0 <= next_md_forbid < pos and next_md_closer >= pos:
            m_forbid = _MD_TAIL_FORBID_RE.search(text, pos)
            next_md_forbid = m_forbid.start() if m_forbid else -1
        if (
            next_md_closer >= pos
            and next_md_closer + 2 < n
            and not (0 <= next_md_forbid < next_md_closer)
            and not (0 <= next_dslash < next_md_closer)
        ):
            end_pos = next_md_closer + 2
            paren_indices.append(len(ops))
            ops.append(("md_tail", pos, end_pos))
            pos = end_pos
            if 0 <= next_md_closer < pos:
                next_md_closer = text.find("](", pos)
            if 0 <= next_lparen < pos:
                next_lparen = text.find("(", pos)
            continue
        if text[pos] in _WRAP_SCAN_CHARS:
            ops.append(("lit", pos, pos + 1))
            pos += 1
            if 0 <= next_lparen < pos:
                next_lparen = text.find("(", pos)
            continue
        if text[pos] == "[" and not _is_ipv6_bracket_at(text, pos):
            ops.append(("lit", pos, pos + 1))
            pos += 1
            continue
        m_eq = _EQ_WRAP_AT_RE.match(text, pos)
        if m_eq and m_eq.end() < n:
            ops.append(("eq", pos, m_eq.end()))
            pos = m_eq.end()
            continue
        m_col = _COLON_LBL_WRAP_AT_RE.match(text, pos)
        if m_col and m_col.end() < n:
            colon_indices.append(len(ops))
            ops.append(("colon_lbl", pos, m_col.end()))
            pos = m_col.end()
            continue
        if next_lparen >= pos:
            m_fn = _FN_WRAP_AT_RE.match(text, pos)
            if m_fn and m_fn.end() < n:
                paren_indices.append(len(ops))
                ops.append(("fn", pos, m_fn.end()))
                pos = m_fn.end()
                if pos > next_lparen:
                    next_lparen = text.find("(", pos)
                continue
        break

    if not ops:
        return start, ops

    if 0 <= next_at < pos:
        next_at = text.find("@", pos)
    if next_stop is None or (0 <= next_stop < pos):
        m_stop = _STOP_CHAR_RE.search(text, pos)
        next_stop = m_stop.start() if m_stop else n
    popped_only_tail = True

    def _truncate(cut):
        nonlocal pos, next_at, next_stop
        new_pos = ops[cut][1]
        for k in range(pos - 1, new_pos - 1, -1):
            c = text[k]
            if c == "@":
                next_at = k
            elif c in ("/", "?", "#") or c.isspace():
                next_stop = k
        pos = new_pos
        del ops[cut:]
        while colon_indices and colon_indices[-1] >= cut:
            colon_indices.pop()
        while paren_indices and paren_indices[-1] >= cut:
            paren_indices.pop()

    while ops:
        is_scheme_or_proto = bool(_SCHEME_START_AT_RE.match(text, pos) or text.startswith("//", pos))
        is_cred_start = next_at >= 0 and pos < next_at < next_stop and next_at + 1 < next_stop
        if not is_scheme_or_proto and not is_cred_start:
            if popped_only_tail and dead_starts is not None:
                dead_starts.add(ops[-1][1])
            _truncate(len(ops) - 1)
            continue
        if not is_scheme_or_proto and colon_indices:
            popped_only_tail = False
            _truncate(colon_indices[0])
            continue
        if not is_scheme_or_proto and paren_indices:
            at_pos = next_at
            if at_pos < 0:
                popped_only_tail = False
                _truncate(paren_indices[0])
                continue
            first_end = ops[paren_indices[0]][2]
            has_close_paren = text.find(")", first_end, at_pos) >= 0
            bad_cut = None
            for k in paren_indices:
                op_kind, s_pos, e_pos = ops[k]
                if op_kind == "md_tail":
                    md_head = text[s_pos : e_pos - 1]
                    if ":" in md_head and "@" not in md_head:
                        bad_cut = k
                        break
            bad_paren_cut = None
            if has_close_paren:
                min_rel = 0
                p_idx = len(paren_indices) - 1
                while p_idx >= 0 and ops[paren_indices[p_idx]][2] >= at_pos:
                    p_idx -= 1
                for idx in range(at_pos - 1, first_end - 1, -1):
                    c = text[idx]
                    if c == ")":
                        min_rel -= 1
                    elif c == "(":
                        min_rel = min(0, min_rel + 1)
                    while p_idx >= 0 and ops[paren_indices[p_idx]][2] == idx:
                        if min_rel < 0:
                            bad_paren_cut = paren_indices[p_idx]
                        p_idx -= 1
            if bad_paren_cut is not None and (bad_cut is None or bad_paren_cut < bad_cut):
                bad_cut = bad_paren_cut
            if bad_cut is not None:
                popped_only_tail = False
                _truncate(bad_cut)
                continue
        break

    return pos, ops


def _strip_leading_wrappers(rest, *, redact_labels=False, _collect_tasks=False):
    pos, ops = _scan_leading_wrappers(rest, 0)

    if _collect_tasks:
        if not ops:
            return [], rest
        tasks = []
        for kind, s_pos, e_pos in ops:
            if kind == "md_label":
                label = rest[s_pos + 1 : e_pos - 2]
                if redact_labels and any(tok in label for tok in ("@", "://", "//", "?", "#")):
                    tasks.append(("emit", "["))
                    tasks.append(("redact", label, True))
                    tasks.append(("emit", "]("))
                else:
                    tasks.append(("emit", f"[{label}]("))
            elif kind == "md_tail":
                md_head = rest[s_pos : e_pos - 1]
                if redact_labels and any(tok in md_head for tok in ("@", "://", "//", "?", "#")):
                    tasks.append(("redact", md_head, True))
                    tasks.append(("emit", "("))
                else:
                    tasks.append(("emit", f"{md_head}("))
            else:
                tasks.append(("emit", rest[s_pos:e_pos]))
        return tasks, rest[pos:]

    if not ops:
        return "", rest

    out = []
    for kind, s_pos, e_pos in ops:
        if kind == "md_label":
            label = rest[s_pos + 1 : e_pos - 2]
            if redact_labels and any(tok in label for tok in ("@", "://", "//", "?", "#")):
                out.append(f"[{_redact_chunk(label)}](")
            else:
                out.append(f"[{label}](")
        elif kind == "md_tail":
            md_head = rest[s_pos : e_pos - 1]
            if redact_labels and any(tok in md_head for tok in ("@", "://", "//", "?", "#")):
                out.append(f"{_redact_chunk(md_head)}(")
            else:
                out.append(f"{md_head}(")
        else:
            out.append(rest[s_pos:e_pos])
    return "".join(out), rest[pos:]


def _has_cred_auth(s):
    n = len(s)
    pos = 0
    while pos < n:
        idx = s.find("@", pos)
        if idx < 0:
            return False
        if (
            idx > 0
            and idx + 1 < n
            and not (s[idx - 1] in "/?#" or s[idx - 1].isspace())
            and not (s[idx + 1] in "/?#" or s[idx + 1].isspace())
        ):
            return True
        pos = idx + 1
    return False


def _find_scheme_start(s):
    n = len(s)
    pos = 0
    while pos < n:
        idx = s.find("://", pos)
        if idx < 0:
            return -1
        if idx > 0:
            j = idx - 1
            alpha_start = -1
            while j >= 0 and (
                ("a" <= s[j] <= "z")
                or ("A" <= s[j] <= "Z")
                or ("0" <= s[j] <= "9")
                or s[j] in "+.-"
            ):
                if ("a" <= s[j] <= "z") or ("A" <= s[j] <= "Z"):
                    alpha_start = j
                j -= 1
            if alpha_start >= 0:
                return alpha_start
        pos = idx + 3
    return -1


def _match_md_link_label_with_url(text, start=0, *, bracket_matches=None, next_ws=None):
    n = len(text)
    if start < 0 or start >= n or text[start] != "[":
        return None
    if bracket_matches is not None:
        md_end = bracket_matches.get(start, -1)
        if md_end < 0 or md_end + 2 >= n or text[md_end + 1] != "(":
            return None
    else:
        b_depth = 0
        md_end = -1
        for idx in range(start, n):
            c = text[idx]
            if c == "[":
                b_depth += 1
            elif c == "]":
                b_depth -= 1
                if b_depth == 0:
                    if idx + 2 < n and text[idx + 1] == "(":
                        md_end = idx
                    break
        if md_end < 0:
            return None
    if next_ws is not None and (next_ws < 0 or next_ws > start):
        if 0 <= next_ws < md_end:
            return None
    else:
        if _WS_RE.search(text, start + 1, md_end) is not None:
            return None
    label = text[start + 1 : md_end]
    if "//" in label or _has_cred_auth(label):
        return md_end, md_end + 2
    return None


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _scan_authority_pct_ambiguity(body, scan_pos, end_pos):
    j = scan_pos
    while j < end_pos:
        pct = body.find("%", j, end_pos)
        if pct < 0:
            return False, end_pos
        run_end = pct + 1
        while run_end < end_pos and (body[run_end] == "%" or body[run_end] in _HEX_DIGITS):
            run_end += 1
        if _netloc_has_decoded_control_or_delim(body[pct:run_end]):
            return True, pct
        j = run_end
    return False, end_pos


def _redact_single_url(raw_url):
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    prefix, core, suffix = _split_url_affixes(raw)
    return f"{prefix}{_redact_url_core(core)}{suffix}"


def _split_adjacent_urls(body, initial_prefix="", initial_suffix=""):
    if not body:
        return [], []
    m_start = _SCHEME_START_RE.match(body)
    if m_start:
        state = "authority"
        i = m_start.end()
        auth_start = i
        has_scheme_or_proto = True
    elif body.startswith("//"):
        state = "authority"
        i = 2
        auth_start = 2
        has_scheme_or_proto = True
    else:
        state = "authority"
        i = 0
        auth_start = 0
        has_scheme_or_proto = False

    outer_stack = _outer_wrapper_closers(initial_prefix)
    expected_close = "".join(reversed(outer_stack))
    outer_closers = frozenset(outer_stack)
    delim_idx_box = [None]
    saw_at = False
    auth_ambiguous = False
    auth_pct_scan_pos = auth_start
    parts = []
    seps = []
    seg_start = 0
    n = len(body)
    next_md_closer = body.find("](")
    m_md_forbid = _MD_TAIL_FORBID_RE.search(body)
    next_md_forbid = m_md_forbid.start() if m_md_forbid else -1
    next_lparen = body.find("(")
    next_dslash = body.find("//")
    bracket_matches = None
    m_ws = _WS_RE.search(body)
    next_ws = m_ws.start() if m_ws else -1
    next_at = body.find("@")
    m_stop = _STOP_CHAR_RE.search(body)
    next_stop = m_stop.start() if m_stop else n
    wrapper_scan_max = -1
    dead_starts = set()

    while i < n:
        ch = body[i]
        if state == "authority" and has_scheme_or_proto:
            if ch in ("/", "?", "#", "[", "]") or ch in _SEP_SPLIT_CHARS:
                if not auth_ambiguous and auth_pct_scan_pos < i:
                    auth_ambiguous, auth_pct_scan_pos = _scan_authority_pct_ambiguity(
                        body, auth_pct_scan_pos, i
                    )
                if auth_ambiguous and (
                    ch in ("/", "?", "#", "[")
                    or (ch == "]" and i + 1 < n and body[i + 1] == "(")
                    or (
                        ch in _SEP_SPLIT_CHARS
                        and not ((ch == "'" or ch in _TYPO_QUOTES) and i + 1 < n and body[i + 1] in ",;)]|")
                    )
                ):
                    break
        if ch == "[" and i > seg_start:
            if 0 <= next_md_closer < i:
                next_md_closer = body.find("](", i)
            if next_md_closer >= i:
                if bracket_matches is None:
                    bracket_matches = _compute_bracket_matches(body)
                if 0 <= next_ws < i:
                    m_ws = _WS_RE.search(body, i)
                    next_ws = m_ws.start() if m_ws else -1
                md_m = _match_md_link_label_with_url(
                    body, i, bracket_matches=bracket_matches, next_ws=next_ws
                )
                if md_m is not None:
                    unclosed_bare_auth = (
                        state == "authority"
                        and not saw_at
                        and i > auth_start
                        and not _check_authority_closed(
                            body, auth_start, i, i, outer_stack, initial_suffix,
                            expected_close=expected_close, outer_closers=outer_closers, delim_idx_box=delim_idx_box,
                        )
                    )
                    if not unclosed_bare_auth:
                        parts.append(body[seg_start:i])
                        seps.append("")
                        seg_start = i
                        md_pos = md_m[1]
                        end_md, _ = _scan_leading_wrappers(
                            body,
                            md_pos,
                            next_md_closer=next_md_closer,
                            next_md_forbid=next_md_forbid,
                            next_lparen=next_lparen,
                            next_dslash=next_dslash,
                            next_at=next_at,
                            next_stop=next_stop,
                            next_ws=next_ws,
                            bracket_matches=bracket_matches,
                            dead_starts=dead_starts,
                        )
                        outer_stack = _outer_wrapper_closers("(" + body[md_pos:end_md])
                        expected_close = "".join(reversed(outer_stack))
                        outer_closers = frozenset(outer_stack)
                        state = "authority"
                        saw_at = False
                        m_md_s = _SCHEME_START_AT_RE.match(body, end_md)
                        if m_md_s:
                            has_scheme_or_proto = True
                            i = m_md_s.end()
                        elif body.startswith("//", end_md):
                            has_scheme_or_proto = True
                            i = end_md + 2
                        else:
                            has_scheme_or_proto = False
                            i = end_md
                        auth_start = i
                        auth_ambiguous = False
                        auth_pct_scan_pos = auth_start
                        continue
            closed_by_prev_paren = body[i - 1] == ")" and ")" in outer_stack
            immediate_url_after_bracket = False
            if not closed_by_prev_paren and not _is_ipv6_bracket_at(body, i) and i + 1 < n:
                if _SCHEME_START_AT_RE.match(body, i + 1) or body.startswith("//", i + 1):
                    immediate_url_after_bracket = True
                elif not (state == "authority" and not saw_at):
                    if 0 <= next_at < i + 1:
                        next_at = body.find("@", i + 1)
                    if 0 <= next_stop < i + 1:
                        m_stop = _STOP_CHAR_RE.search(body, i + 1)
                        next_stop = m_stop.start() if m_stop else n
                    if next_at >= 0 and i + 1 < next_at < next_stop and next_at + 1 < next_stop:
                        immediate_url_after_bracket = True
                if not immediate_url_after_bracket and i + 1 > wrapper_scan_max:
                    j = i + 1
                    while j < n and body[j] in _WRAP_SCAN_CHARS:
                        j += 1
                    if j > i + 1 and j < n:
                        if _SCHEME_START_AT_RE.match(body, j) or body.startswith("//", j):
                            immediate_url_after_bracket = True
                        elif not (state == "authority" and not saw_at):
                            if 0 <= next_at < j:
                                next_at = body.find("@", j)
                            if 0 <= next_stop < j:
                                m_stop = _STOP_CHAR_RE.search(body, j)
                                next_stop = m_stop.start() if m_stop else n
                            if next_at >= 0 and j < next_at < next_stop and next_at + 1 < next_stop:
                                immediate_url_after_bracket = True
                    has_colon_lbl = False
                    scan_end = j
                    while not immediate_url_after_bracket and j < n:
                        while j < n and body[j] in _WRAP_SCAN_CHARS:
                            j += 1
                        seg_s = j
                        while j < n and (
                            ("a" <= body[j] <= "z")
                            or ("A" <= body[j] <= "Z")
                            or ("0" <= body[j] <= "9")
                            or body[j] in "._-"
                        ):
                            j += 1
                        if j > seg_s and j < n and body[j] in ("=", ":"):
                            if body[j] == ":":
                                if body.startswith("://", j):
                                    j = seg_s
                                    break
                                has_colon_lbl = True
                            j += 1
                            scan_end = max(scan_end, j)
                            continue
                        if 0 <= next_lparen < seg_s:
                            next_lparen = body.find("(", seg_s)
                        if next_lparen >= seg_s:
                            m_fn = _FN_WRAP_AT_RE.match(body, seg_s)
                            if m_fn and m_fn.end() < n:
                                j = m_fn.end()
                                scan_end = max(scan_end, j)
                                continue
                        scan_end = max(scan_end, j)
                        j = seg_s
                        break
                    wrapper_scan_max = max(wrapper_scan_max, scan_end)
                    if not immediate_url_after_bracket and j > i + 1 and j < n:
                        if _SCHEME_START_AT_RE.match(body, j) or body.startswith("//", j):
                            immediate_url_after_bracket = True
                        elif not has_colon_lbl and not (state == "authority" and not saw_at):
                            if 0 <= next_at < j:
                                next_at = body.find("@", j)
                            if 0 <= next_stop < j:
                                m_stop = _STOP_CHAR_RE.search(body, j)
                                next_stop = m_stop.start() if m_stop else n
                            if next_at >= 0 and j < next_at < next_stop and next_at + 1 < next_stop:
                                immediate_url_after_bracket = True
            if closed_by_prev_paren or immediate_url_after_bracket:
                if state == "authority" and not saw_at and i > auth_start:
                    if immediate_url_after_bracket:
                        if body[auth_start] == "[":
                            host_only_or_port = bool(_IPV6_HOST_PORT_RE.fullmatch(body, auth_start, i))
                        else:
                            cpos = body.rfind(":", auth_start, i)
                            if cpos < 0:
                                host_only_or_port = True
                            else:
                                host_only_or_port = cpos > auth_start and body[cpos + 1 : i].isdigit()
                        unclosed_bare_auth = (
                            not host_only_or_port
                            and not _check_authority_closed(
                                body, auth_start, i, i, outer_stack, initial_suffix,
                                expected_close=expected_close, outer_closers=outer_closers, delim_idx_box=delim_idx_box,
                            )
                        )
                    else:
                        unclosed_bare_auth = not _check_authority_closed(
                            body, auth_start, i, i, outer_stack, initial_suffix,
                            expected_close=expected_close, outer_closers=outer_closers, delim_idx_box=delim_idx_box,
                        )
                else:
                    unclosed_bare_auth = False
                if not unclosed_bare_auth:
                    parts.append(body[seg_start:i])
                    seps.append("")
                    seg_start = i
                    outer_stack = []
                    expected_close = ""
                    outer_closers = frozenset()
                    state = "authority"
                    saw_at = False
                    pos_after = i + 1
                    m_b_scheme = _SCHEME_START_AT_RE.match(body, pos_after)
                    if m_b_scheme:
                        has_scheme_or_proto = True
                        i = m_b_scheme.end()
                    elif body.startswith("//", pos_after):
                        has_scheme_or_proto = True
                        i = pos_after + 2
                    else:
                        end_b, _ = _scan_leading_wrappers(
                            body,
                            pos_after,
                            next_md_closer=next_md_closer,
                            next_md_forbid=next_md_forbid,
                            next_lparen=next_lparen,
                            next_dslash=next_dslash,
                            next_at=next_at,
                            next_stop=next_stop,
                            next_ws=next_ws,
                            bracket_matches=bracket_matches,
                            dead_starts=dead_starts,
                        )
                        m_b_scheme = _SCHEME_START_AT_RE.match(body, end_b)
                        if m_b_scheme:
                            has_scheme_or_proto = True
                            i = m_b_scheme.end()
                        elif body.startswith("//", end_b):
                            has_scheme_or_proto = True
                            i = end_b + 2
                        else:
                            has_scheme_or_proto = False
                            i = pos_after
                    auth_start = i
                    auth_ambiguous = False
                    auth_pct_scan_pos = auth_start
                    continue
        if state == "authority":
            if ch == "@":
                saw_at = True
                i += 1
                continue
            if ch == "/":
                state = "path"
                i += 1
                continue
            if ch in ("?", "#"):
                state = "query"
                i += 1
                continue
            if not has_scheme_or_proto and saw_at and ch == ":":
                after = body[i + 1 :]
                if not re.match(r"^\d+(?:/|$)", after):
                    state = "path"
                    i += 1
                    continue
        elif state == "path":
            if ch in ("?", "#"):
                state = "query"
                i += 1
                continue

        if ch == "]" and i + 1 < n and body[i + 1] == "(":
            pos0 = i + 2
            if 0 <= next_md_closer < pos0:
                next_md_closer = body.find("](", pos0)
            if 0 <= next_md_forbid < pos0:
                m_md_forbid = _MD_TAIL_FORBID_RE.search(body, pos0)
                next_md_forbid = m_md_forbid.start() if m_md_forbid else -1
            if 0 <= next_lparen < pos0:
                next_lparen = body.find("(", pos0)
            if 0 <= next_dslash < pos0:
                next_dslash = body.find("//", pos0)
            if 0 <= next_at < pos0:
                next_at = body.find("@", pos0)
            if 0 <= next_stop < pos0:
                m_stop = _STOP_CHAR_RE.search(body, pos0)
                next_stop = m_stop.start() if m_stop else n
            if 0 <= next_ws < pos0:
                m_ws = _WS_RE.search(body, pos0)
                next_ws = m_ws.start() if m_ws else -1
            if bracket_matches is None and next_md_closer >= pos0:
                bracket_matches = _compute_bracket_matches(body)
            end_pos, _ = _scan_leading_wrappers(
                body,
                pos0,
                next_md_closer=next_md_closer,
                next_md_forbid=next_md_forbid,
                next_lparen=next_lparen,
                next_dslash=next_dslash,
                next_at=next_at,
                next_stop=next_stop,
                next_ws=next_ws,
                bracket_matches=bracket_matches,
                dead_starts=dead_starts,
            )
            wrap_len = end_pos - pos0
            m_next = _SCHEME_START_AT_RE.match(body, end_pos)
            is_scheme = m_next is not None
            is_proto = (not is_scheme) and body.startswith("//", end_pos)
            should_split = is_scheme or is_proto
            if not should_split and not (state == "authority" and not saw_at):
                at_end = -1 if next_at < 0 else (next_at if end_pos <= next_at else body.find("@", end_pos))
                if at_end > end_pos:
                    if end_pos <= next_stop:
                        stop_end = next_stop
                    else:
                        m_stop = _STOP_CHAR_RE.search(body, end_pos)
                        stop_end = m_stop.start() if m_stop else n
                    if at_end < stop_end and at_end + 1 < stop_end:
                        should_split = True

            if should_split:
                parts.append(body[seg_start:i])
                seps.append("](")
                seg_start = pos0
                wrap_prefix = body[pos0:end_pos]
                outer_stack = _outer_wrapper_closers("(" + wrap_prefix)
                expected_close = "".join(reversed(outer_stack))
                outer_closers = frozenset(outer_stack)
                if is_scheme:
                    state = "authority"
                    has_scheme_or_proto = True
                    saw_at = False
                    i = m_next.end()
                    auth_start = i
                elif is_proto:
                    state = "authority"
                    has_scheme_or_proto = True
                    saw_at = False
                    i = end_pos + 2
                    auth_start = i
                else:
                    state = "authority"
                    has_scheme_or_proto = False
                    saw_at = False
                    i = end_pos
                    auth_start = i
                auth_ambiguous = False
                auth_pct_scan_pos = auth_start
                continue

        if state != "query" and ch in _SEP_SPLIT_CHARS and not (
            (ch == "'" or ch in _TYPO_QUOTES) and i + 1 < n and body[i + 1] in ",;)]|"
        ):
            pos0 = i + 1
            if 0 <= next_md_closer < pos0:
                next_md_closer = body.find("](", pos0)
            if 0 <= next_md_forbid < pos0:
                m_md_forbid = _MD_TAIL_FORBID_RE.search(body, pos0)
                next_md_forbid = m_md_forbid.start() if m_md_forbid else -1
            if 0 <= next_lparen < pos0:
                next_lparen = body.find("(", pos0)
            if 0 <= next_dslash < pos0:
                next_dslash = body.find("//", pos0)
            if 0 <= next_at < pos0:
                next_at = body.find("@", pos0)
            if 0 <= next_stop < pos0:
                m_stop = _STOP_CHAR_RE.search(body, pos0)
                next_stop = m_stop.start() if m_stop else n
            if 0 <= next_ws < pos0:
                m_ws = _WS_RE.search(body, pos0)
                next_ws = m_ws.start() if m_ws else -1
            if bracket_matches is None and next_md_closer >= pos0:
                bracket_matches = _compute_bracket_matches(body)
            end_pos, _ = _scan_leading_wrappers(
                body,
                pos0,
                next_md_closer=next_md_closer,
                next_md_forbid=next_md_forbid,
                next_lparen=next_lparen,
                next_dslash=next_dslash,
                next_at=next_at,
                next_stop=next_stop,
                next_ws=next_ws,
                bracket_matches=bracket_matches,
                dead_starts=dead_starts,
            )
            m_next = _SCHEME_START_AT_RE.match(body, end_pos)
            is_scheme = m_next is not None
            is_proto = (not is_scheme) and body.startswith("//", end_pos)
            should_split = is_scheme or is_proto
            in_unclosed_authority = False
            if not should_split:
                in_unclosed_authority = (
                    state == "authority"
                    and not saw_at
                    and i > auth_start
                    and not _check_authority_closed(
                        body, auth_start, i, pos0, outer_stack, initial_suffix,
                        expected_close=expected_close, outer_closers=outer_closers, delim_idx_box=delim_idx_box,
                    )
                )
                if not in_unclosed_authority and not (state == "authority" and not saw_at):
                    at_end = -1 if next_at < 0 else (next_at if end_pos <= next_at else body.find("@", end_pos))
                    if at_end > end_pos:
                        if end_pos <= next_stop:
                            stop_end = next_stop
                        else:
                            m_stop = _STOP_CHAR_RE.search(body, end_pos)
                            stop_end = m_stop.start() if m_stop else n
                        if at_end < stop_end and at_end + 1 < stop_end:
                            should_split = True

            if not should_split and not in_unclosed_authority:
                if next_md_closer >= pos0:
                    if bracket_matches is None:
                        bracket_matches = _compute_bracket_matches(body)
                    md_m = _match_md_link_label_with_url(
                        body, pos0, bracket_matches=bracket_matches, next_ws=next_ws
                    )
                    if md_m is not None:
                        parts.append(body[seg_start:i])
                        seps.append(ch)
                        seg_start = pos0
                        md_pos = md_m[1]
                        end_md, _ = _scan_leading_wrappers(
                            body,
                            md_pos,
                            next_md_closer=next_md_closer,
                            next_md_forbid=next_md_forbid,
                            next_lparen=next_lparen,
                            next_dslash=next_dslash,
                            next_at=next_at,
                            next_stop=next_stop,
                            next_ws=next_ws,
                            bracket_matches=bracket_matches,
                            dead_starts=dead_starts,
                        )
                        outer_stack = _outer_wrapper_closers("(" + body[md_pos:end_md])
                        expected_close = "".join(reversed(outer_stack))
                        outer_closers = frozenset(outer_stack)
                        state = "authority"
                        saw_at = False
                        m_md_s = _SCHEME_START_AT_RE.match(body, end_md)
                        if m_md_s:
                            has_scheme_or_proto = True
                            i = m_md_s.end()
                        elif body.startswith("//", end_md):
                            has_scheme_or_proto = True
                            i = end_md + 2
                        else:
                            has_scheme_or_proto = False
                            i = end_md
                        auth_start = i
                        auth_ambiguous = False
                        auth_pct_scan_pos = auth_start
                        continue

            if should_split:
                parts.append(body[seg_start:i])
                seps.append(ch)
                seg_start = pos0
                wrap_prefix = body[pos0:end_pos]
                outer_stack = _outer_wrapper_closers(wrap_prefix)
                expected_close = "".join(reversed(outer_stack))
                outer_closers = frozenset(outer_stack)
                if is_scheme:
                    state = "authority"
                    has_scheme_or_proto = True
                    saw_at = False
                    i = m_next.end()
                    auth_start = i
                elif is_proto:
                    state = "authority"
                    has_scheme_or_proto = True
                    saw_at = False
                    i = end_pos + 2
                    auth_start = i
                else:
                    state = "authority"
                    has_scheme_or_proto = False
                    saw_at = False
                    i = end_pos
                    auth_start = i
                auth_ambiguous = False
                auth_pct_scan_pos = auth_start
                continue

        i += 1

    parts.append(body[seg_start:])
    return parts, seps


def _peel_md_brackets_iter(cur):
    """Iteratively peel nested [...](tail) frames in O(n log n) when label contains a URL/credential."""
    if not (cur.startswith("[") and "](" in cur):
        return None
    n_cur = len(cur)
    bm = _compute_bracket_matches(cur)
    ws_pos = [idx for idx, ch in enumerate(cur) if ch.isspace()]
    dslash_pos = []
    p = cur.find("//")
    while p >= 0:
        dslash_pos.append(p)
        p = cur.find("//", p + 2)
    valid_at_pos = []
    sig_pos = []
    for idx, ch in enumerate(cur):
        if ch == "@":
            sig_pos.append(idx)
            if (
                0 < idx < n_cur - 1
                and not (cur[idx - 1] in "/?#" or cur[idx - 1].isspace())
                and not (cur[idx + 1] in "/?#" or cur[idx + 1].isspace())
            ):
                valid_at_pos.append(idx)
        elif ch in "?#" or (ch == "/" and idx + 1 < n_cur and cur[idx + 1] == "/"):
            sig_pos.append(idx)

    def _has_ws(lo, hi):
        return bisect_left(ws_pos, lo) < bisect_left(ws_pos, hi)

    def _has_sig(lo, hi):
        return bisect_left(sig_pos, lo) < bisect_left(sig_pos, hi)

    def _has_url(lo, hi):
        di = bisect_left(dslash_pos, lo)
        if di < len(dslash_pos) and dslash_pos[di] + 1 < hi:
            return True
        ai = bisect_left(valid_at_pos, lo + 1)
        return ai < len(valid_at_pos) and valid_at_pos[ai] + 1 < hi

    md0 = bm.get(0, -1)
    if (
        md0 < 0
        or md0 + 1 >= n_cur
        or cur[md0 + 1] != "("
        or _has_ws(0, md0)
        or not _has_url(1, md0)
    ):
        return None

    out_tasks = []
    frames = [("sub", 0, n_cur)]
    while frames:
        item = frames.pop()
        if item[0] == "emit":
            out_tasks.append(("emit", item[1]))
            continue
        _, lo, hi = item
        if lo >= hi:
            continue
        if cur[lo] == "[":
            md_end = bm.get(lo, -1)
            if (
                md_end >= 0
                and md_end + 1 < hi
                and cur[md_end + 1] == "("
                and not _has_ws(lo, md_end)
                and _has_url(lo + 1, md_end)
            ):
                t_lo = md_end + 2
                t_hi = hi
                if _has_sig(t_lo, t_hi):
                    frames.append(("sub", t_lo, t_hi))
                else:
                    frames.append(("emit", cur[t_lo:t_hi]))
                frames.append(("emit", "]("))
                frames.append(("sub", lo + 1, md_end))
                frames.append(("emit", "["))
                continue
        out_tasks.append(("redact", cur[lo:hi], True))
    return out_tasks


def _redact_chunk(chunk, *, _allow_split=True):
    if not chunk:
        return ""
    out = []
    work = [("redact", chunk, _allow_split)]
    while work:
        op = work.pop()
        if op[0] == "emit":
            out.append(op[1])
            continue
        _, cur, allow_split = op
        if not cur:
            continue

        pre_peel = _peel_md_brackets_iter(cur)
        if pre_peel is not None:
            for pt in reversed(pre_peel):
                work.append(pt)
            continue

        wrap_tasks, rest = _strip_leading_wrappers(cur, redact_labels=True, _collect_tasks=True)
        mid_peel = _peel_md_brackets_iter(rest)
        if mid_peel is not None:
            for pt in reversed(mid_peel):
                work.append(pt)
            for wt in reversed(wrap_tasks):
                work.append(wt)
            continue

        extra_prefix = ""
        if not _SCHEME_START_RE.match(rest) and not rest.startswith("//"):
            sch_start = _find_scheme_start(rest)
            if sch_start > 0:
                before = rest[:sch_start]
                if not any(c in before for c in ("?", "#", ",", ";", "@")):
                    extra_prefix = before
                    rest = rest[sch_start:]

        rest, suffix = _split_url_suffix(rest)
        init_prefix_str = "".join(wt[1] if wt[0] == "emit" else wt[1] for wt in wrap_tasks) + extra_prefix

        local_items = list(wrap_tasks)
        if extra_prefix:
            local_items.append(("emit", extra_prefix))
        if not rest:
            if suffix:
                local_items.append(("emit", suffix))
        elif not allow_split:
            local_items.append(("emit", _redact_single_url(rest)))
            if suffix:
                local_items.append(("emit", suffix))
        else:
            parts, seps = _split_adjacent_urls(rest, initial_prefix=init_prefix_str, initial_suffix=suffix)
            if len(parts) > 1:
                local_items.append(("redact", parts[0], False))
                for sep, nxt in zip(seps, parts[1:]):
                    if sep:
                        local_items.append(("emit", sep))
                    local_items.append(("redact", nxt, False))
            else:
                local_items.append(("emit", _redact_single_url(parts[0])))
            if suffix:
                local_items.append(("emit", suffix))
        for item in reversed(local_items):
            work.append(item)
    return "".join(out)


def _redact_url_credentials(text):
    raw = str(text or "")
    if not raw:
        return ""
    return re.sub(r'[^\s"<>`]+', lambda m: _redact_chunk(m.group(0)), raw)


def _extract_repo_slug_from_remote(url):
    raw = (url or "").strip()
    if not raw:
        return ""
    scp_m = re.fullmatch(r"git@github\.com:([^\s]+)", raw, flags=re.IGNORECASE)
    if scp_m:
        path = scp_m.group(1).strip("/")
    else:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("http", "https", "ssh", "git") or parsed.query or parsed.fragment:
            return ""
        host = (parsed.hostname or "").lower()
        if host != "github.com":
            return ""
        if parsed.scheme in ("http", "https") and (parsed.username is not None or parsed.password is not None):
            return ""
        if parsed.scheme in ("ssh", "git") and parsed.username and parsed.username != "git":
            return ""
        path = (parsed.path or "").strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if path.count("/") == 1 and REPO_RE.fullmatch(path):
        return path
    return ""


def _verify_pull_checkout(repo_root, upstream_repo):
    if not upstream_repo:
        raise ValueError("--pull requires a configured upstream_repo in pack metadata")
    _check_safe_dir(repo_root, label="git repo root")
    local_branch = _run_ro(["git", "-C", str(repo_root), "symbolic-ref", "--short", "-q", "HEAD"])
    if not local_branch:
        raise ValueError(f"git repo at {repo_root} is not on a local branch")
    cfg_remote = _run_ro(["git", "-C", str(repo_root), "config", "--get", f"branch.{local_branch}.remote"])
    cfg_merge = _run_ro(["git", "-C", str(repo_root), "config", "--get", f"branch.{local_branch}.merge"])
    if not cfg_remote or cfg_remote == "." or not cfg_merge:
        raise ValueError(f"git repo at {repo_root} branch {local_branch!r} has no upstream tracking config")
    if cfg_merge not in ("refs/heads/main", "main"):
        raise ValueError(
            f"git repo at {repo_root} branch {local_branch!r} configures merge {cfg_merge!r}; expected 'refs/heads/main'"
        )
    remote_url = _run_ro(["git", "-C", str(repo_root), "remote", "get-url", cfg_remote])
    cfg_url = _run_ro(["git", "-C", str(repo_root), "config", "--get", f"remote.{cfg_remote}.url"])
    extracted = _extract_repo_slug_from_remote(remote_url)
    if extracted != upstream_repo or (cfg_url and _extract_repo_slug_from_remote(cfg_url) != upstream_repo):
        raise ValueError(
            f"tracking remote {cfg_remote!r} does not match expected upstream_repo {upstream_repo!r}"
        )
    return cfg_remote, "refs/heads/main"


def _collect_registered_pack_paths(reg_path):
    if _check_safe_regular_file(reg_path, label="registry.db", allow_missing=True) is None:
        return []
    conn = _open_verified_sqlite_ro(reg_path, label="registry.db", dir_label="registry directory", timeout=3.0)
    try:
        _validate_registry_conn(conn, reg_path)
        out = []
        for rid, up_val, loc_val in conn.execute("SELECT id, upstream_db, local_db FROM packs").fetchall():
            if not isinstance(rid, str) or not isinstance(up_val, str) or not isinstance(loc_val, str):
                raise ValueError("registry.db contains non-text pack entry")
            if up_val and not os.path.isabs(up_val):
                raise ValueError(
                    f"registry.db entry {rid!r} has relative upstream_db {up_val!r}; re-register pack first"
                )
            if loc_val and not os.path.isabs(loc_val):
                raise ValueError(
                    f"registry.db entry {rid!r} has relative local_db {loc_val!r}; re-register pack first"
                )
            out.append((rid, Path(up_val) if up_val else None, Path(loc_val) if loc_val else None))
        return out
    finally:
        conn.close()


def _resolve_trusted_builder(pack_root, repo_root, manifest_builder, cli_builder):
    allowed_roots = [pack_root.resolve()]
    if repo_root is not None:
        allowed_roots.append(repo_root.resolve())

    def _check_under_allowed(cand, source_label):
        _check_safe_regular_file(cand, label=source_label, allow_missing=False)
        b_res = cand.resolve()
        if b_res.name != "build_upstream.py":
            raise ValueError(f"refusing invalid {source_label} filename: {cand}")
        if not any(b_res == r or r in b_res.parents for r in allowed_roots):
            raise ValueError(f"refusing unverified {source_label} path outside pack/repo root: {cand}")
        return cand

    if cli_builder is not None:
        return _check_under_allowed(Path(cli_builder), "builder")
    local_builder = pack_root / "build_upstream.py"
    if local_builder.exists() or local_builder.is_symlink():
        return _check_under_allowed(local_builder, "builder")
    if manifest_builder:
        return _check_under_allowed(Path(manifest_builder), "manifest builder")
    raise FileNotFoundError(f"build_upstream.py not found in {pack_root}")


def cmd_update(args):
    def _fail(msg, code=1):
        clean = _s1(_redact_url_credentials(str(msg)))
        if args.json:
            print(json.dumps({"ok": False, "error": clean}, indent=2))
            sys.exit(code)
        print(clean, file=sys.stderr)
        sys.exit(code)

    if not args.apply:
        if args.pull or args.no_install or getattr(args, "builder", None):
            _fail("--pull, --no-install, and --builder require --apply", code=2)
        try:
            st = collect_status(check_upstream=True, include_local=False)
        except (OSError, sqlite3.Error, ValueError) as exc:
            _fail(exc)
        if args.json:
            print(json.dumps(st["update"], indent=2))
            return
        upd = st["update"]
        print(
            f"state={_s1(upd['state'])}  built={_s1((upd['built_commit'] or 'n/a')[:10])}  "
            f"repo={_s1((upd['local_repo_head'] or 'n/a')[:10])}  remote={_s1((upd['remote_head'] or 'n/a')[:10])}"
            + (f"  error={_s1(upd['error'])}" if upd["error"] else "")
        )
        return

    stage_path = None
    try:
        pack_root, manifest = _read_pack_manifest()
        build_config = manifest.get("build_config")
        if not isinstance(build_config, dict):
            _fail("pack manifest missing build_config; re-render the pack with render_pack.py --build-db")

        def _load_expected_pack_cfg(cfg):
            if cfg.get("pack_path"):
                p_cfg = Path(cfg["pack_path"])
                _check_safe_regular_file(p_cfg, label="pack config", allow_missing=False)
                try:
                    loaded = json.loads(p_cfg.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
                    raise ValueError(f"invalid pack config at {p_cfg}") from exc
                if not isinstance(loaded, dict):
                    raise ValueError(f"pack config at {p_cfg} is not a JSON object")
                return loaded
            if isinstance(cfg.get("pack"), dict):
                return cfg["pack"]
            return {}

        expected_pack_dict = _load_expected_pack_cfg(build_config)
        if not expected_pack_dict:
            _fail("build_config missing pack definition")
        expected_meta_hint = {}
        for mk, pk in (
            ("pack_id", "pack_id"),
            ("pack_name", "display_name"),
            ("product", "product"),
            ("skill_name", "skill_name"),
            ("cli_name", "cli_name"),
            ("upstream_repo", "upstream_repo"),
            ("local_dir_name", "local_dir_name"),
        ):
            if expected_pack_dict.get(pk) is not None:
                expected_meta_hint[mk] = str(expected_pack_dict[pk])
        if expected_pack_dict.get("env_prefix"):
            expected_meta_hint["env_prefix"] = str(expected_pack_dict["env_prefix"])
        info = _resolve_pack_info(expected_meta_hint)
        expected_skill_name = expected_pack_dict.get("skill_name") or SKILL_DIR.name
        expected_cli_name = expected_pack_dict.get("cli_name") or info["cli_name"]
        expected_product = expected_pack_dict.get("product") or ""

        expected_repo_raw = getattr(args, "expected_repo_dir", None)
        expected_repo_path = None
        if expected_repo_raw is not None:
            if not str(expected_repo_raw).strip():
                _fail("expected repo_dir must not be empty")
            try:
                expected_repo_path = Path(expected_repo_raw).resolve(strict=True)
            except OSError as exc:
                _fail(f"expected repo_dir invalid or missing ({expected_repo_raw}): {exc}")
            if not expected_repo_path.is_dir():
                _fail(f"expected repo_dir is not a directory: {expected_repo_raw}")

        pack_dir_cfg = build_config.get("pack_dir")
        try:
            repo_root = _detect_source_repo_dir(
                pack_root, fail_on_timeout=True, require_git=(expected_repo_path is not None)
            )
        except TimeoutError as exc:
            _fail(str(exc))
        if expected_repo_path is not None:
            if repo_root is None:
                _fail(f"resolved repo_dir missing (expected {expected_repo_path})")
            try:
                resolved_repo = repo_root.resolve(strict=True)
            except OSError as exc:
                _fail(f"resolved repo_dir invalid ({repo_root}): {exc}")
            if resolved_repo != expected_repo_path:
                _fail(f"resolved repo_dir {resolved_repo} does not match expected {expected_repo_path}")
        cli_builder = getattr(args, "builder", None)
        builder = _resolve_trusted_builder(pack_root, repo_root, build_config.get("builder"), cli_builder)
        installer = pack_root / "install.sh"
        if not args.no_install:
            try:
                _check_safe_regular_file(installer, label="install.sh", allow_missing=False)
            except OSError as exc:
                _fail(f"installer unavailable at {installer} ({exc}); pass --no-install to skip")

        if args.pull:
            if repo_root is None:
                _fail("--pull requires running from a verified git checkout")
            pull_remote, pull_ref = _verify_pull_checkout(repo_root, info["upstream_repo"])
            if not args.json:
                print(f"Pulling latest commits in {_s1(str(repo_root))}...")
            res_pull = subprocess.run(
                ["git", "-C", str(repo_root), "pull", "--ff-only", pull_remote, pull_ref],
                capture_output=True,
                text=True,
                check=False,
                env=_sanitized_git_env(),
            )
            if not args.json:
                if res_pull.stdout:
                    print(_redact_url_credentials(res_pull.stdout), end="")
                if res_pull.returncode == 0 and res_pull.stderr:
                    print(_redact_url_credentials(res_pull.stderr), end="", file=sys.stderr)
            if res_pull.returncode != 0:
                detail = _redact_url_credentials((res_pull.stderr or res_pull.stdout or "").strip())
                _fail(detail or "git pull failed", code=res_pull.returncode)
            pack_root, manifest = _read_pack_manifest()
            build_config = manifest.get("build_config")
            if not isinstance(build_config, dict):
                _fail("pack manifest missing build_config after pull")
            expected_pack_dict = _load_expected_pack_cfg(build_config)
            if not expected_pack_dict:
                _fail("build_config missing pack definition after pull")
            pack_dir_cfg = build_config.get("pack_dir")
            try:
                repo_root = _detect_source_repo_dir(
                    pack_root, fail_on_timeout=True, require_git=(expected_repo_path is not None)
                )
            except TimeoutError as exc:
                _fail(str(exc))
            if repo_root is None:
                _fail("git checkout missing after pull")
            if expected_repo_path is not None:
                try:
                    resolved_repo_after = repo_root.resolve(strict=True)
                except OSError as exc:
                    _fail(f"resolved repo_dir invalid after pull ({repo_root}): {exc}")
                if resolved_repo_after != expected_repo_path:
                    _fail(f"resolved repo_dir after pull {resolved_repo_after} does not match expected {expected_repo_path}")
            _verify_pull_checkout(repo_root, info["upstream_repo"])
            builder = _resolve_trusted_builder(pack_root, repo_root, build_config.get("builder"), cli_builder)
            if not args.no_install:
                _check_safe_regular_file(installer, label="install.sh", allow_missing=False)

        out_path = upstream_db_path()
        reg_path_cur = registry_db_path()
        cur_local_db = local_dir_path(expected_meta_hint) / "local.db"

        def _validate_dest():
            _assert_distinct_db_paths([
                ("upstream_db", out_path),
                ("local_db", cur_local_db),
                ("registry_db", reg_path_cur),
            ])
            for reg_id, reg_up, reg_loc in _collect_registered_pack_paths(reg_path_cur):
                if reg_up is not None:
                    _assert_distinct_db_paths([("local_db", cur_local_db), ("registry_db", reg_path_cur), (f"registered_upstream:{reg_id}", reg_up)])
                    if reg_id != info["pack_id"]:
                        _assert_distinct_db_paths([("upstream_db", out_path), (f"registered_upstream:{reg_id}", reg_up)])
                if reg_loc is not None:
                    _assert_distinct_db_paths([("upstream_db", out_path), ("registry_db", reg_path_cur), (f"registered_local:{reg_id}", reg_loc)])
                    if reg_id != info["pack_id"]:
                        _assert_distinct_db_paths([("local_db", cur_local_db), (f"registered_local:{reg_id}", reg_loc)])
            st_dest = _check_safe_regular_file(out_path, label="upstream.db", allow_missing=True)
            if st_dest is not None:
                existing_meta = _read_upstream_meta_validated(
                    out_path,
                    require_full_schema=False,
                    expected_file_st=st_dest,
                    allow_legacy_source_urls=True,
                )
                ex_pid = existing_meta.get("pack_id") or ""
                ex_cli = existing_meta.get("cli_name") or ""
                ex_skill = existing_meta.get("skill_name") or ""
                ex_prod = existing_meta.get("product") or ""
                if ex_pid and ex_pid != info["pack_id"]:
                    raise ValueError(
                        f"existing upstream.db pack_id {ex_pid!r} does not match expected {info['pack_id']!r}"
                    )
                if (
                    ex_skill != expected_skill_name
                    or ex_cli != expected_cli_name
                    or (expected_product and ex_prod != expected_product)
                ):
                    if not ex_pid:
                        raise ValueError(
                            f"existing legacy upstream.db at {out_path} belongs to a different pack"
                        )
                    raise ValueError(
                        f"existing upstream.db at {out_path} identity ({ex_skill!r}, {ex_cli!r}, {ex_prod!r}) "
                        f"does not match expected ({expected_skill_name!r}, {expected_cli_name!r}, {expected_product!r})"
                    )
                return (st_dest.st_dev, st_dest.st_ino, ex_pid, ex_cli, ex_skill, ex_prod)
            return None

        pub_dir_key = None
        _ensure_private_dir_tree(out_path.parent, label="upstream db directory", mode=0o755)
        with _advisory_lock_file(out_path.parent / ".upstream.lock", label="upstream lock", create_mode=0o755) as dfd:
            pre_dest_ino = _validate_dest()

            fd, stage_name = tempfile.mkstemp(prefix=".upstream-stage-", suffix=".db", dir=str(out_path.parent))
            try:
                st_mk = os.fstat(fd)
            finally:
                os.close(fd)
            stage_path = Path(stage_name)
            st_stage_key = None
            _unlink_if_owned_fd(dfd, stage_path.name, {(st_mk.st_dev, st_mk.st_ino)}, target_display=stage_path)

            try:
                with tempfile.TemporaryDirectory() as tmp_cfg_dir:
                    cmd = [sys.executable, str(builder), "--out", str(stage_path)]
                    if build_config.get("pack_path"):
                        p_cfg = Path(build_config["pack_path"])
                        _check_safe_regular_file(p_cfg, label="pack config", allow_missing=False)
                        cmd.extend(["--pack", str(p_cfg)])
                    elif build_config.get("pack") is not None:
                        p_tmp = Path(tmp_cfg_dir) / "pack.json"
                        p_tmp.write_text(json.dumps(build_config["pack"]), encoding="utf-8")
                        cmd.extend(["--pack", str(p_tmp)])
                    else:
                        _fail("build_config missing pack definition")
                    if pack_dir_cfg:
                        cmd.extend(["--pack-dir", str(pack_dir_cfg)])
                    if build_config.get("corpus"):
                        c_cfg = Path(build_config["corpus"])
                        _check_safe_regular_file(c_cfg, label="corpus", allow_missing=False)
                        cmd.extend(["--corpus", str(c_cfg)])
                    if build_config.get("categories"):
                        cat_cfg = Path(build_config["categories"])
                        _check_safe_regular_file(cat_cfg, label="categories", allow_missing=False)
                        cmd.extend(["--categories", str(cat_cfg)])
                    for sdir in build_config.get("skills_dirs") or []:
                        sd_path = Path(sdir)
                        _check_safe_dir(sd_path, label="skills dir")
                        if not sd_path.is_dir():
                            _fail(f"skills directory not found: {sd_path}")
                        cmd.extend(["--skills-dir", str(sd_path)])

                    if not args.json:
                        print(f"Building {_s1(str(out_path))}...")
                    res_build = subprocess.run(cmd, capture_output=True, text=True, check=False, env=_sanitized_git_env())
                    if not args.json:
                        if res_build.stdout:
                            print(_redact_url_credentials(res_build.stdout), end="")
                        if res_build.returncode == 0 and res_build.stderr:
                            print(_redact_url_credentials(res_build.stderr), end="", file=sys.stderr)
                    if res_build.returncode != 0:
                        detail = (res_build.stderr or res_build.stdout or "").strip()
                        _fail(detail or "builder failed", code=res_build.returncode)

                st_stage = _check_safe_regular_file(stage_path, label="staged upstream.db", allow_missing=False)
                if st_stage.st_size == 0:
                    _fail(f"builder did not produce a non-empty database at {stage_path}")
                st_stage_key = (st_stage.st_dev, st_stage.st_ino)
                conn_check = _open_verified_sqlite_ro(
                    stage_path,
                    label="staged upstream.db",
                    dir_label="upstream db directory",
                    immutable=True,
                    timeout=3.0,
                    expected_file_st=st_stage,
                )
                try:
                    qc_res = conn_check.execute("PRAGMA quick_check").fetchone()
                    if not (qc_res and qc_res[0] == "ok"):
                        _fail(f"staged database failed PRAGMA quick_check: {stage_path}")
                    stage_meta = _validate_upstream_conn(
                        conn_check,
                        require_full_schema=True,
                        expected_pack_id=info["pack_id"],
                    )
                    _resolve_pack_info(stage_meta)
                    _verify_rendered_upstream_identity(stage_meta)
                    if expected_product and stage_meta.get("product") != expected_product:
                        raise ValueError(
                            f"staged upstream.db product {stage_meta.get('product')!r} does not match expected {expected_product!r}"
                        )
                    if stage_meta.get("cli_name") != expected_cli_name:
                        raise ValueError(
                            f"staged upstream.db cli_name {stage_meta.get('cli_name')!r} does not match expected {expected_cli_name!r}"
                        )
                    if stage_meta.get("skill_name") != expected_skill_name:
                        raise ValueError(
                            f"staged upstream.db skill_name {stage_meta.get('skill_name')!r} does not match expected {expected_skill_name!r}"
                        )
                    prob_cnt = conn_check.execute("SELECT count(*) FROM problems").fetchone()[0]
                    skill_cnt = conn_check.execute("SELECT count(*) FROM skills").fetchone()[0]
                finally:
                    conn_check.close()
                if build_config.get("corpus") and prob_cnt == 0:
                    _fail("staged database has zero corpus problems despite configured corpus input")
                if (build_config.get("skills_dirs") or []) and skill_cnt == 0:
                    _fail("staged database has zero skills despite configured skills_dirs input")
                if prob_cnt + skill_cnt == 0:
                    _fail("staged database contains neither corpus problems nor skills")

                stage_fd = os.open(stage_path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
                try:
                    st_stage_fd = os.fstat(stage_fd)
                    if not stat.S_ISREG(st_stage_fd.st_mode) or (st_stage_fd.st_dev, st_stage_fd.st_ino) != st_stage_key:
                        raise OSError(f"staged upstream.db inode changed before fchmod: {stage_path}")
                    os.fchmod(stage_fd, 0o644)
                    os.lseek(stage_fd, 0, os.SEEK_SET)
                    h = hashlib.sha256()
                    while True:
                        chunk = os.read(stage_fd, 65536)
                        if not chunk:
                            break
                        h.update(chunk)
                    sha = h.hexdigest()
                    st_stage_hashed = os.fstat(stage_fd)
                    if (
                        not stat.S_ISREG(st_stage_hashed.st_mode)
                        or st_stage_hashed.st_nlink != 1
                        or (st_stage_hashed.st_dev, st_stage_hashed.st_ino) != st_stage_key
                    ):
                        raise OSError(f"staged upstream.db inode changed during hashing: {stage_path}")
                    staged_size = st_stage_hashed.st_size
                    st_dfd = os.fstat(dfd)
                    st_dir_now = out_path.parent.lstat()
                    if not stat.S_ISDIR(st_dir_now.st_mode) or (st_dir_now.st_dev, st_dir_now.st_ino) != (st_dfd.st_dev, st_dfd.st_ino):
                        raise OSError(f"upstream directory inode changed before publication: {out_path.parent}")
                    post_dest_ino = _validate_dest()
                    if post_dest_ino != pre_dest_ino:
                        raise OSError(f"destination upstream.db changed during rebuild: {out_path}")
                    st_dfd_pub = os.fstat(dfd)
                    st_dir_pub = out_path.parent.lstat()
                    if not stat.S_ISDIR(st_dir_pub.st_mode) or (st_dir_pub.st_dev, st_dir_pub.st_ino) != (st_dfd_pub.st_dev, st_dfd_pub.st_ino):
                        raise OSError(f"upstream directory inode changed before publication: {out_path.parent}")
                    pub_dir_key = (st_dfd_pub.st_dev, st_dfd_pub.st_ino)
                    try:
                        st_dest_final = os.stat(out_path.name, dir_fd=dfd, follow_symlinks=False)
                    except FileNotFoundError:
                        st_dest_final = None
                    if st_dest_final is not None and not stat.S_ISREG(st_dest_final.st_mode):
                        raise OSError(f"refusing non-regular upstream.db: {out_path}")
                    final_dest_key = (st_dest_final.st_dev, st_dest_final.st_ino) if st_dest_final is not None else None
                    expected_dest_key = (pre_dest_ino[0], pre_dest_ino[1]) if pre_dest_ino is not None else None
                    if final_dest_key != expected_dest_key:
                        raise OSError(f"destination upstream.db changed before publication: {out_path}")
                    st_stage_final = os.stat(stage_path.name, dir_fd=dfd, follow_symlinks=False)
                    st_stage_fd_now = os.fstat(stage_fd)
                    if (
                        not stat.S_ISREG(st_stage_final.st_mode)
                        or st_stage_final.st_nlink != 1
                        or (st_stage_final.st_dev, st_stage_final.st_ino) != st_stage_key
                        or not stat.S_ISREG(st_stage_fd_now.st_mode)
                        or st_stage_fd_now.st_nlink != 1
                        or (st_stage_fd_now.st_dev, st_stage_fd_now.st_ino) != st_stage_key
                    ):
                        raise OSError(f"staged upstream.db inode changed before publication: {stage_path}")
                    os.replace(stage_path.name, out_path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
                    st_dir_after = out_path.parent.lstat()
                    if not stat.S_ISDIR(st_dir_after.st_mode) or (st_dir_after.st_dev, st_dir_after.st_ino) != pub_dir_key:
                        raise OSError(f"published upstream.db verification failed: {out_path}")
                    st_out_path = out_path.lstat()
                    st_out_dfd = os.stat(out_path.name, dir_fd=dfd, follow_symlinks=False)
                    if (
                        not stat.S_ISREG(st_out_path.st_mode)
                        or (st_out_path.st_dev, st_out_path.st_ino) != st_stage_key
                        or not stat.S_ISREG(st_out_dfd.st_mode)
                        or (st_out_dfd.st_dev, st_out_dfd.st_ino) != st_stage_key
                    ):
                        raise OSError(f"published upstream.db verification failed: {out_path}")
                finally:
                    os.close(stage_fd)
            finally:
                if st_stage_key is not None:
                    try:
                        st_clean = os.stat(stage_path.name, dir_fd=dfd, follow_symlinks=False)
                    except FileNotFoundError:
                        st_clean = None
                    if (
                        st_clean is not None
                        and stat.S_ISREG(st_clean.st_mode)
                        and (not hasattr(os, "geteuid") or st_clean.st_uid == os.geteuid())
                        and (st_clean.st_dev, st_clean.st_ino) == st_stage_key
                    ):
                        _unlink_if_owned_fd(
                            dfd,
                            stage_path.name,
                            {st_stage_key},
                            target_display=stage_path,
                        )
        st_dir_post = out_path.parent.lstat()
        st_out_post = out_path.lstat()
        if (
            pub_dir_key is None
            or not stat.S_ISDIR(st_dir_post.st_mode)
            or (st_dir_post.st_dev, st_dir_post.st_ino) != pub_dir_key
            or not stat.S_ISREG(st_out_post.st_mode)
            or (st_out_post.st_dev, st_out_post.st_ino) != st_stage_key
        ):
            raise OSError(f"published upstream.db verification failed: {out_path}")
    except (OSError, sqlite3.Error, ValueError, TypeError, RecursionError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        _fail(exc)

    install_warnings = []
    registered = None
    if not args.no_install:
        try:
            res_inst = subprocess.run(
                ["bash", str(installer)],
                capture_output=args.json,
                text=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _fail(exc)
        if res_inst.returncode != 0:
            detail = _redact_url_credentials((res_inst.stderr or res_inst.stdout or "").strip()) if args.json else "install.sh failed"
            _fail(detail or "install.sh failed", code=res_inst.returncode)
        if args.json:
            install_warnings = [
                _redact_url_credentials(ln.strip())
                for ln in (res_inst.stderr or "").splitlines()
                if ln.strip()
            ]
            registered = not any("register-pack failed" in w for w in install_warnings)
        try:
            st_dir_inst = out_path.parent.lstat()
            st_out_inst = out_path.lstat()
            if (
                pub_dir_key is None
                or not stat.S_ISDIR(st_dir_inst.st_mode)
                or (st_dir_inst.st_dev, st_dir_inst.st_ino) != pub_dir_key
                or not stat.S_ISREG(st_out_inst.st_mode)
                or (st_out_inst.st_dev, st_out_inst.st_ino) != st_stage_key
            ):
                raise OSError(f"published upstream.db verification failed after install: {out_path}")
            with _open_safe_dir_fd(out_path.parent, label="upstream db directory", create=False) as post_dfd:
                st_post_dfd = os.fstat(post_dfd)
                if (st_post_dfd.st_dev, st_post_dfd.st_ino) != pub_dir_key:
                    raise OSError(f"published upstream.db directory changed after install: {out_path.parent}")
                pfd = os.open(out_path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=post_dfd)
                try:
                    st_pfd = os.fstat(pfd)
                    if (
                        not stat.S_ISREG(st_pfd.st_mode)
                        or (st_pfd.st_dev, st_pfd.st_ino) != st_stage_key
                        or st_pfd.st_size != staged_size
                    ):
                        raise OSError(f"published upstream.db verification failed after install: {out_path}")
                    h_post = hashlib.sha256()
                    while True:
                        chunk = os.read(pfd, 65536)
                        if not chunk:
                            break
                        h_post.update(chunk)
                    if h_post.hexdigest() != sha:
                        raise OSError(f"published upstream.db digest mismatch after install: {out_path}")
                finally:
                    os.close(pfd)
            st_dir_post_hash = out_path.parent.lstat()
            st_out_post_hash = out_path.lstat()
            if (
                not stat.S_ISDIR(st_dir_post_hash.st_mode)
                or (st_dir_post_hash.st_dev, st_dir_post_hash.st_ino) != pub_dir_key
                or not stat.S_ISREG(st_out_post_hash.st_mode)
                or (st_out_post_hash.st_dev, st_out_post_hash.st_ino) != st_stage_key
            ):
                raise OSError(f"published upstream.db verification failed after install: {out_path}")
        except OSError as exc:
            _fail(exc)

    if args.json:
        payload = {
            "ok": True,
            "out": str(out_path),
            "sha256": sha,
            "quick_check": True,
            "pack_id": info["pack_id"],
            "git_commit": stage_meta.get("git_commit", ""),
            "installed": not args.no_install,
        }
        if not args.no_install:
            payload["registered"] = bool(registered)
            payload["warnings"] = install_warnings
        print(json.dumps(payload, indent=2))
    else:
        print(f"Verified {_s1(str(out_path))}: sha256={sha} quick_check=ok")


def cmd_context(_args):
    conn, has_local, meta = connect()
    cli = _cli_name(meta)
    display_name = _s1(meta.get("display_name") or meta.get("product") or "Upstream")
    print(
        f"{display_name} KB: version={_s1(meta.get('product_version', '?'))} | "
        f"corpus={_s1(str(meta.get('corpus_count', '?')))} | skills={_s1(str(meta.get('skill_count', '?')))} | "
        f"assets={_s1(str(meta.get('asset_count', '?')))}"
    )
    if not has_local:
        print(
            f"Local DB: none yet (run `{cli} discover --save`, or preview "
            f"`{cli} import-local <dir>` before applying with `--yes`)."
        )
        return
    overrides = conn.execute(
        "SELECT id, title, supersedes, summary, body FROM local.local_entries WHERE kind = 'override' AND active = 1 ORDER BY id"
    ).fetchall()
    if overrides:
        print(f"\nACTIVE OVERRIDES ({len(overrides)}): supersede upstream guidance:")
        for r in overrides:
            sup = f" [overrides: {_s1(r['supersedes'])}]" if r["supersedes"] else ""
            print(f"  local:{_s1(r['id'])}  {_s1(r['title'])}{sup}")
            body_text = _sanitize_terminal_text(r["body"]) if r["body"] else (_s1(r["summary"]) if r["summary"] else "")
            if body_text:
                for line in body_text.splitlines():
                    print(f"    {line}")
    else:
        print("Active overrides: none")
    facts = conn.execute(
        "SELECT id, kind, title, summary FROM local.local_entries WHERE kind IN ('device', 'env') AND active = 1 ORDER BY kind, id"
    ).fetchall()
    if facts:
        print(f"\nLOCAL PROFILE ({len(facts)}):")
        for r in facts:
            print(f"  local:{_s1(r['id'])}  [{_s1(r['kind'])}] {_s1(r['title'])}")
    logs = conn.execute(
        "SELECT id, title, updated_at FROM local.local_entries WHERE kind = 'logbook' AND active = 1 ORDER BY updated_at DESC, rowid DESC LIMIT 5"
    ).fetchall()
    if logs:
        print(f"\nRECENT LOGBOOK ({len(logs)} shown):")
        for r in logs:
            print(f"  local:{_s1(r['id'])}  [{_s1((r['updated_at'] or '')[:10])}] {_s1(r['title'])}")


def cmd_stats(_args):
    conn, has_local, meta = connect()
    up = upstream_db_path()
    product = _s1(meta.get("product", "?"))
    version = _s1(meta.get("product_version", "?"))
    print(
        f"upstream: {_s1(str(up))} ({up.stat().st_size:,} B) | "
        f"product={product} ({version}) | "
        f"corpus={_s1(str(meta.get('corpus_count', '?')))} | "
        f"skills={_s1(str(meta.get('skill_count', '?')))} ({_s1(str(meta.get('section_count', '?')))} sections) | "
        f"assets={_s1(str(meta.get('asset_count', '?')))}"
    )
    if has_local:
        counts = dict(conn.execute(
            "SELECT kind, count(*) FROM local.local_entries WHERE active = 1 GROUP BY kind"
        ).fetchall())
        ldb = local_dir_path(meta) / "local.db"
        print(
            f"local:    {_s1(str(ldb))} ({ldb.stat().st_size:,} B) | "
            f"overrides={counts.get('override', 0)} | "
            f"device={counts.get('device', 0)} | "
            f"env={counts.get('env', 0)} | "
            f"logbook={counts.get('logbook', 0)}"
        )
    else:
        print(f"local:    none yet ({_s1(str(local_dir_path(meta)))})")


class _SanitizingArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        clean = _s1(_redact_url_credentials(f"{self.prog}: error: {message}"))
        if "--json" in sys.argv:
            print(json.dumps({"ok": False, "error": clean}, indent=2))
            self.exit(2)
        self.print_usage(sys.stderr)
        self.exit(2, clean + "\n")


def build_parser():
    prog = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else "opskill"
    ap = _SanitizingArgumentParser(
        prog=_s1(_redact_url_credentials(prog)),
        description="Query dual-DB upstream and local knowledge store.",
    )
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=_SanitizingArgumentParser)

    p_search = sub.add_parser("search", help="Ranked search across local overrides, profile notes, skills, and corpus.")
    p_search.add_argument("query", nargs="*")
    p_search.add_argument(
        "--source",
        choices=["override", "device", "env", "logbook", "local", "skill", "corpus", "upstream"],
    )
    p_search.add_argument("--category")
    p_search.add_argument("--tag", action="append", default=[])
    p_search.add_argument("--limit", type=int, default=6)
    p_search.add_argument(
        "--read",
        type=int,
        default=0,
        help="Also print full text of the top N matched records in the same call.",
    )
    p_search.set_defaults(func=cmd_search)

    p_get = sub.add_parser("get", help="Fetch full text and provenance for one or more record ids.")
    p_get.add_argument("ids", nargs="+")
    p_get.add_argument("-v", "--verbose", action="store_true")
    p_get.set_defaults(func=cmd_get)

    p_skill = sub.add_parser("skill", help="List or read indexed skills and topic guides.")
    p_skill.add_argument("name", nargs="?")
    p_skill.add_argument("topic", nargs="?")
    p_skill.add_argument("section", nargs="?")
    p_skill.add_argument("--toc", action="store_true")
    p_skill.add_argument("--full", action="store_true")
    p_skill.set_defaults(func=cmd_skill)

    p_asset = sub.add_parser("asset", help="List or extract embedded skill assets.")
    p_asset.add_argument("name", nargs="?")
    p_asset.add_argument("dest", nargs="?")
    p_asset.add_argument("--list", action="store_true")
    p_asset.add_argument("--force", action="store_true")
    p_asset.set_defaults(func=cmd_asset)

    p_scout = sub.add_parser(
        "scout",
        allow_abbrev=False,
        help="Run embedded Luddite Scout scan (allowlist-guarded agent mode by default).",
    )
    p_scout.add_argument("target", nargs="?", help="GitHub owner/repo or URL (omit when using --dir).")
    p_scout.add_argument("--dir", help="Local directory to scan offline (pass --allow-osv to enable lockfile OSV queries).")
    p_scout.add_argument("--allow-osv", action="store_true", help="With --dir, allow lockfile package/version queries to api.osv.dev.")
    p_scout.add_argument("--gh-token", action="store_true", help="Use gh auth token for GitHub API rate limits.")
    p_scout.add_argument("--full", action="store_true", help="Human-readable full report (for a separate terminal).")
    p_scout.add_argument("--json", dest="json_only", action="store_true", help="With --full, emit JSON instead of text.")
    p_scout.set_defaults(func=cmd_scout)

    p_disc = sub.add_parser("discover", help="Inspect host/runtime environment (read-only) and optionally save to local.db.")
    p_disc.add_argument("--save", action="store_true")
    p_disc.add_argument("--json", action="store_true")
    p_disc.set_defaults(func=cmd_discover)

    p_imp = sub.add_parser("import-local", aliases=["import-device"], help="Import a local override folder into local.db.")
    p_imp.add_argument("dir")
    p_imp.add_argument("--dry-run", action="store_true")
    p_imp.add_argument("--yes", action="store_true", help="Confirm writing imported entries to local.db.")
    p_imp.set_defaults(func=cmd_import_local)

    p_ov = sub.add_parser("override", help="Manage local rules that supersede upstream guidance.")
    ov_sub = p_ov.add_subparsers(dest="action", required=True, parser_class=_SanitizingArgumentParser)
    ov_sub.add_parser("list").set_defaults(func=cmd_override)
    p_ov_add = ov_sub.add_parser("add")
    p_ov_add.add_argument("--id")
    p_ov_add.add_argument("--title", required=True)
    p_ov_add.add_argument("--supersedes", required=True)
    p_ov_add.add_argument("--body", required=True)
    p_ov_add.add_argument("--summary")
    p_ov_add.add_argument("--tags")
    p_ov_add.add_argument("--source-slug", dest="source_slug")
    p_ov_add.add_argument("--relation", choices=["", "override", "clone", "note"])
    p_ov_add.set_defaults(func=cmd_override)
    p_ov_rm = ov_sub.add_parser("remove")
    p_ov_rm.add_argument("id")
    p_ov_rm.set_defaults(func=cmd_override)

    p_log = sub.add_parser("log", help="Manage dated logbook entries.")
    log_sub = p_log.add_subparsers(dest="action", required=True, parser_class=_SanitizingArgumentParser)
    p_log_ls = log_sub.add_parser("list")
    p_log_ls.add_argument("--limit", type=int, default=15)
    p_log_ls.set_defaults(func=cmd_log)
    p_log_add = log_sub.add_parser("add")
    p_log_add.add_argument("--id")
    p_log_add.add_argument("--title", required=True)
    p_log_add.add_argument("--body", required=True)
    p_log_add.add_argument("--summary")
    p_log_add.add_argument("--tags")
    p_log_add.add_argument("--source-slug", dest="source_slug")
    p_log_add.add_argument("--relation", choices=["", "override", "clone", "note"])
    p_log_add.set_defaults(func=cmd_log)

    p_dev = sub.add_parser("device", help="Manage persistent device facts.")
    dev_sub = p_dev.add_subparsers(dest="action", required=True, parser_class=_SanitizingArgumentParser)
    dev_sub.add_parser("list").set_defaults(func=cmd_device)
    p_dev_set = dev_sub.add_parser("set")
    p_dev_set.add_argument("--id")
    p_dev_set.add_argument("--title", required=True)
    p_dev_set.add_argument("--body", required=True)
    p_dev_set.add_argument("--summary")
    p_dev_set.add_argument("--tags")
    p_dev_set.add_argument("--source-slug", dest="source_slug")
    p_dev_set.add_argument("--relation", choices=["", "override", "clone", "note"])
    p_dev_set.set_defaults(func=cmd_device)

    p_env = sub.add_parser("env", help="Manage persistent environment/toolchain facts.")
    env_sub = p_env.add_subparsers(dest="action", required=True, parser_class=_SanitizingArgumentParser)
    env_sub.add_parser("list").set_defaults(func=cmd_env)
    p_env_set = env_sub.add_parser("set")
    p_env_set.add_argument("--id")
    p_env_set.add_argument("--title", required=True)
    p_env_set.add_argument("--body", required=True)
    p_env_set.add_argument("--summary")
    p_env_set.add_argument("--tags")
    p_env_set.add_argument("--source-slug", dest="source_slug")
    p_env_set.add_argument("--relation", choices=["", "override", "clone", "note"])
    p_env_set.set_defaults(func=cmd_env)

    p_loc = sub.add_parser("local", help="Full CRUD, upstream cloning, and SQL export for local.db.")
    loc_sub = p_loc.add_subparsers(dest="action", required=True, parser_class=_SanitizingArgumentParser)
    p_loc_ls = loc_sub.add_parser("list")
    p_loc_ls.add_argument("--kind", choices=["override", "device", "env", "logbook"])
    p_loc_ls.add_argument("--all", action="store_true")
    p_loc_ls.set_defaults(func=cmd_local)
    p_loc_ed = loc_sub.add_parser("edit")
    p_loc_ed.add_argument("id")
    p_loc_ed.add_argument("--kind", choices=["override", "device", "env", "logbook"])
    p_loc_ed.add_argument("--title")
    p_loc_ed.add_argument("--summary")
    p_loc_ed.add_argument("--body")
    p_loc_ed.add_argument("--tags")
    p_loc_ed.add_argument("--supersedes")
    p_loc_ed.add_argument("--source-slug", dest="source_slug")
    p_loc_ed.add_argument("--relation", choices=["", "override", "clone", "note"])
    p_loc_ed.set_defaults(func=cmd_local)
    p_loc_ar = loc_sub.add_parser("archive")
    p_loc_ar.add_argument("id")
    p_loc_ar.set_defaults(func=cmd_local)
    p_loc_re = loc_sub.add_parser("restore")
    p_loc_re.add_argument("id")
    p_loc_re.set_defaults(func=cmd_local)
    p_loc_dl = loc_sub.add_parser("delete")
    p_loc_dl.add_argument("id")
    p_loc_dl.set_defaults(func=cmd_local)
    p_loc_cl = loc_sub.add_parser("clone")
    p_loc_cl.add_argument("source", help="Upstream corpus slug or skill:<name>/<filename>")
    p_loc_cl.add_argument("--kind", choices=["override", "device", "env", "logbook"], default="device")
    p_loc_cl.add_argument("--id")
    p_loc_cl.add_argument("--title")
    p_loc_cl.set_defaults(func=cmd_local)
    loc_sub.add_parser("export-sql").set_defaults(func=cmd_local)

    p_reg = sub.add_parser("register-pack", help="Register this dual-DB pack in Opinionated AI's SQLite pack registry.")
    p_reg.add_argument("--id", default=None)
    p_reg.add_argument("--name", default=None)
    p_reg.add_argument("--description", default=None)
    p_reg.add_argument("--registry", default=None)
    p_reg.set_defaults(func=cmd_register_pack)

    p_st = sub.add_parser("status", help="Inspect install state, DB hashes/integrity, and optional upstream updates.")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--check-upstream", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_upd = sub.add_parser("update", help="Check for upstream updates or rebuild and apply upstream.db.")
    p_upd_mode = p_upd.add_mutually_exclusive_group()
    p_upd_mode.add_argument("--check", action="store_true", help="Check local/remote upstream commit status.")
    p_upd_mode.add_argument("--apply", action="store_true", help="Rebuild upstream.db and refresh user install.")
    p_upd.add_argument("--pull", action="store_true", help="With --apply, run git pull --ff-only first.")
    p_upd.add_argument("--no-install", action="store_true", help="With --apply, skip running install.sh.")
    p_upd.add_argument("--builder", help="Path to build_upstream.py for --apply.")
    p_upd.add_argument("--expected-repo-dir", help="Refuse --apply unless verified source repo matches this directory.")
    p_upd.add_argument("--json", action="store_true")
    p_upd.set_defaults(func=cmd_update)

    p_ctx = sub.add_parser("context", help="One-call summary of KB version, active overrides, local profile, and logbook.")
    p_ctx.set_defaults(func=cmd_context)

    p_stats = sub.add_parser("stats", help="Show upstream and local database counts.")
    p_stats.set_defaults(func=cmd_stats)

    return ap


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except (ValueError, OSError, sqlite3.Error) as exc:
        if getattr(args, "json", False) or "--json" in sys.argv:
            print(json.dumps({"ok": False, "error": _s1(_redact_url_credentials(str(exc)))}, indent=2))
            sys.exit(1)
        _die(str(exc))


if __name__ == "__main__":
    main()
