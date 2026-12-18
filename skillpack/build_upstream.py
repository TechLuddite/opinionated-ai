#!/usr/bin/env python3
"""Build upstream.db for an opinionated-* dual-DB skill pack.

Reads:
  - corpus JSONL (problems.jsonl, matching schema/corpus-record.schema.json)
  - categories JSON (mapping category key -> label)
  - zero or more skill directories (<skill-name>/SKILL.md + companion *.md)
  - optional pack.json (matching schema/skill-pack.schema.json)

Writes:
  - derived upstream.db (gitignored, DELETE journal mode, VACUUMed, mode 0644)

Rebuilt atomically via a unique temporary file in the destination directory so
partial builds never corrupt an active database. Standard library only.
"""

import argparse
import base64
from bisect import bisect_right
import datetime
import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unicodedata
import zlib
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

VALID = {
    "severity": {"critical", "high", "medium", "low"},
    "frequency": {"very-common", "common", "occasional", "rare"},
    "audit_status": {"ok", "corrected", "unaudited", "gapfill-unaudited"},
    "audit_confidence": {"high", "medium", "low"},
}

CORPUS_RECORD_KEYS = {
    "slug",
    "title",
    "category",
    "symptom",
    "cause",
    "fix",
    "verify",
    "verification",
    "applies_to",
    "applicability",
    "severity",
    "frequency",
    "danger",
    "audit_status",
    "audit_confidence",
    "audit_note",
    "cause_reconciled",
    "checked_against",
    "sources",
}

ALLOWED_DISCOVER_PROBES = (
    "python_version",
    "python_executable",
    "git_version",
    "bash_version",
    "rustc_version",
    "cargo_version",
    "node_version",
    "os_uname",
)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,127}$")
ENV_PREFIX_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
STOCK_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UPSTREAM_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
GIT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
MULTILINE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)")
NONBLANK_RE = re.compile(r"[^\s\ufeff\u0085\u001c-\u001f]")


def _is_nonblank(val):
    return isinstance(val, str) and bool(NONBLANK_RE.search(val))
SOURCE_URL_RE = re.compile(
    r"^https?://(?:\[[0-9A-Fa-f]{0,4}:[0-9A-Fa-f:.]+\]|[^\s/\\\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff?#@:\[\]]+)"
    r"(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[0-5][0-9]{4}|[0-9]{1,4}))?"
    r"(?:/[^\s\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff?#]*)?"
    r"(?:\?[^\s\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff#]*)?"
    r"(?:#[^\s\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]*)?$"
)

ALLOWED_PACK_KEYS = {
    "pack_id",
    "product",
    "display_name",
    "product_version",
    "upstream_repo",
    "skill_name",
    "cli_name",
    "env_prefix",
    "local_dir_name",
    "default_skill",
    "description",
    "invariants",
    "dispatch",
    "skill_aliases",
    "topic_aliases",
    "asset_hints",
    "asset_companions",
    "retool_companion_links",
    "retool_rules",
    "assets",
    "routers",
    "replaces_skills",
    "stock_skills_env",
    "frontmatter_budget_bytes",
    "discover_probes",
}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE categories (
    key   TEXT PRIMARY KEY,
    label TEXT NOT NULL
);

CREATE TABLE problems (
    id               INTEGER PRIMARY KEY,
    slug             TEXT NOT NULL UNIQUE,
    title            TEXT,
    category         TEXT REFERENCES categories(key),
    symptom          TEXT NOT NULL,
    cause            TEXT,
    fix              TEXT NOT NULL,
    verify           TEXT,
    severity         TEXT CHECK (severity IN ('critical','high','medium','low')),
    frequency        TEXT CHECK (frequency IN ('very-common','common','occasional','rare')),
    danger           TEXT,
    audit_status     TEXT CHECK (audit_status IN ('ok','corrected','unaudited','gapfill-unaudited')),
    audit_confidence TEXT CHECK (audit_confidence IN ('high','medium','low')),
    audit_note       TEXT,
    cause_reconciled TEXT,
    checked_against  TEXT
);

CREATE INDEX idx_problems_category  ON problems(category);
CREATE INDEX idx_problems_severity  ON problems(severity);
CREATE INDEX idx_problems_frequency ON problems(frequency);

CREATE TABLE problem_tags (
    problem_id INTEGER NOT NULL REFERENCES problems(id) ON DELETE CASCADE,
    tag        TEXT NOT NULL,
    PRIMARY KEY (problem_id, tag)
);
CREATE INDEX idx_tags_tag ON problem_tags(tag);

CREATE TABLE problem_sources (
    problem_id INTEGER NOT NULL REFERENCES problems(id) ON DELETE CASCADE,
    url        TEXT NOT NULL,
    PRIMARY KEY (problem_id, url)
);
CREATE INDEX idx_sources_url ON problem_sources(url);

CREATE VIRTUAL TABLE problems_fts USING fts5(
    symptom,
    title,
    cause,
    fix,
    tags,
    problem_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
);

CREATE TABLE skills (
    name        TEXT PRIMARY KEY,
    description TEXT NOT NULL,
    files_json  TEXT NOT NULL
);

CREATE TABLE skill_docs (
    id         INTEGER PRIMARY KEY,
    skill_name TEXT NOT NULL REFERENCES skills(name) ON DELETE CASCADE,
    filename   TEXT NOT NULL,
    title      TEXT,
    body       TEXT NOT NULL,
    UNIQUE(skill_name, filename)
);

CREATE TABLE skill_sections (
    id         INTEGER PRIMARY KEY,
    section_id TEXT NOT NULL UNIQUE,
    skill_name TEXT NOT NULL REFERENCES skills(name) ON DELETE CASCADE,
    filename   TEXT NOT NULL,
    heading    TEXT NOT NULL,
    level      INTEGER NOT NULL,
    seq        INTEGER NOT NULL,
    body       TEXT NOT NULL
);
CREATE INDEX idx_skill_sections_skill ON skill_sections(skill_name, filename, seq);

CREATE VIRTUAL TABLE skill_sections_fts USING fts5(
    heading,
    skill_name,
    filename,
    body,
    section_id UNINDEXED,
    tokenize = "unicode61 remove_diacritics 2"
);

CREATE TABLE assets (
    name       TEXT PRIMARY KEY,
    skill_name TEXT NOT NULL REFERENCES skills(name) ON DELETE CASCADE,
    filename   TEXT NOT NULL,
    mode       INTEGER NOT NULL,
    sha256     TEXT NOT NULL,
    size       INTEGER NOT NULL,
    content    BLOB NOT NULL
);
"""


def derive_env_prefix(cli_name):
    raw = re.sub(r"[^A-Z0-9]+", "_", cli_name.upper()).strip("_")
    if not raw:
        return "OPSKILL"
    if raw[0].isdigit():
        return "_" + raw
    return raw


def derive_pack_id(pack_cfg):
    explicit = pack_cfg.get("pack_id")
    if explicit:
        return explicit
    for cand_raw in (pack_cfg.get("product"), pack_cfg.get("skill_name")):
        if isinstance(cand_raw, str) and cand_raw.strip():
            cand = re.sub(r"[^a-z0-9]+", "-", cand_raw.lower()).strip("-")[:128].strip("-")
            if cand and PACK_ID_RE.fullmatch(cand):
                return cand
    return "opinionated-pack"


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


def detect_git_commit(start_dir):
    if start_dir is None:
        return ""
    p = Path(start_dir)
    if p.is_file():
        p = p.parent
    while not p.exists() and p != p.parent:
        p = p.parent
    if not p.is_dir():
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", str(p), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=_sanitized_git_env(),
        )
        out = res.stdout.strip().lower()
        if res.returncode == 0 and GIT_COMMIT_RE.fullmatch(out):
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _is_safe_filename(name):
    return (
        isinstance(name, str)
        and bool(name)
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
        and name not in (".", "..")
    )


def _is_safe_asset_ref(ref):
    if not isinstance(ref, str) or ref.count("/") != 1:
        return False
    skill_part, file_part = ref.split("/", 1)
    return bool(SLUG_RE.fullmatch(skill_part) and _is_safe_filename(file_part))


def _is_safe_relative_dir(path_str):
    if not _is_nonblank(path_str) or "\x00" in path_str:
        return False
    if path_str.startswith(("/", "\\")) or "\\" in path_str:
        return False
    p = Path(path_str)
    if p.is_absolute():
        return False
    return ".." not in p.parts


def _is_json_integer(val):
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return True
    return isinstance(val, float) and math.isfinite(val) and val.is_integer()


def validate_pack(pack):
    """Validate pack dict against schema/skill-pack.schema.json plus builder cross-field checks."""
    if not isinstance(pack, dict):
        raise ValueError("pack must be a JSON object")

    unknown = sorted(set(pack) - ALLOWED_PACK_KEYS)
    if unknown:
        raise ValueError(f"unknown pack keys: {unknown}")

    for req in ("product", "display_name", "skill_name", "cli_name", "description"):
        val = pack.get(req)
        if not _is_nonblank(val):
            raise ValueError(f"pack.{req} must be a non-empty string")

    for slug_key in ("skill_name", "cli_name"):
        if not SLUG_RE.fullmatch(pack[slug_key]):
            raise ValueError(f"pack.{slug_key} must match ^[a-z0-9][a-z0-9-]*$")

    if "pack_id" in pack and (
        not isinstance(pack["pack_id"], str) or not PACK_ID_RE.fullmatch(pack["pack_id"])
    ):
        raise ValueError("pack.pack_id must match ^[a-z0-9][a-z0-9-]{0,127}$")

    if "upstream_repo" in pack:
        ur = pack["upstream_repo"]
        if not isinstance(ur, str) or (ur != "" and not UPSTREAM_REPO_RE.fullmatch(ur)):
            raise ValueError(
                "pack.upstream_repo must be empty or match ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$"
            )

    if "product_version" in pack and not isinstance(pack["product_version"], str):
        raise ValueError("pack.product_version must be a string")

    if "default_skill" in pack and not _is_nonblank(pack["default_skill"]):
        raise ValueError("pack.default_skill must be a non-empty string")

    if "env_prefix" in pack and (
        not isinstance(pack["env_prefix"], str) or not ENV_PREFIX_RE.fullmatch(pack["env_prefix"])
    ):
        raise ValueError("pack.env_prefix must match ^[A-Z_][A-Z0-9_]*$")

    if "local_dir_name" in pack and (
        not isinstance(pack["local_dir_name"], str) or not SLUG_RE.fullmatch(pack["local_dir_name"])
    ):
        raise ValueError("pack.local_dir_name must match ^[a-z0-9][a-z0-9-]*$")

    if "stock_skills_env" in pack and (
        not isinstance(pack["stock_skills_env"], str)
        or not STOCK_ENV_RE.fullmatch(pack["stock_skills_env"])
    ):
        raise ValueError("pack.stock_skills_env must match ^[A-Z][A-Z0-9_]*$")

    if "replaces_skills" in pack:
        replaces = pack["replaces_skills"]
        if not isinstance(replaces, list) or not all(
            isinstance(s, str) and SLUG_RE.fullmatch(s) for s in replaces
        ):
            raise ValueError("pack.replaces_skills must be a list of valid skill slugs")
        if replaces and not pack.get("stock_skills_env"):
            raise ValueError("pack.replaces_skills requires pack.stock_skills_env")

    invariants = pack.get("invariants")
    if not isinstance(invariants, list) or not all(_is_nonblank(x) for x in invariants):
        raise ValueError("pack.invariants must be a list of non-empty strings")

    dispatch = pack.get("dispatch")
    if not isinstance(dispatch, list) or not dispatch:
        raise ValueError("pack.dispatch must be a non-empty list")
    for idx, row in enumerate(dispatch):
        if not isinstance(row, dict):
            raise ValueError(f"pack.dispatch[{idx}] must be an object")
        extra = sorted(set(row) - {"task", "command"})
        if extra:
            raise ValueError(f"unknown keys in pack.dispatch[{idx}]: {extra}")
        if not _is_nonblank(row.get("task")):
            raise ValueError(f"pack.dispatch[{idx}].task must be a non-empty string")
        if "\n" in row["task"] or "\r" in row["task"]:
            raise ValueError(f"newline is not allowed in pack.dispatch[{idx}].task")
        if not _is_nonblank(row.get("command")):
            raise ValueError(f"pack.dispatch[{idx}].command must be a non-empty string")
        if "\n" in row["command"] or "\r" in row["command"]:
            raise ValueError(f"newline is not allowed in pack.dispatch[{idx}].command")

    seen_skill_aliases = {}
    if "skill_aliases" in pack:
        aliases = pack["skill_aliases"]
        if not isinstance(aliases, dict) or not all(
            isinstance(k, str) and k and _is_nonblank(v)
            for k, v in aliases.items()
        ):
            raise ValueError("pack.skill_aliases must map strings to non-empty strings")
        for k in aliases:
            lk = k.lower()
            if lk in seen_skill_aliases:
                raise ValueError(f"pack.skill_aliases contains case-insensitive duplicate: {k!r}")
            seen_skill_aliases[lk] = k

    if "topic_aliases" in pack:
        t_aliases = pack["topic_aliases"]
        if not isinstance(t_aliases, list) or not all(_is_nonblank(t) for t in t_aliases):
            raise ValueError("pack.topic_aliases must be a list of non-empty strings")
        seen_topic_aliases = {}
        for t in t_aliases:
            lt = t.lower()
            if lt in seen_topic_aliases:
                raise ValueError(f"pack.topic_aliases contains case-insensitive duplicate: {t!r}")
            if lt in seen_skill_aliases:
                raise ValueError(
                    f"pack.topic_aliases entry {t!r} collides with pack.skill_aliases entry {seen_skill_aliases[lt]!r}"
                )
            seen_topic_aliases[lt] = t

    if "asset_hints" in pack:
        hints = pack["asset_hints"]
        if not isinstance(hints, dict) or not all(
            isinstance(k, str) and k and isinstance(v, str) for k, v in hints.items()
        ):
            raise ValueError("pack.asset_hints must map strings to strings")

    if "asset_companions" in pack:
        comps = pack["asset_companions"]
        if not isinstance(comps, dict) or not all(
            _is_safe_asset_ref(k)
            and isinstance(v, list)
            and all(_is_safe_asset_ref(item) for item in v)
            for k, v in comps.items()
        ):
            raise ValueError("pack.asset_companions must map skill/file keys to lists of skill/file refs")

    if "retool_companion_links" in pack and not isinstance(pack["retool_companion_links"], bool):
        raise ValueError("pack.retool_companion_links must be a boolean")

    if "retool_rules" in pack:
        if not isinstance(pack["retool_rules"], list):
            raise ValueError("pack.retool_rules must be a list")
        for idx, rule in enumerate(pack["retool_rules"]):
            if not isinstance(rule, dict):
                raise ValueError(f"pack.retool_rules[{idx}] must be an object")
            extra = sorted(set(rule) - {"skill", "filename", "find", "replace", "regex"})
            if extra:
                raise ValueError(f"unknown keys in pack.retool_rules[{idx}]: {extra}")
            if not _is_nonblank(rule.get("skill")):
                raise ValueError(f"pack.retool_rules[{idx}].skill must be a non-empty string")
            if "filename" in rule and not _is_nonblank(rule["filename"]):
                raise ValueError(f"pack.retool_rules[{idx}].filename must be a non-empty string")
            if not isinstance(rule.get("find"), str) or not rule["find"]:
                raise ValueError(f"pack.retool_rules[{idx}].find must be a non-empty string")
            if not isinstance(rule.get("replace"), str):
                raise ValueError(f"pack.retool_rules[{idx}].replace must be a string")
            if "regex" in rule and not isinstance(rule["regex"], bool):
                raise ValueError(f"pack.retool_rules[{idx}].regex must be a boolean")

    if "assets" in pack:
        if not isinstance(pack["assets"], list):
            raise ValueError("pack.assets must be a list")
        for idx, asset in enumerate(pack["assets"]):
            if not isinstance(asset, dict):
                raise ValueError(f"pack.assets[{idx}] must be an object")
            extra = sorted(set(asset) - {"skill", "filename", "source_dir", "sha256"})
            if extra:
                raise ValueError(f"unknown keys in pack.assets[{idx}]: {extra}")
            if not isinstance(asset.get("skill"), str) or not SLUG_RE.fullmatch(asset["skill"]):
                raise ValueError(f"pack.assets[{idx}].skill must match ^[a-z0-9][a-z0-9-]*$")
            if not _is_safe_filename(asset.get("filename")):
                raise ValueError(f"pack.assets[{idx}].filename must be a safe relative filename")
            if "source_dir" in asset and not _is_safe_relative_dir(asset["source_dir"]):
                raise ValueError(f"pack.assets[{idx}].source_dir must be a safe relative directory path")
            if "sha256" in asset and (
                not isinstance(asset["sha256"], str) or not SHA256_RE.fullmatch(asset["sha256"])
            ):
                raise ValueError(f"pack.assets[{idx}].sha256 must be 64 lowercase hex chars")
            if asset["skill"] == "luddite-scout" and asset["filename"] == "scout" and "sha256" not in asset:
                raise ValueError(f"pack.assets[{idx}] for luddite-scout/scout requires sha256")

    if "asset_companions" in pack:
        declared_assets = {
            f"{asset['skill']}/{asset['filename']}" for asset in (pack.get("assets") or ())
        }
        for primary_ref, comp_refs in pack["asset_companions"].items():
            if primary_ref not in declared_assets:
                raise ValueError(f"pack.asset_companions references undeclared asset {primary_ref!r}")
            primary_fn = primary_ref.split("/", 1)[1]
            seen_refs = set()
            seen_fns = {primary_fn: primary_ref}
            for comp_ref in comp_refs:
                if comp_ref not in declared_assets:
                    raise ValueError(f"pack.asset_companions references undeclared asset {comp_ref!r}")
                if comp_ref == primary_ref:
                    raise ValueError(f"pack.asset_companions cannot list {comp_ref!r} as its own companion")
                if comp_ref in seen_refs:
                    raise ValueError(f"pack.asset_companions contains duplicate entry {comp_ref!r} for {primary_ref!r}")
                seen_refs.add(comp_ref)
                comp_fn = comp_ref.split("/", 1)[1]
                if comp_fn in seen_fns:
                    raise ValueError(
                        f"pack.asset_companions filename collision between {seen_fns[comp_fn]!r} and {comp_ref!r}"
                    )
                seen_fns[comp_fn] = comp_ref

    if "routers" in pack:
        if not isinstance(pack["routers"], list):
            raise ValueError("pack.routers must be a list")
        seen_routers = set()
        for idx, router in enumerate(pack["routers"]):
            if not isinstance(router, dict):
                raise ValueError(f"pack.routers[{idx}] must be an object")
            extra = sorted(set(router) - {"name", "title", "description", "skill", "steps"})
            if extra:
                raise ValueError(f"unknown keys in pack.routers[{idx}]: {extra}")
            for key in ("name", "title", "description", "skill"):
                if not _is_nonblank(router.get(key)):
                    raise ValueError(f"pack.routers[{idx}].{key} must be a non-empty string")
            if "\n" in router["title"] or "\r" in router["title"]:
                raise ValueError(f"newline is not allowed in pack.routers[{idx}].title")
            if not SLUG_RE.fullmatch(router["name"]):
                raise ValueError(f"pack.routers[{idx}].name must match ^[a-z0-9][a-z0-9-]*$")
            if router["name"] == pack["skill_name"]:
                raise ValueError(f"pack.routers[{idx}].name cannot collide with pack.skill_name")
            if router["name"] in seen_routers:
                raise ValueError(f"duplicate router name: {router['name']}")
            seen_routers.add(router["name"])
            steps = router.get("steps")
            if not isinstance(steps, list) or not steps or not all(_is_nonblank(s) for s in steps):
                raise ValueError(f"pack.routers[{idx}].steps must be a non-empty list of strings")
            skill_pat = re.compile(rf"(?<![a-z0-9-]){re.escape(router['skill'])}(?![a-z0-9-])")
            if not skill_pat.search("\n".join(steps)):
                raise ValueError(
                    f"pack.routers[{idx}].steps must reference router skill {router['skill']!r}"
                )

    if "frontmatter_budget_bytes" in pack:
        budget = pack["frontmatter_budget_bytes"]
        if not _is_json_integer(budget) or budget < 1:
            raise ValueError("pack.frontmatter_budget_bytes must be a positive integer")

    if "discover_probes" in pack:
        probes = pack["discover_probes"]
        if not isinstance(probes, list) or not all(
            isinstance(p, str) and p in ALLOWED_DISCOVER_PROBES for p in probes
        ):
            raise ValueError(
                f"pack.discover_probes entries must be in {ALLOWED_DISCOVER_PROBES}"
            )


def parse_frontmatter(text):
    """Return (meta_dict, body_without_frontmatter)."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    if lines[0] != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta = {}
    current_key = None
    block_lines = []
    block_mode = None

    def flush():
        nonlocal current_key, block_lines, block_mode
        if current_key is not None and block_mode is not None:
            joined = (
                " ".join(s.strip() for s in block_lines if s.strip())
                if block_mode == ">"
                else "\n".join(block_lines)
            )
            meta[current_key] = joined.strip()
        current_key = None
        block_lines = []
        block_mode = None

    for raw in lines[1:end_idx]:
        if block_mode is not None and (raw.startswith(" ") or raw.startswith("\t") or not raw.strip()):
            block_lines.append(raw.strip() if block_mode == ">" else raw.lstrip())
            continue
        flush()
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", raw)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            current_key = key
            block_mode = val[0]
            block_lines = []
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            meta[key] = val
    flush()

    body = "\n".join(lines[end_idx + 1:]).lstrip("\n")
    return meta, body


def slugify(text):
    s = re.sub(r"`([^`]*)`", r"\1", text.lower())
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "section"


def _apply_retool_rules(text, skill_name, filename, retool_rules):
    for rule in retool_rules or ():
        if rule.get("skill") != skill_name:
            continue
        target_fn = rule.get("filename")
        if target_fn is not None and target_fn != filename:
            continue
        find_pat = rule["find"]
        replace_str = rule["replace"]
        if rule.get("regex"):
            text = re.sub(find_pat, replace_str, text)
        else:
            text = text.replace(find_pat, replace_str)
    return text


def _update_fence_state(line, in_fence, fence_char, fence_len):
    """Track Markdown code-fence state requiring CommonMark 0-3 space indentation and whitespace-only closing suffixes."""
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


def retool_markdown(
    skill_name,
    filename,
    body,
    cli_name,
    companion_topics,
    retool_rules=None,
    retool_companion_links=True,
):
    """Rewrite sibling markdown links and declarative cross-references for CLI use."""
    text = body
    if retool_companion_links and companion_topics:
        q_cli = shlex.quote(cli_name)
        q_skill = shlex.quote(skill_name)
        sorted_topics = sorted(set(companion_topics), key=len, reverse=True)
        topic_alt = "|".join(re.escape(t) for t in sorted_topics)
        topic_map = {}
        for topic in sorted_topics:
            cmd_topic = f"{topic}.md" if topic.endswith(".md") else topic
            q_topic = shlex.quote(cmd_topic)
            if skill_name.startswith("-"):
                base_cmd = f"`{q_cli} skill -- {q_skill} {q_topic}`"
            elif cmd_topic.startswith("-"):
                base_cmd = f"`{q_cli} skill {q_skill} -- {q_topic}`"
            else:
                base_cmd = f"`{q_cli} skill {q_skill} {q_topic}`"
            topic_map[topic] = (q_topic, cmd_topic, base_cmd)

        def fmt_cmd(topic, frag=None):
            q_topic, cmd_topic, base_cmd = topic_map[topic]
            if not frag:
                return base_cmd
            if skill_name.startswith("-"):
                return f"`{q_cli} skill -- {q_skill} {q_topic} {shlex.quote(frag)}`"
            if cmd_topic.startswith("-") or frag.startswith("-"):
                return f"`{q_cli} skill {q_skill} -- {q_topic} {shlex.quote(frag)}`"
            return f"`{q_cli} skill {q_skill} {q_topic} {shlex.quote(frag)}`"

        def bare_repl(match):
            topic = match.group("topic")
            frag = match.group("frag")
            trail = ""
            if frag:
                clean_frag = frag.rstrip(".,;:!?")
                trail = frag[len(clean_frag):]
                frag = clean_frag or None
            return fmt_cmd(topic, frag) + trail

        link_re = re.compile(
            rf"\[(?P<label>\[[^\[\]\r\n]+\]|[^\[\]\r\n]+)\]\((?:\./)?(?P<topic>{topic_alt})\.md"
            r"(?:#(?P<frag>[^\s\)\[\(\r\n]+))?(?:\s+(?:\"[^\"\r\n]*\"|'[^'\r\n]*'))?\)"
        )
        bare_re = re.compile(
            rf"(?<![/\w.-])(?P<topic>{topic_alt})\.md(?:#(?P<frag>[^\s\)\]\r\n]+))?(?![/\w-])"
        )
        inline_re = re.compile(rf"^(?P<topic>{topic_alt})\.md(?:#(?P<frag>\S+))?$")

        def rewrite_line(line):
            out = []
            n = len(line)
            tick_runs = {}
            pos = 0
            while pos < n:
                idx = line.find("`", pos)
                if idx == -1:
                    break
                end = idx + 1
                while end < n and line[end] == "`":
                    end += 1
                tick_runs.setdefault(end - idx, []).append((idx, end))
                pos = end
            tick_pos = {k: 0 for k in tick_runs}

            i = 0
            prose_start = 0
            while i < n:
                ch = line[i]
                if ch == "`":
                    j = i + 1
                    while j < n and line[j] == "`":
                        j += 1
                    k = j - i
                    runs = tick_runs.get(k) or ()
                    cursor = tick_pos.get(k, 0)
                    while cursor < len(runs) and runs[cursor][0] <= i:
                        cursor += 1
                    tick_pos[k] = cursor
                    if cursor < len(runs):
                        close_start, close_end = runs[cursor]
                        tick_pos[k] = cursor + 1
                        if prose_start < i:
                            out.append(bare_re.sub(bare_repl, line[prose_start:i]))
                        inner = line[j:close_start].strip()
                        im = inline_re.fullmatch(inner)
                        if im:
                            out.append(fmt_cmd(im.group("topic"), im.group("frag")))
                        else:
                            out.append(line[i:close_end])
                        i = close_end
                        prose_start = i
                        continue
                    i = j
                    continue
                if ch == "[":
                    m = link_re.match(line, i)
                    if m is not None:
                        if prose_start < i:
                            out.append(bare_re.sub(bare_repl, line[prose_start:i]))
                        label = m.group("label")
                        topic = m.group("topic")
                        frag = m.group("frag")
                        cmd_str = fmt_cmd(topic, frag)
                        if not frag and label.strip().strip("`") == f"{topic}.md":
                            out.append(cmd_str)
                        else:
                            out.append(f"{label} ({cmd_str})")
                        i = m.end()
                        prose_start = i
                        continue
                i += 1
            if prose_start < n:
                out.append(bare_re.sub(bare_repl, line[prose_start:]))
            return "".join(out)

        out_lines = []
        in_fence = False
        fence_char = ""
        fence_len = 0
        for line in text.splitlines(keepends=True):
            in_fence, fence_char, fence_len, is_marker = _update_fence_state(
                line, in_fence, fence_char, fence_len
            )
            if not in_fence and not is_marker:
                line = rewrite_line(line)
            out_lines.append(line)
        text = "".join(out_lines)
    return _apply_retool_rules(text, skill_name, filename, retool_rules)


def split_markdown_sections(skill_name, filename, body):
    """Split markdown into sections on H2/H3 headings, ignoring headings inside code fences."""
    lines = body.splitlines()
    doc_title = None
    sections = []
    cur_heading = "Overview"
    cur_level = 1
    cur_lines = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def emit():
        text = "\n".join(cur_lines).strip()
        if text:
            sections.append((cur_heading, cur_level, text))

    for line in lines:
        in_fence, fence_char, fence_len, is_marker = _update_fence_state(
            line, in_fence, fence_char, fence_len
        )
        if is_marker:
            cur_lines.append(line)
            continue

        if not in_fence:
            h1 = re.match(r"^#\s+(.+)$", line)
            if h1 and doc_title is None:
                doc_title = h1.group(1).strip()
                cur_heading = doc_title
                cur_lines.append(line)
                continue
            h = re.match(r"^(#{2,3})\s+(.+)$", line)
            if h:
                emit()
                cur_level = len(h.group(1))
                cur_heading = h.group(2).strip()
                cur_lines = [line]
                continue

        cur_lines.append(line)
    emit()

    used_ids = set()
    next_suffix = {}
    result = []
    prefix = f"skill:{skill_name}" if filename == "SKILL.md" else f"skill:{skill_name}/{filename}"
    for seq, (heading, level, text) in enumerate(sections, 1):
        base = slugify(heading)[:48]
        n = next_suffix.get(base, 1)
        while True:
            slug = base if n == 1 else f"{base}-{n}"
            section_id = f"{prefix}#{slug}"
            if section_id not in used_ids:
                used_ids.add(section_id)
                next_suffix[base] = n + 1
                break
            n += 1
        result.append((section_id, heading, level, seq, text))

    return doc_title or skill_name, result


def _opt_str(rec, key, line_no, single_line=False):
    val = rec.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"corpus line {line_no}: {key} must be a string or null")
    if single_line and CTRL_RE.search(val):
        raise ValueError(f"corpus line {line_no}: {key} must not contain control characters")
    if not single_line and MULTILINE_CTRL_RE.search(val):
        raise ValueError(f"corpus line {line_no}: {key} must not contain unsafe control characters")
    if not single_line:
        val = val.replace("\r\n", "\n")
    if not _is_nonblank(val):
        return None
    return val.strip()


def _parse_tag_list_field(rec, key, line_no):
    if key not in rec or rec[key] is None:
        return None
    val = rec[key]
    if isinstance(val, str):
        return [val]
    if isinstance(val, list) and all(isinstance(t, str) for t in val):
        return val
    raise ValueError(f"corpus line {line_no}: {key} must be a string, list of strings, or null")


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


def _netloc_has_decoded_control_or_delim(raw_netloc):
    if "%" not in raw_netloc:
        return False
    cur = raw_netloc
    for _ in range(16):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return any(c in cur for c in ("?", "#", "/", "\\", "%")) or any(
        c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in cur
    )


def _redact_url_for_error(url, *, validated_host=None):
    raw = str(url or "").strip()
    if not raw:
        return ""
    if any(c.isspace() for c in raw):
        return "<redacted invalid URL>"
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw):
        try:
            parsed = urlsplit(raw)
            host = parsed.hostname or ""
            port = parsed.port
        except ValueError:
            return "<redacted invalid URL>"
        if (
            not re.fullmatch(r"[A-Za-z0-9._~/%+-]*", parsed.path)
            or "//" in parsed.path
            or any(
                _has_embedded_url_or_creds(v, is_path=True)
                for v in _cred_decode_variants(parsed.path)
            )
        ):
            return "<redacted invalid URL>"
        if not host and parsed.scheme != "file":
            return "<redacted invalid URL>"
        if (
            "%" in host
            or (not parsed.username and not parsed.password and "%" in parsed.netloc)
            or _netloc_has_decoded_control_or_delim(parsed.netloc)
        ):
            return "<redacted invalid URL>"
        if host:
            if validated_host is None:
                raw_host = _raw_host_from_netloc(parsed.netloc)
                clean_host = _sanitize_strict_host(raw_host)
            else:
                clean_host = validated_host
            if not clean_host:
                return "<redacted invalid URL>"
            if clean_host.isascii():
                clean_host = clean_host.lower()
            netloc = f"{clean_host}:{port}" if port else clean_host
        else:
            netloc = ""
        if parsed.scheme and not netloc and parsed.path.startswith("/"):
            return f"{parsed.scheme}://{parsed.path}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    if raw.startswith("//"):
        try:
            parsed = urlsplit(f"https:{raw}")
            host = parsed.hostname or ""
            port = parsed.port
        except ValueError:
            return "<redacted invalid URL>"
        if (
            not host
            or "%" in host
            or (not parsed.username and not parsed.password and "%" in parsed.netloc)
            or _netloc_has_decoded_control_or_delim(parsed.netloc)
            or not re.fullmatch(r"[A-Za-z0-9._~/%+-]*", parsed.path)
            or "//" in parsed.path
            or any(
                _has_embedded_url_or_creds(v, is_path=True)
                for v in _cred_decode_variants(parsed.path)
            )
        ):
            return "<redacted invalid URL>"
        if validated_host is None:
            raw_host = _raw_host_from_netloc(parsed.netloc)
            clean_host = _sanitize_strict_host(raw_host)
        else:
            clean_host = validated_host
        if not clean_host:
            return "<redacted invalid URL>"
        if clean_host.isascii():
            clean_host = clean_host.lower()
        netloc = f"{clean_host}:{port}" if port else clean_host
        try:
            clean = urlunsplit(("https", netloc, parsed.path, "", ""))
            return clean[len("https:") :] if clean.startswith("https:") else f"//{netloc}{parsed.path}"
        except ValueError:
            return "<redacted invalid URL>"
    return "<redacted invalid URL>"


def _percent_decode_variants(text, max_rounds=16):
    yield text
    cur = text
    for _ in range(max_rounds):
        nxt = unquote(cur)
        if nxt == cur:
            break
        yield nxt
        cur = nxt


def _cred_decode_variants(text):
    for v in _percent_decode_variants(text):
        yield v
        syn = _decode_cred_syntax_only(v)
        if syn != v:
            yield syn


def _has_embedded_url_or_creds(part, *, is_path=False, is_fragment=False, single_param=False):
    if is_path:
        if "://" in part or "//" in part:
            return True
    if "@" not in part and "//" not in part:
        return False
    host_stop = {"/", "?", "#", "&", ";", ",", " ", "\t", "\r", "\n"}
    n = len(part)
    if is_path:
        if "@" not in part:
            return False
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

    boundary = (
        {"/", "?", "#", " ", "\t", "\r", "\n"}
        if (is_fragment or single_param)
        else {"/", "?", "#", "&", " ", "\t", "\r", "\n"}
    )
    seg_start = 0
    last_eq = -1
    first_colon = -1
    eq_before_colon = -1
    saw_non_colon_after_colon = False
    saw_dslash = False
    saw_at_host = False
    last_amp = -1
    amp_key_len = 0
    amp_key_valid = False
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
            last_amp = -1
            amp_key_len = 0
            amp_key_valid = False
            continue
        if is_fragment and ch == "&":
            last_amp = i
            amp_key_len = 0
            amp_key_valid = True
            if first_colon >= 0:
                saw_non_colon_after_colon = True
            continue
        if ch == "=":
            if (
                is_fragment
                and last_amp >= seg_start
                and amp_key_valid
                and amp_key_len > 0
                and (first_colon < 0 or eq_before_colon >= seg_start)
            ):
                seg_start = last_amp + 1
                last_eq = i
                first_colon = -1
                eq_before_colon = -1
                saw_non_colon_after_colon = False
                saw_dslash = False
                saw_at_host = False
                last_amp = -1
                amp_key_len = 0
                amp_key_valid = False
                continue
            last_eq = i
            amp_key_valid = False
            if first_colon >= 0:
                saw_non_colon_after_colon = True
            continue
        if ch == ":":
            if first_colon < 0:
                first_colon = i
                eq_before_colon = last_eq
                saw_non_colon_after_colon = False
            amp_key_valid = False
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
            amp_key_valid = False
            continue
        if first_colon >= 0:
            saw_non_colon_after_colon = True
        if amp_key_valid:
            if ch.isalnum() or ch in "._-":
                amp_key_len += 1
            else:
                amp_key_valid = False
    return False


def _piece_is_safe_fragment_param_end(piece):
    variants = _percent_decode_variants(piece)
    if not any(":" in v for v in variants):
        return True
    if "=" not in piece:
        return False
    raw_k, _, raw_v = piece.partition("=")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", raw_k):
        return False
    val_variants = list(_percent_decode_variants(raw_v))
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
            pc = urlsplit(cred_v if "://" in cred_v else f"https:{cred_v}")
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
                p = urlsplit(v if "://" in v else f"https:{v}")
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
    src_variants = list(_percent_decode_variants(raw_val))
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
            p = urlsplit(cand if "://" in cand else f"https:{cand}")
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
    cur_parts = [pieces[0]]
    for idx in range(1, n):
        nxt = pieces[idx]
        can_split = (
            re.match(r"^[A-Za-z0-9._-]+=", nxt)
            and len(cur_parts) == 1
            and _piece_is_safe_fragment_param_end(cur_parts[0])
        )
        if can_split:
            unterm, host_is_fqdn = _piece_has_unterminated_url_authority(cur_parts[0])
            if unterm and (suf_non_email_at[idx] if host_is_fqdn else suf_any_at[idx]):
                can_split = False
        if can_split:
            out.append(cur_parts[0])
            cur_parts = [nxt]
        else:
            cur_parts.append(nxt)
    out.append("&".join(cur_parts))
    return out


_split_raw_fragment_params = _split_raw_kv_params


def _validate_source_url(url, line_no):
    if not SOURCE_URL_RE.fullmatch(url):
        raise ValueError(f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url)!r}")
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if "[" in parsed.netloc:
            if not parsed.hostname:
                raise ValueError("missing IPv6 host")
            ipaddress.IPv6Address(parsed.hostname)
    except ValueError as exc:
        raise ValueError(f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url)!r}") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or "@" in parsed.netloc
        or "\\" in parsed.netloc
        or "%" in parsed.netloc
    ):
        raise ValueError(f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url)!r}")
    clean_host = _sanitize_strict_host(_raw_host_from_netloc(parsed.netloc))
    if not clean_host:
        raise ValueError(
            f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url, validated_host='')!r}"
        )
    if any(
        _has_embedded_url_or_creds(v, is_path=True)
        for v in _cred_decode_variants(parsed.path)
    ):
        raise ValueError(
            f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url, validated_host=clean_host)!r}"
        )
    if parsed.query:
        for raw_item in _split_raw_kv_params(parsed.query):
            if not raw_item:
                continue
            candidates = [raw_item]
            if "=" in raw_item:
                raw_key, _, raw_val = raw_item.partition("=")
                if re.fullmatch(r"[A-Za-z0-9._-]+", raw_key):
                    candidates.extend((raw_key, raw_val))
            for cand in candidates:
                if cand and any(
                    _has_embedded_url_or_creds(v, is_path=False, is_fragment=False, single_param=True)
                    for v in _cred_decode_variants(cand)
                ):
                    raise ValueError(
                        f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url, validated_host=clean_host)!r}"
                    )
    if parsed.fragment:
        for raw_frag in _split_raw_kv_params(parsed.fragment):
            if not raw_frag:
                continue
            candidates = [raw_frag]
            if "=" in raw_frag:
                raw_key, _, raw_val = raw_frag.partition("=")
                if re.fullmatch(r"[A-Za-z0-9._-]+", raw_key):
                    candidates.extend((raw_key, raw_val))
            for cand in candidates:
                if cand and any(
                    _has_embedded_url_or_creds(v, is_path=False, is_fragment=False, single_param=True)
                    for v in _cred_decode_variants(cand)
                ):
                    raise ValueError(
                        f"corpus line {line_no}: invalid source URL {_redact_url_for_error(url, validated_host=clean_host)!r}"
                    )
    if port is not None and port > 65535:
        raise ValueError(
            f"corpus line {line_no}: invalid source URL port in {_redact_url_for_error(url, validated_host=clean_host)!r}"
        )


def norm_problem(rec, line_no=0, valid_categories=None):
    """Strictly validate and normalize one corpus record."""
    if not isinstance(rec, dict):
        raise ValueError(f"corpus line {line_no}: record must be a JSON object")
    if rec.get("injection_suspected") is True:
        raise ValueError(f"corpus line {line_no}: refusing injection_suspected record")
    if "status" in rec and rec["status"] != "record":
        raise ValueError(f"corpus line {line_no}: refusing non-record status {rec['status']!r}")
    extra = sorted(set(rec) - CORPUS_RECORD_KEYS)
    if extra:
        raise ValueError(f"corpus line {line_no}: unknown keys {extra}")

    raw_slug = rec.get("slug")
    if (
        not isinstance(raw_slug, str)
        or not raw_slug
        or "\ufeff" in raw_slug
        or CTRL_RE.search(raw_slug)
        or re.search(r"\s", raw_slug)
    ):
        raise ValueError(f"corpus line {line_no}: slug must be a non-empty single-line token without whitespace")
    slug = raw_slug
    symptom = _opt_str(rec, "symptom", line_no)
    fix = _opt_str(rec, "fix", line_no)
    if not symptom or not fix:
        raise ValueError(f"corpus line {line_no}: slug, symptom, and fix are required non-empty strings")

    audit_status = rec.get("audit_status")
    if not isinstance(audit_status, str) or audit_status not in VALID["audit_status"]:
        raise ValueError(
            f"corpus line {line_no}: audit_status {audit_status!r} must be one of {sorted(VALID['audit_status'])}"
        )

    out = {"audit_status": audit_status}
    for col in ("severity", "frequency", "audit_confidence"):
        raw = rec.get(col)
        if raw is None:
            out[col] = None
        elif isinstance(raw, str) and raw in VALID[col]:
            out[col] = raw
        else:
            raise ValueError(f"corpus line {line_no}: invalid {col} {raw!r}")

    category = _opt_str(rec, "category", line_no, single_line=True)
    if category is not None and valid_categories is not None and category not in valid_categories:
        raise ValueError(f"corpus line {line_no}: unknown category {category!r}")

    applies_to_vals = _parse_tag_list_field(rec, "applies_to", line_no)
    applicability_vals = _parse_tag_list_field(rec, "applicability", line_no)
    for raw_t in (applies_to_vals or []) + (applicability_vals or []):
        if CTRL_RE.search(raw_t):
            raise ValueError(f"corpus line {line_no}: tag must not contain control characters")
    raw_tags = applies_to_vals if applies_to_vals else (applicability_vals or [])

    clean_tags = []
    for raw_t in raw_tags:
        t = re.sub(r"[\s_]+", "-", raw_t.strip().lower()).strip("-")
        if t and t not in clean_tags:
            clean_tags.append(t)

    sources = rec.get("sources")
    if sources is None:
        sources = []
    elif not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
        raise ValueError(f"corpus line {line_no}: sources must be a list of strings")

    clean_sources, seen_src = [], set()
    for s in sources:
        _validate_source_url(s, line_no)
        if s not in seen_src:
            seen_src.add(s)
            clean_sources.append(s)

    if audit_status in ("ok", "corrected") and not clean_sources:
        raise ValueError(f"corpus line {line_no}: audit_status {audit_status!r} requires at least one source URL")

    verify_primary = _opt_str(rec, "verify", line_no)
    verification_fallback = _opt_str(rec, "verification", line_no)
    verify_val = verify_primary if verify_primary is not None else verification_fallback

    out.update(
        slug=slug,
        title=_opt_str(rec, "title", line_no, single_line=True),
        category=category,
        symptom=symptom,
        cause=_opt_str(rec, "cause", line_no),
        fix=fix,
        verify=verify_val,
        danger=_opt_str(rec, "danger", line_no),
        audit_note=_opt_str(rec, "audit_note", line_no),
        cause_reconciled=_opt_str(rec, "cause_reconciled", line_no),
        checked_against=_opt_str(rec, "checked_against", line_no, single_line=True),
        tags=clean_tags,
        sources=clean_sources,
    )
    return out


def _read_safe_file_fd(path, root, label):
    """Open regular file under root without following symlinks or accepting hardlinks."""
    root_resolved = root.resolve()
    rel = path.relative_to(root)
    if root.is_symlink():
        raise ValueError(f"refusing symlink root for {label}: {root}")
    parts = rel.parts
    if not parts:
        raise ValueError(f"invalid empty relative path for {label}: {path}")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    cur_fd = os.open(root, dir_flags)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise ValueError(f"unsafe directory component {part!r} in {label}: {exc}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
        try:
            ffd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except FileNotFoundError:
            raise FileNotFoundError(f"{label} not found: {path}") from None
        except OSError as exc:
            raise ValueError(f"refusing unsafe file in {label}: {path} ({exc})") from exc
        try:
            st = os.fstat(ffd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"expected regular file for {label}: {path}")
            if st.st_nlink > 1:
                raise ValueError(f"refusing hardlinked file in {label}: {path}")
            chunks = []
            while True:
                chunk = os.read(ffd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
            resolved = path.resolve()
            if not resolved.is_relative_to(root_resolved):
                raise ValueError(f"{label} escapes root {root_resolved}: {path}")
            return b"".join(chunks), st.st_mode & 0o777
        finally:
            os.close(ffd)
    finally:
        os.close(cur_fd)


def _resolve_asset_path(entry, skills_dirs, pack_dir):
    skill_name = entry["skill"]
    filename = entry["filename"]
    if not SLUG_RE.fullmatch(skill_name) or not _is_safe_filename(filename):
        raise ValueError(f"unsafe asset reference: {skill_name}/{filename}")

    source_dir = entry.get("source_dir")
    if source_dir:
        if not _is_safe_relative_dir(source_dir):
            raise ValueError(f"unsafe asset source_dir: {source_dir!r}")
        if pack_dir is None:
            raise ValueError(f"assets[].source_dir requires pack_dir for {skill_name}/{filename}")
        base = pack_dir / source_dir
        if not base.is_dir():
            raise FileNotFoundError(f"asset source_dir not found: {base}")
        candidate = base / skill_name / filename
        raw_bytes, mode = _read_safe_file_fd(candidate, pack_dir, f"asset {skill_name}/{filename}")
        return candidate, raw_bytes, mode

    for sdir in skills_dirs:
        candidate = sdir / skill_name / filename
        if candidate.is_symlink() or (sdir / skill_name).is_symlink():
            raise ValueError(f"refusing symlink in asset path: {candidate}")
        if candidate.exists():
            raw_bytes, mode = _read_safe_file_fd(candidate, sdir, f"asset {skill_name}/{filename}")
            return candidate, raw_bytes, mode
    raise FileNotFoundError(f"asset not found in skills_dirs: {skill_name}/{filename}")


def build(
    corpus_path,
    categories_path,
    out_path,
    *,
    skills_dirs=(),
    pack=None,
    product_version=None,
    pack_dir=None,
    git_commit=None,
):
    """Build upstream.db atomically in DELETE journal mode."""
    if pack is not None:
        validate_pack(pack)
    pack_cfg = pack or {}
    if git_commit is not None:
        if not isinstance(git_commit, str):
            raise ValueError("git_commit must be a string")
        resolved_git_commit = git_commit.strip().lower()
        if resolved_git_commit and not GIT_COMMIT_RE.fullmatch(resolved_git_commit):
            raise ValueError("git_commit must be empty or 40 hex chars")
    else:
        resolved_git_commit = None

    out_path = Path(out_path)
    skills_dirs = list(skills_dirs or ())
    resolved_skills_dirs = []
    for sdir in skills_dirs:
        p = Path(sdir)
        if p.is_symlink():
            raise ValueError(f"refusing symlink skills dir: {p}")
        if not p.is_dir():
            raise FileNotFoundError(f"skills dir not found: {p}")
        resolved_skills_dirs.append(p)

    categories = {}
    if categories_path is not None:
        categories_path = Path(categories_path)
        if not categories_path.exists():
            raise FileNotFoundError(f"categories not found: {categories_path}")
        categories = json.loads(categories_path.read_text(encoding="utf-8"))

    raw_records = []
    corpus_sha256 = ""
    if corpus_path is not None:
        corpus_path = Path(corpus_path)
        if not corpus_path.exists():
            raise FileNotFoundError(f"corpus not found: {corpus_path}")
        corpus_bytes = corpus_path.read_bytes()
        corpus_sha256 = hashlib.sha256(corpus_bytes).hexdigest()
        corpus_lines = [
            ln[:-1] if ln.endswith("\r") else ln
            for ln in corpus_bytes.decode("utf-8").split("\n")
        ]
        for line_no, line in enumerate(corpus_lines, 1):
            line = line.strip()
            if not line:
                continue
            try:
                raw_records.append((line_no, json.loads(line)))
            except json.JSONDecodeError as exc:
                raise ValueError(f"{corpus_path}:{line_no}: {exc}") from exc

    cli_name = pack_cfg.get("cli_name", "opskill")
    product = pack_cfg.get("product", "opinionated")
    display_name = pack_cfg.get("display_name", product)
    skill_name_root = pack_cfg.get("skill_name", "this-skill")
    env_prefix = pack_cfg.get("env_prefix") or derive_env_prefix(cli_name)
    local_dir_name = pack_cfg.get("local_dir_name") or skill_name_root
    retool_companion_links = pack_cfg.get("retool_companion_links", True)
    retool_rules = pack_cfg.get("retool_rules") or []

    # Preflight corpus records, skills, and assets before touching disk or SQLite.
    valid_cats = set(categories.keys())
    norm_records = []
    seen_slugs = set()
    for line_no, rec in raw_records:
        p = norm_problem(rec, line_no=line_no, valid_categories=valid_cats)
        if p["slug"] in seen_slugs:
            raise ValueError(f"corpus line {line_no}: duplicate slug {p['slug']!r}")
        seen_slugs.add(p["slug"])
        norm_records.append(p)

    skill_entries = []
    seen_skills = set()
    for sroot in resolved_skills_dirs:
        for skill_path in sorted(sroot.iterdir()):
            if skill_path.is_symlink():
                raise ValueError(f"refusing symlink skill directory: {skill_path}")
            if not skill_path.is_dir():
                continue
            if not skill_path.resolve().is_relative_to(sroot.resolve()):
                raise ValueError(f"skill directory escapes root: {skill_path}")
            skill_md = skill_path / "SKILL.md"
            if not skill_md.exists():
                continue
            skill_name = skill_path.name
            if skill_name in seen_skills:
                raise ValueError(f"duplicate skill directory {skill_name!r} in {sroot}")
            seen_skills.add(skill_name)
            skill_docs_text = {}
            md_files = []
            for p in sorted(skill_path.iterdir()):
                if p.suffix == ".md":
                    if p.is_symlink():
                        raise ValueError(f"refusing symlink markdown file: {p}")
                    if not p.is_dir():
                        doc_bytes, _ = _read_safe_file_fd(p, sroot, f"{skill_name}/{p.name}")
                        skill_docs_text[p.name] = doc_bytes.decode("utf-8")
                        md_files.append(p.name)
            if "SKILL.md" not in skill_docs_text:
                continue
            md_files = ["SKILL.md"] + [f for f in md_files if f != "SKILL.md"]
            skill_entries.append((skill_name, skill_docs_text, md_files))

    resolved_assets = []
    seen_assets = set()
    for entry in pack_cfg.get("assets") or ():
        asset_name = f"{entry['skill']}/{entry['filename']}"
        if asset_name in seen_assets:
            raise ValueError(f"duplicate asset {asset_name!r}")
        if entry["skill"] not in seen_skills:
            raise ValueError(f"asset {asset_name!r} references unindexed skill {entry['skill']!r}")
        seen_assets.add(asset_name)
        src, raw_bytes, mode = _resolve_asset_path(entry, resolved_skills_dirs, pack_dir)
        digest = hashlib.sha256(raw_bytes).hexdigest()
        expected_sha = entry.get("sha256")
        if expected_sha and digest != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch for {src}: got {digest}, expected {expected_sha}"
            )
        resolved_assets.append((asset_name, entry["skill"], entry["filename"], mode, digest, raw_bytes))

    for primary_ref, comp_refs in (pack_cfg.get("asset_companions") or {}).items():
        if primary_ref not in seen_assets:
            raise ValueError(f"pack.asset_companions references undeclared asset {primary_ref!r}")
        primary_fn = primary_ref.split("/", 1)[1]
        seen_comp_refs = set()
        seen_comp_fns = {primary_fn: primary_ref}
        for comp_ref in comp_refs:
            if comp_ref not in seen_assets:
                raise ValueError(f"pack.asset_companions references undeclared asset {comp_ref!r}")
            if comp_ref == primary_ref:
                raise ValueError(f"pack.asset_companions cannot list {comp_ref!r} as its own companion")
            if comp_ref in seen_comp_refs:
                raise ValueError(f"pack.asset_companions contains duplicate entry {comp_ref!r} for {primary_ref!r}")
            seen_comp_refs.add(comp_ref)
            comp_fn = comp_ref.split("/", 1)[1]
            if comp_fn in seen_comp_fns:
                raise ValueError(
                    f"pack.asset_companions filename collision between {seen_comp_fns[comp_fn]!r} and {comp_ref!r}"
                )
            seen_comp_fns[comp_fn] = comp_ref

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=out_path.parent,
        prefix=f".{out_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.executescript(SCHEMA_SQL)

        for key, label in sorted(categories.items()):
            conn.execute("INSERT INTO categories(key, label) VALUES (?, ?)", (key, label))

        problem_count = 0
        for p in norm_records:
            cur = conn.execute(
                """INSERT INTO problems (
                    slug, title, category, symptom, cause, fix, verify,
                    severity, frequency, danger, audit_status, audit_confidence,
                    audit_note, cause_reconciled, checked_against
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    p["slug"], p["title"], p["category"], p["symptom"], p["cause"],
                    p["fix"], p["verify"], p["severity"], p["frequency"], p["danger"],
                    p["audit_status"], p["audit_confidence"], p["audit_note"],
                    p["cause_reconciled"], p["checked_against"],
                ),
            )
            pid = cur.lastrowid
            for tag in p["tags"]:
                conn.execute("INSERT INTO problem_tags(problem_id, tag) VALUES (?, ?)", (pid, tag))
            for url in p["sources"]:
                conn.execute("INSERT INTO problem_sources(problem_id, url) VALUES (?, ?)", (pid, url))
            conn.execute(
                """INSERT INTO problems_fts(symptom, title, cause, fix, tags, problem_id)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    p["symptom"],
                    p["title"] or "",
                    p["cause"] or "",
                    p["fix"],
                    " ".join(p["tags"]),
                    pid,
                ),
            )
            problem_count += 1

        skill_count = 0
        section_count = 0
        doc_count = 0
        indexed_skills = []
        for skill_name, skill_docs_text, md_files in skill_entries:
            meta, _ = parse_frontmatter(skill_docs_text["SKILL.md"])
            raw_desc = meta.get("description") or f"{display_name} skill {skill_name}"
            description = _apply_retool_rules(raw_desc, skill_name, "__description__", retool_rules)
            companion_topics = [f[:-3] for f in md_files if f != "SKILL.md"]
            conn.execute(
                "INSERT INTO skills(name, description, files_json) VALUES (?, ?, ?)",
                (skill_name, description, json.dumps(md_files)),
            )
            indexed_skills.append(skill_name)
            skill_count += 1

            for fn in md_files:
                raw_text = skill_docs_text[fn]
                _, raw_body = parse_frontmatter(raw_text)
                body = retool_markdown(
                    skill_name,
                    fn,
                    raw_body,
                    cli_name,
                    companion_topics,
                    retool_rules=retool_rules,
                    retool_companion_links=retool_companion_links,
                )
                doc_title, sections = split_markdown_sections(skill_name, fn, body)
                conn.execute(
                    "INSERT INTO skill_docs(skill_name, filename, title, body) VALUES (?, ?, ?, ?)",
                    (skill_name, fn, doc_title, body),
                )
                doc_count += 1
                for section_id, heading, level, seq, sec_body in sections:
                    conn.execute(
                        """INSERT INTO skill_sections(
                            section_id, skill_name, filename, heading, level, seq, body
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (section_id, skill_name, fn, heading, level, seq, sec_body),
                    )
                    conn.execute(
                        """INSERT INTO skill_sections_fts(
                            heading, skill_name, filename, body, section_id
                        ) VALUES (?, ?, ?, ?, ?)""",
                        (heading, skill_name, fn, sec_body, section_id),
                    )
                    section_count += 1

        asset_count = 0
        scout_sha = ""
        for asset_name, skill_name, filename, mode, digest, raw_bytes in resolved_assets:
            if asset_name == "luddite-scout/scout":
                scout_sha = digest
            conn.execute(
                """INSERT INTO assets(name, skill_name, filename, mode, sha256, size, content)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (asset_name, skill_name, filename, mode, digest, len(raw_bytes), raw_bytes),
            )
            asset_count += 1

        indexed_skill_map = {s.lower(): s for s in indexed_skills}
        for alias in (pack_cfg.get("skill_aliases") or {}):
            if alias.lower() in indexed_skill_map:
                raise ValueError(
                    f"pack.skill_aliases entry {alias!r} collides with indexed skill {indexed_skill_map[alias.lower()]!r}"
                )
        for alias in (pack_cfg.get("topic_aliases") or []):
            if alias.lower() in indexed_skill_map:
                raise ValueError(
                    f"pack.topic_aliases entry {alias!r} collides with indexed skill {indexed_skill_map[alias.lower()]!r}"
                )

        default_skill = pack_cfg.get("default_skill") or (indexed_skills[0] if indexed_skills else "")
        resolved_version = product_version or pack_cfg.get("product_version") or "unknown"
        pack_id = derive_pack_id(pack_cfg)
        upstream_repo = pack_cfg.get("upstream_repo") or ""
        if resolved_git_commit is None:
            resolved_git_commit = ""
            for cand in (pack_dir, corpus_path, categories_path, *resolved_skills_dirs):
                if cand is not None:
                    detected = detect_git_commit(cand)
                    if detected:
                        resolved_git_commit = detected
                        break
        expected_routers = [skill_name_root] + [r["name"] for r in (pack_cfg.get("routers") or ())]
        meta_rows = {
            "schema_version": "1",
            "pack_id": pack_id,
            "pack_name": display_name,
            "pack_description": pack_cfg.get("description") or "",
            "upstream_repo": upstream_repo,
            "git_commit": resolved_git_commit,
            "corpus_sha256": corpus_sha256,
            "expected_routers_json": json.dumps(expected_routers),
            "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "product": product,
            "display_name": display_name,
            "product_version": resolved_version,
            "skill_name": skill_name_root,
            "cli_name": cli_name,
            "env_prefix": env_prefix,
            "local_dir_name": local_dir_name,
            "default_skill": default_skill,
            "luddite_scout_sha256": scout_sha,
            "aliases_json": json.dumps(pack_cfg.get("skill_aliases") or {}),
            "topic_aliases_json": json.dumps(pack_cfg.get("topic_aliases") or []),
            "asset_hints_json": json.dumps(pack_cfg.get("asset_hints") or {}),
            "asset_companions_json": json.dumps(pack_cfg.get("asset_companions") or {}),
            "discover_probes_json": json.dumps(pack_cfg.get("discover_probes") or []),
            "corpus_count": str(problem_count),
            "skill_count": str(skill_count),
            "doc_count": str(doc_count),
            "section_count": str(section_count),
            "asset_count": str(asset_count),
        }
        for k, v in meta_rows.items():
            conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (k, v))

        conn.commit()
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("VACUUM")
        conn.close()
        os.chmod(tmp_path, 0o644)
    except Exception:
        conn.close()
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    os.replace(tmp_path, out_path)
    out_sha256 = hashlib.sha256(out_path.read_bytes()).hexdigest()
    return {
        "out": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "sha256": out_sha256,
        "git_commit": resolved_git_commit,
        "pack_id": pack_id,
        "problems": problem_count,
        "skills": skill_count,
        "docs": doc_count,
        "sections": section_count,
        "assets": asset_count,
        "product": product,
        "product_version": resolved_version,
    }


def main():
    ap = argparse.ArgumentParser(description="Build upstream.db for an opinionated-* skill pack.")
    ap.add_argument("--corpus", type=Path, default=None, help="Path to problems.jsonl.")
    ap.add_argument("--categories", type=Path, default=None, help="Path to categories.json.")
    ap.add_argument("--skills-dir", type=Path, action="append", default=[], help="Skill directory to index (repeatable).")
    ap.add_argument("--pack", type=Path, default=None, help="Path to pack.json.")
    ap.add_argument("--pack-dir", type=Path, default=None, help="Override pack root directory.")
    ap.add_argument("--out", type=Path, required=True, help="Output upstream.db path.")
    ap.add_argument("--version", default=None, help="Override product_version in meta.")
    ap.add_argument("--git-commit", default=None, help="Override git_commit in meta (40 hex chars or empty string).")
    args = ap.parse_args()

    pack = None
    pack_dir = args.pack_dir.resolve() if args.pack_dir is not None else None
    if args.pack is not None:
        if pack_dir is None:
            pack_dir = args.pack.resolve().parent
        pack = json.loads(args.pack.read_text(encoding="utf-8"))

    summary = build(
        args.corpus,
        args.categories,
        args.out,
        skills_dirs=args.skills_dir,
        pack=pack,
        product_version=args.version,
        pack_dir=pack_dir,
        git_commit=args.git_commit,
    )
    print(
        f"built {summary['out']} ({summary['size_bytes']:,} bytes): "
        f"{summary['problems']} corpus records, {summary['skills']} skills "
        f"({summary['docs']} docs, {summary['sections']} sections), "
        f"{summary['assets']} assets, {summary['product']} {summary['product_version']}"
    )


if __name__ == "__main__":
    main()
