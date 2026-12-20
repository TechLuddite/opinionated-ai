#!/usr/bin/env python3
"""Render an opinionated-* dual-DB skill pack from a declarative pack.json.

Generates:
  - <out>/<skill_name>/SKILL.md
  - <out>/<skill_name>/scripts/<cli_name> (mode 0755, copied from skillpack/engine.py)
  - <out>/routers/<router_name>/SKILL.md (for each router in pack.json)
  - <out>/install.sh (mode 0755, reversible user installer)
  - optional <out>/<skill_name>/data/upstream.db (when --build-db is set)

Standard library only.
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
import textwrap
import urllib.parse
from pathlib import Path

try:
    from . import build_upstream
except ImportError:
    import build_upstream  # type: ignore

ENGINE_SRC = Path(__file__).resolve().parent / "engine.py"
MANIFEST_NAME = ".skillpack-manifest.json"
BANNED_PUNCTUATION = ("—", "–", ";", " - ")

validate_pack = build_upstream.validate_pack


def _wrap_frontmatter(name, description):
    wrapped = textwrap.wrap(
        " ".join(description.split()),
        width=96,
        break_long_words=False,
        break_on_hyphens=False,
    )
    desc_block = "\n".join(f"  {line}" for line in wrapped)
    return f"---\nname: {json.dumps(name)}\ndescription: >\n{desc_block}\n---\n"


def frontmatter_bytes(text):
    """Return byte length of the YAML frontmatter header (unindented --- ... ---)."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return 0
    total = len(lines[0].encode("utf-8"))
    for line in lines[1:]:
        total += len(line.encode("utf-8"))
        if line.rstrip("\r\n") == "---":
            return total
    return 0


def _mask_dispatch_commands(core_text):
    """Strip dispatch table Command cells before prose punctuation checks."""
    out = []
    in_dispatch = False
    for line in core_text.splitlines():
        if line == "| Task | Command |":
            in_dispatch = True
            out.append(line)
            continue
        if in_dispatch:
            if not line.startswith("|"):
                in_dispatch = False
                out.append(line)
                continue
            if re.fullmatch(r"\|\s*:?-{3,}:?\s*\|\s*:?-{3,}:?\s*\|", line):
                out.append(line)
                continue
            m = re.match(r"^(\|.*?(?<!\\)\|).*\|$", line)
            if m:
                out.append(f"{m.group(1)} cmd |")
                continue
        out.append(line)
    return "\n".join(out)


def lint_no_banned_punctuation(text, label):
    """Check authored prose for banned punctuation while ignoring inline code spans."""
    prose = re.sub(r"`[^`\n]*`", "", text)
    for bad in BANNED_PUNCTUATION:
        if bad in prose:
            raise ValueError(f"banned punctuation {bad!r} found in {label}")


def _cli_var(pack):
    return pack.get("env_prefix") or build_upstream.derive_env_prefix(pack["cli_name"])


def _expand_placeholders(text, cli_name, cli_var):
    return text.replace("{cli_var}", f"${cli_var}").replace("{cli}", cli_name)


def _escape_table_cell(text, label):
    if "\n" in text or "\r" in text:
        raise ValueError(f"newline is not allowed in {label}")
    return text.replace("|", "\\|")


def render_core_skill(pack):
    cli_name = pack["cli_name"]
    cli_var = _cli_var(pack)
    display_name = pack["display_name"]
    heading = " ".join(w.capitalize() for w in pack["skill_name"].split("-"))

    lines = [
        _wrap_frontmatter(pack["skill_name"], pack["description"]).rstrip("\n"),
        "",
        f"# {heading}",
        "",
        (
            f"Opinionated AI dual-DB pack for {display_name}. Let `{cli_var}` be `{cli_name}` if installed in `PATH`, "
            f"or `<skill-dir>/scripts/{cli_name}` (where `<skill-dir>` is the directory containing this `SKILL.md`)."
        ),
        "",
        f"## Step 1 (mandatory): fetch the matching guide via `{cli_name}` first",
        "",
        f"Before acting on a task or debugging a failure, run a two-stage `{cli_name}` lookup:",
        "",
        f'1. **Stage 1 (search):** Run the matching `{cli_name}` search or dispatch command below for the task\'s core domain, mechanics, controls, or failure modes (pass `--read 3` on `search` to search and read top records in one call).',
        f'2. **Stage 2 (read in full):** When not using `--read`, run `"{ "$" + cli_var }" get <id>` (or batch `"{ "$" + cli_var }" get <id1> <id2> ...`) on the top 2 to 4 relevant `[CORPUS]`/`[CORPUS~]` or `[SKILL]`/`[SKILL~]` section IDs (`~` marks a prefix match) before writing code, and use `"{ "$" + cli_var }" skill <name> <topic>` when browsing by topic. Do not treat one-line search titles as sufficient, and never truncate CLI output with `head`, `tail`, or slicing.',
        f'3. **Follow-up turns & failures:** On iteration, polish, or bug-fix turns, query `"{ "$" + cli_var }"` only for new mechanics, polish targets, or new failure symptoms not already read in this session, and run `"{ "$" + cli_var }" search "<symptom>" --source corpus --read 3` whenever a test, render, or runtime check fails.',
        "",
        "| Task | Command |",
        "| --- | --- |",
    ]
    for idx, row in enumerate(pack["dispatch"]):
        task = _escape_table_cell(row["task"], f"pack.dispatch[{idx}].task")
        cmd = _escape_table_cell(
            _expand_placeholders(row["command"], cli_name, cli_var),
            f"pack.dispatch[{idx}].command",
        )
        lines.append(f"| {task} | {cmd} |")

    lines.extend([
        "",
        (
            f'Use `"{ "$" + cli_var }" skill <name> --toc` to browse sections, '
            f'`"{ "$" + cli_var }" search "<query>" --source corpus` to search the troubleshooting corpus, '
            f'and `"{ "$" + cli_var }" asset --list` to inspect embedded assets.'
        ),
        "",
        f"## Core {display_name} invariants",
        "",
    ])
    for inv in pack["invariants"]:
        lines.append(f"- {inv}")
    if not pack["invariants"]:
        lines.append(f"- Verify commands and file paths against `{cli_name}` before modifying local state.")

    lines.extend([
        "",
        "## Local overrides, provenance, and logbook",
        "",
        (
            f'- Check `"{ "$" + cli_var }" context` or `"{ "$" + cli_var }" local list` once at session start. `context` prints full active `[OVERRIDE]` bodies inline, so skip separate `override list` or `get local:*` calls. Skip repeat checks on later turns once confirmed empty. '
            "Active `[OVERRIDE]` rules in `local.db` (SQLite WAL) supersede upstream skill and corpus guidance."
        ),
        (
            "- Corpus records carry `audit_status`, `checked_against`, and `danger` warnings. "
            f"Never strip or soften those warnings (`{cli_name} get <id> -v` prints full audit notes and sources)."
        ),
        (
            "- Flags inside the bracketed search badge (such as `[DANGER | UNAUDITED | ...]`) are caveats, not reasons to skip a record: "
            "`DANGER` means the record documents a risk or side-effect to inspect via `get <id>`, "
            "and `UNAUDITED` means the record awaits formal human audit, so check primary sources and verify safely in an isolated context or tests rather than ignoring it."
        ),
        (
            f'- On a new machine or workspace, run `"{ "$" + cli_var }" discover --save` to store a read-only snapshot, '
            f'or preview `"{ "$" + cli_var }" import-local <dir>` before applying with `--yes`.'
        ),
        (
            f'- Record durable changes with `"{ "$" + cli_var }" log add --title "<what changed>" --body "<files and commands>"`, '
            f'manage machine rules with `"{ "$" + cli_var }" override add`, and check pack health with `"{ "$" + cli_var }" status`.'
        ),
        "",
    ])
    return "\n".join(lines)


def render_router_skill(router, pack):
    cli_name = pack["cli_name"]
    cli_var = _cli_var(pack)
    skill_name = pack["skill_name"]
    if "\n" in router["title"] or "\r" in router["title"]:
        raise ValueError(f"newline is not allowed in router {router['name']!r} title")
    lines = [
        _wrap_frontmatter(router["name"], router["description"]).rstrip("\n"),
        "",
        f"# {router['title']} (via {cli_name})",
        "",
        (
            f"Let `{cli_var}` be `{cli_name}` if installed in `PATH`, "
            f"`<skill-dir>/../{skill_name}/scripts/{cli_name}` when using the installed link, "
            f"or `<skill-dir>/../../{skill_name}/scripts/{cli_name}` when resolved into `routers/{router['name']}`."
        ),
        "",
    ]
    for idx, step in enumerate(router["steps"], 1):
        lines.append(f"{idx}. {_expand_placeholders(step, cli_name, cli_var)}")
    lines.append("")
    return "\n".join(lines)


def render_installer(pack):
    skill_name = pack["skill_name"]
    cli_name = pack["cli_name"]
    routers = [r["name"] for r in pack.get("routers") or ()]
    replaces = list(pack.get("replaces_skills") or ())
    stock_env = pack.get("stock_skills_env") or ""

    router_array = "\n".join(f"  {shlex.quote(r)}" for r in routers)
    replace_array = "\n".join(f"  {shlex.quote(s)}" for s in replaces)

    if stock_env:
        stock_block = f'_SP_STOCK_SKILLS="${{{stock_env}:-}}"\n'
        stock_env_label = stock_env
    else:
        stock_block = '_SP_STOCK_SKILLS=""\n'
        stock_env_label = "stock skills env"

    return f"""#!/usr/bin/env bash
# Install or uninstall the {skill_name} skill pack (core skill, routers, and {cli_name} CLI).
#
# Usage:
#   ./install.sh [--uninstall] [--dry-run] [--stock-skills <dir>]
#
# Updates only user-owned skill directories (~/.agents/skills, ~/.pi/agent/skills,
# ~/.claude/skills, ~/.codex/skills, ~/.gemini/config/skills) and ~/.local/bin/{cli_name}.

set -euo pipefail

_SP_SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
_SP_MAIN_SKILL="$_SP_SCRIPT_DIR/{skill_name}"
_SP_ROUTERS_DIR="$_SP_SCRIPT_DIR/routers"
_SP_BIN_DIR="${{HOME}}/.local/bin"
_SP_STATE_NAME=".{skill_name}.displaced"
_SP_ROUTER_STATE_NAME=".{skill_name}.routers"
_SP_STOCK_ENV_NAME={shlex.quote(stock_env)}
{stock_block}_SP_FALLBACK_STOCK_SKILLS="${{SKILLPACK_STOCK_SKILLS:-}}"
_SP_CLI_STOCK_SKILLS=""

_SP_ROUTER_NAMES=(
{router_array}
)

_SP_REPLACES_SKILLS=(
{replace_array}
)

_SP_TARGET_DIRS=(
  "${{HOME}}/.agents/skills"
  "${{HOME}}/.pi/agent/skills"
  "${{HOME}}/.claude/skills"
  "${{HOME}}/.codex/skills"
  "${{HOME}}/.gemini/config/skills"
)

_SP_UNINSTALL=0
_SP_DRY_RUN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall)
      _SP_UNINSTALL=1
      shift
      ;;
    --dry-run)
      _SP_DRY_RUN=1
      shift
      ;;
    --stock-skills)
      if [[ $# -lt 2 || -z "$2" ]]; then
        echo "error: --stock-skills requires a directory argument" >&2
        exit 2
      fi
      _SP_CLI_STOCK_SKILLS="$2"
      shift 2
      ;;
    --stock-skills=*)
      _SP_CLI_STOCK_SKILLS="${{1#--stock-skills=}}"
      if [[ -z "$_SP_CLI_STOCK_SKILLS" ]]; then
        echo "error: --stock-skills requires a directory argument" >&2
        exit 2
      fi
      shift
      ;;
    -h|--help)
      sed -n '2,9p' "$0"
      exit 0
      ;;
    *)
      echo "unknown option: $1" >&2
      exit 2
      ;;
  esac
done

run() {{
  if [[ "$_SP_DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}}

check_state_file() {{
  local state_file="$1"
  if [[ -L "$state_file" ]]; then
    echo "error: refusing symlink state file $state_file" >&2
    return 1
  fi
  if [[ ! -e "$state_file" ]]; then
    return 0
  fi
  if [[ ! -f "$state_file" || ! -O "$state_file" ]]; then
    echo "error: refusing unsafe state file $state_file (must be owner regular file)" >&2
    return 1
  fi
  local nlink=""
  if stat -c %h "$state_file" >/dev/null 2>&1; then
    nlink="$(stat -c %h "$state_file")"
  elif stat -f %l "$state_file" >/dev/null 2>&1; then
    nlink="$(stat -f %l "$state_file")"
  fi
  if [[ "$nlink" != "1" ]]; then
    echo "error: refusing hardlinked or unverifiable state file $state_file (nlink=${{nlink:-unknown}})" >&2
    return 1
  fi
}}

_SP_TRACKED_ROUTERS=()
_SP_INVALID_ROUTER_LINES=()
_SP_UNRESTORED_DISPLACED_NAMES=()
_SP_PLANNED_REMOVALS=()

is_valid_skill_slug() {{
  [[ "$1" =~ ^[a-z0-9][a-z0-9-]*$ ]]
}}

is_valid_env_name() {{
  [[ "$1" =~ ^[A-Z][A-Z0-9_]*$ ]]
}}

_SP_NORM_PATH=""
normalize_path() {{
  local p="$1"
  while [[ "$p" == *//* ]]; do
    p="${{p//\\/\\//\\/}}"
  done
  while [[ "$p" != "/" && "$p" == */ ]]; do
    p="${{p%/}}"
  done
  _SP_NORM_PATH="$p"
}}

matches_stock_root() {{
  local root="$1"
  local name="$2"
  local target="$3"
  [[ -n "$root" ]] || return 1
  normalize_path "$root"
  root="$_SP_NORM_PATH"
  normalize_path "$target"
  target="$_SP_NORM_PATH"
  if [[ "$root" == "/" ]]; then
    [[ "$target" == "/$name" ]]
  else
    [[ "$target" == "$root/$name" ]]
  fi
}}

in_array() {{
  local needle="$1"
  shift
  local item
  for item in "$@"; do
    [[ "$item" == "$needle" ]] && return 0
  done
  return 1
}}

router_dir_empty_after_unlink() {{
  local dir="$1"
  local p
  for p in "$dir"/* "$dir"/.*; do
    case "$(basename "$p")" in
      .|..|'*'|SKILL.md) continue ;;
    esac
    [[ -e "$p" || -L "$p" ]] && return 1
  done
  return 0
}}

load_tracked_routers() {{
  local router_state_file="$1"
  _SP_TRACKED_ROUTERS=()
  _SP_INVALID_ROUTER_LINES=()
  [[ -e "$router_state_file" || -L "$router_state_file" ]] || return 0
  check_state_file "$router_state_file" || return 1
  local raw_line
  while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
    [[ -n "$raw_line" ]] || continue
    if is_valid_skill_slug "$raw_line"; then
      if [[ "${{#_SP_TRACKED_ROUTERS[@]}}" -eq 0 ]] || ! in_array "$raw_line" "${{_SP_TRACKED_ROUTERS[@]}}"; then
        _SP_TRACKED_ROUTERS+=("$raw_line")
      fi
    else
      echo "warning: ignoring invalid router entry in $router_state_file: $raw_line" >&2
      _SP_INVALID_ROUTER_LINES+=("$raw_line")
    fi
  done < "$router_state_file"
}}

discover_owned_routers() {{
  local d="$1"
  local entry r
  for entry in "$d"/*; do
    [[ -d "$entry" && ! -L "$entry" ]] || continue
    r="$(basename "$entry")"
    is_valid_skill_slug "$r" || continue
    if [[ -L "$entry/SKILL.md" && "$(readlink "$entry/SKILL.md")" == "$_SP_ROUTERS_DIR/$r/SKILL.md" ]]; then
      if [[ "${{#_SP_TRACKED_ROUTERS[@]}}" -eq 0 ]] || ! in_array "$r" "${{_SP_TRACKED_ROUTERS[@]}}"; then
        _SP_TRACKED_ROUTERS+=("$r")
      fi
    fi
  done
}}

write_router_state() {{
  local router_state_file="$1"
  shift
  local dedup=()
  local item
  for item in "$@"; do
    [[ -n "$item" ]] || continue
    if [[ "${{#dedup[@]}}" -eq 0 ]] || ! in_array "$item" "${{dedup[@]}}"; then
      dedup+=("$item")
    fi
  done
  if [[ "$_SP_DRY_RUN" -eq 1 ]]; then
    if [[ "${{#dedup[@]}}" -eq 0 ]]; then
      if [[ -e "$router_state_file" || -L "$router_state_file" ]]; then
        echo "[dry-run] rm -f $router_state_file"
      fi
    else
      echo "[dry-run] update $router_state_file (${{#dedup[@]}} entry(s))"
    fi
    return 0
  fi
  check_state_file "$router_state_file" || return 1
  if [[ "${{#dedup[@]}}" -eq 0 ]]; then
    rm -f "$router_state_file"
    return 0
  fi
  local tmp_state
  tmp_state="$(mktemp "${{router_state_file}}.XXXXXX")"
  printf '%s\n' "${{dedup[@]}}" > "$tmp_state"
  mv -f "$tmp_state" "$router_state_file"
}}

is_allowed_displaced_name() {{
  local cand="$1"
  local item
  for item in ${{_SP_REPLACES_SKILLS[@]+"${{_SP_REPLACES_SKILLS[@]}}"}} ${{_SP_ROUTER_NAMES[@]+"${{_SP_ROUTER_NAMES[@]}}"}} ${{_SP_TRACKED_ROUTERS[@]+"${{_SP_TRACKED_ROUTERS[@]}}"}}; do
    if [[ "$item" == "$cand" ]]; then
      return 0
    fi
  done
  return 1
}}

record_displaced() {{
  local state_file="$1"
  local name="$2"
  local raw_target="$3"
  local target
  normalize_path "$raw_target"
  target="$_SP_NORM_PATH"
  is_allowed_displaced_name "$name" || {{
    echo "error: invalid displaced skill name: $name" >&2
    return 1
  }}
  if [[ "$_SP_DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] record displaced $name -> $target in $state_file"
    return 0
  fi
  check_state_file "$state_file" || return 1
  local desired_line
  if [[ -n "$_SP_STOCK_ENV_NAME" ]]; then
    desired_line="${{name}}"$'\t'"${{target}}"$'\t'"${{_SP_STOCK_ENV_NAME}}"
  else
    desired_line="${{name}}"$'\t'"${{target}}"
  fi
  if [[ -f "$state_file" ]]; then
    local existing_line ex_name ex_target ex_env ex_extra found_match=0 need_rewrite=0
    while IFS= read -r existing_line || [[ -n "$existing_line" ]]; do
      [[ -n "$existing_line" ]] || continue
      ex_name=""
      ex_target=""
      ex_env=""
      ex_extra=""
      IFS=$'\t' read -r ex_name ex_target ex_env ex_extra <<< "$existing_line"
      if [[ -z "$ex_extra" && "$ex_name" == "$name" && -n "$ex_target" ]]; then
        normalize_path "$ex_target"
        if [[ "$_SP_NORM_PATH" == "$target" ]]; then
          if [[ "$found_match" -eq 0 ]]; then
            found_match=1
            if [[ "$ex_target" != "$target" || ( -n "$_SP_STOCK_ENV_NAME" && "$ex_env" != "$_SP_STOCK_ENV_NAME" && -z "$ex_env" ) ]]; then
              need_rewrite=1
            fi
          else
            need_rewrite=1
          fi
        fi
      fi
    done < "$state_file"
    if [[ "$found_match" -eq 1 && "$need_rewrite" -eq 0 ]]; then
      return 0
    fi
    if [[ "$found_match" -eq 1 && "$need_rewrite" -eq 1 ]]; then
      local tmp_up upgraded=0
      tmp_up="$(mktemp "${{state_file}}.XXXXXX")"
      while IFS= read -r existing_line || [[ -n "$existing_line" ]]; do
        [[ -n "$existing_line" ]] || continue
        ex_name=""
        ex_target=""
        ex_env=""
        ex_extra=""
        IFS=$'\t' read -r ex_name ex_target ex_env ex_extra <<< "$existing_line"
        if [[ -z "$ex_extra" && "$ex_name" == "$name" && -n "$ex_target" ]]; then
          normalize_path "$ex_target"
          if [[ "$_SP_NORM_PATH" == "$target" ]]; then
            if [[ "$upgraded" -eq 0 ]]; then
              printf '%s\n' "$desired_line" >> "$tmp_up"
              upgraded=1
            fi
            continue
          fi
        fi
        printf '%s\n' "$existing_line" >> "$tmp_up"
      done < "$state_file"
      mv -f "$tmp_up" "$state_file"
      return 0
    fi
  fi
  local tmp_state
  tmp_state="$(mktemp "${{state_file}}.XXXXXX")"
  if [[ -s "$state_file" ]]; then
    cat "$state_file" > "$tmp_state"
    if [[ "$(tail -c 1 "$state_file" | wc -l)" -eq 0 ]]; then
      printf '\n' >> "$tmp_state"
    fi
  fi
  printf '%s\n' "$desired_line" >> "$tmp_state"
  mv -f "$tmp_state" "$state_file"
}}

process_displaced_state() {{
  local d="$1"
  local state_file="$2"
  local mode="$3"
  _SP_UNRESTORED_DISPLACED_NAMES=()
  [[ -e "$state_file" || -L "$state_file" ]] || return 0
  check_state_file "$state_file" || exit 1
  local remaining_lines=()
  local seen_retained_keys=()
  local seen_retained_pos=()
  local seen_retained_explicit=()
  local raw_line name target norm_target norm_key retained_line found_idx match_idx is_explicit idx entry_env extra_col matched_root rec_stock cur_link norm_cur_link
  while IFS= read -r raw_line || [[ -n "$raw_line" ]]; do
    [[ -n "$raw_line" ]] || continue
    name=""
    target=""
    entry_env=""
    extra_col=""
    IFS=$'\t' read -r name target entry_env extra_col <<< "$raw_line"
    if [[ "$raw_line" != *$'\t'* || -z "$name" || -z "$target" || -n "$extra_col" ]] || ! is_valid_skill_slug "$name" || ( [[ -n "$entry_env" ]] && ! is_valid_env_name "$entry_env" ); then
      echo "warning: keeping invalid displaced entry in $state_file: $raw_line" >&2
      remaining_lines+=("$raw_line")
      continue
    fi
    normalize_path "$target"
    norm_target="$_SP_NORM_PATH"
    if [[ "$mode" == "unlisted" ]]; then
      if ( [[ "${{#_SP_REPLACES_SKILLS[@]}}" -gt 0 ]] && in_array "$name" "${{_SP_REPLACES_SKILLS[@]}}" ) || ( [[ "${{#_SP_ROUTER_NAMES[@]}}" -gt 0 ]] && in_array "$name" "${{_SP_ROUTER_NAMES[@]}}" ); then
        norm_key="${{name}}"$'\t'"${{norm_target}}"
        is_explicit=0
        if [[ -n "$entry_env" ]]; then
          retained_line="${{name}}"$'\t'"${{norm_target}}"$'\t'"${{entry_env}}"
          is_explicit=1
        elif [[ -n "$_SP_STOCK_ENV_NAME" ]] && matches_stock_root "$_SP_STOCK_SKILLS" "$name" "$norm_target"; then
          retained_line="${{name}}"$'\t'"${{norm_target}}"$'\t'"${{_SP_STOCK_ENV_NAME}}"
        else
          retained_line="${{name}}"$'\t'"${{norm_target}}"
        fi
        found_idx=""
        match_idx=""
        if [[ "${{#seen_retained_keys[@]}}" -gt 0 ]]; then
          for idx in "${{!seen_retained_keys[@]}}"; do
            if [[ "${{seen_retained_keys[$idx]}}" == "$norm_key" ]]; then
              match_idx="$idx"
              found_idx="${{seen_retained_pos[$idx]}}"
              break
            fi
          done
        fi
        if [[ -z "$found_idx" ]]; then
          seen_retained_keys+=("$norm_key")
          seen_retained_pos+=("${{#remaining_lines[@]}}")
          seen_retained_explicit+=("$is_explicit")
          remaining_lines+=("$retained_line")
        elif [[ "$is_explicit" -eq 1 && "${{seen_retained_explicit[$match_idx]}}" -eq 0 ]]; then
          remaining_lines[$found_idx]="$retained_line"
          seen_retained_explicit[$match_idx]=1
        elif [[ "$is_explicit" -eq 0 && "${{seen_retained_explicit[$match_idx]}}" -eq 0 && "$retained_line" == *$'\t'*$'\t'* && "${{remaining_lines[$found_idx]}}" != *$'\t'*$'\t'* ]]; then
          remaining_lines[$found_idx]="$retained_line"
        fi
        continue
      fi
    fi
    if [[ -L "$d/$name" ]]; then
      cur_link="$(readlink "$d/$name")"
      normalize_path "$cur_link"
      norm_cur_link="$_SP_NORM_PATH"
      if [[ "$norm_cur_link" == "$norm_target" ]]; then
        continue
      fi
    fi
    matched_root=0
    rec_stock=""
    if [[ -n "$_SP_CLI_STOCK_SKILLS" ]]; then
      if matches_stock_root "$_SP_CLI_STOCK_SKILLS" "$name" "$target"; then
        matched_root=1
      fi
    else
      if [[ -n "$entry_env" ]]; then
        rec_stock="${{!entry_env:-}}"
        if matches_stock_root "$rec_stock" "$name" "$target"; then
          matched_root=1
        fi
      fi
      if [[ "$matched_root" -eq 0 ]] && matches_stock_root "$_SP_STOCK_SKILLS" "$name" "$target"; then
        matched_root=1
      fi
      if [[ "$matched_root" -eq 0 ]] && matches_stock_root "$_SP_FALLBACK_STOCK_SKILLS" "$name" "$target"; then
        matched_root=1
      fi
    fi
    if [[ "$matched_root" -eq 0 ]]; then
      if [[ -n "$_SP_CLI_STOCK_SKILLS" ]]; then
        echo "warning: cannot restore displaced $d/$name (target does not match --stock-skills)" >&2
      elif [[ -n "$entry_env" ]]; then
        if [[ -n "$rec_stock" ]]; then
          echo "warning: cannot restore displaced $d/$name (target does not match $entry_env)" >&2
        elif [[ -n "$_SP_STOCK_SKILLS" ]]; then
          echo "warning: cannot restore displaced $d/$name ($entry_env is unset and target does not match $_SP_STOCK_ENV_NAME)" >&2
        elif [[ -n "$_SP_FALLBACK_STOCK_SKILLS" ]]; then
          echo "warning: cannot restore displaced $d/$name ($entry_env is unset and target does not match SKILLPACK_STOCK_SKILLS)" >&2
        else
          echo "warning: cannot restore displaced $d/$name ($entry_env is unset)" >&2
        fi
      elif [[ -n "$_SP_STOCK_SKILLS" ]]; then
        echo "warning: cannot restore displaced $d/$name (target does not match $_SP_STOCK_ENV_NAME)" >&2
      elif [[ -n "$_SP_FALLBACK_STOCK_SKILLS" ]]; then
        echo "warning: cannot restore displaced $d/$name (target does not match SKILLPACK_STOCK_SKILLS)" >&2
      elif [[ -n "$_SP_STOCK_ENV_NAME" ]]; then
        echo "warning: cannot restore displaced $d/$name ($_SP_STOCK_ENV_NAME is unset)" >&2
      else
        echo "warning: cannot restore displaced $d/$name (no stock skills root configured. Re-run with --stock-skills <dir> or SKILLPACK_STOCK_SKILLS=<dir>)" >&2
      fi
      remaining_lines+=("$raw_line")
      _SP_UNRESTORED_DISPLACED_NAMES+=("$name")
      continue
    fi
    if [[ ! -d "$norm_target" ]]; then
      echo "warning: cannot restore displaced $d/$name (missing target $norm_target)" >&2
      remaining_lines+=("$raw_line")
      _SP_UNRESTORED_DISPLACED_NAMES+=("$name")
      continue
    fi
    if [[ -e "$d/$name" || -L "$d/$name" ]]; then
      if [[ "$_SP_DRY_RUN" -eq 1 && "${{#_SP_PLANNED_REMOVALS[@]}}" -gt 0 ]] && in_array "$name" "${{_SP_PLANNED_REMOVALS[@]}}"; then
        run ln -sfn "$norm_target" "$d/$name"
        continue
      fi
      echo "warning: cannot restore displaced $d/$name (destination already exists)" >&2
      remaining_lines+=("$raw_line")
      _SP_UNRESTORED_DISPLACED_NAMES+=("$name")
      continue
    fi
    run ln -sfn "$norm_target" "$d/$name"
  done < "$state_file"
  if [[ "$_SP_DRY_RUN" -eq 0 ]]; then
    if [[ "${{#remaining_lines[@]}}" -eq 0 ]]; then
      rm -f "$state_file"
    else
      local tmp_state
      tmp_state="$(mktemp "${{state_file}}.XXXXXX")"
      printf '%s\n' "${{remaining_lines[@]}}" > "$tmp_state"
      mv -f "$tmp_state" "$state_file"
    fi
  elif [[ "${{#remaining_lines[@]}}" -eq 0 ]]; then
    echo "[dry-run] rm -f $state_file"
  else
    echo "[dry-run] preserve $state_file (${{#remaining_lines[@]}} unrestored entry(s))"
  fi
}}

if [[ "$_SP_UNINSTALL" -eq 1 ]]; then
  removed_count=0
  for d in "${{_SP_TARGET_DIRS[@]}}"; do
    [[ -d "$d" ]] || continue
    _SP_PLANNED_REMOVALS=()
    if [[ -L "$d/{skill_name}" && "$(readlink "$d/{skill_name}")" == "$_SP_MAIN_SKILL" ]]; then
      run rm -f "$d/{skill_name}"
      removed_count=$((removed_count + 1))
      if [[ "$_SP_DRY_RUN" -eq 1 ]]; then
        _SP_PLANNED_REMOVALS+=("{skill_name}")
      fi
    fi
    router_state_file="$d/$_SP_ROUTER_STATE_NAME"
    load_tracked_routers "$router_state_file" || exit 1
    discover_owned_routers "$d"
    uninstall_routers=()
    for r in ${{_SP_ROUTER_NAMES[@]+"${{_SP_ROUTER_NAMES[@]}}"}} ${{_SP_TRACKED_ROUTERS[@]+"${{_SP_TRACKED_ROUTERS[@]}}"}}; do
      if [[ "${{#uninstall_routers[@]}}" -eq 0 ]] || ! in_array "$r" "${{uninstall_routers[@]}}"; then
        uninstall_routers+=("$r")
      fi
    done
    for r in ${{uninstall_routers[@]+"${{uninstall_routers[@]}}"}}; do
      if [[ ! -L "$d/$r" && -d "$d/$r" && -L "$d/$r/SKILL.md" && "$(readlink "$d/$r/SKILL.md")" == "$_SP_ROUTERS_DIR/$r/SKILL.md" ]]; then
        run rm -f "$d/$r/SKILL.md"
        removed_count=$((removed_count + 1))
        if [[ "$_SP_DRY_RUN" -eq 1 ]]; then
          echo "[dry-run] rmdir $d/$r (if empty)"
          if router_dir_empty_after_unlink "$d/$r"; then
            _SP_PLANNED_REMOVALS+=("$r")
          fi
        else
          rmdir "$d/$r" 2>/dev/null || true
        fi
      fi
    done
    process_displaced_state "$d" "$d/$_SP_STATE_NAME" "all"
    keep_router_lines=()
    for r in ${{_SP_TRACKED_ROUTERS[@]+"${{_SP_TRACKED_ROUTERS[@]}}"}}; do
      if [[ "${{#_SP_UNRESTORED_DISPLACED_NAMES[@]}}" -gt 0 ]] && in_array "$r" "${{_SP_UNRESTORED_DISPLACED_NAMES[@]}}"; then
        keep_router_lines+=("$r")
      fi
    done
    for bad_r in ${{_SP_INVALID_ROUTER_LINES[@]+"${{_SP_INVALID_ROUTER_LINES[@]}}"}}; do
      keep_router_lines+=("$bad_r")
    done
    if [[ "${{#keep_router_lines[@]}}" -gt 0 || -e "$router_state_file" || -L "$router_state_file" ]]; then
      write_router_state "$router_state_file" ${{keep_router_lines[@]+"${{keep_router_lines[@]}}"}}
    fi
  done
  if [[ -L "$_SP_BIN_DIR/{cli_name}" && "$(readlink "$_SP_BIN_DIR/{cli_name}")" == "$_SP_MAIN_SKILL/scripts/{cli_name}" ]]; then
    run rm -f "$_SP_BIN_DIR/{cli_name}"
    removed_count=$((removed_count + 1))
  fi
  echo "Removed $removed_count owned {skill_name} link(s)."
  exit 0
fi

if [[ ! -f "$_SP_MAIN_SKILL/data/upstream.db" ]]; then
  echo "error: missing $_SP_MAIN_SKILL/data/upstream.db" >&2
  exit 1
fi

if [[ "${{#_SP_REPLACES_SKILLS[@]}}" -gt 0 && -z "$_SP_STOCK_SKILLS" ]]; then
  echo "notice: {stock_env_label} is unset. Skipping stock skill displacement." >&2
fi

for d in "${{_SP_TARGET_DIRS[@]}}"; do
  [[ -d "$d" ]] || continue
  check_state_file "$d/$_SP_STATE_NAME" || exit 1
  check_state_file "$d/$_SP_ROUTER_STATE_NAME" || exit 1
done

if [[ -e "$_SP_BIN_DIR/{cli_name}" && ! -L "$_SP_BIN_DIR/{cli_name}" ]]; then
  echo "error: refusing to overwrite non-symlink $_SP_BIN_DIR/{cli_name}" >&2
  exit 1
fi
if [[ -L "$_SP_BIN_DIR/{cli_name}" && "$(readlink "$_SP_BIN_DIR/{cli_name}")" != "$_SP_MAIN_SKILL/scripts/{cli_name}" ]]; then
  echo "error: refusing to overwrite foreign symlink $_SP_BIN_DIR/{cli_name}" >&2
  exit 1
fi

run mkdir -p "$_SP_BIN_DIR"
run ln -sfn "$_SP_MAIN_SKILL/scripts/{cli_name}" "$_SP_BIN_DIR/{cli_name}"

linked_dirs=0
for d in "${{_SP_TARGET_DIRS[@]}}"; do
  parent="$(dirname "$d")"
  if [[ "$d" == "${{HOME}}/.agents/skills" || -d "$parent" ]]; then
    run mkdir -p "$d"
    if [[ -e "$d/{skill_name}" && ! -L "$d/{skill_name}" ]]; then
      echo "warning: skipping $d/{skill_name} (existing non-symlink)" >&2
      continue
    fi
    if [[ -L "$d/{skill_name}" && "$(readlink "$d/{skill_name}")" != "$_SP_MAIN_SKILL" ]]; then
      core_link_target="$(readlink "$d/{skill_name}")"
      if ! ( [[ -n "$_SP_STOCK_SKILLS" ]] && [[ "${{#_SP_REPLACES_SKILLS[@]}}" -gt 0 ]] && in_array "{skill_name}" "${{_SP_REPLACES_SKILLS[@]}}" && matches_stock_root "$_SP_STOCK_SKILLS" "{skill_name}" "$core_link_target" ); then
        echo "warning: skipping $d/{skill_name} (points elsewhere)" >&2
        continue
      fi
    fi
    state_file="$d/$_SP_STATE_NAME"
    router_state_file="$d/$_SP_ROUTER_STATE_NAME"
    load_tracked_routers "$router_state_file" || exit 1
    discover_owned_routers "$d"
    _SP_PLANNED_REMOVALS=()
    removed_routers=()
    for old_r in ${{_SP_TRACKED_ROUTERS[@]+"${{_SP_TRACKED_ROUTERS[@]}}"}}; do
      if [[ "${{#_SP_ROUTER_NAMES[@]}}" -gt 0 ]] && in_array "$old_r" "${{_SP_ROUTER_NAMES[@]}}"; then
        continue
      fi
      if [[ ! -L "$d/$old_r" && -d "$d/$old_r" && -L "$d/$old_r/SKILL.md" && "$(readlink "$d/$old_r/SKILL.md")" == "$_SP_ROUTERS_DIR/$old_r/SKILL.md" ]]; then
        run rm -f "$d/$old_r/SKILL.md"
        if [[ "$_SP_DRY_RUN" -eq 1 ]]; then
          echo "[dry-run] rmdir $d/$old_r (if empty)"
          if router_dir_empty_after_unlink "$d/$old_r"; then
            _SP_PLANNED_REMOVALS+=("$old_r")
          fi
        else
          rmdir "$d/$old_r" 2>/dev/null || true
        fi
      fi
      if [[ "${{#_SP_REPLACES_SKILLS[@]}}" -eq 0 ]] || ! in_array "$old_r" "${{_SP_REPLACES_SKILLS[@]}}"; then
        removed_routers+=("$old_r")
      fi
    done
    process_displaced_state "$d" "$state_file" "unlisted"
    if [[ -n "$_SP_STOCK_SKILLS" ]]; then
      for s in ${{_SP_REPLACES_SKILLS[@]+"${{_SP_REPLACES_SKILLS[@]}}"}}; do
        if [[ -L "$d/$s" ]]; then
          link_target="$(readlink "$d/$s")"
          if matches_stock_root "$_SP_STOCK_SKILLS" "$s" "$link_target"; then
            record_displaced "$state_file" "$s" "$link_target"
            run rm -f "$d/$s"
          fi
        fi
      done
    fi
    run ln -sfn "$_SP_MAIN_SKILL" "$d/{skill_name}"
    next_tracked_routers=()
    for r in ${{_SP_ROUTER_NAMES[@]+"${{_SP_ROUTER_NAMES[@]}}"}}; do
      if [[ -L "$d/$r" ]]; then
        link_target="$(readlink "$d/$r")"
        if [[ -n "$_SP_STOCK_SKILLS" ]] && matches_stock_root "$_SP_STOCK_SKILLS" "$r" "$link_target"; then
          record_displaced "$state_file" "$r" "$link_target"
          run rm -f "$d/$r"
        else
          echo "warning: skipping router $d/$r (existing symlink)" >&2
          continue
        fi
      elif [[ -e "$d/$r" && ! -d "$d/$r" ]]; then
        echo "warning: skipping router $d/$r (non-directory exists)" >&2
        continue
      elif [[ -e "$d/$r/SKILL.md" || -L "$d/$r/SKILL.md" ]]; then
        if [[ ! -L "$d/$r/SKILL.md" || "$(readlink "$d/$r/SKILL.md")" != "$_SP_ROUTERS_DIR/$r/SKILL.md" ]]; then
          echo "warning: skipping router $d/$r (existing user SKILL.md)" >&2
          continue
        fi
      fi
      run mkdir -p "$d/$r"
      run ln -sfn "$_SP_ROUTERS_DIR/$r/SKILL.md" "$d/$r/SKILL.md"
      next_tracked_routers+=("$r")
    done
    for kept_r in ${{_SP_UNRESTORED_DISPLACED_NAMES[@]+"${{_SP_UNRESTORED_DISPLACED_NAMES[@]}}"}}; do
      if [[ "${{#removed_routers[@]}}" -gt 0 ]] && in_array "$kept_r" "${{removed_routers[@]}}"; then
        next_tracked_routers+=("$kept_r")
      fi
    done
    for bad_r in ${{_SP_INVALID_ROUTER_LINES[@]+"${{_SP_INVALID_ROUTER_LINES[@]}}"}}; do
      next_tracked_routers+=("$bad_r")
    done
    if [[ "${{#next_tracked_routers[@]}}" -gt 0 || -e "$router_state_file" || -L "$router_state_file" ]]; then
      write_router_state "$router_state_file" ${{next_tracked_routers[@]+"${{next_tracked_routers[@]}}"}}
    fi
    linked_dirs=$((linked_dirs + 1))
  fi
done

if [[ "$_SP_DRY_RUN" -eq 0 ]]; then
  if ! _sp_reg_err="$("$_SP_MAIN_SKILL/scripts/{cli_name}" register-pack 2>&1 >/dev/null)"; then
    echo "warning: register-pack failed (${{_sp_reg_err:-exit $?}})" >&2
  fi
fi

echo "Installed {skill_name} + ${{#_SP_ROUTER_NAMES[@]}} router(s) into $linked_dirs harness dir(s) and $_SP_BIN_DIR/{cli_name}."
"""


def _preflight_dir(path):
    if path.is_symlink():
        raise ValueError(f"refusing symlink directory: {path}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"expected directory, found non-directory: {path}")


def _preflight_file(path):
    if path.is_symlink():
        raise ValueError(f"refusing symlink target file: {path}")
    if path.exists() and not path.is_file():
        raise ValueError(f"expected regular file target, found non-regular entry: {path}")


def _write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _render_engine_text(pack):
    text = ENGINE_SRC.read_text(encoding="utf-8")
    scout_sha = ""
    for asset in pack.get("assets") or ():
        if asset.get("skill") == "luddite-scout" and asset.get("filename") == "scout":
            scout_sha = asset.get("sha256") or ""
            break
    local_dir_name = pack.get("local_dir_name") or pack["skill_name"]
    env_prefix = _cli_var(pack)
    cli_name = pack["cli_name"]
    pack_id = build_upstream.derive_pack_id(pack)
    pack_name = pack["display_name"]
    upstream_repo = pack.get("upstream_repo") or ""
    expected_routers_json = json.dumps(
        [pack["skill_name"]] + [r["name"] for r in (pack.get("routers") or ())]
    )
    replacements = {
        'PINNED_SCOUT_SHA256 = ""': f'PINNED_SCOUT_SHA256 = "{scout_sha}"',
        'DEFAULT_LOCAL_DIR_NAME = ""': f'DEFAULT_LOCAL_DIR_NAME = "{local_dir_name}"',
        'DEFAULT_ENV_PREFIX = ""': f'DEFAULT_ENV_PREFIX = "{env_prefix}"',
        'DEFAULT_CLI_NAME = ""': f'DEFAULT_CLI_NAME = "{cli_name}"',
        'DEFAULT_PACK_ID = ""': f'DEFAULT_PACK_ID = {repr(pack_id)}',
        'DEFAULT_PACK_NAME = ""': f'DEFAULT_PACK_NAME = {repr(pack_name)}',
        'DEFAULT_UPSTREAM_REPO = ""': f'DEFAULT_UPSTREAM_REPO = {repr(upstream_repo)}',
        'DEFAULT_EXPECTED_ROUTERS_JSON = "[]"': f'DEFAULT_EXPECTED_ROUTERS_JSON = {repr(expected_routers_json)}',
    }
    pattern = re.compile(
        "^(" + "|".join(re.escape(k) for k in replacements) + ")$",
        flags=re.MULTILINE,
    )
    seen_counts = {k: 0 for k in replacements}

    def _sub_placeholder(match):
        needle = match.group(1)
        seen_counts[needle] += 1
        return replacements[needle]

    rendered = pattern.sub(_sub_placeholder, text)
    for needle, count in seen_counts.items():
        if count != 1:
            raise RuntimeError(
                f"expected 1 engine placeholder {needle!r} in {ENGINE_SRC}, found {count}"
            )
    return rendered


def _load_manifest_data(manifest_path):
    if not manifest_path.exists() or manifest_path.is_symlink():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _build_config_compatible(prev_cfg, pack, pack_path, upstream_db_path=None):
    if not isinstance(prev_cfg, dict):
        return False
    builder = prev_cfg.get("builder")
    if not isinstance(builder, str) or not builder:
        return False
    exp_id = build_upstream.derive_pack_id(pack)
    exp_product = pack.get("product")
    exp_skill = pack.get("skill_name")
    exp_cli = pack.get("cli_name")

    prev_pack = prev_cfg.get("pack")
    inline_match = False
    if isinstance(prev_pack, dict):
        if (
            build_upstream.derive_pack_id(prev_pack) != exp_id
            or prev_pack.get("product") != exp_product
            or prev_pack.get("skill_name") != exp_skill
            or prev_pack.get("cli_name") != exp_cli
        ):
            return False
        inline_match = True

    prev_pack_path = prev_cfg.get("pack_path")
    path_match = False
    if pack_path is not None and isinstance(prev_pack_path, str) and prev_pack_path:
        try:
            path_match = Path(prev_pack_path).resolve() == Path(pack_path).resolve()
        except OSError:
            return False

    if not path_match and not inline_match:
        return False

    if upstream_db_path is not None:
        up_p = Path(upstream_db_path)
        if up_p.is_symlink():
            return False
        conn = None
        try:
            uri = f"file:{urllib.parse.quote(str(up_p.resolve()), safe='/')}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True)
            rows = conn.execute(
                "SELECT key, value FROM meta WHERE key IN ('pack_id', 'product', 'skill_name', 'cli_name')"
            ).fetchall()
            meta = {k: v for k, v in rows}
        except (sqlite3.Error, OSError):
            return False
        finally:
            if conn is not None:
                conn.close()
        if (
            meta.get("pack_id") != exp_id
            or meta.get("product") != exp_product
            or meta.get("skill_name") != exp_skill
            or meta.get("cli_name") != exp_cli
        ):
            return False

    return True


def _load_manifest_routers(manifest_path):
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"warning: ignoring unreadable pack manifest {manifest_path}: {exc}", file=sys.stderr)
        return {}
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not isinstance(data.get("routers"), dict):
        print(f"warning: ignoring invalid pack manifest {manifest_path}", file=sys.stderr)
        return {}
    out = {}
    for rname, digest in data["routers"].items():
        if (
            isinstance(rname, str)
            and build_upstream.SLUG_RE.fullmatch(rname)
            and isinstance(digest, str)
            and build_upstream.SHA256_RE.fullmatch(digest)
        ):
            out[rname] = digest
    return out


def render_pack(
    pack,
    out_dir,
    *,
    build_db=False,
    corpus_path=None,
    categories_path=None,
    skills_dirs=(),
    pack_dir=None,
    pack_path=None,
    git_commit=None,
):
    validate_pack(pack)
    out_dir = Path(out_dir)
    if out_dir.is_symlink():
        raise ValueError(f"refusing symlink output directory: {out_dir}")
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"output path is not a directory: {out_dir}")
    skills_dirs = list(skills_dirs or ())

    skill_name = pack["skill_name"]
    cli_name = pack["cli_name"]

    core_text = render_core_skill(pack)
    lint_no_banned_punctuation(_mask_dispatch_commands(core_text), f"{skill_name}/SKILL.md")
    total_fm = frontmatter_bytes(core_text)

    router_texts = {}
    for router in pack.get("routers") or ():
        rtext = render_router_skill(router, pack)
        lint_no_banned_punctuation(rtext, f"routers/{router['name']}/SKILL.md")
        total_fm += frontmatter_bytes(rtext)
        router_texts[router["name"]] = rtext

    budget = pack.get("frontmatter_budget_bytes")
    if budget is not None:
        budget = int(budget)
        if total_fm > budget:
            raise ValueError(
                f"combined frontmatter size {total_fm} bytes exceeds budget {budget} bytes"
            )

    engine_text = _render_engine_text(pack)
    installer_text = render_installer(pack)

    # Preflight all destination directories and files before staging or writing.
    skill_dir = out_dir / skill_name
    scripts_dir = skill_dir / "scripts"
    routers_dir = out_dir / "routers"
    data_dir = skill_dir / "data"
    _preflight_dir(skill_dir)
    _preflight_dir(scripts_dir)
    manifest_path = out_dir / MANIFEST_NAME
    _preflight_file(skill_dir / "SKILL.md")
    _preflight_file(scripts_dir / cli_name)
    _preflight_file(out_dir / "install.sh")
    _preflight_file(manifest_path)
    prev_manifest = _load_manifest_data(manifest_path)
    prev_routers = _load_manifest_routers(manifest_path)
    if router_texts:
        _preflight_dir(routers_dir)
        for rname in router_texts:
            rdir = routers_dir / rname
            _preflight_dir(rdir)
            _preflight_file(rdir / "SKILL.md")
    if build_db:
        _preflight_dir(data_dir)
        _preflight_file(data_dir / "upstream.db")
        _preflight_file(out_dir / "build_upstream.py")

    out_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(dir=out_dir.parent, prefix=f".{out_dir.name}.stage."))
    db_summary = None
    keep_stage_dir = False
    try:
        stage_skill = stage_dir / skill_name
        _write_text(stage_skill / "SKILL.md", core_text)

        stage_cli = stage_skill / "scripts" / cli_name
        _write_text(stage_cli, engine_text)
        os.chmod(stage_cli, 0o755)

        for rname, rtext in router_texts.items():
            _write_text(stage_dir / "routers" / rname / "SKILL.md", rtext)

        stage_inst = stage_dir / "install.sh"
        _write_text(stage_inst, installer_text)
        os.chmod(stage_inst, 0o755)

        stage_manifest = stage_dir / MANIFEST_NAME
        manifest_payload = {
            "schema_version": 1,
            "routers": {
                rname: hashlib.sha256(rtext.encode("utf-8")).hexdigest()
                for rname, rtext in sorted(router_texts.items())
            },
        }
        refresh_builder = False
        if build_db:
            builder_src = Path(build_upstream.__file__).resolve()
            stage_builder = stage_dir / "build_upstream.py"
            _write_text(stage_builder, builder_src.read_text(encoding="utf-8"))
            os.chmod(stage_builder, 0o644)
            refresh_builder = True
            manifest_payload["build_config"] = {
                "builder": str((out_dir / "build_upstream.py").resolve()),
                "pack_path": str(Path(pack_path).resolve()) if pack_path is not None else None,
                "pack": None if pack_path is not None else pack,
                "corpus": str(Path(corpus_path).resolve()) if corpus_path is not None else None,
                "categories": str(Path(categories_path).resolve()) if categories_path is not None else None,
                "skills_dirs": [str(Path(s).resolve()) for s in skills_dirs],
                "pack_dir": str(Path(pack_dir).resolve()) if pack_dir is not None else None,
            }
        elif (data_dir / "upstream.db").is_file() and isinstance(prev_manifest, dict) and "build_config" in prev_manifest:
            prev_cfg = prev_manifest.get("build_config")
            if _build_config_compatible(prev_cfg, pack, pack_path, upstream_db_path=data_dir / "upstream.db"):
                _preflight_file(out_dir / "build_upstream.py")
                builder_src = Path(build_upstream.__file__).resolve()
                stage_builder = stage_dir / "build_upstream.py"
                _write_text(stage_builder, builder_src.read_text(encoding="utf-8"))
                os.chmod(stage_builder, 0o644)
                refresh_builder = True
                refreshed_cfg = dict(prev_cfg)
                refreshed_cfg["builder"] = str((out_dir / "build_upstream.py").resolve())
                if pack_path is None:
                    refreshed_cfg["pack_path"] = None
                    refreshed_cfg["pack"] = pack
                else:
                    refreshed_cfg["pack_path"] = str(Path(pack_path).resolve())
                    refreshed_cfg["pack"] = None
                if pack_dir is not None:
                    refreshed_cfg["pack_dir"] = str(Path(pack_dir).resolve())
                if corpus_path is not None:
                    refreshed_cfg["corpus"] = str(Path(corpus_path).resolve())
                if categories_path is not None:
                    refreshed_cfg["categories"] = str(Path(categories_path).resolve())
                if skills_dirs:
                    refreshed_cfg["skills_dirs"] = [str(Path(s).resolve()) for s in skills_dirs]
                manifest_payload["build_config"] = refreshed_cfg
            else:
                print(
                    f"warning: discarding incompatible build_config in {manifest_path}; "
                    "re-render with --build-db to update upstream.db.",
                    file=sys.stderr,
                )
        _write_text(stage_manifest, json.dumps(manifest_payload, indent=2) + "\n")

        if build_db:
            stage_db = stage_skill / "data" / "upstream.db"
            db_summary = build_upstream.build(
                corpus_path,
                categories_path,
                stage_db,
                skills_dirs=skills_dirs,
                pack=pack,
                pack_dir=pack_dir,
                git_commit=git_commit,
            )

        # Publish staged files transactionally into out_dir with rollback on any error.
        backup_dir = stage_dir / ".backup"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backups = []
        created_new = []
        created_dirs = []

        def ensure_dir(path):
            missing = []
            cur = path
            while cur != out_dir.parent and not cur.exists():
                missing.append(cur)
                cur = cur.parent
            for d in reversed(missing):
                d.mkdir(exist_ok=True)
                created_dirs.append(d)

        def publish_file(staged, final):
            ensure_dir(final.parent)
            if final.exists():
                bkp = backup_dir / f"bkp-{len(backups)}"
                try:
                    os.link(final, bkp)
                except OSError:
                    shutil.copy2(final, bkp)
                backups.append((bkp, final))
            else:
                created_new.append(final)
            os.replace(staged, final)

        stale_router_entries = []
        if routers_dir.is_dir() and not routers_dir.is_symlink():
            for rname, expected_sha in sorted(prev_routers.items()):
                if rname in router_texts:
                    continue
                child = routers_dir / rname
                if child.is_symlink() or not child.is_dir():
                    continue
                stale_md = child / "SKILL.md"
                if stale_md.is_file() and not stale_md.is_symlink():
                    actual_sha = hashlib.sha256(stale_md.read_bytes()).hexdigest()
                    if actual_sha == expected_sha:
                        stale_router_entries.append((stale_md, child))
                    else:
                        print(
                            f"warning: preserving modified router file {stale_md} (checksum differs from manifest)",
                            file=sys.stderr,
                        )

        try:
            publish_file(stage_skill / "SKILL.md", skill_dir / "SKILL.md")
            publish_file(stage_cli, scripts_dir / cli_name)
            for rname in router_texts:
                publish_file(stage_dir / "routers" / rname / "SKILL.md", routers_dir / rname / "SKILL.md")
            for stale_md, stale_dir in stale_router_entries:
                bkp = backup_dir / f"bkp-{len(backups)}"
                try:
                    os.link(stale_md, bkp)
                except OSError:
                    shutil.copy2(stale_md, bkp)
                backups.append((bkp, stale_md))
                stale_md.unlink()
                try:
                    stale_dir.rmdir()
                except OSError:
                    pass
            if not router_texts and routers_dir.is_dir() and not routers_dir.is_symlink():
                try:
                    routers_dir.rmdir()
                except OSError:
                    pass
            publish_file(stage_manifest, manifest_path)
            publish_file(stage_inst, out_dir / "install.sh")
            if refresh_builder:
                publish_file(stage_dir / "build_upstream.py", out_dir / "build_upstream.py")
            if db_summary is not None:
                db_out = data_dir / "upstream.db"
                publish_file(stage_skill / "data" / "upstream.db", db_out)
                db_summary["out"] = str(db_out)
        except BaseException:
            keep_stage_dir = True
            rollback_failed = False
            for path in reversed(created_new):
                try:
                    if path.exists():
                        path.unlink()
                except OSError as rm_exc:
                    rollback_failed = True
                    print(f"error: failed to remove partial file {path}: {rm_exc}", file=sys.stderr)
            for bkp, final in reversed(backups):
                try:
                    if bkp.exists():
                        final.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(bkp, final)
                except OSError as rest_exc:
                    rollback_failed = True
                    print(f"error: failed to restore backup {bkp} -> {final}: {rest_exc}", file=sys.stderr)
            for d in reversed(created_dirs):
                try:
                    d.rmdir()
                except OSError:
                    pass
            if not rollback_failed:
                keep_stage_dir = False
            raise
    finally:
        if keep_stage_dir:
            print(f"warning: preserving unrecovered backups under {stage_dir / '.backup'}", file=sys.stderr)
        else:
            shutil.rmtree(stage_dir, ignore_errors=True)

    return {
        "out_dir": str(out_dir),
        "skill_name": skill_name,
        "cli_name": cli_name,
        "router_count": len(router_texts),
        "frontmatter_bytes": total_fm,
        "db_summary": db_summary,
    }


def main():
    ap = argparse.ArgumentParser(description="Render an opinionated-* skill pack from pack.json.")
    ap.add_argument("--pack", type=Path, required=True, help="Path to pack.json.")
    ap.add_argument("--out", type=Path, required=True, help="Target pack output directory.")
    ap.add_argument("--build-db", action="store_true", help="Also build upstream.db into <out>/<skill_name>/data/upstream.db.")
    ap.add_argument("--corpus", type=Path, default=None, help="Path to problems.jsonl (with --build-db).")
    ap.add_argument("--categories", type=Path, default=None, help="Path to categories.json (with --build-db).")
    ap.add_argument("--skills-dir", type=Path, action="append", default=[], help="Skill dir to index (repeatable).")
    ap.add_argument("--git-commit", default=None, help="Override git_commit recorded in upstream.db meta (with --build-db).")
    args = ap.parse_args()

    pack_path = args.pack.resolve()
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    summary = render_pack(
        pack,
        args.out,
        build_db=args.build_db,
        corpus_path=args.corpus,
        categories_path=args.categories,
        skills_dirs=args.skills_dir,
        pack_dir=pack_path.parent,
        pack_path=pack_path,
        git_commit=args.git_commit,
    )
    print(
        f"rendered {summary['skill_name']} (cli={summary['cli_name']}, "
        f"routers={summary['router_count']}, frontmatter={summary['frontmatter_bytes']} B) -> {summary['out_dir']}"
    )
    if summary["db_summary"]:
        db = summary["db_summary"]
        print(
            f"built {db['out']} ({db['size_bytes']:,} bytes): "
            f"{db['problems']} corpus records, {db['skills']} skills, {db['assets']} assets"
        )


if __name__ == "__main__":
    main()
