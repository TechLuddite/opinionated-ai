"""Read-only agent memory audit, reader, toggle inspector, lint, reversible purge, and promote/export.

Pure Python 3 standard library module shared by the Opinionated AI CLI, agent workflows,
and desktop backend. All mutating operations default to dry-run preview unless apply=True
(or --apply) is passed. Internal SQLite memory stores are inspected strictly read-only.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

try:
    from skillpack import build_upstream, engine
except ImportError:
    _PKG_PARENT = str(Path(__file__).resolve().parent.parent)
    if _PKG_PARENT not in sys.path:
        sys.path.insert(0, _PKG_PARENT)
    from skillpack import build_upstream, engine


MEMORY_SCHEMA_VERSION = 1
MAX_MEMORY_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB per markdown file
MAX_BODY_PREVIEW_BYTES = 65536
MAX_SQLITE_ROWS = 200
MAX_CONFIG_BYTES = 256 * 1024
MAX_MANIFEST_BYTES = 4 * 1024 * 1024

VALID_LOCAL_KINDS = ("override", "device", "env", "logbook")
ALLOWED_PURGE_SUFFIX = ".md"

_NON_SLUG_CHARS_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

# Tiered sensitive-data lint rules. Raw matched values are NEVER stored or returned.
_LINT_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("private_key_header", "high", re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    (
        "api_key_prefix",
        "high",
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"),
    ),
    ("bearer_or_auth_token", "high", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}", re.I)),
    (
        "rfc1918_ipv4",
        "medium",
        re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"),
    ),
    (
        "internal_hostname",
        "medium",
        re.compile(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:local|lan|internal|home\.arpa|corp|intranet)\b", re.I),
    ),
    ("email", "medium", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    (
        "other_ipv4",
        "low",
        re.compile(r"\b(?!(?:10\.|172\.(?:1[6-9]|2\d|3[01])\.|192\.168\.))\d{1,3}(?:\.\d{1,3}){3}\b"),
    ),
    ("abs_local_path", "low", re.compile(r"(?<![A-Za-z0-9_])/(?:home|srv|etc)/[A-Za-z0-9._/-]+")),
]


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _estimate_tokens(byte_count: int) -> int:
    return (max(0, int(byte_count)) + 3) // 4


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _slug_part(text: str) -> str:
    lowered = str(text or "").lower().strip()
    cleaned = _MULTI_DASH_RE.sub("-", _NON_SLUG_CHARS_RE.sub("-", lowered)).strip("-")
    return cleaned or "memory"


def _validate_no_nul(value: str, label: str = "path") -> None:
    if "\x00" in value:
        raise ValueError(f"{label} contains NUL byte")


def _abs_no_deref(path: Path | str) -> Path:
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


def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_regular_file_bytes(path: Path, max_bytes: int = MAX_MEMORY_FILE_BYTES) -> bytes | None:
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size < 0 or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            buf = os.read(fd, min(65536, remaining))
            if not buf:
                break
            chunks.append(buf)
            remaining -= len(buf)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            return None
        return data
    except OSError:
        return None
    finally:
        os.close(fd)


def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    try:
        st = os.lstat(db_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        return None
    try:
        uri = f"{db_path.resolve().as_uri()}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=2.0)
    except (sqlite3.Error, OSError, ValueError):
        return None


def _truncate_preview(text: str, limit: int = MAX_BODY_PREVIEW_BYTES) -> tuple[str, bool]:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return text, False
    return raw[:limit].decode("utf-8", errors="ignore"), True


def _extract_title_from_md(text: str, fallback: str) -> str:
    in_fm = False
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx == 0 and stripped == "---":
            in_fm = True
            continue
        if in_fm:
            if stripped == "---":
                in_fm = False
                continue
            m = re.match(r"^(?:name|title)\s*:\s*(.+)$", stripped)
            if m:
                val = m.group(1).strip().strip('"').strip("'")
                if val:
                    return val[:120]
            continue
        if stripped.startswith("#"):
            h = stripped.lstrip("#").strip()
            if h:
                return h[:120]
    return fallback


def _entry_id(agent: str, unique_key: str) -> str:
    digest = _sha256_bytes(f"{agent}:{unique_key}".encode("utf-8"))[:12]
    return f"{_slug_part(agent)}-{digest}"


def _parse_toml_bool_keys(path: Path, allowed_keys: dict[str, set[str]]) -> dict[str, bool]:
    """Read ONLY allowlisted boolean keys from a TOML file; never return arbitrary values or secrets."""
    raw = _read_regular_file_bytes(path, max_bytes=MAX_CONFIG_BYTES)
    if raw is None:
        return {}
    text = raw.decode("utf-8", errors="replace")
    section = ""
    found: dict[str, bool] = {}
    for line in text.splitlines():
        st = line.strip()
        if not st or st.startswith("#"):
            continue
        msec = re.match(r"^\[([A-Za-z0-9_.\"-]+)\]$", st)
        if msec:
            section = msec.group(1).strip('"')
            continue
        keys_in_sec = allowed_keys.get(section)
        if not keys_in_sec:
            continue
        if "=" not in st:
            continue
        k, v = st.split("=", 1)
        k = k.strip().strip('"')
        if k not in keys_in_sec:
            continue
        v_clean = v.split("#", 1)[0].strip().lower()
        if v_clean in ("true", "false"):
            found[f"{section}.{k}" if section else k] = (v_clean == "true")
    return found


def _read_json_bool_keys(path: Path, allowed_keys: set[str]) -> dict[str, bool]:
    raw = _read_regular_file_bytes(path, max_bytes=MAX_CONFIG_BYTES)
    if raw is None:
        return {}
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}
    if not isinstance(obj, dict):
        return {}
    out: dict[str, bool] = {}
    for k in allowed_keys:
        if k in obj and isinstance(obj[k], bool):
            out[k] = obj[k]
    return out


def _mtime_iso(path: Path) -> str:
    try:
        ts = os.lstat(path).st_mtime
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return ""


def _shallow_dir_stats(directory: Path, *, max_entries: int = 20000) -> tuple[int, int]:
    """Return (file_count, total_bytes) quickly without reading file contents; capped at max_entries."""
    if not directory.is_dir() or directory.is_symlink():
        return 0, 0
    files = 0
    total = 0
    seen = 0
    for cur_root, dirs, fnames in os.walk(directory, topdown=True, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(cur_root) / d).is_symlink()]
        for fn in fnames:
            seen += 1
            if seen > max_entries:
                return files, total
            fp = Path(cur_root) / fn
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                files += 1
                total += st.st_size
    return files, total


def decode_claude_project_path(encoded: str) -> tuple[str, bool]:
    """Decode Claude Code's encoded project directory name using filesystem-aware backtracking.

    Handles hyphenated directory names and '--' hidden-directory prefixes (e.g. '/.config').
    Returns (decoded_path, exists_on_disk).
    """
    if not encoded or not isinstance(encoded, str):
        return "", False
    if not encoded.startswith("-"):
        exists = os.path.exists(encoded)
        return encoded, exists
    s = encoded[1:]
    parts_raw = s.split("-")
    memo: dict[tuple[str, int], str | None] = {}

    def _solve(cur_path: str, idx: int) -> str | None:
        key = (cur_path, idx)
        if key in memo:
            return memo[key]
        if idx == len(parts_raw):
            res = cur_path if os.path.exists(cur_path) else None
            memo[key] = res
            return res
        # Handle '--' producing an empty token at idx: next component may begin with '.'.
        if parts_raw[idx] == "" and idx + 1 < len(parts_raw):
            for end in range(idx + 2, len(parts_raw) + 1):
                if any(t == "" for t in parts_raw[idx + 1 : end]):
                    break
                seg = "." + "-".join(parts_raw[idx + 1 : end])
                cand = os.path.join(cur_path, seg)
                if os.path.exists(cand):
                    r = _solve(cand, end)
                    if r is not None:
                        memo[key] = r
                        return r
        # Normal segment joining 1..k tokens with '-'.
        if parts_raw[idx] != "":
            for end in range(idx + 1, len(parts_raw) + 1):
                if any(t == "" for t in parts_raw[idx:end]):
                    break
                seg = "-".join(parts_raw[idx:end])
                cand = os.path.join(cur_path, seg)
                if os.path.exists(cand):
                    r = _solve(cand, end)
                    if r is not None:
                        memo[key] = r
                        return r
        memo[key] = None
        return None

    found = _solve("/", 0)
    if found is not None:
        return found, True
    fallback = "/" + s.replace("--", "/.").replace("-", "/")
    return fallback, os.path.exists(fallback)


def lint_memory_text(text: str) -> list[dict]:
    """Scan memory text for tiered sensitive-data indicators without returning matched values."""
    if not text:
        return []
    findings: list[dict] = []
    lines = text.splitlines()
    for rule_name, severity, rx in _LINT_RULES:
        count = 0
        line_nums: list[int] = []
        for idx, line in enumerate(lines, start=1):
            hits = rx.findall(line)
            if hits:
                count += len(hits)
                if len(line_nums) < 20:
                    line_nums.append(idx)
        if count > 0:
            findings.append({
                "rule": rule_name,
                "severity": severity,
                "count": count,
                "lines": line_nums,
            })
    return findings


def redact_high_severity_text(text: str) -> str:
    """Replace any line matching a high-severity lint rule with a redacted placeholder."""
    high_rules = [(name, rx) for name, sev, rx in _LINT_RULES if sev == "high"]
    out_lines: list[str] = []
    for line in text.splitlines():
        matched_rule = next((name for name, rx in high_rules if rx.search(line)), None)
        if matched_rule:
            out_lines.append(f"[REDACTED: {matched_rule}]")
        else:
            out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if text.endswith("\n") else "")


def _lint_max_severity(findings: list[dict]) -> str:
    sevs = {f["severity"] for f in findings}
    if "high" in sevs:
        return "high"
    if "medium" in sevs:
        return "medium"
    if "low" in sevs:
        return "low"
    return "none"


def _make_entry(
    *,
    agent: str,
    unique_key: str,
    title: str,
    scope: str,
    project_path: str,
    project_exists: bool,
    storage_kind: str,
    source_path: str,
    body: str,
    updated_at: str,
    purgeable: bool,
    raw_bytes: int | None = None,
) -> dict:
    body_bytes = len(body.encode("utf-8", errors="replace"))
    eff_bytes = raw_bytes if raw_bytes is not None else body_bytes
    preview, truncated = _truncate_preview(body)
    lint = lint_memory_text(body)
    return {
        "id": _entry_id(agent, unique_key),
        "agent": agent,
        "title": title.strip() or unique_key,
        "scope": scope,
        "project_path": project_path,
        "project_exists": bool(project_exists),
        "storage_kind": storage_kind,
        "source_path": source_path,
        "bytes": int(eff_bytes),
        "est_tokens": _estimate_tokens(eff_bytes),
        "updated_at": updated_at,
        "purgeable": bool(purgeable),
        "body": preview,
        "body_truncated": truncated,
        "lint_findings": lint,
        "lint_max_severity": _lint_max_severity(lint),
    }


def _scan_claude(home: Path) -> tuple[list[dict], dict]:
    claude_dir = home / ".claude"
    projects_dir = claude_dir / "projects"
    entries: list[dict] = []
    if projects_dir.is_dir() and not projects_dir.is_symlink():
        for pdir in sorted(projects_dir.iterdir()):
            if not pdir.is_dir() or pdir.is_symlink():
                continue
            decoded, exists = decode_claude_project_path(pdir.name)
            scope = "workspace" if exists else "orphaned"
            mdir = pdir / "memory"
            if not mdir.is_dir() or mdir.is_symlink():
                continue
            for md in sorted(mdir.iterdir()):
                if not md.name.endswith(".md") or md.is_symlink():
                    continue
                raw = _read_regular_file_bytes(md)
                if raw is None:
                    continue
                text = raw.decode("utf-8", errors="replace")
                entries.append(_make_entry(
                    agent="claude",
                    unique_key=str(md),
                    title=_extract_title_from_md(text, md.stem),
                    scope=scope,
                    project_path=decoded,
                    project_exists=exists,
                    storage_kind="markdown",
                    source_path=str(md),
                    body=text,
                    updated_at=_mtime_iso(md),
                    purgeable=True,
                    raw_bytes=len(raw),
                ))

    settings_path = claude_dir / "settings.json"
    flags = _read_json_bool_keys(settings_path, {"autoMemoryEnabled"})
    if "autoMemoryEnabled" in flags:
        status = "enabled" if flags["autoMemoryEnabled"] else "disabled"
    else:
        status = "default"
    toggle = {
        "agent": "claude",
        "installed": claude_dir.is_dir(),
        "memory_status": status,
        "config_path": str(settings_path),
        "config_key": "autoMemoryEnabled",
        "disable_hint": 'Set "autoMemoryEnabled": false in ~/.claude/settings.json',
        "inventory_notes": f"{len(entries)} markdown memory file(s) under ~/.claude/projects/*/memory",
    }
    return entries, toggle


def _scan_codex(home: Path) -> tuple[list[dict], dict]:
    codex_dir = home / ".codex"
    entries: list[dict] = []
    mem_db = codex_dir / "memories_1.sqlite"
    con = _open_sqlite_ro(mem_db)
    if con is not None:
        try:
            tbls = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "stage1_outputs" in tbls:
                cols = {r[1] for r in con.execute("PRAGMA table_info(stage1_outputs)").fetchall()}
                select_cols = [c for c in ("thread_id", "raw_memory", "rollout_summary", "rollout_slug", "generated_at") if c in cols]
                if "thread_id" in select_cols:
                    order_col = "generated_at DESC" if "generated_at" in select_cols else "thread_id"
                    rows = con.execute(
                        f"SELECT {', '.join(select_cols)} FROM stage1_outputs ORDER BY {order_col} LIMIT {MAX_SQLITE_ROWS}"
                    ).fetchall()
                    for row in rows:
                        rmap = dict(zip(select_cols, row))
                        tid = str(rmap.get("thread_id") or "")
                        slug = str(rmap.get("rollout_slug") or tid)
                        raw_mem = str(rmap.get("raw_memory") or "")
                        summary = str(rmap.get("rollout_summary") or "")
                        body = "\n\n".join(p for p in (raw_mem, summary) if p.strip())
                        gen = rmap.get("generated_at")
                        upd = ""
                        if isinstance(gen, (int, float)) and gen > 0:
                            try:
                                ts = gen / 1000.0 if gen > 1e12 else float(gen)
                                upd = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            except (OSError, OverflowError, ValueError):
                                upd = ""
                        entries.append(_make_entry(
                            agent="codex",
                            unique_key=f"stage1:{tid}",
                            title=slug,
                            scope="global",
                            project_path="",
                            project_exists=False,
                            storage_kind="sqlite",
                            source_path=str(mem_db),
                            body=body,
                            updated_at=upd,
                            purgeable=False,
                        ))
        except sqlite3.Error:
            pass
        finally:
            con.close()

    cfg_path = codex_dir / "config.toml"
    flags = _parse_toml_bool_keys(cfg_path, {"features": {"memories"}, "": {"memories"}})
    state_notes: list[str] = []
    state_db = codex_dir / "state_5.sqlite"
    scon = _open_sqlite_ro(state_db)
    if scon is not None:
        try:
            tbls = {r[0] for r in scon.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "threads" in tbls:
                tcols = {r[1] for r in scon.execute("PRAGMA table_info(threads)").fetchall()}
                if "memory_mode" in tcols:
                    mm = scon.execute("SELECT memory_mode, count(*) FROM threads GROUP BY memory_mode").fetchall()
                    if mm:
                        parts = ", ".join(f"{k}={v}" for k, v in mm)
                        state_notes.append(f"threads.memory_mode: {parts}")
        except sqlite3.Error:
            pass
        finally:
            scon.close()

    if "features.memories" in flags:
        status = "enabled" if flags["features.memories"] else "disabled"
    elif "memories" in flags:
        status = "enabled" if flags["memories"] else "disabled"
    else:
        status = "default"
    notes = f"{len(entries)} stage1_outputs row(s) in memories_1.sqlite"
    if state_notes:
        notes += " | " + " | ".join(state_notes)
    toggle = {
        "agent": "codex",
        "installed": codex_dir.is_dir(),
        "memory_status": status,
        "config_path": str(cfg_path),
        "config_key": "[features] memories",
        "disable_hint": "Set memories = false under [features] in ~/.codex/config.toml",
        "inventory_notes": notes,
    }
    return entries, toggle


def _scan_grok_md_dir(md_dir: Path, scope: str, project_path: str, project_exists: bool, entries: list[dict]) -> None:
    if not md_dir.is_dir() or md_dir.is_symlink():
        return
    for candidate in (
        md_dir / "MEMORY.md",
    ):
        if candidate.is_file() and not candidate.is_symlink():
            raw = _read_regular_file_bytes(candidate)
            if raw is not None:
                text = raw.decode("utf-8", errors="replace")
                entries.append(_make_entry(
                    agent="grok",
                    unique_key=str(candidate),
                    title=_extract_title_from_md(text, candidate.stem),
                    scope=scope,
                    project_path=project_path,
                    project_exists=project_exists,
                    storage_kind="markdown",
                    source_path=str(candidate),
                    body=text,
                    updated_at=_mtime_iso(candidate),
                    purgeable=True,
                    raw_bytes=len(raw),
                ))
    for sub in (md_dir / "topics", md_dir / "observations" / "_inbox"):
        if not sub.is_dir() or sub.is_symlink():
            continue
        for md in sorted(sub.iterdir()):
            if not md.name.endswith(".md") or md.is_symlink():
                continue
            raw = _read_regular_file_bytes(md)
            if raw is None:
                continue
            text = raw.decode("utf-8", errors="replace")
            entries.append(_make_entry(
                agent="grok",
                unique_key=str(md),
                title=_extract_title_from_md(text, md.stem),
                scope=scope,
                project_path=project_path,
                project_exists=project_exists,
                storage_kind="markdown",
                source_path=str(md),
                body=text,
                updated_at=_mtime_iso(md),
                purgeable=True,
                raw_bytes=len(raw),
            ))


def _scan_grok(home: Path) -> tuple[list[dict], dict]:
    grok_dir = home / ".grok"
    entries: list[dict] = []
    # Intentionally ignore ~/.grok/memtrace/ (runtime process trace, not cross-session memory).
    mem_v2 = grok_dir / "memory-v2"
    if mem_v2.is_dir() and not mem_v2.is_symlink():
        _scan_grok_md_dir(mem_v2 / "global", "global", "", False, entries)
        ws_dir = mem_v2 / "workspaces"
        if ws_dir.is_dir() and not ws_dir.is_symlink():
            for ws in sorted(ws_dir.iterdir()):
                if not ws.is_dir() or ws.is_symlink():
                    continue
                _scan_grok_md_dir(ws, "workspace", ws.name, False, entries)

    mem_v1 = grok_dir / "memory"
    if mem_v1.is_dir() and not mem_v1.is_symlink():
        for md in sorted(mem_v1.iterdir()):
            if not md.name.endswith(".md") or md.is_symlink():
                continue
            raw = _read_regular_file_bytes(md)
            if raw is None:
                continue
            text = raw.decode("utf-8", errors="replace")
            entries.append(_make_entry(
                agent="grok",
                unique_key=str(md),
                title=_extract_title_from_md(text, md.stem),
                scope="legacy",
                project_path="",
                project_exists=False,
                storage_kind="markdown",
                source_path=str(md),
                body=text,
                updated_at=_mtime_iso(md),
                purgeable=True,
                raw_bytes=len(raw),
            ))

    cfg_path = grok_dir / "config.toml"
    flags = _parse_toml_bool_keys(cfg_path, {"memory": {"enabled"}, "memory_v2": {"enabled"}})
    if "memory_v2.enabled" in flags:
        status = "enabled" if flags["memory_v2.enabled"] else "disabled"
    elif "memory.enabled" in flags:
        status = "enabled" if flags["memory.enabled"] else "disabled"
    else:
        status = "default"
    toggle = {
        "agent": "grok",
        "installed": grok_dir.is_dir(),
        "memory_status": status,
        "config_path": str(cfg_path),
        "config_key": "[memory_v2] enabled",
        "disable_hint": "Set enabled = false under [memory_v2] in ~/.grok/config.toml or GROK_MEMORY=0",
        "inventory_notes": f"{len(entries)} markdown file(s) in ~/.grok/memory-v2 and ~/.grok/memory (memtrace excluded)",
    }
    return entries, toggle


def _scan_antigravity(home: Path) -> tuple[list[dict], dict]:
    agy_dir = home / ".gemini" / "antigravity-cli"
    entries: list[dict] = []
    cs_db = agy_dir / "conversation_summaries.db"
    con = _open_sqlite_ro(cs_db)
    if con is not None:
        try:
            tbls = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "conversation_summaries" in tbls:
                cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                want = [c for c in ("conversation_id", "title", "preview", "workspace_uris", "last_modified_time") if c in cols]
                if "conversation_id" in want:
                    order = "last_modified_time DESC" if "last_modified_time" in want else "conversation_id"
                    rows = con.execute(
                        f"SELECT {', '.join(want)} FROM conversation_summaries ORDER BY {order} LIMIT {MAX_SQLITE_ROWS}"
                    ).fetchall()
                    for row in rows:
                        rmap = dict(zip(want, row))
                        cid = str(rmap.get("conversation_id") or "")
                        title = str(rmap.get("title") or cid)
                        preview = str(rmap.get("preview") or "")
                        ws_raw = str(rmap.get("workspace_uris") or "")
                        proj_path = ""
                        proj_exists = False
                        if ws_raw:
                            try:
                                ws_list = json.loads(ws_raw)
                                if isinstance(ws_list, list) and ws_list:
                                    first = str(ws_list[0])
                                    if first.startswith("file://"):
                                        first = first[7:]
                                    proj_path = first
                                    proj_exists = os.path.exists(first)
                            except (ValueError, TypeError):
                                pass
                        entries.append(_make_entry(
                            agent="antigravity",
                            unique_key=f"conv:{cid}",
                            title=title,
                            scope="workspace" if proj_exists else ("orphaned" if proj_path else "global"),
                            project_path=proj_path,
                            project_exists=proj_exists,
                            storage_kind="sqlite",
                            source_path=str(cs_db),
                            body=preview,
                            updated_at=str(rmap.get("last_modified_time") or ""),
                            purgeable=False,
                        ))
        except sqlite3.Error:
            pass
        finally:
            con.close()

    inv_parts: list[str] = []
    for sub in ("brain", "conversations", "annotations", "implicit"):
        fcnt, fbytes = _shallow_dir_stats(agy_dir / sub)
        if fcnt > 0:
            inv_parts.append(f"{sub}: {fcnt} files ({fbytes:,} B)")
    settings_path = agy_dir / "settings.json"
    flags = _read_json_bool_keys(settings_path, {"memoryEnabled"})
    status = ("enabled" if flags["memoryEnabled"] else "disabled") if "memoryEnabled" in flags else "default"
    toggle = {
        "agent": "antigravity",
        "installed": agy_dir.is_dir(),
        "memory_status": status,
        "config_path": str(settings_path),
        "config_key": "conversation_summaries.db",
        "disable_hint": "Conversation summaries and brain/ artifacts are managed internally by the CLI.",
        "inventory_notes": f"{len(entries)} summary row(s)" + (("; " + "; ".join(inv_parts)) if inv_parts else ""),
    }
    return entries, toggle


def _scan_opencode(home: Path, *, use_env_xdg: bool = True) -> tuple[list[dict], dict]:
    env_xdg = os.environ.get("XDG_DATA_HOME", "").strip() if use_env_xdg else ""
    data_home = _abs_no_deref(env_xdg) if env_xdg else (home / ".local" / "share")
    oc_db = data_home / "opencode" / "opencode.db"
    entries: list[dict] = []
    con = _open_sqlite_ro(oc_db)
    if con is not None:
        try:
            tbls = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "instruction_entry" in tbls:
                cols = {r[1] for r in con.execute("PRAGMA table_info(instruction_entry)").fetchall()}
                if {"session_id", "key", "value"}.issubset(cols):
                    where = "WHERE removed = 0" if "removed" in cols else ""
                    rows = con.execute(
                        f"SELECT session_id, key, value FROM instruction_entry {where} LIMIT {MAX_SQLITE_ROWS}"
                    ).fetchall()
                    for sid, key, val in rows:
                        entries.append(_make_entry(
                            agent="opencode",
                            unique_key=f"instr:{sid}:{key}",
                            title=str(key or sid),
                            scope="global",
                            project_path="",
                            project_exists=False,
                            storage_kind="sqlite",
                            source_path=str(oc_db),
                            body=str(val or ""),
                            updated_at="",
                            purgeable=False,
                        ))
        except sqlite3.Error:
            pass
        finally:
            con.close()
    cfg_path = home / ".config" / "opencode" / "opencode.json"
    toggle = {
        "agent": "opencode",
        "installed": oc_db.parent.is_dir() or cfg_path.parent.is_dir(),
        "memory_status": "default",
        "config_path": str(cfg_path),
        "config_key": "instruction_entry",
        "disable_hint": "Instruction entries live inside opencode.db (read-only view).",
        "inventory_notes": f"{len(entries)} active instruction_entry row(s) in opencode.db",
    }
    return entries, toggle


def _scan_simple_md_agent(home: Path, agent: str, rel_dir: Path) -> tuple[list[dict], dict]:
    mem_dir = home / rel_dir
    entries: list[dict] = []
    if mem_dir.is_dir() and not mem_dir.is_symlink():
        for md in sorted(mem_dir.iterdir()):
            if not md.name.endswith(".md") or md.is_symlink():
                continue
            raw = _read_regular_file_bytes(md)
            if raw is None:
                continue
            text = raw.decode("utf-8", errors="replace")
            entries.append(_make_entry(
                agent=agent,
                unique_key=str(md),
                title=_extract_title_from_md(text, md.stem),
                scope="global",
                project_path="",
                project_exists=False,
                storage_kind="markdown",
                source_path=str(md),
                body=text,
                updated_at=_mtime_iso(md),
                purgeable=True,
                raw_bytes=len(raw),
            ))
    toggle = {
        "agent": agent,
        "installed": mem_dir.parent.is_dir(),
        "memory_status": "default",
        "config_path": str(mem_dir),
        "config_key": str(rel_dir),
        "disable_hint": f"Markdown notes under ~/{rel_dir} can be purged reversibly.",
        "inventory_notes": f"{len(entries)} markdown file(s) under ~/{rel_dir}",
    }
    return entries, toggle


def scan_agent_memories(
    *,
    home_dir: Path | None = None,
    data_root: Path | None = None,
) -> dict:
    """Scan installed agent memory stores read-only and compute project groupings, toggles, and lint."""
    home, droot, _ = _resolve_env_paths(home_dir=home_dir, data_root=data_root)
    all_entries: list[dict] = []
    toggles: list[dict] = []

    for scanner in (
        _scan_claude,
        _scan_codex,
        _scan_grok,
        _scan_antigravity,
    ):
        ents, tog = scanner(home)
        all_entries.extend(ents)
        toggles.append(tog)

    oc_ents, oc_tog = _scan_opencode(home, use_env_xdg=(home_dir is None))
    all_entries.extend(oc_ents)
    toggles.append(oc_tog)

    for agent, rel_dir in (
        ("hermes", Path(".hermes/memories")),
        ("copilot", Path(".copilot/memories")),
        ("cursor", Path(".cursor/memories")),
    ):
        ents, tog = _scan_simple_md_agent(home, agent, rel_dir)
        all_entries.extend(ents)
        toggles.append(tog)

    all_entries.sort(key=lambda e: (e["agent"], e["scope"], e["project_path"], e["title"], e["id"]))

    by_agent: dict[str, dict] = {}
    by_project_map: dict[str, dict] = {}
    for e in all_entries:
        ag = by_agent.setdefault(e["agent"], {
            "agent": e["agent"],
            "entry_count": 0,
            "markdown_count": 0,
            "sqlite_count": 0,
            "bytes": 0,
            "est_tokens": 0,
            "lint_high": 0,
        })
        ag["entry_count"] += 1
        if e["storage_kind"] == "markdown":
            ag["markdown_count"] += 1
        else:
            ag["sqlite_count"] += 1
        ag["bytes"] += e["bytes"]
        ag["est_tokens"] += e["est_tokens"]
        if e["lint_max_severity"] == "high":
            ag["lint_high"] += 1

        proj = e["project_path"]
        if proj:
            pm = by_project_map.setdefault(proj, {
                "project_path": proj,
                "project_exists": bool(e["project_exists"]),
                "agents": set(),
                "entry_count": 0,
                "bytes": 0,
                "est_tokens": 0,
            })
            pm["agents"].add(e["agent"])
            pm["entry_count"] += 1
            pm["bytes"] += e["bytes"]
            pm["est_tokens"] += e["est_tokens"]
            if e["project_exists"]:
                pm["project_exists"] = True

    by_project = [
        {
            "project_path": pm["project_path"],
            "project_exists": pm["project_exists"],
            "agents": sorted(pm["agents"]),
            "entry_count": pm["entry_count"],
            "bytes": pm["bytes"],
            "est_tokens": pm["est_tokens"],
        }
        for pm in sorted(by_project_map.values(), key=lambda x: (x["project_exists"], x["project_path"]))
    ]

    total_bytes = sum(e["bytes"] for e in all_entries)
    summary = {
        "total_entries": len(all_entries),
        "markdown_entries": sum(1 for e in all_entries if e["storage_kind"] == "markdown"),
        "sqlite_entries": sum(1 for e in all_entries if e["storage_kind"] == "sqlite"),
        "orphan_entries": sum(1 for e in all_entries if e["scope"] == "orphaned"),
        "total_bytes": total_bytes,
        "total_tokens": _estimate_tokens(total_bytes),
        "lint_high_entries": sum(1 for e in all_entries if e["lint_max_severity"] == "high"),
        "lint_medium_entries": sum(1 for e in all_entries if e["lint_max_severity"] == "medium"),
        "lint_low_entries": sum(1 for e in all_entries if e["lint_max_severity"] == "low"),
    }

    return {
        "schema_version": MEMORY_SCHEMA_VERSION,
        "scanned_at": _now_utc_iso(),
        "home_dir": str(home),
        "data_root": str(droot),
        "summary": summary,
        "by_agent": sorted(by_agent.values(), key=lambda x: x["agent"]),
        "by_project": by_project,
        "toggles": toggles,
        "entries": all_entries,
    }


def _is_allowed_purge_path(path: Path, home: Path) -> bool:
    if not path.is_absolute() or path.suffix.lower() != ALLOWED_PURGE_SUFFIX:
        return False
    allowed_roots = [
        home / ".grok" / "memory-v2",
        home / ".grok" / "memory",
        home / ".hermes" / "memories",
        home / ".copilot" / "memories",
        home / ".cursor" / "memories",
    ]
    for root in allowed_roots:
        if path.is_relative_to(root):
            return True
    claude_projects = home / ".claude" / "projects"
    if path.is_relative_to(claude_projects):
        rel = path.relative_to(claude_projects).parts
        if len(rel) == 3 and rel[1] == "memory" and rel[2].endswith(".md"):
            return True
    return False


def plan_memory_purge(
    paths: list[str | Path],
    *,
    home_dir: Path | None = None,
    data_root: Path | None = None,
) -> dict:
    """Validate Markdown memory paths and compute a reversible purge plan with SHA-256 digest."""
    home, droot, _ = _resolve_env_paths(home_dir=home_dir, data_root=data_root)
    if not paths:
        raise ValueError("no memory paths provided for purge")

    items: list[dict] = []
    seen: set[str] = set()
    total_bytes = 0
    for raw_p in paths:
        p = _abs_no_deref(raw_p)
        pstr = str(p)
        if pstr in seen:
            continue
        seen.add(pstr)
        if not os.path.isabs(str(raw_p)):
            raise ValueError(f"refusing relative memory purge path: {raw_p}")
        if not _is_allowed_purge_path(p, home):
            raise ValueError(f"refusing purge path outside allowed Markdown memory roots: {p}")
        try:
            st = os.lstat(p)
        except OSError as exc:
            raise FileNotFoundError(f"memory file not found: {p}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing symlink or non-regular memory file: {p}")
        raw = _read_regular_file_bytes(p)
        if raw is None:
            raise ValueError(f"unreadable or oversized memory file: {p}")
        digest = _sha256_bytes(raw)
        items.append({
            "entry_path": pstr,
            "bytes": len(raw),
            "sha256": digest,
        })
        total_bytes += len(raw)

    items.sort(key=lambda x: x["entry_path"])
    canonical = json.dumps(items, sort_keys=True, separators=(",", ":")).encode("utf-8")
    plan_sha256 = _sha256_bytes(canonical)
    return {
        "apply": False,
        "data_root": str(droot),
        "items": items,
        "total_bytes": total_bytes,
        "total_tokens": _estimate_tokens(total_bytes),
        "plan_sha256": plan_sha256,
    }


def _rollback_purged_records(records: list[dict], batch_dir: Path) -> bool:
    ok = True
    for rec in reversed(records):
        dest = Path(rec["entry_path"])
        bpath = batch_dir / rec["backup_rel"]
        try:
            if bpath.exists() and not (dest.exists() or dest.is_symlink()):
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(bpath), str(dest))
        except OSError:
            ok = False
    return ok


def apply_memory_purge(
    paths: list[str | Path],
    *,
    apply: bool = False,
    expected_plan_sha256: str | None = None,
    home_dir: Path | None = None,
    data_root: Path | None = None,
) -> dict:
    """Reversibly move Markdown memory files to <data_root>/purged-memories/<stamp>/ with manifest."""
    home, droot, _ = _resolve_env_paths(home_dir=home_dir, data_root=data_root)
    plan = plan_memory_purge(paths, home_dir=home, data_root=droot)
    if not apply:
        return plan

    if expected_plan_sha256 is not None:
        exp_sha = expected_plan_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp_sha):
            raise ValueError(f"invalid expected_plan_sha256: {expected_plan_sha256!r}")
        if plan["plan_sha256"] != exp_sha:
            raise ValueError("memory purge plan changed since preview; re-run preview before applying")

    purged_root = droot / "purged-memories"
    with engine._open_safe_dir_fd(droot, label="data root", create=True, mode=0o700):
        pass
    with engine._open_safe_dir_fd(purged_root, label="purged memories directory", create=True, mode=0o700):
        pass

    batch_dir = purged_root / _now_stamp()
    suffix = 1
    while batch_dir.exists():
        batch_dir = purged_root / f"{_now_stamp()}-{suffix}"
        suffix += 1
    batch_dir.mkdir(mode=0o700)
    manifest_path = batch_dir / "manifest.json"

    records: list[dict] = []
    for idx, item in enumerate(plan["items"]):
        src = Path(item["entry_path"])
        bname = f"{idx:03d}-{_slug_part(src.stem)}.md"
        records.append({
            **item,
            "backup_rel": bname,
        })

    _atomic_write_text(
        manifest_path,
        json.dumps(
            {
                "schema_version": MEMORY_SCHEMA_VERSION,
                "created_at": _now_utc_iso(),
                "status": "in-progress",
                "records": records,
            },
            indent=2,
        ) + "\n",
        mode=0o600,
    )

    completed: list[dict] = []
    try:
        for rec in records:
            src = Path(rec["entry_path"])
            bpath = batch_dir / rec["backup_rel"]
            shutil.move(str(src), str(bpath))
            completed.append(rec)
        _atomic_write_text(
            manifest_path,
            json.dumps(
                {
                    "schema_version": MEMORY_SCHEMA_VERSION,
                    "created_at": _now_utc_iso(),
                    "status": "committed",
                    "records": completed,
                },
                indent=2,
            ) + "\n",
            mode=0o600,
        )
    except BaseException:
        rb_ok = _rollback_purged_records(records, batch_dir)
        has_backups = any(p.name != "manifest.json" for p in batch_dir.iterdir()) if batch_dir.exists() else False
        if rb_ok and not has_backups:
            shutil.rmtree(batch_dir, ignore_errors=True)
        raise

    return {
        **plan,
        "apply": True,
        "batch_dir": str(batch_dir),
        "manifest_path": str(manifest_path),
        "purged_count": len(completed),
    }


def restore_memory_purge(
    manifest_path: str | Path,
    *,
    force: bool = False,
) -> dict:
    """Restore purged Markdown memory files recorded in a purge manifest.json."""
    mpath = _abs_no_deref(manifest_path)
    raw = _read_regular_file_bytes(mpath, max_bytes=MAX_MANIFEST_BYTES)
    if raw is None:
        raise FileNotFoundError(f"purge manifest not found or unreadable: {mpath}")
    manifest = json.loads(raw.decode("utf-8"))
    if manifest.get("status") not in (None, "committed", "in-progress"):
        raise ValueError(f"unsupported purge manifest status: {manifest.get('status')!r}")
    records = manifest.get("records")
    if not isinstance(records, list):
        raise ValueError(f"invalid purge manifest records: {mpath}")

    batch_dir = mpath.parent
    validated: list[tuple[dict, Path, Path]] = []
    seen_dests: set[str] = set()
    seen_rels: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            raise ValueError("purge manifest record must be an object")
        dest_str = str(rec.get("entry_path") or "")
        rel = str(rec.get("backup_rel") or "")
        _validate_no_nul(dest_str, "entry_path")
        if not os.path.isabs(dest_str):
            raise ValueError(f"refusing relative entry_path in purge manifest: {dest_str!r}")
        if not rel or "/" in rel or "\\" in rel or rel in {".", ".."}:
            raise ValueError(f"invalid backup_rel in purge manifest: {rel!r}")
        if dest_str in seen_dests or rel in seen_rels:
            raise ValueError(f"duplicate entry in purge manifest: {dest_str!r}")
        seen_dests.add(dest_str)
        seen_rels.add(rel)
        dest = Path(dest_str)
        bpath = batch_dir / rel
        if bpath.is_symlink() or not bpath.is_file():
            raise FileNotFoundError(f"backup file missing or symlinked: {bpath}")
        if (dest.exists() or dest.is_symlink()) and not force:
            raise FileExistsError(f"destination already exists (pass force=True to overwrite): {dest}")
        validated.append((rec, dest, bpath))

    restored: list[str] = []
    moved_ops: list[tuple[Path, Path, Path | None]] = []
    force_stage: Path | None = None
    try:
        for idx, (_rec, dest, bpath) in enumerate(validated):
            dest.parent.mkdir(parents=True, exist_ok=True)
            prev_bk: Path | None = None
            if (dest.exists() or dest.is_symlink()) and force:
                if force_stage is None:
                    force_stage = Path(tempfile.mkdtemp(dir=batch_dir, prefix=".restore-stage-"))
                prev_bk = force_stage / f"prev-{idx:03d}"
                shutil.move(str(dest), str(prev_bk))
            shutil.move(str(bpath), str(dest))
            moved_ops.append((dest, bpath, prev_bk))
            restored.append(str(dest))
    except BaseException:
        for dest, bpath, prev_bk in reversed(moved_ops):
            try:
                if dest.exists() and not bpath.exists():
                    shutil.move(str(dest), str(bpath))
                if prev_bk is not None and (prev_bk.exists() or prev_bk.is_symlink()) and not (dest.exists() or dest.is_symlink()):
                    shutil.move(str(prev_bk), str(dest))
            except OSError:
                pass
        if force_stage is not None and not any(force_stage.iterdir()):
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


def _find_entry_by_id(entry_id: str, home: Path, droot: Path) -> dict:
    report = scan_agent_memories(home_dir=home, data_root=droot)
    for e in report["entries"]:
        if e["id"] == entry_id:
            return e
    raise ValueError(f"memory entry not found: {entry_id!r}")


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


def promote_memory_to_local(
    entry_id: str,
    pack_id: str,
    *,
    kind: str = "logbook",
    title: str | None = None,
    tags: str | None = None,
    allow_sensitive: bool = False,
    apply: bool = False,
    home_dir: Path | None = None,
    data_root: Path | None = None,
    registry_path: Path | None = None,
) -> dict:
    """Promote an audited agent memory entry into a registered pack's writable local.db."""
    home, droot, reg = _resolve_env_paths(home_dir=home_dir, data_root=data_root, registry_path=registry_path)
    if kind not in VALID_LOCAL_KINDS:
        raise ValueError(f"invalid local entry kind {kind!r}; expected one of {VALID_LOCAL_KINDS}")
    if not build_upstream.PACK_ID_RE.fullmatch(pack_id):
        raise ValueError(f"invalid pack_id {pack_id!r}")

    entry = _find_entry_by_id(entry_id, home, droot)
    if entry["lint_max_severity"] == "high" and not allow_sensitive:
        high_rules = sorted({f["rule"] for f in entry["lint_findings"] if f["severity"] == "high"})
        raise ValueError(
            f"blocked promotion of {entry_id!r} due to high-severity lint findings ({', '.join(high_rules)}); "
            "pass allow_sensitive=True to override"
        )

    reg_con = _open_sqlite_ro(reg)
    if reg_con is None:
        raise ValueError(f"registry database not found or unreadable: {reg}")
    try:
        row = reg_con.execute(
            "SELECT id, upstream_db, local_db FROM packs WHERE id = ? LIMIT 1",
            (pack_id,),
        ).fetchone()
    finally:
        reg_con.close()
    if row is None:
        raise ValueError(f"target pack {pack_id!r} is not registered in {reg}")
    up_raw, loc_raw = str(row[1] or "").strip(), str(row[2] or "").strip()
    if not up_raw or not os.path.isabs(up_raw) or not loc_raw or not os.path.isabs(loc_raw):
        raise ValueError(f"target pack {pack_id!r} has missing or relative database paths in {reg}")

    up_db = _abs_no_deref(up_raw)
    loc_db = _abs_no_deref(loc_raw)
    local_dir = loc_db.parent
    local_id = f"memory-{entry['id']}"
    now_iso = _now_utc_iso()
    eff_title = (title or entry["title"]).strip()[:160] or local_id
    eff_tags = tags.strip() if isinstance(tags, str) and tags.strip() else f"memory {entry['agent']}"
    record = {
        "id": local_id,
        "kind": kind,
        "title": eff_title,
        "summary": f"Promoted from {entry['agent']} memory ({entry['scope']})",
        "body": entry["body"],
        "tags": eff_tags,
        "supersedes": "",
        "source_slug": f"memory:{entry['agent']}:{entry['id']}",
        "relation": "note",
        "created_at": now_iso,
        "updated_at": now_iso,
        "active": True,
    }

    payload = {
        "apply": bool(apply),
        "entry_id": entry["id"],
        "pack_id": pack_id,
        "local_id": local_id,
        "kind": kind,
        "title": eff_title,
        "local_db": str(loc_db),
        "lint_max_severity": entry["lint_max_severity"],
    }
    if not apply:
        return payload

    with engine._open_safe_dir_fd(local_dir, label="local directory", create=True, mode=0o700):
        pass
    with _scoped_engine_env(up_db, local_dir, reg):
        db_path = engine.upsert_local_records([record], meta={"pack_id": pack_id}, ldir=local_dir)
    payload["local_db"] = str(db_path)
    return payload


def export_memory_markdown(
    entry_ids: list[str],
    *,
    redact_high: bool = True,
    home_dir: Path | None = None,
    data_root: Path | None = None,
) -> dict:
    """Export selected agent memory entries as portable Markdown with optional high-severity redaction."""
    home, droot, _ = _resolve_env_paths(home_dir=home_dir, data_root=data_root)
    if not entry_ids:
        raise ValueError("no entry IDs provided for export")
    report = scan_agent_memories(home_dir=home, data_root=droot)
    by_id = {e["id"]: e for e in report["entries"]}
    sections: list[str] = []
    exported_ids: list[str] = []
    redacted_count = 0
    for eid in entry_ids:
        if eid not in by_id:
            raise ValueError(f"memory entry not found: {eid!r}")
        e = by_id[eid]
        body = e["body"]
        if redact_high and e["lint_max_severity"] == "high":
            body = redact_high_severity_text(body)
            redacted_count += 1
        meta_lines = [
            f"## {e['title']}",
            "",
            f"- Agent: {e['agent']}",
            f"- Scope: {e['scope']}",
            f"- Source: {e['storage_kind']}",
        ]
        if e["project_path"]:
            meta_lines.append(f"- Project: {e['project_path']} ({'exists' if e['project_exists'] else 'orphaned'})")
        if e["updated_at"]:
            meta_lines.append(f"- Updated: {e['updated_at']}")
        meta_lines.extend(["", body.rstrip(), ""])
        sections.append("\n".join(meta_lines))
        exported_ids.append(eid)

    return {
        "entry_ids": exported_ids,
        "redact_high": bool(redact_high),
        "redacted_entries": redacted_count,
        "markdown": "\n---\n\n".join(sections),
    }


def _format_memory_summary(report: dict) -> str:
    s = report["summary"]
    lines = [
        f"Opinionated AI Agent Memory Audit ({report['scanned_at']})",
        f"Total entries: {s['total_entries']} (markdown={s['markdown_entries']}, sqlite={s['sqlite_entries']}, orphans={s['orphan_entries']})",
        f"Total size:    {s['total_bytes']:,} B (~{s['total_tokens']:,} tok)",
        f"Lint findings: high={s['lint_high_entries']}, medium={s['lint_medium_entries']}, low={s['lint_low_entries']}",
        "",
        "By agent:",
    ]
    for a in report["by_agent"]:
        lines.append(
            f"  {a['agent']:14s} entries={a['entry_count']:3d} md={a['markdown_count']:3d} "
            f"sqlite={a['sqlite_count']:3d} bytes={a['bytes']:,} high={a['lint_high']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="skillpack-memory-audit",
        description="Audit, read, lint, reversibly purge, promote, and export agent memory stores.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _add_env(p: argparse.ArgumentParser) -> None:
        p.add_argument("--home", type=Path, default=None, help="Override home directory.")
        p.add_argument("--data-root", type=Path, default=None, help="Override Opinionated AI data root.")
        p.add_argument("--registry", type=Path, default=None, help="Override registry.db path.")
        p.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_aud = sub.add_parser("audit", help="Scan agent memory stores read-only.")
    _add_env(p_aud)

    p_rd = sub.add_parser("read", help="Read a single memory entry by ID.")
    p_rd.add_argument("entry_id")
    _add_env(p_rd)

    p_pg = sub.add_parser("purge", help="Reversibly purge Markdown memory files (dry-run by default).")
    p_pg.add_argument("paths", nargs="+", type=Path)
    p_pg.add_argument("--apply", action="store_true")
    p_pg.add_argument("--expected-plan-sha256", default=None)
    _add_env(p_pg)

    p_rs = sub.add_parser("restore", help="Restore purged Markdown memory files from manifest.json.")
    p_rs.add_argument("manifest", type=Path)
    p_rs.add_argument("--force", action="store_true")
    p_rs.add_argument("--json", action="store_true")

    p_pr = sub.add_parser("promote", help="Promote a memory entry into a registered pack's local.db.")
    p_pr.add_argument("entry_id")
    p_pr.add_argument("--pack", required=True)
    p_pr.add_argument("--kind", choices=VALID_LOCAL_KINDS, default="logbook")
    p_pr.add_argument("--title", default=None)
    p_pr.add_argument("--tags", default=None)
    p_pr.add_argument("--allow-sensitive", action="store_true")
    p_pr.add_argument("--apply", action="store_true")
    _add_env(p_pr)

    p_ex = sub.add_parser("export", help="Export memory entries as portable Markdown.")
    p_ex.add_argument("entry_ids", nargs="+")
    p_ex.add_argument("--no-redact", action="store_true")
    _add_env(p_ex)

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
            out = scan_agent_memories(home_dir=args.home, data_root=args.data_root)
            print(json.dumps(out, indent=2) if args.json else _format_memory_summary(out))
            return 0
        if args.cmd == "read":
            home, droot, _ = _resolve_env_paths(home_dir=args.home, data_root=args.data_root)
            out = _find_entry_by_id(args.entry_id, home, droot)
            print(json.dumps(out, indent=2) if args.json else f"# {out['title']}\n\n{out['body']}")
            return 0
        if args.cmd == "purge":
            out = apply_memory_purge(
                args.paths,
                apply=args.apply,
                expected_plan_sha256=args.expected_plan_sha256,
                home_dir=args.home,
                data_root=args.data_root,
            )
            verb = "Purged" if args.apply else "Dry-run purge"
            print(json.dumps(out, indent=2) if args.json else f"{verb} {len(out['items'])} file(s) ({out['total_bytes']} B)")
            return 0
        if args.cmd == "restore":
            out = restore_memory_purge(args.manifest, force=args.force)
            print(json.dumps(out, indent=2) if args.json else f"Restored {out['restored_count']} file(s)")
            return 0
        if args.cmd == "promote":
            out = promote_memory_to_local(
                args.entry_id,
                args.pack,
                kind=args.kind,
                title=args.title,
                tags=args.tags,
                allow_sensitive=args.allow_sensitive,
                apply=args.apply,
                home_dir=args.home,
                data_root=args.data_root,
                registry_path=args.registry,
            )
            verb = "Promoted" if args.apply else "Dry-run promote"
            print(json.dumps(out, indent=2) if args.json else f"{verb} {out['entry_id']} -> {out['pack_id']}:{out['local_id']}")
            return 0
        if args.cmd == "export":
            out = export_memory_markdown(
                args.entry_ids,
                redact_high=not args.no_redact,
                home_dir=args.home,
                data_root=args.data_root,
            )
            print(json.dumps(out, indent=2) if args.json else out["markdown"])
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
