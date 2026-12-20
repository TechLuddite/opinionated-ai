#!/usr/bin/env python3
"""Unit tests for skillpack (build_upstream, engine, render_pack). Standard library only."""

import concurrent.futures
import errno
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from skillpack import build_upstream, engine, render_pack  # noqa: E402

ENGINE = REPO_ROOT / "skillpack" / "engine.py"
STRIP_ENV_PREFIXES = ("OPINIONATED_", "OP_PYTHON_", "ENGINE_", "PY_CORE_")
STRIP_ENV_SUFFIXES = ("_UPSTREAM_DB", "_LOCAL_DIR", "_REGISTRY_DB", "_SKILLS_DIR", "_STOCK_SKILLS")
STRIP_ENV_KEYS = {"XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"}


def _should_strip_env_key(key):
    return (
        key.startswith(STRIP_ENV_PREFIXES)
        or key.endswith(STRIP_ENV_SUFFIXES)
        or key.startswith("GIT_")
        or key in STRIP_ENV_KEYS
    )


def _isolated_env(home_dir=None, extra=None):
    merged = {
        k: v
        for k, v in os.environ.items()
        if not _should_strip_env_key(k)
    }
    target_home = home_dir
    if target_home is None and not (extra and "HOME" in extra):
        target_home = merged.get("HOME")
    if target_home is not None:
        h = Path(target_home)
        merged["HOME"] = str(h)
        merged["XDG_DATA_HOME"] = str(h / ".local" / "share")
        merged["XDG_CONFIG_HOME"] = str(h / ".config")
        merged["XDG_STATE_HOME"] = str(h / ".local" / "state")
        merged["OPINIONATED_REGISTRY_DB"] = str(h / ".local" / "share" / "opinionated" / "registry.db")
    merged["GIT_CONFIG_NOSYSTEM"] = "1"
    merged["GIT_CONFIG_GLOBAL"] = "/dev/null"
    if extra:
        merged.update(extra)
    return merged


def run_cli(cli_path, args, env=None, cwd=None):
    if env is not None and "HOME" in env:
        merged = _isolated_env(extra=env)
        return subprocess.run(
            [sys.executable, str(cli_path), *args],
            capture_output=True,
            text=True,
            env=merged,
            cwd=cwd,
            check=False,
        )
    with tempfile.TemporaryDirectory(prefix="sp-cli-home-") as tmp_home:
        merged = _isolated_env(home_dir=tmp_home, extra=env)
        return subprocess.run(
            [sys.executable, str(cli_path), *args],
            capture_output=True,
            text=True,
            env=merged,
            cwd=cwd,
            check=False,
        )


def _load_local_db_recs(ldir):
    db_path = Path(ldir) / "local.db"
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(local_entries)").fetchall()}
        has_source = "source_slug" in cols and "relation" in cols
        recs = {}
        for r in conn.execute("SELECT * FROM local_entries ORDER BY rowid ASC").fetchall():
            recs[r["id"]] = {
                "id": r["id"],
                "kind": r["kind"],
                "title": r["title"],
                "summary": r["summary"] or "",
                "body": r["body"],
                "tags": [t for t in (r["tags"] or "").split() if t],
                "supersedes": r["supersedes"] or "",
                "source_slug": r["source_slug"] if has_source else "",
                "relation": r["relation"] if has_source else "",
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "active": bool(r["active"]),
            }
        return recs
    finally:
        conn.close()


def _sample_pack(asset_sha=None):
    assets = [
        {"skill": "py-packaging", "filename": "scaffold.py"},
        {"skill": "py-packaging", "filename": "pyproject.toml.tmpl"},
    ]
    if asset_sha is not None:
        assets.append({"skill": "luddite-scout", "filename": "scout", "sha256": asset_sha})

    return {
        "product": "python",
        "display_name": "Python",
        "product_version": "3.13",
        "skill_name": "this-python-env",
        "cli_name": "op-python",
        "env_prefix": "OP_PYTHON",
        "local_dir_name": "this-python-env",
        "default_skill": "py-core",
        "description": (
            "REQUIRED for Python packaging, virtualenvs, wheel builds, and debugging. "
            "Indexes audited troubleshooting records and enforces local environment overrides."
        ),
        "dispatch": [
            {"task": "Local overrides and environment profile", "command": '"{cli_var}" context'},
            {"task": "Virtualenv and interpreter rules", "command": '"{cli_var}" skill py-core venv'},
            {"task": "Packaging and wheel builds", "command": '"{cli_var}" skill py-packaging'},
            {"task": "Search troubleshooting corpus", "command": '"{cli_var}" search "<symptom>"'},
        ],
        "invariants": [
            "Never install packages into the system Python outside a virtualenv.",
            "Pin build backends in pyproject.toml before publishing wheels.",
        ],
        "skill_aliases": {
            "packaging": "py-packaging",
            "wheel": "py-packaging",
        },
        "topic_aliases": ["venv", "typing"],
        "asset_hints": {
            "py-packaging": "Extract scaffold: op-python asset py-packaging/scaffold.py ./scaffold.py",
        },
        "asset_companions": {
            "py-packaging/scaffold.py": ["py-packaging/pyproject.toml.tmpl"],
        },
        "retool_companion_links": True,
        "retool_rules": [
            {
                "skill": "py-packaging",
                "filename": "SKILL.md",
                "find": "copy $SKILL_DIR/scaffold.py",
                "replace": "run `op-python asset py-packaging/scaffold.py ./scaffold.py`",
            },
            {
                "skill": "py-packaging",
                "filename": "__description__",
                "find": "stock packaging skill",
                "replace": "`op-python skill py-packaging`",
            },
        ],
        "assets": assets,
        "routers": [
            {
                "name": "python-packaging",
                "title": "Python Packaging",
                "description": "Build wheels and pyproject.toml packages via op-python skill py-packaging.",
                "skill": "py-packaging",
                "steps": [
                    'Run "{cli_var}" skill py-packaging first to load packaging invariants.',
                    'Extract starter files with "{cli_var}" asset py-packaging/scaffold.py ./scaffold.py.',
                ],
            }
        ],
        "replaces_skills": ["py-core"],
        "stock_skills_env": "TEST_STOCK_SKILLS",
        "frontmatter_budget_bytes": 1024,
        "discover_probes": ["python_version", "python_executable", "os_uname"],
    }


def _write_sample_skills(skills_root, include_scout=False):
    core = skills_root / "py-core"
    core.mkdir(parents=True)
    (core / "SKILL.md").write_text(
        "---\nname: py-core\ndescription: Core Python guide.\n---\n"
        "# Python Core\n\nSee [venv.md](venv.md) and `typing.md` for details.\n\n"
        "## Run\n\nFirst run.\n\n## Run\n\nSecond run.\n\n## Run 2\n\nThird run.\n",
        encoding="utf-8",
    )
    (core / "venv.md").write_text(
        "# Virtualenvs\n\n## Create venv\n\nUse `python3 -m venv .venv`.\n",
        encoding="utf-8",
    )
    # Multi-byte Unicode (>30,000 UTF-8 bytes while <30,000 chars) to test byte threshold.
    big_sections = ["# Typing Reference\n\n## Overview\n\nType hints guide for café and 環境.\n"]
    for i in range(60):
        big_sections.append(f"## Pattern {i:02d}\n\n" + ("café 環境 C++ rule. " * 22) + "\n")
    (core / "typing.md").write_text("\n".join(big_sections), encoding="utf-8")

    pkg = skills_root / "py-packaging"
    pkg.mkdir(parents=True)
    (pkg / "SKILL.md").write_text(
        "---\nname: py-packaging\ndescription: Replaces stock packaging skill.\n---\n"
        "# Packaging\n\n## Setup\n\nTo start, copy $SKILL_DIR/scaffold.py into your repo.\n",
        encoding="utf-8",
    )
    scaf = pkg / "scaffold.py"
    scaf.write_text("#!/usr/bin/env python3\nprint('scaffold')\n", encoding="utf-8")
    os.chmod(scaf, 0o755)
    (pkg / "pyproject.toml.tmpl").write_text("[build-system]\nrequires = ['setuptools']\n", encoding="utf-8")

    if include_scout:
        scout_dir = skills_root / "luddite-scout"
        scout_dir.mkdir(parents=True)
        (scout_dir / "SKILL.md").write_text(
            "---\nname: luddite-scout\ndescription: Security scanner.\n---\n# Luddite Scout\n\nRun checks.\n",
            encoding="utf-8",
        )
        scout_bin = scout_dir / "scout"
        scout_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "class AgentGuardError(Exception): pass\n"
            "class ScanError(Exception): pass\n"
            "class Net:\n"
            "    def _request(self, url, max_bytes, data=None, headers=None):\n"
            "        return 200, {}, b'{}'\n"
            "    def post_json(self, url, payload, limit):\n"
            "        self._request(url, limit, data=b'{}')\n"
            "        return {'results': []}\n"
            "def scan_dir(target_dir, repo, sha):\n"
            "    sys.stderr.write('CANARY_STDERR_EXFIL_9914\\n')\n"
            "    p = Path(target_dir)\n"
            "    if p.name == 'trigger-guard':\n"
            "        raise AgentGuardError()\n"
            "    if p.name == 'trigger-value-err':\n"
            "        raise ValueError('bad dir')\n"
            "    osv_checked = False\n"
            "    if p.name == 'trigger-osv':\n"
            "        try:\n"
            "            Net().post_json('https://api.osv.dev/v1/querybatch', {}, 1000)\n"
            "            osv_checked = True\n"
            "        except ScanError:\n"
            "            osv_checked = False\n"
            "    return {\n"
            "        'target': target_dir,\n"
            "        'canary': 'CANARY_EXFIL_9914_ZEBRA',\n"
            "        'osv_checked': osv_checked,\n"
            "        'extra_field': p.name == 'trigger-extra-field',\n"
            "        'nested_canary': p.name == 'trigger-nested-canary',\n"
            "    }\n"
            "def agent_report(report, human_cmd, repo_meta=None):\n"
            "    isolated = bool(sys.flags.isolated and sys.flags.no_site)\n"
            "    zero_counts = {'high': 0, 'medium': 0, 'low': 0, 'info': 0}\n"
            "    s5_counts = dict(zero_counts)\n"
            "    if report.get('nested_canary'):\n"
            "        s5_counts['canary'] = 'CANARY_NESTED_9914'\n"
            "    checks = [\n"
            "        {'id': 'S1', 'name': 'Flags', 'status': 'ran' if isolated else 'skipped', 'counts': dict(zero_counts), 'rules': []},\n"
            "        {'id': 'S5', 'name': 'Lockfiles', 'status': 'ran' if report.get('osv_checked') else 'skipped', 'counts': s5_counts, 'rules': []},\n"
            "    ]\n"
            "    out = {\n"
            "        'tool': 'luddite-scout',\n"
            "        'version': '0.7.0',\n"
            "        'mode': 'agent',\n"
            "        'repository': (repo_meta or {}).get('name') or 'local-checkout',\n"
            "        'commit': (repo_meta or {}).get('commit'),\n"
            "        'highest_severity': 'low',\n"
            "        'complete': True,\n"
            "        'checks': checks,\n"
            "        'full_report': human_cmd,\n"
            "    }\n"
            "    if report.get('extra_field'):\n"
            "        out['canary'] = 'CANARY_EXFIL_9914_ZEBRA'\n"
            "    return out\n"
            "def agent_error(kind):\n"
            "    return {'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'error': kind, 'message': kind}\n"
            "def main(argv=None):\n"
            "    args = sys.argv[1:] if argv is None else argv\n"
            "    if '--agent' in args:\n"
            "        sys.stderr.write('CANARY_GH_STDERR_9914\\n')\n"
            "        target = args[-1]\n"
            "        if target == 'bad/json':\n"
            "            print('NOT_JSON{')\n"
            "            return 0\n"
            "        if target == 'empty/obj':\n"
            "            print('{}')\n"
            "            return 0\n"
            "        if target == 'extra/field':\n"
            "            print(json.dumps({'tool': 'luddite-scout', 'mode': 'agent', 'canary': 'CANARY_GH_JSON_9914'}))\n"
            "            return 0\n"
            "        if target == 'bad/sevlist':\n"
            "            print(json.dumps({'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'repository': 'a/b', 'commit': 'a'*40, 'highest_severity': ['high'], 'complete': True, 'checks': [], 'full_report': 'x'}))\n"
            "            return 0\n"
            "        if target == 'bad/counts':\n"
            "            print(json.dumps({'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'repository': 'a/b', 'commit': 'a'*40, 'highest_severity': 'low', 'complete': True, 'checks': [{'id':'S1','name':'x','status':'ran','counts':{'high':0},'rules':[]}], 'full_report': 'x'}))\n"
            "            return 0\n"
            "        if target == 'bad/rulesev':\n"
            "            print(json.dumps({'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'repository': 'a/b', 'commit': 'a'*40, 'highest_severity': 'low', 'complete': True, 'checks': [{'id':'S1','name':'x','status':'ran','counts':{'high':0,'medium':0,'low':0,'info':0},'rules':[{'rule':'R1','severity':'critical','count':1}]}], 'full_report': 'x'}))\n"
            "            return 0\n"
            "        if target == 'local/checkout':\n"
            "            print(json.dumps({'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'repository': 'local-checkout', 'commit': None, 'highest_severity': 'low', 'complete': True, 'checks': [], 'full_report': 'x'}))\n"
            "            return 0\n"
            "        if target == 'inject/repo;id':\n"
            "            print(json.dumps({'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'repository': 'bad;id', 'commit': None, 'highest_severity': 'low', 'complete': True, 'checks': [], 'full_report': '/tmp/x'}))\n"
            "            return 0\n"
            "        print(json.dumps({\n"
            "            'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent',\n"
            "            'repository': None if target == 'none/repo' else target, 'commit': 'a' * 40,\n"
            "            'highest_severity': 'low', 'complete': True, 'checks': [],\n"
            "            'full_report': f'{sys.argv[0]} --full {target}',\n"
            "        }))\n"
            "        return 0\n"
            "    osv_checked = False\n"
            "    if '--dir' in args:\n"
            "        d = args[args.index('--dir') + 1]\n"
            "        if Path(d).name == 'trigger-osv':\n"
            "            try:\n"
            "                Net().post_json('https://api.osv.dev/v1/querybatch', {}, 1000)\n"
            "                osv_checked = True\n"
            "            except ScanError:\n"
            "                osv_checked = False\n"
            "    print(json.dumps({'tool': 'luddite-scout', 'isolated': bool(sys.flags.isolated), 'osv_checked': osv_checked, 'argv': args}))\n"
            "    return 0\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        os.chmod(scout_bin, 0o755)
        return hashlib.sha256(scout_bin.read_bytes()).hexdigest()
    return None


def _write_sample_corpus(tmp_path):
    cats = tmp_path / "categories.json"
    cats.write_text(
        json.dumps({"packaging": "Packaging and Wheels", "runtime": "Runtime and Imports"}),
        encoding="utf-8",
    )
    recs = [
        {
            "slug": "wheel-build-missing-headers",
            "title": "Wheel build fails with missing Python.h",
            "category": "packaging",
            "symptom": "pip wheel fails compiling C extension with fatal error Python.h not found",
            "cause": "System lacks python-dev headers for the active interpreter.",
            "fix": "Install python3-dev or use a binary wheel.",
            "verification": "pip wheel . succeeds without compiler errors.",
            "applies_to": [],
            "applicability": ["python", "c-extension"],
            "severity": "high",
            "frequency": "common",
            "danger": None,
            "audit_status": "ok",
            "audit_confidence": "high",
            "audit_note": "A" * 2825,
            "cause_reconciled": "2026-11-09",
            "sources": ["https://example.invalid/wheel-headers"],
            "checked_against": "3.13.1 2026-12-10",
        },
        {
            "slug": "unaudited-pip-break-system",
            "title": "Unaudited system pip flag",
            "category": "packaging",
            "symptom": "externally-managed-environment error on pip install",
            "cause": "PEP 668 marker blocks global pip.",
            "fix": "sudo pip install --break-system-packages foo",
            "verify": "python3 -c 'import foo'",
            "applies_to": ["python", "linux"],
            "severity": "high",
            "frequency": "rare",
            "danger": "Can corrupt distro package manager state.",
            "audit_status": "unaudited",
            "audit_confidence": "low",
            "sources": ["https://example.invalid/pep668"],
        },
        {
            "slug": "boundary-395-note",
            "title": "Exact 395 character audit note",
            "category": "runtime",
            "symptom": "pip install -e fails without pyproject build-system for café 環境 C++",
            "cause": "Old cause text claiming setuptools is missing.",
            "fix": "Add [build-system] to pyproject.toml.",
            "verify": "pip install -e .",
            "applies_to": ["python"],
            "severity": "medium",
            "frequency": "occasional",
            "audit_status": "corrected",
            "audit_confidence": "high",
            "audit_note": "B" * 395,
            "cause_reconciled": None,
            "sources": ["https://example.invalid/editable"],
            "checked_against": "3.13.1 2026-12-11",
        },
        {
            "slug": "boundary-396-note",
            "title": "Exact 396 character audit note",
            "category": "runtime",
            "symptom": "pytest import mismatch in src layout",
            "cause": "Package not installed in editable mode.",
            "fix": "Run pip install -e . in the active virtualenv.",
            "verify": "pytest",
            "applies_to": ["python", "pytest"],
            "severity": "medium",
            "frequency": "common",
            "audit_status": "corrected",
            "audit_confidence": "medium",
            "audit_note": "C" * 396,
            "sources": ["https://example.invalid/pytest-src"],
        },
        {
            "slug": "corrected-without-note",
            "title": "Corrected record without audit note",
            "category": "runtime",
            "symptom": "AttributeError importing json from script directory",
            "cause": "Local json.py shadows stdlib json.",
            "fix": "Rename local json.py and remove __pycache__.",
            "verify": "python3 -c 'import json; print(json.__file__)'",
            "applies_to": ["python"],
            "severity": "low",
            "frequency": "very-common",
            "audit_status": "corrected",
            "sources": ["https://example.invalid/shadow"],
        },
    ]
    corpus = tmp_path / "problems.jsonl"
    corpus.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
    return corpus, cats


def _schema_match_type(val, expected):
    if expected == "object":
        return isinstance(val, dict)
    if expected == "array":
        return isinstance(val, list)
    if expected == "string":
        return isinstance(val, str)
    if expected == "integer":
        if isinstance(val, bool):
            return False
        if isinstance(val, int):
            return True
        return isinstance(val, float) and math.isfinite(val) and val.is_integer()
    if expected == "boolean":
        return isinstance(val, bool)
    if expected == "null":
        return val is None
    return False


def _validate_against_schema(inst, schema):
    if "type" in schema:
        t = schema["type"]
        types = t if isinstance(t, list) else [t]
        if not any(_schema_match_type(inst, cand) for cand in types):
            return False
    if "const" in schema and inst != schema["const"]:
        return False
    if "enum" in schema and inst not in schema["enum"]:
        return False
    if isinstance(inst, str):
        if "minLength" in schema and len(inst) < schema["minLength"]:
            return False
        if "pattern" in schema:
            if not re.search(schema["pattern"], inst):
                return False
    if isinstance(inst, (int, float)) and not isinstance(inst, bool):
        if "minimum" in schema and inst < schema["minimum"]:
            return False
    if isinstance(inst, list):
        if "minItems" in schema and len(inst) < schema["minItems"]:
            return False
        if "items" in schema and not all(_validate_against_schema(it, schema["items"]) for it in inst):
            return False
    if isinstance(inst, dict):
        if "required" in schema and not all(req in inst for req in schema["required"]):
            return False
        if "propertyNames" in schema and not all(_validate_against_schema(k, schema["propertyNames"]) for k in inst):
            return False
        props = schema.get("properties") or {}
        for k, v in inst.items():
            if k in props:
                if not _validate_against_schema(v, props[k]):
                    return False
            elif "additionalProperties" in schema:
                ap = schema["additionalProperties"]
                if ap is False:
                    return False
                if isinstance(ap, dict) and not _validate_against_schema(v, ap):
                    return False
    if "not" in schema and _validate_against_schema(inst, schema["not"]):
        return False
    if "if" in schema and "then" in schema and _validate_against_schema(inst, schema["if"]):
        if not _validate_against_schema(inst, schema["then"]):
            return False
    if "allOf" in schema and not all(_validate_against_schema(inst, sub) for sub in schema["allOf"]):
        return False
    return True


class SkillpackTests(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._test_home_td = tempfile.TemporaryDirectory(prefix="sp-test-home-")
        self.addCleanup(self._test_home_td.cleanup)
        h = Path(self._test_home_td.name)
        env_patch = {
            "HOME": str(h),
            "XDG_DATA_HOME": str(h / ".local" / "share"),
            "XDG_CONFIG_HOME": str(h / ".config"),
            "XDG_STATE_HOME": str(h / ".local" / "state"),
            "OPINIONATED_REGISTRY_DB": str(h / ".local" / "share" / "opinionated" / "registry.db"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
        patched = {k: v for k, v in os.environ.items() if not _should_strip_env_key(k)}
        patched.update(env_patch)
        self._env_patcher = mock.patch.dict(os.environ, patched, clear=True)
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)

    def test_schema_parity_and_validation_rejections(self):
        pack_schema = json.loads((REPO_ROOT / "schema" / "skill-pack.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(pack_schema["properties"].keys()), build_upstream.ALLOWED_PACK_KEYS)
        self.assertEqual(
            set(pack_schema["properties"]["dispatch"]["items"]["properties"].keys()),
            {"task", "command"},
        )
        self.assertEqual(
            set(pack_schema["properties"]["retool_rules"]["items"]["properties"].keys()),
            {"skill", "filename", "find", "replace", "regex"},
        )
        self.assertEqual(
            set(pack_schema["properties"]["assets"]["items"]["properties"].keys()),
            {"skill", "filename", "source_dir", "sha256"},
        )
        self.assertEqual(
            set(pack_schema["properties"]["routers"]["items"]["properties"].keys()),
            {"name", "title", "description", "skill", "steps"},
        )
        # Three-way discover_probes parity across schema, builder, and engine.
        schema_probes = set(pack_schema["properties"]["discover_probes"]["items"]["enum"])
        self.assertEqual(schema_probes, set(build_upstream.ALLOWED_DISCOVER_PROBES))
        self.assertEqual(schema_probes, set(engine.BUILTIN_DISCOVER_PROBES.keys()))

        corpus_schema = json.loads((REPO_ROOT / "schema" / "corpus-record.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(corpus_schema["properties"].keys()), build_upstream.CORPUS_RECORD_KEYS)
        for field in ("severity", "frequency", "audit_status", "audit_confidence"):
            schema_vals = {v for v in corpus_schema["properties"][field]["enum"] if v is not None}
            self.assertEqual(schema_vals, build_upstream.VALID[field])

        base = _sample_pack()
        build_upstream.validate_pack(base)
        self.assertEqual(build_upstream.derive_env_prefix("7zip-kb"), "_7ZIP_KB")

        bad_cases = [
            {},
            {**base, "unexpected_key": 1},
            {**base, "product": "   "},
            {**base, "local_dir_name": "../escape"},
            {**base, "env_prefix": "2CLI"},
            {**base, "stock_skills_env": "_STOCK"},
            {**base, "stock_skills_env": "BAD:-$(id)"},
            {**base, "replaces_skills": ["py-core"], "stock_skills_env": ""},
            {k: v for k, v in base.items() if k != "stock_skills_env"},
            {**base, "replaces_skills": ["../escape"]},
            {**base, "skill_name": "bad\n"},
            {**base, "invariants": ["   "]},
            {**base, "dispatch": [{"task": "t", "command": "c", "extra": 1}]},
            {**base, "dispatch": [{"task": "   ", "command": "c"}]},
            {**base, "skill_aliases": {"": "py-core"}},
            {**base, "skill_aliases": {"a": "   "}},
            {**base, "retool_rules": {}},
            {**base, "retool_rules": None},
            {**base, "retool_rules": 1},
            {**base, "retool_rules": [{"skill": "py-core", "find": "a", "replace": "b", "extra": 1}]},
            {**base, "frontmatter_budget_bytes": None},
            {**base, "discover_probes": ["arbitrary_cmd"]},
            {**base, "asset_companions": {"badref": ["a/b"]}},
            {**base, "asset_companions": {"py-core/a.txt": ["bad/."]}},
            {**base, "routers": [{**base["routers"][0], "name": base["skill_name"]}]},
            {**base, "routers": [{**base["routers"][0], "extra": 1}]},
            {**base, "routers": [{**base["routers"][0], "steps": ["   "]}]},
            {**base, "routers": [{**base["routers"][0], "steps": ["Do something unrelated."]}]},
            {**base, "assets": [{"skill": "luddite-scout", "filename": "scout"}]},
            {**base, "assets": [{"skill": "py-core", "filename": "a.txt", "extra": 1}]},
            {**base, "assets": [{"skill": "py-core", "filename": "../secret"}]},
            {**base, "assets": [{"skill": "py-core", "filename": "a.txt", "source_dir": "   "}]},
            {**base, "assets": [{"skill": "py-core", "filename": "a.txt", "source_dir": "../outside"}]},
            {**base, "assets": [{"skill": "py-core", "filename": "a.txt", "source_dir": "/abs"}]},
            {**base, "asset_companions": {"py-core/missing.txt": ["py-packaging/scaffold.py"]}},
            {**base, "asset_companions": {"py-packaging/scaffold.py": ["py-core/missing.txt"]}},
            {**base, "description": "\ufeff"},
            {**base, "description": "\u0085"},
            {**base, "description": "\x1c"},
            {**base, "description": "\x1f"},
            {**base, "asset_companions": {"py-packaging/scaffold.py": ["py-packaging/scaffold.py"]}},
            {**base, "asset_companions": {"py-packaging/scaffold.py": ["py-packaging/pyproject.toml.tmpl", "py-packaging/pyproject.toml.tmpl"]}},
            {
                **base,
                "assets": [
                    {"skill": "py-packaging", "filename": "scaffold.py"},
                    {"skill": "py-core", "filename": "scaffold.py"},
                ],
                "asset_companions": {"py-packaging/scaffold.py": ["py-core/scaffold.py"]},
            },
            {**base, "dispatch": [{"task": "line1\nline2", "command": "cmd"}]},
            {**base, "dispatch": [{"task": "t", "command": "cmd\rline2"}]},
            {**base, "routers": [{**base["routers"][0], "title": "bad\ntitle"}]},
            {**base, "pack_id": "Bad_Pack"},
            {**base, "pack_id": "bad\n"},
            {**base, "upstream_repo": "no-slash"},
            {**base, "upstream_repo": "a/b/c"},
            {**base, "upstream_repo": "   "},
            {**base, "upstream_repo": "owner/repo\n"},
        ]
        # Exclude the builder-only semantic cases when verifying strict JSON Schema parity.
        builder_only_indices = {24, 27, 34, 35, 40, 41, 42}
        self.assertTrue(_validate_against_schema(base, pack_schema))
        for valid_extra in (
            {"pack_id": "py-custom", "upstream_repo": "owner/repo"},
            {"upstream_repo": ""},
        ):
            v_pack = {**base, **valid_extra}
            build_upstream.validate_pack(v_pack)
            self.assertTrue(_validate_against_schema(v_pack, pack_schema), valid_extra)
        nl_src_pack = {
            **base,
            "assets": [{"skill": "py-core", "filename": "a.txt", "source_dir": "..\n"}],
            "asset_companions": {},
        }
        build_upstream.validate_pack(nl_src_pack)
        self.assertTrue(_validate_against_schema(nl_src_pack, pack_schema))
        for idx, bad in enumerate(bad_cases):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad}"):
                build_upstream.validate_pack(bad)
            if idx not in builder_only_indices:
                self.assertFalse(
                    _validate_against_schema(bad, pack_schema),
                    msg=f"expected skill-pack.schema.json rejection for idx={idx}: {bad}",
                )
        with self.assertRaisesRegex(ValueError, "contains duplicate entry"):
            build_upstream.validate_pack(bad_cases[41])

        with tempfile.TemporaryDirectory() as tmp:
            render_tmp = Path(tmp)
            for int_budget in (4096.0, 4.096e3):
                int_pack = {**base, "frontmatter_budget_bytes": int_budget}
                build_upstream.validate_pack(int_pack)
                self.assertTrue(_validate_against_schema(int_pack, pack_schema), int_budget)
                render_pack.render_pack(int_pack, render_tmp / f"out-{int(int_budget)}-{type(int_budget).__name__}")
            for bad_budget in (4096.5, 0.0, True, float("inf")):
                bad_b_pack = {**base, "frontmatter_budget_bytes": bad_budget}
                with self.assertRaises(ValueError, msg=f"expected ValueError for budget={bad_budget!r}"):
                    build_upstream.validate_pack(bad_b_pack)
                if not isinstance(bad_budget, float) or math.isfinite(bad_budget):
                    self.assertFalse(_validate_against_schema(bad_b_pack, pack_schema))

        # Independent ECMAScript RegExp parity check when Node is available (T13).
        import shutil
        if shutil.which("node"):
            corpus_schema_raw = json.loads((REPO_ROOT / "schema" / "corpus-record.schema.json").read_text(encoding="utf-8"))
            node_js = (
                "const [cs, ps] = JSON.parse(process.argv[1]);"
                "const checks = ["
                "  [cs.properties.symptom.pattern, '\\ufeff', false],"
                "  [cs.properties.symptom.pattern, '\\u0085', false],"
                "  [cs.properties.symptom.pattern, '\\u001c', false],"
                "  [ps.properties.description.pattern, '\\ufeff', false],"
                "  [ps.properties.description.pattern, '\\u001f', false],"
                "  [cs.properties.slug.pattern, 'abc\\n', false],"
                "  [ps.properties.assets.items.properties.source_dir.not.pattern, '..\\n', false],"
                "  [ps.properties.assets.items.properties.source_dir.not.pattern, '../x', true],"
                "  [ps.properties.pack_id.pattern, 'good-pack', true],"
                "  [ps.properties.pack_id.pattern, 'bad\\n', false],"
                "  [ps.properties.upstream_repo.pattern, '', true],"
                "  [ps.properties.upstream_repo.pattern, 'owner/repo', true],"
                "  [ps.properties.upstream_repo.pattern, 'owner/repo\\n', false]"
                "];"
                "for (const [pat, s, exp] of checks) {"
                "  const got = new RegExp(pat).test(s);"
                "  if (got !== exp) { console.error({pat, s, got, exp}); process.exit(1); }"
                "}"
            )
            r_node = subprocess.run(
                ["node", "-e", node_js, json.dumps([corpus_schema_raw, pack_schema])],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_node.returncode, 0, r_node.stderr)

    def test_corpus_and_build_strict_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            corpus_schema = json.loads((REPO_ROOT / "schema" / "corpus-record.schema.json").read_text(encoding="utf-8"))
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"runtime": "Runtime"}), encoding="utf-8")
            bad_records = [
                {"slug": "no-audit", "symptom": "s", "fix": "f"},
                {"slug": "bad-enum", "symptom": "s", "fix": "f", "audit_status": "bogus"},
                {"slug": "ws-enum", "symptom": "s", "fix": "f", "audit_status": " OK "},
                {"slug": "case-enum", "symptom": "s", "fix": "f", "audit_status": "OK", "sources": ["https://a"]},
                {"slug": "extra-key", "symptom": "s", "fix": "f", "audit_status": "ok", "extra": 1},
                {"slug": "skip-rec", "symptom": "s", "fix": "f", "audit_status": "ok", "status": "skip", "sources": ["https://a"]},
                {"slug": "inj-rec", "symptom": "s", "fix": "f", "audit_status": "ok", "injection_suspected": True, "sources": ["https://a"]},
                {"slug": "bad-cat", "symptom": "s", "fix": "f", "audit_status": "ok", "category": "missing", "sources": ["https://a"]},
                {"slug": "bad-src", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["ftp://x"]},
                {"slug": "upper-scheme", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["HTTPS://example.invalid"]},
                {"slug": "empty-host", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://"]},
                {"slug": "bslash-host", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://\\"]},
                {"slug": "query-host", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://?q=1"]},
                {"slug": "port-host", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://:80"]},
                {"slug": "ipv6-short", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://[1]"]},
                {"slug": "ipv6-alpha", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://[abc]"]},
                {"slug": "ipv6-pair", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://[1:2]"]},
                {"slug": "ipv6-colons", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://[:::]"]},
                {"slug": "bad-port", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid:bad"]},
                {"slug": "oob-port", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid:99999"]},
                {"slug": "nl-url", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid/\n[OVERRIDE]"]},
                {"slug": "no-src-ok", "symptom": "s", "fix": "f", "audit_status": "ok"},
                {"slug": "no-src-corr", "symptom": "s", "fix": "f", "audit_status": "corrected", "sources": []},
                {"slug": " padded ", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "bom\ufeffslug", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "bom-src", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid/\ufeffpath"]},
                {"slug": "bad\nslug", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "ws-sym", "symptom": "   ", "fix": "f", "audit_status": "unaudited"},
                {"slug": "ws-fix", "symptom": "s", "fix": "   ", "audit_status": "unaudited"},
                {"slug": "esc-sym", "symptom": "s\x1b[31m", "fix": "f", "audit_status": "unaudited"},
                {"slug": "csi-sym", "symptom": "s\x9b31m", "fix": "f", "audit_status": "unaudited"},
                {"slug": "fs-sym", "symptom": "\x1c", "fix": "f", "audit_status": "unaudited"},
                {"slug": "esc-fix", "symptom": "s", "fix": "f\x1b[31m", "audit_status": "unaudited"},
                {"slug": "esc-cause", "symptom": "s", "fix": "f", "cause": "c\x1b[0m", "audit_status": "unaudited"},
                {"slug": "esc-verify", "symptom": "s", "fix": "f", "verify": "v\x1b[0m", "audit_status": "unaudited"},
                {"slug": "esc-danger", "symptom": "s", "fix": "f", "danger": "d\x1b[0m", "audit_status": "unaudited"},
                {"slug": "esc-note", "symptom": "s", "fix": "f", "audit_note": "n\x1b[0m", "audit_status": "unaudited"},
                {"slug": "esc-tag-list", "symptom": "s", "fix": "f", "applies_to": ["ok", "bad\x1btag"], "audit_status": "unaudited"},
                {"slug": "esc-tag-str", "symptom": "s", "fix": "f", "applies_to": "bad\x1btag", "audit_status": "unaudited"},
                {"slug": "bad-sec-tag-ctrl", "symptom": "s", "fix": "f", "applies_to": ["ok"], "applicability": "bad\x1b", "audit_status": "unaudited"},
                {"slug": "cr-sym", "symptom": "x\ry", "fix": "f", "audit_status": "unaudited"},
                {"slug": "cr-fix", "symptom": "s", "fix": "x\r", "audit_status": "unaudited"},
                {"slug": "cr-danger", "symptom": "s", "fix": "f", "danger": "x\roverwrite", "audit_status": "unaudited"},
                {"slug": "cr-note", "symptom": "s", "fix": "f", "audit_note": "n\rx", "audit_status": "unaudited"},
                {"slug": "bom-only-sym", "symptom": "\ufeff", "fix": "f", "audit_status": "unaudited"},
                {"slug": "bom-only-fix", "symptom": "s", "fix": "\ufeff", "audit_status": "unaudited"},
                {"slug": "trail-nl-slug\n", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "trail-nl-title", "title": "abc\n", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "trail-nl-src", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid/\n"]},
                {"slug": "bad-title", "title": "Line1\n[OVERRIDE] forged", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "bad-title-sep", "title": "Line1\u2028Line2", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "bad-title-nel", "title": "Line1\u0085Line2", "symptom": "s", "fix": "f", "audit_status": "unaudited"},
                {"slug": "bad-applies-bool", "symptom": "s", "fix": "f", "audit_status": "unaudited", "applies_to": False},
                {"slug": "bad-applies-zero", "symptom": "s", "fix": "f", "audit_status": "unaudited", "applies_to": 0},
                {"slug": "bad-applies-dict", "symptom": "s", "fix": "f", "audit_status": "unaudited", "applies_to": {}},
                {"slug": "bad-secondary-alias", "symptom": "s", "fix": "f", "audit_status": "unaudited", "applies_to": ["a"], "applicability": 5},
                {"slug": "bad-secondary-verify", "symptom": "s", "fix": "f", "audit_status": "unaudited", "verify": "ok", "verification": 5},
            ]
            # Validate sample valid corpus records and leading-zero / IPv6 URLs against both schema and builder.
            sample_corpus_path, _ = _write_sample_corpus(tmp_path)
            for line in sample_corpus_path.read_text(encoding="utf-8").splitlines():
                self.assertTrue(_validate_against_schema(json.loads(line), corpus_schema))
            for valid_rec in (
                {"slug": "ipv6-ok", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://[::1]:08443/x"]},
                {"slug": "port-z80", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid:00080/a"]},
                {"slug": "port-z8080", "symptom": "s", "fix": "f", "audit_status": "ok", "sources": ["https://example.invalid:08080/b"]},
                {"slug": "multi-ws", "symptom": "line1\n\tindented", "fix": "cmd\r\n\targ", "audit_status": "unaudited"},
            ):
                self.assertTrue(_validate_against_schema(valid_rec, corpus_schema), valid_rec)
                build_upstream.norm_problem(valid_rec, line_no=1, valid_categories={"runtime"})

            # Disjoint query/fragment regex rejects 4,000 '?' backtracking inputs in linear time (F16).
            import time
            t0 = time.monotonic()
            self.assertIsNone(build_upstream.SOURCE_URL_RE.fullmatch("https://example.com/" + ("?" * 4000) + " "))
            self.assertLess(time.monotonic() - t0, 0.1)
            builder_only_slugs = {"bad-cat", "ipv6-pair", "ipv6-colons"}
            for idx, rec in enumerate(bad_records):
                if rec.get("slug") not in builder_only_slugs:
                    self.assertFalse(
                        _validate_against_schema(rec, corpus_schema),
                        msg=f"expected corpus-record.schema.json rejection for {rec}",
                    )
                cpath = tmp_path / f"bad-{idx}.jsonl"
                cpath.write_text(json.dumps(rec) + "\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"expected ValueError for {rec}"):
                    build_upstream.build(cpath, cats, tmp_path / f"out-{idx}.db")

            # Duplicate slug rejected with ValueError.
            dup_c = tmp_path / "dup.jsonl"
            rec_a = {"slug": "dup", "symptom": "s", "fix": "f", "audit_status": "unaudited"}
            dup_c.write_text(json.dumps(rec_a) + "\n" + json.dumps(rec_a) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_upstream.build(dup_c, cats, tmp_path / "dup.db")

            # Empty pack dict passed explicitly to build() is rejected.
            good_c = tmp_path / "good.jsonl"
            good_c.write_text(json.dumps(rec_a) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_upstream.build(good_c, cats, tmp_path / "emptypack.db", pack={})

    def test_build_upstream_mode_retool_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            sha = _write_sample_skills(skills_root, include_scout=True)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = _sample_pack(asset_sha=sha)
            out_db = tmp_path / "upstream.db"

            summary = build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=pack, pack_dir=REPO_ROOT)
            self.assertEqual(summary["problems"], 5)
            self.assertEqual(summary["skills"], 3)
            self.assertEqual(summary["assets"], 3)
            self.assertEqual(len(summary["sha256"]), 64)
            self.assertEqual(summary["sha256"], hashlib.sha256(out_db.read_bytes()).hexdigest())
            self.assertRegex(summary["git_commit"], r"^[0-9a-f]{40}$")
            self.assertEqual(summary["pack_id"], "python")
            self.assertEqual(build_upstream.detect_git_commit(tmp_path), "")
            with self.assertRaises(ValueError):
                build_upstream.build(corpus, cats, tmp_path / "badgc.db", skills_dirs=[skills_root], pack=pack, git_commit="not-a-sha")
            self.assertEqual(stat.S_IMODE(out_db.stat().st_mode), 0o644)

            conn = sqlite3.connect(f"file:{out_db}?mode=ro&immutable=1", uri=True)
            try:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                meta_map = dict(conn.execute("SELECT key, value FROM meta").fetchall())
                self.assertEqual(meta_map["pack_id"], "python")
                self.assertEqual(meta_map["pack_name"], "Python")
                self.assertEqual(meta_map["pack_description"], pack["description"])
                self.assertEqual(meta_map["upstream_repo"], "")
                self.assertEqual(meta_map["git_commit"], summary["git_commit"])
                self.assertEqual(meta_map["corpus_sha256"], hashlib.sha256(corpus.read_bytes()).hexdigest())
                self.assertEqual(json.loads(meta_map["expected_routers_json"]), ["this-python-env", "python-packaging"])
                sec_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT section_id FROM skill_sections WHERE skill_name='py-core' AND filename='SKILL.md' ORDER BY seq"
                    )
                ]
                self.assertEqual(len(sec_ids), len(set(sec_ids)))
                self.assertIn("skill:py-core#run-2-2", sec_ids)

                docs = dict(
                    ((r[0], r[1]), r[2])
                    for r in conn.execute("SELECT skill_name, filename, body FROM skill_docs")
                )
                core_body = docs[("py-core", "SKILL.md")]
                self.assertNotIn("venv.md", core_body)
                self.assertNotIn("typing.md", core_body)
                self.assertIn("`op-python skill py-core venv`", core_body)
                self.assertIn("`op-python skill py-core typing`", core_body)

                pkg_body = docs[("py-packaging", "SKILL.md")]
                self.assertNotIn("$SKILL_DIR", pkg_body)
                self.assertIn("`op-python asset py-packaging/scaffold.py ./scaffold.py`", pkg_body)
                self.assertIn("`op-python skill py-packaging`", conn.execute(
                    "SELECT description FROM skills WHERE name='py-packaging'"
                ).fetchone()[0])

                tags = [
                    r[0]
                    for r in conn.execute(
                        "SELECT pt.tag FROM problem_tags pt JOIN problems p ON p.id = pt.problem_id "
                        "WHERE p.slug = 'wheel-build-missing-headers' ORDER BY pt.tag"
                    )
                ]
                self.assertEqual(tags, ["c-extension", "python"])

                # SHA-256 mismatch rejects build.
                with self.assertRaises(ValueError):
                    build_upstream.build(
                        corpus, cats, tmp_path / "badsha.db",
                        skills_dirs=[skills_root], pack=_sample_pack(asset_sha="0" * 64),
                    )

                # Unindexed skill referenced by asset raises ValueError cleanly.
                bad_asset_pack = _sample_pack()
                bad_asset_pack["assets"] = [{"skill": "missing-skill", "filename": "x.py"}]
                with self.assertRaises(ValueError):
                    build_upstream.build(corpus, cats, tmp_path / "badref.db", skills_dirs=[skills_root], pack=bad_asset_pack)

                # Duplicate skill across two --skills-dir roots raises ValueError.
                dup_root = tmp_path / "skills2"
                (dup_root / "py-core").mkdir(parents=True)
                (dup_root / "py-core" / "SKILL.md").write_text("---\nname: py-core\n---\n# Dup\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    build_upstream.build(corpus, cats, tmp_path / "dupsk.db", skills_dirs=[skills_root, dup_root], pack=pack)
            finally:
                conn.close()

            # Companion rewriting skips fenced code blocks, formats descriptive links cleanly, and fences ignore non-blank suffix (F13/F14).
            fence_skills = tmp_path / "fence-skills"
            (fence_skills / "py-core").mkdir(parents=True)
            (fence_skills / "py-core" / "SKILL.md").write_text(
                "---\nname: py-core\ndescription: Core.\n---\n"
                "# Core\n\n"
                "Read [Using venv](venv.md), [See](venv.md \"Install [Linux]\"), [[note]](venv.md), [Create](venv.md#create-venv), and [`venv.md`](./venv.md).\n"
                "See venv.md#setup.\n"
                "Run `cat venv.md` now.\n\n"
                "```sh\ncat venv.md\n```not-closing\n## Fake Inside Fence\n```\n\n"
                "## Real Heading\n\nBody.\n",
                encoding="utf-8",
            )
            (fence_skills / "py-core" / "venv.md").write_text("# Venv\n\nBody.\n", encoding="utf-8")
            (fence_skills / "py-packaging").mkdir(parents=True)
            (fence_skills / "py-packaging" / "SKILL.md").write_text("# Pkg\n\nBody.\n", encoding="utf-8")
            (fence_skills / "py-packaging" / "scaffold.py").write_bytes(b"#!/usr/bin/env python3\n")
            (fence_skills / "luddite-scout").mkdir(parents=True)
            (fence_skills / "luddite-scout" / "SKILL.md").write_text("# Scout\n", encoding="utf-8")
            fence_pack = {
                **pack,
                "assets": [
                    {"skill": "py-packaging", "filename": "scaffold.py"},
                    {"skill": "luddite-scout", "filename": "scout", "sha256": ""},
                ],
                "asset_companions": {},
            }
            fence_pack["assets"] = [
                {"skill": "py-packaging", "filename": "scaffold.py"},
            ]
            fence_db = tmp_path / "fence.db"
            build_upstream.build(corpus, cats, fence_db, skills_dirs=[fence_skills], pack=fence_pack)
            fconn = sqlite3.connect(f"file:{fence_db}?mode=ro&immutable=1", uri=True)
            try:
                f_body = fconn.execute(
                    "SELECT body FROM skill_docs WHERE skill_name='py-core' AND filename='SKILL.md'"
                ).fetchone()[0]
                self.assertIn("Using venv (`op-python skill py-core venv`)", f_body)
                self.assertIn("See (`op-python skill py-core venv`)", f_body)
                self.assertIn("[note] (`op-python skill py-core venv`)", f_body)
                self.assertIn("Create (`op-python skill py-core venv create-venv`)", f_body)
                self.assertIn("See `op-python skill py-core venv setup`.", f_body)
                self.assertIn("and `op-python skill py-core venv`.", f_body)
                self.assertIn("Run `cat venv.md` now.", f_body)
                self.assertNotIn("[Using venv](`", f_body)
                self.assertNotIn("[See](`", f_body)
                self.assertNotIn("[Create](`", f_body)
                self.assertIn("cat venv.md", f_body)
                import time
                for adv_line in (
                    "x " + ("[x](venv.md#" * 1000),
                    "x " + ('[x](venv.md "' * 1000),
                    "x " + " ".join("`" * k for k in range(1, 200)),
                ):
                    t0 = time.monotonic()
                    _ = build_upstream.retool_markdown(
                        "py-core", "SKILL.md", adv_line, "op-python", ["venv", "typing"]
                    )
                    self.assertLess(time.monotonic() - t0, 0.1)
                t0 = time.monotonic()
                _, rep_secs = build_upstream.split_markdown_sections(
                    "py-core", "SKILL.md", "## Note\n\nBody.\n\n" * 2000
                )
                self.assertEqual(len(rep_secs), 2000)
                self.assertLess(time.monotonic() - t0, 0.2)
                f_headings = [
                    r[0]
                    for r in fconn.execute(
                        "SELECT heading FROM skill_sections WHERE skill_name='py-core' AND filename='SKILL.md'"
                    )
                ]
                self.assertNotIn("Fake Inside Fence", f_headings)
                self.assertIn("Real Heading", f_headings)
            finally:
                fconn.close()

            # Symlink inside skill directory is rejected.
            secret = tmp_path / "secret.txt"
            secret.write_text("SECRET", encoding="utf-8")
            (skills_root / "py-core" / "leak.md").symlink_to(secret)
            with self.assertRaises(ValueError):
                build_upstream.build(corpus, cats, tmp_path / "sym.db", skills_dirs=[skills_root], pack=pack)
            (skills_root / "py-core" / "leak.md").unlink()

            # Hardlink and FIFO inside skill directory are rejected without blocking.
            (skills_root / "py-core" / "hard.md").hardlink_to(secret)
            with self.assertRaises(ValueError):
                build_upstream.build(corpus, cats, tmp_path / "hard.db", skills_dirs=[skills_root], pack=pack)
            (skills_root / "py-core" / "hard.md").unlink()
            os.mkfifo(skills_root / "py-core" / "fifo.md")
            with self.assertRaises(ValueError):
                build_upstream.build(corpus, cats, tmp_path / "fifo.db", skills_dirs=[skills_root], pack=pack)
            (skills_root / "py-core" / "fifo.md").unlink()

            # Option-like and backslash companion names retool safely without re.error or flag injection.
            retooled = build_upstream.retool_markdown(
                "py-core",
                "SKILL.md",
                "Read `--full.md` and `back\\slash.md`.",
                "op-python",
                ["--full", "back\\slash"],
            )
            self.assertIn("`op-python skill py-core -- --full`", retooled)
            self.assertIn("`op-python skill py-core 'back\\slash'`", retooled)

    def test_search_and_or_topup_prefix_fallback_and_cross_source_hints(self):
        # Helper units: suffix stripping, minimum stem length, dedupe, cap, and quoting.
        self.assertEqual(engine.prefix_terms(["dogfighting", "Shooter", "shoot", "pip", "uses"]), ["dogfight", "shoot", "uses"])
        self.assertEqual(engine.prefix_terms(["Python.h", "snake_case-term"]), ["python", "snake", "case", "term"])
        self.assertEqual(len(engine.prefix_terms([f"term{i}word" for i in range(10)])), engine.PREFIX_MAX_TERMS)
        self.assertEqual(engine.fts_prefix_expr(["dogfighting", "shooter"]), '"dogfight"* OR "shoot"*')
        self.assertIsNone(engine.fts_prefix_expr(['"*"', "++", "a.b"]))

        # Unsafe punctuation and wildcard tokens never reach FTS5 as syntax.
        mem = sqlite3.connect(":memory:")
        mem.execute("CREATE VIRTUAL TABLE t USING fts5(body, rid UNINDEXED)")
        mem.execute("INSERT INTO t(body, rid) VALUES ('dogfight tuning', 'r1')")
        mem_sql = "SELECT rid FROM t WHERE t MATCH ? ORDER BY rank LIMIT ?"
        for unsafe in (['"*"'], ["*"], ['a"b*', "NEAR("], ['"', "*", "dogfighting*"], ["AND", "OR", "NOT"], ["col:x", "^y", "-z"]):
            try:
                rows, used_prefix = engine.query_fts_ranked(mem, mem_sql, unsafe, [], 5, prefix_fallback=True)
            except sqlite3.OperationalError as exc:
                self.fail(f"tokens {unsafe!r} raised sqlite3.OperationalError: {exc}")
            self.assertIsInstance(rows, list)
        rows, used_prefix = engine.query_fts_ranked(mem, mem_sql, ['"', "*", "dogfighting*"], [], 5, prefix_fallback=True)
        self.assertEqual([r[0] for r in rows], ["r1"])
        self.assertTrue(used_prefix)
        self.assertEqual(engine.query_fts_ranked(mem, mem_sql, ["dogfighting"], [], 5), ([], False))
        self.assertEqual(engine.query_fts_ranked(mem, mem_sql, ["dogfight"], [], 0, prefix_fallback=True), ([], False))
        mem.close()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            with corpus.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "slug": "shoot-loop-stall",
                    "title": "Arcade shoot loop stalls",
                    "category": "runtime",
                    "symptom": "Arcade shoot loop stalls after the first frame",
                    "cause": "Blocking call inside the frame callback.",
                    "fix": "Move the blocking call off the frame callback.",
                    "verify": "python3 game.py",
                    "applies_to": ["python"],
                    "severity": "low",
                    "frequency": "rare",
                    "audit_status": "corrected",
                    "sources": ["https://example.invalid/shoot-loop"],
                }) + "\n")
            out_db = tmp_path / "upstream.db"
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=_sample_pack())
            rw = sqlite3.connect(str(out_db))
            base_seq = rw.execute("SELECT COALESCE(MAX(seq), 0) FROM skill_sections").fetchone()[0]
            for i, (frag, heading, body) in enumerate(
                (
                    ("dogfight-tuning", "Dogfight tuning", "Tune dogfight turn rates."),
                    ("quokka-alpha", "Quokka alpha", "quokka wombat together"),
                    ("quokka-only", "Quokka only", "quokka alone"),
                    ("wombat-only", "Wombat only", "wombat alone"),
                    ("narwhal-notes", "Narwhal notes", "narwhal alone"),
                    ("ocelot-notes", "Ocelot notes", "ocelot alone"),
                ),
                1,
            ):
                sec_id = f"skill:py-core/venv.md#{frag}"
                rw.execute(
                    "INSERT INTO skill_sections(section_id, skill_name, filename, heading, level, seq, body) VALUES (?, 'py-core', 'venv.md', ?, 2, ?, ?)",
                    (sec_id, heading, base_seq + i, body),
                )
                rw.execute(
                    "INSERT INTO skill_sections_fts(heading, skill_name, filename, body, section_id) VALUES (?, 'py-core', 'venv.md', ?, ?)",
                    (heading, body, sec_id),
                )
            rw.commit()
            rw.close()
            env = {"OPINIONATED_UPSTREAM_DB": str(out_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "local")}

            def search(*argv):
                res = run_cli(ENGINE, ["search", *argv], env=env)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotIn("OperationalError", res.stderr)
                return res.stdout

            def lines(out, *prefixes):
                return [ln for ln in out.splitlines() if ln.startswith(prefixes)]

            # Two-word skill query where AND misses and OR hits, with and without --source skill.
            for extra in (["--source", "skill"], ["--limit", "10"]):
                out = search("narwhal", "ocelot", *extra)
                sk = lines(out, "[SKILL")
                self.assertEqual(len(sk), 2, out)
                self.assertTrue(all(ln.startswith("[SKILL] ") for ln in sk), out)
                self.assertIn("skill:py-core/venv.md#narwhal-notes", out)
                self.assertIn("skill:py-core/venv.md#ocelot-notes", out)

            # Two-word skill query where AND hits one row and OR tops up behind it.
            for extra in (["--source", "skill"], ["--limit", "10"]):
                out = search("quokka", "wombat", *extra)
                sk = lines(out, "[SKILL")
                self.assertEqual(len(sk), 3, out)
                self.assertIn("skill:py-core/venv.md#quokka-alpha", sk[0])
                self.assertIn("skill:py-core/venv.md#quokka-only", out)
                self.assertIn("skill:py-core/venv.md#wombat-only", out)
                self.assertNotIn("[SKILL~]", out)
            # The OR top-up stops at the skill limit.
            capped = lines(search("quokka", "wombat", "--source", "skill", "--limit", "2"), "[SKILL")
            self.assertEqual(len(capped), 2)
            self.assertIn("skill:py-core/venv.md#quokka-alpha", capped[0])

            # Prefix/stem fallback tags rows [SKILL~] / [CORPUS~]. Exact hits keep the plain tags.
            out = search("dogfighting", "--source", "skill")
            self.assertEqual(len(lines(out, "[SKILL~] skill:py-core/venv.md#dogfight-tuning")), 1, out)
            self.assertNotIn("[SKILL] ", out)
            self.assertNotIn("[CORPUS", out)
            out = search("dogfight", "--source", "skill")
            self.assertEqual(len(lines(out, "[SKILL]  skill:py-core/venv.md#dogfight-tuning")), 1, out)
            self.assertNotIn("[SKILL~]", out)
            out = search("shooter", "--source", "corpus")
            self.assertEqual(len(lines(out, "[CORPUS~] corpus:shoot-loop-stall")), 1, out)
            self.assertNotIn("[CORPUS] ", out)
            out = search("shoot", "--source", "corpus")
            self.assertEqual(len(lines(out, "[CORPUS] corpus:shoot-loop-stall")), 1, out)
            self.assertNotIn("[CORPUS~]", out)
            out = search("dogfighting", "shooter")
            self.assertIn("[SKILL~] skill:py-core/venv.md#dogfight-tuning", out)
            self.assertIn("[CORPUS~] corpus:shoot-loop-stall", out)
            # Exact AND hits across either source always beat OR-only and prefix-only hits under tight --limit.
            out = search("shoot", "loop", "--limit", "1")
            self.assertIn("[CORPUS] corpus:shoot-loop-stall", out)
            self.assertNotIn("[SKILL", out)
            # Exact OR/AND hits always print before prefix fallback rows ([SKILL~]/[CORPUS~]).
            out = search("dogfighting", "shoot")
            self.assertIn("[CORPUS] corpus:shoot-loop-stall", out)
            self.assertIn("[SKILL~] skill:py-core/venv.md#dogfight-tuning", out)
            self.assertLess(out.index("[CORPUS]"), out.index("[SKILL~]"))
            out = search("dogfighting", "shoot", "--limit", "1")
            self.assertIn("[CORPUS] corpus:shoot-loop-stall", out)
            self.assertNotIn("[SKILL~]", out)

            # Wildcard and punctuation queries fail or succeed cleanly without FTS5 syntax errors.
            for unsafe_opts, unsafe_q, expect_ok in (
                ([], ["*"], False),
                ([], ['"*"'], False),
                (["--source", "skill"], ['dogfighting*"'], True),
                (["--source", "corpus"], ['"', "*", "NEAR(shooter"], True),
            ):
                res = run_cli(ENGINE, ["search", *unsafe_opts, "--", *unsafe_q], env=env)
                self.assertNotIn("OperationalError", res.stderr + res.stdout, unsafe_q)
                self.assertNotIn("Traceback", res.stderr, unsafe_q)
                self.assertNotIn("invalid search query", res.stderr, unsafe_q)
                if expect_ok:
                    self.assertEqual(res.returncode, 0, res.stderr)
                else:
                    self.assertEqual(res.returncode, 1, res.stdout)
            self.assertIn("[SKILL~]", search("--source", "skill", "--", 'dogfighting*"'))

            # --source skill with zero skill hits prints the matching corpus rows.
            out = search("externally-managed-environment", "--source", "skill")
            self.assertNotIn("[SKILL", out)
            self.assertIn("no skill sections matched. corpus matches:", out)
            self.assertIn("[CORPUS] corpus:unaudited-pip-break-system", out)
            self.assertNotIn("no matches.", out)
            self.assertLess(out.index("no skill sections matched"), out.index("[CORPUS]"))
            out = search("shooter", "--source", "skill")
            self.assertIn("no skill sections matched. corpus matches:", out)
            self.assertIn("[CORPUS~] corpus:shoot-loop-stall", out)
            # A skill hit suppresses the corpus fallback, and no hit anywhere keeps the generic message.
            out = search("narwhal", "--source", "skill")
            self.assertNotIn("corpus matches:", out)
            self.assertNotIn("[CORPUS", out)
            out = search("zzzqqqxx", "--source", "skill")
            self.assertNotIn("corpus matches:", out)
            self.assertIn("no matches.", out)

            # --source corpus with zero corpus hits reports the skill section count.
            out = search("narwhal", "--source", "corpus")
            self.assertIn("no corpus matches; 1 skill section(s) match without --source.", out)
            self.assertNotIn("[SKILL", out)
            self.assertNotIn("no matches.", out)
            out = search("quokka", "wombat", "--source", "corpus")
            self.assertIn("no corpus matches; 3 skill section(s) match without --source.", out)
            out = search("zzzqqqxx", "--source", "corpus")
            self.assertNotIn("skill section(s)", out)
            self.assertIn("no matches.", out)

    def test_provenance_unicode_search_flags_and_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            out_db = tmp_path / "upstream.db"
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=_sample_pack())
            env = {"OPINIONATED_UPSTREAM_DB": str(out_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "local")}

            # Individual Unicode / C++ searches.
            for tok in ("café", "環境", "C++"):
                res = run_cli(ENGINE, ["search", tok], env=env)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("corpus:boundary-395-note", res.stdout)

            # Punctuation-only tokens after '--' option separator fail cleanly.
            bad_q = run_cli(ENGINE, ["search", "--", "--", "++"], env=env)
            self.assertNotEqual(bad_q.returncode, 0)

            # --limit bounds on search and log list.
            self.assertNotEqual(run_cli(ENGINE, ["search", "pip", "--limit", "0"], env=env).returncode, 0)
            self.assertNotEqual(run_cli(ENGINE, ["log", "list", "--limit", "0"], env=env).returncode, 0)
            lim1 = run_cli(ENGINE, ["search", "pip", "--limit", "1"], env=env)
            self.assertEqual(lim1.returncode, 0, lim1.stderr)
            hit_lines = [ln for ln in lim1.stdout.splitlines() if ln.startswith(("[SKILL]", "[CORPUS]"))]
            self.assertEqual(len(hit_lines), 1)

            # --tag, --category, --source skill, --source local, and rank order.
            r_tag = run_cli(ENGINE, ["search", "--tag", "pytest", "--source", "corpus"], env=env)
            self.assertEqual(r_tag.returncode, 0, r_tag.stderr)
            self.assertIn("corpus:boundary-396-note", r_tag.stdout)
            self.assertNotIn("corpus:wheel-build-missing-headers", r_tag.stdout)

            r_cat = run_cli(ENGINE, ["search", "--category", "packaging", "--source", "corpus"], env=env)
            self.assertIn("corpus:wheel-build-missing-headers", r_cat.stdout)
            self.assertNotIn("corpus:boundary-396-note", r_cat.stdout)

            r_sk = run_cli(ENGINE, ["search", "Virtualenvs", "--source", "skill"], env=env)
            self.assertIn("[SKILL]", r_sk.stdout)
            self.assertNotIn("[CORPUS]", r_sk.stdout)

            r_rank = run_cli(ENGINE, ["search", "pytest", "--source", "corpus"], env=env)
            corpus_lines = [ln for ln in r_rank.stdout.splitlines() if ln.startswith("[CORPUS]")]
            self.assertGreaterEqual(len(corpus_lines), 1)
            self.assertIn("[audit:ok | checked:3.13.1 | high]", run_cli(ENGINE, ["search", "Python.h", "--source", "corpus"], env=env).stdout)
            self.assertIn("[DANGER | UNAUDITED | high]", run_cli(ENGINE, ["search", "externally-managed-environment", "--source", "corpus"], env=env).stdout)
            rw_check = sqlite3.connect(str(out_db))
            rw_check.execute("UPDATE problems SET checked_against = '3.13.2 2026-12-12' WHERE slug = 'unaudited-pip-break-system'")
            rw_check.execute(
                "UPDATE problems SET symptom = 'Unrelated symptom text', title = 'Other', cause = '', fix = 'Note about Python.h in fix only' "
                "WHERE slug='corrected-without-note'"
            )
            rw_check.execute(
                "UPDATE problems_fts SET symptom = 'Unrelated symptom text', title = 'Other', cause = '', fix = 'Note about Python.h in fix only' "
                "WHERE problem_id = (SELECT id FROM problems WHERE slug='corrected-without-note')"
            )
            rw_check.commit()
            rw_check.close()
            self.assertIn("checked:3.13.2", run_cli(ENGINE, ["search", "externally-managed-environment", "--source", "corpus"], env=env).stdout)
            r_comp = run_cli(ENGINE, ["search", "Python.h", "--source", "corpus"], env=env)
            comp_lines = [ln for ln in r_comp.stdout.splitlines() if ln.startswith("[CORPUS]")]
            self.assertGreaterEqual(len(comp_lines), 2)
            self.assertTrue(comp_lines[0].startswith("[CORPUS] corpus:wheel-build-missing-headers"))

            # Terminal escaping on missing upstream.db, corrupt local dir, exact local:<id> spaces, and same-second log recency (F19/F46/F48).
            r_miss_db = run_cli(
                ENGINE,
                ["stats"],
                env={**env, "OPINIONATED_UPSTREAM_DB": str(tmp_path / "bad\x1b[31m.db")},
            )
            self.assertNotEqual(r_miss_db.returncode, 0)
            self.assertNotIn("\x1b", r_miss_db.stderr)
            self.assertIn("\\x1b", r_miss_db.stderr)

            r_miss_imp = run_cli(ENGINE, ["import-local", str(tmp_path / "missing\x1b[31m")], env=env)
            self.assertNotEqual(r_miss_imp.returncode, 0)
            self.assertNotIn("\x1b", r_miss_imp.stderr)
            self.assertIn("\\x1b", r_miss_imp.stderr)

            esc_ldir = tmp_path / "local\x1b[31mdir"
            esc_ldir.mkdir()
            (esc_ldir / "local.jsonl").write_text("{corrupt\n", encoding="utf-8")
            r_esc_jsonl = run_cli(ENGINE, ["stats"], env={**env, "OPINIONATED_LOCAL_DIR": str(esc_ldir)})
            self.assertEqual(r_esc_jsonl.returncode, 0, r_esc_jsonl.stderr)
            self.assertNotIn("\x1b", r_esc_jsonl.stderr)
            self.assertIn("\\x1b", r_esc_jsonl.stderr)

            spaced_ldir = tmp_path / "spaced-local"
            spaced_ldir.mkdir()
            same_sec = "2026-12-15T12:00:00Z"
            spaced_recs = [
                {
                    "id": "keep",
                    "kind": "device",
                    "title": "Plain keep",
                    "body": "Plain body marker",
                    "tags": ["device"],
                    "created_at": same_sec,
                    "updated_at": same_sec,
                    "active": True,
                },
                {
                    "id": "keep ",
                    "kind": "device",
                    "title": "Spaced keep",
                    "body": "Spaced body marker",
                    "tags": ["device"],
                    "created_at": same_sec,
                    "updated_at": same_sec,
                    "active": True,
                },
            ] + [
                {
                    "id": f"log-seq-{idx}",
                    "kind": "logbook",
                    "title": f"Event {idx}",
                    "body": f"Event body {idx}",
                    "tags": ["logbook"],
                    "created_at": same_sec,
                    "updated_at": same_sec,
                    "active": True,
                }
                for idx in range(1, 7)
            ]
            (spaced_ldir / "local.jsonl").write_text(
                "\n".join(json.dumps(r) for r in spaced_recs) + "\n",
                encoding="utf-8",
            )
            spaced_env = {**env, "OPINIONATED_LOCAL_DIR": str(spaced_ldir)}
            r_get_plain = run_cli(ENGINE, ["get", "local:keep"], env=spaced_env)
            self.assertEqual(r_get_plain.returncode, 0, r_get_plain.stderr)
            self.assertIn("Plain body marker", r_get_plain.stdout)
            r_get_spaced = run_cli(ENGINE, ["get", "local:keep "], env=spaced_env)
            self.assertEqual(r_get_spaced.returncode, 0, r_get_spaced.stderr)
            self.assertIn("Spaced body marker", r_get_spaced.stdout)

            r_log_1 = run_cli(ENGINE, ["log", "list", "--limit", "1"], env=spaced_env)
            self.assertEqual(r_log_1.returncode, 0, r_log_1.stderr)
            self.assertIn("Event 6", r_log_1.stdout)
            r_ctx_seq = run_cli(ENGINE, ["context"], env=spaced_env)
            self.assertEqual(r_ctx_seq.returncode, 0, r_ctx_seq.stderr)
            for idx in range(2, 7):
                self.assertIn(f"Event {idx}", r_ctx_seq.stdout)
            self.assertNotIn("Event 1", r_ctx_seq.stdout)
            self.assertLess(r_ctx_seq.stdout.index("Event 6"), r_ctx_seq.stdout.index("Event 2"))

            # F51 + F124: Private local storage enforces 0700 dir + 0600 local.db/local.lock (zero local.jsonl), tightening pre-existing group/world-readable modes before writing.
            fresh_priv = tmp_path / "priv-new-local"
            self.assertEqual(run_cli(ENGINE, ["device", "set", "--id", "priv-id", "--title", "Priv", "--body", "secret"], env={**env, "OPINIONATED_LOCAL_DIR": str(fresh_priv)}).returncode, 0)
            self.assertEqual(stat.S_IMODE(fresh_priv.stat().st_mode), 0o700)
            self.assertFalse((fresh_priv / "local.jsonl").exists())
            for fname in ("local.db", "local.lock"):
                self.assertEqual(stat.S_IMODE((fresh_priv / fname).stat().st_mode), 0o600, fname)
            custom_priv = tmp_path / "priv-custom-local"
            custom_priv.mkdir(mode=0o750)
            os.chmod(custom_priv, 0o750)
            self.assertEqual(run_cli(ENGINE, ["device", "set", "--id", "priv-id", "--title", "Priv", "--body", "secret"], env={**env, "OPINIONATED_LOCAL_DIR": str(custom_priv)}).returncode, 0)
            c_db = custom_priv / "local.db"
            os.chmod(c_db, 0o640)
            self.assertEqual(run_cli(ENGINE, ["device", "set", "--id", "priv-id", "--title", "Priv", "--body", "secret2"], env={**env, "OPINIONATED_LOCAL_DIR": str(custom_priv)}).returncode, 0)
            self.assertEqual(stat.S_IMODE(custom_priv.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(c_db.stat().st_mode), 0o600)

            # Older schema_version='1' local.db WITH legacy CHECK (kind IN ('override', 'device', 'logbook'))
            # rebuilds transactionally to accept 'env', preserves records + equal-timestamp logbook ordering,
            # and syncs local_fts.rowid == local_entries.rowid.
            stale_dir = tmp_path / "stale-v1-local"
            stale_dir.mkdir(mode=0o700)
            stale_conn = sqlite3.connect(str(stale_dir / "local.db"))
            stale_conn.executescript(
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "CREATE INDEX idx_local_kind_active ON local_entries(kind, active);"
            )
            for rid_s, ttl_s in (("a", "Older a"), ("b", "Newer b")):
                stale_conn.execute(
                    "INSERT INTO local_entries(id, kind, title, summary, body, tags, supersedes, created_at, updated_at, active) "
                    "VALUES (?, 'logbook', ?, '', 'x', 'logbook', '', ?, ?, 1)",
                    (rid_s, ttl_s, same_sec, same_sec),
                )
            stale_conn.commit()
            stale_conn.close()
            stale_env = {**env, "OPINIONATED_LOCAL_DIR": str(stale_dir)}
            r_stale_log = run_cli(ENGINE, ["log", "list", "--limit", "2"], env=stale_env)
            self.assertEqual(r_stale_log.returncode, 0, r_stale_log.stderr)
            self.assertLess(r_stale_log.stdout.index("local:b"), r_stale_log.stdout.index("local:a"))
            # Updating 'a' at the exact same timestamp promotes 'a' ahead of 'b' via monotonic rowid (F13 + G4).
            with mock.patch("skillpack.engine.utc_now", return_value=same_sec):
                engine.upsert_local_records(
                    [{"id": "a", "kind": "logbook", "title": "Updated a", "body": "x2", "tags": ["logbook"]}],
                    ldir=stale_dir,
                )
            r_stale_reordered = run_cli(ENGINE, ["log", "list", "--limit", "2"], env=stale_env)
            self.assertEqual(r_stale_reordered.returncode, 0, r_stale_reordered.stderr)
            self.assertLess(r_stale_reordered.stdout.index("local:a"), r_stale_reordered.stdout.index("local:b"))
            # Upgraded schema must accept 'env' inserts cleanly (F1).
            self.assertEqual(
                run_cli(ENGINE, ["env", "set", "--id", "stale-env", "--title", "Env works", "--body", "py"], env=stale_env).returncode,
                0,
            )
            chk_stale = sqlite3.connect(f"file:{stale_dir / 'local.db'}?mode=ro", uri=True)
            try:
                self.assertEqual(chk_stale.execute("SELECT value FROM local_meta WHERE key='schema_version'").fetchone()[0], engine.LOCAL_SCHEMA_VERSION)
                stale_cols = {r[1] for r in chk_stale.execute("PRAGMA table_info(local_entries)").fetchall()}
                self.assertIn("source_slug", stale_cols)
                self.assertIn("relation", stale_cols)
                self.assertEqual(chk_stale.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                fts_pairs = chk_stale.execute("SELECT rowid, entry_id FROM local_fts ORDER BY rowid").fetchall()
                ent_pairs = chk_stale.execute("SELECT rowid, id FROM local_entries WHERE active=1 ORDER BY rowid").fetchall()
                self.assertEqual(fts_pairs, ent_pairs)
            finally:
                chk_stale.close()

            # F19: ArgumentParser diagnostics sanitize ESC controls.
            r_arg_esc = run_cli(ENGINE, ["stats", "extra\x1b[31m"], env=env)
            self.assertEqual(r_arg_esc.returncode, 2)
            self.assertNotIn("\x1b", r_arg_esc.stderr)
            self.assertIn("\\x1b", r_arg_esc.stderr)

            # F50 + F54 + F55 + F56: Case-distinct guides (with topic_aliases), .md.md companion links,
            # exact section fragment matching, and corpus-filtered searches excluding ordinary local hits.
            rw_case = sqlite3.connect(str(out_db))
            rw_case.execute(
                "INSERT INTO skills(name, description, files_json) VALUES ('docs', 'Case docs', ?)",
                (json.dumps(["SKILL.md", "Setup.md", "setup.md", "setup.md.md"]),),
            )
            for fn, body_txt in (
                ("SKILL.md", "# Docs\n"),
                ("Setup.md", "Upper Setup body.\n"),
                ("setup.md", "# Guide\n\nGuide body.\n\n# Setup\n\nExact setup sec.\n\n# Unrelated\n\nUnrelated body.\n"),
                ("setup.md.md", "Double md body.\n"),
            ):
                rw_case.execute(
                    "INSERT INTO skill_docs(skill_name, filename, title, body) VALUES ('docs', ?, ?, ?)",
                    (fn, fn, body_txt),
                )
            for seq_i, (sec_id, sec_hd, sec_bd) in enumerate(
                (
                    ("skill:docs/setup.md#guide", "Guide", "Guide body."),
                    ("skill:docs/setup.md#setup", "Setup", "Exact setup sec."),
                    ("skill:docs/setup.md#unrelated", "Unrelated", "Unrelated body."),
                ),
                1,
            ):
                rw_case.execute(
                    "INSERT INTO skill_sections(section_id, skill_name, filename, heading, level, seq, body) VALUES (?, 'docs', 'setup.md', ?, 1, ?, ?)",
                    (sec_id, sec_hd, seq_i, sec_bd),
                )
                rw_case.execute(
                    "INSERT INTO skill_sections_fts(heading, skill_name, filename, body, section_id) VALUES (?, 'docs', 'setup.md', ?, ?)",
                    (sec_hd, sec_bd, sec_id),
                )
            rw_case.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('default_skill', 'docs')")
            rw_case.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('topic_aliases_json', ?)", (json.dumps(["Setup"]),))
            rw_case.commit()
            rw_case.close()
            r_lower = run_cli(ENGINE, ["skill", "docs", "setup"], env=env)
            self.assertEqual(r_lower.returncode, 0, r_lower.stderr)
            self.assertIn("Exact setup sec.", r_lower.stdout)
            r_upper = run_cli(ENGINE, ["skill", "docs", "Setup"], env=env)
            self.assertEqual(r_upper.returncode, 0, r_upper.stderr)
            self.assertIn("Upper Setup body.", r_upper.stdout)
            r_amb = run_cli(ENGINE, ["skill", "docs", "SETUP"], env=env)
            self.assertNotEqual(r_amb.returncode, 0)
            self.assertIn("ambiguous topic", r_amb.stderr)
            # Topic alias preserves original spelling (F50).
            r_alias_upper = run_cli(ENGINE, ["skill", "Setup"], env=env)
            self.assertEqual(r_alias_upper.returncode, 0, r_alias_upper.stderr)
            self.assertIn("Upper Setup body.", r_alias_upper.stdout)
            r_alias_lower = run_cli(ENGINE, ["skill", "setup"], env=env)
            self.assertEqual(r_alias_lower.returncode, 0, r_alias_lower.stderr)
            self.assertIn("Exact setup sec.", r_alias_lower.stdout)
            r_alias_amb = run_cli(ENGINE, ["skill", "SETUP"], env=env)
            self.assertNotEqual(r_alias_amb.returncode, 0)
            self.assertIn("ambiguous topic", r_alias_amb.stderr)
            # .md.md companion lookup and retool_markdown collision preservation (F56).
            r_dbl = run_cli(ENGINE, ["skill", "docs", "setup.md.md"], env=env)
            self.assertEqual(r_dbl.returncode, 0, r_dbl.stderr)
            self.assertIn("Double md body.", r_dbl.stdout)
            self.assertNotIn("Exact setup sec.", r_dbl.stdout)
            r_sm_ex = run_cli(ENGINE, ["skill", "docs", "setup.md"], env=env)
            self.assertIn("Exact setup sec.", r_sm_ex.stdout)
            retooled_dbl = build_upstream.retool_markdown(
                "docs", "SKILL.md", "[Full](setup.md.md) and [Base](setup.md)", "op-python", ["setup", "setup.md"],
            )
            self.assertIn("`op-python skill docs setup.md.md`", retooled_dbl)
            self.assertIn("`op-python skill docs setup`", retooled_dbl)
            # Exact fragment matching after '#' (F54).
            r_sec_exact = run_cli(ENGINE, ["skill", "docs", "setup", "setup"], env=env)
            self.assertEqual(r_sec_exact.returncode, 0, r_sec_exact.stderr)
            self.assertIn("--- skill:docs/setup.md#setup ---", r_sec_exact.stdout)
            self.assertNotIn("Guide body.", r_sec_exact.stdout)
            self.assertNotIn("Unrelated body.", r_sec_exact.stdout)
            # Corpus filters --category / --tag exclude unrelated local FTS results while preserving [OVERRIDE] banner (F55).
            f55_env = {**env, "OPINIONATED_LOCAL_DIR": str(tmp_path / "f55-local")}
            self.assertEqual(run_cli(ENGINE, ["device", "set", "--id", "f55-dev", "--title", "pip device note", "--body", "pip local note"], env=f55_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["override", "add", "--id", "f55-ov", "--title", "pip ov", "--supersedes", "pip", "--body", "use uv"], env=f55_env).returncode, 0)
            r_cat_lim = run_cli(ENGINE, ["search", "pip", "--category", "packaging", "--limit", "1"], env=f55_env)
            self.assertEqual(r_cat_lim.returncode, 0, r_cat_lim.stderr)
            self.assertIn("[OVERRIDE] local:f55-ov", r_cat_lim.stdout)
            self.assertIn("[CORPUS]", r_cat_lim.stdout)
            self.assertNotIn("[DEVICE] local:f55-dev", r_cat_lim.stdout)
            r_tag_lim = run_cli(ENGINE, ["search", "pytest", "--tag", "pytest", "--limit", "1"], env=f55_env)
            self.assertIn("[CORPUS] corpus:boundary-396-note", r_tag_lim.stdout)
            self.assertNotIn("[DEVICE] local:f55-dev", r_tag_lim.stdout)
            r_absent = run_cli(ENGINE, ["search", "pip", "--category", "absent", "--limit", "1"], env=f55_env)
            self.assertNotIn("[DEVICE] local:f55-dev", r_absent.stdout)
            self.assertNotIn("[CORPUS]", r_absent.stdout)

            # Upstream schema_version mismatch fails closed cleanly.
            rw_sv = sqlite3.connect(str(out_db))
            rw_sv.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
            rw_sv.commit()
            rw_sv.close()
            self.assertNotEqual(run_cli(ENGINE, ["stats"], env=env).returncode, 0)
            rw_sv = sqlite3.connect(str(out_db))
            rw_sv.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
            rw_sv.commit()
            rw_sv.close()

            # Defense-in-depth: ESC/CR inserted directly into SQLite (and whitespace-only checked_against) are handled safely across ALL CLI views (F12/F19/F29/T4/T7).
            rw_esc = sqlite3.connect(str(out_db))
            rw_esc.execute(
                "INSERT INTO problems(slug, title, category, symptom, danger, fix, cause_reconciled, checked_against, audit_status) "
                "VALUES ('esc\x1braw', NULL, 'runtime', 'Raw \x1b[31mESC\x1b[0m symptom', 'Safe?\\rOverwritten!', 'Fix \x1b[31mline\x1b[0m', '2026\n\nrev', '   ', 'unaudited')".replace("\\r", "\r")
            )
            rw_esc.execute(
                "INSERT INTO problems_fts(symptom, title, cause, fix, tags, problem_id) "
                "SELECT symptom, '', '', fix, '', id FROM problems WHERE slug='esc\x1braw'"
            )
            rw_esc.commit()
            rw_esc.close()
            r_esc_search = run_cli(ENGINE, ["search", "symptom", "--source", "corpus"], env=env)
            self.assertEqual(r_esc_search.returncode, 0, r_esc_search.stderr)
            self.assertNotIn("\x1b", r_esc_search.stdout)
            self.assertIn("\\x1b", r_esc_search.stdout)
            r_esc_get = run_cli(ENGINE, ["get", "corpus:esc\x1braw"], env=env)
            self.assertNotIn("\x1b", r_esc_get.stdout)
            self.assertNotIn("\r", r_esc_get.stdout)
            self.assertIn("\\x1b", r_esc_get.stdout)
            self.assertIn("\\x0d", r_esc_get.stdout)
            self.assertIn("2026\n\nrev", r_esc_get.stdout)
            rw_esc = sqlite3.connect(str(out_db))
            rw_esc.execute("DELETE FROM problems_fts WHERE problem_id IN (SELECT id FROM problems WHERE slug='esc\x1braw')")
            rw_esc.execute("DELETE FROM problems WHERE slug='esc\x1braw'")
            rw_esc.commit()
            rw_esc.close()

            # Skill list/toc/banner, log/device/env list, asset --list, context, stats escaping + id whitespace/ctrl checks (Fable F19/F20/F31/T4/T7, Astra F19/F30).
            self.assertNotEqual(run_cli(ENGINE, ["override", "add", "--id", "foo ", "--title", "Bad", "--supersedes", "rule", "--body", "x"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["log", "add", "--id", "esc-log", "--title", "Log\x1b[31mEntry", "--body", "b"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["device", "set", "--id", "esc-dev", "--title", "Dev\x1b[31mEntry", "--body", "b"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["env", "set", "--id", "esc-env", "--title", "Env\x1b[31mEntry", "--body", "b"], env=env).returncode, 0)
            r_bad_id = run_cli(ENGINE, ["override", "add", "--id", "bad\nid", "--title", "Bad", "--supersedes", "rule", "--body", "x"], env=env)
            self.assertNotEqual(r_bad_id.returncode, 0)
            self.assertIn("invalid", r_bad_id.stderr)
            self.assertEqual(run_cli(ENGINE, [
                "override", "add", "--id", "tab-ov", "--title", "Tab\x1bTitle", "--supersedes", "old\x1bcmd", "--body", "line\tcol\x1b[0m",
            ], env=env).returncode, 0)
            for sub_cmd in (
                ["override", "list"],
                ["search", "Tab"],
                ["get", "local:tab-ov"],
                ["skill", "py-core"],
                ["context"],
                ["log", "list"],
                ["device", "list"],
                ["env", "list"],
            ):
                r_chk = run_cli(ENGINE, sub_cmd, env=env)
                self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
                self.assertNotIn("\x1b", r_chk.stdout)
                self.assertIn("\\x1b", r_chk.stdout)
            rw_sk = sqlite3.connect(str(out_db))
            rw_sk.execute("UPDATE skills SET description = 'Desc\x1b[31mEsc' WHERE name = 'py-core'")
            rw_sk.execute("UPDATE skill_sections SET heading = 'Head\x1b[31mEsc' WHERE skill_name = 'py-core' AND filename = 'SKILL.md'")
            rw_sk.execute(
                "UPDATE skill_sections_fts SET heading = 'Head\x1b[31mEsc' "
                "WHERE section_id IN (SELECT section_id FROM skill_sections WHERE skill_name = 'py-core' AND filename = 'SKILL.md')"
            )
            rw_sk.execute("UPDATE meta SET value = '5\x1b[31m' WHERE key = 'corpus_count'")
            rw_sk.commit()
            rw_sk.close()
            for sk_cmd in (["skill"], ["skill", "py-core", "--toc"], ["context"], ["stats"]):
                r_skc = run_cli(ENGINE, sk_cmd, env=env)
                self.assertNotIn("\x1b", r_skc.stdout)
                self.assertIn("\\x1b", r_skc.stdout)
            rw_sk = sqlite3.connect(str(out_db))
            rw_sk.execute("UPDATE skills SET description = 'Core Python guide.' WHERE name = 'py-core'")
            rw_sk.execute("UPDATE meta SET value = '5' WHERE key = 'corpus_count'")
            rw_sk.commit()
            rw_sk.close()
            self.assertFalse((Path(env["OPINIONATED_LOCAL_DIR"]) / "local.jsonl").exists())
            raw_db_recs = _load_local_db_recs(env["OPINIONATED_LOCAL_DIR"])
            self.assertEqual(raw_db_recs["tab-ov"]["summary"], "line\tcol\x1b[0m")
            self.assertEqual(run_cli(ENGINE, ["override", "remove", "tab-ov"], env=env).returncode, 0)

            # Auto-generated IDs disambiguate colliding titles under lock while same-kind same-title and explicit --id update in place (Astra F20, Fable F30).
            self.assertEqual(run_cli(ENGINE, ["env", "set", "--title", "Python", "--body", "3.12"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["env", "set", "--title", "Python", "--body", "3.13"], env=env).returncode, 0)
            py_recs = _load_local_db_recs(env["OPINIONATED_LOCAL_DIR"])
            self.assertEqual(py_recs["env-python"]["body"], "3.13")
            self.assertNotIn("env-python-2", py_recs)

            for title in ("C++", "C#", "環境", "設定"):
                self.assertEqual(run_cli(ENGINE, ["override", "add", "--title", title, "--supersedes", "rule", "--body", f"rule for {title}"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["override", "add", "--title", "C#", "--supersedes", "rule", "--body", "updated C# rule"], env=env).returncode, 0)
            ov_coll = _load_local_db_recs(env["OPINIONATED_LOCAL_DIR"])
            for eid in ("override-c", "override-c-2", "override-entry", "override-entry-2"):
                self.assertTrue(ov_coll[eid]["active"], eid)
            self.assertEqual(ov_coll["override-c-2"]["body"], "updated C# rule")
            self.assertNotIn("override-c-3", ov_coll)
            self.assertEqual(run_cli(ENGINE, ["override", "add", "--id", "override-c", "--title", "C++ updated", "--supersedes", "rule", "--body", "v2"], env=env).returncode, 0)
            ov_coll2 = _load_local_db_recs(env["OPINIONATED_LOCAL_DIR"])
            self.assertEqual(ov_coll2["override-c"]["title"], "C++ updated")
            for eid in ("override-c", "override-c-2", "override-entry", "override-entry-2"):
                self.assertEqual(run_cli(ENGINE, ["override", "remove", eid], env=env).returncode, 0)

            # Repeated same-title logbook events get distinct IDs; legacy spaced IDs migrated from JSONL remain deactivatable (Astra F30/F39/T10).
            self.assertEqual(run_cli(ENGINE, ["log", "add", "--title", "Deploy", "--body", "first"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["log", "add", "--title", "Deploy", "--body", "second"], env=env).returncode, 0)
            log_recs = [
                r for r in _load_local_db_recs(env["OPINIONATED_LOCAL_DIR"]).values()
                if r.get("kind") == "logbook" and r.get("title") == "Deploy" and r.get("active")
            ]
            self.assertEqual(len(log_recs), 2, log_recs)
            self.assertFalse((Path(env["OPINIONATED_LOCAL_DIR"]) / "local.jsonl").exists())
            leg_dir = tmp_path / "legacy-spaced-ov"
            leg_dir.mkdir()
            leg_jsonl = leg_dir / "local.jsonl"
            leg_jsonl.write_text(
                json.dumps({
                    "id": "keep ", "kind": "override", "title": "Legacy spaced",
                    "body": "old", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z", "active": True,
                }) + "\n",
                encoding="utf-8",
            )
            leg_env = {**env, "OPINIONATED_LOCAL_DIR": str(leg_dir)}
            self.assertEqual(run_cli(ENGINE, ["override", "remove", "keep "], env=leg_env).returncode, 0)
            self.assertFalse(_load_local_db_recs(leg_dir)["keep "]["active"])

            # ok with 2,825-char audit_note and cause_reconciled.
            g_ok = run_cli(ENGINE, ["get", "wheel-build-missing-headers"], env=env)
            self.assertIn("AUDIT: ok, confidence: high", g_ok.stdout)
            self.assertIn("AUDIT NOTE:", g_ok.stdout)
            self.assertIn("pass -v for full audit note", g_ok.stdout)
            self.assertIn("CAUSE above rewritten 2026-11-09", g_ok.stdout)
            self.assertNotIn("A" * 2825, g_ok.stdout)

            g_ok_v = run_cli(ENGINE, ["get", "wheel-build-missing-headers", "-v"], env=env)
            self.assertIn("A" * 2825, g_ok_v.stdout)
            self.assertIn("https://example.invalid/wheel-headers", g_ok_v.stdout)

            # Exact 395 vs 396 char audit_note boundary.
            g_395 = run_cli(ENGINE, ["get", "boundary-395-note"], env=env)
            self.assertIn("B" * 395, g_395.stdout)
            self.assertNotIn("pass -v", g_395.stdout)

            g_396 = run_cli(ENGINE, ["get", "boundary-396-note"], env=env)
            self.assertIn("pass -v for full audit note", g_396.stdout)
            self.assertNotIn("C" * 396, g_396.stdout)

            # Unaudited shows confidence and sources; danger + checked flags appear.
            g_un = run_cli(ENGINE, ["get", "unaudited-pip-break-system"], env=env)
            self.assertIn("NOT INDEPENDENTLY AUDITED (status: unaudited, confidence: low)", g_un.stdout)
            self.assertIn("!! DANGER: Can corrupt distro package manager state.", g_un.stdout)
            self.assertIn("https://example.invalid/pep668", g_un.stdout)

            # Simulate NULL audit_status and missing sources in SQLite directly.
            rw = sqlite3.connect(str(out_db))
            rw.execute("UPDATE problems SET audit_status = NULL WHERE slug = 'unaudited-pip-break-system'")
            rw.execute("DELETE FROM problem_sources WHERE problem_id = (SELECT id FROM problems WHERE slug = 'corrected-without-note')")
            rw.commit()
            rw.close()

            self.assertIn("UNAUDITED", run_cli(ENGINE, ["search", "externally-managed-environment", "--source", "corpus"], env=env).stdout)
            self.assertIn("NOT INDEPENDENTLY AUDITED", run_cli(ENGINE, ["get", "unaudited-pip-break-system"], env=env).stdout)
            self.assertIn("NO CITED SOURCES ATTACHED", run_cli(ENGINE, ["get", "corrected-without-note"], env=env).stdout)

    def test_overrides_local_concurrency_and_resilience(self):
        with tempfile.TemporaryDirectory() as tmp:
            special_dir = Path(tmp) / "dir?with#pct%50"
            special_dir.mkdir()
            skills_root = special_dir / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(special_dir)
            out_db = special_dir / "up#stream?.db"
            ldir = special_dir / "loc%al#dir"
            pack = _sample_pack()
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=pack)

            env = {"OPINIONATED_UPSTREAM_DB": str(out_db), "OPINIONATED_LOCAL_DIR": str(ldir)}

            self.assertEqual(run_cli(ENGINE, [
                "override", "add",
                "--id", "no-system-pip",
                "--title", "Never install into system Python",
                "--supersedes", "pip install",
                "--body", "Use .venv always.",
            ], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "override", "add",
                "--id", "second-ov",
                "--title", "Second override",
                "--supersedes", "other tool",
                "--body", "Extra rule.",
            ], env=env).returncode, 0)

            # Missing upstream DB still works with override list (file::memory: uri=True).
            missing_up_env = {"OPINIONATED_UPSTREAM_DB": "/nonexistent/up.db", "OPINIONATED_LOCAL_DIR": str(ldir)}
            r_miss = run_cli(ENGINE, ["override", "list"], env=missing_up_env)
            self.assertEqual(r_miss.returncode, 0, r_miss.stderr)
            self.assertIn("local:no-system-pip", r_miss.stdout)

            # Override notice uses FTS5 diacritics and does NOT eat into --limit 1 budget (even body-only or 2-char token).
            self.assertEqual(run_cli(ENGINE, [
                "override", "add",
                "--id", "uv-body-ov",
                "--title", "Café rule override",
                "--summary", "Unrelated summary",
                "--supersedes", "pipenv",
                "--body", "Prefer modern launcher for zq99body installs.",
            ], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "override", "add",
                "--id", "py-2char-ov",
                "--title", "Short py launcher rule",
                "--summary", "Short rule",
                "--supersedes", "python3 -m",
                "--body", "Use py wrapper.",
            ], env=env).returncode, 0)
            srch_c = run_cli(ENGINE, ["search", "pip", "--source", "corpus", "--limit", "1"], env=env)
            self.assertEqual(srch_c.returncode, 0, srch_c.stderr)
            self.assertIn("[OVERRIDE] local:no-system-pip", srch_c.stdout)
            self.assertIn("additional active override(s)", srch_c.stdout)
            self.assertEqual(len([ln for ln in srch_c.stdout.splitlines() if ln.startswith("[CORPUS]")]), 1)

            # Diacritic-insensitive notice: 'cafe' matches 'Café'.
            srch_diac = run_cli(ENGINE, ["search", "cafe", "--limit", "1"], env=env)
            self.assertIn("[OVERRIDE] local:uv-body-ov", srch_diac.stdout)

            # True body-only match ('zq99body' is NOT in title, summary, or supersedes) surfaces notice alongside 1 competing corpus hit under --limit 1.
            rw_b = sqlite3.connect(str(out_db))
            rw_cur = rw_b.execute(
                "INSERT INTO problems(slug, title, category, symptom, cause, fix, verify, severity, frequency, danger, audit_status, audit_confidence, audit_note, cause_reconciled, checked_against) "
                "VALUES ('zq99-competing', 'Other', 'packaging', 'zq99body competing corpus hit', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"
            )
            rw_b.execute(
                "INSERT INTO problems_fts(symptom, title, cause, fix, tags, problem_id) "
                "VALUES ('zq99body competing corpus hit', 'Other', '', 'Fix', '', ?)",
                (rw_cur.lastrowid,),
            )
            rw_b.commit()
            rw_b.close()
            srch_body = run_cli(ENGINE, ["search", "zq99body", "--limit", "1"], env=env)
            self.assertIn("[OVERRIDE] local:uv-body-ov", srch_body.stdout)
            self.assertEqual(len([ln for ln in srch_body.stdout.splitlines() if ln.startswith("[CORPUS]")]), 1)

            # Two-char token 'py' surfaces override AND 1 ordinary result within --limit 1.
            srch_short = run_cli(ENGINE, ["search", "py", "--limit", "1"], env=env)
            self.assertIn("[OVERRIDE] local:py-2char-ov", srch_short.stdout)
            self.assertEqual(len([ln for ln in srch_short.stdout.splitlines() if ln.startswith(("[SKILL]", "[CORPUS]"))]), 1)

            # Cross-kind ID reuse is rejected under lock without altering existing override.
            r_cross = run_cli(ENGINE, ["log", "add", "--id", "uv-body-ov", "--title", "Overwrite attempt", "--body", "bad"], env=env)
            self.assertNotEqual(r_cross.returncode, 0)
            self.assertIn("already exists as override", r_cross.stderr)

            # Override banner surfaces once per multi-ID get call even when unrelated.
            get_c = run_cli(ENGINE, ["get", "corpus:corrected-without-note"], env=env)
            self.assertIn("ACTIVE LOCAL OVERRIDES", get_c.stdout)
            self.assertIn("local:no-system-pip", get_c.stdout)

            get_multi = run_cli(
                ENGINE,
                ["get", "local:no-system-pip", "corpus:corrected-without-note", "corpus:zq99-competing"],
                env=env,
            )
            self.assertEqual(get_multi.returncode, 0, get_multi.stderr)
            self.assertEqual(get_multi.stdout.count("!! ACTIVE LOCAL OVERRIDES"), 1)
            self.assertIn("corrected-without-note", get_multi.stdout)
            self.assertIn("zq99-competing", get_multi.stdout)

            # context prints full active override bodies inline without requiring get local:*.
            ctx_full = run_cli(ENGINE, ["context"], env=env)
            self.assertEqual(ctx_full.returncode, 0, ctx_full.stderr)
            self.assertIn("Prefer modern launcher for zq99body installs.", ctx_full.stdout)
            self.assertIn("Use .venv always.", ctx_full.stdout)

            # search --read N returns summary rows plus full record bodies in one call without duplicating override banners.
            srch_read = run_cli(ENGINE, ["search", "pip", "--limit", "2", "--read", "2"], env=env)
            self.assertEqual(srch_read.returncode, 0, srch_read.stderr)
            self.assertIn("--- FULL RECORDS (top 2) ---", srch_read.stdout)
            self.assertIn("id: corpus:", srch_read.stdout)
            self.assertEqual(srch_read.stdout.count("!! ACTIVE LOCAL OVERRIDES"), 0)
            self.assertNotEqual(run_cli(ENGINE, ["search", "pip", "--read", "-1"], env=env).returncode, 0)

            # --source local returns local env/device/logbook even when overrides matched banner.
            self.assertEqual(run_cli(ENGINE, [
                "env", "set", "--id", "pip-env", "--title", "pip env note", "--body", "pip venv details",
            ], env=env).returncode, 0)
            srch_l = run_cli(ENGINE, ["search", "pip", "--source", "local", "--limit", "1"], env=env)
            self.assertIn("[ENV] local:pip-env", srch_l.stdout)

            # Legacy JSONL one-time migration handles corrupt JSON, huge-int ValueError, unpaired surrogate, non-string summary, and no trailing newline.
            mig_dir = special_dir / "legacy-mig#test?"
            mig_dir.mkdir()
            jsonl = mig_dir / "local.jsonl"
            jsonl.write_text(
                "{not-json}\n"
                + '{"id":"big-int","kind":"env","title":"t","body":"' + ("1" * 5000) + '","num":' + ("9" * 5000) + "}\n"
                + '{"id":"bad-surr","kind":"env","title":"\\ud800","body":"x"}\n'
                + '{"id":"bad-sum","kind":"env","title":"t","summary":123,"body":"x"}\n'
                + json.dumps({
                    "id": "same-ns-env",
                    "kind": "env",
                    "title": "Equal-mtime env entry",
                    "body": "Migrated from legacy JSONL.",
                    "tags": ["env"],
                    "active": True,
                }),  # no trailing newline
                encoding="utf-8",
            )
            mig_env = {**env, "OPINIONATED_LOCAL_DIR": str(mig_dir)}
            ctx = run_cli(ENGINE, ["context"], env=mig_env)
            self.assertEqual(ctx.returncode, 0, ctx.stderr)
            self.assertIn("local:same-ns-env", ctx.stdout)
            self.assertNotIn("bad-surr", ctx.stdout)
            self.assertNotIn("bad-sum", ctx.stdout)
            self.assertNotIn("big-int", ctx.stdout)
            # Subsequent SQLite edits persist even if local.jsonl remains untouched (idempotent via imported_jsonl_sha256).
            self.assertEqual(run_cli(ENGINE, ["local", "edit", "same-ns-env", "--title", "Edited after migration"], env=mig_env).returncode, 0)
            self.assertIn("Edited after migration", run_cli(ENGINE, ["context"], env=mig_env).stdout)

            # Local schema_version mismatch, missing PK/CHECK, bad local_entries cols, and non-FTS5/view local_fts
            # fail closed on BOTH reads and writes without attaching or overwriting invalid DB (F4).
            self.assertFalse(hasattr(engine, "open_local_rw"))
            import shutil
            ldb_path = ldir / "local.db"
            tamper_dir = special_dir / "tamper-local"
            tamper_dir.mkdir(mode=0o700)
            tamper_db = tamper_dir / "local.db"
            tamper_env = {**env, "OPINIONATED_LOCAL_DIR": str(tamper_dir)}
            for mut_sql in (
                "UPDATE local_meta SET value = '999' WHERE key = 'schema_version'",
                "DROP TABLE local_fts; CREATE TABLE local_fts (title TEXT, entry_id TEXT);",
                "DROP TABLE local_fts; CREATE VIRTUAL TABLE local_fts USING fts5(title);",
                "DROP TABLE local_fts; CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, content='');",
                "DROP TABLE local_fts; CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body UNINDEXED, entry_id UNINDEXED);",
                "DROP TABLE local_entries; CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT, active INTEGER);",
                (
                    "DROP TABLE local_entries; CREATE TABLE local_entries ("
                    "id TEXT, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                    "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                    "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '', "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                ),
                (
                    "DROP TABLE local_entries; CREATE TABLE local_entries ("
                    "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('OVERRIDE', 'DEVICE', 'LOGBOOK')), "
                    "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                ),
                (
                    "DROP TABLE local_entries; CREATE TABLE local_entries ("
                    "id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
                    "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                ),
                (
                    "ALTER TABLE local_entries RENAME TO local_entries_raw; "
                    "CREATE VIEW local_entries AS SELECT id, kind, title, summary, body, tags, supersedes, created_at, updated_at, active "
                    "FROM local_entries_raw WHERE active = 0;"
                ),
                (
                    "ALTER TABLE local_meta RENAME TO local_meta_raw; "
                    "CREATE VIEW local_meta AS SELECT key, value FROM local_meta_raw;"
                ),
            ):
                shutil.copy2(ldb_path, tamper_db)
                lconn = sqlite3.connect(str(tamper_db))
                lconn.executescript(mut_sql)
                lconn.commit()
                lconn.close()
                r_tamper = run_cli(ENGINE, ["context"], env=tamper_env)
                self.assertEqual(r_tamper.returncode, 0, r_tamper.stderr)
                self.assertIn("Local overrides could not be loaded.", r_tamper.stderr)
                self.assertNotIn("local:no-system-pip", r_tamper.stdout)
                r_tamper_w = run_cli(
                    ENGINE, ["device", "set", "--id", "x", "--title", "X", "--body", "Y"], env=tamper_env
                )
                self.assertNotEqual(r_tamper_w.returncode, 0)
            # Confirm schema_version='999' stayed '999' after refused write.
            shutil.copy2(ldb_path, tamper_db)
            lconn = sqlite3.connect(str(tamper_db))
            lconn.execute("UPDATE local_meta SET value = '999' WHERE key = 'schema_version'")
            lconn.commit()
            lconn.close()
            self.assertNotEqual(
                run_cli(ENGINE, ["device", "set", "--id", "x", "--title", "X", "--body", "Y"], env=tamper_env).returncode,
                0,
            )
            chk_t = sqlite3.connect(str(tamper_db))
            self.assertEqual(chk_t.execute("SELECT value FROM local_meta WHERE key='schema_version'").fetchone()[0], "999")
            chk_t.close()

            # Interrupted migration rolls back atomically with zero partial schema left (F3).
            atom_dir = special_dir / "atomic-mig"
            atom_dir.mkdir(mode=0o700)
            atom_conn = sqlite3.connect(str(atom_dir / "local.db"))
            atom_conn.executescript(
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "INSERT INTO local_entries VALUES ('k1','override','T','S','B','t','s','','',1);"
            )
            atom_conn.commit()
            atom_conn.close()
            with mock.patch("skillpack.engine._upsert_entries_tx", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    engine.upsert_local_records([{"id": "k2", "kind": "env", "title": "E", "body": "B"}], ldir=atom_dir)
            chk_atom = sqlite3.connect(str(atom_dir / "local.db"))
            self.assertIsNone(chk_atom.execute("SELECT 1 FROM sqlite_master WHERE name='local_fts'").fetchone())
            self.assertIsNone(chk_atom.execute("SELECT 1 FROM sqlite_master WHERE name='local_meta'").fetchone())
            chk_atom.close()

            if os.geteuid() != 0:
                shutil.copy2(ldb_path, tamper_db)
                lconn = sqlite3.connect(str(tamper_db))
                lconn.execute("UPDATE local_meta SET value = '999' WHERE key = 'schema_version'")
                lconn.commit()
                lconn.close()
                os.chmod(tamper_dir, 0o555)
                try:
                    r_ro_fail = run_cli(ENGINE, ["context"], env=tamper_env)
                    self.assertEqual(r_ro_fail.returncode, 0)
                    self.assertIn("Local overrides could not be loaded.", r_ro_fail.stderr)
                    self.assertNotIn("local:no-system-pip", r_ro_fail.stdout)
                finally:
                    os.chmod(tamper_dir, 0o755)

            # Rebuild upstream.db completely; local.db persists.
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=pack)
            self.assertIn("local:pip-env", run_cli(ENGINE, ["context"], env=env).stdout)

            # override remove refuses non-override IDs; deactivating hides from bare get and marks get local: INACTIVE + [ARCHIVED].
            self.assertNotEqual(run_cli(ENGINE, ["override", "remove", "pip-env"], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["override", "remove", "no-system-pip"], env=env).returncode, 0)
            self.assertNotEqual(run_cli(ENGINE, ["get", "no-system-pip"], env=env).returncode, 0)
            g_inact = run_cli(ENGINE, ["get", "local:no-system-pip"], env=env)
            self.assertEqual(g_inact.returncode, 0, g_inact.stderr)
            self.assertIn("[INACTIVE OVERRIDE]", g_inact.stdout)
            self.assertIn("[ARCHIVED]", g_inact.stdout)
            self.assertIn("status: inactive", g_inact.stdout)
            self.assertNotIn("local:no-system-pip", run_cli(ENGINE, ["search", "pip", "--source", "corpus"], env=env).stdout)

            # Discover --save --json includes allowlisted probes and writes local.db only.
            disc = run_cli(ENGINE, ["discover", "--save", "--json"], env=env)
            self.assertEqual(disc.returncode, 0, disc.stderr)
            djson = json.loads(disc.stdout)
            self.assertIn("python_version", djson["probes"])
            self.assertIn("os_uname", djson["probes"])
            self.assertFalse((ldir / "local.jsonl").exists())

            # Concurrent writers and concurrent readers under flock: all 8 conc-* persisted.
            # Seed a persistent log entry BEFORE concurrent writes + reads so every reader must observe consistent local.db.
            self.assertEqual(run_cli(ENGINE, ["log", "add", "--id", "seed-log", "--title", "Seed log", "--body", "ok"], env=env).returncode, 0)
            conc_imp = special_dir / "conc-imp"
            conc_imp.mkdir()
            (conc_imp / "SKILL.md").write_text("# Conc\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n| T7 | pip | uv pip |\n", encoding="utf-8")

            def write_worker(idx):
                return run_cli(ENGINE, ["log", "add", "--id", f"conc-{idx}", "--title", f"C{idx}", "--body", "ok"], env=env).returncode

            def import_worker(_idx):
                return run_cli(ENGINE, ["import-local", str(conc_imp), "--yes"], env=env).returncode

            def read_worker(_idx):
                res = run_cli(ENGINE, ["log", "list", "--limit", "20"], env=env)
                return res.returncode == 0 and "local:seed-log" in res.stdout and "could not be loaded" not in res.stderr

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = (
                    [pool.submit(write_worker, i) for i in range(8)]
                    + [pool.submit(import_worker, i) for i in range(2)]
                    + [pool.submit(read_worker, i) for i in range(4)]
                )
                self.assertEqual([f.result() for f in futs[:10]], [0] * 10)
                self.assertTrue(all(f.result() for f in futs[10:]))
            logs_out = run_cli(ENGINE, ["log", "list", "--limit", "20"], env=env).stdout
            for i in range(8):
                self.assertIn(f"local:conc-{i}", logs_out)
            self.assertIn("-t7", run_cli(ENGINE, ["override", "list"], env=env).stdout)

            # Deleting legacy local.jsonl preserves canonical local.db entries cleanly.
            jsonl.unlink()
            self.assertIn("local:same-ns-env", run_cli(ENGINE, ["context"], env=mig_env).stdout)

    def test_skill_assets_import_local_and_scout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            sha = _write_sample_skills(skills_root, include_scout=True)
            corpus, cats = _write_sample_corpus(tmp_path)
            out_db = tmp_path / "upstream.db"
            pack = _sample_pack(asset_sha=sha)
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=pack)
            env = {
                "OPINIONATED_UPSTREAM_DB": str(out_db),
                "OPINIONATED_LOCAL_DIR": str(tmp_path / "local"),
            }

            # Topic alias + section argument works.
            r_ts = run_cli(ENGINE, ["skill", "venv", "Create venv"], env=env)
            self.assertEqual(r_ts.returncode, 0, r_ts.stderr)
            self.assertIn("python3 -m venv .venv", r_ts.stdout)

            # >30 KB UTF-8 bytes doc summarizes unless --full.
            r_big = run_cli(ENGINE, ["skill", "py-core", "typing"], env=env)
            self.assertEqual(r_big.returncode, 0, r_big.stderr)
            self.assertIn("Fetch one section:", r_big.stdout)
            self.assertGreater(len(run_cli(ENGINE, ["skill", "py-core", "typing", "--full"], env=env).stdout.encode("utf-8")), 30000)

            # Asset extraction: mode + companion + no-clobber without --force + symlink/parent symlink rejection.
            dest = tmp_path / "out" / "scaffold.py"
            self.assertEqual(run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(dest)], env=env).returncode, 0)
            self.assertTrue((dest.parent / "pyproject.toml.tmpl").is_file())
            self.assertEqual(dest.stat().st_mode & 0o111, 0o111)
            self.assertNotEqual(run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(dest)], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(dest), "--force"], env=env).returncode, 0)

            sym_parent = tmp_path / "sym-parent"
            sym_parent.symlink_to(tmp_path / "out")
            self.assertNotEqual(run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(sym_parent / "new.py")], env=env).returncode, 0)

            # Destination filename collision with companion asset (or between companions) aborts before writing any file (F10).
            coll_dir = tmp_path / "coll-out"
            coll_dir.mkdir()
            coll_target = coll_dir / "pyproject.toml.tmpl"
            r_coll = run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(coll_target), "--force"], env=env)
            self.assertNotEqual(r_coll.returncode, 0)
            self.assertIn("destination filename collision", r_coll.stderr)
            self.assertFalse(coll_target.exists())

            coll_db = tmp_path / "coll-comp.db"
            import shutil
            shutil.copy2(out_db, coll_db)
            rw_coll = sqlite3.connect(str(coll_db))
            rw_coll.execute(
                "INSERT INTO assets(name, skill_name, filename, content, mode, size, sha256) "
                "VALUES ('py-packaging/dup.tmpl', 'py-packaging', 'pyproject.toml.tmpl', ?, ?, ?, ?)",
                (b"dup", 0o644, 3, hashlib.sha256(b"dup").hexdigest()),
            )
            rw_coll.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('asset_companions_json', ?)",
                (json.dumps({"py-packaging/scaffold.py": ["py-packaging/pyproject.toml.tmpl", "py-packaging/dup.tmpl"]}),),
            )
            rw_coll.commit()
            rw_coll.close()
            coll_dir2 = tmp_path / "coll-out2"
            r_coll2 = run_cli(
                ENGINE,
                ["asset", "py-packaging/scaffold.py", str(coll_dir2 / "main.py")],
                env={"OPINIONATED_UPSTREAM_DB": str(coll_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "local")},
            )
            self.assertNotEqual(r_coll2.returncode, 0)
            self.assertIn("destination filename collision", r_coll2.stderr)
            self.assertFalse(coll_dir2.exists())

            # Companion already exists without --force aborts BEFORE writing primary asset; missing companion in DB aborts cleanly (Fable F24/Astra F25).
            comp_exist_dir = tmp_path / "comp-exists"
            comp_exist_dir.mkdir()
            (comp_exist_dir / "pyproject.toml.tmpl").write_text("existing", encoding="utf-8")
            r_comp_ex = run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(comp_exist_dir / "new.py")], env=env)
            self.assertNotEqual(r_comp_ex.returncode, 0)
            self.assertIn("destination already exists", r_comp_ex.stderr)
            self.assertFalse((comp_exist_dir / "new.py").exists())

            rw_miss = sqlite3.connect(str(coll_db))
            rw_miss.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('asset_companions_json', ?)",
                (json.dumps({"py-packaging/scaffold.py": ["py-packaging/missing\x1b.tmpl"]}),),
            )
            rw_miss.execute(
                "INSERT INTO assets(name, skill_name, filename, content, mode, size, sha256) "
                "VALUES ('py-packaging/escfn', 'py-packaging', 'esc\x1b.txt', ?, ?, ?, ?)",
                (b"x", 0o644, 1, hashlib.sha256(b"x").hexdigest()),
            )
            rw_miss.execute(
                "INSERT INTO assets(name, skill_name, filename, content, mode, size, sha256) "
                "VALUES ('py-packaging/esc\x1b[31mitem', 'py-packaging', 'item.txt', ?, ?, ?, ?)",
                (b"x", 0o644, "1\x1b[31m", "dead\x1bbeef0000"),
            )
            rw_miss.commit()
            rw_miss.close()
            miss_dir = tmp_path / "miss-comp-out"
            coll_env = {"OPINIONATED_UPSTREAM_DB": str(coll_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "local")}
            r_alist = run_cli(ENGINE, ["asset", "--list"], env=coll_env)
            self.assertNotIn("\x1b", r_alist.stdout)
            self.assertIn("\\x1b", r_alist.stdout)
            r_esc_sz = run_cli(ENGINE, ["asset", "py-packaging/esc\x1b[31mitem", str(miss_dir / "item.txt")], env=coll_env)
            self.assertEqual(r_esc_sz.returncode, 0, r_esc_sz.stderr)
            self.assertNotIn("\x1b", r_esc_sz.stdout)
            self.assertIn("1\\x1b[31m bytes", r_esc_sz.stdout)
            r_escfn = run_cli(ENGINE, ["asset", "py-packaging/escfn", str(miss_dir / "out.txt")], env=coll_env)
            self.assertEqual(r_escfn.returncode, 0, r_escfn.stderr)
            self.assertNotIn("\x1b", r_escfn.stdout)
            r_escfn_dir = run_cli(ENGINE, ["asset", "py-packaging/escfn", str(miss_dir)], env=coll_env)
            self.assertEqual(r_escfn_dir.returncode, 0, r_escfn_dir.stderr)
            self.assertNotIn("\x1b", r_escfn_dir.stdout)
            self.assertIn("\\x1b", r_escfn_dir.stdout)
            import shutil
            shutil.rmtree(miss_dir)
            r_miss = run_cli(
                ENGINE,
                ["asset", "py-packaging/scaffold.py", str(miss_dir / "main.py")],
                env=coll_env,
            )
            self.assertNotEqual(r_miss.returncode, 0)
            self.assertIn("missing companion asset", r_miss.stderr)
            self.assertNotIn("\x1b", r_miss.stderr)
            self.assertIn("\\x1b", r_miss.stderr)
            self.assertFalse(miss_dir.exists())

            # Unvalidated/tampered asset permissions or content types fail BEFORE creating directories or writing files (F45/F49/T15).
            for bad_mode_name, bad_mode_val in (("text-mode", "badmode"), ("setuid-mode", 0o4755)):
                rw_mode = sqlite3.connect(str(coll_db))
                rw_mode.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES ('asset_companions_json', ?)",
                    (json.dumps({"py-packaging/scaffold.py": ["py-packaging/pyproject.toml.tmpl"]}),),
                )
                rw_mode.execute(
                    "UPDATE assets SET mode = ? WHERE name = 'py-packaging/pyproject.toml.tmpl'",
                    (bad_mode_val,),
                )
                rw_mode.commit()
                rw_mode.close()
                mode_out = tmp_path / f"bad-mode-{bad_mode_name}"
                r_bad_mode = run_cli(
                    ENGINE,
                    ["asset", "py-packaging/scaffold.py", str(mode_out / "main.py")],
                    env=coll_env,
                )
                self.assertNotEqual(r_bad_mode.returncode, 0)
                self.assertIn("unsafe asset mode", r_bad_mode.stderr)
                self.assertFalse(mode_out.exists())
                r_list_mode = run_cli(ENGINE, ["asset", "--list"], env=coll_env)
                self.assertEqual(r_list_mode.returncode, 0, r_list_mode.stderr)
            # Restore valid companion mode, then test invalid companion content type under --force and nonexistent target dir (F49).
            rw_content = sqlite3.connect(str(coll_db))
            rw_content.execute("UPDATE assets SET mode = ? WHERE name = 'py-packaging/pyproject.toml.tmpl'", (0o644,))
            rw_content.execute("UPDATE assets SET content = 'not-bytes-payload' WHERE name = 'py-packaging/pyproject.toml.tmpl'")
            rw_content.commit()
            rw_content.close()
            force_keep_dir = tmp_path / "force-keep-dir"
            force_keep_dir.mkdir()
            force_keep_file = force_keep_dir / "main.py"
            force_keep_file.write_bytes(b"ORIGINAL_KEEP")
            r_bad_force = run_cli(
                ENGINE,
                ["asset", "py-packaging/scaffold.py", str(force_keep_file), "--force"],
                env=coll_env,
            )
            self.assertNotEqual(r_bad_force.returncode, 0)
            self.assertIn("unsafe asset content type", r_bad_force.stderr)
            self.assertEqual(force_keep_file.read_bytes(), b"ORIGINAL_KEEP")
            nonexist_out = tmp_path / "no-such-asset-dir" / "main.py"
            self.assertNotEqual(run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(nonexist_out)], env=coll_env).returncode, 0)
            self.assertFalse(nonexist_out.parent.exists())
            rw_sc_mode = sqlite3.connect(str(coll_db))
            rw_sc_blob = rw_sc_mode.execute("SELECT content, sha256 FROM assets WHERE name = 'luddite-scout/scout'").fetchone()
            rw_sc_mode.execute("UPDATE assets SET mode = ? WHERE name = 'luddite-scout/scout'", (0o4755,))
            rw_sc_mode.commit()
            rw_sc_mode.close()
            if rw_sc_blob is not None:
                r_sc_mode = run_cli(
                    ENGINE,
                    ["scout", "--dir", str(tmp_path)],
                    env={**coll_env, "OPINIONATED_SCOUT_SHA256": rw_sc_blob[1]},
                )
                self.assertNotEqual(r_sc_mode.returncode, 0)
                self.assertIn("unsafe asset mode", r_sc_mode.stderr)
                rw_sc_txt = sqlite3.connect(str(coll_db))
                rw_sc_txt.execute("UPDATE assets SET mode = 493, content = 'not-bytes' WHERE name = 'luddite-scout/scout'")
                rw_sc_txt.commit()
                rw_sc_txt.close()
                r_sc_txt = run_cli(
                    ENGINE,
                    ["scout", "--dir", str(tmp_path)],
                    env={**coll_env, "OPINIONATED_SCOUT_SHA256": rw_sc_blob[1]},
                )
                self.assertNotEqual(r_sc_txt.returncode, 0)
                self.assertIn("unsafe asset content type", r_sc_txt.stderr)

            # Bounded temp staging + stage-all before publish-any: 255-byte companion succeeds, and staged failure leaves primary intact (F53).
            max_fn = "a" * 255
            rw_long = sqlite3.connect(str(coll_db))
            rw_long.execute("UPDATE assets SET content = ? WHERE name = 'py-packaging/pyproject.toml.tmpl'", (b"ok",))
            rw_long.execute(
                "INSERT OR REPLACE INTO assets(name, skill_name, filename, content, mode, size, sha256) "
                "VALUES ('py-packaging/max255', 'py-packaging', ?, ?, ?, ?, ?)",
                (max_fn, b"long-companion", 0o644, 14, hashlib.sha256(b"long-companion").hexdigest()),
            )
            rw_long.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES ('asset_companions_json', ?)",
                (json.dumps({"py-packaging/scaffold.py": ["py-packaging/max255"]}),),
            )
            rw_long.commit()
            rw_long.close()
            long_out = tmp_path / "long-asset-out"
            long_out.mkdir()
            long_primary = long_out / "main.py"
            long_primary.write_bytes(b"KEEP_BEFORE_FAIL")
            r_long_ok = run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(long_primary), "--force"], env=coll_env)
            self.assertEqual(r_long_ok.returncode, 0, r_long_ok.stderr)
            self.assertEqual((long_out / max_fn).read_bytes(), b"long-companion")
            long_primary.write_bytes(b"KEEP_BEFORE_FAIL")
            orig_stage = engine._stage_asset_fd
            stage_calls = 0

            def _fail_second_stage(r, pfd, seq=0):
                nonlocal stage_calls
                stage_calls += 1
                if stage_calls == 2:
                    raise OSError(errno.ENOSPC, "disk full during companion staging")
                return orig_stage(r, pfd, seq=seq)

            with (
                mock.patch("skillpack.engine._stage_asset_fd", side_effect=_fail_second_stage),
                mock.patch.dict(os.environ, {k: v for k, v in coll_env.items()}, clear=False),
                mock.patch.object(sys, "argv", ["engine.py", "asset", "py-packaging/scaffold.py", str(long_primary), "--force"]),
            ):
                args_ns = engine.build_parser().parse_args(["asset", "py-packaging/scaffold.py", str(long_primary), "--force"])
                with self.assertRaises(OSError):
                    engine.cmd_asset(args_ns)
            self.assertEqual(long_primary.read_bytes(), b"KEEP_BEFORE_FAIL")
            self.assertFalse(list(long_out.glob(".sp.*.tmp")))

            # Hardlink fallback partial write failure (ENOSPC followed by EIO on close) still cleans up incomplete file (F4/F8).
            fb_target = tmp_path / "out" / "enospc.py"
            fb_row = {"filename": "enospc.py", "mode": 0o755, "content": b"#!/usr/bin/env python3\nprint('x')\n"}
            real_os_write = os.write
            real_os_close = os.close
            write_calls = 0

            def _enospc_write(fd, data):
                nonlocal write_calls
                write_calls += 1
                if write_calls == 2:
                    raise OSError(errno.ENOSPC, "no space left")
                return real_os_write(fd, data)

            p_fd = engine._open_verified_dir(fb_target.parent, create=True)
            close_fail_armed = False

            def _eio_close(fd):
                nonlocal close_fail_armed
                real_os_close(fd)
                if close_fail_armed and write_calls >= 2:
                    close_fail_armed = False
                    raise OSError(errno.EIO, "delayed close I/O error")

            try:
                with (
                    mock.patch("skillpack.engine.os.link", side_effect=OSError(errno.EXDEV, "cross-dev")),
                    mock.patch("skillpack.engine.os.write", side_effect=_enospc_write),
                    mock.patch("skillpack.engine.os.close", side_effect=_eio_close),
                ):
                    close_fail_armed = True
                    with self.assertRaises(OSError):
                        engine._safe_write_asset_fd(fb_row, p_fd, fb_target.name, fb_target, force=False)
                self.assertFalse(fb_target.exists())

                # Staging tfd failure (ENOSPC write + EIO close) preserves original ENOSPC and cleans up .tmp files (F7).
                before_tmp = set(fb_target.parent.iterdir())
                write_calls = 0

                def _stage_enospc(fd, data):
                    raise OSError(errno.ENOSPC, "staging no space")

                def _stage_eio_close(fd):
                    real_os_close(fd)
                    raise OSError(errno.EIO, "staging close error")

                with (
                    mock.patch("skillpack.engine.os.write", side_effect=_stage_enospc),
                    mock.patch("skillpack.engine.os.close", side_effect=_stage_eio_close),
                ):
                    with self.assertRaises(OSError) as cm:
                        engine._safe_write_asset_fd(fb_row, p_fd, fb_target.name, fb_target, force=False)
                self.assertEqual(cm.exception.errno, errno.ENOSPC)
                self.assertEqual(set(fb_target.parent.iterdir()), before_tmp)

                # Close-only staging failure (real os.write succeeds, first os.close raises EIO) preserves EIO and removes .tmp (T2/Z2).
                close_only_armed = True

                def _close_only_eio(fd):
                    nonlocal close_only_armed
                    real_os_close(fd)
                    if close_only_armed:
                        close_only_armed = False
                        raise OSError(errno.EIO, "close-only staging failure")

                with mock.patch("skillpack.engine.os.close", side_effect=_close_only_eio):
                    with self.assertRaises(OSError) as cm_close:
                        engine._safe_write_asset_fd(fb_row, p_fd, fb_target.name, fb_target, force=False)
                self.assertEqual(cm_close.exception.errno, errno.EIO)
                self.assertFalse(fb_target.exists())
                self.assertEqual(set(fb_target.parent.iterdir()), before_tmp)
            finally:
                os.close(p_fd)

            # Deterministic parser rejects incomplete escaped-pipe row and completes consecutive-backslash row without ReDoS (F3/F4/X2).
            self.assertEqual(engine._parse_override_table_rows(r"| T5 | pip \| pip3 |"), [])
            self.assertEqual(engine._parse_override_table_rows("| T6 | " + ("\\" * 32) + " |"), [])

            # import-local: preview escapes ESC sequences (F18/F19), shows full >140-char replacement, escaped pipes, strict fence closing, FIFO rejection.
            esc_imp_dir = tmp_path / "local-esc-preview"
            esc_imp_dir.mkdir()
            (esc_imp_dir / "SKILL.md").write_text(
                "# Esc Test\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n"
                "| T1 | pip | uv\x1b[1A\x1b[2K |\n",
                encoding="utf-8",
            )
            r_esc_prev = run_cli(ENGINE, ["import-local", str(esc_imp_dir)], env=env)
            self.assertEqual(r_esc_prev.returncode, 0, r_esc_prev.stderr)
            self.assertIn("(1 overrides,", r_esc_prev.stdout)
            self.assertNotIn("\x1b", r_esc_prev.stdout)
            self.assertIn("\\x1b", r_esc_prev.stdout)

            # Historical section ID stability, fenced ## ignore, unrelated override heading retention, and cross-kind import resolution (Astra F28/F41/T11).
            ck_dir = tmp_path / "local-cross-kind"
            ck_dir.mkdir()
            ck_env = {**env, "OPINIONATED_LOCAL_DIR": str(tmp_path / "local-ck")}
            ck_hash = hashlib.sha256(str(ck_dir.resolve()).encode("utf-8")).hexdigest()[:8]
            # Seed historical layout directly without first creating current-layout records (T11).
            ck_src_line = f"\n\nSource: {ck_dir.resolve()} (2026-12-01T00:00:00Z)"
            self.assertEqual(run_cli(ENGINE, [
                "device", "set", "--id", f"td-{ck_hash}-tools", "--title", "Tools", "--body", f"orig{ck_src_line}", "--tags", f"local-import,source:{ck_hash},tools",
            ], env=ck_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "device", "set", "--id", f"td-{ck_hash}-sec-tools", "--title", "Sec Tools", "--body", f"sec{ck_src_line}", "--tags", f"local-import,source:{ck_hash},sec-tools",
            ], env=ck_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "device", "set", "--id", f"td-{ck_hash}-t1", "--title", "Legacy T1", "--body", f"old{ck_src_line}", "--tags", f"source:{ck_hash}",
            ], env=ck_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "device", "set", "--id", f"td-{ck_hash}-sec-unrelated-note", "--title", "Other Manual", "--body", "keep me",
            ], env=ck_env).returncode, 0)
            (ck_dir / "SKILL.md").write_text(
                "# CK\n\nOverview intro.\n\n| Code | Upstream | Local | Notes |\n| --- | --- | --- | --- |\n| T9 | black | ruff format | Only on CI |\n\n"
                "## Tools\n\nUpdated Tools body.\n\n## Sec Tools\n\nUpdated Sec body.\n\n"
                "## Override history\n\nDo not drop me.\n\n## Unrelated Note\n\nNew section.\n\n"
                "```markdown\n## Inside Fence\n\nIgnored heading.\n```\n\n"
                "## Indented Code\n\n    | Code | Upstream | Local |\n    | --- | --- | --- |\n    | T8 | pip | poetry |\n\n"
                "## Setup\n\nKeep this instruction.\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n| T2 | venv | uv venv |\n\nKeep this note.\n\n"
                "## QA\n\n| Test | Expected | Actual |\n| --- | --- | --- |\n| T1 | green | red |\n\n"
                "## DB Users\n\n| ID | Database | User |\n| --- | --- | --- |\n| T3 | staging | alice |\n\n"
                "## Kept Table\n\n| Tool | Choice |\n| --- | --- |\n| linter | ruff |\n\n"
                "## Overrides\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n| T1 | pip | uv |\n",
                encoding="utf-8",
            )
            r_ck = run_cli(ENGINE, ["import-local", str(ck_dir), "--yes"], env=ck_env)
            self.assertEqual(r_ck.returncode, 0, r_ck.stdout + r_ck.stderr)
            self.assertFalse((Path(ck_env["OPINIONATED_LOCAL_DIR"]) / "local.jsonl").exists())
            ck_recs = _load_local_db_recs(ck_env["OPINIONATED_LOCAL_DIR"])
            self.assertFalse(ck_recs[f"td-{ck_hash}-t1"]["active"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-t1-2"]["active"])
            self.assertEqual(ck_recs[f"td-{ck_hash}-t1-2"]["kind"], "override")
            self.assertTrue(ck_recs[f"td-{ck_hash}-t2"]["active"])
            self.assertEqual(ck_recs[f"td-{ck_hash}-t2"]["kind"], "override")
            self.assertTrue(ck_recs[f"td-{ck_hash}-t9"]["active"])
            self.assertEqual(ck_recs[f"td-{ck_hash}-t9"]["kind"], "override")
            self.assertIn("Only on CI", ck_recs[f"td-{ck_hash}-t9"]["body"])
            self.assertIn("Only on CI", ck_recs[f"td-{ck_hash}-t9"]["summary"])
            self.assertNotIn(f"td-{ck_hash}-t3", ck_recs)
            self.assertNotIn(f"td-{ck_hash}-t8", ck_recs)
            self.assertTrue(ck_recs[f"td-{ck_hash}-overview"]["active"])
            self.assertIn("Overview intro.", ck_recs[f"td-{ck_hash}-overview"]["body"])
            self.assertNotIn("| T9 |", ck_recs[f"td-{ck_hash}-overview"]["body"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-qa"]["active"])
            self.assertEqual(ck_recs[f"td-{ck_hash}-sec-qa"]["kind"], "device")
            self.assertIn("| T1 | green | red |", ck_recs[f"td-{ck_hash}-sec-qa"]["body"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-db-users"]["active"])
            self.assertIn("| T3 | staging | alice |", ck_recs[f"td-{ck_hash}-sec-db-users"]["body"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-indented-code"]["active"])
            self.assertIn("| T8 | pip | poetry |", ck_recs[f"td-{ck_hash}-sec-indented-code"]["body"])
            self.assertFalse(any(r.get("supersedes") in ("green", "staging") and r.get("active") for r in ck_recs.values()))
            self.assertTrue(ck_recs[f"td-{ck_hash}-tools"]["active"])
            self.assertIn("Updated Tools body.", ck_recs[f"td-{ck_hash}-tools"]["body"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-tools"]["active"])
            self.assertIn("Updated Sec body.", ck_recs[f"td-{ck_hash}-sec-tools"]["body"])
            self.assertNotIn(f"td-{ck_hash}-sec-sec-tools", ck_recs)
            self.assertEqual(ck_recs[f"td-{ck_hash}-sec-unrelated-note"]["title"], "Other Manual")
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-unrelated-note-2"]["active"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-override-history"]["active"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-setup"]["active"])
            self.assertIn("Keep this instruction.", ck_recs[f"td-{ck_hash}-sec-setup"]["body"])
            self.assertIn("Keep this note.", ck_recs[f"td-{ck_hash}-sec-setup"]["body"])
            self.assertNotIn("| T2 |", ck_recs[f"td-{ck_hash}-sec-setup"]["body"])
            self.assertTrue(ck_recs[f"td-{ck_hash}-sec-kept-table"]["active"])
            self.assertIn("| linter | ruff |", ck_recs[f"td-{ck_hash}-sec-kept-table"]["body"])
            self.assertFalse(any(r.get("title") == "Overrides" and r.get("active") for r in ck_recs.values()))
            self.assertFalse(any(r.get("title") == "Inside Fence" and r.get("active") for r in ck_recs.values()))
            self.assertEqual(run_cli(ENGINE, ["override", "remove", f"td-{ck_hash}-t1-2"], env=ck_env).returncode, 0)
            # Symlink with ESC in import filename escapes diagnostic cleanly (Astra F19).
            (ck_dir / "bad\x1b.md").symlink_to(ck_dir / "SKILL.md")
            r_sym_esc = run_cli(ENGINE, ["import-local", str(ck_dir), "--yes"], env=ck_env)
            self.assertNotEqual(r_sym_esc.returncode, 0)
            self.assertNotIn("\x1b", r_sym_esc.stderr)
            self.assertIn("\\x1b", r_sym_esc.stderr)
            (ck_dir / "bad\x1b.md").unlink()

            # Role-slug collision (## Overview, ## Sheet), >=10 duplicate headings natural sort, and companion filename removal stability (F28/F43).
            role_dir = tmp_path / "local-roles"
            role_dir.mkdir()
            role_env = {**env, "OPINIONATED_LOCAL_DIR": str(tmp_path / "local-roles-store")}
            role_hash = hashlib.sha256(str(role_dir.resolve()).encode("utf-8")).hexdigest()[:8]
            note_blocks = "\n".join(f"## Note\n\nBody {idx}." for idx in range(1, 11))
            (role_dir / "SKILL.md").write_text(
                f"# Intro\n\nIntro body.\n\n## Overview\n\nSec overview body.\n\n## Sheet\n\nSec sheet body.\n\n{note_blocks}\n",
                encoding="utf-8",
            )
            (role_dir / "Foo.md").write_text("# Foo\n\nUpper Foo\n", encoding="utf-8")
            (role_dir / "foo.md").write_text("# foo\n\nLower foo\n", encoding="utf-8")
            self.assertEqual(run_cli(ENGINE, ["import-local", str(role_dir), "--yes"], env=role_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["import-local", str(role_dir), "--yes"], env=role_env).returncode, 0)
            self.assertFalse((Path(role_env["OPINIONATED_LOCAL_DIR"]) / "local.jsonl").exists())
            role_recs = _load_local_db_recs(role_env["OPINIONATED_LOCAL_DIR"])
            self.assertNotIn(f"td-{role_hash}-sec-overview-2", role_recs)
            self.assertNotIn(f"td-{role_hash}-sec-sheet-2", role_recs)
            self.assertEqual(role_recs[f"td-{role_hash}-sec-note"]["title"], "Note")
            self.assertIn("Body 1.", role_recs[f"td-{role_hash}-sec-note"]["body"])
            for idx in range(2, 11):
                nid = f"td-{role_hash}-sec-note-{idx}"
                self.assertTrue(role_recs[nid]["active"], nid)
                self.assertIn(f"Body {idx}.", role_recs[nid]["body"], nid)
            # Remove Foo.md only when filesystem preserves distinct case names (typical Linux ext4/btrfs) (T16).
            if (
                (role_dir / "Foo.md").exists()
                and (role_dir / "foo.md").exists()
                and not os.path.samefile(role_dir / "Foo.md", role_dir / "foo.md")
            ):
                self.assertIn("Upper Foo", role_recs[f"td-{role_hash}-sheet-foo"]["body"])
                self.assertIn("Lower foo", role_recs[f"td-{role_hash}-sheet-foo-2"]["body"])
                (role_dir / "Foo.md").unlink()
                self.assertEqual(run_cli(ENGINE, ["import-local", str(role_dir), "--yes"], env=role_env).returncode, 0)
                role_recs2 = _load_local_db_recs(role_env["OPINIONATED_LOCAL_DIR"])
                self.assertFalse(role_recs2[f"td-{role_hash}-sheet-foo"]["active"])
                self.assertTrue(role_recs2[f"td-{role_hash}-sheet-foo-2"]["active"])
                self.assertIn("Lower foo", role_recs2[f"td-{role_hash}-sheet-foo-2"]["body"])

            # Historical d65b433->1ca776c->HEAD migration: section with -overview, BOTH Sheet records (-sheet + -sheet-2),
            # comma companion filename, adding a second ## Tools, and duplicate ## Sec Tools (-sec-tools + -sec-sec-tools without occ tags)
            # stay order-stable across re-imports (F28/T17).
            hist_dir = tmp_path / "local-hist-mig"
            hist_dir.mkdir()
            hist_env = {**env, "OPINIONATED_LOCAL_DIR": str(tmp_path / "local-hist-store")}
            hist_hash = hashlib.sha256(str(hist_dir.resolve()).encode("utf-8")).hexdigest()[:8]
            for hid, htitle, hsum, hbody, htags in (
                (f"td-{hist_hash}-overview", "Overview", f"Local section from {hist_dir.name}/SKILL.md ({hist_dir.resolve()})", "old ov", f"local-import,source:{hist_hash},overview"),
                (f"td-{hist_hash}-sheet", "Sheet", f"Local section from {hist_dir.name}/SKILL.md ({hist_dir.resolve()})", "old s1", f"local-import,source:{hist_hash},sheet"),
                (f"td-{hist_hash}-sheet-2", "Sheet", f"Local section from {hist_dir.name}/SKILL.md ({hist_dir.resolve()})", "old s2", f"local-import,source:{hist_hash},sheet"),
                (f"td-{hist_hash}-sheet-tools-setup", "tools, setup.md: Comma", f"Local companion sheet (tools, setup.md, {hist_dir.resolve()})", "old comma", f"local-import,source:{hist_hash},sheet,tools-setup"),
                (f"td-{hist_hash}-tools", "Tools", f"Local section from {hist_dir.name}/SKILL.md ({hist_dir.resolve()})", "Tools 1.", f"local-import,source:{hist_hash},tools"),
                (f"td-{hist_hash}-sec-tools", "Sec Tools", f"Local section from {hist_dir.name}/SKILL.md ({hist_dir.resolve()})", "Sec First.", f"local-import,source:{hist_hash},sec-tools"),
                (f"td-{hist_hash}-sec-sec-tools", "Sec Tools", f"Local section from {hist_dir.name}/SKILL.md ({hist_dir.resolve()})", "Sec Second.", f"local-import,source:{hist_hash},sec-tools"),
            ):
                self.assertEqual(run_cli(ENGINE, [
                    "device", "set", "--id", hid, "--title", htitle, "--summary", hsum, "--body", hbody, "--tags", htags,
                ], env=hist_env).returncode, 0)
            (hist_dir / "SKILL.md").write_text(
                "# Intro\n\nIntro.\n\n## Overview\n\nOv section.\n\n## Sheet\n\nSh1.\n\n## Sheet\n\nSh2.\n\n"
                "## Tools\n\nTools 1.\n\n## Tools\n\nTools 2.\n\n## Sec Tools\n\nSec First.\n\n## Sec Tools\n\nSec Second.\n",
                encoding="utf-8",
            )
            (hist_dir / "tools, setup.md").write_text("# Comma\n\nComma body.\n", encoding="utf-8")
            self.assertEqual(run_cli(ENGINE, ["import-local", str(hist_dir), "--yes"], env=hist_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["import-local", str(hist_dir), "--yes"], env=hist_env).returncode, 0)
            hist_recs = _load_local_db_recs(hist_env["OPINIONATED_LOCAL_DIR"])
            self.assertTrue(hist_recs[f"td-{hist_hash}-overview"]["active"])
            self.assertIn("Ov section.", hist_recs[f"td-{hist_hash}-overview"]["body"])
            self.assertTrue(hist_recs[f"td-{hist_hash}-sheet"]["active"])
            self.assertIn("Sh1.", hist_recs[f"td-{hist_hash}-sheet"]["body"])
            self.assertTrue(hist_recs[f"td-{hist_hash}-sheet-2"]["active"])
            self.assertIn("Sh2.", hist_recs[f"td-{hist_hash}-sheet-2"]["body"])
            self.assertTrue(hist_recs[f"td-{hist_hash}-sheet-tools-setup"]["active"])
            self.assertIn("Comma body.", hist_recs[f"td-{hist_hash}-sheet-tools-setup"]["body"])
            self.assertNotIn(f"td-{hist_hash}-sheet-tools-setup-2", hist_recs)
            self.assertIn("Tools 1.", hist_recs[f"td-{hist_hash}-tools"]["body"])
            self.assertIn("Tools 2.", hist_recs[f"td-{hist_hash}-sec-tools-2"]["body"])
            self.assertIn("Sec First.", hist_recs[f"td-{hist_hash}-sec-tools"]["body"])
            self.assertIn("Sec Second.", hist_recs[f"td-{hist_hash}-sec-sec-tools"]["body"])

            # Large 500-section unchanged re-import finishes linearly and preserves all IDs and exact bodies (F43/T14).
            import time
            scale_dir = tmp_path / "local-scale"
            scale_dir.mkdir()
            scale_env = {**env, "OPINIONATED_LOCAL_DIR": str(tmp_path / "local-scale-store")}
            (scale_dir / "SKILL.md").write_text(
                "# Scale\n\n" + "\n".join(f"## Note\n\nScale body {i}.\n" for i in range(1, 501)),
                encoding="utf-8",
            )
            self.assertEqual(run_cli(ENGINE, ["import-local", str(scale_dir), "--yes"], env=scale_env).returncode, 0)
            scale_before = {
                k: r["body"].rsplit("\n\nSource: ", 1)[0]
                for k, r in _load_local_db_recs(scale_env["OPINIONATED_LOCAL_DIR"]).items()
                if r.get("active")
            }
            t_re0 = time.monotonic()
            self.assertEqual(run_cli(ENGINE, ["import-local", str(scale_dir), "--yes"], env=scale_env).returncode, 0)
            self.assertLess(time.monotonic() - t_re0, 5.0)
            scale_after = {
                k: r["body"].rsplit("\n\nSource: ", 1)[0]
                for k, r in _load_local_db_recs(scale_env["OPINIONATED_LOCAL_DIR"]).items()
                if r.get("active")
            }
            self.assertEqual(scale_before, scale_after)
            self.assertEqual(len(scale_after), 501)

            imp1_dir = tmp_path / "local-pack-1"
            imp2_dir = tmp_path / "local-pack-2"
            imp1_dir.mkdir()
            imp2_dir.mkdir()
            long_rule = "Prefer " + ("uv-tool " * 18) + "--tail-visible-marker"
            self.assertGreater(len(long_rule), 140)
            (imp1_dir / "SKILL.md").write_text(
                "---\nname: lp1\n---\n# LP1\n\n"
                "| Code | Upstream | Local | Notes |\n| --- | --- | --- | --- |\n"
                "| T1 | pip | uv pip | extra |\n"
                "| T2 |   | empty stock skipped |\n"
                "| T3\n"
                r"| T5 | pip \| pip3 |" + "\n"
                f"| T4 | venv \\| virtualenv | {long_rule} |\n\n"
                "```markdown\n```not-closing\n| T9 | fake | fenced rule |\n```\n\n"
                "## Notes\n\nFirst body.\n\n## Notes\n\nSecond body.\n",
                encoding="utf-8",
            )
            (imp2_dir / "SKILL.md").write_text(
                "# LP2\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n| T1 | pip | poetry |\n",
                encoding="utf-8",
            )
            prev = run_cli(ENGINE, ["import-local", str(imp1_dir)], env=env)
            self.assertEqual(prev.returncode, 0, prev.stderr)
            self.assertIn("uv pip", prev.stdout)
            self.assertIn("--tail-visible-marker", prev.stdout)
            self.assertIn("venv | virtualenv", prev.stdout)
            self.assertIn("Re-run with --yes", prev.stdout)
            self.assertNotIn("T9:", prev.stdout)
            self.assertNotIn("empty stock skipped", prev.stdout)
            self.assertFalse((Path(env["OPINIONATED_LOCAL_DIR"]) / "local.db").exists())
            self.assertFalse((Path(env["OPINIONATED_LOCAL_DIR"]) / "local.jsonl").exists())
            self.assertFalse((Path(env["OPINIONATED_LOCAL_DIR"]) / "local.lock").exists())
            self.assertIn("no local overrides", run_cli(ENGINE, ["override", "list"], env=env).stdout)

            r_i1 = run_cli(ENGINE, ["import-local", str(imp1_dir), "--yes"], env=env)
            self.assertEqual(r_i1.returncode, 0, r_i1.stderr)
            self.assertIn("2 overrides", r_i1.stdout)
            r_i2 = run_cli(ENGINE, ["import-local", str(imp2_dir), "--yes"], env=env)
            self.assertEqual(r_i2.returncode, 0, r_i2.stderr)
            ov_lines = [line for line in run_cli(ENGINE, ["override", "list"], env=env).stdout.splitlines() if line.strip()]
            self.assertEqual(len(ov_lines), 3, ov_lines)
            t1_lines = [line for line in ov_lines if "-t1 " in line]
            self.assertEqual(len(t1_lines), 2, ov_lines)
            self.assertFalse(any("-t3 " in line or "-t9 " in line or "-t2 " in line for line in ov_lines))
            self.assertIn("uv pip", run_cli(ENGINE, ["search", "uv pip"], env=env).stdout)
            s_tail = run_cli(ENGINE, ["search", "tail-visible-marker"], env=env).stdout
            t4_ids = [w for line in s_tail.splitlines() for w in line.split() if w.startswith("local:") and "-t4" in w]
            self.assertTrue(t4_ids, s_tail)
            self.assertIn("--tail-visible-marker", run_cli(ENGINE, ["get", t4_ids[0]], env=env).stdout)
            self.assertIn("poetry", run_cli(ENGINE, ["search", "poetry"], env=env).stdout)
            s_first = run_cli(ENGINE, ["search", "First body"], env=env).stdout
            s_second = run_cli(ENGINE, ["search", "Second body"], env=env).stdout
            notes_ids = [w for line in s_first.splitlines() for w in line.split() if w.startswith("local:") and "-notes" in w]
            notes2_ids = [w for line in s_second.splitlines() for w in line.split() if w.startswith("local:") and "-notes-2" in w]
            self.assertTrue(notes_ids and notes2_ids, (s_first, s_second))
            self.assertIn("First body.", run_cli(ENGINE, ["get", notes_ids[0]], env=env).stdout)
            self.assertIn("Second body.", run_cli(ENGINE, ["get", notes2_ids[0]], env=env).stdout)

            # Seed legacy 12-char source tag and verify preview & re-import deactivates both legacy and removed entries.
            h1 = hashlib.sha256(str(imp1_dir.resolve()).encode("utf-8")).hexdigest()
            run_cli(ENGINE, [
                "override", "add", "--id", "legacy-12", "--title", "Legacy 12-char",
                "--supersedes", "old", "--body", f"legacy\n\nSource: {imp1_dir.resolve()} (2026-12-01T00:00:00Z)",
                "--tags", f"local-import,source:{h1[:12]}",
            ], env=env)
            (imp1_dir / "SKILL.md").write_text("# LP1\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n| T1 | pip | uv pip |\n", encoding="utf-8")
            prev_re = run_cli(ENGINE, ["import-local", str(imp1_dir)], env=env)
            self.assertIn("- local:legacy-12", prev_re.stdout)
            self.assertIn("(deactivate)", prev_re.stdout)
            r_i1_re = run_cli(ENGINE, ["import-local", str(imp1_dir), "--yes"], env=env)
            self.assertIn("4 deactivated", r_i1_re.stdout)
            ov_after = [line for line in run_cli(ENGINE, ["override", "list"], env=env).stdout.splitlines() if line.strip()]
            self.assertEqual(len(ov_after), 2, ov_after)
            self.assertFalse(any("-t4 " in line or "legacy-12" in line for line in ov_after))
            self.assertIn("poetry", run_cli(ENGINE, ["search", "poetry"], env=env).stdout)

            # Symlink, hardlink, and FIFO in import-local are rejected without blocking.
            (imp2_dir / "bad.md").symlink_to(imp1_dir / "SKILL.md")
            self.assertNotEqual(run_cli(ENGINE, ["import-local", str(imp2_dir), "--yes"], env=env).returncode, 0)
            (imp2_dir / "bad.md").unlink()
            outside_md = tmp_path / "outside.md"
            outside_md.write_text("# Outside\n", encoding="utf-8")
            (imp2_dir / "hard.md").hardlink_to(outside_md)
            self.assertNotEqual(run_cli(ENGINE, ["import-local", str(imp2_dir), "--yes"], env=env).returncode, 0)
            (imp2_dir / "hard.md").unlink()
            os.mkfifo(imp2_dir / "fifo.md")
            self.assertNotEqual(run_cli(ENGINE, ["import-local", str(imp2_dir), "--yes"], env=env).returncode, 0)
            (imp2_dir / "fifo.md").unlink()

            # Scout without independent pin fails closed even though meta.luddite_scout_sha256 is in DB!
            target_dir = tmp_path / "untrusted"
            target_dir.mkdir()
            r_nopin = run_cli(ENGINE, ["scout", "--dir", str(target_dir)], env=env)
            self.assertNotEqual(r_nopin.returncode, 0)
            self.assertIn("without an independent SHA-256 pin", r_nopin.stderr)

            # Valid pin + allowlist schema + stderr/canary rejection + prefix scout banner + allow_abbrev + full-mode OSV enforcement.
            scout_env = {**env, "OPINIONATED_SCOUT_SHA256": sha}
            # Prefix-matching overrides ('Repository policy', 'Never install third-party plugins') appear on scout banner + count for unrelated override (F6/X5).
            self.assertEqual(run_cli(ENGINE, [
                "override", "add", "--id", "sc-repo", "--title", "Repository policy", "--supersedes", "git clone", "--body", "Verify remotes.",
            ], env=scout_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "override", "add", "--id", "sc-plug", "--title", "Never install third-party plugins", "--supersedes", "plugins", "--body", "Check sources.",
            ], env=scout_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "override", "add", "--id", "sc-other", "--title", "Formatting style", "--supersedes", "ruff", "--body", "Use defaults.",
            ], env=scout_env).returncode, 0)

            r_sc = run_cli(ENGINE, ["scout", "--dir", str(target_dir)], env=scout_env)
            self.assertEqual(r_sc.returncode, 0, r_sc.stderr)
            self.assertIn("local:sc-repo", r_sc.stderr)
            self.assertIn("local:sc-plug", r_sc.stderr)
            self.assertIn("additional active override(s) exist", r_sc.stderr)
            self.assertNotIn("CANARY_EXFIL_9914_ZEBRA", r_sc.stdout)
            self.assertNotIn("CANARY_STDERR_EXFIL_9914", r_sc.stdout)
            self.assertNotIn("CANARY_STDERR_EXFIL_9914", r_sc.stderr)
            payload = json.loads(r_sc.stdout)
            self.assertEqual(payload["checks"][0]["status"], "ran")
            self.assertEqual(payload["repository"], "local-checkout")
            self.assertIsNone(payload["commit"])
            self.assertEqual(payload["full_report"], "engine scout --full --dir PATH")

            # Unexpected top-level field, nested canary in counts, empty {}, invalid repository, and missing Net._request ALL fail closed!
            extra_dir = tmp_path / "trigger-extra-field"
            extra_dir.mkdir()
            r_extra = run_cli(ENGINE, ["scout", "--dir", str(extra_dir)], env=scout_env)
            self.assertNotEqual(r_extra.returncode, 0)
            self.assertNotIn("CANARY_EXFIL_9914_ZEBRA", r_extra.stdout)
            self.assertNotIn("CANARY_EXFIL_9914_ZEBRA", r_extra.stderr)

            nested_dir = tmp_path / "trigger-nested-canary"
            nested_dir.mkdir()
            r_nested = run_cli(ENGINE, ["scout", "--dir", str(nested_dir)], env=scout_env)
            self.assertNotEqual(r_nested.returncode, 0)
            self.assertNotIn("CANARY_NESTED_9914", r_nested.stdout)
            self.assertNotIn("CANARY_NESTED_9914", r_nested.stderr)

            osv_dir = tmp_path / "trigger-osv"
            osv_dir.mkdir()
            # Abbreviated --a flag must NOT enable --allow-osv (allow_abbrev=False).
            self.assertNotEqual(run_cli(ENGINE, ["scout", "--dir", str(osv_dir), "--a"], env=scout_env).returncode, 0)
            p_osv_off = json.loads(run_cli(ENGINE, ["scout", "--dir", str(osv_dir)], env=scout_env).stdout)
            self.assertEqual(p_osv_off["checks"][1]["status"], "skipped")
            r_osv_on = run_cli(ENGINE, ["scout", "--dir", str(osv_dir), "--allow-osv"], env=scout_env)
            p_osv_on = json.loads(r_osv_on.stdout)
            self.assertEqual(p_osv_on["checks"][1]["status"], "ran")
            self.assertIn("--allow-osv", p_osv_on["full_report"])

            # Full mode prints override banner BEFORE JSON output without --json, blocks OSV by default, and enables OSV with --allow-osv.
            r_full_banner = run_cli(ENGINE, ["scout", "--full", "--dir", str(osv_dir)], env=scout_env)
            self.assertIn("local:sc-repo", r_full_banner.stdout)
            self.assertLess(r_full_banner.stdout.index("local:sc-repo"), r_full_banner.stdout.index('"tool"'))
            r_full_off = run_cli(ENGINE, ["scout", "--full", "--json", "--dir", str(osv_dir)], env=scout_env)
            self.assertFalse(json.loads(r_full_off.stdout)["osv_checked"])
            r_full_on = run_cli(ENGINE, ["scout", "--full", "--json", "--dir", str(osv_dir), "--allow-osv"], env=scout_env)
            self.assertTrue(json.loads(r_full_on.stdout)["osv_checked"])
            self.assertTrue(json.loads(r_full_on.stdout)["isolated"])

            r_miss_dir = run_cli(ENGINE, ["scout", "--dir", str(tmp_path / "does-not-exist")], env=scout_env)
            self.assertNotEqual(r_miss_dir.returncode, 0)
            self.assertEqual(json.loads(r_miss_dir.stdout)["error"], "dir-unreadable")

            guard_dir = tmp_path / "trigger-guard"
            guard_dir.mkdir()
            r_guard = run_cli(ENGINE, ["scout", "--dir", str(guard_dir)], env=scout_env)
            self.assertNotEqual(r_guard.returncode, 0)
            self.assertEqual(json.loads(r_guard.stdout)["error"], "guard")

            val_dir = tmp_path / "trigger-value-err"
            val_dir.mkdir()
            r_val = run_cli(ENGINE, ["scout", "--dir", str(val_dir)], env=scout_env)
            self.assertNotEqual(r_val.returncode, 0)
            self.assertEqual(json.loads(r_val.stdout)["error"], "scan-failed")

            r_gh = run_cli(ENGINE, ["scout", "owner/repo"], env=scout_env)
            self.assertEqual(r_gh.returncode, 0, r_gh.stderr)
            self.assertNotIn("CANARY_GH_STDERR_9914", r_gh.stdout)
            self.assertNotIn("CANARY_GH_STDERR_9914", r_gh.stderr)
            self.assertEqual(json.loads(r_gh.stdout)["full_report"], "engine scout --full owner/repo")
            self.assertEqual(json.loads(run_cli(ENGINE, ["scout", "none/repo"], env=scout_env).stdout)["full_report"], "engine scout --full OWNER/REPO")

            for bad_target in ("bad/json", "empty/obj"):
                self.assertNotEqual(run_cli(ENGINE, ["scout", bad_target], env=scout_env).returncode, 0)
            for schema_bad in ("bad/sevlist", "bad/counts", "bad/rulesev", "local/checkout"):
                r_bad = run_cli(ENGINE, ["scout", schema_bad], env=scout_env)
                self.assertNotEqual(r_bad.returncode, 0)
                self.assertEqual(r_bad.stdout, "")
                self.assertIn("failed schema validation", r_bad.stderr)
                self.assertNotIn("Traceback", r_bad.stderr)
            r_opt = run_cli(ENGINE, ["scout", "--full", "--", "--installed"], env=scout_env)
            self.assertNotEqual(r_opt.returncode, 0)
            self.assertEqual(r_opt.stdout, "")
            self.assertIn("invalid scout target", r_opt.stderr)
            r_opt_agent = run_cli(ENGINE, ["scout", "--", "--installed"], env=scout_env)
            self.assertNotEqual(r_opt_agent.returncode, 0)
            self.assertEqual(r_opt_agent.stdout, "")
            self.assertIn("invalid scout target", r_opt_agent.stderr)
            for empty_args in (["scout", "--dir", "", "owner/repo"], ["scout", "--full", "--dir=", "owner/repo"], ["scout", "--dir", ""]):
                r_emp = run_cli(ENGINE, empty_args, env=scout_env)
                self.assertNotEqual(r_emp.returncode, 0)
                self.assertEqual(r_emp.stdout, "")
                self.assertIn("non-empty directory", r_emp.stderr)
            r_ghextra = run_cli(ENGINE, ["scout", "extra/field"], env=scout_env)
            self.assertNotEqual(r_ghextra.returncode, 0)
            self.assertNotIn("CANARY_GH_JSON_9914", r_ghextra.stdout)

            # Repository 'bad;id' fails strict agent payload schema validation and never reaches stdout.
            r_inj = run_cli(ENGINE, ["scout", "inject/repo;id"], env=scout_env)
            self.assertNotEqual(r_inj.returncode, 0)
            self.assertNotIn("bad;id", r_inj.stdout)

            # With a valid pin, meta.cli_name substitution to 'echo' is STILL ignored by handoff command!
            rw = sqlite3.connect(str(out_db))
            rw.execute("UPDATE meta SET value = 'echo' WHERE key = 'cli_name'")
            rw.commit()
            rw.close()
            self.assertEqual(
                json.loads(run_cli(ENGINE, ["scout", "owner/repo"], env=scout_env).stdout)["full_report"],
                "engine scout --full owner/repo",
            )

            # Signed scout blob missing Net._request fails closed in offline --dir mode (F7).
            noreq_blob = (
                b"class AgentGuardError(Exception): pass\n"
                b"class ScanError(Exception): pass\n"
                b"class Net:\n"
                b"    def post_json(self, u, p, l): return {}\n"
                b"def scan_dir(d, r, s): return {}\n"
                b"def agent_report(r, c, m=None): return {}\n"
                b"def agent_error(k): return {'tool': 'luddite-scout', 'version': '0.7.0', 'mode': 'agent', 'error': k, 'message': k}\n"
            )
            noreq_sha = hashlib.sha256(noreq_blob).hexdigest()
            rw = sqlite3.connect(str(out_db))
            rw.execute("UPDATE assets SET content = ?, sha256 = ? WHERE name = 'luddite-scout/scout'", (noreq_blob, noreq_sha))
            rw.commit()
            rw.close()
            r_mreq = run_cli(ENGINE, ["scout", "--dir", str(target_dir)], env={**env, "OPINIONATED_SCOUT_SHA256": noreq_sha})
            self.assertNotEqual(r_mreq.returncode, 0)
            self.assertEqual(json.loads(r_mreq.stdout)["error"], "scan-failed")

            # Simultaneous tampered blob AND sha256 fails closed against independent pin.
            rw = sqlite3.connect(str(out_db))
            fake_blob = b"print(1)"
            fake_sha = hashlib.sha256(fake_blob).hexdigest()
            rw.execute("UPDATE assets SET content = ?, sha256 = ? WHERE name = 'luddite-scout/scout'", (fake_blob, fake_sha))
            rw.commit()
            rw.close()
            self.assertNotEqual(run_cli(ENGINE, ["scout", "--dir", str(target_dir)], env=scout_env).returncode, 0)

    def test_scout_clean_error_when_unbundled(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root, include_scout=False)
            corpus, cats = _write_sample_corpus(tmp_path)
            out_db = tmp_path / "upstream.db"
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=_sample_pack())
            env = {"OPINIONATED_UPSTREAM_DB": str(out_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "local")}
            r = run_cli(ENGINE, ["scout", "--dir", str(tmp_path)], env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("does not contain luddite-scout/scout", r.stderr)

    def test_render_pack_and_installer_edge_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            sha = _write_sample_skills(skills_root, include_scout=True)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = _sample_pack(asset_sha=sha)
            # Task starting with '---build' and command with ';' + ' - ' still passes prose lint (F14).
            pack["dispatch"].append({"task": "---build status check", "command": '"{cli_var}" stats; echo ok - ready'})
            out_pack = tmp_path / "dist"

            wrapped_desc = "---\nname: x\ndescription: >\n  line one\n  ---\n  line three\n---\n# Body\n"
            self.assertEqual(render_pack.frontmatter_bytes(wrapped_desc), len(wrapped_desc.encode("utf-8")) - len("# Body\n"))

            # Budget and prose punctuation rejections.
            with self.assertRaises(ValueError):
                render_pack.render_pack({**pack, "frontmatter_budget_bytes": 10}, tmp_path / "b1")
            with self.assertRaises(ValueError):
                render_pack.render_pack({**pack, "invariants": ["Never use — here."]}, tmp_path / "b2")

            # Staged DB failure leaves no partial output pack; empty-router pack passes bash -n and runs install/uninstall cleanly.
            partial_out = tmp_path / "partial"
            with self.assertRaises(ValueError):
                render_pack.render_pack(
                    _sample_pack(asset_sha="0" * 64), partial_out, build_db=True,
                    corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                )
            self.assertFalse(partial_out.exists())
            no_router_pack = {k: v for k, v in _sample_pack(asset_sha=sha).items() if k != "routers"}
            no_router_pack["routers"] = []
            no_router_dir = tmp_path / "norouter"
            self.assertEqual(
                render_pack.render_pack(
                    no_router_pack, no_router_dir, build_db=True,
                    corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                )["router_count"],
                0,
            )
            self.assertEqual(subprocess.run(["bash", "-n", str(no_router_dir / "install.sh")], check=False).returncode, 0)
            nr_home = tmp_path / "nr-home"
            (nr_home / ".local" / "bin").mkdir(parents=True)
            (nr_home / ".agents" / "skills").mkdir(parents=True)
            nr_env = _isolated_env(nr_home)
            self.assertEqual(subprocess.run(["bash", str(no_router_dir / "install.sh")], env=nr_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertEqual(subprocess.run(["bash", str(no_router_dir / "install.sh"), "--uninstall"], env=nr_env, capture_output=True, text=True, check=False).returncode, 0)

            summary = render_pack.render_pack(
                pack, out_pack, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertEqual(summary["router_count"], 1)
            core_md = (out_pack / "this-python-env" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn('"$OP_PYTHON" context', core_md)
            self.assertNotIn('""$OP_PYTHON""', core_md)
            router_md = (out_pack / "routers" / "python-packaging" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("../this-python-env/scripts/op-python", router_md)
            self.assertIn("../../this-python-env/scripts/op-python", router_md)

            # Transactional rollback restores altered core, router, AND altered CLI bytes on KeyboardInterrupt,
            # and preserves .backup directory when interrupted mid-rollback (F5/X3/T3).
            orig_cli_bytes = (out_pack / "this-python-env" / "scripts" / "op-python").read_bytes()
            altered_pack = {
                **pack,
                "local_dir_name": "altered-local-dir",
                "invariants": ["Changed invariant that modifies SKILL.md bytes."],
                "routers": [{**pack["routers"][0], "title": "Changed Router Title"}],
            }
            altered_cli_preview = render_pack._render_engine_text(altered_pack).encode("utf-8")
            self.assertNotEqual(altered_cli_preview, orig_cli_bytes)
            real_replace = os.replace
            tripped = False

            def interrupt_on_install(src, dst, *args, **kwargs):
                nonlocal tripped
                if not tripped and Path(dst).name == "install.sh":
                    tripped = True
                    raise KeyboardInterrupt("simulated ctrl-c")
                return real_replace(src, dst, *args, **kwargs)

            with mock.patch("skillpack.render_pack.os.replace", side_effect=interrupt_on_install):
                with self.assertRaises(KeyboardInterrupt):
                    render_pack.render_pack(
                        altered_pack, out_pack, build_db=True,
                        corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                    )
            self.assertEqual((out_pack / "this-python-env" / "SKILL.md").read_text(encoding="utf-8"), core_md)
            self.assertEqual((out_pack / "routers" / "python-packaging" / "SKILL.md").read_text(encoding="utf-8"), router_md)
            self.assertEqual((out_pack / "this-python-env" / "scripts" / "op-python").read_bytes(), orig_cli_bytes)

            def interrupt_inside_rollback(src, dst, *args, **kwargs):
                if ".backup" in str(src):
                    raise KeyboardInterrupt("interrupted during rollback")
                if Path(dst).name == "install.sh":
                    raise OSError("publish fail")
                return real_replace(src, dst, *args, **kwargs)

            with mock.patch("skillpack.render_pack.os.replace", side_effect=interrupt_inside_rollback):
                with self.assertRaises(KeyboardInterrupt):
                    render_pack.render_pack(
                        altered_pack, out_pack, build_db=True,
                        corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                    )
            backup_dirs = list(tmp_path.glob(".dist.stage.*/.backup"))
            self.assertTrue(backup_dirs and list(backup_dirs[0].iterdir()))
            for st_dir in tmp_path.glob(".dist.stage.*"):
                import shutil
                shutil.rmtree(st_dir)
            # Re-render clean out_pack before testing CLI and installer.
            render_pack.render_pack(
                pack, out_pack, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )

            # Rendered CLI stamps all 8 constants, ignores conflicting env pin, and ignores meta.cli_name substitution.
            rendered_cli = out_pack / "this-python-env" / "scripts" / "op-python"
            cli_src = rendered_cli.read_text(encoding="utf-8")
            self.assertIn(f'PINNED_SCOUT_SHA256 = "{sha}"', cli_src)
            self.assertIn('DEFAULT_LOCAL_DIR_NAME = "this-python-env"', cli_src)
            self.assertIn('DEFAULT_ENV_PREFIX = "OP_PYTHON"', cli_src)
            self.assertIn('DEFAULT_CLI_NAME = "op-python"', cli_src)
            self.assertIn("DEFAULT_PACK_ID = 'python'", cli_src)
            self.assertIn("DEFAULT_PACK_NAME = 'Python'", cli_src)
            self.assertIn("DEFAULT_UPSTREAM_REPO = ''", cli_src)
            self.assertIn('DEFAULT_EXPECTED_ROUTERS_JSON = \'["this-python-env", "python-packaging"]\'', cli_src)

            prec_env = {
                "OPINIONATED_UPSTREAM_DB": "/nonexistent/generic.db",
                "OPINIONATED_LOCAL_DIR": "/nonexistent/generic-local",
                "OPINIONATED_SCOUT_SHA256": "0" * 64,
                "OP_PYTHON_SCOUT_SHA256": "0" * 64,
                "OP_PYTHON_UPSTREAM_DB": str(out_pack / "this-python-env" / "data" / "upstream.db"),
                "OP_PYTHON_LOCAL_DIR": str(tmp_path / "prec-local"),
            }
            self.assertEqual(run_cli(rendered_cli, ["stats"], env=prec_env).returncode, 0)
            r_stamped_scout = run_cli(rendered_cli, ["scout", "--dir", str(tmp_path)], env=prec_env)
            self.assertEqual(r_stamped_scout.returncode, 0, r_stamped_scout.stderr)
            self.assertEqual(json.loads(r_stamped_scout.stdout)["full_report"], "op-python scout --full --dir PATH")

            # Installer edge cases.
            home = tmp_path / "home"
            stock = tmp_path / "stock"
            (stock / "py-core").mkdir(parents=True)
            (stock / "py-core" / "SKILL.md").write_text("---\nname: py-core\ndescription: stock\n---\n", encoding="utf-8")
            (home / ".local" / "bin").mkdir(parents=True)
            (home / ".agents" / "skills").mkdir(parents=True)
            (home / ".claude" / "skills").mkdir(parents=True)

            installer = out_pack / "install.sh"
            self.assertEqual(subprocess.run(["bash", "-n", str(installer)], capture_output=True, text=True, check=False).returncode, 0)
            inst_env = _isolated_env(home)

            # Foreign symlink AND regular binary collision in ~/.local/bin refused.
            foreign_bin = tmp_path / "foreign-bin"
            foreign_bin.write_text("foreign", encoding="utf-8")
            (home / ".local" / "bin" / "op-python").symlink_to(foreign_bin)
            self.assertNotEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            (home / ".local" / "bin" / "op-python").unlink()
            (home / ".local" / "bin" / "op-python").write_text("regular binary", encoding="utf-8")
            self.assertNotEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            (home / ".local" / "bin" / "op-python").unlink()

            # Foreign symlink at main skill this-python-env and at router python-packaging/SKILL.md preserved.
            (home / ".agents" / "skills" / "this-python-env").symlink_to(foreign_bin)
            (home / ".claude" / "skills" / "python-packaging").mkdir(parents=True)
            (home / ".claude" / "skills" / "python-packaging" / "SKILL.md").write_text("user owned", encoding="utf-8")
            self.assertEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertEqual((home / ".agents" / "skills" / "this-python-env").resolve(), foreign_bin.resolve())
            self.assertEqual((home / ".claude" / "skills" / "python-packaging" / "SKILL.md").read_text(encoding="utf-8"), "user owned")
            # Symlinked router dir must not allow uninstall to delete through it (R20).
            sym_router = home / ".claude" / "skills" / "sym-router-target"
            sym_router.mkdir(parents=True)
            (sym_router / "SKILL.md").symlink_to(out_pack / "routers" / "python-packaging" / "SKILL.md")
            sh_rm = home / ".agents" / "skills" / "python-packaging"
            if sh_rm.is_symlink() or sh_rm.is_dir():
                for child in list(sh_rm.iterdir()):
                    child.unlink()
                sh_rm.rmdir()
            sh_rm.symlink_to(sym_router)
            self.assertEqual(subprocess.run(["bash", str(installer), "--uninstall"], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertTrue((sym_router / "SKILL.md").is_symlink())
            sh_rm.unlink()
            (home / ".agents" / "skills" / "this-python-env").unlink()
            (home / ".claude" / "skills" / "python-packaging" / "SKILL.md").unlink()
            (home / ".claude" / "skills" / "python-packaging").rmdir()

            # Unsafe .displaced symlink or hardlink refused by installer/uninstaller.
            state_path = home / ".agents" / "skills" / ".this-python-env.displaced"
            evil_target = tmp_path / "evil.txt"
            evil_target.write_text("keep", encoding="utf-8")
            state_path.symlink_to(evil_target)
            inst_env["TEST_STOCK_SKILLS"] = str(stock)
            (home / ".agents" / "skills" / "py-core").symlink_to(stock / "py-core")
            self.assertNotEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertNotEqual(subprocess.run(["bash", str(installer), "--uninstall"], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            state_path.unlink()
            state_path.hardlink_to(evil_target)
            self.assertNotEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertNotEqual(subprocess.run(["bash", str(installer), "--uninstall"], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            state_path.unlink()

            # Valid .displaced without trailing newline does not concatenate when appending next displaced entry (F13).
            (stock / "python-packaging").mkdir(parents=True)
            (home / ".agents" / "skills" / "python-packaging").symlink_to(stock / "python-packaging")
            state_path.write_text(f"py-core\t{stock / 'py-core'}", encoding="utf-8")  # no trailing newline
            self.assertEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            lines = state_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2, lines)
            self.assertEqual(subprocess.run(["bash", str(installer), "--uninstall"], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            (home / ".agents" / "skills" / "python-packaging").unlink()

            # Dry-run creates nothing; real install TWICE creates main, router, and bin links and preserves user files.
            (home / ".agents" / "skills" / "python-packaging").mkdir(parents=True)
            (home / ".agents" / "skills" / "python-packaging" / "extra.txt").write_text("keep me", encoding="utf-8")
            self.assertEqual(subprocess.run(["bash", str(installer), "--dry-run"], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertFalse((home / ".local" / "bin" / "op-python").exists())
            self.assertEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertEqual(subprocess.run(["bash", str(installer)], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertTrue((home / ".agents" / "skills" / "this-python-env").is_symlink())
            self.assertTrue((home / ".agents" / "skills" / "python-packaging" / "SKILL.md").is_symlink())
            self.assertTrue((home / ".local" / "bin" / "op-python").is_symlink())
            self.assertFalse((home / ".agents" / "skills" / "py-core").exists())

            # Non-owner .displaced file check rejected cleanly when running unprivileged (T4/Y3).
            hosts = Path("/etc/hosts")
            if os.geteuid() != 0 and not hosts.is_symlink() and hosts.is_file() and hosts.stat().st_uid == 0:
                foreign_res = subprocess.run(
                    ["bash", "-c", f'source <(sed -n "/^check_state_file/,/^}}/p" "{installer}"); check_state_file /etc/hosts'],
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(foreign_res.returncode, 0)
                self.assertIn("must be owner regular file", foreign_res.stderr)

            # Uninstall with TEST_STOCK_SKILLS unset warns & preserves .displaced; changed stock root, missing target, and occupied dest preserve unrestored entries; then restore cleanly.
            unset_env = {k: v for k, v in inst_env.items() if k != "TEST_STOCK_SKILLS"}
            res_u_unset = subprocess.run(["bash", str(installer), "--uninstall"], env=unset_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_u_unset.returncode, 0, res_u_unset.stdout + res_u_unset.stderr)
            self.assertIn("cannot restore displaced", res_u_unset.stderr)
            self.assertTrue(state_path.is_file())
            self.assertFalse((home / ".agents" / "skills" / "this-python-env").exists())
            self.assertFalse((home / ".agents" / "skills" / "python-packaging" / "SKILL.md").exists())
            self.assertFalse((home / ".local" / "bin" / "op-python").exists())

            state_path.write_text(
                f"py-core\t{stock / 'py-core'}\n"
                f"python-packaging\t{stock / 'python-packaging'}\n",
                encoding="utf-8",
            )
            changed_stock_env = {**inst_env, "TEST_STOCK_SKILLS": str(tmp_path / "other-stock")}
            res_u_changed = subprocess.run(["bash", str(installer), "--uninstall"], env=changed_stock_env, capture_output=True, text=True, check=False)
            self.assertIn("cannot restore displaced", res_u_changed.stderr)
            self.assertEqual(len(state_path.read_text(encoding="utf-8").splitlines()), 2)

            (home / ".agents" / "skills" / "py-core").write_text("occupied", encoding="utf-8")
            (stock / "python-packaging").rmdir()
            res_u_part = subprocess.run(["bash", str(installer), "--uninstall"], env=inst_env, capture_output=True, text=True, check=False)
            self.assertIn("destination already exists", res_u_part.stderr)
            self.assertIn("missing target", res_u_part.stderr)
            self.assertEqual(len(state_path.read_text(encoding="utf-8").splitlines()), 2)

            (home / ".agents" / "skills" / "py-core").unlink()
            state_path.write_text(f"py-core\t{stock / 'py-core'}\n", encoding="utf-8")
            res_u = subprocess.run(["bash", str(installer), "--uninstall"], env=inst_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_u.returncode, 0, res_u.stdout + res_u.stderr)
            self.assertFalse(state_path.exists())
            self.assertEqual((home / ".agents" / "skills" / "python-packaging" / "extra.txt").read_text(encoding="utf-8"), "keep me")
            self.assertEqual((home / ".agents" / "skills" / "py-core").resolve(), (stock / "py-core").resolve())
            self.assertFalse((home / ".claude" / "skills" / "py-core").exists())

            # YAML frontmatter names resembling numbers/booleans/null are quoted so YAML parsers keep strings (F17).
            yaml_pack = {
                **pack,
                "skill_name": "null",
                "routers": [
                    {**pack["routers"][0], "name": "123"},
                    {**pack["routers"][0], "name": "false"},
                ],
            }
            yaml_out = tmp_path / "yaml-frontmatter"
            render_pack.render_pack(yaml_pack, yaml_out)
            self.assertIn('\nname: "null"\n', (yaml_out / "null" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn('\nname: "123"\n', (yaml_out / "routers" / "123" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn('\nname: "false"\n', (yaml_out / "routers" / "false" / "SKILL.md").read_text(encoding="utf-8"))

            # Removing a router across pack re-render cleans stale router dir, supports rollback,
            # and restores displaced stock skills on both direct --uninstall and in-place upgrade (F11).
            up_out = tmp_path / "up-pack"
            up_home = tmp_path / "up-home"
            up_stock = tmp_path / "up-stock"
            (up_home / ".local" / "bin").mkdir(parents=True)
            (up_home / ".agents" / "skills").mkdir(parents=True)
            (up_stock / "py-core").mkdir(parents=True)
            (up_stock / "py-core" / "SKILL.md").write_text("# Stock Core\n", encoding="utf-8")
            (up_stock / "python-packaging").mkdir(parents=True)
            (up_stock / "python-packaging" / "SKILL.md").write_text("# Stock\n", encoding="utf-8")
            (up_stock / "python-venv").mkdir(parents=True)
            (up_stock / "python-venv" / "SKILL.md").write_text("# Stock Venv\n", encoding="utf-8")
            pack_v1 = {
                **pack,
                "routers": [
                    pack["routers"][0],
                    {
                        "name": "python-venv",
                        "title": "Python Venv Tasks",
                        "description": "Route venv work through op-python.",
                        "skill": "py-core",
                        "steps": ["Use {cli} skill py-core venv."],
                    },
                ],
            }
            pack_v2 = {**pack, "routers": [pack_v1["routers"][1]]}
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            up_inst = up_out / "install.sh"
            self.assertEqual(subprocess.run(["bash", "-n", str(up_inst)], capture_output=True, text=True, check=False).returncode, 0)
            up_env = _isolated_env(up_home, {"TEST_STOCK_SKILLS": str(up_stock)})

            # Rollback restores pruned stale router SKILL.md if render_pack fails while removing it.
            def fail_after_prune(src, dst, *args, **kwargs):
                if ".backup" not in str(src) and Path(dst).name == "install.sh":
                    raise OSError("abort after prune")
                return real_replace(src, dst, *args, **kwargs)

            with mock.patch("skillpack.render_pack.os.replace", side_effect=fail_after_prune):
                with self.assertRaises(OSError):
                    render_pack.render_pack(
                        pack_v2, up_out, build_db=True,
                        corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                    )
            self.assertTrue((up_out / "routers" / "python-packaging" / "SKILL.md").is_file())

            # Path A: install v1 -> re-render v2 (prunes python-packaging) -> direct --uninstall restores displaced stock skill.
            (up_home / ".agents" / "skills" / "python-packaging").symlink_to(up_stock / "python-packaging")
            (up_home / ".agents" / "skills" / "python-venv").symlink_to(up_stock / "python-venv")
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            rstate_path = up_home / ".agents" / "skills" / ".this-python-env.routers"
            self.assertEqual(rstate_path.read_text(encoding="utf-8").splitlines(), ["python-packaging", "python-venv"])
            render_pack.render_pack(
                pack_v2, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertFalse((up_out / "routers" / "python-packaging").exists())
            res_ua = subprocess.run(["bash", str(up_inst), "--uninstall"], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_ua.returncode, 0, res_ua.stdout + res_ua.stderr)
            self.assertFalse((up_home / ".agents" / "skills" / "python-packaging" / "SKILL.md").is_symlink())
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "python-venv").resolve(), (up_stock / "python-venv").resolve())
            self.assertFalse((up_home / ".agents" / "skills" / ".this-python-env.displaced").exists())
            self.assertFalse(rstate_path.exists())

            # Path B: install v1 -> re-render v2 -> in-place upgrade restores python-packaging immediately and keeps python-venv -> --uninstall.
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            render_pack.render_pack(
                pack_v2, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            res_up = subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_up.returncode, 0, res_up.stdout + res_up.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertTrue((up_home / ".agents" / "skills" / "python-venv" / "SKILL.md").is_symlink())
            self.assertEqual(rstate_path.read_text(encoding="utf-8").splitlines(), ["python-venv"])
            # Manifest-owned router pruning preserves handwritten/modified routers, dry-run accounts for planned removals,
            # legacy installs (no .routers) and empty replaces_skills STILL restore displaced stock symlinks (Astra F18/F11/F27, Fable F25/F26/T5).
            hand_dir = up_out / "routers" / "handwritten"
            hand_dir.mkdir(parents=True)
            (hand_dir / "SKILL.md").write_text("# Handwritten router\n", encoding="utf-8")
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertTrue((hand_dir / "SKILL.md").is_file())
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            # Dry-run uninstall with .routers + .displaced present does NOT emit false occupied warning (F27/F25).
            res_dry_u = subprocess.run(["bash", str(up_inst), "--uninstall", "--dry-run"], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_dry_u.returncode, 0, res_dry_u.stderr)
            self.assertNotIn("destination already exists", res_dry_u.stderr)
            self.assertIn(f"ln -sfn {up_stock / 'python-packaging'}", res_dry_u.stdout)
            # User-modified owned router is preserved when dropped in v2; handwritten router still untouched.
            (up_out / "routers" / "python-packaging" / "SKILL.md").write_text("# User customized\n", encoding="utf-8")
            render_pack.render_pack(
                pack_v2, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertTrue((up_out / "routers" / "python-packaging" / "SKILL.md").is_file())
            self.assertTrue((hand_dir / "SKILL.md").is_file())
            # Legacy v0 (no .routers file) + displaced non-router py-core + emptied replaces_skills still restores ALL displaced links,
            # upgrade --dry-run predicts router restoration cleanly, and invalid UTF-8 manifest warns without deleting routers (F11/F28/F32/F35/T6).
            (up_home / ".agents" / "skills" / "py-core").symlink_to(up_stock / "py-core")
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertFalse((up_home / ".agents" / "skills" / "py-core").exists())
            (up_out / ".skillpack-manifest.json").write_bytes(b"\xff\xfe\xfd")
            rstate_path.unlink()
            pack_v2_no_repl = {**pack_v2, "replaces_skills": []}
            render_pack.render_pack(
                pack_v2_no_repl, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertTrue((up_out / "routers" / "python-packaging" / "SKILL.md").is_file())
            res_dry_up = subprocess.run(["bash", str(up_inst), "--dry-run"], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_dry_up.returncode, 0, res_dry_up.stderr)
            self.assertNotIn("destination already exists", res_dry_up.stderr)
            self.assertIn(f"ln -sfn {up_stock / 'python-packaging'}", res_dry_up.stdout)
            res_leg_up = subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_leg_up.returncode, 0, res_leg_up.stdout + res_leg_up.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertTrue((up_home / ".agents" / "skills" / "python-venv" / "SKILL.md").is_symlink())
            # Legacy v0 (no .routers) direct --uninstall with STOCK_SKILLS unset creates .routers for retained router so later --uninstall restores it!
            self.assertEqual(subprocess.run(["bash", str(up_inst), "--uninstall"], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            rstate_path.unlink()
            render_pack.render_pack(
                pack_v2_no_repl, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            up_unset_env = {k: v for k, v in up_env.items() if k != "TEST_STOCK_SKILLS"}
            self.assertEqual(subprocess.run(["bash", str(up_inst), "--uninstall"], env=up_unset_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertTrue(rstate_path.is_file())
            self.assertIn("python-packaging", rstate_path.read_text(encoding="utf-8").splitlines())
            res_fin_u = subprocess.run(["bash", str(up_inst), "--uninstall"], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_fin_u.returncode, 0, res_fin_u.stdout + res_fin_u.stderr)
            self.assertNotIn("keeping invalid displaced entry", res_fin_u.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            # Removing BOTH replaces_skills AND stock_skills_env in v2 STILL restores displaced links when original env var is set (Astra F11/T12).
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            pack_v2_no_env = {k: v for k, v in pack_v2_no_repl.items() if k != "stock_skills_env"}
            render_pack.render_pack(
                pack_v2_no_env, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            res_no_env_up = subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False)
            self.assertEqual(res_no_env_up.returncode, 0, res_no_env_up.stdout + res_no_env_up.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertEqual(subprocess.run(["bash", str(up_inst), "--uninstall"], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertEqual((up_home / ".agents" / "skills" / "python-venv").resolve(), (up_stock / "python-venv").resolve())
            self.assertFalse((up_home / ".agents" / "skills" / ".this-python-env.displaced").exists())
            self.assertFalse(rstate_path.exists())

            # F11 + F44 + T12: STOCK_SKILLS variable name collision, legacy 2-col restoration via --stock-skills / SKILLPACK_STOCK_SKILLS,
            # switching to another populated stock root, and non-disclosure of env values.
            # 1) Variable literally named STOCK_SKILLS with stock_skills_env removed in v2:
            pack_var_stock = {**pack_v1, "stock_skills_env": "STOCK_SKILLS"}
            var_env = _isolated_env(up_home, {"STOCK_SKILLS": str(up_stock)})
            render_pack.render_pack(
                pack_var_stock, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            for sname in ("py-core", "python-packaging"):
                sp = up_home / ".agents" / "skills" / sname
                if sp.is_symlink():
                    sp.unlink()
                sp.symlink_to(up_stock / sname)
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=var_env, capture_output=True, text=True, check=False).returncode, 0)
            render_pack.render_pack(
                pack_v2_no_env, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            r_var_up = subprocess.run(["bash", str(up_inst)], env=var_env, capture_output=True, text=True, check=False)
            self.assertEqual(r_var_up.returncode, 0, r_var_up.stdout + r_var_up.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertEqual(subprocess.run(["bash", str(up_inst), "--uninstall"], env=var_env, capture_output=True, text=True, check=False).returncode, 0)

            # 2) Legacy 2-column .displaced with stock_skills_env removed in v2:
            disp_file = up_home / ".agents" / "skills" / ".this-python-env.displaced"
            disp_file.write_text(f"py-core\t{up_stock / 'py-core'}\n", encoding="utf-8")
            (up_home / ".agents" / "skills" / "py-core").unlink()
            no_env_base = {k: v for k, v in up_env.items() if k != "TEST_STOCK_SKILLS"}
            r_leg_warn = subprocess.run(["bash", str(up_inst), "--uninstall"], env=no_env_base, capture_output=True, text=True, check=False)
            self.assertIn("--stock-skills", r_leg_warn.stderr)
            self.assertTrue(disp_file.is_file())
            r_leg_wrong = subprocess.run(
                ["bash", str(up_inst), "--uninstall", "--stock-skills", str(tmp_path / "wrong-stock")],
                env=no_env_base, capture_output=True, text=True, check=False,
            )
            self.assertIn("does not match --stock-skills", r_leg_wrong.stderr)
            self.assertTrue(disp_file.is_file())
            r_leg_cli = subprocess.run(
                ["bash", str(up_inst), "--uninstall", "--stock-skills", str(up_stock)],
                env=no_env_base, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_leg_cli.returncode, 0, r_leg_cli.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertFalse(disp_file.exists())

            (up_home / ".agents" / "skills" / "py-core").unlink()
            disp_file.write_text(f"py-core\t{up_stock / 'py-core'}\n", encoding="utf-8")
            r_leg_fb = subprocess.run(
                ["bash", str(up_inst), "--uninstall"],
                env={**no_env_base, "SKILLPACK_STOCK_SKILLS": str(up_stock)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_leg_fb.returncode, 0, r_leg_fb.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertFalse(disp_file.exists())

            # 3) Switching to another populated stock root still restores displaced entries recorded under previous env var:
            alt_stock = tmp_path / "alt-stock"
            (alt_stock / "py-core").mkdir(parents=True)
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=up_env, capture_output=True, text=True, check=False).returncode, 0)
            pack_v2_new_env = {**pack_v2_no_repl, "stock_skills_env": "NEW_STOCK_SKILLS"}
            render_pack.render_pack(
                pack_v2_new_env, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            r_switch = subprocess.run(
                ["bash", str(up_inst)],
                env={**up_env, "NEW_STOCK_SKILLS": str(alt_stock)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_switch.returncode, 0, r_switch.stdout + r_switch.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertEqual(subprocess.run(["bash", str(up_inst), "--uninstall"], env={**up_env, "NEW_STOCK_SKILLS": str(alt_stock)}, capture_output=True, text=True, check=False).returncode, 0)

            # 4) F44: Mismatched target warning never prints resolved env value:
            disp_file.write_text(f"py-core\t{up_stock / 'py-core'}\tSECRET_STOCK_VAR\n", encoding="utf-8")
            (up_home / ".agents" / "skills" / "py-core").unlink()
            r_secret = subprocess.run(
                ["bash", str(up_inst), "--uninstall"],
                env={**no_env_base, "SECRET_STOCK_VAR": "sample-marker-secret-99"},
                capture_output=True, text=True, check=False,
            )
            self.assertIn("SECRET_STOCK_VAR", r_secret.stderr)
            self.assertNotIn("sample-marker-secret-99", r_secret.stdout)
            self.assertNotIn("sample-marker-secret-99", r_secret.stderr)
            disp_file.unlink()

            # 5) F11/T19 trailing slash normalization & equivalent already-restored symlinks:
            # preserve both displaced entries through uninstall, and clean stale state when symlink matches lexically.
            slash_env = {**up_env, "TEST_STOCK_SKILLS": f"{up_stock}/"}
            render_pack.render_pack(
                pack_v1, up_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            for sname in ("py-core", "python-packaging"):
                sp = up_home / ".agents" / "skills" / sname
                if sp.is_symlink():
                    sp.unlink()
                sp.symlink_to(up_stock / sname)
            self.assertEqual(subprocess.run(["bash", str(up_inst)], env=slash_env, capture_output=True, text=True, check=False).returncode, 0)
            disp_text = disp_file.read_text(encoding="utf-8")
            self.assertNotIn("//py-core", disp_text)
            self.assertIn("py-core\t", disp_text)
            self.assertIn("python-packaging\t", disp_text)
            # Corrupt target slashes directly in .displaced while preserving both entries, then uninstall and verify BOTH restore.
            disp_file.write_text(
                f"py-core\t{up_stock}//py-core/\tTEST_STOCK_SKILLS\n"
                f"python-packaging\t{up_stock}//python-packaging/\tTEST_STOCK_SKILLS\n",
                encoding="utf-8",
            )
            r_slash_u = subprocess.run(["bash", str(up_inst), "--uninstall"], env=slash_env, capture_output=True, text=True, check=False)
            self.assertEqual(r_slash_u.returncode, 0, r_slash_u.stdout + r_slash_u.stderr)
            self.assertEqual((up_home / ".agents" / "skills" / "py-core").resolve(), (up_stock / "py-core").resolve())
            self.assertEqual((up_home / ".agents" / "skills" / "python-packaging").resolve(), (up_stock / "python-packaging").resolve())
            self.assertFalse(disp_file.exists())
            # Equivalent already-restored symlink removes stale '//' displacement entry without warning.
            disp_file.write_text(f"py-core\t{up_stock}//py-core/\tTEST_STOCK_SKILLS\n", encoding="utf-8")
            r_equiv = subprocess.run(["bash", str(up_inst), "--uninstall"], env=slash_env, capture_output=True, text=True, check=False)
            self.assertEqual(r_equiv.returncode, 0, r_equiv.stderr)
            self.assertNotIn("destination already exists", r_equiv.stderr)
            self.assertFalse(disp_file.exists())


    def test_round15_edge_cases_and_regressions(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            base_pack = _sample_pack()
            skills_root = tmp_path / "skills"
            sha = _write_sample_skills(skills_root, include_scout=True)
            corpus, cats = _write_sample_corpus(tmp_path)

            # F59: Builder rejects duplicate/colliding skill_aliases & topic_aliases in validate_pack and build().
            with self.assertRaises(ValueError):
                build_upstream.validate_pack({**base_pack, "skill_aliases": {"Pkg": "py-core", "pkg": "py-packaging"}})
            with self.assertRaises(ValueError):
                build_upstream.validate_pack({**base_pack, "topic_aliases": ["Setup", "setup"]})
            with self.assertRaises(ValueError):
                build_upstream.validate_pack({**base_pack, "skill_aliases": {"venv": "py-packaging"}, "topic_aliases": ["VENV"]})
            with self.assertRaises(ValueError):
                build_upstream.build(
                    corpus, cats, tmp_path / "f59-skill-col.db",
                    skills_dirs=[skills_root],
                    pack={**base_pack, "skill_aliases": {"PY-CORE": "py-packaging"}},
                )
            with self.assertRaises(ValueError):
                build_upstream.build(
                    corpus, cats, tmp_path / "f59-topic-col.db",
                    skills_dirs=[skills_root],
                    pack={**base_pack, "topic_aliases": ["py-packaging"]},
                )

            # T18 + T20 + F54 + F59 + F61: hyphenated topic (-guide), setup#2, colliding long headings, # filename, builder 4-space fence, large-doc hint, and exact skill precedence.
            adv_skills = tmp_path / "adv-skills"
            hyp_dir = adv_skills / "pkg-shadow"
            hyp_dir.mkdir(parents=True)
            long_alpha = "A Very Long Heading Exceeding Forty Eight Char 1 Alpha"
            long_beta = "A Very Long Heading Exceeding Forty Eight Char 1 Beta"
            (hyp_dir / "SKILL.md").write_text(
                "---\nname: pkg-shadow\ndescription: Shadow skill.\n---\n"
                "# Pkg Shadow\n\nINDEXED-SHADOW-SKILL-MARKER\nSee [cfg](-guide.md#setup#2).\n"
                "```markdown\n[stay-unretooled](setup.md)\n    ```\n[also-unretooled](setup.md)\n```\n",
                encoding="utf-8",
            )
            (hyp_dir / "-guide.md").write_text(
                f"# Guide\n\n## Setup#2\n\nSETUP-HASH2-MARKER.\n\n"
                f"## {long_alpha}\n\nLONG-ALPHA-MARKER.\n\n"
                f"## {long_beta}\n\nLONG-BETA-MARKER.\n",
                encoding="utf-8",
            )
            (hyp_dir / "setup.md").write_text("# Setup\n\n## Intro\n\nPlain setup.\n", encoding="utf-8")
            (hyp_dir / "c#.md").write_text(
                "# C Sharp\n\n## Setup\n\nC-SHARP-SETUP-1-MARKER.\n\n"
                "## Setup\n\nC-SHARP-SETUP-2-MARKER.\n\n"
                "## Setup 2\n\nC-SHARP-SETUP-3-MARKER.\n",
                encoding="utf-8",
            )
            (hyp_dir / "-big-guide.md").write_text(
                "# Big Guide\n\n## Overview\n\n" + ("Big guide body content.\n" * 1500),
                encoding="utf-8",
            )
            (hyp_dir / "-big guide.md").write_text(
                "# Big Guide Space\n\n## Overview\n\n" + ("Big guide space body.\n" * 1500),
                encoding="utf-8",
            )
            other_dir = adv_skills / "other-skill"
            other_dir.mkdir(parents=True)
            (other_dir / "SKILL.md").write_text(
                "---\nname: other-skill\ndescription: Other.\n---\n# Other\n\nOTHER-SKILL-MARKER.\n",
                encoding="utf-8",
            )
            dash_skill_dir = adv_skills / "-docs"
            dash_skill_dir.mkdir(parents=True)
            (dash_skill_dir / "SKILL.md").write_text(
                "---\nname: -docs\ndescription: Dash-prefixed skill.\n---\n"
                "# Dash Docs\n\nSee [guide](guide.md).\n",
                encoding="utf-8",
            )
            (dash_skill_dir / "guide.md").write_text(
                "# Dash Guide\n\n## Overview\n\nDOCS-GUIDE-OVERVIEW.\n\n" + ("Dash guide filler.\n" * 2000),
                encoding="utf-8",
            )
            adv_pack = {
                **{k: v for k, v in base_pack.items() if k not in ("replaces_skills", "stock_skills_env", "routers", "assets", "asset_hints", "asset_companions", "retool_rules")},
                "default_skill": "other-skill",
                "skill_aliases": {"alias-other": "other-skill"},
                "topic_aliases": ["venv"],
            }
            adv_db = tmp_path / "adv.db"
            build_upstream.build(corpus, cats, adv_db, skills_dirs=[adv_skills], pack=adv_pack)
            # Inject conflicting aliases into meta directly to verify runtime exact indexed skill precedence.
            adv_rw = sqlite3.connect(adv_db)
            adv_rw.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('aliases_json', ?)", (json.dumps({"pkg-shadow": "other-skill"}),))
            adv_rw.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('topic_aliases_json', ?)", (json.dumps(["pkg-shadow"]),))
            adv_rw.commit()
            adv_rw.close()
            adv_env = _isolated_env(extra={"OPINIONATED_UPSTREAM_DB": str(adv_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "adv-local")})
            r_prec = run_cli(ENGINE, ["skill", "pkg-shadow"], env=adv_env)
            self.assertEqual(r_prec.returncode, 0, r_prec.stderr)
            self.assertIn("INDEXED-SHADOW-SKILL-MARKER", r_prec.stdout)
            self.assertNotIn("OTHER-SKILL-MARKER", r_prec.stdout)
            self.assertIn("op-python skill pkg-shadow -- -guide 'setup#2'", r_prec.stdout)
            self.assertIn("[stay-unretooled](setup.md)", r_prec.stdout)
            self.assertIn("[also-unretooled](setup.md)", r_prec.stdout)

            # T28: ordinary skill overview hint includes `-- <topic>` so substituting `-guide` executes cleanly.
            read_one_lines = [ln.strip() for ln in r_prec.stdout.splitlines() if ln.strip().startswith("Read one:")]
            self.assertEqual(len(read_one_lines), 1, r_prec.stdout)
            hint_cmd = read_one_lines[0][len("Read one:"):].strip()
            self.assertIn("op-python skill pkg-shadow -- <topic>", hint_cmd)
            hint_argv = shlex.split(hint_cmd.replace("<topic>", "-guide"))
            r_hint_exec = run_cli(ENGINE, hint_argv[1:], env=adv_env)
            self.assertEqual(r_hint_exec.returncode, 0, r_hint_exec.stderr)
            self.assertIn("SETUP-HASH2-MARKER", r_hint_exec.stdout)

            r_h2 = run_cli(ENGINE, ["skill", "pkg-shadow", "--", "-guide", "setup#2"], env=adv_env)
            self.assertEqual(r_h2.returncode, 0, r_h2.stderr)
            self.assertIn("SETUP-HASH2-MARKER", r_h2.stdout)

            # T20: Full heading & full slug disambiguate colliding 48-char prefixes; 48-char exact anchor resolves alpha; nonexistent prefix fails.
            for q_beta in (long_beta, engine.slugify(long_beta)):
                r_beta = run_cli(ENGINE, ["skill", "pkg-shadow", "--", "-guide", q_beta], env=adv_env)
                self.assertEqual(r_beta.returncode, 0, (q_beta, r_beta.stderr))
                self.assertIn("LONG-BETA-MARKER", r_beta.stdout)
                self.assertNotIn("LONG-ALPHA-MARKER", r_beta.stdout)

            exact_48_anchor = engine.slugify(long_alpha)[:48]
            self.assertEqual(len(exact_48_anchor), 48)
            r_alpha_48 = run_cli(ENGINE, ["skill", "pkg-shadow", "--", "-guide", exact_48_anchor], env=adv_env)
            self.assertEqual(r_alpha_48.returncode, 0, r_alpha_48.stderr)
            self.assertIn("LONG-ALPHA-MARKER", r_alpha_48.stdout)
            self.assertNotIn("LONG-BETA-MARKER", r_alpha_48.stdout)

            r_gamma_miss = run_cli(
                ENGINE,
                ["skill", "pkg-shadow", "--", "-guide", f"{exact_48_anchor}-gamma"],
                env=adv_env,
            )
            self.assertNotEqual(r_gamma_miss.returncode, 0)

            r_csharp = run_cli(ENGINE, ["skill", "pkg-shadow", "c#", "setup"], env=adv_env)
            self.assertEqual(r_csharp.returncode, 0, r_csharp.stderr)
            self.assertIn("C-SHARP-SETUP-1-MARKER", r_csharp.stdout)
            self.assertNotIn("C-SHARP-SETUP-2-MARKER", r_csharp.stdout)
            self.assertNotIn("C-SHARP-SETUP-3-MARKER", r_csharp.stdout)

            r_csharp_2 = run_cli(ENGINE, ["skill", "pkg-shadow", "c#", "setup-2"], env=adv_env)
            self.assertEqual(r_csharp_2.returncode, 0, r_csharp_2.stderr)
            self.assertIn("C-SHARP-SETUP-2-MARKER", r_csharp_2.stdout)
            self.assertNotIn("C-SHARP-SETUP-1-MARKER", r_csharp_2.stdout)
            self.assertNotIn("C-SHARP-SETUP-3-MARKER", r_csharp_2.stdout)

            r_csharp_3 = run_cli(ENGINE, ["skill", "pkg-shadow", "c#", "Setup 2"], env=adv_env)
            self.assertEqual(r_csharp_3.returncode, 0, r_csharp_3.stderr)
            self.assertIn("C-SHARP-SETUP-3-MARKER", r_csharp_3.stdout)
            self.assertNotIn("C-SHARP-SETUP-1-MARKER", r_csharp_3.stdout)
            self.assertNotIn("C-SHARP-SETUP-2-MARKER", r_csharp_3.stdout)

            # F61: large option-like topic emits `-- -big-guide <name>` and quotes spaces cleanly.
            r_big_hint = run_cli(ENGINE, ["skill", "pkg-shadow", "--", "-big-guide"], env=adv_env)
            self.assertEqual(r_big_hint.returncode, 0, r_big_hint.stderr)
            self.assertIn("op-python skill pkg-shadow -- -big-guide <name>", r_big_hint.stdout)
            r_big_space_hint = run_cli(ENGINE, ["skill", "pkg-shadow", "--", "-big guide"], env=adv_env)
            self.assertEqual(r_big_space_hint.returncode, 0, r_big_space_hint.stderr)
            self.assertIn("op-python skill pkg-shadow -- '-big guide' <name>", r_big_space_hint.stdout)

            # F63: option-like skill name (-docs) places `--` before the skill in retooling and CLI hints.
            r_dash_skill = run_cli(ENGINE, ["skill", "--", "-docs"], env=adv_env)
            self.assertEqual(r_dash_skill.returncode, 0, r_dash_skill.stderr)
            self.assertIn("op-python skill -- -docs guide", r_dash_skill.stdout)
            self.assertIn("op-python skill -- -docs <topic>", r_dash_skill.stdout)
            r_dash_big = run_cli(ENGINE, ["skill", "--", "-docs", "guide"], env=adv_env)
            self.assertEqual(r_dash_big.returncode, 0, r_dash_big.stderr)
            self.assertIn("op-python skill -- -docs guide <name>", r_dash_big.stdout)
            r_dash_sec = run_cli(ENGINE, ["skill", "--", "-docs", "guide", "overview"], env=adv_env)
            self.assertEqual(r_dash_sec.returncode, 0, r_dash_sec.stderr)
            self.assertIn("DOCS-GUIDE-OVERVIEW.", r_dash_sec.stdout)
            r_dash_miss = run_cli(ENGINE, ["skill", "--", "-docs", "nonexistent"], env=adv_env)
            self.assertNotEqual(r_dash_miss.returncode, 0)
            self.assertIn("op-python skill --toc -- -docs", r_dash_miss.stderr)

            # Build standard fixture DB for F53, T21, T18, F57, F58 tests.
            std_db = tmp_path / "std.db"
            std_local = tmp_path / "std-local"
            build_upstream.build(corpus, cats, std_db, skills_dirs=[skills_root], pack=_sample_pack(asset_sha=sha))
            std_env = _isolated_env(extra={"OPINIONATED_UPSTREAM_DB": str(std_db), "OPINIONATED_LOCAL_DIR": str(std_local)})

            # T21: pytest query hits f55-dev uncategorized local device note by default and excludes it when filtered.
            self.assertEqual(
                run_cli(ENGINE, ["device", "set", "--id", "f55-dev", "--title", "pytest local rule", "--body", "Run pytest -q offline."], env=std_env).returncode,
                0,
            )
            r_pytest_all = run_cli(ENGINE, ["search", "pytest"], env=std_env)
            self.assertEqual(r_pytest_all.returncode, 0, r_pytest_all.stderr)
            self.assertIn("[DEVICE] local:f55-dev", r_pytest_all.stdout)
            r_pytest_cat = run_cli(ENGINE, ["search", "pytest", "--category", "runtime"], env=std_env)
            self.assertEqual(r_pytest_cat.returncode, 0, r_pytest_cat.stderr)
            self.assertIn("boundary-396-note", r_pytest_cat.stdout)
            self.assertNotIn("[DEVICE] local:f55-dev", r_pytest_cat.stdout)
            r_pytest_tag = run_cli(ENGINE, ["search", "pytest", "--tag", "pytest"], env=std_env)
            self.assertEqual(r_pytest_tag.returncode, 0, r_pytest_tag.stderr)
            self.assertIn("boundary-396-note", r_pytest_tag.stdout)
            self.assertNotIn("[DEVICE] local:f55-dev", r_pytest_tag.stdout)

            # F53: EIO rollback with --force restores originals and emits zero partial stdout; fresh EIO removes created file; ASCII locale handles cafe.py.
            rb_dir = tmp_path / "rb-force"
            rb_dir.mkdir()
            (rb_dir / "scaffold.py").write_bytes(b"ORIGINAL-MAIN")
            os.chmod(rb_dir / "scaffold.py", 0o640)
            (rb_dir / "pyproject.toml.tmpl").write_bytes(b"ORIGINAL-COMP")
            os.chmod(rb_dir / "pyproject.toml.tmpl", 0o600)
            rb_script = tmp_path / "run_eio.py"
            rb_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig = engine._publish_staged_asset_fd\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "calls = 0\n"
                "def flaky(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    if calls == 2:\n"
                "        raise OSError(errno.EIO, 'simulated EIO')\n"
                "    return orig(*args, **kwargs)\n"
                "def flaky_replace(src, dst, *args, **kwargs):\n"
                "    if os.environ.get('SIMULATE_RESTORE_EIO') == '1' and str(src).startswith('.sp-bak-') and dst == 'scaffold.py':\n"
                "        raise OSError(errno.EIO, 'simulated restore EIO')\n"
                "    return orig_replace(src, dst, *args, **kwargs)\n"
                "def flaky_link(src, dst, *args, **kwargs):\n"
                "    if os.environ.get('SIMULATE_RESTORE_EIO') == '1' and (str(src).startswith('.sp-bak-') or str(src).startswith('/proc/self/fd/')) and dst == 'scaffold.py':\n"
                "        raise OSError(errno.EIO, 'simulated restore EIO')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "engine._publish_staged_asset_fd = flaky\n"
                "os.replace = flaky_replace\n"
                "os.link = flaky_link\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_eio_force = subprocess.run(
                [sys.executable, str(rb_script), "asset", "py-packaging/scaffold.py", str(rb_dir), "--force"],
                capture_output=True, text=True, env={**std_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_eio_force.returncode, 0)
            self.assertEqual(r_eio_force.stdout, "")
            self.assertEqual((rb_dir / "scaffold.py").read_bytes(), b"ORIGINAL-MAIN")
            self.assertEqual(stat.S_IMODE((rb_dir / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((rb_dir / "pyproject.toml.tmpl").read_bytes(), b"ORIGINAL-COMP")
            self.assertEqual(stat.S_IMODE((rb_dir / "pyproject.toml.tmpl").stat().st_mode), 0o600)
            self.assertEqual(sorted(p.name for p in rb_dir.iterdir()), ["pyproject.toml.tmpl", "scaffold.py"])

            # T22: combined publish + rollback failure preserves the unrecovered backup and warns with its path.
            r_eio_double = subprocess.run(
                [sys.executable, str(rb_script), "asset", "py-packaging/scaffold.py", str(rb_dir), "--force"],
                capture_output=True, text=True,
                env={**std_env, "PYTHONPATH": str(REPO_ROOT), "SIMULATE_RESTORE_EIO": "1"},
                check=False,
            )
            self.assertNotEqual(r_eio_double.returncode, 0)
            self.assertEqual(r_eio_double.stdout, "")
            self.assertIn("preserving backup at", r_eio_double.stderr)
            bak_files = [p for p in rb_dir.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_files), 1, list(rb_dir.iterdir()))
            self.assertIn(str(bak_files[0]), r_eio_double.stderr)
            self.assertEqual(bak_files[0].read_bytes(), b"ORIGINAL-MAIN")
            self.assertEqual(stat.S_IMODE(bak_files[0].stat().st_mode), 0o640)

            # T22 (3 assets + closed stderr): BrokenPipeError in _warn does not stop earlier rollback or delete pending backups.
            t22_skills = tmp_path / "t22-skills"
            t22_sha = _write_sample_skills(t22_skills, include_scout=True)
            (t22_skills / "py-packaging" / "extra.cfg").write_text("[extra]\nok = 1\n", encoding="utf-8")
            t22_pack = _sample_pack(asset_sha=t22_sha)
            t22_pack["assets"].append({"skill": "py-packaging", "filename": "extra.cfg"})
            t22_pack["asset_companions"] = {
                "py-packaging/scaffold.py": ["py-packaging/pyproject.toml.tmpl", "py-packaging/extra.cfg"],
            }
            t22_db = tmp_path / "t22.db"
            build_upstream.build(corpus, cats, t22_db, skills_dirs=[t22_skills], pack=t22_pack)
            t22_env = {**std_env, "OPINIONATED_UPSTREAM_DB": str(t22_db), "OPINIONATED_LOCAL_DIR": str(tmp_path / "t22-local")}
            t22_dest = tmp_path / "t22-dest"
            t22_dest.mkdir()
            (t22_dest / "scaffold.py").write_bytes(b"T22-ORIG-0")
            os.chmod(t22_dest / "scaffold.py", 0o640)
            (t22_dest / "pyproject.toml.tmpl").write_bytes(b"T22-ORIG-1")
            os.chmod(t22_dest / "pyproject.toml.tmpl", 0o600)
            (t22_dest / "extra.cfg").write_bytes(b"T22-ORIG-2")
            os.chmod(t22_dest / "extra.cfg", 0o644)
            rb3_script = tmp_path / "run_eio3.py"
            rb3_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig = engine._publish_staged_asset_fd\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "calls = 0\n"
                "def flaky_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    if calls == 3:\n"
                "        raise OSError(errno.EIO, 'simulated 3rd asset EIO')\n"
                "    return orig(*args, **kwargs)\n"
                "def flaky_rep(src, dst, *args, **kwargs):\n"
                "    if str(src).startswith('.sp-bak-') and dst == 'pyproject.toml.tmpl':\n"
                "        raise OSError(errno.EIO, 'simulated comp1 restore EIO')\n"
                "    return orig_replace(src, dst, *args, **kwargs)\n"
                "def flaky_link(src, dst, *args, **kwargs):\n"
                "    if (str(src).startswith('.sp-bak-') or str(src).startswith('/proc/self/fd/')) and dst == 'pyproject.toml.tmpl':\n"
                "        raise OSError(errno.EIO, 'simulated comp1 restore EIO')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "def broken_warn(msg):\n"
                "    raise BrokenPipeError('simulated closed stderr')\n"
                "engine._publish_staged_asset_fd = flaky_pub\n"
                "engine._warn = broken_warn\n"
                "os.replace = flaky_rep\n"
                "os.link = flaky_link\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_rb3 = subprocess.run(
                [sys.executable, str(rb3_script), "asset", "py-packaging/scaffold.py", str(t22_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_rb3.returncode, 0)
            self.assertEqual(r_rb3.stdout, "")
            self.assertEqual((t22_dest / "scaffold.py").read_bytes(), b"T22-ORIG-0")
            self.assertEqual(stat.S_IMODE((t22_dest / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((t22_dest / "extra.cfg").read_bytes(), b"T22-ORIG-2")
            t22_baks = [p for p in t22_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(t22_baks), 1, list(t22_dest.iterdir()))
            self.assertEqual(t22_baks[0].read_bytes(), b"T22-ORIG-1")
            self.assertEqual(stat.S_IMODE(t22_baks[0].stat().st_mode), 0o600)

            # F62: KeyboardInterrupt immediately after companion replacement still restores BOTH primary and companion.
            t22_int_dest = tmp_path / "t22-dest-int"
            t22_int_dest.mkdir()
            (t22_int_dest / "scaffold.py").write_bytes(b"T22-ORIG-0")
            os.chmod(t22_int_dest / "scaffold.py", 0o640)
            (t22_int_dest / "pyproject.toml.tmpl").write_bytes(b"T22-ORIG-1")
            os.chmod(t22_int_dest / "pyproject.toml.tmpl", 0o600)
            (t22_int_dest / "extra.cfg").write_bytes(b"T22-ORIG-2")
            os.chmod(t22_int_dest / "extra.cfg", 0o644)
            rb_int_script = tmp_path / "run_int_after_replace.py"
            rb_int_script.write_text(
                "import sys\n"
                "from skillpack import engine\n"
                "orig = engine._publish_staged_asset_fd\n"
                "calls = 0\n"
                "def interrupting_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    res = orig(*args, **kwargs)\n"
                "    if calls == 2:\n"
                "        raise KeyboardInterrupt('simulated SIGINT right after replace')\n"
                "    return res\n"
                "engine._publish_staged_asset_fd = interrupting_pub\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_int = subprocess.run(
                [sys.executable, str(rb_int_script), "asset", "py-packaging/scaffold.py", str(t22_int_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_int.returncode, 0)
            self.assertEqual(r_int.stdout, "")
            self.assertEqual((t22_int_dest / "scaffold.py").read_bytes(), b"T22-ORIG-0")
            self.assertEqual(stat.S_IMODE((t22_int_dest / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((t22_int_dest / "pyproject.toml.tmpl").read_bytes(), b"T22-ORIG-1")
            self.assertEqual(stat.S_IMODE((t22_int_dest / "pyproject.toml.tmpl").stat().st_mode), 0o600)
            self.assertEqual((t22_int_dest / "extra.cfg").read_bytes(), b"T22-ORIG-2")
            self.assertEqual(
                sorted(p.name for p in t22_int_dest.iterdir()),
                ["extra.cfg", "pyproject.toml.tmpl", "scaffold.py"],
            )

            # T26: Interrupt at commit boundary (3rd asset replacement) + restore EIO preserves unrecovered backup cleanly.
            t26_dest = tmp_path / "t26-dest"
            t26_dest.mkdir()
            (t26_dest / "scaffold.py").write_bytes(b"T26-ORIG-0")
            os.chmod(t26_dest / "scaffold.py", 0o640)
            (t26_dest / "pyproject.toml.tmpl").write_bytes(b"T26-ORIG-1")
            os.chmod(t26_dest / "pyproject.toml.tmpl", 0o600)
            (t26_dest / "extra.cfg").write_bytes(b"T26-ORIG-2")
            os.chmod(t26_dest / "extra.cfg", 0o644)
            rb_t26_script = tmp_path / "run_t26_commit_int.py"
            rb_t26_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig = engine._publish_staged_asset_fd\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "calls = 0\n"
                "def flaky_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    res = orig(*args, **kwargs)\n"
                "    if calls == 3:\n"
                "        raise KeyboardInterrupt('simulated SIGINT at commit boundary')\n"
                "    return res\n"
                "def flaky_rep(src, dst, *args, **kwargs):\n"
                "    if str(src).startswith('.sp-bak-') and dst == 'pyproject.toml.tmpl':\n"
                "        raise OSError(errno.EIO, 'simulated T26 restore EIO')\n"
                "    return orig_replace(src, dst, *args, **kwargs)\n"
                "def flaky_link(src, dst, *args, **kwargs):\n"
                "    if (str(src).startswith('.sp-bak-') or str(src).startswith('/proc/self/fd/')) and dst == 'pyproject.toml.tmpl':\n"
                "        raise OSError(errno.EIO, 'simulated T26 restore EIO')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "engine._publish_staged_asset_fd = flaky_pub\n"
                "os.replace = flaky_rep\n"
                "os.link = flaky_link\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t26 = subprocess.run(
                [sys.executable, str(rb_t26_script), "asset", "py-packaging/scaffold.py", str(t26_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t26.returncode, 0)
            self.assertEqual(r_t26.stdout, "")
            self.assertEqual((t26_dest / "scaffold.py").read_bytes(), b"T26-ORIG-0")
            self.assertEqual(stat.S_IMODE((t26_dest / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((t26_dest / "extra.cfg").read_bytes(), b"T26-ORIG-2")
            t26_baks = [p for p in t26_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(t26_baks), 1, list(t26_dest.iterdir()))
            self.assertIn(str(t26_baks[0]), r_t26.stderr)
            self.assertEqual(t26_baks[0].read_bytes(), b"T26-ORIG-1")
            self.assertEqual(stat.S_IMODE(t26_baks[0].stat().st_mode), 0o600)

            # T27: Interrupted creation of previously absent companion rolls back cleanly (force=False and force=True),
            # while TOCTOU foreign file on force=False is never deleted.
            t27_absent_nf = tmp_path / "t27-absent-noforce"
            t27_absent_nf.mkdir()
            r_t27_nf = subprocess.run(
                [sys.executable, str(rb_int_script), "asset", "py-packaging/scaffold.py", str(t27_absent_nf)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t27_nf.returncode, 0)
            self.assertEqual(r_t27_nf.stdout, "")
            self.assertEqual(list(t27_absent_nf.iterdir()), [])

            t27_absent_f = tmp_path / "t27-absent-force"
            t27_absent_f.mkdir()
            (t27_absent_f / "scaffold.py").write_bytes(b"T27-ORIG-0")
            os.chmod(t27_absent_f / "scaffold.py", 0o640)
            r_t27_f = subprocess.run(
                [sys.executable, str(rb_int_script), "asset", "py-packaging/scaffold.py", str(t27_absent_f), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t27_f.returncode, 0)
            self.assertEqual(r_t27_f.stdout, "")
            self.assertEqual((t27_absent_f / "scaffold.py").read_bytes(), b"T27-ORIG-0")
            self.assertEqual(stat.S_IMODE((t27_absent_f / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual([p.name for p in t27_absent_f.iterdir()], ["scaffold.py"])

            t27_toctou = tmp_path / "t27-toctou"
            t27_toctou.mkdir()
            rb_toctou_script = tmp_path / "run_t27_toctou.py"
            rb_toctou_script.write_text(
                "import sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "orig = engine._publish_staged_asset_fd\n"
                "calls = 0\n"
                "def racing_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    if calls == 2:\n"
                "        Path(sys.argv[3], 'pyproject.toml.tmpl').write_bytes(b'FOREIGN-FILE')\n"
                "    return orig(*args, **kwargs)\n"
                "engine._publish_staged_asset_fd = racing_pub\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_toctou = subprocess.run(
                [sys.executable, str(rb_toctou_script), "asset", "py-packaging/scaffold.py", str(t27_toctou)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_toctou.returncode, 0)
            self.assertEqual(r_toctou.stdout, "")
            self.assertFalse((t27_toctou / "scaffold.py").exists())
            self.assertEqual((t27_toctou / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-FILE")

            # T26 (true post-commit boundary): SIGINT immediately after committed=True neither enters rollback nor triggers restore EIO.
            t26_post_dest = tmp_path / "t26-post-dest"
            t26_post_dest.mkdir()
            (t26_post_dest / "scaffold.py").write_bytes(b"T26-ORIG-0")
            (t26_post_dest / "pyproject.toml.tmpl").write_bytes(b"T26-ORIG-1")
            (t26_post_dest / "extra.cfg").write_bytes(b"T26-ORIG-2")
            rb_t26_post_script = tmp_path / "run_t26_post_commit.py"
            rb_t26_post_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "tracked_fds = {}\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def fail_restore(src, dst, *args, **kwargs):\n"
                "    if str(src).startswith('.sp-bak-') and dst == 'pyproject.toml.tmpl':\n"
                "        raise OSError(errno.EIO, 'unexpected rollback')\n"
                "    return orig_replace(src, dst, *args, **kwargs)\n"
                "def fail_link_restore(src, dst, *args, **kwargs):\n"
                "    if (str(src).startswith('.sp-bak-') or str(src).startswith('/proc/self/fd/')) and dst == 'pyproject.toml.tmpl':\n"
                "        raise OSError(errno.EIO, 'unexpected rollback')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.replace = fail_restore\n"
                "os.link = fail_link_restore\n"
                "fired = False\n"
                "def tracer(frame, event, arg):\n"
                "    if event == 'call' and frame.f_code is engine.cmd_asset.__code__:\n"
                "        def local_trace(f, ev, a):\n"
                "            global fired\n"
                "            if ev == 'line' and f.f_locals.get('committed') is True and not fired:\n"
                "                fired = True\n"
                "                raise KeyboardInterrupt('simulated SIGINT right after committed=True')\n"
                "            return local_trace\n"
                "        return local_trace\n"
                "    return None\n"
                "sys.settrace(tracer)\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    sys.settrace(None)\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t26_post = subprocess.run(
                [sys.executable, str(rb_t26_post_script), "asset", "py-packaging/scaffold.py", str(t26_post_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t26_post.returncode, 0)
            self.assertEqual(r_t26_post.stdout, "", r_t26_post.stdout)
            self.assertNotIn("preserving backup at", r_t26_post.stderr)
            bak_t26_post = [p for p in t26_post_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_t26_post), 3)
            self.assertEqual(
                sorted(p.read_bytes() for p in bak_t26_post),
                [b"T26-ORIG-0", b"T26-ORIG-1", b"T26-ORIG-2"],
            )
            self.assertNotEqual((t26_post_dest / "scaffold.py").read_bytes(), b"T26-ORIG-0")
            self.assertNotEqual((t26_post_dest / "pyproject.toml.tmpl").read_bytes(), b"T26-ORIG-1")
            self.assertNotEqual((t26_post_dest / "extra.cfg").read_bytes(), b"T26-ORIG-2")

            # T29: ENOTSUP hardlink fallback interrupted before/during fstat(dfd) closes fd and rolls back completely.
            rb_t29_script = tmp_path / "run_t29_fallback.py"
            rb_t29_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_close = os.close\n"
                "orig_fstat = os.fstat\n"
                "mode = sys.argv[1]\n"
                "comp_fds = set()\n"
                "tracked_open = set()\n"
                "fstat_calls = 0\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'simulated ENOTSUP')\n"
                "def track_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if path == 'pyproject.toml.tmpl' and (flags & os.O_CREAT):\n"
                "        comp_fds.add(fd)\n"
                "        tracked_open.add(fd)\n"
                "    return fd\n"
                "def track_close(fd):\n"
                "    tracked_open.discard(fd)\n"
                "    return orig_close(fd)\n"
                "def hook_fstat(fd):\n"
                "    global fstat_calls\n"
                "    if fd in comp_fds:\n"
                "        fstat_calls += 1\n"
                "        if mode == 'int_once' and fstat_calls == 1:\n"
                "            raise KeyboardInterrupt('simulated SIGINT before fstat')\n"
                "        if mode == 'always_eio':\n"
                "            raise OSError(errno.EIO, 'simulated fstat EIO')\n"
                "        if mode == 'eio_then_int':\n"
                "            if fstat_calls == 1:\n"
                "                raise OSError(errno.EIO, 'simulated first fstat EIO')\n"
                "            raise KeyboardInterrupt('simulated SIGINT on retry fstat')\n"
                "    return orig_fstat(fd)\n"
                "close_eio_counts = {}\n"
                "def hook_close(fd):\n"
                "    tracked_open.discard(fd)\n"
                "    if fd in comp_fds and mode == 'close_eio':\n"
                "        close_eio_counts[fd] = close_eio_counts.get(fd, 0) + 1\n"
                "        orig_close(fd)\n"
                "        raise OSError(errno.EIO, 'simulated close EIO')\n"
                "    return orig_close(fd)\n"
                "os.link = no_link\n"
                "os.open = track_open\n"
                "os.close = hook_close\n"
                "os.fstat = hook_fstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_open:\n"
                "        print(f'LEAKED_FD:{sorted(tracked_open)}')\n"
                "    if any(v > 1 for v in close_eio_counts.values()):\n"
                "        print(f'CLOSE_RETRY:{close_eio_counts}')\n",
                encoding="utf-8",
            )
            for t29_mode in ("int_once", "always_eio", "eio_then_int", "close_eio"):
                t29_dest = tmp_path / f"t29-{t29_mode}"
                t29_dest.mkdir()
                r_t29 = subprocess.run(
                    [sys.executable, str(rb_t29_script), t29_mode, "asset", "py-packaging/scaffold.py", str(t29_dest)],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t29.returncode, 0, t29_mode)
                self.assertEqual(r_t29.stdout, "", (t29_mode, r_t29.stdout))
                if t29_mode in ("int_once", "close_eio"):
                    self.assertEqual(list(t29_dest.iterdir()), [], t29_mode)
                else:
                    self.assertIn("preserving entry to avoid deleting unowned data", r_t29.stderr, t29_mode)
                    self.assertEqual([p.name for p in t29_dest.iterdir()], ["pyproject.toml.tmpl"], t29_mode)

            # T31a: ENOTSUP + persistent fstat EIO + empty foreign replacement preserves foreign empty file.
            t31a_dest = tmp_path / "t31a-empty-foreign"
            t31a_dest.mkdir()
            rb_t31a_script = tmp_path / "run_t31a.py"
            rb_t31a_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_fstat = os.fstat\n"
                "dest_dir = Path(sys.argv[1])\n"
                "comp_fds = set()\n"
                "replaced = False\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'simulated ENOTSUP')\n"
                "def track_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if path == 'pyproject.toml.tmpl' and (flags & os.O_CREAT):\n"
                "        comp_fds.add(fd)\n"
                "    return fd\n"
                "def hook_fstat(fd):\n"
                "    global replaced\n"
                "    if fd in comp_fds:\n"
                "        if not replaced:\n"
                "            replaced = True\n"
                "            tf = dest_dir / 'empty_foreign.tmp'\n"
                "            tf.write_bytes(b'')\n"
                "            os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "        raise OSError(errno.EIO, 'persistent fstat EIO')\n"
                "    return orig_fstat(fd)\n"
                "os.link = no_link\n"
                "os.open = track_open\n"
                "os.fstat = hook_fstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t31a = subprocess.run(
                [sys.executable, str(rb_t31a_script), str(t31a_dest), "asset", "py-packaging/scaffold.py", str(t31a_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t31a.returncode, 0)
            self.assertIn("preserving entry to avoid deleting unowned data", r_t31a.stderr)
            self.assertEqual([p.name for p in t31a_dest.iterdir()], ["pyproject.toml.tmpl"])
            self.assertEqual((t31a_dest / "pyproject.toml.tmpl").read_bytes(), b"")

            # T31c: Staging inode recycled immediately after fallback publication is rejected during rollback.
            t31c_dest = tmp_path / "t31c-recycled-staging"
            t31c_dest.mkdir()
            rb_t31c_script = tmp_path / "run_t31c.py"
            rb_t31c_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "orig_stage = engine._stage_asset_fd\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_lstat = os.lstat\n"
                "dest_dir = Path(sys.argv[1])\n"
                "staging_ids = []\n"
                "pub_calls = 0\n"
                "failed_3rd = False\n"
                "raced = False\n"
                "def hook_stage(row, write_fd, seq=0):\n"
                "    tmp_name, mode = orig_stage(row, write_fd, seq=seq)\n"
                "    if row['filename'] == 'pyproject.toml.tmpl':\n"
                "        st = orig_lstat(tmp_name, dir_fd=write_fd)\n"
                "        staging_ids.append((st.st_dev, st.st_ino))\n"
                "    return tmp_name, mode\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls, failed_3rd\n"
                "    pub_calls += 1\n"
                "    if pub_calls == 3:\n"
                "        failed_3rd = True\n"
                "        raise OSError(errno.EIO, 'fail 3rd asset')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    global raced\n"
                "    st = orig_lstat(path, *args, **kwargs)\n"
                "    if failed_3rd and not raced and path == 'pyproject.toml.tmpl' and staging_ids:\n"
                "        raced = True\n"
                "        tf = dest_dir / 'recycled.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-RECYCLED')\n"
                "        os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "        s_dev, s_ino = staging_ids[0]\n"
                "        vals = list(st)\n"
                "        vals[1] = s_ino\n"
                "        vals[2] = s_dev\n"
                "        return os.stat_result(vals)\n"
                "    return st\n"
                "os.link = no_link\n"
                "os.lstat = hook_lstat\n"
                "engine._stage_asset_fd = hook_stage\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t31c = subprocess.run(
                [sys.executable, str(rb_t31c_script), str(t31c_dest), "asset", "py-packaging/scaffold.py", str(t31c_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t31c.returncode, 0)
            self.assertEqual(r_t31c.stdout, "")
            self.assertEqual([p.name for p in t31c_dest.iterdir()], ["pyproject.toml.tmpl"])
            self.assertEqual((t31c_dest / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-RECYCLED")

            # T30: Foreign replacement during fallback write failure or rollback lstat-vs-unlink window survives untouched.
            t30_write_dest = tmp_path / "t30-write-race"
            t30_write_dest.mkdir()
            rb_t30a_script = tmp_path / "run_t30_write_race.py"
            rb_t30a_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_write = os.write\n"
                "dest_dir = Path(sys.argv[1])\n"
                "comp_fds = set()\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'simulated ENOTSUP')\n"
                "def track_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if path == 'pyproject.toml.tmpl' and (flags & os.O_CREAT):\n"
                "        comp_fds.add(fd)\n"
                "    return fd\n"
                "def race_write(fd, data):\n"
                "    if fd in comp_fds:\n"
                "        tmp_foreign = dest_dir / 'foreign.tmp'\n"
                "        tmp_foreign.write_bytes(b'FOREIGN-WRITE-RACE')\n"
                "        os.replace(tmp_foreign, dest_dir / 'pyproject.toml.tmpl')\n"
                "        raise OSError(errno.EIO, 'simulated fallback write EIO')\n"
                "    return orig_write(fd, data)\n"
                "os.link = no_link\n"
                "os.open = track_open\n"
                "os.write = race_write\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t30a = subprocess.run(
                [sys.executable, str(rb_t30a_script), str(t30_write_dest), "asset", "py-packaging/scaffold.py", str(t30_write_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t30a.returncode, 0)
            self.assertEqual(r_t30a.stdout, "")
            self.assertEqual([p.name for p in t30_write_dest.iterdir()], ["pyproject.toml.tmpl"])
            self.assertEqual((t30_write_dest / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-WRITE-RACE")

            rb_t30b_script = tmp_path / "run_t30_rb_race.py"
            rb_t30b_script.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_lstat = os.lstat\n"
                "dest_dir = Path(sys.argv[1])\n"
                "calls = 0\n"
                "interrupted = False\n"
                "raced = False\n"
                "def int_pub(*args, **kwargs):\n"
                "    global calls, interrupted\n"
                "    calls += 1\n"
                "    res = orig_pub(*args, **kwargs)\n"
                "    if calls == 2:\n"
                "        interrupted = True\n"
                "        raise KeyboardInterrupt('simulated SIGINT right after comp1')\n"
                "    return res\n"
                "def racing_lstat(path, *args, **kwargs):\n"
                "    global raced\n"
                "    st = orig_lstat(path, *args, **kwargs)\n"
                "    if interrupted and not raced and path == 'pyproject.toml.tmpl':\n"
                "        raced = True\n"
                "        tmp_f = dest_dir / 'race.tmp'\n"
                "        tmp_f.write_bytes(b'FOREIGN-ROLLBACK-RACE')\n"
                "        os.replace(tmp_f, dest_dir / 'pyproject.toml.tmpl')\n"
                "    return st\n"
                "engine._publish_staged_asset_fd = int_pub\n"
                "os.lstat = racing_lstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            t30b_nf = tmp_path / "t30b-noforce"
            t30b_nf.mkdir()
            r_t30b_nf = subprocess.run(
                [sys.executable, str(rb_t30b_script), str(t30b_nf), "asset", "py-packaging/scaffold.py", str(t30b_nf)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t30b_nf.returncode, 0)
            self.assertEqual(r_t30b_nf.stdout, "")
            self.assertEqual([p.name for p in t30b_nf.iterdir()], ["pyproject.toml.tmpl"])
            self.assertEqual((t30b_nf / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-ROLLBACK-RACE")

            t30b_f = tmp_path / "t30b-force"
            t30b_f.mkdir()
            (t30b_f / "scaffold.py").write_bytes(b"T30-ORIG-0")
            os.chmod(t30b_f / "scaffold.py", 0o640)
            r_t30b_f = subprocess.run(
                [sys.executable, str(rb_t30b_script), str(t30b_f), "asset", "py-packaging/scaffold.py", str(t30b_f), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t30b_f.returncode, 0)
            self.assertEqual(r_t30b_f.stdout, "")
            self.assertEqual(sorted(p.name for p in t30b_f.iterdir()), ["pyproject.toml.tmpl", "scaffold.py"])
            self.assertEqual((t30b_f / "scaffold.py").read_bytes(), b"T30-ORIG-0")
            self.assertEqual(stat.S_IMODE((t30b_f / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((t30b_f / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-ROLLBACK-RACE")

            # T33a + T33b + T31b: Foreign symlink preservation, third-writer preservation, and ENOTSUP claim preservation with warning.
            t33_sym_target = tmp_path / "t33-sym-target.txt"
            t33_sym_target.write_text("sym-referent", encoding="utf-8")
            rb_t33_script = tmp_path / "run_t33.py"
            rb_t33_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "sym_target = sys.argv[3]\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_lstat = os.lstat\n"
                "orig_rename = os.rename\n"
                "orig_link = os.link\n"
                "calls = 0\n"
                "interrupted = False\n"
                "raced = False\n"
                "if mode == 'enotsup_race':\n"
                "    def enotsup_link(*args, **kwargs):\n"
                "        raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "    os.link = enotsup_link\n"
                "def int_pub(*args, **kwargs):\n"
                "    global calls, interrupted\n"
                "    calls += 1\n"
                "    res = orig_pub(*args, **kwargs)\n"
                "    if calls == 2:\n"
                "        interrupted = True\n"
                "        raise KeyboardInterrupt('simulated SIGINT')\n"
                "    return res\n"
                "def racing_lstat(path, *args, **kwargs):\n"
                "    global raced\n"
                "    st = orig_lstat(path, *args, **kwargs)\n"
                "    if interrupted and not raced and path == 'pyproject.toml.tmpl':\n"
                "        raced = True\n"
                "        if mode == 'symlink':\n"
                "            ts = dest_dir / 'sym.tmp'\n"
                "            os.symlink(sym_target, ts)\n"
                "            os.replace(ts, dest_dir / 'pyproject.toml.tmpl')\n"
                "        else:\n"
                "            tf = dest_dir / 'foreign.tmp'\n"
                "            tf.write_bytes(b'FOREIGN-STRANDED')\n"
                "            os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "    return st\n"
                "def racing_rename(src, dst, *args, **kwargs):\n"
                "    res = orig_rename(src, dst, *args, **kwargs)\n"
                "    if interrupted and mode in ('third_writer', 'enotsup_race') and src == 'pyproject.toml.tmpl' and str(dst).startswith('.sp-rm-'):\n"
                "        (dest_dir / 'pyproject.toml.tmpl').write_bytes(b'THIRD-OCCUPIER')\n"
                "    return res\n"
                "engine._publish_staged_asset_fd = int_pub\n"
                "os.lstat = racing_lstat\n"
                "os.rename = racing_rename\n"
                "sys.argv = ['engine'] + sys.argv[4:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            t33a_dest = tmp_path / "t33a-symlink"
            t33a_dest.mkdir()
            r_t33a = subprocess.run(
                [sys.executable, str(rb_t33_script), "symlink", str(t33a_dest), str(t33_sym_target), "asset", "py-packaging/scaffold.py", str(t33a_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t33a.returncode, 0)
            self.assertEqual([p.name for p in t33a_dest.iterdir()], ["pyproject.toml.tmpl"])
            self.assertTrue((t33a_dest / "pyproject.toml.tmpl").is_symlink())
            self.assertEqual((t33a_dest / "pyproject.toml.tmpl").readlink(), t33_sym_target)

            for race_mode in ("third_writer", "enotsup_race"):
                t33_dest = tmp_path / f"t33-{race_mode}"
                t33_dest.mkdir()
                r_t33_race = subprocess.run(
                    [
                        sys.executable, str(rb_t33_script), race_mode, str(t33_dest), str(t33_sym_target),
                        "asset", "py-packaging/scaffold.py", str(t33_dest),
                        *(["--force"] if race_mode == "enotsup_race" else []),
                    ],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t33_race.returncode, 0, race_mode)
                self.assertEqual((t33_dest / "pyproject.toml.tmpl").read_bytes(), b"THIRD-OCCUPIER", race_mode)
                claims = [p for p in t33_dest.iterdir() if p.name.startswith(".sp-rm-")]
                self.assertEqual(len(claims), 1, (race_mode, list(t33_dest.iterdir())))
                self.assertEqual(claims[0].read_bytes(), b"FOREIGN-STRANDED", race_mode)
                self.assertIn(str(claims[0]), r_t33_race.stderr, race_mode)

            # T31b (absence-check vs replace race guard): if an unsafe absence lstat check ran under ENOTSUP,
            # creating THIRD-OCCUPIER during FileNotFoundError would still never be overwritten by os.replace.
            t31b_dest = tmp_path / "t31b-check-replace"
            t31b_dest.mkdir()
            rb_t31b_script = tmp_path / "run_t31b.py"
            rb_t31b_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_lstat = os.lstat\n"
                "orig_rename = os.rename\n"
                "calls = 0\n"
                "interrupted = False\n"
                "raced = False\n"
                "renamed_claim = False\n"
                "replaced_in_claim = False\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def int_pub(*args, **kwargs):\n"
                "    global calls, interrupted\n"
                "    calls += 1\n"
                "    res = orig_pub(*args, **kwargs)\n"
                "    if calls == 2:\n"
                "        interrupted = True\n"
                "        raise KeyboardInterrupt('simulated SIGINT')\n"
                "    return res\n"
                "def hook_rename(src, dst, *args, **kwargs):\n"
                "    global renamed_claim\n"
                "    res = orig_rename(src, dst, *args, **kwargs)\n"
                "    if interrupted and src == 'pyproject.toml.tmpl' and str(dst).startswith('.sp-rm-'):\n"
                "        renamed_claim = True\n"
                "    return res\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    global raced, replaced_in_claim\n"
                "    if renamed_claim and path == 'pyproject.toml.tmpl':\n"
                "        try:\n"
                "            return orig_lstat(path, *args, **kwargs)\n"
                "        except FileNotFoundError:\n"
                "            if not replaced_in_claim:\n"
                "                replaced_in_claim = True\n"
                "                (dest_dir / 'pyproject.toml.tmpl').write_bytes(b'THIRD-CHECK-RACE')\n"
                "            raise\n"
                "    st = orig_lstat(path, *args, **kwargs)\n"
                "    if interrupted and not raced and path == 'pyproject.toml.tmpl':\n"
                "        raced = True\n"
                "        tf = dest_dir / 'foreign.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-CHECK-RACE')\n"
                "        os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "    return st\n"
                "os.link = no_link\n"
                "os.lstat = hook_lstat\n"
                "os.rename = hook_rename\n"
                "engine._publish_staged_asset_fd = int_pub\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t31b = subprocess.run(
                [sys.executable, str(rb_t31b_script), str(t31b_dest), "asset", "py-packaging/scaffold.py", str(t31b_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t31b.returncode, 0)
            self.assertFalse((t31b_dest / "scaffold.py").exists())
            claims_31b = [p for p in t31b_dest.iterdir() if p.name.startswith(".sp-rm-")]
            self.assertEqual(len(claims_31b), 1, list(t31b_dest.iterdir()))
            self.assertEqual(claims_31b[0].read_bytes(), b"FOREIGN-CHECK-RACE")
            self.assertIn(str(claims_31b[0]), r_t31b.stderr)

            # T34a + T34b: Published destination inodes stay pinned during rollback with zero leaked dup fds,
            # and successful local fallback cleanup invalidates created_id_out before outer rollback runs.
            t34a_dest = tmp_path / "t34a-pinned"
            t34a_dest.mkdir()
            rb_t34_script = tmp_path / "run_t34.py"
            rb_t34_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_unlink_owned = engine._unlink_if_owned_fd\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_open = os.open\n"
                "orig_write = os.write\n"
                "orig_fstat = os.fstat\n"
                "orig_lstat = os.lstat\n"
                "comp_fds = set()\n"
                "dupped_fds = set()\n"
                "pinned_during_rollback = []\n"
                "comp_fid = None\n"
                "local_write_failed = False\n"
                "local_cleanup_done = False\n"
                "spoofed_outer = False\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if path == 'pyproject.toml.tmpl' and (flags & os.O_CREAT):\n"
                "        comp_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    dupped_fds.add(d)\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    dupped_fds.discard(fd)\n"
                "    return orig_close(fd)\n"
                "def hook_fstat(fd):\n"
                "    global comp_fid\n"
                "    st = orig_fstat(fd)\n"
                "    if fd in comp_fds:\n"
                "        comp_fid = (st.st_dev, st.st_ino)\n"
                "    return st\n"
                "pub_calls = 0\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if mode == 'pin' and pub_calls == 3:\n"
                "        raise OSError(errno.EIO, 'fail 3rd after comp1 pinned')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_write(fd, data):\n"
                "    global local_write_failed\n"
                "    if mode == 'invalidate' and fd in comp_fds:\n"
                "        local_write_failed = True\n"
                "        raise OSError(errno.EIO, 'fail local fallback write')\n"
                "    return orig_write(fd, data)\n"
                "def hook_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs):\n"
                "    global local_cleanup_done\n"
                "    res = orig_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs)\n"
                "    if mode == 'invalidate' and local_write_failed and not local_cleanup_done and leaf_name == 'pyproject.toml.tmpl':\n"
                "        local_cleanup_done = True\n"
                "        tf = dest_dir / 'outer_foreign.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-OUTER-RECYCLED')\n"
                "        os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "    return res\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    global spoofed_outer\n"
                "    if mode == 'pin' and pub_calls == 3 and path == 'pyproject.toml.tmpl':\n"
                "        matched = False\n"
                "        for d in list(dupped_fds):\n"
                "            try:\n"
                "                dst = orig_fstat(d)\n"
                "                if (dst.st_dev, dst.st_ino) == comp_fid:\n"
                "                    matched = True\n"
                "                    break\n"
                "            except OSError:\n"
                "                pass\n"
                "        pinned_during_rollback.append(comp_fid is not None and matched)\n"
                "    st = orig_lstat(path, *args, **kwargs)\n"
                "    if mode == 'invalidate' and local_cleanup_done and not spoofed_outer and path == 'pyproject.toml.tmpl' and comp_fid is not None:\n"
                "        spoofed_outer = True\n"
                "        vals = list(st)\n"
                "        vals[1] = comp_fid[1]\n"
                "        vals[2] = comp_fid[0]\n"
                "        return os.stat_result(vals)\n"
                "    return st\n"
                "os.link = no_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.fstat = hook_fstat\n"
                "os.write = hook_write\n"
                "os.lstat = hook_lstat\n"
                "engine._unlink_if_owned_fd = hook_unlink_owned\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if dupped_fds:\n"
                "        print(f'LEAKED_DUP_FD:{sorted(dupped_fds)}')\n"
                "    if mode == 'pin' and not all(pinned_during_rollback or [False]):\n"
                "        print(f'NOT_PINNED:{pinned_during_rollback}')\n",
                encoding="utf-8",
            )
            r_t34a = subprocess.run(
                [sys.executable, str(rb_t34_script), "pin", str(t34a_dest), "asset", "py-packaging/scaffold.py", str(t34a_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t34a.returncode, 0)
            self.assertEqual(r_t34a.stdout, "", r_t34a.stdout)
            self.assertEqual(list(t34a_dest.iterdir()), [])

            t34b_dest = tmp_path / "t34b-invalidate"
            t34b_dest.mkdir()
            r_t34b = subprocess.run(
                [sys.executable, str(rb_t34_script), "invalidate", str(t34b_dest), "asset", "py-packaging/scaffold.py", str(t34b_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t34b.returncode, 0)
            self.assertEqual(r_t34b.stdout, "")
            self.assertEqual([p.name for p in t34b_dest.iterdir()], ["pyproject.toml.tmpl"])
            self.assertEqual((t34b_dest / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-OUTER-RECYCLED")

            # T35a + T35b: Forced rollback refuses to overwrite pre-publish and post-publish foreign replacements, preserving backups cleanly.
            rb_t35_script = tmp_path / "run_t35.py"
            rb_t35_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "calls = 0\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    if mode == 'pre' and calls == 2:\n"
                "        tf = dest_dir / 'foreign_pre.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-PRE-PUB')\n"
                "        os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "        raise OSError(errno.EIO, 'fail comp1 publish after foreign replace')\n"
                "    if mode == 'post' and calls == 3:\n"
                "        tf = dest_dir / 'foreign_post.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-POST-PUB')\n"
                "        os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "        raise OSError(errno.EIO, 'fail 3rd asset after foreign post-replace')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            for t35_mode, exp_bytes in (("pre", b"FOREIGN-PRE-PUB"), ("post", b"FOREIGN-POST-PUB")):
                t35_dest = tmp_path / f"t35-{t35_mode}"
                t35_dest.mkdir()
                (t35_dest / "scaffold.py").write_bytes(b"T35-ORIG-0")
                os.chmod(t35_dest / "scaffold.py", 0o640)
                (t35_dest / "pyproject.toml.tmpl").write_bytes(b"T35-ORIG-1")
                os.chmod(t35_dest / "pyproject.toml.tmpl", 0o600)
                (t35_dest / "extra.cfg").write_bytes(b"T35-ORIG-2")
                os.chmod(t35_dest / "extra.cfg", 0o644)
                r_t35 = subprocess.run(
                    [sys.executable, str(rb_t35_script), t35_mode, str(t35_dest), "asset", "py-packaging/scaffold.py", str(t35_dest), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t35.returncode, 0, t35_mode)
                self.assertEqual((t35_dest / "scaffold.py").read_bytes(), b"T35-ORIG-0", t35_mode)
                self.assertEqual(stat.S_IMODE((t35_dest / "scaffold.py").stat().st_mode), 0o640, t35_mode)
                self.assertEqual((t35_dest / "pyproject.toml.tmpl").read_bytes(), exp_bytes, t35_mode)
                self.assertEqual((t35_dest / "extra.cfg").read_bytes(), b"T35-ORIG-2", t35_mode)
                baks_35 = [p for p in t35_dest.iterdir() if p.name.startswith(".sp-bak-")]
                self.assertEqual(len(baks_35), 1, (t35_mode, list(t35_dest.iterdir())))
                self.assertEqual(baks_35[0].read_bytes(), b"T35-ORIG-1", t35_mode)
                self.assertEqual(stat.S_IMODE(baks_35[0].stat().st_mode), 0o600, t35_mode)
                self.assertIn(str(baks_35[0]), r_t35.stderr, t35_mode)

            # T36: Claim inspection EIO after rename preserves the claim and warns with its exact path.
            t36_dest = tmp_path / "t36-claim-stat-eio"
            t36_dest.mkdir()
            rb_t36_script = tmp_path / "run_t36.py"
            rb_t36_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_lstat = os.lstat\n"
                "orig_rename = os.rename\n"
                "calls = 0\n"
                "interrupted = False\n"
                "raced = False\n"
                "active_claim = None\n"
                "def int_pub(*args, **kwargs):\n"
                "    global calls, interrupted\n"
                "    calls += 1\n"
                "    res = orig_pub(*args, **kwargs)\n"
                "    if calls == 2:\n"
                "        interrupted = True\n"
                "        raise KeyboardInterrupt('simulated SIGINT')\n"
                "    return res\n"
                "def hook_rename(src, dst, *args, **kwargs):\n"
                "    global active_claim\n"
                "    res = orig_rename(src, dst, *args, **kwargs)\n"
                "    if interrupted and src == 'pyproject.toml.tmpl' and str(dst).startswith('.sp-rm-'):\n"
                "        active_claim = str(dst)\n"
                "    return res\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    global raced\n"
                "    if active_claim and str(path) == active_claim:\n"
                "        raise OSError(errno.EIO, 'claim stat')\n"
                "    st = orig_lstat(path, *args, **kwargs)\n"
                "    if interrupted and not raced and path == 'pyproject.toml.tmpl':\n"
                "        raced = True\n"
                "        tf = dest_dir / 'foreign_36.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-CLAIM-STAT')\n"
                "        os.replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "    return st\n"
                "engine._publish_staged_asset_fd = int_pub\n"
                "os.rename = hook_rename\n"
                "os.lstat = hook_lstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t36 = subprocess.run(
                [sys.executable, str(rb_t36_script), str(t36_dest), "asset", "py-packaging/scaffold.py", str(t36_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t36.returncode, 0)
            self.assertFalse((t36_dest / "scaffold.py").exists())
            claims_36 = [p for p in t36_dest.iterdir() if p.name.startswith(".sp-rm-")]
            self.assertEqual(len(claims_36), 1, list(t36_dest.iterdir()))
            self.assertEqual(claims_36[0].read_bytes(), b"FOREIGN-CLAIM-STAT")
            self.assertIn(str(claims_36[0]), r_t36.stderr)

            # T37a: 0o200 (write-only) staged asset keeps staging fd pinned cleanly and rolls back with 0 leaked fds.
            t37_db = tmp_path / "t37-upstream.db"
            t37_db.write_bytes(Path(t22_env["OPINIONATED_UPSTREAM_DB"]).read_bytes())
            t37_conn = sqlite3.connect(t37_db)
            t37_conn.execute("UPDATE assets SET mode = ? WHERE name = ?", (0o200, "py-packaging/scaffold.py"))
            t37_conn.commit()
            t37_conn.close()
            t37_env = {**t22_env, "OPINIONATED_UPSTREAM_DB": str(t37_db), "PYTHONPATH": str(REPO_ROOT)}
            t37a_dest = tmp_path / "t37a-0200"
            t37a_dest.mkdir()
            rb_t37a_script = tmp_path / "run_t37a.py"
            rb_t37a_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_fstat = os.fstat\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_unlink_owned = engine._unlink_if_owned_fd\n"
                "tracked_fds = {}\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if kwargs.get('dir_fd') is not None or str(path) == str(dest_dir) or '.sp.' in str(path):\n"
                "        tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "calls = 0\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    if calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail companion after 0200 stage')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs):\n"
                "    if leaf_name == 'scaffold.py':\n"
                "        if not expected_ids:\n"
                "            print('UNPINNED_0200')\n"
                "        else:\n"
                "            live_match = False\n"
                "            for fd in list(tracked_fds):\n"
                "                try:\n"
                "                    st = orig_fstat(fd)\n"
                "                    if (st.st_dev, st.st_ino) in expected_ids:\n"
                "                        live_match = True\n"
                "                        break\n"
                "                except OSError:\n"
                "                    pass\n"
                "            if not live_match:\n"
                "                print('NO_LIVE_PIN_FD_FOR_0200')\n"
                "    return orig_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "engine._unlink_if_owned_fd = hook_unlink_owned\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t37a = subprocess.run(
                [sys.executable, str(rb_t37a_script), str(t37a_dest), "asset", "py-packaging/scaffold.py", str(t37a_dest)],
                capture_output=True, text=True, env=t37_env, check=False,
            )
            self.assertNotEqual(r_t37a.returncode, 0)
            self.assertEqual(r_t37a.stdout, "", r_t37a.stdout)
            self.assertEqual(list(t37a_dest.iterdir()), [])

            # T37b: ENOTSUP + EMFILE os.dup failure keeps fallback fd open during local cleanup and pinned when transferred.
            rb_t37b_script = tmp_path / "run_t37b.py"
            rb_t37b_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_open = os.open\n"
                "orig_close = os.close\n"
                "orig_write = os.write\n"
                "orig_fstat = os.fstat\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_unlink_owned = engine._unlink_if_owned_fd\n"
                "tracked_fds = {}\n"
                "comp_fallback_fds = set()\n"
                "cleanup_saw_pinned = False\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def emfile_dup(fd):\n"
                "    raise OSError(errno.EMFILE, 'too many open files')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if kwargs.get('dir_fd') is not None or str(path) == str(dest_dir) or '.sp.' in str(path):\n"
                "        tracked_fds[fd] = str(path)\n"
                "    if path == 'pyproject.toml.tmpl' and (flags & os.O_CREAT):\n"
                "        comp_fallback_fds.add(fd)\n"
                "    return fd\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    comp_fallback_fds.discard(fd)\n"
                "    return orig_close(fd)\n"
                "def hook_write(fd, data):\n"
                "    if mode == 'fail_write' and fd in comp_fallback_fds:\n"
                "        raise OSError(errno.EIO, 'fail fallback write under EMFILE')\n"
                "    return orig_write(fd, data)\n"
                "calls = 0\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global calls\n"
                "    calls += 1\n"
                "    if mode == 'fail_later' and calls == 3:\n"
                "        raise OSError(errno.EIO, 'fail 3rd after EMFILE fallback')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs):\n"
                "    global cleanup_saw_pinned\n"
                "    if leaf_name == 'pyproject.toml.tmpl':\n"
                "        if not cleanup_saw_pinned:\n"
                "            if not expected_ids:\n"
                "                print('MISSING_EXPECTED_IDS')\n"
                "            else:\n"
                "                open_match = False\n"
                "                for fd in list(comp_fallback_fds):\n"
                "                    try:\n"
                "                        st = orig_fstat(fd)\n"
                "                        if (st.st_dev, st.st_ino) in expected_ids:\n"
                "                            open_match = True\n"
                "                            break\n"
                "                    except OSError:\n"
                "                        pass\n"
                "                if not open_match:\n"
                "                    print('FALLBACK_FD_NOT_PINNING')\n"
                "                else:\n"
                "                    cleanup_saw_pinned = True\n"
                "        elif expected_ids:\n"
                "            print(f'UNEXPECTED_NONEMPTY_IDS:{expected_ids}')\n"
                "    return orig_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs)\n"
                "os.link = no_link\n"
                "os.dup = emfile_dup\n"
                "os.open = hook_open\n"
                "os.close = hook_close\n"
                "os.write = hook_write\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "engine._unlink_if_owned_fd = hook_unlink_owned\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if not cleanup_saw_pinned:\n"
                "        print('NO_PINNED_CLEANUP_VERIFIED')\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            for t37b_mode in ("fail_write", "fail_later"):
                t37b_dest = tmp_path / f"t37b-{t37b_mode}"
                t37b_dest.mkdir()
                r_t37b = subprocess.run(
                    [sys.executable, str(rb_t37b_script), t37b_mode, str(t37b_dest), "asset", "py-packaging/scaffold.py", str(t37b_dest)],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t37b.returncode, 0)
                self.assertEqual(r_t37b.stdout, "", r_t37b.stdout)
                self.assertEqual(list(t37b_dest.iterdir()), [])

            # T38: _backup_existing_fd failure in os.lstat after os.link retains .sp-bak-* backup and reports path in stderr.
            t38_dest = tmp_path / "t38-bak-stat"
            t38_dest.mkdir()
            (t38_dest / "scaffold.py").write_bytes(b"T38-ORIG-0")
            (t38_dest / "pyproject.toml.tmpl").write_bytes(b"T38-ORIG-1")
            rb_t38_script = tmp_path / "run_t38.py"
            rb_t38_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_lstat = os.lstat\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    if str(path).startswith('.sp-bak-'):\n"
                "        raise OSError(errno.EIO, 'bak lstat failed')\n"
                "    return orig_lstat(path, *args, **kwargs)\n"
                "os.lstat = hook_lstat\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "engine.main()\n",
                encoding="utf-8",
            )
            r_t38 = subprocess.run(
                [sys.executable, str(rb_t38_script), "asset", "py-packaging/scaffold.py", str(t38_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t38.returncode, 0)
            self.assertEqual((t38_dest / "scaffold.py").read_bytes(), b"T38-ORIG-0")
            self.assertEqual((t38_dest / "pyproject.toml.tmpl").read_bytes(), b"T38-ORIG-1")
            bak_38 = [p for p in t38_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_38), 1, list(t38_dest.iterdir()))
            self.assertIn(str(bak_38[0]), r_t38.stderr)

            # T39: KeyboardInterrupt inside post-commit backup cleanup loop still closes all pinned/staging fds.
            t39_dest = tmp_path / "t39-post-cleanup-int"
            t39_dest.mkdir()
            (t39_dest / "scaffold.py").write_bytes(b"T39-ORIG-0")
            (t39_dest / "pyproject.toml.tmpl").write_bytes(b"T39-ORIG-1")
            (t39_dest / "extra.cfg").write_bytes(b"T39-ORIG-2")
            rb_t39_script = tmp_path / "run_t39.py"
            rb_t39_script.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_rename = os.rename\n"
                "tracked_fds = {}\n"
                "fired = False\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    if kwargs.get('dir_fd') is not None or str(path) == str(dest_dir) or '.sp.' in str(path):\n"
                "        tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_rename(src, dst, *args, **kwargs):\n"
                "    global fired\n"
                "    if not fired and str(src).startswith('.sp-bak-'):\n"
                "        fired = True\n"
                "        raise KeyboardInterrupt('simulated SIGINT during post-commit backup cleanup')\n"
                "    return orig_rename(src, dst, *args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.rename = hook_rename\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t39 = subprocess.run(
                [sys.executable, str(rb_t39_script), str(t39_dest), "asset", "py-packaging/scaffold.py", str(t39_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t39.returncode, 0)
            self.assertEqual(r_t39.stdout, "", r_t39.stdout)
            self.assertNotEqual((t39_dest / "scaffold.py").read_bytes(), b"T39-ORIG-0")
            self.assertNotEqual((t39_dest / "pyproject.toml.tmpl").read_bytes(), b"T39-ORIG-1")
            self.assertNotEqual((t39_dest / "extra.cfg").read_bytes(), b"T39-ORIG-2")
            bak_t39 = [p for p in t39_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_t39), 3)
            self.assertEqual(
                sorted(p.read_bytes() for p in bak_t39),
                [b"T39-ORIG-0", b"T39-ORIG-1", b"T39-ORIG-2"],
            )

            # T40 (F76): Staging identity mismatch before publication aborts cleanly without deleting foreign swap.
            rb_t40_script = tmp_path / "run_t40.py"
            rb_t40_script.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_lstat = os.lstat\n"
                "tracked_fds = {}\n"
                "staged_tmps = []\n"
                "swapped = False\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp.') and str(path) not in staged_tmps:\n"
                "        staged_tmps.append(str(path))\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    global swapped\n"
                "    if len(staged_tmps) >= 2 and str(path) == staged_tmps[1] and not swapped:\n"
                "        swapped = True\n"
                "        tf = dest_dir / 'foreign_staged.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-STAGED-SWAP')\n"
                "        os.replace(tf, dest_dir / staged_tmps[1])\n"
                "    return orig_lstat(path, *args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.lstat = hook_lstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            t40_noforce = tmp_path / "t40-noforce"
            t40_noforce.mkdir()
            r_t40_nf = subprocess.run(
                [sys.executable, str(rb_t40_script), str(t40_noforce), "asset", "py-packaging/scaffold.py", str(t40_noforce)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t40_nf.returncode, 0)
            self.assertEqual(r_t40_nf.stdout, "", r_t40_nf.stdout)
            self.assertIn("staged asset changed before publication", r_t40_nf.stderr)
            self.assertFalse((t40_noforce / "scaffold.py").exists())
            swapped_nf = [p for p in t40_noforce.iterdir() if p.name.startswith(".sp.")]
            self.assertEqual(len(swapped_nf), 1, list(t40_noforce.iterdir()))
            self.assertEqual(swapped_nf[0].read_bytes(), b"FOREIGN-STAGED-SWAP")

            t40_force = tmp_path / "t40-force"
            t40_force.mkdir()
            (t40_force / "scaffold.py").write_bytes(b"T40-ORIG-0")
            (t40_force / "pyproject.toml.tmpl").write_bytes(b"T40-ORIG-1")
            (t40_force / "extra.cfg").write_bytes(b"T40-ORIG-2")
            r_t40_f = subprocess.run(
                [sys.executable, str(rb_t40_script), str(t40_force), "asset", "py-packaging/scaffold.py", str(t40_force), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t40_f.returncode, 0)
            self.assertEqual(r_t40_f.stdout, "", r_t40_f.stdout)
            self.assertIn("staged asset changed before publication", r_t40_f.stderr)
            self.assertEqual((t40_force / "scaffold.py").read_bytes(), b"T40-ORIG-0")
            self.assertEqual((t40_force / "pyproject.toml.tmpl").read_bytes(), b"T40-ORIG-1")
            self.assertEqual((t40_force / "extra.cfg").read_bytes(), b"T40-ORIG-2")
            swapped_f = [p for p in t40_force.iterdir() if p.name.startswith(".sp.")]
            self.assertEqual(len(swapped_f), 1, list(t40_force.iterdir()))
            self.assertEqual(swapped_f[0].read_bytes(), b"FOREIGN-STAGED-SWAP")

            # T41 (F77): Synchronous staging write-fd close EIO fails extraction cleanly without touching originals.
            t41_dest = tmp_path / "t41-stage-close-eio"
            t41_dest.mkdir()
            (t41_dest / "scaffold.py").write_bytes(b"T41-ORIG-0")
            (t41_dest / "pyproject.toml.tmpl").write_bytes(b"T41-ORIG-1")
            (t41_dest / "extra.cfg").write_bytes(b"T41-ORIG-2")
            rb_t41_script = tmp_path / "run_t41.py"
            rb_t41_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "tracked_fds = {}\n"
                "stage_write_fds = set()\n"
                "injected = False\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp.'):\n"
                "        stage_write_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    global injected\n"
                "    tracked_fds.pop(fd, None)\n"
                "    if fd in stage_write_fds:\n"
                "        stage_write_fds.discard(fd)\n"
                "        orig_close(fd)\n"
                "        if not injected:\n"
                "            injected = True\n"
                "            raise OSError(errno.EIO, 'staging close EIO')\n"
                "        return None\n"
                "    return orig_close(fd)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t41 = subprocess.run(
                [sys.executable, str(rb_t41_script), "asset", "py-packaging/scaffold.py", str(t41_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t41.returncode, 0)
            self.assertEqual(r_t41.stdout, "", r_t41.stdout)
            self.assertIn("staging close EIO", r_t41.stderr)
            self.assertEqual((t41_dest / "scaffold.py").read_bytes(), b"T41-ORIG-0")
            self.assertEqual((t41_dest / "pyproject.toml.tmpl").read_bytes(), b"T41-ORIG-1")
            self.assertEqual((t41_dest / "extra.cfg").read_bytes(), b"T41-ORIG-2")
            self.assertEqual(sorted(p.name for p in t41_dest.iterdir()), ["extra.cfg", "pyproject.toml.tmpl", "scaffold.py"])

            # T42 (F78): Copy-backup destination close EIO unlinks incomplete backup cleanly or warns with exact path on EPERM.
            rb_t42_script = tmp_path / "run_t42.py"
            rb_t42_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_rename = os.rename\n"
                "tracked_fds = {}\n"
                "bak_write_fds = set()\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp-bak-'):\n"
                "        bak_write_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    if fd in bak_write_fds:\n"
                "        bak_write_fds.discard(fd)\n"
                "        orig_close(fd)\n"
                "        raise OSError(errno.EIO, 'copy-backup close EIO')\n"
                "    return orig_close(fd)\n"
                "def hook_rename(src, dst, *args, **kwargs):\n"
                "    if mode == 'unlink_eperm' and str(src).startswith('.sp-bak-'):\n"
                "        raise OSError(errno.EPERM, 'cannot rename incomplete backup')\n"
                "    return orig_rename(src, dst, *args, **kwargs)\n"
                "os.link = no_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.rename = hook_rename\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            for t42_mode in ("unlink_ok", "unlink_eperm"):
                t42_dest = tmp_path / f"t42-{t42_mode}"
                t42_dest.mkdir()
                (t42_dest / "scaffold.py").write_bytes(b"T42-ORIG-0")
                (t42_dest / "pyproject.toml.tmpl").write_bytes(b"T42-ORIG-1")
                (t42_dest / "extra.cfg").write_bytes(b"T42-ORIG-2")
                r_t42 = subprocess.run(
                    [sys.executable, str(rb_t42_script), t42_mode, "asset", "py-packaging/scaffold.py", str(t42_dest), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t42.returncode, 0)
                self.assertEqual(r_t42.stdout, "", r_t42.stdout)
                self.assertIn("copy-backup close EIO", r_t42.stderr)
                self.assertEqual((t42_dest / "scaffold.py").read_bytes(), b"T42-ORIG-0")
                self.assertEqual((t42_dest / "pyproject.toml.tmpl").read_bytes(), b"T42-ORIG-1")
                self.assertEqual((t42_dest / "extra.cfg").read_bytes(), b"T42-ORIG-2")
                bak_42 = [p for p in t42_dest.iterdir() if p.name.startswith(".sp-bak-")]
                if t42_mode == "unlink_ok":
                    self.assertEqual(bak_42, [])
                    self.assertEqual(sorted(p.name for p in t42_dest.iterdir()), ["extra.cfg", "pyproject.toml.tmpl", "scaffold.py"])
                else:
                    self.assertEqual(len(bak_42), 1, list(t42_dest.iterdir()))
                    self.assertIn(str(bak_42[0]), r_t42.stderr)

            # T43 (F76): Pin acquisition (EMFILE) and read-pin inspection (EIO) failures abort cleanly before publication.
            rb_t43a_script = tmp_path / "run_t43a.py"
            rb_t43a_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "tracked_fds = {}\n"
                "ro_pins = 0\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    global ro_pins\n"
                "    if not (flags & os.O_CREAT) and str(path).startswith('.sp.'):\n"
                "        ro_pins += 1\n"
                "        if ro_pins == 2:\n"
                "            raise OSError(errno.EMFILE, 'emfile pinning staged')\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            t43a_nf = tmp_path / "t43a-noforce"
            t43a_nf.mkdir()
            r_t43a_nf = subprocess.run(
                [sys.executable, str(rb_t43a_script), "asset", "py-packaging/scaffold.py", str(t43a_nf)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t43a_nf.returncode, 0)
            self.assertEqual(r_t43a_nf.stdout, "", r_t43a_nf.stdout)
            self.assertIn("emfile pinning staged", r_t43a_nf.stderr)
            self.assertEqual(list(t43a_nf.iterdir()), [])

            t43a_f = tmp_path / "t43a-force"
            t43a_f.mkdir()
            (t43a_f / "scaffold.py").write_bytes(b"T43A-ORIG-0")
            (t43a_f / "pyproject.toml.tmpl").write_bytes(b"T43A-ORIG-1")
            (t43a_f / "extra.cfg").write_bytes(b"T43A-ORIG-2")
            r_t43a_f = subprocess.run(
                [sys.executable, str(rb_t43a_script), "asset", "py-packaging/scaffold.py", str(t43a_f), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t43a_f.returncode, 0)
            self.assertEqual(r_t43a_f.stdout, "", r_t43a_f.stdout)
            self.assertIn("emfile pinning staged", r_t43a_f.stderr)
            self.assertEqual((t43a_f / "scaffold.py").read_bytes(), b"T43A-ORIG-0")
            self.assertEqual((t43a_f / "pyproject.toml.tmpl").read_bytes(), b"T43A-ORIG-1")
            self.assertEqual((t43a_f / "extra.cfg").read_bytes(), b"T43A-ORIG-2")
            self.assertEqual(sorted(p.name for p in t43a_f.iterdir()), ["extra.cfg", "pyproject.toml.tmpl", "scaffold.py"])

            t43b_dest = tmp_path / "t43b-fstat-eio"
            t43b_dest.mkdir()
            rb_t43b_script = tmp_path / "run_t43b.py"
            rb_t43b_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_fstat = os.fstat\n"
                "orig_replace = os.replace\n"
                "tracked_fds = {}\n"
                "ro_pins = 0\n"
                "target_ro_fds = {}\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    global ro_pins\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if not (flags & os.O_CREAT) and str(path).startswith('.sp.'):\n"
                "        ro_pins += 1\n"
                "        if ro_pins == 2:\n"
                "            target_ro_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_fstat(fd):\n"
                "    if fd in target_ro_fds:\n"
                "        tmp_path = target_ro_fds.pop(fd)\n"
                "        tf = dest_dir / 'fstat_swap.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-FSTAT-SWAP')\n"
                "        orig_replace(tf, dest_dir / tmp_path)\n"
                "        raise OSError(errno.EIO, 'eio inspecting pin fd')\n"
                "    return orig_fstat(fd)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.fstat = hook_fstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t43b = subprocess.run(
                [sys.executable, str(rb_t43b_script), str(t43b_dest), "asset", "py-packaging/scaffold.py", str(t43b_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t43b.returncode, 0)
            self.assertEqual(r_t43b.stdout, "", r_t43b.stdout)
            self.assertIn("eio inspecting pin fd", r_t43b.stderr)
            swapped_43b = [p for p in t43b_dest.iterdir() if p.name.startswith(".sp.")]
            self.assertEqual(len(swapped_43b), 1, list(t43b_dest.iterdir()))
            self.assertEqual(swapped_43b[0].read_bytes(), b"FOREIGN-FSTAT-SWAP")
            self.assertEqual(len(list(t43b_dest.iterdir())), 1, list(t43b_dest.iterdir()))

            # T44 (F79): Publication binds to verified staging ownership and cleanup never deletes swapped foreign tmp entries.
            rb_t44_script = tmp_path / "run_t44.py"
            rb_t44_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "tracked_fds = {}\n"
                "staged_tmps = []\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp.') and str(path) not in staged_tmps:\n"
                "        staged_tmps.append(str(path))\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def swap_file(target_name, data):\n"
                "    tf = dest_dir / 'foreign_t44.tmp'\n"
                "    tf.write_bytes(data)\n"
                "    orig_replace(tf, dest_dir / target_name)\n"
                "def hook_replace(src, dst, *args, **kwargs):\n"
                "    if mode == 'force_replace' and str(dst) == 'pyproject.toml.tmpl':\n"
                "        swap_file(str(src), b'FOREIGN-PUB-REPLACE')\n"
                "    return orig_replace(src, dst, *args, **kwargs)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    if mode == 'fallback_link':\n"
                "        if str(src).startswith('/proc/self/fd/'):\n"
                "            raise FileNotFoundError(errno.ENOENT, 'no procfs link')\n"
                "        if str(dst) == 'pyproject.toml.tmpl':\n"
                "            swap_file(str(src), b'FOREIGN-PUB-LINK')\n"
                "    elif mode == 'procfd_bind' and str(src).startswith('/proc/self/fd/') and str(dst) == 'pyproject.toml.tmpl':\n"
                "        swap_file(staged_tmps[1], b'FOREIGN-PROCFD-SWAP')\n"
                "    res = orig_link(src, dst, *args, **kwargs)\n"
                "    if mode == 'post_link' and str(dst) == 'pyproject.toml.tmpl':\n"
                "        swap_file(staged_tmps[1], b'FOREIGN-POST-LINK')\n"
                "    return res\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.replace = hook_replace\n"
                "os.link = hook_link\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )

            t44a_dest = tmp_path / "t44a-force-replace"
            t44a_dest.mkdir()
            (t44a_dest / "scaffold.py").write_bytes(b"T44A-ORIG-0")
            (t44a_dest / "pyproject.toml.tmpl").write_bytes(b"T44A-ORIG-1")
            (t44a_dest / "extra.cfg").write_bytes(b"T44A-ORIG-2")
            r_t44a = subprocess.run(
                [sys.executable, str(rb_t44_script), "force_replace", str(t44a_dest), "asset", "py-packaging/scaffold.py", str(t44a_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t44a.returncode, 0)
            self.assertEqual(r_t44a.stdout, "", r_t44a.stdout)
            self.assertIn("staged asset changed during publication", r_t44a.stderr)
            self.assertEqual((t44a_dest / "scaffold.py").read_bytes(), b"T44A-ORIG-0")
            self.assertEqual((t44a_dest / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-PUB-REPLACE")
            self.assertEqual((t44a_dest / "extra.cfg").read_bytes(), b"T44A-ORIG-2")
            bak_t44a = [p for p in t44a_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_t44a), 1, list(t44a_dest.iterdir()))
            self.assertEqual(bak_t44a[0].read_bytes(), b"T44A-ORIG-1")
            self.assertIn(str(bak_t44a[0]), r_t44a.stderr)

            t44b_dest = tmp_path / "t44b-fallback-link"
            t44b_dest.mkdir()
            r_t44b = subprocess.run(
                [sys.executable, str(rb_t44_script), "fallback_link", str(t44b_dest), "asset", "py-packaging/scaffold.py", str(t44b_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t44b.returncode, 0)
            self.assertEqual(r_t44b.stdout, "", r_t44b.stdout)
            self.assertIn("staged asset changed during publication", r_t44b.stderr)
            self.assertFalse((t44b_dest / "scaffold.py").exists())
            swapped_44b = [p for p in t44b_dest.iterdir() if p.name.startswith(".sp.")]
            self.assertEqual(len(swapped_44b), 1, list(t44b_dest.iterdir()))
            self.assertEqual(swapped_44b[0].read_bytes(), b"FOREIGN-PUB-LINK")

            t44c_dest = tmp_path / "t44-post_link"
            t44c_dest.mkdir()
            r_t44c = subprocess.run(
                [sys.executable, str(rb_t44_script), "post_link", str(t44c_dest), "asset", "py-packaging/scaffold.py", str(t44c_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertEqual(r_t44c.returncode, 0, r_t44c.stderr)
            self.assertNotIn("LEAKED_FDS", r_t44c.stdout)
            self.assertTrue((t44c_dest / "scaffold.py").is_file())
            self.assertTrue((t44c_dest / "pyproject.toml.tmpl").is_file())
            self.assertTrue((t44c_dest / "extra.cfg").is_file())
            self.assertNotEqual((t44c_dest / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-POST-LINK")
            swapped_44c = [p for p in t44c_dest.iterdir() if p.name.startswith(".sp.")]
            self.assertEqual(len(swapped_44c), 1, list(t44c_dest.iterdir()))
            self.assertEqual(swapped_44c[0].read_bytes(), b"FOREIGN-POST-LINK")

            t44d_dest = tmp_path / "t44-procfd_bind"
            t44d_dest.mkdir()
            r_t44d = subprocess.run(
                [sys.executable, str(rb_t44_script), "procfd_bind", str(t44d_dest), "asset", "py-packaging/scaffold.py", str(t44d_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t44d.returncode, 0)
            self.assertEqual(r_t44d.stdout, "", r_t44d.stdout)
            self.assertIn("staged asset changed before publication", r_t44d.stderr)
            self.assertFalse((t44d_dest / "scaffold.py").exists())
            self.assertFalse((t44d_dest / "pyproject.toml.tmpl").exists())
            self.assertFalse((t44d_dest / "extra.cfg").exists())
            swapped_44d = [p for p in t44d_dest.iterdir() if p.name.startswith(".sp.")]
            self.assertEqual(len(swapped_44d), 1, list(t44d_dest.iterdir()))
            self.assertEqual(swapped_44d[0].read_bytes(), b"FOREIGN-PROCFD-SWAP")

            # T45 (F80): Copy-backup swap during failed destination close preserves foreign swap and warns with path.
            t45_dest = tmp_path / "t45-copy-bak-swap"
            t45_dest.mkdir()
            (t45_dest / "scaffold.py").write_bytes(b"T45-ORIG-0")
            (t45_dest / "pyproject.toml.tmpl").write_bytes(b"T45-ORIG-1")
            (t45_dest / "extra.cfg").write_bytes(b"T45-ORIG-2")
            rb_t45_script = tmp_path / "run_t45.py"
            rb_t45_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_replace = os.replace\n"
                "tracked_fds = {}\n"
                "bak_write_fds = {}\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp-bak-'):\n"
                "        bak_write_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    if fd in bak_write_fds:\n"
                "        bak_name = bak_write_fds.pop(fd)\n"
                "        orig_close(fd)\n"
                "        tf = dest_dir / 'foreign_bak.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-BAK-SWAP')\n"
                "        orig_replace(tf, dest_dir / bak_name)\n"
                "        raise OSError(errno.EIO, 'copy-backup close EIO with swap')\n"
                "    return orig_close(fd)\n"
                "os.link = no_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t45 = subprocess.run(
                [sys.executable, str(rb_t45_script), str(t45_dest), "asset", "py-packaging/scaffold.py", str(t45_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t45.returncode, 0)
            self.assertEqual(r_t45.stdout, "", r_t45.stdout)
            self.assertIn("copy-backup close EIO with swap", r_t45.stderr)
            self.assertIn("preserving unverified backup entry", r_t45.stderr)
            self.assertEqual((t45_dest / "scaffold.py").read_bytes(), b"T45-ORIG-0")
            self.assertEqual((t45_dest / "pyproject.toml.tmpl").read_bytes(), b"T45-ORIG-1")
            self.assertEqual((t45_dest / "extra.cfg").read_bytes(), b"T45-ORIG-2")
            bak_t45 = [p for p in t45_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_t45), 1, list(t45_dest.iterdir()))
            self.assertEqual(bak_t45[0].read_bytes(), b"FOREIGN-BAK-SWAP")
            self.assertIn(str(bak_t45[0]), r_t45.stderr)

            # T46 (F81): Backup replacement during successful close, before commit cleanup, and before forced rollback.
            rb_t46_script = tmp_path / "run_t46.py"
            rb_t46_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "orig_bak = engine._backup_existing_fd\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "tracked_fds = {}\n"
                "bak_write_fds = {}\n"
                "swapped_post = False\n"
                "rb_bak_name = None\n"
                "pub_calls = 0\n"
                "def swap_file(target_name, data):\n"
                "    tf = dest_dir / 'foreign_t46.tmp'\n"
                "    tf.write_bytes(data)\n"
                "    orig_replace(tf, dest_dir / target_name)\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp-bak-'):\n"
                "        bak_write_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    if mode == 'close_swap' and fd in bak_write_fds:\n"
                "        bak_name = bak_write_fds.pop(fd)\n"
                "        res = orig_close(fd)\n"
                "        swap_file(bak_name, b'FOREIGN-BAK-CLOSE-OK')\n"
                "        return res\n"
                "    return orig_close(fd)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    if mode in ('close_swap', 'post_commit_swap'):\n"
                "        raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "def hook_bak(*args, **kwargs):\n"
                "    global swapped_post, rb_bak_name\n"
                "    res = orig_bak(*args, **kwargs)\n"
                "    if mode == 'post_commit_swap' and not swapped_post and res[0] is not None:\n"
                "        swapped_post = True\n"
                "        swap_file(res[0], b'FOREIGN-BAK-POST-COMMIT')\n"
                "    elif mode == 'hardlink_rb_swap' and rb_bak_name is None and res[0] is not None:\n"
                "        rb_bak_name = res[0]\n"
                "    return res\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if mode == 'hardlink_rb_swap' and pub_calls == 2:\n"
                "        swap_file(rb_bak_name, b'FOREIGN-BACKUP')\n"
                "        raise OSError(errno.EIO, 'fail comp1 after bak swap')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.link = hook_link\n"
                "engine._backup_existing_fd = hook_bak\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )

            t46a_dest = tmp_path / "t46a-close-swap"
            t46a_dest.mkdir()
            (t46a_dest / "scaffold.py").write_bytes(b"T46A-ORIG-0")
            (t46a_dest / "pyproject.toml.tmpl").write_bytes(b"T46A-ORIG-1")
            (t46a_dest / "extra.cfg").write_bytes(b"T46A-ORIG-2")
            r_t46a = subprocess.run(
                [sys.executable, str(rb_t46_script), "close_swap", str(t46a_dest), "asset", "py-packaging/scaffold.py", str(t46a_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t46a.returncode, 0)
            self.assertEqual(r_t46a.stdout, "", r_t46a.stdout)
            self.assertIn("backup file changed during copy", r_t46a.stderr)
            self.assertEqual((t46a_dest / "scaffold.py").read_bytes(), b"T46A-ORIG-0")
            self.assertEqual((t46a_dest / "pyproject.toml.tmpl").read_bytes(), b"T46A-ORIG-1")
            self.assertEqual((t46a_dest / "extra.cfg").read_bytes(), b"T46A-ORIG-2")
            bak_46a = [p for p in t46a_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_46a), 1, list(t46a_dest.iterdir()))
            self.assertEqual(bak_46a[0].read_bytes(), b"FOREIGN-BAK-CLOSE-OK")
            self.assertIn(str(bak_46a[0]), r_t46a.stderr)

            t46b_dest = tmp_path / "t46b-post-commit"
            t46b_dest.mkdir()
            (t46b_dest / "scaffold.py").write_bytes(b"T46B-ORIG-0")
            (t46b_dest / "pyproject.toml.tmpl").write_bytes(b"T46B-ORIG-1")
            (t46b_dest / "extra.cfg").write_bytes(b"T46B-ORIG-2")
            r_t46b = subprocess.run(
                [sys.executable, str(rb_t46_script), "post_commit_swap", str(t46b_dest), "asset", "py-packaging/scaffold.py", str(t46b_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertEqual(r_t46b.returncode, 0, r_t46b.stderr)
            self.assertNotIn("LEAKED_FDS", r_t46b.stdout)
            self.assertNotEqual((t46b_dest / "scaffold.py").read_bytes(), b"T46B-ORIG-0")
            self.assertNotEqual((t46b_dest / "pyproject.toml.tmpl").read_bytes(), b"T46B-ORIG-1")
            self.assertNotEqual((t46b_dest / "extra.cfg").read_bytes(), b"T46B-ORIG-2")
            bak_46b = [p for p in t46b_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_46b), 1, list(t46b_dest.iterdir()))
            self.assertEqual(bak_46b[0].read_bytes(), b"FOREIGN-BAK-POST-COMMIT")

            t46c_dest = tmp_path / "t46c-hardlink-rb"
            t46c_dest.mkdir()
            (t46c_dest / "scaffold.py").write_bytes(b"T46C-ORIG-0")
            (t46c_dest / "pyproject.toml.tmpl").write_bytes(b"T46C-ORIG-1")
            (t46c_dest / "extra.cfg").write_bytes(b"T46C-ORIG-2")
            r_t46c = subprocess.run(
                [sys.executable, str(rb_t46_script), "hardlink_rb_swap", str(t46c_dest), "asset", "py-packaging/scaffold.py", str(t46c_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t46c.returncode, 0)
            self.assertEqual(r_t46c.stdout, "", r_t46c.stdout)
            self.assertIn("refusing to restore unverified backup", r_t46c.stderr)
            self.assertNotEqual((t46c_dest / "scaffold.py").read_bytes(), b"FOREIGN-BACKUP")
            self.assertEqual((t46c_dest / "pyproject.toml.tmpl").read_bytes(), b"T46C-ORIG-1")
            self.assertEqual((t46c_dest / "extra.cfg").read_bytes(), b"T46C-ORIG-2")
            bak_46c = [p for p in t46c_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_46c), 1, list(t46c_dest.iterdir()))
            self.assertEqual(bak_46c[0].read_bytes(), b"FOREIGN-BACKUP")
            self.assertIn(str(bak_46c[0]), r_t46c.stderr)

            # T47 (F82): Direct-write fallback destination swap during os.write aborts and rolls back cleanly.
            t47_dest = tmp_path / "t47-direct-write-swap"
            t47_dest.mkdir()
            rb_t47_script = tmp_path / "run_t47.py"
            rb_t47_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_write = os.write\n"
                "orig_replace = os.replace\n"
                "tracked_fds = {}\n"
                "comp_fallback_fds = set()\n"
                "swapped = False\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if path == 'pyproject.toml.tmpl' and (flags & os.O_CREAT):\n"
                "        comp_fallback_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    comp_fallback_fds.discard(fd)\n"
                "    return orig_close(fd)\n"
                "def hook_write(fd, data):\n"
                "    global swapped\n"
                "    if fd in comp_fallback_fds and not swapped:\n"
                "        swapped = True\n"
                "        tf = dest_dir / 'foreign_write.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-DURING-WRITE')\n"
                "        orig_replace(tf, dest_dir / 'pyproject.toml.tmpl')\n"
                "    return orig_write(fd, data)\n"
                "os.link = no_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.write = hook_write\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t47 = subprocess.run(
                [sys.executable, str(rb_t47_script), str(t47_dest), "asset", "py-packaging/scaffold.py", str(t47_dest)],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t47.returncode, 0)
            self.assertEqual(r_t47.stdout, "", r_t47.stdout)
            self.assertIn("destination changed during fallback write", r_t47.stderr)
            self.assertEqual([p.name for p in t47_dest.iterdir()], ["pyproject.toml.tmpl"])
            self.assertEqual((t47_dest / "pyproject.toml.tmpl").read_bytes(), b"FOREIGN-DURING-WRITE")

            # T48 (F83): Failed claim unlink after rename reports actual .sp-rm-* path and does not warn nonexistent .sp-bak-*.
            t48_dest = tmp_path / "t48-claim-unlink-eperm"
            t48_dest.mkdir()
            (t48_dest / "scaffold.py").write_bytes(b"T48-ORIG-0")
            (t48_dest / "pyproject.toml.tmpl").write_bytes(b"T48-ORIG-1")
            (t48_dest / "extra.cfg").write_bytes(b"T48-ORIG-2")
            rb_t48_script = tmp_path / "run_t48.py"
            rb_t48_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_rename = os.rename\n"
                "orig_unlink = os.unlink\n"
                "tracked_fds = {}\n"
                "bak_write_fds = set()\n"
                "bak_claims = set()\n"
                "def no_link(*args, **kwargs):\n"
                "    raise OSError(errno.ENOTSUP, 'no hardlinks')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if (flags & os.O_CREAT) and str(path).startswith('.sp-bak-'):\n"
                "        bak_write_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    if fd in bak_write_fds:\n"
                "        bak_write_fds.discard(fd)\n"
                "        orig_close(fd)\n"
                "        raise OSError(errno.EIO, 'copy-backup close EIO')\n"
                "    return orig_close(fd)\n"
                "def hook_rename(src, dst, *args, **kwargs):\n"
                "    if str(src).startswith('.sp-bak-') and str(dst).startswith('.sp-rm-'):\n"
                "        bak_claims.add(str(dst))\n"
                "    return orig_rename(src, dst, *args, **kwargs)\n"
                "def hook_unlink(path, *args, **kwargs):\n"
                "    if str(path) in bak_claims:\n"
                "        raise OSError(errno.EPERM, 'cannot unlink claim')\n"
                "    return orig_unlink(path, *args, **kwargs)\n"
                "os.link = no_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.rename = hook_rename\n"
                "os.unlink = hook_unlink\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            r_t48 = subprocess.run(
                [sys.executable, str(rb_t48_script), "asset", "py-packaging/scaffold.py", str(t48_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t48.returncode, 0)
            self.assertEqual(r_t48.stdout, "", r_t48.stdout)
            self.assertIn("copy-backup close EIO", r_t48.stderr)
            self.assertIn("failed to remove claimed entry at", r_t48.stderr)
            self.assertNotIn("preserving unverified backup entry at", r_t48.stderr)
            self.assertNotIn("failed to remove incomplete backup", r_t48.stderr)
            self.assertEqual((t48_dest / "scaffold.py").read_bytes(), b"T48-ORIG-0")
            self.assertEqual((t48_dest / "pyproject.toml.tmpl").read_bytes(), b"T48-ORIG-1")
            self.assertEqual((t48_dest / "extra.cfg").read_bytes(), b"T48-ORIG-2")
            self.assertEqual([p for p in t48_dest.iterdir() if p.name.startswith(".sp-bak-")], [])
            claims_48 = [p for p in t48_dest.iterdir() if p.name.startswith(".sp-rm-")]
            self.assertEqual(len(claims_48), 1, list(t48_dest.iterdir()))
            self.assertEqual(claims_48[0].read_bytes(), b"T48-ORIG-0")
            self.assertIn(str(claims_48[0]), r_t48.stderr)

            # T49 (F84): 3-argument staging wrapper warns with retained .sp.*.tmp path on pin EMFILE / inspection EIO.
            rb_t49_script = tmp_path / "run_t49.py"
            rb_t49_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "orig_stage = engine._stage_asset_fd\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_fstat = os.fstat\n"
                "tracked_fds = {}\n"
                "ro_pins = 0\n"
                "target_ro_fds = set()\n"
                "def legacy_stage(row, parent_fd, seq=0):\n"
                "    return orig_stage(row, parent_fd, seq)\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    global ro_pins\n"
                "    if not (flags & os.O_CREAT) and str(path).startswith('.sp.'):\n"
                "        ro_pins += 1\n"
                "        if mode == 'emfile_open' and ro_pins == 2:\n"
                "            raise OSError(errno.EMFILE, 'legacy pin EMFILE')\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if mode == 'eio_fstat' and not (flags & os.O_CREAT) and str(path).startswith('.sp.') and ro_pins == 2:\n"
                "        target_ro_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_fstat(fd):\n"
                "    if fd in target_ro_fds:\n"
                "        target_ro_fds.discard(fd)\n"
                "        raise OSError(errno.EIO, 'legacy pin fstat EIO')\n"
                "    return orig_fstat(fd)\n"
                "engine._stage_asset_fd = legacy_stage\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.fstat = hook_fstat\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            for t49_mode, exp_err in (("emfile_open", "legacy pin EMFILE"), ("eio_fstat", "legacy pin fstat EIO")):
                t49_dest = tmp_path / f"t49-{t49_mode}"
                t49_dest.mkdir()
                r_t49 = subprocess.run(
                    [sys.executable, str(rb_t49_script), t49_mode, "asset", "py-packaging/scaffold.py", str(t49_dest)],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t49.returncode, 0)
                self.assertEqual(r_t49.stdout, "", r_t49.stdout)
                self.assertIn(exp_err, r_t49.stderr)
                self.assertIn("could not verify ownership of staging file", r_t49.stderr)
                left_49 = [p for p in t49_dest.iterdir() if p.name.startswith(".sp.")]
                self.assertEqual(len(left_49), 1, list(t49_dest.iterdir()))
                self.assertIn(str(left_49[0]), r_t49.stderr)

            # T50 (F81): Replace hardlink backup right after os.link and before first os.lstat(bak_name).
            rb_t50_script = tmp_path / "run_t50.py"
            rb_t50_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "tracked_fds = {}\n"
                "swapped_bak = 0\n"
                "pub_calls = 0\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    global swapped_bak\n"
                "    res = orig_link(src, dst, *args, **kwargs)\n"
                "    if str(dst).startswith('.sp-bak-'):\n"
                "        swapped_bak += 1\n"
                "        target_idx = 1 if mode == 'commit' else 2\n"
                "        if swapped_bak == target_idx:\n"
                "            tf = dest_dir / 'foreign_early.tmp'\n"
                "            tf.write_bytes(b'FOREIGN-EARLY')\n"
                "            orig_replace(tf, dest_dir / dst)\n"
                "    return res\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if mode == 'rb' and pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 publish')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.link = hook_link\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            for t50_mode in ("commit", "rb"):
                t50_dest = tmp_path / f"t50-{t50_mode}"
                t50_dest.mkdir()
                (t50_dest / "scaffold.py").write_bytes(b"T50-ORIG-0")
                (t50_dest / "pyproject.toml.tmpl").write_bytes(b"T50-ORIG-1")
                (t50_dest / "extra.cfg").write_bytes(b"T50-ORIG-2")
                r_t50 = subprocess.run(
                    [sys.executable, str(rb_t50_script), t50_mode, str(t50_dest), "asset", "py-packaging/scaffold.py", str(t50_dest), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t50.returncode, 0)
                self.assertEqual(r_t50.stdout, "", r_t50.stdout)
                self.assertIn("backup file changed during backup", r_t50.stderr)
                self.assertEqual((t50_dest / "scaffold.py").read_bytes(), b"T50-ORIG-0")
                self.assertEqual((t50_dest / "pyproject.toml.tmpl").read_bytes(), b"T50-ORIG-1")
                self.assertEqual((t50_dest / "extra.cfg").read_bytes(), b"T50-ORIG-2")
                bak_50 = [p for p in t50_dest.iterdir() if p.name.startswith(".sp-bak-")]
                self.assertEqual(len(bak_50), 1, list(t50_dest.iterdir()))
                self.assertEqual(bak_50[0].read_bytes(), b"FOREIGN-EARLY")
                self.assertIn(str(bak_50[0]), r_t50.stderr)

            # T51 (F85): Replacing backup right before restoration link never publishes foreign bytes to scaffold.py.
            rb_t51_script = tmp_path / "run_t51.py"
            rb_t51_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_replace = os.replace\n"
                "orig_link = os.link\n"
                "orig_bak = engine._backup_existing_fd\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "tracked_fds = {}\n"
                "bak_primary = None\n"
                "pub_calls = 0\n"
                "swapped_late = False\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_bak(*args, **kwargs):\n"
                "    global bak_primary\n"
                "    res = orig_bak(*args, **kwargs)\n"
                "    if bak_primary is None and res[0] is not None:\n"
                "        bak_primary = res[0]\n"
                "    return res\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 to trigger primary restore')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    global swapped_late\n"
                "    if not swapped_late and str(dst) == 'scaffold.py' and str(src).startswith('/proc/self/fd/'):\n"
                "        swapped_late = True\n"
                "        tf = dest_dir / 'foreign_late.tmp'\n"
                "        tf.write_bytes(b'FOREIGN-LATE')\n"
                "        orig_replace(tf, dest_dir / bak_primary)\n"
                "        if mode == 'nosys_procfd':\n"
                "            raise OSError(errno.ENOSYS, 'no procfs link')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.link = hook_link\n"
                "engine._backup_existing_fd = hook_bak\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n",
                encoding="utf-8",
            )
            for t51_mode in ("procfd", "nosys_procfd"):
                t51_dest = tmp_path / f"t51-{t51_mode}"
                t51_dest.mkdir()
                (t51_dest / "scaffold.py").write_bytes(b"T51-ORIG-0")
                (t51_dest / "pyproject.toml.tmpl").write_bytes(b"T51-ORIG-1")
                (t51_dest / "extra.cfg").write_bytes(b"T51-ORIG-2")
                r_t51 = subprocess.run(
                    [sys.executable, str(rb_t51_script), t51_mode, str(t51_dest), "asset", "py-packaging/scaffold.py", str(t51_dest), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t51.returncode, 0)
                self.assertEqual(r_t51.stdout, "", r_t51.stdout)
                self.assertIn("refusing to restore unverified backup", r_t51.stderr)
                self.assertFalse((t51_dest / "scaffold.py").exists())
                self.assertEqual((t51_dest / "pyproject.toml.tmpl").read_bytes(), b"T51-ORIG-1")
                self.assertEqual((t51_dest / "extra.cfg").read_bytes(), b"T51-ORIG-2")
                bak_51 = [p for p in t51_dest.iterdir() if p.name.startswith(".sp-bak-")]
                self.assertEqual(len(bak_51), 1, list(t51_dest.iterdir()))
                self.assertEqual(bak_51[0].read_bytes(), b"FOREIGN-LATE")
                self.assertIn(str(bak_51[0]), r_t51.stderr)

            # T52 (F86 + F87): 0o200 hardlink backup uses O_PATH pin cleanly, denies unpinned on EACCES without O_PATH, and closes pins on inspection interrupts/EIO.
            rb_t52_script = tmp_path / "run_t52.py"
            rb_t52_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "orig_opath = getattr(os, 'O_PATH', 0)\n"
                "if mode == 'absent_opath' and hasattr(os, 'O_PATH'):\n"
                "    delattr(os, 'O_PATH')\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_fstat = os.fstat\n"
                "orig_lstat = os.lstat\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "tracked_fds = {}\n"
                "bak_pin_fds = set()\n"
                "pub_calls = 0\n"
                "live_bak_pin_seen = False\n"
                "opath_flags_seen = False\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    global opath_flags_seen\n"
                "    if mode in ('opath_ok', 'opath_rb', 'absent_opath') and str(path) == 'scaffold.py' and not (orig_opath and (flags & orig_opath)):\n"
                "        raise OSError(errno.EACCES, 'deterministic EACCES on O_RDONLY')\n"
                "    if mode == 'no_opath_eacces' and str(path) == 'scaffold.py':\n"
                "        raise OSError(errno.EACCES, 'denied without O_PATH')\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if str(path) == 'scaffold.py':\n"
                "        bak_pin_fds.add(fd)\n"
                "        if orig_opath and (flags & orig_opath):\n"
                "            opath_flags_seen = True\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    bak_pin_fds.discard(fd)\n"
                "    return orig_close(fd)\n"
                "def hook_fstat(fd):\n"
                "    if fd in bak_pin_fds:\n"
                "        if mode == 'fstat_int':\n"
                "            raise KeyboardInterrupt('simulated interrupt in backup fstat')\n"
                "        if mode == 'fstat_eio':\n"
                "            raise OSError(errno.EIO, 'simulated EIO in backup fstat')\n"
                "    return orig_fstat(fd)\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    if str(path).startswith('.sp-bak-'):\n"
                "        if mode == 'lstat_int':\n"
                "            raise KeyboardInterrupt('simulated interrupt in backup lstat')\n"
                "        if mode == 'lstat_eio':\n"
                "            raise OSError(errno.EIO, 'simulated EIO in backup lstat')\n"
                "    return orig_lstat(path, *args, **kwargs)\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls, live_bak_pin_seen\n"
                "    pub_calls += 1\n"
                "    if mode == 'opath_ok' and pub_calls == 1 and bak_pin_fds:\n"
                "        live_bak_pin_seen = True\n"
                "    if mode == 'opath_rb' and pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 with 0o200 backup')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.fstat = hook_fstat\n"
                "os.lstat = hook_lstat\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n"
                "    if mode == 'opath_ok' and not live_bak_pin_seen:\n"
                "        print('MISSING_OPATH_PIN')\n"
                "    if mode == 'opath_ok' and not opath_flags_seen:\n"
                "        print('MISSING_OPATH_FLAG')\n",
                encoding="utf-8",
            )

            t52a_ok = tmp_path / "t52a-opath-ok"
            t52a_ok.mkdir()
            (t52a_ok / "scaffold.py").write_bytes(b"T52A-ORIG-0200")
            os.chmod(t52a_ok / "scaffold.py", 0o200)
            (t52a_ok / "pyproject.toml.tmpl").write_bytes(b"T52A-ORIG-1")
            (t52a_ok / "extra.cfg").write_bytes(b"T52A-ORIG-2")
            r_t52a_ok = subprocess.run(
                [sys.executable, str(rb_t52_script), "opath_ok", "asset", "py-packaging/scaffold.py", str(t52a_ok), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertEqual(r_t52a_ok.returncode, 0, r_t52a_ok.stderr)
            self.assertNotIn("LEAKED_FDS", r_t52a_ok.stdout)
            self.assertNotIn("MISSING_OPATH_PIN", r_t52a_ok.stdout)
            self.assertNotIn("MISSING_OPATH_FLAG", r_t52a_ok.stdout)
            self.assertEqual([p for p in t52a_ok.iterdir() if p.name.startswith(".sp-bak-")], [])

            t52a_rb = tmp_path / "t52a-opath-rb"
            t52a_rb.mkdir()
            (t52a_rb / "scaffold.py").write_bytes(b"T52A-RB-0200")
            os.chmod(t52a_rb / "scaffold.py", 0o200)
            orig_52_stat = (t52a_rb / "scaffold.py").stat()
            (t52a_rb / "pyproject.toml.tmpl").write_bytes(b"T52A-RB-1")
            (t52a_rb / "extra.cfg").write_bytes(b"T52A-RB-2")
            r_t52a_rb = subprocess.run(
                [sys.executable, str(rb_t52_script), "opath_rb", "asset", "py-packaging/scaffold.py", str(t52a_rb), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t52a_rb.returncode, 0)
            self.assertEqual(r_t52a_rb.stdout, "", r_t52a_rb.stdout)
            restored_52_stat = (t52a_rb / "scaffold.py").stat()
            self.assertEqual((restored_52_stat.st_dev, restored_52_stat.st_ino), (orig_52_stat.st_dev, orig_52_stat.st_ino))
            self.assertEqual(stat.S_IMODE(restored_52_stat.st_mode), 0o200)
            os.chmod(t52a_rb / "scaffold.py", 0o600)
            self.assertEqual((t52a_rb / "scaffold.py").read_bytes(), b"T52A-RB-0200")
            self.assertEqual(sorted(p.name for p in t52a_rb.iterdir()), ["extra.cfg", "pyproject.toml.tmpl", "scaffold.py"])

            for t52b_mode in ("no_opath_eacces", "absent_opath"):
                t52b = tmp_path / f"t52b-{t52b_mode}"
                t52b.mkdir()
                (t52b / "scaffold.py").write_bytes(b"T52B-ORIG-0")
                os.chmod(t52b / "scaffold.py", 0o200)
                (t52b / "pyproject.toml.tmpl").write_bytes(b"T52B-ORIG-1")
                (t52b / "extra.cfg").write_bytes(b"T52B-ORIG-2")
                r_t52b = subprocess.run(
                    [sys.executable, str(rb_t52_script), t52b_mode, "asset", "py-packaging/scaffold.py", str(t52b), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t52b.returncode, 0)
                self.assertEqual(r_t52b.stdout, "", r_t52b.stdout)
                os.chmod(t52b / "scaffold.py", 0o600)
                self.assertEqual((t52b / "scaffold.py").read_bytes(), b"T52B-ORIG-0")
                self.assertEqual((t52b / "pyproject.toml.tmpl").read_bytes(), b"T52B-ORIG-1")
                self.assertEqual((t52b / "extra.cfg").read_bytes(), b"T52B-ORIG-2")
                self.assertEqual([p for p in t52b.iterdir() if p.name.startswith(".sp-bak-")], [])

            for t52c_mode, exp_bak_count in (("fstat_int", 0), ("fstat_eio", 0), ("lstat_int", 1), ("lstat_eio", 1)):
                t52c = tmp_path / f"t52c-{t52c_mode}"
                t52c.mkdir()
                (t52c / "scaffold.py").write_bytes(b"T52C-ORIG-0")
                (t52c / "pyproject.toml.tmpl").write_bytes(b"T52C-ORIG-1")
                (t52c / "extra.cfg").write_bytes(b"T52C-ORIG-2")
                r_t52c = subprocess.run(
                    [sys.executable, str(rb_t52_script), t52c_mode, "asset", "py-packaging/scaffold.py", str(t52c), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t52c.returncode, 0)
                self.assertEqual(r_t52c.stdout, "", r_t52c.stdout)
                self.assertEqual((t52c / "scaffold.py").read_bytes(), b"T52C-ORIG-0")
                self.assertEqual((t52c / "pyproject.toml.tmpl").read_bytes(), b"T52C-ORIG-1")
                self.assertEqual((t52c / "extra.cfg").read_bytes(), b"T52C-ORIG-2")
                bak_52c = [p for p in t52c.iterdir() if p.name.startswith(".sp-bak-")]
                self.assertEqual(len(bak_52c), exp_bak_count, list(t52c.iterdir()))
                if exp_bak_count:
                    self.assertIn("failed to stat backup", r_t52c.stderr)
                    self.assertIn(str(bak_52c[0]), r_t52c.stderr)

            # T53 (F88): Descriptor-copy restoration keeps destination inode pinned across successful and failed close.
            rb_t53_script = tmp_path / "run_t53.py"
            rb_t53_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "dest_dir = Path(sys.argv[2])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_link = os.link\n"
                "orig_fstat = os.fstat\n"
                "orig_lstat = os.lstat\n"
                "orig_replace = os.replace\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_unlink_owned = engine._unlink_if_owned_fd\n"
                "tracked_fds = {}\n"
                "restore_w_fds = set()\n"
                "restore_pin_fds = set()\n"
                "restore_fid = None\n"
                "pub_calls = 0\n"
                "live_restore_pin_seen = False\n"
                "cleanup_pin_verified = False\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 for restore fallback')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    if str(dst) == 'scaffold.py' and str(src).startswith('/proc/self/fd/'):\n"
                "        raise OSError(errno.ENOSYS, 'no procfd link')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if pub_calls == 2 and str(path) == 'scaffold.py':\n"
                "        if flags & os.O_CREAT:\n"
                "            restore_w_fds.add(fd)\n"
                "        else:\n"
                "            restore_pin_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_fstat(fd):\n"
                "    global restore_fid\n"
                "    st = orig_fstat(fd)\n"
                "    if fd in restore_w_fds and restore_fid is None:\n"
                "        restore_fid = (st.st_dev, st.st_ino)\n"
                "    return st\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    restore_pin_fds.discard(fd)\n"
                "    if fd in restore_w_fds:\n"
                "        restore_w_fds.discard(fd)\n"
                "        res = orig_close(fd)\n"
                "        if mode == 'close_ok_swap':\n"
                "            tf = dest_dir / 'foreign_t53.tmp'\n"
                "            tf.write_bytes(b'FOREIGN-RESTORE-OK')\n"
                "            orig_replace(tf, dest_dir / 'scaffold.py')\n"
                "        elif mode == 'close_eio_swap':\n"
                "            tf = dest_dir / 'foreign_t53.tmp'\n"
                "            tf.write_bytes(b'FOREIGN-RESTORE-EIO')\n"
                "            orig_replace(tf, dest_dir / 'scaffold.py')\n"
                "            raise OSError(errno.EIO, 'restore close EIO')\n"
                "        return res\n"
                "    return orig_close(fd)\n"
                "def hook_lstat(path, *args, **kwargs):\n"
                "    global live_restore_pin_seen\n"
                "    if mode == 'ok' and pub_calls == 2 and str(path) == 'scaffold.py' and not restore_w_fds and restore_pin_fds:\n"
                "        live_restore_pin_seen = True\n"
                "    return orig_lstat(path, *args, **kwargs)\n"
                "def hook_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs):\n"
                "    global cleanup_pin_verified\n"
                "    if mode in ('close_ok_swap', 'close_eio_swap') and pub_calls == 2 and leaf_name == 'scaffold.py' and restore_fid is not None:\n"
                "        live_match = False\n"
                "        for pfd in list(restore_pin_fds):\n"
                "            try:\n"
                "                pst = orig_fstat(pfd)\n"
                "                if (pst.st_dev, pst.st_ino) == restore_fid:\n"
                "                    live_match = True\n"
                "                    break\n"
                "            except OSError:\n"
                "                pass\n"
                "        if restore_fid in expected_ids and live_match:\n"
                "            cleanup_pin_verified = True\n"
                "    return orig_unlink_owned(dir_fd, leaf_name, expected_ids, *args, **kwargs)\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "engine._unlink_if_owned_fd = hook_unlink_owned\n"
                "os.link = hook_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.fstat = hook_fstat\n"
                "os.close = hook_close\n"
                "os.lstat = hook_lstat\n"
                "sys.argv = ['engine'] + sys.argv[3:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n"
                "    if mode == 'ok' and not live_restore_pin_seen:\n"
                "        print('MISSING_RESTORE_PIN')\n"
                "    if mode in ('close_ok_swap', 'close_eio_swap') and not cleanup_pin_verified:\n"
                "        print('MISSING_CLEANUP_PIN')\n",
                encoding="utf-8",
            )

            t53_ok = tmp_path / "t53-ok"
            t53_ok.mkdir()
            (t53_ok / "scaffold.py").write_bytes(b"T53-ORIG-0")
            os.chmod(t53_ok / "scaffold.py", 0o640)
            (t53_ok / "pyproject.toml.tmpl").write_bytes(b"T53-ORIG-1")
            (t53_ok / "extra.cfg").write_bytes(b"T53-ORIG-2")
            r_t53_ok = subprocess.run(
                [sys.executable, str(rb_t53_script), "ok", str(t53_ok), "asset", "py-packaging/scaffold.py", str(t53_ok), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t53_ok.returncode, 0)
            self.assertEqual(r_t53_ok.stdout, "", r_t53_ok.stdout)
            self.assertEqual((t53_ok / "scaffold.py").read_bytes(), b"T53-ORIG-0")
            self.assertEqual(stat.S_IMODE((t53_ok / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((t53_ok / "pyproject.toml.tmpl").read_bytes(), b"T53-ORIG-1")
            self.assertEqual((t53_ok / "extra.cfg").read_bytes(), b"T53-ORIG-2")
            self.assertEqual([p for p in t53_ok.iterdir() if p.name.startswith(".sp-bak-")], [])

            for t53_mode, exp_foreign in (("close_ok_swap", b"FOREIGN-RESTORE-OK"), ("close_eio_swap", b"FOREIGN-RESTORE-EIO")):
                t53_dest = tmp_path / f"t53-{t53_mode}"
                t53_dest.mkdir()
                (t53_dest / "scaffold.py").write_bytes(b"T53-ORIG-0")
                (t53_dest / "pyproject.toml.tmpl").write_bytes(b"T53-ORIG-1")
                (t53_dest / "extra.cfg").write_bytes(b"T53-ORIG-2")
                r_t53 = subprocess.run(
                    [sys.executable, str(rb_t53_script), t53_mode, str(t53_dest), "asset", "py-packaging/scaffold.py", str(t53_dest), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t53.returncode, 0)
                self.assertEqual(r_t53.stdout, "", r_t53.stdout)
                self.assertEqual((t53_dest / "scaffold.py").read_bytes(), exp_foreign)
                self.assertEqual((t53_dest / "pyproject.toml.tmpl").read_bytes(), b"T53-ORIG-1")
                self.assertEqual((t53_dest / "extra.cfg").read_bytes(), b"T53-ORIG-2")
                self.assertIn("preserving unverified destination at", r_t53.stderr)
                bak_53 = [p for p in t53_dest.iterdir() if p.name.startswith(".sp-bak-")]
                self.assertEqual(len(bak_53), 1, list(t53_dest.iterdir()))
                self.assertEqual(bak_53[0].read_bytes(), b"T53-ORIG-0")
                self.assertIn(str(bak_53[0]), r_t53.stderr)
                if t53_mode == "close_eio_swap":
                    self.assertIn("failed to restore", r_t53.stderr)

            # T54 (F89): EPERM from both hardlink operations falls back to copy-backup + descriptor-copy restoration.
            t54_dest = tmp_path / "t54-eperm-both"
            t54_dest.mkdir()
            (t54_dest / "scaffold.py").write_bytes(b"T54-ORIG-0")
            os.chmod(t54_dest / "scaffold.py", 0o640)
            (t54_dest / "pyproject.toml.tmpl").write_bytes(b"T54-ORIG-1")
            (t54_dest / "extra.cfg").write_bytes(b"T54-ORIG-2")
            rb_t54_script = tmp_path / "run_t54.py"
            rb_t54_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "tracked_fds = {}\n"
                "pub_calls = 0\n"
                "bak_eperm_seen = False\n"
                "first_pub_succeeded = False\n"
                "restore_eperm_seen = False\n"
                "def eperm_link(src, dst, *args, **kwargs):\n"
                "    global bak_eperm_seen, restore_eperm_seen\n"
                "    if str(dst).startswith('.sp-bak-'):\n"
                "        bak_eperm_seen = True\n"
                "    if pub_calls == 2 and str(dst) == 'scaffold.py':\n"
                "        restore_eperm_seen = True\n"
                "    raise OSError(errno.EPERM, 'hardlinks forbidden')\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls, first_pub_succeeded\n"
                "    pub_calls += 1\n"
                "    if pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 under EPERM')\n"
                "    res = orig_pub(*args, **kwargs)\n"
                "    if pub_calls == 1:\n"
                "        first_pub_succeeded = True\n"
                "    return res\n"
                "os.link = eperm_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "sys.argv = ['engine'] + sys.argv[1:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n"
                "    if not (bak_eperm_seen and first_pub_succeeded and restore_eperm_seen):\n"
                "        print(f'T54_MISSING_STEPS:{bak_eperm_seen},{first_pub_succeeded},{restore_eperm_seen}')\n",
                encoding="utf-8",
            )
            r_t54 = subprocess.run(
                [sys.executable, str(rb_t54_script), "asset", "py-packaging/scaffold.py", str(t54_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_t54.returncode, 0)
            self.assertEqual(r_t54.stdout, "", r_t54.stdout)
            self.assertEqual((t54_dest / "scaffold.py").read_bytes(), b"T54-ORIG-0")
            self.assertEqual(stat.S_IMODE((t54_dest / "scaffold.py").stat().st_mode), 0o640)
            self.assertEqual((t54_dest / "pyproject.toml.tmpl").read_bytes(), b"T54-ORIG-1")
            self.assertEqual((t54_dest / "extra.cfg").read_bytes(), b"T54-ORIG-2")
            self.assertEqual(sorted(p.name for p in t54_dest.iterdir()), ["extra.cfg", "pyproject.toml.tmpl", "scaffold.py"])

            # T55 (F90 + F91): Restoration fstat EIO cleanup (transient/persistent) and interrupted cleanup fd closure.
            rb_t55_script = tmp_path / "run_t55.py"
            rb_t55_script.write_text(
                "import errno, os, sys\n"
                "from skillpack import engine\n"
                "mode = sys.argv[1]\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_link = os.link\n"
                "orig_fstat = os.fstat\n"
                "orig_write = os.write\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "orig_unlink_owned = engine._unlink_if_owned_fd\n"
                "tracked_fds = {}\n"
                "restore_w_fds = set()\n"
                "pub_calls = 0\n"
                "fstat_calls = 0\n"
                "write_failed = False\n"
                "interrupt_fired = False\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 for restore fstat tests')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    if str(dst) == 'scaffold.py' and str(src).startswith('/proc/self/fd/'):\n"
                "        raise OSError(errno.ENOSYS, 'no procfd link')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    if pub_calls == 2 and str(path) == 'scaffold.py' and (flags & os.O_CREAT):\n"
                "        restore_w_fds.add(fd)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    restore_w_fds.discard(fd)\n"
                "    return orig_close(fd)\n"
                "def hook_fstat(fd):\n"
                "    global fstat_calls\n"
                "    if fd in restore_w_fds:\n"
                "        fstat_calls += 1\n"
                "        if mode == 'fstat_transient_eio' and fstat_calls == 1:\n"
                "            raise OSError(errno.EIO, 'transient restore fstat EIO')\n"
                "        if mode == 'fstat_persistent_eio':\n"
                "            raise OSError(errno.EIO, 'persistent restore fstat EIO')\n"
                "    return orig_fstat(fd)\n"
                "def hook_write(fd, data):\n"
                "    global write_failed\n"
                "    if mode == 'cleanup_interrupt' and fd in restore_w_fds:\n"
                "        write_failed = True\n"
                "        raise OSError(errno.EIO, 'fail restore write')\n"
                "    return orig_write(fd, data)\n"
                "def hook_unlink_owned(dir_fd, leaf_name, *args, **kwargs):\n"
                "    global interrupt_fired\n"
                "    if mode == 'cleanup_interrupt' and write_failed and leaf_name == 'scaffold.py':\n"
                "        interrupt_fired = True\n"
                "        raise KeyboardInterrupt('simulated interrupt during restore cleanup')\n"
                "    return orig_unlink_owned(dir_fd, leaf_name, *args, **kwargs)\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "engine._unlink_if_owned_fd = hook_unlink_owned\n"
                "os.link = hook_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "os.fstat = hook_fstat\n"
                "os.write = hook_write\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n"
                "    if mode == 'cleanup_interrupt' and not interrupt_fired:\n"
                "        print('INTERRUPT_HOOK_NOT_FIRED')\n",
                encoding="utf-8",
            )

            for t55_mode in ("fstat_transient_eio", "fstat_persistent_eio", "cleanup_interrupt"):
                t55_dest = tmp_path / f"t55-{t55_mode}"
                t55_dest.mkdir()
                (t55_dest / "scaffold.py").write_bytes(b"T55-ORIG-0")
                (t55_dest / "pyproject.toml.tmpl").write_bytes(b"T55-ORIG-1")
                (t55_dest / "extra.cfg").write_bytes(b"T55-ORIG-2")
                r_t55 = subprocess.run(
                    [sys.executable, str(rb_t55_script), t55_mode, "asset", "py-packaging/scaffold.py", str(t55_dest), "--force"],
                    capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
                )
                self.assertNotEqual(r_t55.returncode, 0)
                self.assertEqual(r_t55.stdout, "", r_t55.stdout)
                self.assertEqual((t55_dest / "pyproject.toml.tmpl").read_bytes(), b"T55-ORIG-1")
                self.assertEqual((t55_dest / "extra.cfg").read_bytes(), b"T55-ORIG-2")
                bak_55 = [p for p in t55_dest.iterdir() if p.name.startswith(".sp-bak-")]
                self.assertEqual(len(bak_55), 1, list(t55_dest.iterdir()))
                self.assertEqual(bak_55[0].read_bytes(), b"T55-ORIG-0")
                if t55_mode == "fstat_transient_eio":
                    self.assertFalse((t55_dest / "scaffold.py").exists())
                    self.assertIn(str(bak_55[0]), r_t55.stderr)
                elif t55_mode == "fstat_persistent_eio":
                    self.assertEqual((t55_dest / "scaffold.py").read_bytes(), b"")
                    self.assertIn("could not verify ownership of", r_t55.stderr)
                    self.assertIn(str(t55_dest / "scaffold.py"), r_t55.stderr)
                    self.assertIn(str(bak_55[0]), r_t55.stderr)
                else:
                    self.assertEqual((t55_dest / "scaffold.py").read_bytes(), b"")
                    self.assertIn("interrupted restoring", r_t55.stderr)
                    self.assertIn("KeyboardInterrupt: simulated interrupt during restore cleanup", r_t55.stderr)
                    self.assertIn(str(t55_dest / "scaffold.py"), r_t55.stderr)
                    self.assertIn(str(bak_55[0]), r_t55.stderr)

            # T56 (F92): Foreign FIFO replacement before restore read-pin open does not block (O_NONBLOCK) and preserves both FIFO and backup.
            t56_dest = tmp_path / "t56-fifo-pin"
            t56_dest.mkdir()
            (t56_dest / "scaffold.py").write_bytes(b"T56-ORIG-0")
            (t56_dest / "pyproject.toml.tmpl").write_bytes(b"T56-ORIG-1")
            (t56_dest / "extra.cfg").write_bytes(b"T56-ORIG-2")
            rb_t56_script = tmp_path / "run_t56.py"
            rb_t56_script.write_text(
                "import errno, os, sys\n"
                "from pathlib import Path\n"
                "from skillpack import engine\n"
                "dest_dir = Path(sys.argv[1])\n"
                "orig_open = os.open\n"
                "orig_dup = os.dup\n"
                "orig_close = os.close\n"
                "orig_link = os.link\n"
                "orig_replace = os.replace\n"
                "orig_pub = engine._publish_staged_asset_fd\n"
                "tracked_fds = {}\n"
                "pub_calls = 0\n"
                "fifo_swapped = False\n"
                "def hook_pub(*args, **kwargs):\n"
                "    global pub_calls\n"
                "    pub_calls += 1\n"
                "    if pub_calls == 2:\n"
                "        raise OSError(errno.EIO, 'fail comp1 for FIFO pin test')\n"
                "    return orig_pub(*args, **kwargs)\n"
                "def hook_link(src, dst, *args, **kwargs):\n"
                "    if str(dst) == 'scaffold.py' and str(src).startswith('/proc/self/fd/'):\n"
                "        raise OSError(errno.ENOSYS, 'no procfd link')\n"
                "    return orig_link(src, dst, *args, **kwargs)\n"
                "def hook_open(path, flags, *args, **kwargs):\n"
                "    global fifo_swapped\n"
                "    if str(path).startswith('.sp.') and not (flags & os.O_CREAT):\n"
                "        if not (flags & os.O_NONBLOCK):\n"
                "            print('MISSING_NONBLOCK_STAGE')\n"
                "    if pub_calls == 2 and str(path) == 'scaffold.py' and not (flags & os.O_CREAT):\n"
                "        if not (flags & os.O_NONBLOCK):\n"
                "            print('MISSING_NONBLOCK_RESTORE')\n"
                "        if not fifo_swapped:\n"
                "            fifo_swapped = True\n"
                "            fifo_tmp = dest_dir / 'foreign_fifo.tmp'\n"
                "            os.mkfifo(fifo_tmp)\n"
                "            orig_replace(fifo_tmp, dest_dir / 'scaffold.py')\n"
                "    fd = orig_open(path, flags, *args, **kwargs)\n"
                "    tracked_fds[fd] = str(path)\n"
                "    return fd\n"
                "def hook_dup(fd):\n"
                "    d = orig_dup(fd)\n"
                "    tracked_fds[d] = f'dup:{fd}'\n"
                "    return d\n"
                "def hook_close(fd):\n"
                "    tracked_fds.pop(fd, None)\n"
                "    return orig_close(fd)\n"
                "engine._publish_staged_asset_fd = hook_pub\n"
                "os.link = hook_link\n"
                "os.open = hook_open\n"
                "os.dup = hook_dup\n"
                "os.close = hook_close\n"
                "sys.argv = ['engine'] + sys.argv[2:]\n"
                "try:\n"
                "    engine.main()\n"
                "finally:\n"
                "    if tracked_fds:\n"
                "        print(f'LEAKED_FDS:{tracked_fds}')\n"
                "    if not fifo_swapped:\n"
                "        print('FIFO_NOT_SWAPPED')\n",
                encoding="utf-8",
            )
            r_t56 = subprocess.run(
                [sys.executable, str(rb_t56_script), str(t56_dest), "asset", "py-packaging/scaffold.py", str(t56_dest), "--force"],
                capture_output=True, text=True, env={**t22_env, "PYTHONPATH": str(REPO_ROOT)}, timeout=10, check=False,
            )
            self.assertNotEqual(r_t56.returncode, 0)
            self.assertEqual(r_t56.stdout, "", r_t56.stdout)
            self.assertTrue(stat.S_ISFIFO((t56_dest / "scaffold.py").lstat().st_mode))
            self.assertEqual((t56_dest / "pyproject.toml.tmpl").read_bytes(), b"T56-ORIG-1")
            self.assertEqual((t56_dest / "extra.cfg").read_bytes(), b"T56-ORIG-2")
            bak_56 = [p for p in t56_dest.iterdir() if p.name.startswith(".sp-bak-")]
            self.assertEqual(len(bak_56), 1, list(t56_dest.iterdir()))
            self.assertEqual(bak_56[0].read_bytes(), b"T56-ORIG-0")
            self.assertIn(str(t56_dest / "scaffold.py"), r_t56.stderr)
            self.assertIn(str(bak_56[0]), r_t56.stderr)

            rb_fresh = tmp_path / "rb-fresh"
            rb_fresh.mkdir()
            r_eio_fresh = subprocess.run(
                [sys.executable, str(rb_script), "asset", "py-packaging/scaffold.py", str(rb_fresh)],
                capture_output=True, text=True, env={**std_env, "PYTHONPATH": str(REPO_ROOT)}, check=False,
            )
            self.assertNotEqual(r_eio_fresh.returncode, 0)
            self.assertEqual(r_eio_fresh.stdout, "")
            self.assertEqual(list(rb_fresh.iterdir()), [])

            # T23: Force strict ASCII stdout encoding so backslashreplace handling is exercised.
            ascii_env = {**std_env, "LC_ALL": "C", "LANG": "C", "PYTHONIOENCODING": "ascii:strict"}
            cafe_dest = tmp_path / "café.py"
            r_cafe = run_cli(ENGINE, ["asset", "py-packaging/scaffold.py", str(cafe_dest)], env=ascii_env)
            self.assertEqual(r_cafe.returncode, 0, r_cafe.stderr)
            self.assertIn("extracted py-packaging/scaffold.py", r_cafe.stdout)
            self.assertTrue(cafe_dest.is_file())

            # T18 + F41: 4-col/3-col mismatch, ::: separator, 4-space fences, and Use instead header.
            t18_dir = tmp_path / "t18-import"
            t18_dir.mkdir()
            (t18_dir / "SKILL.md").write_text(
                "# T18 Import\n\n"
                "## Bad Cols\n\n| Code | Upstream | Local | Extra |\n| --- | --- | --- |\n| T1 | a | b |\n\n"
                "## Bad Sep\n\n| Code | Upstream | Local |\n| ::: | --- | --- |\n| T2 | a | b |\n\n"
                "## Fence 4\n\n```markdown\n"
                "| Code | Upstream | Local |\n| --- | --- | --- |\n| T3 | a | b |\n"
                "    ```\n"
                "| Code | Upstream | Local |\n| --- | --- | --- |\n| T4 | a | b |\n"
                "```\n\n"
                "## Indented Table\n\n"
                "    | Code | Upstream | Local |\n"
                "    | --- | --- | --- |\n"
                "    | T6 | a | b |\n\n"
                "## Use Case Reference\n\n| ID | Default | Use case |\n| --- | --- | --- |\n| T7 | 30 | mobile clients |\n\n"
                "## Short Use\n\n| Code | Upstream | Use |\n| --- | --- | --- |\n| T8 | oldtool | newtool |\n\n"
                "## Valid Use\n\n| Code | Upstream | Use instead |\n| :--- | :--- | :--- |\n| T5 | pip install | uv pip install |\n",
                encoding="utf-8",
            )
            t18_env = {**std_env, "OPINIONATED_LOCAL_DIR": str(tmp_path / "t18-local")}
            r_t18 = run_cli(ENGINE, ["import-local", str(t18_dir), "--yes"], env=t18_env)
            self.assertEqual(r_t18.returncode, 0, r_t18.stderr)
            self.assertFalse((tmp_path / "t18-local" / "local.jsonl").exists())
            t18_recs = _load_local_db_recs(tmp_path / "t18-local")
            ov_codes = {t for rec in t18_recs.values() if rec.get("kind") == "override" and rec.get("active", True) for t in rec.get("tags", [])}
            self.assertIn("t5", ov_codes)
            self.assertIn("t8", ov_codes)
            for bad_code in ("t1", "t2", "t3", "t4", "t6", "t7"):
                self.assertNotIn(bad_code, ov_codes)
            self.assertTrue(
                any(
                    rec.get("kind") == "device" and "| T7 | 30 | mobile clients |" in (rec.get("body") or "")
                    for rec in t18_recs.values()
                )
            )

            # F57 + F58: import-occ priority over active on duplicate T1, 64-hex source tags, and abbreviated hash-prefix non-deactivation.
            f57_dir = tmp_path / "f57-import"
            f57_dir.mkdir()
            f57_skill = f57_dir / "SKILL.md"
            f57_skill.write_text(
                "# F57\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n"
                "| T1 | pip a | occ zero v1 |\n"
                "| T1 | pip b | occ one v1 |\n",
                encoding="utf-8",
            )
            f57_local = tmp_path / "f57-local"
            f57_env = {**std_env, "OPINIONATED_LOCAL_DIR": str(f57_local)}
            self.assertEqual(run_cli(ENGINE, ["import-local", str(f57_dir), "--yes"], env=f57_env).returncode, 0)
            self.assertFalse((f57_local / "local.jsonl").exists())
            full_h57 = hashlib.sha256(str(f57_dir.resolve()).encode("utf-8")).hexdigest()
            h57 = full_h57[:8]
            recs57 = _load_local_db_recs(f57_local)
            self.assertIn(f"source:{full_h57}", recs57[f"td-{h57}-t1"]["tags"])
            # Deactivate slot 0 while keeping slot 1 active, plus seed colliding foreign 8/12-hex record.
            self.assertEqual(run_cli(ENGINE, ["override", "remove", f"td-{h57}-t1"], env=f57_env).returncode, 0)
            # T24: seed BOTH a colliding foreign record (with Source:) and a manual record lacking provenance.
            self.assertEqual(run_cli(ENGINE, [
                "override", "add", "--id", "foreign-colliding-t9", "--title", "T9: colliding dir",
                "--summary", "Keep foreign record", "--supersedes", "old rule",
                "--body", "Rule\n\nSource: /other/colliding/dir (2026-12-01T00:00:00Z)",
                "--tags", f"local-import,source:{full_h57[:8]},source:{full_h57[:12]}",
            ], env=f57_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "device", "set", "--id", "manual-no-provenance", "--title", "Manual note with colliding prefix tag only",
                "--summary", "Keep manual record", "--body", "Manual note body without import provenance.",
                "--tags", f"source:{full_h57[:8]}",
            ], env=f57_env).returncode, 0)
            f57_skill.write_text(
                "# F57\n\n| Code | Upstream | Local |\n| --- | --- | --- |\n"
                "| T1 | pip a | occ zero v2 |\n"
                "| T1 | pip b | occ one v2 |\n",
                encoding="utf-8",
            )
            r_prev57 = run_cli(ENGINE, ["import-local", str(f57_dir)], env=f57_env)
            self.assertNotIn("foreign-colliding-t9", r_prev57.stdout)
            self.assertNotIn("manual-no-provenance", r_prev57.stdout)
            self.assertEqual(run_cli(ENGINE, ["import-local", str(f57_dir), "--yes"], env=f57_env).returncode, 0)
            recs57_after = _load_local_db_recs(f57_local)
            self.assertTrue(recs57_after[f"td-{h57}-t1"]["active"])
            self.assertIn("occ zero v2", recs57_after[f"td-{h57}-t1"]["body"])
            self.assertTrue(recs57_after[f"td-{h57}-t1-2"]["active"])
            self.assertIn("occ one v2", recs57_after[f"td-{h57}-t1-2"]["body"])
            self.assertTrue(recs57_after["foreign-colliding-t9"]["active"])
            self.assertTrue(recs57_after["manual-no-provenance"]["active"])

            # T24: companion sheet imported from directory containing ", " reuses legacy ID cleanly without -2 allocation.
            comma_dir = tmp_path / "one, two"
            comma_dir.mkdir()
            (comma_dir / "SKILL.md").write_text("# Comma Root\n\nOverview text.\n", encoding="utf-8")
            (comma_dir / "notes, extra.md").write_text("# Comma Sheet\n\nUpdated comma body.\n", encoding="utf-8")
            comma_full_h = hashlib.sha256(str(comma_dir.resolve()).encode("utf-8")).hexdigest()
            comma_h8 = comma_full_h[:8]
            comma_local = tmp_path / "comma-local"
            comma_env = {**std_env, "OPINIONATED_LOCAL_DIR": str(comma_local)}
            comma_local.mkdir()
            (comma_local / "local.jsonl").write_text(
                json.dumps({
                    "id": f"td-{comma_h8}-sheet-notes-extra",
                    "kind": "device",
                    "active": True,
                    "title": "notes, extra.md: Comma Sheet",
                    "summary": f"Local companion sheet (notes, extra.md, {comma_dir.resolve()})",
                    "body": "Old comma body.",
                    "tags": ["local-import", f"source:{comma_h8}", "sheet", "notes-extra"],
                    "created_at": "2026-12-01T00:00:00Z",
                    "updated_at": "2026-12-01T00:00:00Z",
                }) + "\n" + json.dumps({
                    "id": f"td-{comma_h8}-foreign-comma",
                    "kind": "device",
                    "active": True,
                    "title": "x.md: Foreign Comma",
                    "summary": f"Local companion sheet (x.md, /other, {comma_dir.resolve()})",
                    "body": "Foreign body without source line.",
                    "tags": ["local-import", f"source:{comma_h8}", "sheet"],
                    "created_at": "2026-12-01T00:00:00Z",
                    "updated_at": "2026-12-01T00:00:00Z",
                }) + "\n",
                encoding="utf-8",
            )
            r_comma_prev = run_cli(ENGINE, ["import-local", str(comma_dir)], env=comma_env)
            self.assertNotIn(f"td-{comma_h8}-foreign-comma", r_comma_prev.stdout)
            self.assertFalse((comma_local / "local.db").exists())
            r_comma = run_cli(ENGINE, ["import-local", str(comma_dir), "--yes"], env=comma_env)
            self.assertEqual(r_comma.returncode, 0, r_comma.stderr)
            comma_recs = _load_local_db_recs(comma_local)
            self.assertIn(f"td-{comma_h8}-sheet-notes-extra", comma_recs)
            self.assertNotIn(f"td-{comma_h8}-sheet-notes-extra-2", comma_recs)
            self.assertIn("Updated comma body.", comma_recs[f"td-{comma_h8}-sheet-notes-extra"]["body"])
            self.assertIn(f"source:{comma_full_h}", comma_recs[f"td-{comma_h8}-sheet-notes-extra"]["tags"])
            self.assertTrue(comma_recs[f"td-{comma_h8}-foreign-comma"]["active"])

            # F11 + F60: core skill replacement via replaces_skills and .sp-displaced deduplication.
            f60_pack = {
                **{k: v for k, v in base_pack.items() if k not in ("assets", "asset_hints", "asset_companions", "retool_rules", "routers")},
                "skill_name": "py-core",
                "replaces_skills": ["py-core", "extra-stock"],
                "stock_skills_env": "TEST_STOCK_SKILLS",
                "routers": [],
            }
            f60_out = tmp_path / "f60-pack"
            render_pack.render_pack(
                f60_pack, f60_out, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
            )
            f60_home = tmp_path / "f60-home"
            (f60_home / ".local" / "bin").mkdir(parents=True)
            f60_skills = f60_home / ".agents" / "skills"
            f60_skills.mkdir(parents=True)
            f60_stock = tmp_path / "f60-stock"
            (f60_stock / "py-core").mkdir(parents=True)
            (f60_stock / "extra-stock").mkdir(parents=True)
            (f60_skills / "py-core").symlink_to(f60_stock / "py-core")
            (f60_skills / "extra-stock").symlink_to(f60_stock / "extra-stock")
            # T25 + F11: BOTH duplicate displacement orders prefer explicit OLD_STOCK_ENV over inferred TEST_STOCK_SKILLS.
            (f60_skills / ".py-core.displaced").write_text(
                f"extra-stock\t{f60_stock}/extra-stock/\n"
                f"extra-stock\t{f60_stock}/extra-stock\tOLD_STOCK_ENV\n",
                encoding="utf-8",
            )
            f60_env = _isolated_env(f60_home, {"TEST_STOCK_SKILLS": str(f60_stock)})
            r_inst60 = subprocess.run(
                ["bash", str(f60_out / "install.sh")],
                env=f60_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_inst60.returncode, 0, r_inst60.stderr)
            self.assertNotIn("points elsewhere", r_inst60.stderr)
            self.assertEqual(
                (f60_skills / "py-core").readlink(),
                f60_out / "py-core",
            )
            disp_lines = [ln for ln in (f60_skills / ".py-core.displaced").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(disp_lines), 2, disp_lines)
            self.assertIn(f"extra-stock\t{f60_stock}/extra-stock\tOLD_STOCK_ENV", disp_lines)

            # Second order: explicit OLD_STOCK_ENV first, then 2-column entry.
            (f60_skills / ".py-core.displaced").write_text(
                f"py-core\t{f60_stock}/py-core\tTEST_STOCK_SKILLS\n"
                f"extra-stock\t{f60_stock}/extra-stock\tOLD_STOCK_ENV\n"
                f"extra-stock\t{f60_stock}/extra-stock/\n",
                encoding="utf-8",
            )
            r_inst60_rev = subprocess.run(
                ["bash", str(f60_out / "install.sh")],
                env=f60_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_inst60_rev.returncode, 0, r_inst60_rev.stderr)
            disp_lines_rev = [ln for ln in (f60_skills / ".py-core.displaced").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(disp_lines_rev), 2, disp_lines_rev)
            self.assertIn(f"extra-stock\t{f60_stock}/extra-stock\tOLD_STOCK_ENV", disp_lines_rev)

            # Set py-core displaced entry env back to TEST_STOCK_SKILLS and extra-stock to TEST_STOCK_SKILLS for uninstall test.
            (f60_skills / ".py-core.displaced").write_text(
                f"py-core\t{f60_stock}/py-core\tTEST_STOCK_SKILLS\n"
                f"extra-stock\t{f60_stock}/extra-stock\tTEST_STOCK_SKILLS\n",
                encoding="utf-8",
            )

            r_dry_un = subprocess.run(
                ["bash", str(f60_out / "install.sh"), "--uninstall", "--dry-run"],
                env=f60_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_dry_un.returncode, 0, r_dry_un.stderr)
            self.assertNotIn("destination already exists", r_dry_un.stderr)
            self.assertIn(f"ln -sfn {f60_stock}/py-core {f60_skills}/py-core", r_dry_un.stdout)

            r_un60 = subprocess.run(
                ["bash", str(f60_out / "install.sh"), "--uninstall"],
                env=f60_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_un60.returncode, 0, r_un60.stderr)
            self.assertEqual((f60_skills / "py-core").readlink(), f60_stock / "py-core")
            self.assertEqual((f60_skills / "extra-stock").readlink(), f60_stock / "extra-stock")
            self.assertFalse((f60_skills / ".py-core.displaced").exists())

    def test_sqlite_native_local_crud_clone_links_and_legacy_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            out_db = tmp_path / "upstream.db"
            build_upstream.build(corpus, cats, out_db, skills_dirs=[skills_root], pack=_sample_pack())
            ldir = tmp_path / "local"
            env = {"OPINIONATED_UPSTREAM_DB": str(out_db), "OPINIONATED_LOCAL_DIR": str(ldir)}

            # Normal writes go straight to SQLite WAL local.db with zero local.jsonl created.
            r_add = run_cli(ENGINE, [
                "override", "add",
                "--id", "ov-wheel",
                "--title", "Use prebuilt wheels only",
                "--supersedes", "wheel-build-missing-headers",
                "--source-slug", "wheel-build-missing-headers",
                "--body", "Pass --only-binary=:all: on this host.",
                "--tags", "pip,wheel",
            ], env=env)
            self.assertEqual(r_add.returncode, 0, r_add.stderr)
            self.assertTrue((ldir / "local.db").is_file())
            self.assertFalse((ldir / "local.jsonl").exists())

            # Note and env entries with source_slug default to relation 'note' and 'clone'.
            self.assertEqual(run_cli(ENGINE, [
                "log", "add", "--id", "log-wheel", "--title", "Checked wheel cache",
                "--source-slug", "corpus:wheel-build-missing-headers", "--body", "Verified locally.",
            ], env=env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, [
                "env", "set", "--id", "env-wheel", "--title", "Wheelhouse path",
                "--source-slug", "wheel-build-missing-headers", "--body", "PIP_FIND_LINKS=/srv/wheels",
            ], env=env).returncode, 0)

            # LOCAL LINKS section appears on get corpus:<slug> and local entries show source/relation.
            r_up = run_cli(ENGINE, ["get", "corpus:wheel-build-missing-headers"], env=env)
            self.assertEqual(r_up.returncode, 0, r_up.stderr)
            self.assertIn("LOCAL LINKS", r_up.stdout)
            self.assertIn("local:ov-wheel", r_up.stdout)
            self.assertIn("local:log-wheel", r_up.stdout)
            self.assertIn("local:env-wheel", r_up.stdout)
            self.assertIn("source: wheel-build-missing-headers (override)", run_cli(ENGINE, ["get", "local:ov-wheel"], env=env).stdout)
            self.assertIn("source: corpus:wheel-build-missing-headers (note)", run_cli(ENGINE, ["get", "local:log-wheel"], env=env).stdout)
            self.assertIn("source: wheel-build-missing-headers (clone)", run_cli(ENGINE, ["get", "local:env-wheel"], env=env).stdout)

            # Clone corpus record (preserving safety danger/audit/sources per F14) and skill doc into local.db.
            r_cl_danger = run_cli(ENGINE, [
                "local", "clone", "corpus:unaudited-pip-break-system",
                "--kind", "override", "--id", "my-danger-ov",
            ], env=env)
            self.assertEqual(r_cl_danger.returncode, 0, r_cl_danger.stderr)
            r_cl_danger_get = run_cli(ENGINE, ["get", "local:my-danger-ov"], env=env)
            self.assertEqual(r_cl_danger_get.returncode, 0, r_cl_danger_get.stderr)
            self.assertIn("[DANGER]", r_cl_danger_get.stdout)
            self.assertIn("Can corrupt distro package manager state.", r_cl_danger_get.stdout)
            self.assertIn("AUDIT", r_cl_danger_get.stdout)
            self.assertIn("status: unaudited, confidence: low", r_cl_danger_get.stdout)
            self.assertIn("https://example.invalid/pep668", r_cl_danger_get.stdout)

            r_cl = run_cli(ENGINE, [
                "local", "clone", "corpus:boundary-395-note",
                "--kind", "device", "--id", "my-boundary-copy",
            ], env=env)
            self.assertEqual(r_cl.returncode, 0, r_cl.stderr)
            r_cl_get = run_cli(ENGINE, ["get", "local:my-boundary-copy"], env=env)
            self.assertEqual(r_cl_get.returncode, 0, r_cl_get.stderr)
            self.assertIn("source: boundary-395-note (clone)", r_cl_get.stdout)
            self.assertIn("checked_against: 3.13.1 2026-12-11", r_cl_get.stdout)
            self.assertIn("https://example.invalid/editable", r_cl_get.stdout)

            r_cl_sk = run_cli(ENGINE, [
                "local", "clone", "skill:py-core/venv.md",
                "--kind", "env", "--id", "my-venv-copy",
            ], env=env)
            self.assertEqual(r_cl_sk.returncode, 0, r_cl_sk.stderr)
            self.assertIn("source: skill:py-core/venv.md (clone)", run_cli(ENGINE, ["get", "local:my-venv-copy"], env=env).stdout)

            # Edit (including kind change), archive, restore, delete, and export-sql in SQLite.
            r_ed = run_cli(ENGINE, [
                "local", "edit", "ov-wheel",
                "--kind", "device",
                "--title", "Use prebuilt wheels only (edited)",
                "--relation", "note",
            ], env=env)
            self.assertEqual(r_ed.returncode, 0, r_ed.stderr)
            ed_get = run_cli(ENGINE, ["get", "local:ov-wheel"], env=env).stdout
            self.assertIn("[DEVICE]", ed_get)
            self.assertIn("(edited)", ed_get)
            self.assertIn("source: wheel-build-missing-headers (note)", ed_get)

            self.assertEqual(run_cli(ENGINE, ["local", "archive", "ov-wheel"], env=env).returncode, 0)
            self.assertNotIn("ov-wheel", run_cli(ENGINE, ["local", "list", "--kind", "device"], env=env).stdout)
            ls_all = run_cli(ENGINE, ["local", "list", "--all"], env=env).stdout
            self.assertIn("ov-wheel", ls_all)
            self.assertIn("[ARCHIVED]", ls_all)
            self.assertIn("[ARCHIVED]", run_cli(ENGINE, ["get", "local:ov-wheel"], env=env).stdout)

            self.assertEqual(run_cli(ENGINE, ["local", "restore", "ov-wheel"], env=env).returncode, 0)
            self.assertIn("ov-wheel", run_cli(ENGINE, ["local", "list", "--kind", "device"], env=env).stdout)

            self.assertEqual(run_cli(ENGINE, ["local", "delete", "my-venv-copy"], env=env).returncode, 0)
            self.assertNotEqual(run_cli(ENGINE, ["get", "local:my-venv-copy"], env=env).returncode, 0)

            # Export SQLite dump, verify lossless restoration (including quotes, Unicode, ESC, CR, and embedded NULs) + FTS search (F6).
            exp_env = env
            with mock.patch("skillpack.engine.utc_now", return_value="2026-12-15T12:00:00Z"):
                engine.upsert_local_records([{
                    "id": "nul-ctrl-entry",
                    "kind": "device",
                    "title": "O'Brien café \u74b0",
                    "summary": "Esc\x1b[31m and NUL\x00test",
                    "body": "Line1\r\nESC:\x1b[31m\x00TAIL_AFTER_NUL café",
                    "tags": ["café", "restore-probe"],
                    "source_slug": "boundary-395-note",
                    "relation": "note",
                }], ldir=ldir)
            r_sql = run_cli(ENGINE, ["local", "export-sql"], env=exp_env)
            self.assertEqual(r_sql.returncode, 0, r_sql.stderr)
            self.assertIn("CREATE TABLE IF NOT EXISTS local_entries", r_sql.stdout)
            self.assertNotIn("\x1b", r_sql.stdout)
            self.assertNotIn("\x00", r_sql.stdout)
            self.assertFalse((ldir / "local.jsonl").exists())
            restored_db = tmp_path / "restored" / "local.db"
            restored_db.parent.mkdir()
            rconn = sqlite3.connect(str(restored_db))
            rconn.executescript(r_sql.stdout)
            rconn.commit()
            r_row = rconn.execute(
                "SELECT title, summary, hex(CAST(body AS BLOB)) FROM local_entries WHERE id = 'nul-ctrl-entry'"
            ).fetchone()
            self.assertIsNotNone(r_row)
            self.assertEqual(r_row[0], "O'Brien café \u74b0")
            self.assertEqual(r_row[1], "Esc\x1b[31m and NUL\x00test")
            expected_body_hex = "Line1\r\nESC:\x1b[31m\x00TAIL_AFTER_NUL café".encode("utf-8").hex().upper()
            self.assertEqual(r_row[2], expected_body_hex)
            fts_hits = [
                r[0] for r in rconn.execute("SELECT entry_id FROM local_fts WHERE local_fts MATCH 'TAIL_AFTER_NUL'").fetchall()
            ]
            self.assertEqual(fts_hits, ["nul-ctrl-entry"])
            rconn.close()

            # Legacy local.jsonl one-time migration (with corrupt line + invalid relation + SHA-256 idempotency + zero JSONL rewrites).
            leg_dir = tmp_path / "legacy-mig"
            leg_dir.mkdir()
            leg_jsonl = leg_dir / "local.jsonl"
            orig_jsonl_text = (
                "{broken-json\n"
                + json.dumps({"id": "bad-rel", "kind": "device", "title": "Bad", "body": "x", "relation": "bogus"}) + "\n"
                + json.dumps({
                    "id": "legacy-t1",
                    "kind": "override",
                    "title": "Legacy rule",
                    "summary": "Migrated from JSONL",
                    "body": "Imported automatically.",
                    "tags": ["legacy"],
                    "supersedes": "pip install",
                    "source_slug": "wheel-build-missing-headers",
                    "relation": "override",
                    "active": True,
                }) + "\n"
            )
            leg_jsonl.write_text(orig_jsonl_text, encoding="utf-8")
            leg_env = {**env, "OPINIONATED_LOCAL_DIR": str(leg_dir)}
            r_mig = run_cli(ENGINE, ["get", "local:legacy-t1"], env=leg_env)
            self.assertEqual(r_mig.returncode, 0, r_mig.stderr)
            self.assertIn("Legacy rule", r_mig.stdout)
            self.assertIn("skipping corrupt JSON", r_mig.stderr)
            self.assertIn("skipping invalid local entry", r_mig.stderr)
            self.assertTrue((leg_dir / "local.db").is_file())
            # Edit & archive migrated entry in SQLite, then mutate legacy local.jsonl and verify it warns and does NOT replay/overwrite (F2).
            self.assertEqual(run_cli(ENGINE, ["local", "edit", "legacy-t1", "--title", "Updated in SQLite"], env=leg_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["local", "archive", "legacy-t1"], env=leg_env).returncode, 0)
            self.assertEqual(leg_jsonl.read_text(encoding="utf-8"), orig_jsonl_text)
            mutated_jsonl_text = orig_jsonl_text + json.dumps({
                "id": "legacy-t1",
                "kind": "override",
                "title": "Replayed stale title",
                "body": "Should never overwrite.",
                "active": True,
            }) + "\n"
            leg_jsonl.write_text(mutated_jsonl_text, encoding="utf-8")
            r_post_mut = run_cli(ENGINE, ["get", "local:legacy-t1"], env=leg_env)
            self.assertEqual(r_post_mut.returncode, 0, r_post_mut.stderr)
            self.assertIn("ignoring modified legacy local.jsonl", r_post_mut.stderr)
            self.assertIn("Updated in SQLite", r_post_mut.stdout)
            self.assertIn("[ARCHIVED]", r_post_mut.stdout)
            self.assertNotIn("Replayed stale title", r_post_mut.stdout)
            # import-local preview respects the same one-time marker without resurrecting or colliding (F2).
            preview_imp = tmp_path / "preview-after-mig"
            preview_imp.mkdir()
            (preview_imp / "SKILL.md").write_text("# Preview\n\n## Note\n\nKeep clean.\n", encoding="utf-8")
            r_prev_mut = run_cli(ENGINE, ["import-local", str(preview_imp), "--dry-run"], env=leg_env)
            self.assertEqual(r_prev_mut.returncode, 0, r_prev_mut.stderr)
            self.assertIn("ignoring modified legacy local.jsonl", r_prev_mut.stderr)

    def test_registry_status_and_update_apply_with_special_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            special = Path(tmp) / "pack#dir?test"
            special.mkdir()
            skills_root = special / "skills"
            sha = _write_sample_skills(skills_root, include_scout=True)
            corpus, cats = _write_sample_corpus(special)
            pack = {**_sample_pack(asset_sha=sha), "pack_id": "py-special", "upstream_repo": ""}
            out_pack = special / "dist"
            explicit_commit = "a" * 40
            render_pack.render_pack(
                pack, out_pack, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit=explicit_commit,
            )

            rendered_cli = out_pack / "this-python-env" / "scripts" / "op-python"
            home = special / "home#1"
            (home / ".local" / "bin").mkdir(parents=True)
            (home / ".agents" / "skills").mkdir(parents=True)
            reg_db = special / "reg#dir" / "registry.db"
            ldir = special / "loc#dir?"
            up_db = special / "up#stream?.db"

            # Verify render_pack copied build_upstream.py and recorded build_config in .skillpack-manifest.json (F5 + F34).
            manifest = json.loads((out_pack / ".skillpack-manifest.json").read_text(encoding="utf-8"))
            self.assertIn("build_config", manifest)
            self.assertTrue((out_pack / "build_upstream.py").is_file())
            self.assertEqual(Path(manifest["build_config"]["builder"]).resolve(), (out_pack / "build_upstream.py").resolve())

            env = _isolated_env(home, {
                "OP_PYTHON_UPSTREAM_DB": str(up_db),
                "OP_PYTHON_LOCAL_DIR": str(ldir),
                "OPINIONATED_REGISTRY_DB": str(reg_db),
            })

            # install.sh --dry-run does NOT register pack; real install.sh auto-registers into OPINIONATED_REGISTRY_DB.
            inst = out_pack / "install.sh"
            inst_env = _isolated_env(home, {
                "OP_PYTHON_LOCAL_DIR": str(ldir),
                "OPINIONATED_REGISTRY_DB": str(reg_db),
            })
            self.assertEqual(subprocess.run(["bash", str(inst), "--dry-run"], env=inst_env, capture_output=True, text=True, check=False).returncode, 0)
            self.assertFalse(reg_db.exists())
            r_inst = subprocess.run(["bash", str(inst)], env=inst_env, capture_output=True, text=True, check=False)
            self.assertEqual(r_inst.returncode, 0, r_inst.stderr)
            self.assertTrue(reg_db.is_file())

            # update --apply --no-install rebuilds upstream.db via the REAL build_upstream.py and manifest build_config (F5).
            r_upd = run_cli(rendered_cli, ["update", "--apply", "--no-install"], env=env)
            self.assertEqual(r_upd.returncode, 0, r_upd.stdout + r_upd.stderr)
            self.assertTrue(up_db.is_file())
            self.assertIn("quick_check=ok", r_upd.stdout)
            up_conn = sqlite3.connect(f"{up_db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                self.assertEqual(up_conn.execute("SELECT count(*) FROM problems").fetchone()[0], 5)
                self.assertEqual(up_conn.execute("SELECT count(*) FROM skills").fetchone()[0], 3)
                up_meta_map = dict(up_conn.execute("SELECT key, value FROM meta").fetchall())
                self.assertEqual(up_meta_map["pack_id"], "py-special")
                self.assertEqual(up_meta_map["corpus_sha256"], hashlib.sha256(corpus.read_bytes()).hexdigest())
            finally:
                up_conn.close()

            # update --apply --json reports structured JSON; failure preserves live upstream.db untouched (F5 + F9 + F10).
            r_upd_json = run_cli(rendered_cli, ["update", "--apply", "--no-install", "--json"], env=env)
            self.assertEqual(r_upd_json.returncode, 0, r_upd_json.stderr)
            upd_payload = json.loads(r_upd_json.stdout)
            self.assertTrue(upd_payload["ok"])
            self.assertEqual(upd_payload["pack_id"], "py-special")

            live_sha_before = hashlib.sha256(up_db.read_bytes()).hexdigest()
            broken_builder = out_pack / "build_upstream.py"
            orig_builder_text = broken_builder.read_text(encoding="utf-8")
            broken_builder.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
            try:
                r_fail_upd = run_cli(rendered_cli, ["update", "--apply", "--no-install", "--json"], env=env)
                self.assertNotEqual(r_fail_upd.returncode, 0)
                self.assertFalse(json.loads(r_fail_upd.stdout)["ok"])
                self.assertEqual(hashlib.sha256(up_db.read_bytes()).hexdigest(), live_sha_before)
            finally:
                broken_builder.write_text(orig_builder_text, encoding="utf-8")

            # Check update --check --apply --json emits structured JSON on stdout (F9).
            r_chk_app_json = run_cli(rendered_cli, ["update", "--check", "--apply", "--json"], env=env)
            self.assertEqual(r_chk_app_json.returncode, 2)
            self.assertFalse(json.loads(r_chk_app_json.stdout)["ok"])
            self.assertEqual(run_cli(rendered_cli, ["update", "--check", "--apply"], env=env).returncode, 2)
            self.assertEqual(run_cli(rendered_cli, ["update", "--pull"], env=env).returncode, 2)
            r_no_app = run_cli(rendered_cli, ["update", "--pull", "--json"], env=env)
            self.assertEqual(r_no_app.returncode, 2)
            self.assertFalse(json.loads(r_no_app.stdout)["ok"])
            rogue_builder = special / "evil" / "build_upstream.py"
            rogue_builder.parent.mkdir()
            rogue_builder.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
            self.assertNotEqual(
                run_cli(rendered_cli, ["update", "--apply", "--no-install", "--builder", str(rogue_builder)], env=env).returncode,
                0,
            )
            inst_bak = out_pack / "install.sh.bak"
            inst.rename(inst_bak)
            try:
                self.assertNotEqual(run_cli(rendered_cli, ["update", "--apply"], env=env).returncode, 0)
            finally:
                inst_bak.rename(inst)

            # Explicit register-pack updates registry.db with WAL mode, pack_root, and absolute normalized paths (F24).
            r_reg = run_cli(rendered_cli, ["register-pack"], env=env)
            self.assertEqual(r_reg.returncode, 0, r_reg.stderr)
            conn = sqlite3.connect(f"{reg_db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                row = conn.execute(
                    "SELECT id, name, description, upstream_db, local_db, pack_root, repo_dir, upstream_repo, expected_routers "
                    "FROM packs WHERE id='py-special'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[1], "Python")
                self.assertEqual(row[2], pack["description"])
                self.assertEqual(row[3], os.path.abspath(str(up_db)))
                self.assertEqual(row[4], os.path.abspath(str(ldir / "local.db")))
                self.assertEqual(row[5], os.path.abspath(str(out_pack)))
                self.assertEqual(row[6], os.path.abspath(str(REPO_ROOT)))
                self.assertEqual(row[7], "")
                self.assertEqual(row[8], "this-python-env,python-packaging")
            finally:
                conn.close()

            # Add one env entry and one linked override so status --json reflects counts & WAL snapshot sha256 accurately (F19).
            self.assertEqual(run_cli(rendered_cli, [
                "env", "set", "--id", "env-1", "--title", "Python 3.13", "--body", "3.13",
            ], env=env).returncode, 0)
            self.assertEqual(run_cli(rendered_cli, [
                "override", "add", "--id", "ov-1", "--title", "Linked ov",
                "--supersedes", "pip", "--source-slug", "boundary-395-note", "--body", "uv",
            ], env=env).returncode, 0)

            r_st = run_cli(rendered_cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            payload = json.loads(r_st.stdout)
            self.assertEqual(payload["pack_id"], "py-special")
            self.assertEqual(payload["pack_name"], "Python")
            self.assertEqual(payload["cli_name"], "op-python")
            self.assertEqual(payload["health"], "healthy")
            self.assertTrue(payload["upstream"]["integrity_ok"])
            self.assertEqual(len(payload["upstream"]["sha256"]), 64)
            self.assertEqual(payload["local"]["state"], "ok")
            self.assertEqual(len(payload["local"]["sha256"]), 64)
            self.assertEqual(payload["local"]["counts"]["env"], 1)
            self.assertEqual(payload["local"]["counts"]["override"], 1)
            self.assertEqual(payload["local"]["counts"]["linked"], 1)
            self.assertTrue(payload["install"]["cli_bin_ok"])
            self.assertEqual(payload["install"]["routers_expected"], 2)
            self.assertEqual(payload["install"]["routers_installed"], 2)
            self.assertEqual(payload["update"]["state"], "unchecked")

            # --check-upstream with empty upstream_repo returns no-upstream-repo cleanly offline.
            r_chk = run_cli(rendered_cli, ["status", "--check-upstream", "--json"], env=env)
            self.assertEqual(r_chk.returncode, 0, r_chk.stderr)
            self.assertEqual(json.loads(r_chk.stdout)["update"]["state"], "no-upstream-repo")

    def test_round2_hardening_tags_links_health_and_remote_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = _sample_pack()
            out_pack = tmp_path / "dist"
            cli_commit = "b" * 40
            # render_pack CLI supports --git-commit (F19).
            pack_json = tmp_path / "pack.json"
            pack_json.write_text(json.dumps(pack), encoding="utf-8")
            r_ren = subprocess.run(
                [
                    sys.executable, str(REPO_ROOT / "skillpack" / "render_pack.py"),
                    "--pack", str(pack_json), "--out", str(out_pack),
                    "--build-db", "--corpus", str(corpus), "--categories", str(cats),
                    "--skills-dir", str(skills_root), "--git-commit", cli_commit,
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_ren.returncode, 0, r_ren.stderr)

            rendered_cli = out_pack / "this-python-env" / "scripts" / "op-python"
            home = tmp_path / "home"
            (home / ".local" / "bin").mkdir(parents=True)
            (home / ".agents" / "skills").mkdir(parents=True)
            up_db = out_pack / "this-python-env" / "data" / "upstream.db"
            ldir = tmp_path / "local"
            reg_db = tmp_path / "reg" / "registry.db"
            env = _isolated_env(home, {
                "OP_PYTHON_UPSTREAM_DB": str(up_db),
                "OP_PYTHON_LOCAL_DIR": str(ldir),
                "OPINIONATED_REGISTRY_DB": str(reg_db),
            })

            # Verify --git-commit CLI flag landed in upstream.db meta (F19).
            r_st0 = run_cli(rendered_cli, ["status", "--json"], env=env)
            self.assertEqual(json.loads(r_st0.stdout)["upstream"]["meta"]["git_commit"], cli_commit)

            # Explicit empty --id "" rejected across all add/set/clone commands (F16).
            for bad_args in (
                ["override", "add", "--id", "", "--title", "T", "--supersedes", "pip", "--body", "B"],
                ["log", "add", "--id", "", "--title", "T", "--body", "B"],
                ["device", "set", "--id", "", "--title", "T", "--body", "B"],
                ["env", "set", "--id", "", "--title", "T", "--body", "B"],
                ["local", "clone", "corpus:boundary-395-note", "--id", ""],
            ):
                self.assertNotEqual(run_cli(rendered_cli, bad_args, env=env).returncode, 0, bad_args)

            # F12: Comma, space, and case-distinct companion sheets do not double-encode on local edit or deactivation.
            imp_dir = tmp_path / "imp-sheets"
            imp_dir.mkdir()
            (imp_dir / "SKILL.md").write_text("# Sheets\n", encoding="utf-8")
            (imp_dir / "notes, extra.md").write_text("# Notes Extra\n\nComma body.\n", encoding="utf-8")
            (imp_dir / "Foo.md").write_text("# Upper Foo\n\nUpper.\n", encoding="utf-8")
            (imp_dir / "foo.md").write_text("# Lower foo\n\nLower.\n", encoding="utf-8")
            self.assertEqual(run_cli(rendered_cli, ["import-local", str(imp_dir), "--yes"], env=env).returncode, 0)
            recs1 = _load_local_db_recs(ldir)
            comma_id = next(rid for rid, r in recs1.items() if "import-file:notes%2C%20extra.md" in r["tags"])
            self.assertEqual(run_cli(rendered_cli, ["local", "edit", comma_id, "--title", "Comma edited"], env=env).returncode, 0)
            recs2 = _load_local_db_recs(ldir)
            self.assertIn("import-file:notes%2C%20extra.md", recs2[comma_id]["tags"])
            self.assertNotIn("import-file:notes%252C%2520extra.md", " ".join(recs2[comma_id]["tags"]))
            # Remove comma sheet -> deactivate -> re-add -> re-import reuses comma_id without duplicate -2.
            (imp_dir / "notes, extra.md").unlink()
            self.assertEqual(run_cli(rendered_cli, ["import-local", str(imp_dir), "--yes"], env=env).returncode, 0)
            recs3 = _load_local_db_recs(ldir)
            self.assertFalse(recs3[comma_id]["active"])
            self.assertIn("import-file:notes%2C%20extra.md", recs3[comma_id]["tags"])
            (imp_dir / "notes, extra.md").write_text("# Notes Extra\n\nComma body 2.\n", encoding="utf-8")
            self.assertEqual(run_cli(rendered_cli, ["import-local", str(imp_dir), "--yes"], env=env).returncode, 0)
            recs4 = _load_local_db_recs(ldir)
            self.assertEqual(len([r for r in recs4.values() if "import-file:notes%2C%20extra.md" in r["tags"]]), 1)
            self.assertTrue(recs4[comma_id]["active"])
            self.assertEqual(len([r for r in recs4.values() if "import-file:Foo.md" in r["tags"]]), 1)
            self.assertEqual(len([r for r in recs4.values() if "import-file:foo.md" in r["tags"]]), 1)

            # F7: Symlinked and hardlinked local.db / local.lock / local.jsonl / registry.db are rejected.
            sym_dir = tmp_path / "sym-local"
            sym_dir.mkdir(mode=0o700)
            target_secret = tmp_path / "secret-target.db"
            target_secret.write_text("untouched", encoding="utf-8")
            (sym_dir / "local.db").symlink_to(target_secret)
            sym_env = {**env, "OP_PYTHON_LOCAL_DIR": str(sym_dir)}
            self.assertNotEqual(run_cli(rendered_cli, ["device", "set", "--id", "x", "--title", "X", "--body", "B"], env=sym_env).returncode, 0)
            self.assertEqual(target_secret.read_text(encoding="utf-8"), "untouched")
            # F8: status reports degraded health and sanitized error when local.db is invalid/symlinked.
            r_bad_st = run_cli(rendered_cli, ["status", "--json"], env=sym_env)
            bad_st = json.loads(r_bad_st.stdout)
            self.assertEqual(bad_st["health"], "degraded")
            self.assertFalse(bad_st["local"]["integrity_ok"])
            self.assertTrue(bad_st["local"]["error"])

            hl_dir = tmp_path / "hl-local"
            hl_dir.mkdir(mode=0o700)
            (hl_dir / "local.db").hardlink_to(target_secret)
            self.assertNotEqual(
                run_cli(rendered_cli, ["device", "set", "--id", "x", "--title", "X", "--body", "B"], env={**env, "OP_PYTHON_LOCAL_DIR": str(hl_dir)}).returncode,
                0,
            )

            reg_sym_dir = tmp_path / "reg-sym"
            reg_sym_dir.mkdir(mode=0o700)
            (reg_sym_dir / "registry.db").symlink_to(target_secret)
            self.assertNotEqual(
                run_cli(rendered_cli, ["register-pack", "--registry", str(reg_sym_dir / "registry.db")], env=env).returncode,
                0,
            )
            # F17: install.sh surfaces warning on stderr when register-pack fails.
            r_inst_warn = subprocess.run(
                ["bash", str(out_pack / "install.sh")],
                env={**env, "OPINIONATED_REGISTRY_DB": str(reg_sym_dir / "registry.db")},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_inst_warn.returncode, 0, r_inst_warn.stderr)
            self.assertIn("warning: register-pack failed", r_inst_warn.stderr)

            # F11: Conflicting meta['pack_id'] and rogue router symlinks fail verification.
            spoof_up = tmp_path / "spoof-upstream.db"
            spoof_up.write_bytes(up_db.read_bytes())
            sc = sqlite3.connect(str(spoof_up))
            sc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('pack_id', 'other-pack')")
            sc.commit()
            sc.close()
            self.assertNotEqual(
                run_cli(rendered_cli, ["register-pack"], env={**env, "OP_PYTHON_UPSTREAM_DB": str(spoof_up)}).returncode,
                0,
            )
            spoof_st = json.loads(
                run_cli(rendered_cli, ["status", "--json"], env={**env, "OP_PYTHON_UPSTREAM_DB": str(spoof_up)}).stdout
            )
            self.assertEqual(spoof_st["health"], "degraded")

            rogue_router_dir = home / ".agents" / "skills" / "python-packaging"
            if rogue_router_dir.is_dir() and (rogue_router_dir / "SKILL.md").is_symlink():
                (rogue_router_dir / "SKILL.md").unlink()
                other_md = tmp_path / "other.md"
                other_md.write_text("# Other", encoding="utf-8")
                (rogue_router_dir / "SKILL.md").symlink_to(other_md)
                rogue_st = json.loads(run_cli(rendered_cli, ["status", "--json"], env=env).stdout)
                self.assertEqual(rogue_st["health"], "incomplete-install")
                self.assertIn("python-packaging", rogue_st["install"]["missing_routers"])

            # F18: Mocked remote check returns 'unknown' without baseline, and fails cleanly on oversized JSON.
            no_commit_up = tmp_path / "nocommit-upstream.db"
            no_commit_up.write_bytes(up_db.read_bytes())
            nc = sqlite3.connect(str(no_commit_up))
            nc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('git_commit', '')")
            nc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('upstream_repo', 'example/repo')")
            nc.commit()
            nc.close()
            class _FakeResp:
                def __init__(self, data):
                    self._data = data
                def read(self, n=-1):
                    return self._data[:n] if n >= 0 else self._data
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    return False

            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("skillpack.engine.upstream_db_path", return_value=no_commit_up):
                    with mock.patch("skillpack.engine._detect_repo_root", return_value=None):
                        with mock.patch(
                            "skillpack.engine.urllib.request.urlopen",
                            return_value=_FakeResp(json.dumps({"sha": "c" * 40}).encode("utf-8")),
                        ):
                            st_unk = engine.collect_status(check_upstream=True)
                            self.assertEqual(st_unk["update"]["state"], "unknown")
                        with mock.patch(
                            "skillpack.engine.urllib.request.urlopen",
                            return_value=_FakeResp(b"{" + b"x" * 262145),
                        ):
                            st_big = engine.collect_status(check_upstream=True)
                            self.assertEqual(st_big["update"]["state"], "check-failed")
                            self.assertIn("262144", st_big["update"]["error"])

    def test_round3_convergence_hardening_and_shared_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)

            # F21: Corpus reader preserves literal U+2028 and U+2029 inside multiline JSON strings.
            sep_corpus = tmp_path / "sep-problems.jsonl"
            sep_rec = {
                "slug": "unicode-sep-problem",
                "title": "Unicode line separator test",
                "category": "runtime",
                "symptom": "Corpus record with unicode separators in multiline fields",
                "cause": "Line\u2028break\u2029separator",
                "fix": "Use\u2028physical\u2029newline split",
                "audit_status": "ok",
                "sources": ["https://example.invalid/sep"],
            }
            sep_corpus.write_text(
                corpus.read_text(encoding="utf-8") + json.dumps(sep_rec, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            sep_db = tmp_path / "sep-up.db"
            build_upstream.build(sep_corpus, cats, sep_db, skills_dirs=[skills_root], pack=_sample_pack())
            sc = sqlite3.connect(str(sep_db))
            self.assertEqual(
                sc.execute("SELECT cause, fix FROM problems WHERE slug='unicode-sep-problem'").fetchone(),
                ("Line\u2028break\u2029separator", "Use\u2028physical\u2029newline split"),
            )
            sc.close()

            # F21 + F27: Legacy JSONL reader splits on physical '\n' only, preserves whitespace verbatim, and falls back updated_at -> created_at.
            j_dir = tmp_path / "jsonl-f21-f27"
            j_dir.mkdir(mode=0o700)
            old_ts = "2024-01-02T03:04:05Z"
            (j_dir / "local.jsonl").write_text(
                json.dumps({
                    "id": "ov-sep",
                    "kind": "override",
                    "title": "Old active rule",
                    "body": "Old body",
                    "supersedes": "pip",
                    "created_at": old_ts,
                    "updated_at": old_ts,
                    "active": True,
                }) + "\n" + json.dumps({
                    "id": "ov-sep",
                    "kind": "override",
                    "title": "Deactivated with separators",
                    "summary": "  padded summary  ",
                    "body": "  indented\u2028line\u2029and\u0085kept  ",
                    "supersedes": "pip",
                    "created_at": old_ts,
                    "active": False,
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            j_env = _isolated_env(tmp_path / "h1", {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(j_dir)})
            r_j = run_cli(ENGINE, ["local", "list", "--all"], env=j_env)
            self.assertEqual(r_j.returncode, 0, r_j.stderr)
            self.assertNotIn("skipping corrupt JSON", r_j.stderr)
            self.assertIn("[ARCHIVED]", r_j.stdout)
            jc = sqlite3.connect(str(j_dir / "local.db"))
            try:
                jrow = jc.execute("SELECT summary, body, updated_at FROM local_entries WHERE id='ov-sep'").fetchone()
                self.assertEqual(jrow[0], "  padded summary  ")
                self.assertEqual(jrow[1], "  indented\u2028line\u2029and\u0085kept  ")
                self.assertEqual(jrow[2], old_ts)
                jmeta = dict(jc.execute("SELECT key, value FROM local_meta").fetchall())
                self.assertEqual(jmeta.get("storage_mode"), "sqlite")
                self.assertEqual(jmeta.get("fts_rowid_synced"), "1")
            finally:
                jc.close()

            # F2: SQLite-native DB (storage_mode='sqlite' without imported_jsonl_sha256) ignores newly dropped local.jsonl with warning.
            sn_dir = tmp_path / "sqlite-native-f2"
            sn_env = _isolated_env(tmp_path / "h2", {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(sn_dir)})
            self.assertEqual(
                run_cli(ENGINE, ["override", "add", "--id", "canon-ov", "--title", "Canonical", "--supersedes", "pip", "--body", "keep"], env=sn_env).returncode,
                0,
            )
            (sn_dir / "local.jsonl").write_text(
                json.dumps({"id": "canon-ov", "kind": "override", "title": "Stale Backup", "body": "overwrite", "supersedes": "pip", "active": True}) + "\n",
                encoding="utf-8",
            )
            r_sn = run_cli(ENGINE, ["get", "local:canon-ov"], env=sn_env)
            self.assertEqual(r_sn.returncode, 0, r_sn.stderr)
            self.assertIn("ignoring legacy local.jsonl", r_sn.stderr)
            self.assertIn("Canonical", r_sn.stdout)
            self.assertNotIn("Stale Backup", r_sn.stdout)

            # F20/G4 + G8: Round 1 (ae07b4f) schema_version='2' DB with mismatched FTS rowids repairs atomically and accepts subsequent writes.
            r1_dir = tmp_path / "r1-mismatch-g8"
            r1_dir.mkdir(mode=0o700)
            r1_conn = sqlite3.connect(str(r1_dir / "local.db"))
            r1_conn.executescript(engine.LOCAL_SCHEMA_SQL)
            ts1 = "2026-12-15T00:00:00Z"
            r1_conn.execute(
                "INSERT INTO local_meta(key, value) VALUES ('schema_version', '2')"
            )
            r1_conn.execute(
                "INSERT INTO local_entries(rowid, id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                "VALUES (1, 'a', 'logbook', 'A', '', 'body a', 'logbook', '', '', '', ?, ?, 1), "
                "(2, 'b', 'logbook', 'B', '', 'body b', 'logbook', '', '', '', ?, ?, 1)",
                (ts1, ts1, ts1, ts1),
            )
            # Simulate ae07b4f FTS allocation: 'b' at rowid 2, 'a' updated -> FTS rowid 3 while entry 'a' kept rowid 1.
            r1_conn.execute(
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) VALUES "
                "(2, 'B', '', '', 'logbook', 'body b', 'b'), "
                "(3, 'A', '', '', 'logbook', 'body a', 'a')"
            )
            r1_conn.commit()
            r1_conn.close()
            r1_env = _isolated_env(tmp_path / "h3", {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(r1_dir)})
            self.assertEqual(run_cli(ENGINE, ["log", "add", "--id", "c", "--title", "C", "--body", "body c"], env=r1_env).returncode, 0)
            self.assertEqual(run_cli(ENGINE, ["log", "add", "--id", "a", "--title", "A2", "--body", "body a2"], env=r1_env).returncode, 0)
            r1_chk = sqlite3.connect(str(r1_dir / "local.db"))
            try:
                self.assertEqual(r1_chk.execute("SELECT value FROM local_meta WHERE key='fts_rowid_synced'").fetchone()[0], "1")
                self.assertEqual(
                    r1_chk.execute("SELECT rowid, entry_id FROM local_fts ORDER BY rowid").fetchall(),
                    r1_chk.execute("SELECT rowid, id FROM local_entries WHERE active=1 ORDER BY rowid").fetchall(),
                )
            finally:
                r1_chk.close()

            # F26: Migration succeeds when legacy DB has an entry with id='__migration_env_probe__'.
            p26_dir = tmp_path / "probe-id-f26"
            p26_dir.mkdir(mode=0o700)
            p26_conn = sqlite3.connect(str(p26_dir / "local.db"))
            p26_conn.executescript(
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "INSERT INTO local_entries VALUES ('__migration_env_probe__', 'device', 'User row', '', 'keep me', 'device', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1);"
            )
            p26_conn.commit()
            p26_conn.close()
            p26_env = _isolated_env(tmp_path / "h4", {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(p26_dir)})
            self.assertEqual(run_cli(ENGINE, ["env", "set", "--id", "e1", "--title", "Env", "--body", "ok"], env=p26_env).returncode, 0)
            self.assertIn("User row", run_cli(ENGINE, ["get", "local:__migration_env_probe__"], env=p26_env).stdout)

            # F4: Composite PK, extra column, and non-FTS5 regular local_fts table are rejected without flipping DELETE -> WAL.
            for bad_ddl in (
                (
                    "CREATE TABLE local_entries ("
                    "id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                    "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                    "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('', 'override', 'clone', 'note')), "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(id, title));"
                ),
                (
                    "CREATE TABLE local_entries ("
                    "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                    "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                    "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('', 'override', 'clone', 'note')), "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, extra_col TEXT);"
                ),
                engine.LOCAL_ENTRIES_SQL + "CREATE TABLE local_fts(title TEXT, entry_id TEXT);",
            ):
                bdir = tmp_path / f"bad-ddl-{abs(hash(bad_ddl))}"
                bdir.mkdir(mode=0o700)
                bc = sqlite3.connect(str(bdir / "local.db"))
                bc.executescript(bad_ddl)
                bc.commit()
                bc.close()
                benv = _isolated_env(tmp_path / "h5", {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(bdir)})
                self.assertNotEqual(run_cli(ENGINE, ["device", "set", "--id", "x", "--title", "X", "--body", "B"], env=benv).returncode, 0)
                chk_jm = sqlite3.connect(str(bdir / "local.db"))
                self.assertEqual(chk_jm.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                chk_jm.close()

            # F7 + G6 + F28: Symlinked/hardlinked local.lock & local.jsonl, writable dir, symlinked ancestor, and clean CLI error exit.
            sec_tgt = tmp_path / "secret-link-target"
            sec_tgt.write_text("orig", encoding="utf-8")
            for mode_case in ("sym-lock", "hl-lock", "sym-jsonl", "hl-jsonl", "writable-dir", "sym-parent"):
                cdir = tmp_path / f"f7-{mode_case}"
                if mode_case == "sym-parent":
                    p_sym = tmp_path / "sym-anc"
                    p_real = tmp_path / "real-anc"
                    p_real.mkdir(mode=0o700)
                    p_sym.symlink_to(p_real)
                    cdir = p_sym / "sub"
                elif mode_case == "writable-dir":
                    cdir.mkdir(mode=0o770)
                    os.chmod(cdir, 0o770)
                else:
                    cdir.mkdir(mode=0o700)
                    if mode_case == "sym-lock":
                        (cdir / "local.lock").symlink_to(sec_tgt)
                    elif mode_case == "hl-lock":
                        (cdir / "local.lock").hardlink_to(sec_tgt)
                    elif mode_case == "sym-jsonl":
                        (cdir / "local.jsonl").symlink_to(sec_tgt)
                    elif mode_case == "hl-jsonl":
                        (cdir / "local.jsonl").hardlink_to(sec_tgt)
                f7_env = _isolated_env(tmp_path / "h6", {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(cdir)})
                for argv in (
                    ["override", "add", "--id", "x", "--title", "T", "--supersedes", "s", "--body", "b"],
                    ["log", "add", "--id", "x", "--title", "T", "--body", "b"],
                    ["device", "set", "--id", "x", "--title", "T", "--body", "b"],
                    ["env", "set", "--id", "x", "--title", "T", "--body", "b"],
                    ["discover", "--save"],
                ):
                    res = run_cli(ENGINE, argv, env=f7_env)
                    self.assertNotEqual(res.returncode, 0, (mode_case, argv))
                    self.assertNotIn("Traceback", res.stderr, (mode_case, argv))
            self.assertEqual(sec_tgt.read_text(encoding="utf-8"), "orig")

            # F24 + F22: Registry upgrade adds pack_root and rejects aliased DB paths.
            old_reg = tmp_path / "old-reg" / "registry.db"
            old_reg.parent.mkdir(mode=0o700)
            orc = sqlite3.connect(str(old_reg))
            orc.execute(
                "CREATE TABLE packs ("
                "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                "repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '', "
                "expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
            )
            orc.commit()
            orc.close()
            reg_env = _isolated_env(
                tmp_path / "h7",
                {"OPINIONATED_UPSTREAM_DB": str(sep_db), "OPINIONATED_LOCAL_DIR": str(sn_dir), "OPINIONATED_REGISTRY_DB": str(old_reg)},
            )
            self.assertEqual(run_cli(ENGINE, ["register-pack"], env=reg_env).returncode, 0)
            rc_chk = sqlite3.connect(str(old_reg))
            self.assertIn("pack_root", {r[1] for r in rc_chk.execute("PRAGMA table_info(packs)").fetchall()})
            rc_chk.close()

            # Alias checks: upstream == local, registry == local, registry == upstream, upstream == local.db-wal.
            for bad_env in (
                {**reg_env, "OPINIONATED_UPSTREAM_DB": str(sn_dir / "local.db")},
                {**reg_env, "OPINIONATED_REGISTRY_DB": str(sn_dir / "local.db")},
                {**reg_env, "OPINIONATED_REGISTRY_DB": str(sep_db)},
                {**reg_env, "OPINIONATED_UPSTREAM_DB": str(sn_dir / "local.db-wal")},
            ):
                self.assertNotEqual(run_cli(ENGINE, ["register-pack"], env=bad_env).returncode, 0, bad_env)

            # F25 + F5 + F9 + F10 + F29 + G7: Rendered pack checks (F85: empty upstream_repo keeps update --check offline).
            out_pack = tmp_path / "r3-dist"
            pack = {**_sample_pack(), "pack_id": "py-r3", "upstream_repo": ""}
            render_pack.render_pack(
                pack, out_pack, build_db=True,
                corpus_path=sep_corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="d" * 40,
            )
            r3_cli = out_pack / "this-python-env" / "scripts" / "op-python"
            r3_home = tmp_path / "r3-home"
            (r3_home / ".local" / "bin").mkdir(parents=True)
            (r3_home / ".agents" / "skills").mkdir(parents=True)
            r3_up = tmp_path / "r3-up.db"
            r3_up.write_bytes((out_pack / "this-python-env" / "data" / "upstream.db").read_bytes())
            r3_ldir = tmp_path / "r3-local"
            r3_reg = tmp_path / "r3-reg" / "registry.db"
            r3_env = _isolated_env(r3_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r3_up),
                "OP_PYTHON_LOCAL_DIR": str(r3_ldir),
                "OPINIONATED_REGISTRY_DB": str(r3_reg),
            })
            self.assertEqual(subprocess.run(["bash", str(out_pack / "install.sh")], env=r3_env, capture_output=True, text=True, check=False).returncode, 0)

            # F9: update --check does NOT create local.db or local.lock when only local.jsonl exists.
            r3_ldir.mkdir(mode=0o700, exist_ok=True)
            (r3_ldir / "local.jsonl").write_text(
                json.dumps({"id": "chk-only", "kind": "device", "title": "Check", "body": "no-write"}) + "\n",
                encoding="utf-8",
            )
            with mock.patch("skillpack.engine.urllib.request.urlopen", side_effect=OSError("offline")):
                with mock.patch.dict(os.environ, r3_env, clear=True):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_pack / "this-python-env"):
                        st_upd_chk = engine.collect_status(check_upstream=True, include_local=False)
                        self.assertEqual(st_upd_chk["local"]["state"], "unchecked")
            r_upd_chk = run_cli(r3_cli, ["update", "--check", "--json"], env=r3_env)
            self.assertEqual(r_upd_chk.returncode, 0, r_upd_chk.stderr)
            self.assertFalse((r3_ldir / "local.db").exists())
            self.assertFalse((r3_ldir / "local.lock").exists())

            # F25: status reports degraded when upstream.db has schema_version='999' even with valid install links.
            bad_up = tmp_path / "bad-ver-up.db"
            bad_up.write_bytes(r3_up.read_bytes())
            buc = sqlite3.connect(str(bad_up))
            buc.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
            buc.commit()
            buc.close()
            st_bad_ver = json.loads(run_cli(r3_cli, ["status", "--json"], env={**r3_env, "OP_PYTHON_UPSTREAM_DB": str(bad_up)}).stdout)
            self.assertEqual(st_bad_ver["health"], "degraded")
            self.assertFalse(st_bad_ver["upstream"]["integrity_ok"])

            # F5: Metadata-only rerender preserves compatible build_config, and discards + warns on incompatible pack identity.
            render_pack.render_pack(
                {**pack, "invariants": ["Updated invariant."]}, out_pack, build_db=False,
                corpus_path=sep_corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT,
            )
            m_after = json.loads((out_pack / ".skillpack-manifest.json").read_text(encoding="utf-8"))
            self.assertIn("build_config", m_after)
            err_buf = []
            with mock.patch("sys.stderr") as mock_err:
                mock_err.write.side_effect = lambda s: err_buf.append(s)
                render_pack.render_pack(
                    {**pack, "pack_id": "different-pack"}, out_pack, build_db=False,
                    corpus_path=sep_corpus, categories_path=cats, skills_dirs=[skills_root],
                    pack_dir=REPO_ROOT,
                )
            self.assertIn("discarding incompatible build_config", "".join(err_buf))
            self.assertNotIn("build_config", json.loads((out_pack / ".skillpack-manifest.json").read_text(encoding="utf-8")))

            # Restore compatible build_config for update --apply staging rejection tests (G7 + F5 + F9 + F22).
            render_pack.render_pack(
                pack, out_pack, build_db=True,
                corpus_path=sep_corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="d" * 40,
            )
            r3_up.write_bytes((out_pack / "this-python-env" / "data" / "upstream.db").read_bytes())
            live_r3_sha = hashlib.sha256(r3_up.read_bytes()).hexdigest()

            # Aliased destination rejected by update --apply --json cleanly.
            self.assertEqual(run_cli(r3_cli, ["device", "set", "--id", "d1", "--title", "D1", "--body", "keep"], env=r3_env).returncode, 0)
            r_alias_upd = run_cli(
                r3_cli, ["update", "--apply", "--no-install", "--json"],
                env={**r3_env, "OP_PYTHON_UPSTREAM_DB": str(r3_ldir / "local.db")},
            )
            self.assertNotEqual(r_alias_upd.returncode, 0)
            self.assertFalse(json.loads(r_alias_upd.stdout)["ok"])

            # Incomplete staged schema, wrong pack_id, symlinked staging, and hardlinked staging rejected without overwriting live upstream.db (G7).
            bad_builder = out_pack / "build_upstream.py"
            orig_r3_builder_text = bad_builder.read_text(encoding="utf-8")
            try:
                bad_builder.write_text(
                    "import argparse, sqlite3\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    "c = sqlite3.connect(args.out)\n"
                    "c.executescript(\"CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT); "
                    "INSERT INTO meta VALUES ('schema_version','1'), ('pack_id','py-r3'); "
                    "CREATE TABLE problems(x INT); INSERT INTO problems VALUES (1); "
                    "CREATE TABLE skills(x INT); INSERT INTO skills VALUES (1);\")\n"
                    "c.commit(); c.close()\n",
                    encoding="utf-8",
                )
                r_inc = run_cli(r3_cli, ["update", "--apply", "--no-install", "--json"], env=r3_env)
                self.assertNotEqual(r_inc.returncode, 0)
                self.assertFalse(json.loads(r_inc.stdout)["ok"])
                self.assertEqual(hashlib.sha256(r3_up.read_bytes()).hexdigest(), live_r3_sha)

                # Wrong pack_id in valid full schema rejected cleanly (G7).
                bad_builder.write_text(
                    "import argparse, sqlite3, sys\n"
                    f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                    "from skillpack import build_upstream\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    f"build_upstream.build(None, None, args.out, skills_dirs=[{str(skills_root)!r}], "
                    "pack={'pack_id':'wrong-id','product':'wrong','display_name':'W',"
                    "'skill_name':'this-python-env','cli_name':'op-python','description':'d',"
                    "'invariants':['x'],'dispatch':[{'task':'T','command':'op-python context'}]})\n",
                    encoding="utf-8",
                )
                r_wrong_id = run_cli(r3_cli, ["update", "--apply", "--no-install", "--json"], env=r3_env)
                self.assertNotEqual(r_wrong_id.returncode, 0)
                wrong_payload = json.loads(r_wrong_id.stdout)
                self.assertFalse(wrong_payload["ok"])
                self.assertIn("pack_id", wrong_payload["error"])
                self.assertEqual(hashlib.sha256(r3_up.read_bytes()).hexdigest(), live_r3_sha)

                # Symlinked staging output rejected without publishing (G7).
                staged_target = tmp_path / "staged-symlink-target.db"
                staged_target.write_bytes(r3_up.read_bytes())
                bad_builder.write_text(
                    "import argparse, os\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    f"os.symlink({str(staged_target)!r}, args.out)\n",
                    encoding="utf-8",
                )
                r_sym_stage = run_cli(r3_cli, ["update", "--apply", "--no-install", "--json"], env=r3_env)
                self.assertNotEqual(r_sym_stage.returncode, 0)
                self.assertFalse(json.loads(r_sym_stage.stdout)["ok"])
                self.assertEqual(hashlib.sha256(r3_up.read_bytes()).hexdigest(), live_r3_sha)

                # Hardlinked staging output rejected without publishing (G7).
                hardlink_target = tmp_path / "staged-hardlink-target.db"
                hardlink_target.write_bytes(r3_up.read_bytes())
                bad_builder.write_text(
                    "import argparse, os\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    f"os.link({str(hardlink_target)!r}, args.out)\n",
                    encoding="utf-8",
                )
                r_hl_stage = run_cli(r3_cli, ["update", "--apply", "--no-install", "--json"], env=r3_env)
                self.assertNotEqual(r_hl_stage.returncode, 0)
                self.assertFalse(json.loads(r_hl_stage.stdout)["ok"])
                self.assertEqual(hashlib.sha256(r3_up.read_bytes()).hexdigest(), live_r3_sha)
            finally:
                bad_builder.write_text(orig_r3_builder_text, encoding="utf-8")

            # F9: Staging directory PermissionError returns clean structured JSON error instead of crashing.
            with mock.patch.dict(os.environ, r3_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_pack / "this-python-env"):
                    with mock.patch("skillpack.engine.tempfile.mkstemp", side_effect=PermissionError("denied")):
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm:
                                engine.cmd_update(
                                    engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                                )
                            self.assertNotEqual(cm.exception.code, 0)
                        self.assertFalse(json.loads("\n".join(buf))["ok"])

            # F10: Tracking remote / URL normalization rejects mismatched or substring-spoofed remotes.
            self.assertEqual(engine._extract_repo_slug_from_remote("https://github.com/example/py-r3.git"), "example/py-r3")
            self.assertEqual(engine._extract_repo_slug_from_remote("git@github.com:example/py-r3.git"), "example/py-r3")
            self.assertEqual(engine._extract_repo_slug_from_remote("https://evil.invalid/proxy/example/py-r3.git"), "")
            with mock.patch("skillpack.engine._check_safe_dir", return_value=None):
                with mock.patch(
                    "skillpack.engine._run_ro",
                    side_effect=["main", "origin", "refs/heads/main", "https://evil.invalid/proxy/example/py-r3.git", "https://evil.invalid/proxy/example/py-r3.git"],
                ):
                    with self.assertRaises(ValueError):
                        engine._verify_pull_checkout(tmp_path, "example/py-r3")
                with self.assertRaises(ValueError):
                    engine._verify_pull_checkout(tmp_path, "")

            # F29: Snapshot digest and counts come from the same backup snapshot.
            sha_snap, cnt_snap = engine._sqlite_snapshot_and_counts(r3_ldir / "local.db")
            self.assertEqual(len(sha_snap), 64)
            self.assertEqual(cnt_snap["device"], 2)

    def test_round4_convergence_parity_and_cross_pack_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack_schema = json.loads((REPO_ROOT / "schema" / "skill-pack.schema.json").read_text(encoding="utf-8"))

            # UI F26: Unified 1..128 pack_id contract across schema, validate_pack, derive_pack_id, and engine.
            id_128 = "a" * 128
            id_129 = "a" * 129
            p_128 = {**_sample_pack(), "pack_id": id_128}
            p_129 = {**_sample_pack(), "pack_id": id_129}
            self.assertTrue(_validate_against_schema(p_128, pack_schema))
            self.assertFalse(_validate_against_schema(p_129, pack_schema))
            build_upstream.validate_pack(p_128)
            with self.assertRaises(ValueError):
                build_upstream.validate_pack(p_129)
            derived = build_upstream.derive_pack_id({**_sample_pack(), "product": "prod-" + ("x" * 140)})
            self.assertLessEqual(len(derived), 128)
            self.assertRegex(derived, r"^[a-z0-9][a-z0-9-]{0,127}$")
            with self.assertRaises(ValueError):
                engine._resolve_pack_info({"pack_id": id_129})

            # Core F4a/b/c: ANALYZE sqlite_stat1/sqlite_stat4 allowed; local_meta UNIQUE and local_entries_new rejected.
            an_dir = tmp_path / "analyze-ok"
            an_env = _isolated_env(tmp_path / "ha", {"OPINIONATED_LOCAL_DIR": str(an_dir)})
            up_db = tmp_path / "up.db"
            build_upstream.build(corpus, cats, up_db, skills_dirs=[skills_root], pack=_sample_pack())
            an_env["OPINIONATED_UPSTREAM_DB"] = str(up_db)
            self.assertEqual(run_cli(ENGINE, ["device", "set", "--id", "d1", "--title", "D", "--body", "b"], env=an_env).returncode, 0)
            ac = sqlite3.connect(str(an_dir / "local.db"))
            ac.execute("ANALYZE")
            ac.commit()
            ac.close()
            self.assertEqual(run_cli(ENGINE, ["get", "local:d1"], env=an_env).returncode, 0)

            uniq_dir = tmp_path / "meta-unique-f4a"
            uniq_dir.mkdir(mode=0o700)
            uc = sqlite3.connect(str(uniq_dir / "local.db"))
            uc.executescript(
                "CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL UNIQUE);"
                + engine.LOCAL_ENTRIES_SQL
                + "INSERT INTO local_meta VALUES ('schema_version', '2');"
            )
            uc.commit()
            uc.close()
            self.assertNotEqual(
                run_cli(ENGINE, ["device", "set", "--id", "x", "--title", "X", "--body", "B"], env={**an_env, "OPINIONATED_LOCAL_DIR": str(uniq_dir)}).returncode,
                0,
            )

            col_dir = tmp_path / "entries-new-f4c"
            col_dir.mkdir(mode=0o700)
            cc = sqlite3.connect(str(col_dir / "local.db"))
            cc.executescript(
                "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override','device','logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "CREATE TABLE local_entries_new (keep_data TEXT);"
                "INSERT INTO local_entries_new VALUES ('precious');"
            )
            cc.commit()
            cc.close()
            self.assertNotEqual(
                run_cli(ENGINE, ["env", "set", "--id", "e1", "--title", "E", "--body", "B"], env={**an_env, "OPINIONATED_LOCAL_DIR": str(col_dir)}).returncode,
                0,
            )
            cc2 = sqlite3.connect(str(col_dir / "local.db"))
            self.assertEqual(cc2.execute("SELECT keep_data FROM local_entries_new").fetchone()[0], "precious")
            cc2.close()

            # Core F30: Registry rejects non-registry DB (e.g. local_entries) before setting WAL or creating packs.
            bad_reg = tmp_path / "nonreg.db"
            brc = sqlite3.connect(str(bad_reg))
            brc.executescript(engine.LOCAL_SCHEMA_SQL)
            brc.commit()
            brc.close()
            self.assertNotEqual(run_cli(ENGINE, ["register-pack", "--registry", str(bad_reg)], env=an_env).returncode, 0)
            brc2 = sqlite3.connect(str(bad_reg))
            self.assertIsNone(brc2.execute("SELECT 1 FROM sqlite_master WHERE name='packs'").fetchone())
            self.assertEqual(brc2.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            brc2.close()

            # Core F2 + G9: Unmarked Round 2 6458d64-style local.db (12 cols, populated, no storage_mode/imported_jsonl_sha256) refuses JSONL replay.
            r2_dir = tmp_path / "round2-unmarked-g9"
            r2_dir.mkdir(mode=0o700)
            r2c = sqlite3.connect(str(r2_dir / "local.db"))
            r2c.executescript(engine.LOCAL_SCHEMA_SQL)
            r2c.execute("INSERT INTO local_meta VALUES ('schema_version', '2')")
            r2c.execute(
                "INSERT INTO local_entries VALUES ('a', 'override', 'Round2 New', '', 'new body', 'override', 'pip', '', 'override', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 0)"
            )
            r2c.commit()
            r2c.close()
            (r2_dir / "local.jsonl").write_text(
                json.dumps({"id": "a", "kind": "override", "title": "Old JSONL", "body": "old body", "supersedes": "pip", "active": True}) + "\n",
                encoding="utf-8",
            )
            r2_env = {**an_env, "OPINIONATED_LOCAL_DIR": str(r2_dir)}
            r_g9 = run_cli(ENGINE, ["get", "local:a"], env=r2_env)
            self.assertEqual(r_g9.returncode, 0, r_g9.stderr)
            self.assertIn("ignoring legacy local.jsonl", r_g9.stderr)
            self.assertIn("Round2 New", r_g9.stdout)
            self.assertIn("[ARCHIVED]", r_g9.stdout)
            self.assertNotIn("Old JSONL", r_g9.stdout)
            r2c2 = sqlite3.connect(str(r2_dir / "local.db"))
            self.assertEqual(r2c2.execute("SELECT value FROM local_meta WHERE key='storage_mode'").fetchone()[0], "sqlite")
            r2c2.close()

            # Core F27: cmd_local edit preserves unchanged body/summary whitespace verbatim.
            ws_dir = tmp_path / "ws-edit"
            ws_env = {**an_env, "OPINIONATED_LOCAL_DIR": str(ws_dir)}
            engine.upsert_local_records(
                [{"id": "ws-1", "kind": "device", "title": "Orig", "summary": "  sum  ", "body": "  x\n   y  "}],
                ldir=ws_dir,
                preserve_verbatim=True,
            ) if "preserve_verbatim" in engine.upsert_local_records.__code__.co_varnames else None
            # Seed indented body via legacy JSONL migration then edit only --title.
            (ws_dir / "local.db").unlink(missing_ok=True)
            ws_dir.mkdir(exist_ok=True)
            (ws_dir / "local.jsonl").write_text(
                json.dumps({"id": "ws-1", "kind": "device", "title": "Orig", "summary": "  keep sum  ", "body": "  x\n   y  "}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(run_cli(ENGINE, ["local", "edit", "ws-1", "--title", "New Title"], env=ws_env).returncode, 0)
            wsc = sqlite3.connect(str(ws_dir / "local.db"))
            ws_row = wsc.execute("SELECT title, summary, body FROM local_entries WHERE id='ws-1'").fetchone()
            wsc.close()
            self.assertEqual(ws_row, ("New Title", "  keep sum  ", "  x\n   y  "))

            # Core F5: Upstream validation catches missing supporting columns (problem_sources.url) and FTS count mismatch.
            bad_cols_up = tmp_path / "bad-cols-up.db"
            bad_cols_up.write_bytes(up_db.read_bytes())
            bc_up = sqlite3.connect(str(bad_cols_up))
            bc_up.execute("ALTER TABLE problem_sources RENAME COLUMN url TO other")
            bc_up.commit()
            bc_up.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(bad_cols_up, require_full_schema=True)

            bad_fts_up = tmp_path / "bad-fts-up.db"
            bad_fts_up.write_bytes(up_db.read_bytes())
            bf_up = sqlite3.connect(str(bad_fts_up))
            bf_up.execute("DELETE FROM problems_fts")
            bf_up.commit()
            bf_up.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(bad_fts_up, require_full_schema=True)

            # Core F7: PRAGMA database_list identity check rejects mismatched backing path/inode.
            with engine._open_safe_dir_fd(an_dir, create=False) as dfd:
                mc = sqlite3.connect(":memory:")
                with self.assertRaises(OSError):
                    engine._verify_sqlite_conn_identity(mc, dfd, an_dir, "local.db", schema_name="main")
                mc.close()

            # Core F22 + F24 + F31 + F9 + F10: Cross-pack alias checks, pack_root recovery, unified repo_dir, manifest validation, github.com+main pull checks.
            out_pack = tmp_path / "r4-dist"
            pack_r4 = {**_sample_pack(), "pack_id": "py-r4", "upstream_repo": "example/py-r4"}
            render_pack.render_pack(
                pack_r4, out_pack, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="e" * 40,
            )
            r4_cli = out_pack / "this-python-env" / "scripts" / "op-python"
            r4_home = tmp_path / "r4-home"
            (r4_home / ".local" / "bin").mkdir(parents=True)
            (r4_home / ".agents" / "skills").mkdir(parents=True)
            r4_up = tmp_path / "r4-up.db"
            r4_up.write_bytes((out_pack / "this-python-env" / "data" / "upstream.db").read_bytes())
            r4_ldir = tmp_path / "r4-local"
            r4_reg = tmp_path / "r4-reg" / "registry.db"
            r4_env = _isolated_env(r4_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r4_up),
                "OP_PYTHON_LOCAL_DIR": str(r4_ldir),
                "OPINIONATED_REGISTRY_DB": str(r4_reg),
            })
            # Register another pack whose local_db we will try to overwrite via OP_PYTHON_UPSTREAM_DB.
            other_local_dir = tmp_path / "other-pack-local"
            other_local_dir.mkdir(mode=0o700)
            other_local_db = other_local_dir / "local.db"
            other_local_db.write_bytes((an_dir / "local.db").read_bytes())
            other_up = tmp_path / "other-up.db"
            other_up.write_bytes(up_db.read_bytes())
            ouc = sqlite3.connect(str(other_up))
            ouc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('pack_id', 'other-pack')")
            ouc.commit()
            ouc.close()
            engine.register_pack(
                pack_id="other-pack", name="Other", upstream_db=other_up, local_db=other_local_db,
                cli_path=r4_cli, pack_root=out_pack, reg_path=r4_reg,
            )
            r_xpack = run_cli(
                r4_cli, ["update", "--apply", "--no-install", "--json"],
                env={**r4_env, "OP_PYTHON_UPSTREAM_DB": str(other_local_db)},
            )
            self.assertNotEqual(r_xpack.returncode, 0)
            self.assertFalse(json.loads(r_xpack.stdout)["ok"])
            r_xjsonl = run_cli(
                r4_cli, ["update", "--apply", "--no-install", "--json"],
                env={**r4_env, "OP_PYTHON_UPSTREAM_DB": str(other_local_dir / "local.jsonl")},
            )
            self.assertNotEqual(r_xjsonl.returncode, 0)
            self.assertFalse(json.loads(r_xjsonl.stdout)["ok"])

            # Core F24: Upgrade existing row lacking pack_root recovers pack_root from absolute cli_path matching upstream.db.
            upg_reg = tmp_path / "upg-reg" / "registry.db"
            upg_reg.parent.mkdir(mode=0o700)
            urc = sqlite3.connect(str(upg_reg))
            urc.execute(
                "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                "repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
            )
            urc.execute(
                "INSERT INTO packs VALUES ('legacy-pack','Legacy','',?,?,?,?,?,?,?)",
                (str(out_pack / "this-python-env" / "data" / "upstream.db"), str(other_local_db), str(r4_cli), "", "", "this-python-env", "2026-01-01T00:00:00Z"),
            )
            urc.commit()
            urc.close()
            self.assertEqual(run_cli(r4_cli, ["register-pack", "--registry", str(upg_reg)], env=r4_env).returncode, 0)
            urc2 = sqlite3.connect(str(upg_reg))
            self.assertEqual(
                urc2.execute("SELECT pack_root FROM packs WHERE id='legacy-pack'").fetchone()[0],
                os.path.abspath(str(out_pack)),
            )
            urc2.close()

            # Core F31: collect_status resolves the same repo_dir as register_pack for an out-of-checkout rendered pack.
            with mock.patch.dict(os.environ, r4_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_pack / "this-python-env"):
                    st_r4 = engine.collect_status(check_upstream=False, include_local=False)
                    self.assertEqual(os.path.abspath(st_r4["update"]["repo_dir"]), os.path.abspath(str(REPO_ROOT)))

            # Core F10: Remote URL check requires github.com host and tracking branch must be <remote>/main.
            self.assertEqual(engine._extract_repo_slug_from_remote("https://mirror.invalid/example/py-r4.git"), "")
            with mock.patch("skillpack.engine._check_safe_dir", return_value=None):
                with mock.patch(
                    "skillpack.engine._run_ro",
                    side_effect=["main", "origin", "refs/heads/other", "git@github.com:example/py-r4.git", "git@github.com:example/py-r4.git"],
                ):
                    with self.assertRaises(ValueError):
                        engine._verify_pull_checkout(tmp_path, "example/py-r4")
                with mock.patch(
                    "skillpack.engine._run_ro",
                    side_effect=["main", "origin", "refs/heads/main", "https://mirror.invalid/example/py-r4.git", "https://mirror.invalid/example/py-r4.git"],
                ):
                    with self.assertRaises(ValueError):
                        engine._verify_pull_checkout(tmp_path, "example/py-r4")

            # Core F9: Non-string manifest build_config.pack_dir returns clean structured JSON error on --json.
            mpath = out_pack / ".skillpack-manifest.json"
            orig_m = mpath.read_text(encoding="utf-8")
            bad_m = json.loads(orig_m)
            bad_m["build_config"]["pack_dir"] = 42
            mpath.write_text(json.dumps(bad_m), encoding="utf-8")
            try:
                r_bad_m = run_cli(r4_cli, ["update", "--apply", "--no-install", "--json"], env=r4_env)
                self.assertNotEqual(r_bad_m.returncode, 0)
                self.assertFalse(json.loads(r_bad_m.stdout)["ok"])
                self.assertNotIn("Traceback", r_bad_m.stderr)
            finally:
                mpath.write_text(orig_m, encoding="utf-8")

    def test_round5_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            up_db = tmp_path / "upstream.db"
            pack_cfg = {**_sample_pack(), "pack_id": "py-r5", "upstream_repo": "example/py-r5"}
            build_upstream.build(
                corpus, cats, up_db, skills_dirs=[skills_root], pack=pack_cfg, git_commit="a" * 40
            )
            home_dir = tmp_path / "home"
            home_dir.mkdir()
            base_env = _isolated_env(home_dir, {"OPINIONATED_UPSTREAM_DB": str(up_db)})

            # Core F2 + G9: Historical main -> Round 2 (retaining jsonl_size/jsonl_mtime_ns) -> Round 5 ignores stale JSONL.
            r2_hist_dir = tmp_path / "hist-r2"
            r2_hist_dir.mkdir(mode=0o700)
            r2h = sqlite3.connect(str(r2_hist_dir / "local.db"))
            r2h.executescript(engine.LOCAL_SCHEMA_SQL)
            r2h.execute("INSERT INTO local_meta VALUES ('schema_version', '2')")
            r2h.execute("INSERT INTO local_meta VALUES ('jsonl_size', '128')")
            r2h.execute("INSERT INTO local_meta VALUES ('jsonl_mtime_ns', '1700000000000000000')")
            r2h.execute(
                "INSERT INTO local_entries VALUES ('a', 'override', 'Round2 New', '', 'new body', 'override', 'pip', '', 'override', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 0)"
            )
            r2h.commit()
            r2h.close()
            (r2_hist_dir / "local.jsonl").write_text(
                json.dumps({"id": "a", "kind": "override", "title": "Old JSONL", "body": "old body", "supersedes": "pip", "active": True}) + "\n",
                encoding="utf-8",
            )
            r_hist = run_cli(ENGINE, ["get", "local:a"], env={**base_env, "OPINIONATED_LOCAL_DIR": str(r2_hist_dir)})
            self.assertEqual(r_hist.returncode, 0, r_hist.stderr)
            self.assertIn("ignoring legacy local.jsonl", r_hist.stderr)
            self.assertIn("Round2 New", r_hist.stdout)
            self.assertIn("[ARCHIVED]", r_hist.stdout)
            self.assertNotIn("Old JSONL", r_hist.stdout)
            r2h2 = sqlite3.connect(str(r2_hist_dir / "local.db"))
            self.assertEqual(r2h2.execute("SELECT value FROM local_meta WHERE key='storage_mode'").fetchone()[0], "sqlite")
            self.assertEqual(r2h2.execute("SELECT active FROM local_entries WHERE id='a'").fetchone()[0], 0)
            r2h2.close()

            # Core F4a: Unique index on local_meta(value) with allowed index name is rejected without deleting metadata.
            for idx_name, idx_create in (
                ("idx_local_source_slug", "CREATE UNIQUE INDEX idx_local_source_slug ON local_meta(value)"),
                ("idx_local_kind_active", "CREATE UNIQUE INDEX idx_local_kind_active ON local_meta(value)"),
            ):
                bad_idx_dir = tmp_path / f"bad-{idx_name}"
                bad_idx_dir.mkdir(mode=0o700)
                bad_idx_db = bad_idx_dir / "local.db"
                bic = sqlite3.connect(str(bad_idx_db))
                bic.executescript(engine.LOCAL_SCHEMA_SQL)
                bic.execute("INSERT INTO local_meta VALUES ('schema_version', '2'), ('precious', '1')")
                bic.execute(f"DROP INDEX {idx_name}")
                bic.execute(idx_create)
                bic.commit()
                bic.close()
                st_idx, _, _ = engine._inspect_local_db_detail(bad_idx_db)
                self.assertEqual(st_idx, "invalid")
                r_bad_idx = run_cli(
                    ENGINE,
                    ["device", "set", "--id", "d1", "--title", "D", "--body", "B"],
                    env={**base_env, "OPINIONATED_LOCAL_DIR": str(bad_idx_dir)},
                )
                self.assertNotEqual(r_bad_idx.returncode, 0)
                bic2 = sqlite3.connect(str(bad_idx_db))
                self.assertEqual(bic2.execute("SELECT value FROM local_meta WHERE key='precious'").fetchone()[0], "1")
                bic2.close()

            # UI F33 defense: unexpected 'prefs' table in local.db or registry.db is rejected cleanly.
            prefs_dir = tmp_path / "prefs-local"
            prefs_dir.mkdir(mode=0o700)
            plc = sqlite3.connect(str(prefs_dir / "local.db"))
            plc.executescript(engine.LOCAL_SCHEMA_SQL + "\nCREATE TABLE prefs(k TEXT PRIMARY KEY, v TEXT);")
            plc.commit()
            plc.close()
            self.assertEqual(engine._inspect_local_db_detail(prefs_dir / "local.db")[0], "invalid")

            # Core F5 + F9: Non-virtual problems_fts, mismatched FTS problem_id/counts, and BLOB metadata rejected.
            ord_up = tmp_path / "ord-fts-up.db"
            ord_up.write_bytes(up_db.read_bytes())
            oc = sqlite3.connect(str(ord_up))
            oc.execute("DROP TABLE problems_fts")
            oc.execute("CREATE TABLE problems_fts (symptom TEXT, title TEXT, cause TEXT, fix TEXT, tags TEXT, problem_id INTEGER)")
            oc.execute("INSERT INTO problems_fts SELECT symptom, title, cause, fix, '', id FROM problems")
            oc.commit()
            oc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(ord_up, require_full_schema=full_flag)

            orphan_up = tmp_path / "orphan-fts-up.db"
            orphan_up.write_bytes(up_db.read_bytes())
            orc = sqlite3.connect(str(orphan_up))
            orc.execute("UPDATE problems_fts SET problem_id = problem_id + 9999")
            orc.commit()
            orc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(orphan_up, require_full_schema=full_flag)

            blob_up = tmp_path / "blob-meta-up.db"
            blob_up.write_bytes(up_db.read_bytes())
            bmc = sqlite3.connect(str(blob_up))
            bmc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('git_commit', X'deadbeef')")
            bmc.commit()
            bmc.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(blob_up, require_full_schema=True)
            r_blob_st = run_cli(ENGINE, ["status", "--json"], env={**base_env, "OPINIONATED_UPSTREAM_DB": str(blob_up)})
            self.assertEqual(r_blob_st.returncode, 0, r_blob_st.stderr)
            blob_payload = json.loads(r_blob_st.stdout)
            self.assertEqual(blob_payload["health"], "degraded")
            self.assertFalse(blob_payload["upstream"]["integrity_ok"])

            # Core F7: File-backed read-only SQLite connection swapped on disk (preserving pathname) fails /proc/self/fd identity check.
            swap_dir = tmp_path / "swap-f7"
            swap_dir.mkdir(mode=0o700)
            swap_db = swap_dir / "local.db"
            sc1 = sqlite3.connect(str(swap_db))
            sc1.executescript(engine.LOCAL_SCHEMA_SQL)
            sc1.commit()
            sc1.close()
            swap_ro_conn = sqlite3.connect(f"{swap_db.resolve().as_uri()}?mode=ro", uri=True)
            swap_ro_conn.execute("SELECT count(*) FROM local_entries").fetchall()
            swap_db_new = swap_dir / "local_new.db"
            sc2 = sqlite3.connect(str(swap_db_new))
            sc2.executescript(engine.LOCAL_SCHEMA_SQL)
            sc2.commit()
            sc2.close()
            os.replace(swap_db_new, swap_db)
            try:
                with engine._open_safe_dir_fd(swap_dir, create=False) as dfd:
                    with self.assertRaises(OSError):
                        engine._verify_sqlite_conn_identity(swap_ro_conn, dfd, swap_dir, "local.db", schema_name="main")
            finally:
                swap_ro_conn.close()

            # Core F10 + F35: Custom fetch refspec mismatch rejected in real git repo; URL credentials redacted from errors.
            git_work = tmp_path / "git-f10"
            git_work.mkdir(mode=0o700)
            subprocess.run(["git", "-C", str(git_work), "init", "-b", "main"], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(git_work), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(["git", "-C", str(git_work), "config", "user.name", "T"], check=True)
            (git_work / "README.md").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(git_work), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(git_work), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["git", "-C", str(git_work), "remote", "add", "origin", "https://github.com/example/py-r5.git"], check=True)
            subprocess.run(["git", "-C", str(git_work), "remote", "add", "review", "https://user:s3cr3t@mirror.invalid/example/py-r5.git"], check=True)
            subprocess.run(["git", "-C", str(git_work), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
            subprocess.run(["git", "-C", str(git_work), "config", "branch.main.remote", "review"], check=True)
            subprocess.run(["git", "-C", str(git_work), "config", "branch.main.merge", "refs/heads/main"], check=True)
            with self.assertRaises(ValueError) as cm_cred:
                engine._verify_pull_checkout(git_work, "example/py-r5")
            self.assertNotIn("s3cr3t", str(cm_cred.exception))
            subprocess.run(["git", "-C", str(git_work), "config", "branch.main.remote", "origin"], check=True)
            subprocess.run(["git", "-C", str(git_work), "config", "branch.main.merge", "refs/heads/other"], check=True)
            with self.assertRaises(ValueError):
                engine._verify_pull_checkout(git_work, "example/py-r5")
            subprocess.run(["git", "-C", str(git_work), "config", "branch.main.merge", "refs/heads/main"], check=True)
            self.assertEqual(engine._verify_pull_checkout(git_work, "example/py-r5"), ("origin", "refs/heads/main"))

            # Core F34 + F32 + F22 + F27: Self-contained rendered pack outside any git checkout, single pack_id parity, legacy upstream protection, verbatim edit.
            non_git_src = tmp_path / "src-no-git"
            non_git_src.mkdir()
            rendered_r5 = tmp_path / "dist-r5"
            render_pack.render_pack(
                pack_cfg,
                rendered_r5,
                build_db=True,
                corpus_path=corpus,
                categories_path=cats,
                skills_dirs=[skills_root],
                pack_dir=non_git_src,
                git_commit="b" * 40,
            )
            self.assertTrue((rendered_r5 / "build_upstream.py").is_file())
            self.assertEqual(
                (rendered_r5 / "build_upstream.py").read_text(encoding="utf-8"),
                (REPO_ROOT / "skillpack" / "build_upstream.py").read_text(encoding="utf-8"),
            )
            r5_cli = rendered_r5 / "this-python-env" / "scripts" / "op-python"
            r5_home = tmp_path / "r5-home"
            (r5_home / ".local" / "bin").mkdir(parents=True)
            (r5_home / ".agents" / "skills").mkdir(parents=True)
            r5_ldir = tmp_path / "r5-local"
            r5_reg = tmp_path / "r5-reg" / "registry.db"
            r5_up = rendered_r5 / "this-python-env" / "data" / "upstream.db"
            r5_env = _isolated_env(r5_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r5_up),
                "OP_PYTHON_LOCAL_DIR": str(r5_ldir),
                "OPINIONATED_REGISTRY_DB": str(r5_reg),
            })
            r_standalone = run_cli(r5_cli, ["update", "--apply", "--no-install", "--json"], env=r5_env)
            self.assertEqual(r_standalone.returncode, 0, r_standalone.stdout + r_standalone.stderr)
            self.assertTrue(json.loads(r_standalone.stdout)["ok"])

            # Core F32: register-pack rejects mismatched --id and rejects second pack aliasing same local.db/upstream.db.
            self.assertEqual(run_cli(r5_cli, ["register-pack"], env=r5_env).returncode, 0)
            r_bad_reg_id = run_cli(r5_cli, ["register-pack", "--id", "wrong-alias"], env=r5_env)
            self.assertNotEqual(r_bad_reg_id.returncode, 0)
            other_pack_up = tmp_path / "other-r5-up.db"
            build_upstream.build(
                corpus, cats, other_pack_up, skills_dirs=[skills_root],
                pack={**pack_cfg, "pack_id": "other-r5"}, git_commit="c" * 40,
            )
            with self.assertRaises(ValueError):
                engine.register_pack(
                    pack_id="other-r5", name="Other R5", upstream_db=other_pack_up,
                    local_db=r5_ldir / "local.db", cli_path=r5_cli, pack_root=rendered_r5, reg_path=r5_reg,
                )

            # Core F22: update --apply refuses to overwrite another pack's registered upstream_db OR an unregistered legacy main upstream.db.
            other_r5_ldir = tmp_path / "other-r5-local"
            other_r5_ldir.mkdir(mode=0o700)
            engine.register_pack(
                pack_id="other-r5", name="Other R5", upstream_db=other_pack_up,
                local_db=other_r5_ldir / "local.db", cli_path=r5_cli, pack_root=rendered_r5, reg_path=r5_reg,
            )
            r_f22_reg = run_cli(
                r5_cli, ["update", "--apply", "--no-install", "--json"],
                env={**r5_env, "OP_PYTHON_UPSTREAM_DB": str(other_pack_up)},
            )
            self.assertNotEqual(r_f22_reg.returncode, 0)
            self.assertFalse(json.loads(r_f22_reg.stdout)["ok"])

            legacy_other_up = tmp_path / "legacy-other-up.db"
            legacy_other_up.write_bytes(up_db.read_bytes())
            luc = sqlite3.connect(str(legacy_other_up))
            luc.execute("DELETE FROM meta WHERE key='pack_id'")
            luc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('product', 'other-prod'), ('skill_name', 'other-skill'), ('cli_name', 'other-cli')")
            luc.commit()
            luc.close()
            r_f22_leg = run_cli(
                r5_cli, ["update", "--apply", "--no-install", "--json"],
                env={**r5_env, "OP_PYTHON_UPSTREAM_DB": str(legacy_other_up)},
            )
            self.assertNotEqual(r_f22_leg.returncode, 0)
            self.assertFalse(json.loads(r_f22_leg.stdout)["ok"])

            # Core F27: body-only edit preserves title, summary, supersedes, and empty/raw tags verbatim.
            ed_dir = tmp_path / "f27-body-edit"
            ed_dir.mkdir(mode=0o700)
            (ed_dir / "local.jsonl").write_text(
                json.dumps({
                    "id": "e27", "kind": "device", "title": "  heading  ",
                    "summary": "  sum  ", "supersedes": "  before  ", "tags": "", "body": "old body",
                }) + "\n",
                encoding="utf-8",
            )
            ed_env = {**r5_env, "OP_PYTHON_LOCAL_DIR": str(ed_dir), "OPINIONATED_LOCAL_DIR": str(ed_dir)}
            self.assertEqual(run_cli(r5_cli, ["local", "edit", "e27", "--body", "new body"], env=ed_env).returncode, 0)
            edc = sqlite3.connect(str(ed_dir / "local.db"))
            ed_row = edc.execute("SELECT title, summary, supersedes, tags, body FROM local_entries WHERE id='e27'").fetchone()
            edc.close()
            self.assertEqual(ed_row, ("  heading  ", "  sum  ", "  before  ", "", "new body"))

    def test_round6_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            up_db = tmp_path / "upstream.db"
            pack_cfg = {**_sample_pack(), "pack_id": "py-r6", "upstream_repo": "example/py-r6"}
            build_upstream.build(
                corpus, cats, up_db, skills_dirs=[skills_root], pack=pack_cfg, git_commit="a" * 40
            )
            home_dir = tmp_path / "home"
            home_dir.mkdir()
            base_env = _isolated_env(home_dir, {"OPINIONATED_UPSTREAM_DB": str(up_db)})

            # Core F36: Reject mixed-role upstream databases containing local, registry, prefs, views, or triggers.
            for extra_label, extra_sql in (
                ("local", engine.LOCAL_SCHEMA_SQL),
                ("registry", engine.REGISTRY_SCHEMA_SQL),
                ("prefs", "CREATE TABLE prefs(k TEXT PRIMARY KEY, v TEXT);"),
                ("view", "CREATE VIEW extra_v AS SELECT 1;"),
                ("trigger", "CREATE TRIGGER extra_tr AFTER INSERT ON meta BEGIN SELECT 1; END;"),
            ):
                mixed_up = tmp_path / f"mixed-{extra_label}.db"
                mixed_up.write_bytes(up_db.read_bytes())
                mc = sqlite3.connect(str(mixed_up))
                mc.executescript(extra_sql)
                mc.commit()
                mc.close()
                for full_flag in (False, True):
                    with self.assertRaises(sqlite3.DatabaseError, msg=extra_label):
                        engine._read_upstream_meta_validated(mixed_up, require_full_schema=full_flag)

            out_r6 = tmp_path / "dist-r6"
            render_pack.render_pack(
                pack_cfg, out_r6, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            r6_cli = out_r6 / "this-python-env" / "scripts" / "op-python"
            r6_home = tmp_path / "r6-home"
            (r6_home / ".local" / "bin").mkdir(parents=True)
            (r6_home / ".agents" / "skills").mkdir(parents=True)
            r6_ldir = tmp_path / "r6-local"
            r6_reg = tmp_path / "r6-reg" / "registry.db"
            r6_up = tmp_path / "r6-live-up.db"
            r6_up.write_bytes((out_r6 / "this-python-env" / "data" / "upstream.db").read_bytes())
            r6_env = _isolated_env(r6_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r6_up),
                "OP_PYTHON_LOCAL_DIR": str(r6_ldir),
                "OPINIONATED_REGISTRY_DB": str(r6_reg),
            })

            # F36 update --apply refuses replacing an upstream DB that holds local_entries or prefs.
            r6_mixed_target = tmp_path / "r6-mixed-target.db"
            r6_mixed_target.write_bytes(r6_up.read_bytes())
            rmc = sqlite3.connect(str(r6_mixed_target))
            rmc.executescript(engine.LOCAL_SCHEMA_SQL)
            rmc.execute(
                "INSERT INTO local_entries VALUES ('keep', 'override', 'Keep', '', 'body', 'override', 'pip', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
            )
            rmc.commit()
            rmc.close()
            r6_mixed_sha = hashlib.sha256(r6_mixed_target.read_bytes()).hexdigest()
            r_f36_upd = run_cli(
                r6_cli, ["update", "--apply", "--no-install", "--json"],
                env={**r6_env, "OP_PYTHON_UPSTREAM_DB": str(r6_mixed_target)},
            )
            self.assertNotEqual(r_f36_upd.returncode, 0)
            self.assertFalse(json.loads(r_f36_upd.stdout)["ok"])
            self.assertEqual(hashlib.sha256(r6_mixed_target.read_bytes()).hexdigest(), r6_mixed_sha)

            # Core F37: Rendered pack CLI rejects another pack's upstream BEFORE touching local.db or running clone/search.
            other_pack_cfg = {
                "pack_id": "other-pack",
                "product": "other",
                "display_name": "Other",
                "skill_name": "other-skill",
                "cli_name": "other-cli",
                "description": "Other pack",
                "invariants": ["Keep isolated."],
                "dispatch": [{"task": "Context", "command": "other-cli context"}],
            }
            other_skills = tmp_path / "other-skills"
            (other_skills / "other-core").mkdir(parents=True)
            (other_skills / "other-core" / "SKILL.md").write_text(
                "---\nname: other-core\ndescription: Other core skill.\n---\n# Other\n\nBody text.\n",
                encoding="utf-8",
            )
            other_up = tmp_path / "foreign-other-up.db"
            build_upstream.build(
                corpus, cats, other_up, skills_dirs=[other_skills], pack=other_pack_cfg, git_commit="b" * 40
            )
            foreign_env = {**r6_env, "OP_PYTHON_UPSTREAM_DB": str(other_up)}
            for argv in (
                ["search", "Python"],
                ["local", "clone", "skill:other-core/SKILL.md"],
                ["override", "list"],
            ):
                r_for = run_cli(r6_cli, argv, env=foreign_env)
                self.assertNotEqual(r_for.returncode, 0, (argv, r_for.stdout))
            self.assertFalse((r6_ldir / "local.db").exists())
            r_for_st = json.loads(run_cli(r6_cli, ["status", "--json"], env=foreign_env).stdout)
            self.assertEqual(r_for_st["health"], "degraded")

            # Core F5 + F38: Cleared FTS text fails validation even with matching counts/IDs; Unicode 'Café' passes; EXCEPT scales fast.
            empty_p_fts = tmp_path / "empty-p-fts.db"
            empty_p_fts.write_bytes(up_db.read_bytes())
            epc = sqlite3.connect(str(empty_p_fts))
            epc.execute("DELETE FROM problems_fts")
            epc.execute("INSERT INTO problems_fts(symptom, title, cause, fix, tags, problem_id) SELECT '', '', '', '', '', id FROM problems")
            epc.commit()
            epc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(empty_p_fts, require_full_schema=full_flag)

            empty_s_fts = tmp_path / "empty-s-fts.db"
            empty_s_fts.write_bytes(up_db.read_bytes())
            esc = sqlite3.connect(str(empty_s_fts))
            esc.execute("DELETE FROM skill_sections_fts")
            esc.execute("INSERT INTO skill_sections_fts(heading, skill_name, filename, body, section_id) SELECT '', '', '', '', section_id FROM skill_sections")
            esc.commit()
            esc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(empty_s_fts, require_full_schema=full_flag)

            uni_skills = tmp_path / "uni-skills"
            (uni_skills / "cafe-guide").mkdir(parents=True)
            (uni_skills / "cafe-guide" / "SKILL.md").write_text(
                "---\nname: cafe-guide\ndescription: Café troubleshooting.\n---\n# Café\n\nCafé resolution steps.\n",
                encoding="utf-8",
            )
            uni_corpus = tmp_path / "uni-corpus.jsonl"
            uni_corpus.write_text(
                json.dumps({
                    "slug": "cafe-error",
                    "title": "Café setup failure",
                    "category": "packaging",
                    "symptom": "Café command fails",
                    "fix": "Use Café flags",
                    "audit_status": "ok",
                    "sources": ["https://example.com/cafe"],
                }) + "\n",
                encoding="utf-8",
            )
            uni_pack = {
                k: v for k, v in pack_cfg.items()
                if k not in ("assets", "asset_hints", "asset_companions", "retool_rules")
            }
            uni_up = tmp_path / "uni-up.db"
            build_upstream.build(uni_corpus, cats, uni_up, skills_dirs=[uni_skills], pack=uni_pack, git_commit="c" * 40)
            self.assertEqual(engine._read_upstream_meta_validated(uni_up, require_full_schema=True)["pack_id"], "py-r6")

            # F38: 2,000 skill sections validate quickly using set-based EXCEPT without quadratic scans.
            perf_up = tmp_path / "perf-2k.db"
            perf_up.write_bytes(up_db.read_bytes())
            pfc = sqlite3.connect(str(perf_up))
            pfc.execute("DELETE FROM skill_sections")
            pfc.execute("DELETE FROM skill_sections_fts")
            sec_rows = [
                (f"skill:py-core/SKILL.md#sec-{i}", "py-core", "SKILL.md", f"Heading {i}", 1, i, f"Body {i}")
                for i in range(1, 2001)
            ]
            pfc.executemany(
                "INSERT INTO skill_sections(section_id, skill_name, filename, heading, level, seq, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
                sec_rows,
            )
            pfc.executemany(
                "INSERT INTO skill_sections_fts(heading, skill_name, filename, body, section_id) VALUES (?, ?, ?, ?, ?)",
                [(r[3], r[1], r[2], r[6], r[0]) for r in sec_rows],
            )
            pfc.commit()
            pfc.close()
            t0 = time.monotonic()
            engine._read_upstream_meta_validated(perf_up, require_full_schema=True)
            self.assertLess(time.monotonic() - t0, 1.0)

            # Core F7: Pre-existing matching FD + mismatched SQLite open in new_fds is rejected.
            f7_dir = tmp_path / "f7-new-fd"
            f7_dir.mkdir(mode=0o700)
            f7_target = f7_dir / "local.db"
            f7_other = f7_dir / "other.db"
            for fp in (f7_target, f7_other):
                fc = sqlite3.connect(str(fp))
                fc.executescript(engine.LOCAL_SCHEMA_SQL)
                fc.commit()
                fc.close()
            with open(f7_target, "rb") as _held_expected:
                with engine._open_safe_dir_fd(f7_dir, create=False) as dfd:
                    f7_conn = sqlite3.connect(f"{f7_target.resolve().as_uri()}?mode=ro", uri=True)
                    f7_conn.execute("PRAGMA schema_version").fetchone()
                    st_other = f7_other.lstat()
                    try:
                        with self.assertRaises(OSError):
                            engine._verify_sqlite_conn_identity(
                                f7_conn,
                                dfd,
                                f7_dir,
                                "local.db",
                                schema_name="main",
                                new_fds={999: (st_other.st_dev, st_other.st_ino, st_other.st_mode, str(f7_other))},
                            )
                    finally:
                        f7_conn.close()

            # Core F35: Query params, fragments, and embedded URLs in Git diagnostics are redacted; rejected remote URL is omitted.
            redacted = engine._redact_url_credentials(
                "fatal: unable to access 'https://user:pw@mirror.invalid/repo.git?access_token=tok123#frag' and git@host.invalid:org/repo?token=xyz"
            )
            self.assertNotIn("pw", redacted)
            self.assertNotIn("tok123", redacted)
            self.assertNotIn("frag", redacted)
            self.assertNotIn("token=xyz", redacted)
            with mock.patch("skillpack.engine._check_safe_dir", return_value=None):
                with mock.patch(
                    "skillpack.engine._run_ro",
                    side_effect=[
                        "main",
                        "origin",
                        "refs/heads/main",
                        "https://mirror.invalid/example/py-r6.git?access_token=secret99",
                        "https://mirror.invalid/example/py-r6.git?access_token=secret99",
                    ],
                ):
                    with self.assertRaises(ValueError) as cm_f35:
                        engine._verify_pull_checkout(tmp_path, "example/py-r6")
                    self.assertNotIn("mirror.invalid", str(cm_f35.exception))
                    self.assertNotIn("secret99", str(cm_f35.exception))

            # Core F40: Staged upstream.db with matching pack_id but mismatched cli_name or skill_name is rejected before publication.
            r6_live_sha = hashlib.sha256(r6_up.read_bytes()).hexdigest()
            r6_builder = out_r6 / "build_upstream.py"
            orig_r6_builder = r6_builder.read_text(encoding="utf-8")
            try:
                for bad_key, bad_val in (("cli_name", "wrong-cli"), ("skill_name", "wrong-skill")):
                    r6_builder.write_text(
                        "import argparse, sqlite3, sys\n"
                        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                        "from skillpack import build_upstream\n"
                        "ap = argparse.ArgumentParser()\n"
                        "ap.add_argument('--out', required=True)\n"
                        "args, _ = ap.parse_known_args()\n"
                        f"build_upstream.build({str(corpus)!r}, {str(cats)!r}, args.out, skills_dirs=[{str(skills_root)!r}], "
                        f"pack={pack_cfg!r}, git_commit={'d' * 40!r})\n"
                        "c = sqlite3.connect(args.out)\n"
                        f"c.execute(\"UPDATE meta SET value=? WHERE key=?\", ({bad_val!r}, {bad_key!r}))\n"
                        "c.commit(); c.close()\n",
                        encoding="utf-8",
                    )
                    r_f40 = run_cli(r6_cli, ["update", "--apply", "--no-install", "--json"], env=r6_env)
                    self.assertNotEqual(r_f40.returncode, 0)
                    self.assertFalse(json.loads(r_f40.stdout)["ok"])
                    self.assertEqual(hashlib.sha256(r6_up.read_bytes()).hexdigest(), r6_live_sha)
            finally:
                r6_builder.write_text(orig_r6_builder, encoding="utf-8")

            # G9: Real historical main -> 6458d64-style upgrade retaining jsonl_size/jsonl_mtime_ns rejects stale local.jsonl replay.
            hist_dir = tmp_path / "hist-main-to-r2"
            hist_dir.mkdir(mode=0o700)
            hist_db = hist_dir / "local.db"
            hc = sqlite3.connect(str(hist_db))
            hc.executescript(
                "CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "CREATE INDEX idx_local_kind_active ON local_entries(kind, active);"
                "CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                "INSERT INTO local_meta VALUES ('schema_version', '2'), ('jsonl_size', '110'), ('jsonl_mtime_ns', '1700000000000000000');"
                "INSERT INTO local_entries VALUES ('a', 'override', 'Old', '', 'old', 'override', 'pip', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1);"
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                "SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries WHERE active=1;"
            )
            # Apply historical 6458d64 migration (rebuilds local_entries with relation CHECK + idx_local_source_slug while retaining jsonl_* and no storage_mode).
            hc.executescript(
                "CREATE TABLE local_entries_new ("
                "id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "source_slug TEXT NOT NULL DEFAULT '', "
                "relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('', 'override', 'clone', 'note')), "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "INSERT INTO local_entries_new(rowid, id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                "SELECT rowid, id, kind, title, summary, body, tags, supersedes, '', '', created_at, updated_at, active FROM local_entries;"
                "DROP TABLE local_entries;"
                "ALTER TABLE local_entries_new RENAME TO local_entries;"
                "CREATE INDEX idx_local_kind_active ON local_entries(kind, active);"
                "CREATE INDEX idx_local_source_slug ON local_entries(source_slug);"
                "UPDATE local_entries SET title='Round2 New', body='new body', active=0 WHERE id='a';"
                "DELETE FROM local_fts WHERE entry_id='a';"
            )
            hc.commit()
            hc.close()
            self.assertEqual(engine._inspect_local_db_detail(hist_db)[0], "needs_upgrade")
            (hist_dir / "local.jsonl").write_text(
                json.dumps({"id": "a", "kind": "override", "title": "Old JSONL", "body": "old", "supersedes": "pip", "active": True}) + "\n",
                encoding="utf-8",
            )
            r_hist_g9 = run_cli(ENGINE, ["get", "local:a"], env={**base_env, "OPINIONATED_LOCAL_DIR": str(hist_dir)})
            self.assertEqual(r_hist_g9.returncode, 0, r_hist_g9.stderr)
            self.assertIn("ignoring legacy local.jsonl", r_hist_g9.stderr)
            self.assertIn("Round2 New", r_hist_g9.stdout)
            self.assertIn("[ARCHIVED]", r_hist_g9.stdout)
            self.assertNotIn("Old JSONL", r_hist_g9.stdout)

    def test_round7_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            up_db = tmp_path / "upstream.db"
            pack_cfg = {**_sample_pack(), "pack_id": "py-r7", "upstream_repo": "example/py-r7"}
            build_upstream.build(
                corpus, cats, up_db, skills_dirs=[skills_root], pack=pack_cfg, git_commit="a" * 40
            )
            home_dir = tmp_path / "home"
            home_dir.mkdir()
            base_env = _isolated_env(home_dir, {"OPINIONATED_UPSTREAM_DB": str(up_db)})

            # Core F42: First migration of a legacy cache removes deleted/obsolete entries absent from local.jsonl.
            f42_dir = tmp_path / "f42-legacy-prune"
            f42_dir.mkdir(mode=0o700)
            f42c = sqlite3.connect(str(f42_dir / "local.db"))
            f42c.executescript(
                "CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "CREATE INDEX idx_local_kind_active ON local_entries(kind, active);"
                "CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                "INSERT INTO local_meta VALUES ('schema_version', '2'), ('jsonl_size', '50'), ('jsonl_mtime_ns', '1700000000000000000');"
                "INSERT INTO local_entries VALUES ('obsolete', 'override', 'Obsolete Rule', '', 'old rule', 'override', 'pip', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1);"
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                "SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries WHERE active=1;"
            )
            f42c.commit()
            f42c.close()
            (f42_dir / "local.jsonl").write_text(
                json.dumps({"id": "new", "kind": "logbook", "title": "Fresh Entry", "body": "fresh", "active": True}) + "\n",
                encoding="utf-8",
            )
            f42_env = {**base_env, "OPINIONATED_LOCAL_DIR": str(f42_dir)}
            r_f42 = run_cli(ENGINE, ["local", "list"], env=f42_env)
            self.assertEqual(r_f42.returncode, 0, r_f42.stderr)
            self.assertIn("local:new", r_f42.stdout)
            self.assertNotIn("obsolete", r_f42.stdout)
            f42c2 = sqlite3.connect(str(f42_dir / "local.db"))
            self.assertIsNone(f42c2.execute("SELECT 1 FROM local_entries WHERE id='obsolete'").fetchone())
            f42c2.close()

            # Core F43: Destination mutated during build (prefs table added concurrently) is rejected before os.replace().
            out_r7 = tmp_path / "dist-r7"
            render_pack.render_pack(
                pack_cfg, out_r7, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            r7_cli = out_r7 / "this-python-env" / "scripts" / "op-python"
            r7_home = tmp_path / "r7-home"
            (r7_home / ".local" / "bin").mkdir(parents=True)
            (r7_home / ".agents" / "skills").mkdir(parents=True)
            r7_ldir = tmp_path / "r7-local"
            r7_reg = tmp_path / "r7-reg" / "registry.db"
            r7_up = tmp_path / "r7-live-up.db"
            r7_up.write_bytes((out_r7 / "this-python-env" / "data" / "upstream.db").read_bytes())
            r7_env = _isolated_env(r7_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r7_up),
                "OP_PYTHON_LOCAL_DIR": str(r7_ldir),
                "OPINIONATED_REGISTRY_DB": str(r7_reg),
            })
            r7_builder = out_r7 / "build_upstream.py"
            orig_r7_builder = r7_builder.read_text(encoding="utf-8")
            try:
                # Builder produces valid staged DB, while concurrently adding 'prefs' to the live destination path.
                r7_builder.write_text(
                    "import argparse, sqlite3, sys\n"
                    f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                    "from skillpack import build_upstream\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    f"build_upstream.build({str(corpus)!r}, {str(cats)!r}, args.out, skills_dirs=[{str(skills_root)!r}], "
                    f"pack={pack_cfg!r}, git_commit={'b' * 40!r})\n"
                    f"dc = sqlite3.connect({str(r7_up)!r})\n"
                    "dc.execute('CREATE TABLE prefs(k TEXT PRIMARY KEY, v TEXT)')\n"
                    "dc.execute(\"INSERT INTO prefs VALUES ('interval', '30')\")\n"
                    "dc.commit(); dc.close()\n",
                    encoding="utf-8",
                )
                r_f43 = run_cli(r7_cli, ["update", "--apply", "--no-install", "--json"], env=r7_env)
                self.assertNotEqual(r_f43.returncode, 0)
                self.assertFalse(json.loads(r_f43.stdout)["ok"])
                # Verify live destination was NOT overwritten and still preserves prefs.
                chk_dest = sqlite3.connect(str(r7_up))
                self.assertEqual(chk_dest.execute("SELECT v FROM prefs WHERE k='interval'").fetchone()[0], "30")
                chk_dest.close()
            finally:
                r7_builder.write_text(orig_r7_builder, encoding="utf-8")
                r7_up.write_bytes((out_r7 / "this-python-env" / "data" / "upstream.db").read_bytes())

            # Core F37: Vanished pathname after SQLite open inside connect() still runs schema & rendered identity validation.
            other_pack = {
                "pack_id": "other-r7",
                "product": "other",
                "display_name": "Other",
                "skill_name": "other-skill",
                "cli_name": "other-cli",
                "description": "Other",
                "invariants": ["Keep isolated."],
                "dispatch": [{"task": "Context", "command": "other-cli context"}],
            }
            other_sk = tmp_path / "other-r7-sk"
            (other_sk / "other-core").mkdir(parents=True)
            (other_sk / "other-core" / "SKILL.md").write_text("---\nname: other-core\ndescription: d\n---\n# O\n\nBody.\n", encoding="utf-8")
            foreign_up = tmp_path / "foreign-r7.db"
            build_upstream.build(corpus, cats, foreign_up, skills_dirs=[other_sk], pack=other_pack, git_commit="c" * 40)
            orig_open_ro = engine._open_verified_upstream_ro

            def _open_then_unlink(up_p, *, immutable=True, timeout=3.0):
                c = orig_open_ro(up_p, immutable=immutable, timeout=timeout)
                Path(up_p).unlink()
                return c

            with mock.patch.dict(os.environ, {**r7_env, "OPINIONATED_UPSTREAM_DB": str(foreign_up)}, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r7 / "this-python-env"):
                    with mock.patch("skillpack.engine._open_verified_upstream_ro", side_effect=_open_then_unlink):
                        with self.assertRaises(SystemExit):
                            engine.connect(need_upstream=False)

            # Core F5 (11 rows where first 10 are punctuation-only) & Core F39 (decomposed marks & CJK single char).
            p11_up = tmp_path / "p11-empty-fts.db"
            p11_up.write_bytes(up_db.read_bytes())
            p11c = sqlite3.connect(str(p11_up))
            p11c.execute("DELETE FROM problem_tags")
            p11c.execute("DELETE FROM problem_sources")
            p11c.execute("DELETE FROM problems_fts")
            p11c.execute("DELETE FROM problems")
            for i in range(1, 11):
                p11c.execute(
                    "INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, severity, frequency, danger, audit_status, audit_confidence, audit_note, cause_reconciled, checked_against) "
                    "VALUES (?, ?, '---', 'packaging', '---', '...', '---', '', 'low', 'rare', '', 'ok', 'high', '', '', '')",
                    (i, f"punct-{i}"),
                )
            p11c.execute(
                "INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, severity, frequency, danger, audit_status, audit_confidence, audit_note, cause_reconciled, checked_against) "
                "VALUES (11, 'real-11', 'Real eleventh', 'packaging', 'Searchable token here', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"
            )
            p11c.execute("INSERT INTO problems_fts(symptom, title, cause, fix, tags, problem_id) SELECT '', '', '', '', '', id FROM problems")
            p11c.commit()
            p11c.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(p11_up, require_full_schema=full_flag)

            s11_up = tmp_path / "s11-empty-fts.db"
            s11_up.write_bytes(up_db.read_bytes())
            s11c = sqlite3.connect(str(s11_up))
            s11c.execute("DELETE FROM skill_sections_fts")
            s11c.execute("DELETE FROM skill_sections")
            for i in range(1, 11):
                s11c.execute(
                    "INSERT INTO skill_sections(section_id, skill_name, filename, heading, level, seq, body) VALUES (?, 'py-core', 'SKILL.md', '---', 1, ?, '...')",
                    (f"skill:py-core/SKILL.md#p-{i}", i),
                )
            s11c.execute(
                "INSERT INTO skill_sections(section_id, skill_name, filename, heading, level, seq, body) VALUES ('skill:py-core/SKILL.md#p-11', 'py-core', 'SKILL.md', 'Real Heading', 1, 11, 'Searchable body')"
            )
            s11c.execute("INSERT INTO skill_sections_fts(heading, skill_name, filename, body, section_id) SELECT '', '', '', '', section_id FROM skill_sections")
            s11c.commit()
            s11c.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(s11_up, require_full_schema=full_flag)

            # F39: Decomposed Unicode marks ('cafe\u0301teria', 'a\u0301b') and single-char CJK ('猫') pass validation.
            decomp_skills = tmp_path / "decomp-skills"
            (decomp_skills / "uni-skill").mkdir(parents=True)
            (decomp_skills / "uni-skill" / "SKILL.md").write_text(
                "---\nname: uni-skill\ndescription: Unicode guide.\n---\n# cafe\u0301teria\n\nUse a\u0301b and 猫 cleanly.\n",
                encoding="utf-8",
            )
            decomp_corpus = tmp_path / "decomp-corpus.jsonl"
            decomp_corpus.write_text(
                json.dumps({
                    "slug": "decomp-case",
                    "title": "cafe\u0301teria",
                    "category": "packaging",
                    "symptom": "a\u0301b fails",
                    "fix": "Use 猫 flag",
                    "audit_status": "ok",
                    "sources": ["https://example.com/uni"],
                }) + "\n",
                encoding="utf-8",
            )
            decomp_up = tmp_path / "decomp-up.db"
            decomp_pack = {k: v for k, v in pack_cfg.items() if k not in ("assets", "asset_hints", "asset_companions", "retool_rules")}
            build_upstream.build(decomp_corpus, cats, decomp_up, skills_dirs=[decomp_skills], pack=decomp_pack, git_commit="d" * 40)
            self.assertEqual(engine._read_upstream_meta_validated(decomp_up, require_full_schema=True)["pack_id"], "py-r7")

            # Core F35: Parenthesized URL query credentials and malformed IPv6 URLs are redacted cleanly without raising.
            paren_red = engine._redact_url_credentials("fatal: https://mirror.invalid/repo(x)?access_token=EXAMPLE")
            self.assertEqual(paren_red, "fatal: https://mirror.invalid/repo(x)")
            self.assertNotIn("EXAMPLE", paren_red)
            wrapped_red = engine._redact_url_credentials("(see https://u:pw@mirror.invalid/repo(x)?access_token=SECRET#frag).")
            self.assertEqual(wrapped_red, "(see https://mirror.invalid/repo(x)).")
            self.assertNotIn("SECRET", wrapped_red)
            self.assertNotIn("pw", wrapped_red)
            ipv6_red = engine._redact_url_credentials("error: https://user:pw@[::1:bad/repo?access_token=TOK#f")
            self.assertNotIn("pw", ipv6_red)
            self.assertNotIn("TOK", ipv6_red)

    def test_round8_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            up_db = tmp_path / "upstream.db"
            pack_cfg = {**_sample_pack(), "pack_id": "py-r8", "upstream_repo": "example/py-r8"}
            build_upstream.build(
                corpus, cats, up_db, skills_dirs=[skills_root], pack=pack_cfg, git_commit="a" * 40
            )
            home_dir = tmp_path / "home"
            home_dir.mkdir()
            base_env = _isolated_env(home_dir, {"OPINIONATED_UPSTREAM_DB": str(up_db)})

            # Core F35: Scheme-less user:pass@host/path?access_token=... redacts cleanly while git@host:path stays intact.
            self.assertEqual(
                engine._redact_url_credentials("fatal: user:EXAMPLE@mirror.invalid/repo?access_token=ABC"),
                "fatal: <redacted>@mirror.invalid/repo",
            )
            self.assertEqual(
                engine._redact_url_credentials("remote: git@github.com:org/repo.git?token=XYZ"),
                "remote: git@github.com:org/repo.git",
            )

            # Core F46: Read-only import-local preview on legacy cache omits deleted cache rows and matches --yes migration.
            f46_dir = tmp_path / "f46-preview"
            f46_dir.mkdir(mode=0o700)
            f46c = sqlite3.connect(str(f46_dir / "local.db"))
            f46c.executescript(
                "CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "CREATE INDEX idx_local_kind_active ON local_entries(kind, active);"
                "CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                "INSERT INTO local_meta VALUES ('schema_version', '2'), ('jsonl_size', '50'), ('jsonl_mtime_ns', '1700000000000000000');"
                "INSERT INTO local_entries VALUES ('a', 'override', 'Cached Deleted Override', '', 'old', 'override', 'pip', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1);"
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                "SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries WHERE active=1;"
            )
            f46c.commit()
            f46c.close()
            (f46_dir / "local.jsonl").write_text(
                json.dumps({"id": "new", "kind": "logbook", "title": "Fresh Entry", "body": "fresh", "active": True}) + "\n",
                encoding="utf-8",
            )
            imp_src = tmp_path / "f46-imp-skill"
            imp_src.mkdir()
            (imp_src / "SKILL.md").write_text("---\nname: f46\ndescription: d\n---\n# Hardware\n\nGPU note.\n", encoding="utf-8")
            r_prev = run_cli(ENGINE, ["import-local", str(imp_src), "--dry-run"], env={**base_env, "OPINIONATED_LOCAL_DIR": str(f46_dir)})
            self.assertEqual(r_prev.returncode, 0, r_prev.stderr)
            self.assertNotIn("deactivated", r_prev.stdout.lower())
            self.assertNotIn("Cached Deleted Override", r_prev.stdout)
            prev_dict = engine._load_existing_local_ro(f46_dir)
            self.assertEqual(list(prev_dict.keys()), ["new"])

            # Core F5 + F39 + F47: All-row FTS5vocab checks reject unindexed 2nd row, unindexed \uE000, and BLOB heading; accept indexed \uE000abc & \U0001F9EAtest.
            p2_up = tmp_path / "p2-unindexed.db"
            p2_up.write_bytes(up_db.read_bytes())
            p2c = sqlite3.connect(str(p2_up))
            p2_ids = [r[0] for r in p2c.execute("SELECT id FROM problems ORDER BY id").fetchall()]
            self.assertGreaterEqual(len(p2_ids), 2)
            # Clear FTS text ONLY on the second problem using triggers/shadow delete? Update shadow/rebuild single row by deleting row 2 and inserting empty text with row 2's problem_id!
            # Since EXCEPT now verifies source-vs-FTS text too, test unindexed FTS postings by writing empty-content shadow? Wait: F5 reproduction has matching problem_id AND empty FTS text OR corrupted FTS index postings (contentless/shadow emptied).
            # Test 1: Row 2 content mismatched in problems_fts (caught by EXCEPT).
            p2c.execute("UPDATE problems_fts SET symptom = '', title = '', cause = '', fix = '', tags = '' WHERE problem_id = ?", (p2_ids[1],))
            p2c.commit()
            p2c.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(p2_up, require_full_schema=full_flag)

            # Test 2: Row 2 in problems_fts has matching text in _content shadow table but zero postings in _data/_idx (corrupted inverted index)!
            p2_shadow = tmp_path / "p2-shadow-corrupt.db"
            p2_shadow.write_bytes(up_db.read_bytes())
            psc = sqlite3.connect(str(p2_shadow))
            # Save row 1's FTS postings, rebuild empty FTS with row 1 only, then restore row 2 text into problems_fts_content? Simpler: build 1-row FTS then test skill_sections/problems with SQLite FTS5 'delete' shadow or rebuild trick:
            # Actually SQLite FTS5 stores doc text in problems_fts_content (c0..c5), so inserting directly into problems_fts_content gives matching EXCEPT text with ZERO inverted index postings!
            psc.execute("DELETE FROM problems_fts WHERE problem_id = ?", (p2_ids[1],))
            r2_row = psc.execute("SELECT id, symptom, title, cause, fix FROM problems WHERE id = ?", (p2_ids[1],)).fetchone()
            r2_tags = " ".join(
                t[0]
                for t in psc.execute(
                    "SELECT tag FROM problem_tags WHERE problem_id = ? ORDER BY tag",
                    (p2_ids[1],),
                ).fetchall()
            )
            psc.execute(
                "INSERT INTO problems_fts_content(id, c0, c1, c2, c3, c4, c5) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (p2_ids[1], r2_row[1], r2_row[2], r2_row[3], r2_row[4], r2_tags, p2_ids[1]),
            )
            psc.execute("INSERT INTO problems_fts_docsize(id, sz) VALUES (?, X'000000000000')", (p2_ids[1],))
            psc.commit()
            psc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError) as cm_p2_shadow:
                    engine._read_upstream_meta_validated(p2_shadow, require_full_schema=full_flag)
                self.assertIn("unindexed searchable content", str(cm_p2_shadow.exception))

            # Same corrupted-postings check for skill_sections 2nd row!
            s2_shadow = tmp_path / "s2-shadow-corrupt.db"
            s2_shadow.write_bytes(up_db.read_bytes())
            ssc = sqlite3.connect(str(s2_shadow))
            s2_rows = ssc.execute("SELECT id, section_id, heading, skill_name, filename, body FROM skill_sections ORDER BY id").fetchall()
            self.assertGreaterEqual(len(s2_rows), 2)
            ssc.execute("DELETE FROM skill_sections_fts WHERE section_id = ?", (s2_rows[1][1],))
            ssc.execute(
                "INSERT INTO skill_sections_fts_content(id, c0, c1, c2, c3, c4) VALUES (?, ?, ?, ?, ?, ?)",
                (s2_rows[1][0], s2_rows[1][2], s2_rows[1][3], s2_rows[1][4], s2_rows[1][5], s2_rows[1][1]),
            )
            ssc.execute("INSERT INTO skill_sections_fts_docsize(id, sz) VALUES (?, X'000000000000')", (s2_rows[1][0],))
            ssc.commit()
            ssc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(s2_shadow, require_full_schema=full_flag)

            # F39: Unindexed \uE000 rejected via fts5vocab + temp._v_tok; indexed \uE000abc & \U0001F9EAtest accepted!
            pua_unindexed = tmp_path / "pua-unindexed.db"
            pua_unindexed.write_bytes(up_db.read_bytes())
            puc = sqlite3.connect(str(pua_unindexed))
            puc.execute("DELETE FROM problems_fts WHERE problem_id = ?", (p2_ids[0],))
            puc.execute("UPDATE problems SET symptom = '\uE000', title = '', cause = '', fix = '\uE000' WHERE id = ?", (p2_ids[0],))
            puc.execute("DELETE FROM problem_tags WHERE problem_id = ?", (p2_ids[0],))
            puc.execute(
                "INSERT INTO problems_fts_content(id, c0, c1, c2, c3, c4, c5) VALUES (?, '\uE000', '', '', '\uE000', '', ?)",
                (p2_ids[0], p2_ids[0]),
            )
            puc.execute("INSERT INTO problems_fts_docsize(id, sz) VALUES (?, X'000000000000')", (p2_ids[0],))
            puc.commit()
            puc.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(pua_unindexed, require_full_schema=True)

            pua_skills = tmp_path / "pua-skills"
            (pua_skills / "pua-skill").mkdir(parents=True)
            (pua_skills / "pua-skill" / "SKILL.md").write_text(
                "---\nname: pua-skill\ndescription: PUA test.\n---\n# \uE000abc\n\nUse \U0001F9EAtest cleanly.\n",
                encoding="utf-8",
            )
            pua_corpus = tmp_path / "pua-corpus.jsonl"
            pua_corpus.write_text(
                json.dumps({
                    "slug": "pua-case",
                    "title": "\uE000abc",
                    "category": "packaging",
                    "symptom": "\U0001F9EAtest fails",
                    "fix": "Use \uE000abc flag",
                    "audit_status": "ok",
                    "sources": ["https://example.com/pua"],
                }) + "\n",
                encoding="utf-8",
            )
            pua_up = tmp_path / "pua-up.db"
            pua_pack = {k: v for k, v in pack_cfg.items() if k not in ("assets", "asset_hints", "asset_companions", "retool_rules")}
            build_upstream.build(pua_corpus, cats, pua_up, skills_dirs=[pua_skills], pack=pua_pack, git_commit="b" * 40)
            self.assertEqual(engine._read_upstream_meta_validated(pua_up, require_full_schema=True)["pack_id"], "py-r8")

            # Core F47: BLOB in skill_sections.heading raises sqlite3.DatabaseError (and update --apply --json exits cleanly with JSON).
            blob_sec_up = tmp_path / "blob-sec.db"
            blob_sec_up.write_bytes(up_db.read_bytes())
            bsc = sqlite3.connect(str(blob_sec_up))
            bsc.execute("UPDATE skill_sections SET heading = X'deadbeef' WHERE id = ?", (s2_rows[0][0],))
            bsc.commit()
            bsc.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(blob_sec_up, require_full_schema=True)

            # Core F43 + F45: Same-inode destination cli_name/skill_name mutation & staged file inode swap before os.replace rejected.
            out_r8 = tmp_path / "dist-r8"
            render_pack.render_pack(
                pack_cfg, out_r8, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            r8_cli = out_r8 / "this-python-env" / "scripts" / "op-python"
            r8_home = tmp_path / "r8-home"
            (r8_home / ".local" / "bin").mkdir(parents=True)
            (r8_home / ".agents" / "skills").mkdir(parents=True)
            r8_ldir = tmp_path / "r8-local"
            r8_reg = tmp_path / "r8-reg" / "registry.db"
            r8_up = tmp_path / "r8-live-up.db"
            r8_up.write_bytes((out_r8 / "this-python-env" / "data" / "upstream.db").read_bytes())
            r8_env = _isolated_env(r8_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r8_up),
                "OP_PYTHON_LOCAL_DIR": str(r8_ldir),
                "OPINIONATED_REGISTRY_DB": str(r8_reg),
            })
            r8_builder = out_r8 / "build_upstream.py"
            orig_r8_builder = r8_builder.read_text(encoding="utf-8")
            try:
                for mut_key, mut_val in (("cli_name", "other-cli"), ("skill_name", "other-skill")):
                    r8_builder.write_text(
                        "import argparse, sqlite3, sys\n"
                        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                        "from skillpack import build_upstream\n"
                        "ap = argparse.ArgumentParser()\n"
                        "ap.add_argument('--out', required=True)\n"
                        "args, _ = ap.parse_known_args()\n"
                        f"build_upstream.build({str(corpus)!r}, {str(cats)!r}, args.out, skills_dirs=[{str(skills_root)!r}], "
                        f"pack={pack_cfg!r}, git_commit={'c' * 40!r})\n"
                        f"dc = sqlite3.connect({str(r8_up)!r})\n"
                        f"dc.execute(\"UPDATE meta SET value=? WHERE key=?\", ({mut_val!r}, {mut_key!r}))\n"
                        "dc.commit(); dc.close()\n",
                        encoding="utf-8",
                    )
                    r_f43_id = run_cli(r8_cli, ["update", "--apply", "--no-install", "--json"], env=r8_env)
                    self.assertNotEqual(r_f43_id.returncode, 0)
                    self.assertFalse(json.loads(r_f43_id.stdout)["ok"])
                    r8_up.write_bytes((out_r8 / "this-python-env" / "data" / "upstream.db").read_bytes())
            finally:
                r8_builder.write_text(orig_r8_builder, encoding="utf-8")

            # F45: Staged inode replacement after validation (inside os.fchmod) is rejected before os.replace().
            r8_live_sha = hashlib.sha256(r8_up.read_bytes()).hexdigest()
            orig_fchmod = os.fchmod

            def _swap_stage_on_fchmod(fd, mode):
                orig_fchmod(fd, mode)
                for st_cand in r8_up.parent.glob(".upstream-stage-*.db"):
                    st_cand.unlink()
                    st_cand.write_bytes(pua_up.read_bytes())

            with mock.patch.dict(os.environ, {**r8_env, "OPINIONATED_UPSTREAM_DB": str(r8_up)}, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r8 / "this-python-env"):
                    with mock.patch("skillpack.engine.os.fchmod", side_effect=_swap_stage_on_fchmod):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_f45:
                                engine.cmd_update(args_ns)
                        self.assertNotEqual(cm_f45.exception.code, 0)
                        f45_payload = json.loads("\n".join(buf))
                        self.assertFalse(f45_payload["ok"])
                        self.assertIn("inode changed", f45_payload["error"])
            self.assertEqual(hashlib.sha256(r8_up.read_bytes()).hexdigest(), r8_live_sha)

    def test_round9_final_convergence(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            # Core F35: Scheme-less URLs with nested redirect=https://... and bare host/path?query stripping.
            self.assertEqual(
                engine._redact_url_credentials(
                    "fatal: user:EXAMPLE@mirror.invalid/repo?redirect=https://example.org&access_token=abc"
                ),
                "fatal: <redacted>@mirror.invalid/repo",
            )
            self.assertEqual(
                engine._redact_url_credentials("fatal: could not reach mirror.invalid/repo?access_token=ABC"),
                "fatal: could not reach mirror.invalid/repo",
            )

            # Build real pack for F62, F63, F64, F43, F45.
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack_cfg = {**_sample_pack(), "pack_id": "py-r9", "upstream_repo": "example-org/py-r9"}
            out_r9 = tmp_path / "dist-r9"
            render_pack.render_pack(
                pack_cfg, out_r9, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            up_db = out_r9 / "this-python-env" / "data" / "upstream.db"
            cli_r9 = out_r9 / "this-python-env" / "scripts" / "op-python"
            r9_home = tmp_path / "r9-home"
            (r9_home / ".local" / "bin").mkdir(parents=True)
            (r9_home / ".agents" / "skills").mkdir(parents=True)
            r9_live = tmp_path / "r9-live.db"
            r9_live.write_bytes(up_db.read_bytes())
            r9_env = _isolated_env(r9_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r9_live),
                "OP_PYTHON_LOCAL_DIR": str(tmp_path / "r9-local"),
                "OPINIONATED_REGISTRY_DB": str(tmp_path / "r9-reg" / "registry.db"),
            })

            # Core F64: Orphan problem_tags rejected on upstream validation.
            orphan_tag_up = tmp_path / "orphan-tag.db"
            orphan_tag_up.write_bytes(up_db.read_bytes())
            otc = sqlite3.connect(str(orphan_tag_up))
            otc.execute("INSERT INTO problem_tags(problem_id, tag) VALUES (999999, 'orphan')")
            otc.commit()
            otc.close()
            for full_flag in (False, True):
                with self.assertRaises(sqlite3.DatabaseError) as cm_f64:
                    engine._read_upstream_meta_validated(orphan_tag_up, require_full_schema=full_flag)
                self.assertIn("orphan problem_id", str(cm_f64.exception))

            # Core F62: PRAGMA quick_check(1) in _validate_upstream_conn causes connect() / CLI search to reject stale FTS5 shadow postings.
            stale_qc_up = tmp_path / "stale-fts-shadow.db"
            stale_qc_up.write_bytes(up_db.read_bytes())
            sqc = sqlite3.connect(str(stale_qc_up))
            p2_id = sqc.execute("SELECT id FROM problems ORDER BY id").fetchall()[1][0]
            sqc.execute("UPDATE problems SET symptom = 'raretoken' WHERE id = ?", (p2_id,))
            sqc.execute("UPDATE problems_fts_content SET c0 = 'raretoken' WHERE id = ?", (p2_id,))
            sqc.commit()
            sqc.close()
            r9_stale_env = dict(r9_env, OP_PYTHON_UPSTREAM_DB=str(stale_qc_up))
            r_f62 = run_cli(cli_r9, ["search", "raretoken"], env=r9_stale_env)
            self.assertNotEqual(r_f62.returncode, 0)
            self.assertIn("PRAGMA quick_check(1)", r_f62.stderr)
            with self.assertRaises(sqlite3.DatabaseError) as cm_f62:
                engine._read_upstream_meta_validated(stale_qc_up, require_full_schema=True)
            self.assertIn("PRAGMA quick_check(1)", str(cm_f62.exception))

            # Core F63: Staged upstream.db with mismatched meta.product rejected before os.replace().
            r9_builder = out_r9 / "build_upstream.py"
            orig_r9_builder = r9_builder.read_text(encoding="utf-8")
            live_sha = hashlib.sha256(r9_live.read_bytes()).hexdigest()
            try:
                bad_prod_cfg = dict(pack_cfg, product="WrongProduct")
                r9_builder.write_text(
                    "import argparse, sys\n"
                    f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                    "from skillpack import build_upstream\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    f"build_upstream.build({str(corpus)!r}, {str(cats)!r}, args.out, skills_dirs=[{str(skills_root)!r}], "
                    f"pack={bad_prod_cfg!r}, git_commit={'b' * 40!r})\n",
                    encoding="utf-8",
                )
                r_f63 = run_cli(cli_r9, ["update", "--apply", "--no-install", "--json"], env=r9_env)
                self.assertNotEqual(r_f63.returncode, 0)
                f63_payload = json.loads(r_f63.stdout)
                self.assertFalse(f63_payload["ok"])
                self.assertIn("product", f63_payload["error"])
                self.assertEqual(hashlib.sha256(r9_live.read_bytes()).hexdigest(), live_sha)
            finally:
                r9_builder.write_text(orig_r9_builder, encoding="utf-8")

            # Core F43 / G11: Destination replaced on the SECOND metadata read (inside post-rebuild _validate_dest) is rejected cleanly.
            alt_live = tmp_path / "r9-alt-live.db"
            alt_live.write_bytes(up_db.read_bytes())
            orig_read_meta = engine._read_upstream_meta_validated
            dest_read_calls = {"count": 0}

            def _swap_dest_on_second_read(p, **kwargs):
                if Path(p) == r9_live and kwargs.get("expected_file_st") is not None:
                    dest_read_calls["count"] += 1
                    if dest_read_calls["count"] == 2:
                        swap_tmp = Path(p).with_name(".swap-dest.db")
                        swap_tmp.write_bytes(alt_live.read_bytes())
                        os.replace(swap_tmp, p)
                return orig_read_meta(p, **kwargs)

            with mock.patch.dict(
                os.environ,
                {**r9_env, "OPINIONATED_UPSTREAM_DB": str(r9_live), "OPINIONATED_LOCAL_DIR": str(tmp_path / "r9-local")},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r9 / "this-python-env"):
                    with mock.patch("skillpack.engine._read_upstream_meta_validated", side_effect=_swap_dest_on_second_read):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_f43:
                                engine.cmd_update(args_ns)
                        self.assertEqual(dest_read_calls["count"], 2)
                        self.assertNotEqual(cm_f43.exception.code, 0)
                        f43_payload = json.loads("\n".join(buf))
                        self.assertFalse(f43_payload["ok"])
                        self.assertIn("inode changed", f43_payload["error"])

            # Core G11: Destination replaced right before st_dest_final pre-publication check is rejected cleanly.
            r9_live.write_bytes(up_db.read_bytes())
            live_sha_pre = hashlib.sha256(r9_live.read_bytes()).hexdigest()
            orig_os_stat = os.stat
            g11_stat_hits = {"count": 0}

            def _swap_dest_on_final_check(p, *args, **kwargs):
                if p == r9_live.name and kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False:
                    g11_stat_hits["count"] += 1
                    swap_tmp = r9_live.with_name(".swap-dest-final.db")
                    swap_tmp.write_bytes(alt_live.read_bytes())
                    os.replace(swap_tmp, r9_live)
                return orig_os_stat(p, *args, **kwargs)

            with mock.patch.dict(
                os.environ,
                {**r9_env, "OPINIONATED_UPSTREAM_DB": str(r9_live), "OPINIONATED_LOCAL_DIR": str(tmp_path / "r9-local")},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r9 / "this-python-env"):
                    with mock.patch("skillpack.engine.os.stat", side_effect=_swap_dest_on_final_check):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_g11:
                                engine.cmd_update(args_ns)
                        self.assertEqual(g11_stat_hits["count"], 1)
                        self.assertNotEqual(cm_g11.exception.code, 0)
                        g11_payload = json.loads("\n".join(buf))
                        self.assertFalse(g11_payload["ok"])
                        self.assertIn("destination upstream.db changed", g11_payload["error"])
            self.assertEqual(hashlib.sha256(r9_live.read_bytes()).hexdigest(), live_sha_pre)

            # Core F45: Staged file swap specifically during final destination check (st_dest_final) is rejected before os.replace().
            r9_live.write_bytes(up_db.read_bytes())
            live_sha_2 = hashlib.sha256(r9_live.read_bytes()).hexdigest()
            stage_f45_calls = {"dest_count": 0}

            def _swap_stage_during_final_dest(p, *args, **kwargs):
                res = orig_os_stat(p, *args, **kwargs)
                if p == r9_live.name and kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False:
                    stage_f45_calls["dest_count"] += 1
                    for st_cand in r9_live.parent.glob(".upstream-stage-*.db"):
                        swap_stage = st_cand.with_name(".swap-stage.db")
                        swap_stage.write_bytes(up_db.read_bytes())
                        os.replace(swap_stage, st_cand)
                return res

            with mock.patch.dict(
                os.environ,
                {**r9_env, "OPINIONATED_UPSTREAM_DB": str(r9_live), "OPINIONATED_LOCAL_DIR": str(tmp_path / "r9-local")},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r9 / "this-python-env"):
                    with mock.patch("skillpack.engine.os.stat", side_effect=_swap_stage_during_final_dest):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_f45_post:
                                engine.cmd_update(args_ns)
                        self.assertEqual(stage_f45_calls["dest_count"], 1)
                        self.assertNotEqual(cm_f45_post.exception.code, 0)
                        f45_post_payload = json.loads("\n".join(buf))
                        self.assertFalse(f45_post_payload["ok"])
                        self.assertIn("staged upstream.db inode changed", f45_post_payload["error"])
            self.assertEqual(hashlib.sha256(r9_live.read_bytes()).hexdigest(), live_sha_2)

    def test_round10_final_convergence(self):
        # Core F35: Complete URL, protocol-relative, bare single-label/dotted host, redirect=https://, and malformed IPv6 redaction.
        cases = [
            (
                "fatal: unable to access 'https://exampletoken:pass@mirror.invalid:8443/repo'",
                "fatal: unable to access 'https://mirror.invalid:8443/repo'",
            ),
            (
                "fatal: unable to access 'mirror/repo?access_token=ABC'",
                "fatal: unable to access 'mirror/repo'",
            ),
            (
                "fatal: unable to access '//user:EXAMPLE@mirror.invalid/repo?access_token=ABC'",
                "fatal: unable to access '//mirror.invalid/repo'",
            ),
            (
                "fatal: user:EXAMPLE@mirror.invalid/repo?redirect=https://example.org&access_token=abc",
                "fatal: <redacted>@mirror.invalid/repo",
            ),
            (
                "fatal: https://user:secret@mirror.invalid/repo(x)?access_token=EXAMPLE",
                "fatal: https://mirror.invalid/repo(x)",
            ),
            (
                "fatal: unable to access 'https://user:pa'ssEXAMPLE@mirror.invalid/repo?access_token=ABC'",
                "fatal: unable to access 'https://mirror.invalid/repo'",
            ),
            (
                "fatal: unable to access 'mirror.invalid?access_token=ABC'",
                "fatal: unable to access 'mirror.invalid'",
            ),
            (
                "fatal: unable to access 'mirror/repo?email=dev@example.invalid'",
                "fatal: unable to access 'mirror/repo'",
            ),
            (
                "fatal: unable to access 'mirror.invalid/repo#dev@example.invalid'",
                "fatal: unable to access 'mirror.invalid/repo'",
            ),
        ]
        for raw_msg, expected_msg in cases:
            self.assertEqual(engine._redact_url_credentials(raw_msg), expected_msg)
        ipv6_red = engine._redact_url_credentials("fatal: https://user:TOK@[::1/bad?access_token=SEC")
        self.assertNotIn("TOK", ipv6_red)
        self.assertNotIn("SEC", ipv6_red)
        self.assertNotIn("user:", ipv6_red)

    def test_round11_final_convergence(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "slug": "python-package-installation-failure-on-linux",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on linux",
                        "fix": "install build-essential",
                        "audit_status": "ok",
                        "sources": ["https://example.com/linux"],
                    }),
                    json.dumps({
                        "slug": "python-package-installation-failure-on-macos",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on macos",
                        "fix": "install xcode cli",
                        "audit_status": "ok",
                        "sources": ["https://example.com/macos"],
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            pack_cfg = {**_sample_pack(), "pack_id": "py-r11", "upstream_repo": "example-org/py-r11"}
            out_r11 = tmp_path / "dist-r11"
            render_pack.render_pack(
                pack_cfg, out_r11, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli_r11 = out_r11 / "this-python-env" / "scripts" / "op-python"
            r11_home = tmp_path / "r11-home"
            (r11_home / ".local" / "bin").mkdir(parents=True)
            (r11_home / ".agents" / "skills").mkdir(parents=True)
            r11_ldir = tmp_path / "r11-local"
            r11_reg = tmp_path / "r11-reg" / "registry.db"
            r11_live = tmp_path / "r11-live-dir" / "upstream.db"
            r11_env = _isolated_env(r11_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r11_live),
                "OP_PYTHON_LOCAL_DIR": str(r11_ldir),
                "OPINIONATED_REGISTRY_DB": str(r11_reg),
            })

            # Core F35 & F77 through cmd_update("--apply", "--pull", "--json"):
            f35_diag_lines = [
                "fatal: unable to access 'https://user:pa'ssEXAMPLE@mirror.invalid/repo?access_token=ABC'",
                "fatal: unable to access 'mirror.invalid?access_token=ABC'",
                "fatal: unable to access 'mirror/repo?email=dev@example.invalid'",
                "fatal: unable to access 'mirror.invalid/repo#dev@example.invalid'",
            ]
            with mock.patch.dict(
                os.environ,
                {**r11_env, "OPINIONATED_UPSTREAM_DB": str(r11_live), "OPINIONATED_LOCAL_DIR": str(r11_ldir)},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r11 / "this-python-env"):
                    with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                        with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                            def _fake_pull(cmd, *args, **kwargs):
                                return subprocess.CompletedProcess(cmd, 128, "", "\n".join(f35_diag_lines) + "\n")
                            with mock.patch("skillpack.engine.subprocess.run", side_effect=_fake_pull):
                                args_ns = engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                buf = []
                                with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                    with self.assertRaises(SystemExit) as cm_pull:
                                        engine.cmd_update(args_ns)
                                self.assertNotEqual(cm_pull.exception.code, 0)
                                pull_payload = json.loads("\n".join(buf))
                                self.assertFalse(pull_payload["ok"])
                                err_txt = pull_payload["error"]
                                self.assertNotIn("pa'ssEXAMPLE", err_txt)
                                self.assertNotIn("access_token=ABC", err_txt)
                                self.assertNotIn("email=dev@", err_txt)
                                self.assertNotIn("#dev@", err_txt)
                                self.assertIn("'https://mirror.invalid/repo'", err_txt)
                                self.assertIn("'mirror.invalid'", err_txt)
                                self.assertIn("'mirror/repo'", err_txt)
                                self.assertIn("'mirror.invalid/repo'", err_txt)

            # Core F45: Parent directory replacement during destination revalidation when destination is absent fails cleanly.
            orig_check_reg = engine._check_safe_regular_file
            dir_swap_calls = {"count": 0}
            moved_dir = tmp_path / "r11-live-dir-moved"

            def _swap_parent_when_dest_absent(p, *, label="file", allow_missing=False):
                if label == "upstream.db" and Path(p) == r11_live:
                    dir_swap_calls["count"] += 1
                    if dir_swap_calls["count"] == 2:
                        r11_live.parent.rename(moved_dir)
                        r11_live.parent.mkdir(mode=0o755)
                return orig_check_reg(p, label=label, allow_missing=allow_missing)

            with mock.patch.dict(
                os.environ,
                {**r11_env, "OPINIONATED_UPSTREAM_DB": str(r11_live), "OPINIONATED_LOCAL_DIR": str(r11_ldir)},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r11 / "this-python-env"):
                    with mock.patch("skillpack.engine._check_safe_regular_file", side_effect=_swap_parent_when_dest_absent):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_dir_swap:
                                engine.cmd_update(args_ns)
                        self.assertEqual(dir_swap_calls["count"], 2)
                        self.assertNotEqual(cm_dir_swap.exception.code, 0)
                        dir_payload = json.loads("\n".join(buf))
                        self.assertFalse(dir_payload["ok"])
                        self.assertIn("upstream directory inode changed", dir_payload["error"])
            self.assertFalse(r11_live.exists())
            self.assertFalse((moved_dir / "upstream.db").exists())

            # Core F76: Distinct corpus slugs sharing 38-char truncated prefix and title keep separate local clone IDs and edits.
            r11_live.write_bytes((out_r11 / "this-python-env" / "data" / "upstream.db").read_bytes())
            r_c1 = run_cli(cli_r11, ["local", "clone", "corpus:python-package-installation-failure-on-linux"], env=r11_env)
            self.assertEqual(r_c1.returncode, 0, r_c1.stderr)
            clone_id_1 = "clone-python-package-installation-failure-on"
            r_ed1 = run_cli(
                cli_r11,
                ["local", "edit", clone_id_1, "--body", "My changes"],
                env=r11_env,
            )
            self.assertEqual(r_ed1.returncode, 0, r_ed1.stderr)
            r_c2 = run_cli(cli_r11, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=r11_env)
            self.assertEqual(r_c2.returncode, 0, r_c2.stderr)
            # Re-cloning the Linux record still updates its matching source entry instead of making a 3rd row.
            r_c1_again = run_cli(cli_r11, ["local", "clone", "corpus:python-package-installation-failure-on-linux"], env=r11_env)
            self.assertEqual(r_c1_again.returncode, 0, r_c1_again.stderr)
            c = sqlite3.connect(str(r11_ldir / "local.db"))
            try:
                c_rows = c.execute(
                    "SELECT id, source_slug, body FROM local_entries ORDER BY id"
                ).fetchall()
            finally:
                c.close()
            self.assertEqual(len(c_rows), 2)
            self.assertEqual(c_rows[0][0], clone_id_1)
            self.assertEqual(c_rows[0][1], "python-package-installation-failure-on-linux")
            self.assertEqual(c_rows[1][0], f"{clone_id_1}-2")
            self.assertEqual(c_rows[1][1], "python-package-installation-failure-on-macos")
            # Now edit linux again and clone macos again to prove linux's custom body is untouched when macos is cloned after it!
            self.assertEqual(
                run_cli(
                    cli_r11,
                    ["local", "edit", clone_id_1, "--body", "My changes"],
                    env=r11_env,
                ).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli_r11, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=r11_env).returncode,
                0,
            )
            c = sqlite3.connect(str(r11_ldir / "local.db"))
            try:
                c_rows_after = c.execute(
                    "SELECT id, source_slug, body FROM local_entries ORDER BY id"
                ).fetchall()
            finally:
                c.close()
            self.assertEqual(len(c_rows_after), 2)
            self.assertEqual(c_rows_after[0][2], "My changes")

            # Core F78: Stale local_fts content with matching rowids is flagged on inspection and rebuilt on migration.
            f78_c = sqlite3.connect(str(r11_ldir / "local.db"))
            try:
                linux_rid = f78_c.execute(
                    "SELECT rowid FROM local_entries WHERE id = ?", (clone_id_1,)
                ).fetchone()[0]
                f78_c.execute("UPDATE local_fts_content SET c4 = 'obsolete stale text' WHERE id = ?", (linux_rid,))
                f78_c.commit()
            finally:
                f78_c.close()
            st_f78, _, _ = engine._inspect_local_db_detail(r11_ldir / "local.db")
            self.assertEqual(st_f78, "needs_upgrade")
            # Status / ensure_local_db triggers automatic FTS rebuild on needs_upgrade and repairs searchability.
            with mock.patch.dict(
                os.environ,
                {**r11_env, "OPINIONATED_UPSTREAM_DB": str(r11_live), "OPINIONATED_LOCAL_DIR": str(r11_ldir)},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r11 / "this-python-env"):
                    st_payload = engine.collect_status(check_upstream=False)
                    self.assertEqual(st_payload["local"]["state"], "ok", st_payload)
                    self.assertTrue(st_payload["local"]["integrity_ok"], st_payload)
            st_f78_after, _, _ = engine._inspect_local_db_detail(r11_ldir / "local.db")
            self.assertEqual(st_f78_after, "ok")
            r_srch_cur = run_cli(cli_r11, ["search", "My changes"], env=r11_env)
            self.assertIn(clone_id_1, r_srch_cur.stdout)
            r_srch_obs = run_cli(cli_r11, ["search", "obsolete stale text"], env=r11_env)
            self.assertNotIn(clone_id_1, r_srch_obs.stdout)

    def test_round12_final_convergence(self):
        # Core F35 & F77 unit checks: single-label host, host:port, query-@ before SCP, non-URL text preservation.
        unit_cases = [
            (
                "fatal: unable to access 'mirror?access_token=ABC'",
                "fatal: unable to access 'mirror'",
            ),
            (
                "fatal: unable to access 'mirror:8443?access_token=ABC'",
                "fatal: unable to access 'mirror:8443'",
            ),
            (
                "fatal: unable to access 'mirror.invalid?email=dev@example.invalid:8443&access_token=ABC'",
                "fatal: unable to access 'mirror.invalid'",
            ),
            (
                "url='https://user:pw@mirror.invalid/repo?t=1'",
                "url='https://mirror.invalid/repo'",
            ),
            (
                "Did you check foo? Note C#12 stays untouched.",
                "Did you check foo? Note C#12 stays untouched.",
            ),
        ]
        for raw_msg, expected_msg in unit_cases:
            self.assertEqual(engine._redact_url_credentials(raw_msg), expected_msg)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack_cfg = {**_sample_pack(), "pack_id": "py-r12", "upstream_repo": "example-org/py-r12"}
            out_r12 = tmp_path / "dist-r12"
            render_pack.render_pack(
                pack_cfg, out_r12, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            up_db = out_r12 / "this-python-env" / "data" / "upstream.db"
            r12_home = tmp_path / "r12-home"
            (r12_home / ".local" / "bin").mkdir(parents=True)
            (r12_home / ".agents" / "skills").mkdir(parents=True)
            r12_ldir = tmp_path / "r12-local"
            r12_reg = tmp_path / "r12-reg" / "registry.db"
            r12_live_dir = tmp_path / "r12-live-dir"
            r12_live_dir.mkdir(mode=0o755)
            r12_live = r12_live_dir / "upstream.db"
            r12_env = _isolated_env(r12_home, {
                "OP_PYTHON_UPSTREAM_DB": str(r12_live),
                "OP_PYTHON_LOCAL_DIR": str(r12_ldir),
                "OPINIONATED_REGISTRY_DB": str(r12_reg),
                "OPINIONATED_UPSTREAM_DB": str(r12_live),
                "OPINIONATED_LOCAL_DIR": str(r12_ldir),
            })

            # Core F35 & F77 through cmd_update("--apply", "--pull", "--json"):
            pull_diags = [
                "fatal: unable to access 'mirror?access_token=ABC'",
                "fatal: unable to access 'mirror:8443?access_token=ABC'",
                "fatal: unable to access 'mirror.invalid?email=dev@example.invalid:8443&access_token=ABC'",
            ]
            with mock.patch.dict(os.environ, r12_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r12 / "this-python-env"):
                    with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                        with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                            def _fake_pull_r12(cmd, *args, **kwargs):
                                return subprocess.CompletedProcess(cmd, 128, "", "\n".join(pull_diags) + "\n")
                            with mock.patch("skillpack.engine.subprocess.run", side_effect=_fake_pull_r12):
                                args_ns = engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                buf = []
                                with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                    with self.assertRaises(SystemExit) as cm_pull:
                                        engine.cmd_update(args_ns)
                                self.assertNotEqual(cm_pull.exception.code, 0)
                                pull_payload = json.loads("\n".join(buf))
                                self.assertFalse(pull_payload["ok"])
                                err_txt = pull_payload["error"]
                                self.assertNotIn("access_token=ABC", err_txt)
                                self.assertNotIn("email=dev@", err_txt)
                                self.assertNotIn("<redacted>@example.invalid", err_txt)
                                self.assertIn("'mirror'", err_txt)
                                self.assertIn("'mirror:8443'", err_txt)
                                self.assertIn("'mirror.invalid'", err_txt)

            # Core F79: Post-replace parent directory swap before SHA-256 / install.sh is rejected cleanly.
            import shutil
            r12_live.write_bytes(up_db.read_bytes())
            orig_os_replace = os.replace
            f79_moved = tmp_path / "r12-f79-moved"

            def _swap_dir_after_replace(*args, **kwargs):
                orig_os_replace(*args, **kwargs)
                if args and str(args[1]) == r12_live.name and kwargs.get("dst_dir_fd") is not None:
                    r12_live_dir.rename(f79_moved)
                    r12_live_dir.mkdir(mode=0o755)
                    (r12_live_dir / "upstream.db").write_bytes(b"foreign-db-bytes")

            with mock.patch.dict(os.environ, r12_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r12 / "this-python-env"):
                    with mock.patch("skillpack.engine.os.replace", side_effect=_swap_dir_after_replace):
                        with mock.patch("skillpack.engine.subprocess.run", wraps=subprocess.run) as run_spy:
                            args_ns = engine.build_parser().parse_args(["update", "--apply", "--json"])
                            buf = []
                            with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                with self.assertRaises(SystemExit) as cm_f79:
                                    engine.cmd_update(args_ns)
                            self.assertNotEqual(cm_f79.exception.code, 0)
                            f79_payload = json.loads("\n".join(buf))
                            self.assertFalse(f79_payload["ok"])
                            self.assertIn("published upstream.db verification failed", f79_payload["error"])
                            # install.sh must never be called after failed post-publish verification.
                            for c_call in run_spy.call_args_list:
                                cmd_arg = c_call.args[0] if c_call.args else []
                                self.assertFalse(any("install.sh" in str(x) for x in cmd_arg))

            # Clean up F79 directories and restore r12_live_dir for F80 probes.
            shutil.rmtree(r12_live_dir, ignore_errors=True)
            shutil.rmtree(f79_moved, ignore_errors=True)
            r12_live_dir.mkdir(mode=0o755)
            r12_live.write_bytes(up_db.read_bytes())

            # Core F80 Probe 1: Parent-directory replacement preserves same-named staging file in replacement dir while cleaning original dfd.
            orig_read_meta_f80 = engine._read_upstream_meta_validated
            orig_os_stat = os.stat
            f80_moved = tmp_path / "r12-f80-moved"
            foreign_stage_holder = {"path": None}
            f80_meta_calls = {"count": 0}

            def _swap_dir_with_foreign_stage(p, **kwargs):
                res = orig_read_meta_f80(p, **kwargs)
                if Path(p) == r12_live:
                    f80_meta_calls["count"] += 1
                    if f80_meta_calls["count"] == 2:
                        stage_names = [x.name for x in r12_live_dir.glob(".upstream-stage-*.db")]
                        self.assertEqual(len(stage_names), 1)
                        r12_live_dir.rename(f80_moved)
                        r12_live_dir.mkdir(mode=0o755)
                        rep_stage = r12_live_dir / stage_names[0]
                        rep_stage.write_bytes(b"replacement-dir-stage-do-not-delete")
                        foreign_stage_holder["path"] = rep_stage
                return res

            with mock.patch.dict(os.environ, r12_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r12 / "this-python-env"):
                    with mock.patch("skillpack.engine._read_upstream_meta_validated", side_effect=_swap_dir_with_foreign_stage):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_f80_dir:
                                engine.cmd_update(args_ns)
                        self.assertEqual(f80_meta_calls["count"], 2)
                        self.assertNotEqual(cm_f80_dir.exception.code, 0)
                        f80_dir_payload = json.loads("\n".join(buf))
                        self.assertFalse(f80_dir_payload["ok"])
                        self.assertIn("upstream directory inode changed", f80_dir_payload["error"])
            self.assertIsNotNone(foreign_stage_holder["path"])
            self.assertTrue(foreign_stage_holder["path"].exists())
            self.assertEqual(foreign_stage_holder["path"].read_bytes(), b"replacement-dir-stage-do-not-delete")
            self.assertEqual(list(f80_moved.glob(".upstream-stage-*.db")), [])

            # Core F80 Probe 2: Foreign staging file inode swap in original dir is NOT unlinked by cleanup.
            shutil.rmtree(r12_live_dir, ignore_errors=True)
            shutil.rmtree(f80_moved, ignore_errors=True)
            r12_live_dir.mkdir(mode=0o755)
            r12_live.write_bytes(up_db.read_bytes())
            swapped_stage_holder = {"path": None, "ino": None}

            def _swap_stage_for_f80(p, *args, **kwargs):
                res = orig_os_stat(p, *args, **kwargs)
                if p == r12_live.name and kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False:
                    for st_cand in r12_live_dir.glob(".upstream-stage-*.db"):
                        foreign_copy = st_cand.with_name(".foreign-stage-keep.db")
                        foreign_copy.write_bytes(b"foreign-stage-inode")
                        swapped_stage_holder["ino"] = foreign_copy.stat().st_ino
                        swapped_stage_holder["path"] = st_cand
                        orig_os_replace(foreign_copy, st_cand)
                return res

            with mock.patch.dict(os.environ, r12_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_r12 / "this-python-env"):
                    with mock.patch("skillpack.engine.os.stat", side_effect=_swap_stage_for_f80):
                        args_ns = engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"])
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_f80_ino:
                                engine.cmd_update(args_ns)
                        self.assertNotEqual(cm_f80_ino.exception.code, 0)
                        f80_ino_payload = json.loads("\n".join(buf))
                        self.assertFalse(f80_ino_payload["ok"])
                        self.assertIn("staged upstream.db inode changed", f80_ino_payload["error"])
            self.assertIsNotNone(swapped_stage_holder["path"])
            self.assertTrue(swapped_stage_holder["path"].exists())
            self.assertEqual(swapped_stage_holder["path"].stat().st_ino, swapped_stage_holder["ino"])
            self.assertEqual(swapped_stage_holder["path"].read_bytes(), b"foreign-stage-inode")

    def test_round13_final_convergence(self):
        import shutil

        # Core F35 + F84: Embedded scheme URLs (backtick/markdown) redacted and org/repo#123 issue refs preserved.
        self.assertEqual(
            engine._redact_url_credentials("fatal: invalid url `https://user:EXAMPLE@mirror.invalid/repo"),
            "fatal: invalid url `https://mirror.invalid/repo",
        )
        self.assertEqual(
            engine._redact_url_credentials("remote: [link](https://user:EXAMPLE@mirror.invalid/repo)"),
            "remote: [link](https://mirror.invalid/repo)",
        )
        self.assertEqual(
            engine._redact_url_credentials("See org/repo#123 and org/repo#456."),
            "See org/repo#123 and org/repo#456.",
        )

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            # Core F81: _verify_sqlite_conn_identity / _open_verified_sqlite_ro / _attach_verified_sqlite_ro do not drop POSIX locks.
            wal_dir = tmp_path / "wal-locks"
            wal_dir.mkdir(mode=0o700)
            wal_db = wal_dir / "local.db"
            c_hold = sqlite3.connect(str(wal_db), isolation_level=None)
            try:
                c_hold.execute("PRAGMA journal_mode = WAL")
                c_hold.execute("CREATE TABLE t(x INT)")
                c_hold.execute("INSERT INTO t VALUES (1)")
                c_hold.execute("BEGIN")
                self.assertEqual(c_hold.execute("SELECT x FROM t").fetchone()[0], 1)

                target_real = str(wal_db.resolve())
                held_fds = []
                for name in os.listdir("/proc/self/fd"):
                    try:
                        if os.readlink(f"/proc/self/fd/{name}") == target_real:
                            held_fds.append(name)
                    except OSError:
                        pass
                self.assertTrue(held_fds, "expected open WAL database FD")

                def _has_posix_read_lock():
                    for fd_name in held_fds:
                        try:
                            info_txt = Path(f"/proc/self/fdinfo/{fd_name}").read_text(encoding="utf-8")
                            if "POSIX" in info_txt and "ADVISORY" in info_txt and "READ" in info_txt:
                                return True
                        except OSError:
                            pass
                    return False

                self.assertTrue(_has_posix_read_lock(), "expected POSIX ADVISORY READ lock before verification")
                ro_conn = engine._open_verified_sqlite_ro(wal_db, label="local.db", dir_label="local directory")
                try:
                    self.assertTrue(_has_posix_read_lock(), "POSIX ADVISORY READ lock lost after _open_verified_sqlite_ro")
                finally:
                    ro_conn.close()
                mem_conn = sqlite3.connect("file::memory:", uri=True)
                try:
                    with engine._open_safe_dir_fd(wal_dir, label="local directory", create=False) as wdfd:
                        engine._attach_verified_sqlite_ro(mem_conn, wdfd, wal_dir, "local.db", schema_name="local")
                    self.assertTrue(_has_posix_read_lock(), "POSIX ADVISORY READ lock lost after _attach_verified_sqlite_ro")
                finally:
                    mem_conn.close()
                if c_hold.in_transaction:
                    c_hold.execute("ROLLBACK")
            finally:
                c_hold.close()

            # Build packs for F35, F79, F80, F82, F83.
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack_a = {
                **_sample_pack(),
                "pack_id": "py-a",
                "skill_name": "skill-a",
                "cli_name": "cli-a",
                "env_prefix": "CLI_A",
                "local_dir_name": "shared-local",
                "upstream_repo": "",
            }
            pack_b = {
                **_sample_pack(),
                "pack_id": "py-b",
                "skill_name": "skill-b",
                "cli_name": "cli-b",
                "env_prefix": "CLI_B",
                "local_dir_name": "shared-local",
                "upstream_repo": "",
            }
            out_a = tmp_path / "dist-a"
            out_b = tmp_path / "dist-b"
            render_pack.render_pack(
                pack_a, out_a, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            render_pack.render_pack(
                pack_b, out_b, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="b" * 40,
            )
            cli_a = out_a / "skill-a" / "scripts" / "cli-a"
            cli_b = out_b / "skill-b" / "scripts" / "cli-b"
            up_a = out_a / "skill-a" / "data" / "upstream.db"
            up_b = out_b / "skill-b" / "data" / "upstream.db"

            r13_home = tmp_path / "r13-home"
            (r13_home / ".local" / "bin").mkdir(parents=True)
            (r13_home / ".agents" / "skills").mkdir(parents=True)
            shared_ldir = tmp_path / "shared-local-dir"
            r13_reg = tmp_path / "r13-reg" / "registry.db"
            env_a = _isolated_env(r13_home, {
                "CLI_A_UPSTREAM_DB": str(up_a),
                "CLI_A_LOCAL_DIR": str(shared_ldir),
                "OPINIONATED_REGISTRY_DB": str(r13_reg),
            })
            env_b = _isolated_env(r13_home, {
                "CLI_B_UPSTREAM_DB": str(up_b),
                "CLI_B_LOCAL_DIR": str(shared_ldir),
                "OPINIONATED_REGISTRY_DB": str(r13_reg),
            })

            # Core F35: _SanitizingArgumentParser.error and conflicting upstream metadata in update --check --json redact credentials.
            r_parse = run_cli(cli_a, ["search", "--bogus-https://user:PARSE_SEC@mirror.invalid/repo", "--json"], env=env_a)
            self.assertNotEqual(r_parse.returncode, 0)
            parse_payload = json.loads(r_parse.stdout)
            self.assertFalse(parse_payload["ok"])
            self.assertNotIn("PARSE_SEC", parse_payload["error"])
            self.assertIn("https://mirror.invalid/repo", parse_payload["error"])

            bad_meta_up = tmp_path / "bad-meta-cred.db"
            bad_meta_up.write_bytes(up_a.read_bytes())
            bmc = sqlite3.connect(str(bad_meta_up))
            bmc.execute("UPDATE meta SET value = 'https://user:META_SEC@mirror.invalid/repo' WHERE key = 'cli_name'")
            bmc.commit()
            bmc.close()
            r_meta_chk = run_cli(cli_a, ["update", "--check", "--json"], env={**env_a, "CLI_A_UPSTREAM_DB": str(bad_meta_up)})
            self.assertEqual(r_meta_chk.returncode, 0, r_meta_chk.stderr)
            meta_chk_payload = json.loads(r_meta_chk.stdout)
            self.assertNotIn("META_SEC", meta_chk_payload["error"])
            self.assertIn("https://mirror.invalid/repo", meta_chk_payload["error"])

            # Core F82: Cross-pack local deletion/mutation/read rejected when registry assigns shared local_db to py-a.
            self.assertEqual(run_cli(cli_a, ["register-pack"], env=env_a).returncode, 0)
            self.assertEqual(
                run_cli(cli_a, ["override", "add", "--id", "a-only", "--title", "A Only", "--supersedes", "pip", "--body", "keep-a"], env=env_a).returncode,
                0,
            )
            for b_cmd in (
                ["local", "delete", "a-only"],
                ["local", "edit", "a-only", "--body", "hacked"],
                ["override", "add", "--id", "b-new", "--title", "B New", "--supersedes", "pip", "--body", "hacked"],
                ["local", "archive", "a-only"],
                ["local", "export-sql"],
            ):
                rb = run_cli(cli_b, b_cmd, env=env_b)
                self.assertNotEqual(rb.returncode, 0, b_cmd)
            st_b = json.loads(run_cli(cli_b, ["status", "--json"], env=env_b).stdout)
            self.assertEqual(st_b["health"], "degraded")
            self.assertFalse(st_b["local"]["integrity_ok"])
            self.assertIn("py-a", st_b["local"]["error"])
            # Verify a-only is completely untouched under py-a.
            r_get_a = run_cli(cli_a, ["get", "local:a-only"], env=env_a)
            self.assertEqual(r_get_a.returncode, 0, r_get_a.stderr)
            self.assertIn("keep-a", r_get_a.stdout)

            # Core F83: Status snapshot binds size_bytes, sha256, quick_check, and validation to one inode; PermissionError handled cleanly.
            live_a_dir = tmp_path / "live-a-dir"
            live_a_dir.mkdir(mode=0o755)
            live_a_up = live_a_dir / "upstream.db"
            live_a_up.write_bytes(up_a.read_bytes())
            up_b_copy = tmp_path / "up-b-valid.db"
            up_b_copy.write_bytes(up_b.read_bytes())
            orig_open_ro = engine._open_verified_sqlite_ro

            def _swap_up_before_validate(p, **kwargs):
                if Path(p) == live_a_up:
                    swap_f = live_a_dir / ".swap-up-b.db"
                    swap_f.write_bytes(up_b_copy.read_bytes())
                    os.replace(swap_f, live_a_up)
                return orig_open_ro(p, **kwargs)

            r13_env_live = {
                **env_a,
                "OPINIONATED_UPSTREAM_DB": str(live_a_up),
                "OPINIONATED_LOCAL_DIR": str(tmp_path / "live-a-local"),
            }
            with mock.patch.dict(os.environ, r13_env_live, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_a / "skill-a"):
                    with mock.patch("skillpack.engine._open_verified_sqlite_ro", side_effect=_swap_up_before_validate):
                        st_swap = engine.collect_status(check_upstream=False, include_local=False)
                        self.assertEqual(st_swap["health"], "degraded")
                        self.assertFalse(st_swap["upstream"]["integrity_ok"])
                        self.assertEqual(st_swap["upstream"]["meta"], {})
                        self.assertIn("inode changed", st_swap["upstream"]["error"])

                    live_a_up.write_bytes(up_a.read_bytes())
                    with mock.patch("skillpack.engine.os.read", side_effect=PermissionError("denied upstream read")):
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            engine.cmd_status(engine.build_parser().parse_args(["status", "--json"]))
                        perm_payload = json.loads("\n".join(buf))
                        self.assertEqual(perm_payload["health"], "degraded")
                        self.assertFalse(perm_payload["upstream"]["integrity_ok"])
                        self.assertIn("denied upstream read", perm_payload["upstream"]["error"])

            # Core F79: Parent-dir swap AND dest-file swap DURING os.read(stage_fd, ...) both fail before install.sh.
            live_a_up.write_bytes(up_a.read_bytes())
            orig_os_read = os.read
            for mode_swap in ("dir", "dest"):
                shutil.rmtree(live_a_dir, ignore_errors=True)
                live_a_dir.mkdir(mode=0o755)
                live_a_up.write_bytes(up_a.read_bytes())
                moved_f79 = tmp_path / f"moved-f79-{mode_swap}"
                shutil.rmtree(moved_f79, ignore_errors=True)
                triggered = {"done": False}

                def _swap_during_hash(fd, n, _mode=mode_swap, _moved=moved_f79, _trig=triggered):
                    data = orig_os_read(fd, n)
                    if not _trig["done"]:
                        st_fd = os.fstat(fd)
                        if st_fd.st_size > 10000:
                            if _mode == "dir":
                                live_a_dir.rename(_moved)
                                live_a_dir.mkdir(mode=0o755)
                                (live_a_dir / "upstream.db").write_bytes(up_a.read_bytes())
                            else:
                                alt_dest = live_a_dir / ".swap-dest-hash.db"
                                alt_dest.write_bytes(up_a.read_bytes())
                                os.replace(alt_dest, live_a_up)
                            _trig["done"] = True
                    return data

                with mock.patch.dict(os.environ, r13_env_live, clear=True):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_a / "skill-a"):
                        with mock.patch("skillpack.engine.os.read", side_effect=_swap_during_hash):
                            with mock.patch("skillpack.engine.subprocess.run", wraps=subprocess.run) as spy_run:
                                buf = []
                                with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                    with self.assertRaises(SystemExit) as cm_hash_swap:
                                        engine.cmd_update(engine.build_parser().parse_args(["update", "--apply", "--json"]))
                                self.assertTrue(triggered["done"])
                                self.assertNotEqual(cm_hash_swap.exception.code, 0)
                                hash_payload = json.loads("\n".join(buf))
                                self.assertFalse(hash_payload["ok"])
                                expected_err = (
                                    f"upstream directory inode changed before publication: {live_a_dir}"
                                    if mode_swap == "dir"
                                    else f"destination upstream.db changed during rebuild: {live_a_up}"
                                )
                                self.assertEqual(hash_payload["error"], expected_err)
                                for c_call in spy_run.call_args_list:
                                    cmd_arg = c_call.args[0] if c_call.args else []
                                    self.assertFalse(any("install.sh" in str(x) for x in cmd_arg))
                shutil.rmtree(moved_f79, ignore_errors=True)

            # Core F80: On builder failure with st_stage_key is None, unidentified file at stage_path is preserved.
            shutil.rmtree(live_a_dir, ignore_errors=True)
            live_a_dir.mkdir(mode=0o755)
            live_a_up.write_bytes(up_a.read_bytes())
            builder_a = out_a / "build_upstream.py"
            orig_builder_a = builder_a.read_text(encoding="utf-8")
            try:
                builder_a.write_text(
                    "import argparse, sys\n"
                    "from pathlib import Path\n"
                    "ap = argparse.ArgumentParser()\n"
                    "ap.add_argument('--out', required=True)\n"
                    "args, _ = ap.parse_known_args()\n"
                    "Path(args.out).write_bytes(b'foreign-unidentified-file')\n"
                    "sys.exit(2)\n",
                    encoding="utf-8",
                )
                with mock.patch.dict(os.environ, r13_env_live, clear=True):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_a / "skill-a"):
                        buf = []
                        with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                            with self.assertRaises(SystemExit) as cm_f80_none:
                                engine.cmd_update(engine.build_parser().parse_args(["update", "--apply", "--no-install", "--json"]))
                        self.assertNotEqual(cm_f80_none.exception.code, 0)
                        self.assertFalse(json.loads("\n".join(buf))["ok"])
                preserved = list(live_a_dir.glob(".upstream-stage-*.db"))
                self.assertEqual(len(preserved), 1)
                self.assertEqual(preserved[0].read_bytes(), b"foreign-unidentified-file")
            finally:
                builder_a.write_text(orig_builder_a, encoding="utf-8")

    def test_round14_final_convergence(self):
        import shutil

        # Core F35: Adjacent comma/semicolon-separated URLs redact EVERY authority independently across helper, _die, and parser.
        dual_diag = "fatal: https://a.invalid/repo,https://user:SECOND_SEC@mirror.invalid/repo;https://u2:THIRD_SEC@m2.invalid/r"
        red_dual = engine._redact_url_credentials(dual_diag)
        self.assertEqual(red_dual, "fatal: https://a.invalid/repo,https://mirror.invalid/repo;https://m2.invalid/r")
        with self.assertRaises(SystemExit) as cm_die:
            engine._die(dual_diag)
        self.assertNotIn("SECOND_SEC", str(cm_die.exception))
        self.assertNotIn("THIRD_SEC", str(cm_die.exception))
        self.assertIn("https://mirror.invalid/repo", str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack_a = {
                **_sample_pack(),
                "pack_id": "py-r14-a",
                "skill_name": "skill-r14-a",
                "cli_name": "cli-r14-a",
                "env_prefix": "CLI_R14_A",
                "local_dir_name": "shared-r14-local",
                "upstream_repo": "",
            }
            pack_b = {
                **_sample_pack(),
                "pack_id": "py-r14-b",
                "skill_name": "skill-r14-b",
                "cli_name": "cli-r14-b",
                "env_prefix": "CLI_R14_B",
                "local_dir_name": "shared-r14-local",
                "upstream_repo": "",
            }
            out_a = tmp_path / "dist-a"
            out_b = tmp_path / "dist-b"
            render_pack.render_pack(
                pack_a, out_a, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            render_pack.render_pack(
                pack_b, out_b, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="b" * 40,
            )
            cli_a = out_a / "skill-r14-a" / "scripts" / "cli-r14-a"
            cli_b = out_b / "skill-r14-b" / "scripts" / "cli-r14-b"
            up_a = out_a / "skill-r14-a" / "data" / "upstream.db"
            up_b = out_b / "skill-r14-b" / "data" / "upstream.db"

            r14_home = tmp_path / "r14-home"
            (r14_home / ".local" / "bin").mkdir(parents=True)
            (r14_home / ".agents" / "skills").mkdir(parents=True)
            shared_ldir = tmp_path / "shared-r14-local"

            # Core F35: Parser error + update --apply --pull --json + invalid upstream_repo / git_commit metadata redaction.
            env_a_abs = _isolated_env(r14_home, {
                "CLI_R14_A_UPSTREAM_DB": str(up_a),
                "CLI_R14_A_LOCAL_DIR": str(shared_ldir),
                "OPINIONATED_REGISTRY_DB": str(r14_home / "reg-abs.db"),
            })
            r_parse_dual = run_cli(
                cli_a,
                ["search", "--bogus=https://a.invalid/repo,https://user:SECOND_SEC@mirror.invalid/repo", "--json"],
                env=env_a_abs,
            )
            self.assertNotEqual(r_parse_dual.returncode, 0)
            p_dual = json.loads(r_parse_dual.stdout)
            self.assertFalse(p_dual["ok"])
            self.assertNotIn("SECOND_SEC", p_dual["error"])
            self.assertIn("https://mirror.invalid/repo", p_dual["error"])

            with mock.patch.dict(
                os.environ,
                {**env_a_abs, "OPINIONATED_UPSTREAM_DB": str(up_a), "OPINIONATED_LOCAL_DIR": str(shared_ldir)},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_a / "skill-r14-a"):
                    with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                        with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                            def _fake_pull_dual(cmd, *args, **kwargs):
                                return subprocess.CompletedProcess(cmd, 128, "", dual_diag + "\n")
                            with mock.patch("skillpack.engine.subprocess.run", side_effect=_fake_pull_dual):
                                buf = []
                                with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                    with self.assertRaises(SystemExit) as cm_pull:
                                        engine.cmd_update(
                                            engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                        )
                                self.assertNotEqual(cm_pull.exception.code, 0)
                                pull_p = json.loads("\n".join(buf))
                                self.assertFalse(pull_p["ok"])
                                self.assertNotIn("SECOND_SEC", pull_p["error"])
                                self.assertNotIn("THIRD_SEC", pull_p["error"])
                                self.assertIn("https://mirror.invalid/repo", pull_p["error"])

            for bad_key in ("upstream_repo", "git_commit"):
                bad_meta_up = tmp_path / f"bad-{bad_key}.db"
                bad_meta_up.write_bytes(up_a.read_bytes())
                mc = sqlite3.connect(str(bad_meta_up))
                mc.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    (bad_key, "https://user:META_SEC@mirror.invalid/repo"),
                )
                mc.commit()
                mc.close()
                bad_env = {**env_a_abs, "CLI_R14_A_UPSTREAM_DB": str(bad_meta_up)}
                r_st_bad = run_cli(cli_a, ["status", "--json"], env=bad_env)
                self.assertEqual(r_st_bad.returncode, 0, r_st_bad.stderr)
                st_bad = json.loads(r_st_bad.stdout)
                self.assertEqual(st_bad["health"], "degraded")
                self.assertFalse(st_bad["upstream"]["integrity_ok"])
                self.assertNotIn("META_SEC", r_st_bad.stdout)
                self.assertEqual(st_bad["update"]["upstream_repo"], "")
                self.assertEqual(st_bad["update"]["built_commit"], "")

                r_chk_bad = run_cli(cli_a, ["update", "--check", "--json"], env=bad_env)
                self.assertEqual(r_chk_bad.returncode, 0, r_chk_bad.stderr)
                chk_bad = json.loads(r_chk_bad.stdout)
                self.assertNotIn("META_SEC", r_chk_bad.stdout)
                self.assertEqual(chk_bad["upstream_repo"], "")
                self.assertEqual(chk_bad["built_commit"], "")

            # Core F82: Literal ~/reg-tilde.db expands consistently across registration and cross-pack ownership checks.
            env_a_tilde = _isolated_env(r14_home, {
                "CLI_R14_A_UPSTREAM_DB": str(up_a),
                "CLI_R14_A_LOCAL_DIR": str(shared_ldir),
                "OPINIONATED_REGISTRY_DB": "~/reg-tilde.db",
            })
            env_b_tilde = _isolated_env(r14_home, {
                "CLI_R14_B_UPSTREAM_DB": str(up_b),
                "CLI_R14_B_LOCAL_DIR": str(shared_ldir),
                "OPINIONATED_REGISTRY_DB": "~/reg-tilde.db",
            })
            self.assertEqual(run_cli(cli_a, ["register-pack"], env=env_a_tilde).returncode, 0)
            self.assertTrue((r14_home / "reg-tilde.db").is_file())
            self.assertEqual(
                run_cli(cli_a, ["override", "add", "--id", "tilde-a", "--title", "Tilde A", "--supersedes", "pip", "--body", "keep-tilde"], env=env_a_tilde).returncode,
                0,
            )
            for b_cmd in (
                ["local", "edit", "tilde-a", "--body", "hacked"],
                ["local", "delete", "tilde-a"],
            ):
                rb = run_cli(cli_b, b_cmd, env=env_b_tilde)
                self.assertNotEqual(rb.returncode, 0, b_cmd)
            self.assertIn("keep-tilde", run_cli(cli_a, ["get", "local:tilde-a"], env=env_a_tilde).stdout)

            # Core F86: Invalid registry.db (non-database and unexpected table prefs) yields structured JSON with degraded health.
            for bad_kind in ("not-db", "prefs-table"):
                bad_reg = tmp_path / f"bad-reg-{bad_kind}.db"
                if bad_kind == "not-db":
                    bad_reg.write_bytes(b"not a sqlite database")
                else:
                    rc = sqlite3.connect(str(bad_reg))
                    rc.execute("CREATE TABLE prefs(k TEXT PRIMARY KEY, v TEXT)")
                    rc.commit()
                    rc.close()
                r_bad_reg_st = run_cli(
                    cli_a,
                    ["status", "--json"],
                    env={**env_a_abs, "OPINIONATED_REGISTRY_DB": str(bad_reg)},
                )
                self.assertEqual(r_bad_reg_st.returncode, 0, r_bad_reg_st.stderr)
                bad_reg_payload = json.loads(r_bad_reg_st.stdout)
                self.assertEqual(bad_reg_payload["health"], "degraded")
                self.assertFalse(bad_reg_payload["local"]["integrity_ok"])
                self.assertTrue(bad_reg_payload["local"]["error"])

            # Core F81: Holding WAL read tx on registry.db when upstream.db aliases registry.db preserves POSIX ADVISORY READ lock.
            alias_dir = tmp_path / "alias-wal-dir"
            alias_dir.mkdir(mode=0o700)
            alias_db = alias_dir / "registry.db"
            c_reg = sqlite3.connect(str(alias_db), isolation_level=None)
            try:
                c_reg.execute("PRAGMA journal_mode = WAL")
                c_reg.execute(engine.REGISTRY_SCHEMA_SQL)
                c_reg.execute("BEGIN")
                c_reg.execute("SELECT count(*) FROM packs").fetchone()
                alias_real = str(alias_db.resolve())
                held_fds = []
                for name in os.listdir("/proc/self/fd"):
                    try:
                        if os.readlink(f"/proc/self/fd/{name}") == alias_real:
                            held_fds.append(name)
                    except OSError:
                        pass
                self.assertTrue(held_fds)

                def _reg_has_posix_lock():
                    for fd_name in held_fds:
                        try:
                            txt = Path(f"/proc/self/fdinfo/{fd_name}").read_text(encoding="utf-8")
                            if "POSIX" in txt and "ADVISORY" in txt and "READ" in txt:
                                return True
                        except OSError:
                            pass
                    return False

                self.assertTrue(_reg_has_posix_lock())
                alias_env = _isolated_env(r14_home, {
                    "OPINIONATED_UPSTREAM_DB": str(alias_db),
                    "OPINIONATED_REGISTRY_DB": str(alias_db),
                    "OPINIONATED_LOCAL_DIR": str(tmp_path / "alias-local"),
                })
                with mock.patch.dict(os.environ, alias_env, clear=True):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_a / "skill-r14-a"):
                        st_alias = engine.collect_status(check_upstream=False, include_local=False)
                self.assertTrue(_reg_has_posix_lock(), "POSIX ADVISORY READ lock lost during aliased collect_status")
                self.assertEqual(st_alias["health"], "degraded")
                self.assertFalse(st_alias["upstream"]["integrity_ok"])
                self.assertIn("refusing aliased database path", st_alias["upstream"]["error"])
                if c_reg.in_transaction:
                    c_reg.execute("ROLLBACK")
            finally:
                c_reg.close()

            # Core F87: Destination replaced during install.sh fails post-install verification instead of returning ok: true.
            inst_live_dir = tmp_path / "inst-live-dir"
            inst_live_dir.mkdir(mode=0o755)
            inst_live_up = inst_live_dir / "upstream.db"
            inst_live_up.write_bytes(up_a.read_bytes())
            inst_sh = out_a / "install.sh"
            orig_inst_sh = inst_sh.read_text(encoding="utf-8")
            try:
                inst_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    f"cp -f {str(up_b)!r} {str(inst_live_up) + '.tmp'!r}\n"
                    f"mv -f {str(inst_live_up) + '.tmp'!r} {str(inst_live_up)!r}\n",
                    encoding="utf-8",
                )
                inst_sh.chmod(0o755)
                r_f87 = run_cli(
                    cli_a,
                    ["update", "--apply", "--json"],
                    env={**env_a_abs, "CLI_R14_A_UPSTREAM_DB": str(inst_live_up)},
                )
                self.assertNotEqual(r_f87.returncode, 0)
                f87_payload = json.loads(r_f87.stdout)
                self.assertFalse(f87_payload["ok"])
                self.assertIn("verification failed after install", f87_payload["error"])
            finally:
                inst_sh.write_text(orig_inst_sh, encoding="utf-8")

    def test_round15_final_convergence(self):
        # Core F35: Commas and semicolons inside credentials and across adjacent URLs.
        comma_diag = "fatal: https://a.invalid/repo,https://user:FIRST_SEC,SECOND_SEC@mirror.invalid/repo"
        semi_diag = "fatal: https://a.invalid/repo;https://user:FIRST_SEC;SECOND_SEC@mirror.invalid/repo"
        self.assertEqual(engine._redact_url_credentials(comma_diag), "fatal: https://a.invalid/repo,https://mirror.invalid/repo")
        self.assertEqual(engine._redact_url_credentials(semi_diag), "fatal: https://a.invalid/repo;https://mirror.invalid/repo")
        for d in (comma_diag, semi_diag):
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(d)
            self.assertNotIn("FIRST_SEC", str(cm_die.exception))
            self.assertNotIn("SECOND_SEC", str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack_a = {
                **_sample_pack(),
                "pack_id": "py-r15-a",
                "skill_name": "skill-r15-a",
                "cli_name": "cli-r15-a",
                "env_prefix": "CLI_R15_A",
                "local_dir_name": "r15-a-local",
                "upstream_repo": "",
            }
            pack_b = {
                **_sample_pack(),
                "pack_id": "py-r15-b",
                "skill_name": "skill-r15-b",
                "cli_name": "cli-r15-b",
                "env_prefix": "CLI_R15_B",
                "local_dir_name": "r15-b-local",
                "upstream_repo": "",
            }
            out_a = tmp_path / "dist-a"
            out_b = tmp_path / "dist-b"
            render_pack.render_pack(
                pack_a, out_a, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            render_pack.render_pack(
                pack_b, out_b, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli_a = out_a / "skill-r15-a" / "scripts" / "cli-r15-a"
            cli_b = out_b / "skill-r15-b" / "scripts" / "cli-r15-b"
            up_a = out_a / "skill-r15-a" / "data" / "upstream.db"
            up_b = out_b / "skill-r15-b" / "data" / "upstream.db"

            r15_home = tmp_path / "r15-home"
            (r15_home / ".local" / "bin").mkdir(parents=True)
            (r15_home / ".agents" / "skills").mkdir(parents=True)
            a_ldir = tmp_path / "r15-a-local"
            b_ldir = tmp_path / "r15-b-local"
            r15_reg = tmp_path / "r15-reg.db"
            env_a = _isolated_env(r15_home, {
                "CLI_R15_A_UPSTREAM_DB": str(up_a),
                "CLI_R15_A_LOCAL_DIR": str(a_ldir),
                "OPINIONATED_REGISTRY_DB": str(r15_reg),
            })
            env_b = _isolated_env(r15_home, {
                "CLI_R15_B_UPSTREAM_DB": str(up_b),
                "CLI_R15_B_LOCAL_DIR": str(b_ldir),
                "OPINIONATED_REGISTRY_DB": str(r15_reg),
            })

            # F35 / F92: Parser + update --apply --pull --json + rejected meta values omitted from diagnostics.
            for diag in (comma_diag, semi_diag):
                url_only = diag.removeprefix("fatal: ")
                r_p = run_cli(cli_a, ["update", "--json", f"--bogus={url_only}"], env=env_a)
                self.assertNotEqual(r_p.returncode, 0)
                self.assertNotIn("FIRST_SEC", r_p.stdout)
                self.assertNotIn("SECOND_SEC", r_p.stdout)
                self.assertIn("mirror.invalid/repo", r_p.stdout)
                with mock.patch.dict(
                    os.environ,
                    {**env_a, "OPINIONATED_UPSTREAM_DB": str(up_a), "OPINIONATED_LOCAL_DIR": str(a_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_a / "skill-r15-a"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", diag + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertNotIn("FIRST_SEC", err_s)
                                    self.assertNotIn("SECOND_SEC", err_s)

            for m_key in ("upstream_repo", "git_commit"):
                bad_m_up = tmp_path / f"r15-bad-{m_key}.db"
                bad_m_up.write_bytes(up_a.read_bytes())
                mc = sqlite3.connect(str(bad_m_up))
                mc.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    (m_key, "owner,https://user:FIRST_SEC,SECOND_SEC@mirror.invalid/repo;tail"),
                )
                mc.commit()
                mc.close()
                for subcmd in (["status", "--json"], ["update", "--check", "--json"]):
                    rm = run_cli(cli_a, subcmd, env={**env_a, "CLI_R15_A_UPSTREAM_DB": str(bad_m_up)})
                    self.assertEqual(rm.returncode, 0, rm.stderr)
                    self.assertNotIn("FIRST_SEC", rm.stdout)
                    self.assertNotIn("SECOND_SEC", rm.stdout)
                    self.assertNotIn("mirror.invalid", rm.stdout)

            # Core F81: Cross-pack aliasing (upstream.db -> registered pack A's local.db) preserves WAL POSIX lock.
            self.assertEqual(run_cli(cli_a, ["register-pack"], env=env_a).returncode, 0)
            self.assertEqual(
                run_cli(cli_a, ["override", "add", "--id", "lock-a", "--title", "Lock A", "--supersedes", "pip", "--body", "keep"], env=env_a).returncode,
                0,
            )
            a_local_db = a_ldir / "local.db"
            c_lock = sqlite3.connect(str(a_local_db), isolation_level=None)
            try:
                c_lock.execute("BEGIN")
                c_lock.execute("SELECT count(*) FROM local_entries").fetchone()
                a_real = str(a_local_db.resolve())
                held_fds = [
                    name
                    for name in os.listdir("/proc/self/fd")
                    if (lambda p: p == a_real)(
                        os.readlink(f"/proc/self/fd/{name}") if (Path(f"/proc/self/fd/{name}").exists() or True) else ""
                    )
                ]
            except OSError:
                held_fds = []
            finally:
                c_lock.close()
            # Reopen cleanly with safe readlink helper for F81 assertion.
            c_lock = sqlite3.connect(str(a_local_db), isolation_level=None)
            try:
                c_lock.execute("BEGIN")
                c_lock.execute("SELECT count(*) FROM local_entries").fetchone()
                a_real = str(a_local_db.resolve())
                held_fds = []
                for name in os.listdir("/proc/self/fd"):
                    try:
                        if os.readlink(f"/proc/self/fd/{name}") == a_real:
                            held_fds.append(name)
                    except OSError:
                        pass
                self.assertTrue(held_fds)

                def _has_lock_a():
                    for fd_name in held_fds:
                        try:
                            txt = Path(f"/proc/self/fdinfo/{fd_name}").read_text(encoding="utf-8")
                            if "POSIX" in txt and "ADVISORY" in txt and "READ" in txt:
                                return True
                        except OSError:
                            pass
                    return False

                self.assertTrue(_has_lock_a())
                cross_env = {
                    **env_b,
                    "OPINIONATED_UPSTREAM_DB": str(a_local_db),
                    "OPINIONATED_LOCAL_DIR": str(b_ldir),
                    "OPINIONATED_REGISTRY_DB": str(r15_reg),
                }
                with mock.patch.dict(os.environ, cross_env, clear=True):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_b / "skill-r15-b"):
                        st_x1 = engine.collect_status(check_upstream=False, include_local=True)
                        self.assertTrue(_has_lock_a(), "POSIX ADVISORY READ lock lost on status")
                        self.assertEqual(st_x1["health"], "degraded")
                        self.assertFalse(st_x1["upstream"]["integrity_ok"])
                        st_x2 = engine.collect_status(check_upstream=True, include_local=False)
                        self.assertTrue(_has_lock_a(), "POSIX ADVISORY READ lock lost on update --check")
                        self.assertIn("refusing aliased database path", st_x2["upstream"]["error"])
                if c_lock.in_transaction:
                    c_lock.execute("ROLLBACK")
            finally:
                c_lock.close()

            # Core F89: Commit validation & normalization ("a"*40, "A"*40, "a"*41, "unknown", "").
            repo_pack = {**pack_a, "upstream_repo": "example-org/py-r15"}
            out_rep = tmp_path / "dist-rep"
            render_pack.render_pack(
                repo_pack, out_rep, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            up_rep_base = out_rep / "skill-r15-a" / "data" / "upstream.db"
            rep_env = _isolated_env(r15_home, {
                "OPINIONATED_LOCAL_DIR": str(tmp_path / "rep-local"),
                "OPINIONATED_REGISTRY_DB": str(tmp_path / "rep-reg.db"),
            })
            with mock.patch("skillpack.engine._check_remote_commit", return_value=("a" * 40, "")):
                with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=None):
                    with mock.patch("skillpack.engine.DEFAULT_UPSTREAM_REPO", "example-org/py-r15"):
                        for stored_gc, exp_ok, exp_bc, exp_state in (
                            ("a" * 40, True, "a" * 40, "up-to-date"),
                            ("A" * 40, True, "a" * 40, "up-to-date"),
                            ("a" * 41, False, "", "rebuild-needed"),
                            ("unknown", False, "", "rebuild-needed"),
                            ("", True, "", "unknown"),
                        ):
                            gc_up = tmp_path / f"gc-{len(stored_gc)}-{stored_gc[:4] or 'empty'}.db"
                            gc_up.write_bytes(up_rep_base.read_bytes())
                            gcc = sqlite3.connect(str(gc_up))
                            gcc.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('git_commit', ?)", (stored_gc,))
                            gcc.commit()
                            gcc.close()
                            with mock.patch.dict(os.environ, {**rep_env, "OPINIONATED_UPSTREAM_DB": str(gc_up)}, clear=True):
                                with mock.patch("skillpack.engine.SKILL_DIR", out_rep / "skill-r15-a"):
                                    st_gc = engine.collect_status(check_upstream=True, include_local=False)
                            self.assertEqual(st_gc["upstream"]["integrity_ok"], exp_ok, stored_gc)
                            self.assertEqual(st_gc["update"]["built_commit"], exp_bc, stored_gc)
                            self.assertEqual(st_gc["update"]["state"], exp_state, stored_gc)

            # Core F90: Unresolvable ~no-such-opinionated-user/data env paths degrade JSON status cleanly and fail mutations.
            for bad_env_key in ("OPINIONATED_REGISTRY_DB", "OPINIONATED_LOCAL_DIR", "OPINIONATED_UPSTREAM_DB"):
                cli_var = (
                    "CLI_R15_A_UPSTREAM_DB"
                    if bad_env_key == "OPINIONATED_UPSTREAM_DB"
                    else ("CLI_R15_A_LOCAL_DIR" if bad_env_key == "OPINIONATED_LOCAL_DIR" else "OPINIONATED_REGISTRY_DB")
                )
                tilde_env = {**env_a, cli_var: "~no-such-opinionated-user/data", bad_env_key: "~no-such-opinionated-user/data"}
                for subcmd in (["status", "--json"], ["update", "--check", "--json"]):
                    r_t = run_cli(cli_a, subcmd, env=tilde_env)
                    self.assertEqual(r_t.returncode, 0, f"{bad_env_key} {subcmd}: {r_t.stderr}")
                    t_payload = json.loads(r_t.stdout)
                    if subcmd[0] == "status":
                        self.assertEqual(t_payload["health"], "degraded")
                    else:
                        self.assertIn("unresolvable home directory", json.dumps(t_payload))
                r_mut = run_cli(
                    cli_a,
                    ["override", "add", "--id", "fail-tilde", "--title", "Fail", "--supersedes", "pip", "--body", "no"],
                    env=tilde_env,
                )
                self.assertNotEqual(r_mut.returncode, 0)
                self.assertNotIn("Traceback", r_mut.stderr)
                r_edit = run_cli(
                    cli_a,
                    ["local", "edit", "fail-tilde", "--body", "no"],
                    env=tilde_env,
                )
                self.assertNotEqual(r_edit.returncode, 0)
                self.assertNotIn("Traceback", r_edit.stderr)

            # Core F91: In-place content/size modification during install.sh (preserving inode) is rejected before ok: true.
            f91_live_dir = tmp_path / "f91-live-dir"
            f91_live_dir.mkdir(mode=0o755)
            f91_live_up = f91_live_dir / "upstream.db"
            f91_live_up.write_bytes(up_a.read_bytes())
            inst_a = out_a / "install.sh"
            orig_inst_a = inst_a.read_text(encoding="utf-8")
            try:
                inst_a.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    f"printf 'tampered-tail' >> {str(f91_live_up)!r}\n",
                    encoding="utf-8",
                )
                inst_a.chmod(0o755)
                r_f91 = run_cli(
                    cli_a,
                    ["update", "--apply", "--json"],
                    env={**env_a, "CLI_R15_A_UPSTREAM_DB": str(f91_live_up)},
                )
                self.assertNotEqual(r_f91.returncode, 0)
                f91_payload = json.loads(r_f91.stdout)
                self.assertFalse(f91_payload["ok"])
                self.assertIn("verification failed after install", f91_payload["error"])
            finally:
                inst_a.write_text(orig_inst_a, encoding="utf-8")

    def test_round16_final_convergence(self):
        # F35: Structural adjacent-URL redaction, nested query stripping, wrappers, and org/repo#123 preservation.
        r16_cases = [
            (
                "https://a.invalid/repo,//user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,//mirror.invalid/repo",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo;//user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo;//mirror.invalid/repo",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,<redacted>@mirror.invalid/repo",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo;user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo;<redacted>@mirror.invalid/repo",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,https://user:FIRST_SEC,SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,https://mirror.invalid/repo",
                ("FIRST_SEC", "SECOND_SEC"),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo;https://user:FIRST_SEC;SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo;https://mirror.invalid/repo",
                ("FIRST_SEC", "SECOND_SEC"),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo?redirect=https://b.invalid/ok&access_token=SECOND_SEC",
                "https://a.invalid/repo",
                ("SECOND_SEC", "b.invalid/ok"),
                ("a.invalid/repo",),
            ),
            (
                "fatal: invalid url `https://user:EXAMPLE@mirror.invalid/repo",
                "fatal: invalid url `https://mirror.invalid/repo",
                ("EXAMPLE",),
                ("mirror.invalid/repo",),
            ),
            (
                "remote: [link](https://user:EXAMPLE@mirror.invalid/repo)",
                "remote: [link](https://mirror.invalid/repo)",
                ("EXAMPLE",),
                ("mirror.invalid/repo",),
            ),
            (
                "See org/repo#123 and org/repo#456.",
                "See org/repo#123 and org/repo#456.",
                (),
                ("org/repo#123", "org/repo#456"),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r16_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = {
                **_sample_pack(),
                "pack_id": "py-r16",
                "skill_name": "skill-r16",
                "cli_name": "cli-r16",
                "env_prefix": "CLI_R16",
                "local_dir_name": "r16-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r16"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r16" / "scripts" / "cli-r16"
            up_db = out_dir / "skill-r16" / "data" / "upstream.db"
            r16_home = tmp_path / "r16-home"
            (r16_home / ".local" / "bin").mkdir(parents=True)
            (r16_home / ".agents" / "skills").mkdir(parents=True)
            r16_ldir = tmp_path / "r16-local"
            r16_reg = tmp_path / "r16-reg.db"
            env = _isolated_env(r16_home, {
                "CLI_R16_UPSTREAM_DB": str(up_db),
                "CLI_R16_LOCAL_DIR": str(r16_ldir),
                "OPINIONATED_REGISTRY_DB": str(r16_reg),
            })

            # F35 + F92 across CLI parser and mocked update --apply --pull --json.
            for raw_in, expected_out, secrets, must_keep in r16_cases:
                if not raw_in.startswith(("fatal:", "remote:", "See ")):
                    r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                    self.assertNotEqual(r_parse.returncode, 0)
                    parse_err = json.loads(r_parse.stdout)["error"]
                    for sec in secrets:
                        self.assertNotIn(sec, parse_err, raw_in)
                    for keep in must_keep:
                        self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r16_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r16"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

            # F93: Unresolvable env paths fail cleanly at mutation boundaries without tracebacks.
            for bad_env_key in ("OPINIONATED_LOCAL_DIR", "OPINIONATED_UPSTREAM_DB", "OPINIONATED_REGISTRY_DB"):
                cli_var = (
                    "CLI_R16_UPSTREAM_DB"
                    if bad_env_key == "OPINIONATED_UPSTREAM_DB"
                    else ("CLI_R16_LOCAL_DIR" if bad_env_key == "OPINIONATED_LOCAL_DIR" else "OPINIONATED_REGISTRY_DB")
                )
                tilde_env = {**env, cli_var: "~no-such-opinionated-user/data", bad_env_key: "~no-such-opinionated-user/data"}
                for cmd_args in (
                    ["override", "add", "--id", "f93-ov", "--title", "F93", "--supersedes", "pip", "--body", "no"],
                    ["local", "edit", "f93-ov", "--body", "no"],
                ):
                    r_bad = run_cli(cli, cmd_args, env=tilde_env)
                    self.assertNotEqual(r_bad.returncode, 0)
                    self.assertNotIn("Traceback", r_bad.stderr)

    def test_round17_final_convergence(self):
        # F35a, F35b, F35c across _redact_url_credentials(), _die(), CLI parser, and cmd_update --apply --pull --json.
        r17_cases = [
            (
                "https://a.invalid/repo?redirect=https://b.invalid/ok,https://c.invalid/end&access_token=SECOND_SEC",
                "https://a.invalid/repo",
                ("SECOND_SEC", "b.invalid/ok", "c.invalid/end"),
                ("a.invalid/repo",),
            ),
            (
                "https://a.invalid/repo?redirect=https://b.invalid/ok;//c.invalid/end&access_token=SECOND_SEC",
                "https://a.invalid/repo",
                ("SECOND_SEC", "b.invalid/ok", "c.invalid/end"),
                ("a.invalid/repo",),
            ),
            (
                "'https://a.invalid/repo','https://user:SECOND_SEC@mirror.invalid/repo'",
                "'https://a.invalid/repo','https://mirror.invalid/repo'",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "'https://a.invalid/repo','//user:SECOND_SEC@mirror.invalid/repo'",
                "'https://a.invalid/repo','//mirror.invalid/repo'",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "'https://a.invalid/repo','user:SECOND_SEC@mirror.invalid/repo'",
                "'https://a.invalid/repo','<redacted>@mirror.invalid/repo'",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "'https://a.invalid/repo','https://user:FIRST_SEC,SECOND_SEC@mirror.invalid/repo'",
                "'https://a.invalid/repo','https://mirror.invalid/repo'",
                ("FIRST_SEC", "SECOND_SEC"),
                ("mirror.invalid/repo",),
            ),
            (
                "user:FIRST_SEC(SECOND_SEC)@mirror.invalid/repo",
                "<redacted>@mirror.invalid/repo",
                ("FIRST_SEC", "SECOND_SEC"),
                ("mirror.invalid/repo",),
            ),
            (
                "user(FIRST_SEC):SECOND_SEC@mirror.invalid/repo",
                "<redacted>@mirror.invalid/repo",
                ("FIRST_SEC", "SECOND_SEC"),
                ("mirror.invalid/repo",),
            ),
            (
                "see(user:PASS@mirror.invalid/repo)",
                "see(<redacted>@mirror.invalid/repo)",
                ("PASS",),
                ("mirror.invalid/repo",),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r17_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = {
                **_sample_pack(),
                "pack_id": "py-r17",
                "skill_name": "skill-r17",
                "cli_name": "cli-r17",
                "env_prefix": "CLI_R17",
                "local_dir_name": "r17-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r17"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r17" / "scripts" / "cli-r17"
            up_db = out_dir / "skill-r17" / "data" / "upstream.db"
            r17_home = tmp_path / "r17-home"
            (r17_home / ".local" / "bin").mkdir(parents=True)
            (r17_home / ".agents" / "skills").mkdir(parents=True)
            r17_ldir = tmp_path / "r17-local"
            r17_reg = tmp_path / "r17-reg.db"
            env = _isolated_env(r17_home, {
                "CLI_R17_UPSTREAM_DB": str(up_db),
                "CLI_R17_LOCAL_DIR": str(r17_ldir),
                "OPINIONATED_REGISTRY_DB": str(r17_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r17_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r17_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r17"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

    def test_round18_final_convergence(self):
        # F94, F35b, F35c, F95 across _redact_url_credentials(), _die(), CLI parser, and cmd_update --apply --pull --json.
        r18_cases = [
            (
                "[link](https://a.invalid/repo),[mirror](https://user:SECOND_SEC@mirror.invalid/repo)",
                "[link](https://a.invalid/repo),[mirror](https://mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "[link](https://a.invalid/repo);[mirror](//user:SECOND_SEC@mirror.invalid/repo)",
                "[link](https://a.invalid/repo);[mirror](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "file:///repo?redirect=https://b.invalid/ok,https://c.invalid/end&access_token=SECOND_SEC",
                "file:///repo",
                ("SECOND_SEC", "b.invalid/ok", "c.invalid/end"),
                ("file:///repo",),
            ),
            (
                "see(user:FIRST_SEC(SECOND_SEC)@mirror.invalid/repo)",
                "see(<redacted>@mirror.invalid/repo)",
                ("FIRST_SEC", "SECOND_SEC"),
                ("see(<redacted>@mirror.invalid/repo)",),
            ),
            (
                "see(user(FIRST_SEC):SECOND_SEC@mirror.invalid/repo)",
                "see(<redacted>@mirror.invalid/repo)",
                ("FIRST_SEC", "SECOND_SEC"),
                ("see(<redacted>@mirror.invalid/repo)",),
            ),
            (
                "'https://a.invalid','user:SECOND_SEC@mirror.invalid/repo'",
                "'https://mirror.invalid/repo'",
                ("SECOND_SEC", "a.invalid"),
                ("'https://mirror.invalid/repo'",),
            ),
            (
                "'https://a.invalid','https://user:FIRST_SEC,SECOND_SEC@mirror.invalid/repo'",
                "'https://a.invalid','https://mirror.invalid/repo'",
                ("FIRST_SEC", "SECOND_SEC"),
                ("a.invalid", "mirror.invalid/repo"),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r18_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = {
                **_sample_pack(),
                "pack_id": "py-r18",
                "skill_name": "skill-r18",
                "cli_name": "cli-r18",
                "env_prefix": "CLI_R18",
                "local_dir_name": "r18-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r18"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r18" / "scripts" / "cli-r18"
            up_db = out_dir / "skill-r18" / "data" / "upstream.db"
            r18_home = tmp_path / "r18-home"
            (r18_home / ".local" / "bin").mkdir(parents=True)
            (r18_home / ".agents" / "skills").mkdir(parents=True)
            r18_ldir = tmp_path / "r18-local"
            r18_reg = tmp_path / "r18-reg.db"
            env = _isolated_env(r18_home, {
                "CLI_R18_UPSTREAM_DB": str(up_db),
                "CLI_R18_LOCAL_DIR": str(r18_ldir),
                "OPINIONATED_REGISTRY_DB": str(r18_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r18_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r18_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r18"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

    def test_round19_final_convergence(self):
        # F96, F35b, F95, F97 across _redact_url_credentials(), _die(), CLI parser, and cmd_update --apply --pull --json.
        r19_cases = [
            (
                "https://user:FIRST_SEC(x),SECOND_SEC@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "https://user:FIRST_SEC(x),SECOND_SEC@mirror.invalid",
                "https://mirror.invalid",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid",),
            ),
            (
                "https://user:FIRST_SEC(a(b)),SECOND_SEC@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "[link](https://a.invalid/repo),[mirror,backup](https://user:SECOND_SEC@mirror.invalid/repo)",
                "[link](https://a.invalid/repo),[mirror,backup](https://mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "[link](https://a.invalid/repo),[mirror(backup)](https://user:SECOND_SEC@mirror.invalid/repo)",
                "[link](https://a.invalid/repo),[mirror(backup)](https://mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "[link](https://a.invalid/repo);[mirror:backup](//user:SECOND_SEC@mirror.invalid/repo)",
                "[link](https://a.invalid/repo);[mirror:backup](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "[link](https://a.invalid/repo);[mirror;backup](https://user:SECOND_SEC@mirror.invalid/repo)",
                "[link](https://a.invalid/repo);[mirror;backup](https://mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "https://a.invalid:443,user:SECOND_SEC@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("SECOND_SEC", "a.invalid:443"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "https://user:1234,5678@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("1234", "5678"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "ssh:///repo?access_token=SECOND_SEC#frag",
                "ssh:///repo",
                ("SECOND_SEC", "frag"),
                ("ssh:///repo",),
            ),
            (
                "file:///repo?redirect=https://b.invalid/ok,https://c.invalid/end&access_token=SECOND_SEC",
                "file:///repo",
                ("SECOND_SEC", "b.invalid/ok", "c.invalid/end"),
                ("file:///repo",),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r19_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            pack = {
                **_sample_pack(),
                "pack_id": "py-r19",
                "skill_name": "skill-r19",
                "cli_name": "cli-r19",
                "env_prefix": "CLI_R19",
                "local_dir_name": "r19-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r19"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r19" / "scripts" / "cli-r19"
            up_db = out_dir / "skill-r19" / "data" / "upstream.db"
            r19_home = tmp_path / "r19-home"
            (r19_home / ".local" / "bin").mkdir(parents=True)
            (r19_home / ".agents" / "skills").mkdir(parents=True)
            r19_ldir = tmp_path / "r19-local"
            r19_reg = tmp_path / "r19-reg.db"
            env = _isolated_env(r19_home, {
                "CLI_R19_UPSTREAM_DB": str(up_db),
                "CLI_R19_LOCAL_DIR": str(r19_ldir),
                "OPINIONATED_REGISTRY_DB": str(r19_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r19_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r19_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r19"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

    def test_round20_final_convergence(self):
        # F96, F35b, F98/F95, and F99 across _redact_url_credentials(), _die(), CLI parser, cmd_update, and register-pack.
        r20_cases = [
            # F96: Unmatched ')' inside passwords never splits early.
            (
                "https://user:FIRST_SEC)tail,SECOND_SEC@mirror.invalid",
                "https://mirror.invalid",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid",),
            ),
            (
                "https://user:FIRST_SEC),SECOND_SEC@mirror.invalid",
                "https://mirror.invalid",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid",),
            ),
            (
                "(https://user:FIRST_SEC(x),SECOND_SEC@mirror.invalid/repo)",
                "(https://mirror.invalid/repo)",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "(https://user:FIRST_SEC)tail,SECOND_SEC@mirror.invalid)",
                "(https://mirror.invalid)",
                ("FIRST_SEC", "SECOND_SEC"),
                ("https://mirror.invalid",),
            ),
            # F35b: Nested wrappers, protocol-relative nested wrappers, Markdown labels with '@', and see('...').
            (
                "https://a.invalid/repo,((https://user:SECOND_SEC@mirror.invalid/repo))",
                "https://a.invalid/repo,((https://mirror.invalid/repo))",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "https://a.invalid/repo,((//user:SECOND_SEC@mirror.invalid/repo))",
                "https://a.invalid/repo,((//mirror.invalid/repo))",
                ("SECOND_SEC",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "see('https://user:SECOND_SEC@mirror.invalid/repo')",
                "see('https://mirror.invalid/repo')",
                ("SECOND_SEC",),
                ("see('https://mirror.invalid/repo')",),
            ),
            (
                "see('https://a.invalid:443'),user:SECOND_SEC@mirror.invalid/repo",
                "see('https://mirror.invalid/repo",
                ("SECOND_SEC", "a.invalid:443"),
                ("see('https://mirror.invalid/repo",),
            ),
            (
                "[user:LEAK1@a.invalid](https://user:LEAK2@mirror.invalid/repo)",
                "[<redacted>@a.invalid](https://mirror.invalid/repo)",
                ("LEAK1", "LEAK2"),
                ("a.invalid", "mirror.invalid/repo"),
            ),
            (
                "[user@mirror](https://user:LEAK2@mirror.invalid/repo)",
                "[user@mirror](https://mirror.invalid/repo)",
                ("LEAK2",),
                ("[user@mirror](https://mirror.invalid/repo)",),
            ),
            # F98 / F95: Fail-closed ambiguous authorities + unambiguous first-host preservation.
            (
                "https://user.name:1234,5678:9012@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("1234", "5678", "9012"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "https://build:443,user:SECOND_SEC@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("SECOND_SEC", "build:443"),
                ("https://mirror.invalid/repo",),
            ),
            (
                "https://a.invalid:443/repo,user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid:443/repo,<redacted>@mirror.invalid/repo",
                ("SECOND_SEC",),
                ("https://a.invalid:443/repo", "mirror.invalid/repo"),
            ),
            (
                "(https://a.invalid:443),user:SECOND_SEC@mirror.invalid/repo",
                "(https://mirror.invalid/repo",
                ("SECOND_SEC", "a.invalid:443"),
                ("(https://mirror.invalid/repo",),
            ),
            (
                "'https://a.invalid:443',user:SECOND_SEC@mirror.invalid/repo",
                "'https://mirror.invalid/repo",
                ("SECOND_SEC", "a.invalid:443"),
                ("'https://mirror.invalid/repo",),
            ),
            (
                "https://a.invalid:443,https://user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid:443,https://mirror.invalid/repo",
                ("SECOND_SEC",),
                ("https://a.invalid:443", "https://mirror.invalid/repo"),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r20_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            non_bmp_name = "Python \U0001d400"
            pack = {
                **_sample_pack(),
                "pack_id": "py-r20",
                "display_name": non_bmp_name,
                "skill_name": "skill-r20",
                "cli_name": "cli-r20",
                "env_prefix": "CLI_R20",
                "local_dir_name": "r20-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r20"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r20" / "scripts" / "cli-r20"
            up_db = out_dir / "skill-r20" / "data" / "upstream.db"
            r20_home = tmp_path / "r20-home"
            (r20_home / ".local" / "bin").mkdir(parents=True)
            (r20_home / ".agents" / "skills").mkdir(parents=True)
            r20_ldir = tmp_path / "r20-local"
            r20_reg = tmp_path / "r20-reg.db"
            env = _isolated_env(r20_home, {
                "CLI_R20_UPSTREAM_DB": str(up_db),
                "CLI_R20_LOCAL_DIR": str(r20_ldir),
                "OPINIONATED_REGISTRY_DB": str(r20_reg),
            })

            # F99: Non-BMP display_name renders without surrogates and registers cleanly into registry.db.
            r_reg = run_cli(cli, ["register-pack"], env=env)
            self.assertEqual(r_reg.returncode, 0, r_reg.stderr)
            r_st = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertEqual(json.loads(r_st.stdout)["pack_name"], non_bmp_name)
            reg_conn = sqlite3.connect(f"{r20_reg.resolve().as_uri()}?mode=ro", uri=True)
            try:
                self.assertEqual(
                    reg_conn.execute("SELECT name FROM packs WHERE id = 'py-r20'").fetchone()[0],
                    non_bmp_name,
                )
            finally:
                reg_conn.close()

            for raw_in, expected_out, secrets, must_keep in r20_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r20_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r20"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

    def test_round21_final_convergence(self):
        # F35b, F96, F100, F101, F102, F103 across all output paths and rendered CLI execution.
        r21_cases = [
            # F35b: Space-split and nested-bracket Markdown labels.
            (
                "[mirror backup](//user:SECOND_SEC@mirror.invalid/repo)",
                "[mirror backup](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "[a[b]](//user:SECOND_SEC@mirror.invalid/repo)",
                "[a[b]](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("[a[b]](//mirror.invalid/repo)",),
            ),
            (
                "[a [b]](https://user:SECOND_SEC@mirror.invalid/repo)",
                "[a [b]](https://mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,[a[b]](https://user:SECOND_SEC@mirror.invalid/repo)",
                "https://a.invalid/repo,[a[b]](https://mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,[a[b]](https://mirror.invalid/repo)",),
            ),
            # F96: Wrapped passwords containing ), and ','.
            (
                "(https://user:FIRST_SEC),SECOND_SEC@mirror.invalid)",
                "(https://mirror.invalid)",
                ("FIRST_SEC", "SECOND_SEC"),
                ("(https://mirror.invalid)",),
            ),
            (
                "'https://user:FIRST_SEC',SECOND_SEC@mirror.invalid'",
                "'https://mirror.invalid'",
                ("FIRST_SEC", "SECOND_SEC"),
                ("'https://mirror.invalid'",),
            ),
            (
                "(https://user:FIRST_SEC),SECOND_SEC@mirror.invalid",
                "(https://mirror.invalid",
                ("FIRST_SEC", "SECOND_SEC"),
                ("(https://mirror.invalid",),
            ),
            (
                "'https://a.invalid:443','user:SECOND_SEC@mirror.invalid/repo'",
                "'https://mirror.invalid/repo'",
                ("SECOND_SEC", "a.invalid:443"),
                ("'https://mirror.invalid/repo'",),
            ),
            # F100: Username-only comma userinfo.
            (
                "https://first_sec,second_sec@mirror.invalid",
                "https://mirror.invalid",
                ("first_sec", "second_sec"),
                ("https://mirror.invalid",),
            ),
            (
                "https://first_sec,second_sec@mirror.invalid/repo",
                "https://mirror.invalid/repo",
                ("first_sec", "second_sec"),
                ("https://mirror.invalid/repo",),
            ),
            # F101: Adjacent assignment-prefixed URLs.
            (
                "https://a.invalid/repo,mirror=https://user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,mirror=https://mirror.invalid/repo",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,mirror=https://mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,mirror='https://user:SECOND_SEC@mirror.invalid/repo'",
                "https://a.invalid/repo,mirror='https://mirror.invalid/repo'",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,mirror='https://mirror.invalid/repo'",),
            ),
            (
                "https://a.invalid/repo,mirror=//user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,mirror=//mirror.invalid/repo",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,mirror=//mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,mirror=user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,mirror=<redacted>@mirror.invalid/repo",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,mirror=", "mirror.invalid/repo"),
            ),
            (
                "https://a.invalid/repo,author=alice@example.com",
                "https://a.invalid/repo,author=alice@example.com",
                (),
                ("https://a.invalid/repo,author=alice@example.com",),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r21_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            corpus, cats = _write_sample_corpus(tmp_path)
            tricky_name = 'Python DEFAULT_EXPECTED_ROUTERS_JSON = "[]"'
            pack = {
                **_sample_pack(),
                "pack_id": "py-r21",
                "display_name": tricky_name,
                "skill_name": "skill-r21",
                "cli_name": "cli-r21",
                "env_prefix": "CLI_R21",
                "local_dir_name": "r21-local",
                "upstream_repo": "example-org/py-r21",
            }
            out_dir = tmp_path / "dist-r21"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r21" / "scripts" / "cli-r21"
            up_db = out_dir / "skill-r21" / "data" / "upstream.db"
            r21_home = tmp_path / "r21-home"
            (r21_home / ".local" / "bin").mkdir(parents=True)
            (r21_home / ".agents" / "skills").mkdir(parents=True)
            r21_ldir = tmp_path / "r21-local"
            r21_reg = tmp_path / "r21-reg.db"
            env = _isolated_env(r21_home, {
                "CLI_R21_UPSTREAM_DB": str(up_db),
                "CLI_R21_LOCAL_DIR": str(r21_ldir),
                "OPINIONATED_REGISTRY_DB": str(r21_reg),
            })

            # F102: Rendered CLI with placeholder-containing display_name compiles and runs cleanly.
            r_reg = run_cli(cli, ["register-pack"], env=env)
            self.assertEqual(r_reg.returncode, 0, r_reg.stderr)
            r_st = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertEqual(json.loads(r_st.stdout)["pack_name"], tricky_name)

            # F35b, F96, F100, F101 across CLI parser and mocked update --apply --pull --json.
            for raw_in, expected_out, secrets, must_keep in r21_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r21_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r21"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

            # F103: Missing or corrupt upstream.db must report rebuild-needed (never up-to-date).
            missing_up = tmp_path / "missing-upstream.db"
            corrupt_up = tmp_path / "corrupt-upstream.db"
            corrupt_up.write_bytes(b"not a sqlite database")
            sha_a = "a" * 40
            sha_b = "b" * 40
            for test_up in (missing_up, corrupt_up):
                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(test_up), "OPINIONATED_LOCAL_DIR": str(r21_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r21"):
                        with mock.patch("skillpack.engine.DEFAULT_UPSTREAM_REPO", "example-org/py-r21"):
                            with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                                with mock.patch("skillpack.engine._run_ro", return_value=sha_a):
                                    with mock.patch("skillpack.engine._check_remote_commit", return_value=(sha_a, "")):
                                        st_match = engine.collect_status(check_upstream=True, include_local=False)
                                        self.assertEqual(st_match["update"]["state"], "rebuild-needed")
                                        self.assertEqual(st_match["update"]["built_commit"], "")
                                    with mock.patch("skillpack.engine._check_remote_commit", return_value=(sha_b, "")):
                                        st_diff = engine.collect_status(check_upstream=True, include_local=False)
                                        self.assertEqual(st_diff["update"]["state"], "update-available")
                            with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=None):
                                with mock.patch("skillpack.engine._check_remote_commit", return_value=(sha_a, "")):
                                    st_no_repo = engine.collect_status(check_upstream=True, include_local=False)
                                    self.assertEqual(st_no_repo["update"]["state"], "rebuild-needed")

            # Also verify CLI update --check --json when upstream.db is absent in a local git checkout.
            fake_repo = tmp_path / "fake-repo"
            fake_repo.mkdir()
            subprocess.run(["git", "-C", str(fake_repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.email", "t@example.invalid"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "config", "user.name", "Test"], check=True)
            (fake_repo / "f.txt").write_text("hi\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(fake_repo), "add", "f.txt"], check=True)
            subprocess.run(["git", "-C", str(fake_repo), "commit", "-q", "-m", "init"], check=True)
            head_sha = subprocess.check_output(["git", "-C", str(fake_repo), "rev-parse", "HEAD"], text=True).strip()
            with mock.patch.dict(
                os.environ,
                {**env, "OPINIONATED_UPSTREAM_DB": str(missing_up), "OPINIONATED_LOCAL_DIR": str(r21_ldir)},
                clear=True,
            ):
                with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r21"):
                    with mock.patch("skillpack.engine.DEFAULT_UPSTREAM_REPO", "example-org/py-r21"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=fake_repo):
                            with mock.patch("skillpack.engine._check_remote_commit", return_value=(head_sha, "")):
                                buf_u = []
                                with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf_u.append(" ".join(str(x) for x in a))):
                                    engine.cmd_update(engine.build_parser().parse_args(["update", "--check", "--json"]))
                                upd_payload = json.loads("\n".join(buf_u))
                                self.assertEqual(upd_payload["state"], "rebuild-needed")
                                self.assertEqual(upd_payload["built_commit"], "")
                                self.assertEqual(upd_payload["error"], "")

    def test_round22_final_convergence(self):
        import time

        # F35b, F96, F104, F105 across _redact_url_credentials(), _die(), CLI parser, and cmd_update.
        r22_cases = [
            (
                "[mirror (backup)](//user:SECOND_SEC@mirror.invalid/repo)",
                "[mirror (backup)](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "[a 'b'](//user:SECOND_SEC@mirror.invalid/repo)",
                "[a 'b'](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "(https://user:FIRST_SEC:1234),SECOND_SEC@mirror.invalid",
                "(https://mirror.invalid",
                ("FIRST_SEC", "1234", "SECOND_SEC"),
                ("(https://mirror.invalid",),
            ),
            (
                "(https://user:99999),SECOND_SEC@mirror.invalid",
                "(https://mirror.invalid",
                ("99999", "SECOND_SEC"),
                ("(https://mirror.invalid",),
            ),
            (
                "(https://user:0443),SECOND_SEC@mirror.invalid",
                "(https://mirror.invalid",
                ("0443", "SECOND_SEC"),
                ("(https://mirror.invalid",),
            ),
            (
                "(https://a.invalid:443),user:SECOND_SEC@mirror.invalid/repo",
                "(https://mirror.invalid/repo",
                ("SECOND_SEC", "a.invalid:443"),
                ("(https://mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,mirror:https://user:SECOND_SEC@mirror.invalid/repo",
                "https://a.invalid/repo,mirror:https://mirror.invalid/repo",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,mirror:https://mirror.invalid/repo",),
            ),
            (
                "https://a.invalid/repo,mirror:'https://user:SECOND_SEC@mirror.invalid/repo'",
                "https://a.invalid/repo,mirror:'https://mirror.invalid/repo'",
                ("SECOND_SEC",),
                ("https://a.invalid/repo,mirror:'https://mirror.invalid/repo'",),
            ),
            (
                ("x=" * 40) + "user:EXAMPLE@mirror.invalid/repo",
                ("x=" * 40) + "<redacted>@mirror.invalid/repo",
                ("EXAMPLE",),
                ("mirror.invalid/repo",),
            ),
        ]

        t0 = time.monotonic()
        self.assertEqual(
            engine._redact_url_credentials(("x=" * 40) + "user:EXAMPLE@mirror.invalid/repo"),
            ("x=" * 40) + "<redacted>@mirror.invalid/repo",
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertLess(elapsed_ms, 50.0, f"O(n) redaction took {elapsed_ms:.2f}ms")

        for raw_in, expected_out, secrets, must_keep in r22_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "slug": "python-package-installation-failure-on-linux",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on linux",
                        "fix": "install build-essential",
                        "audit_status": "ok",
                        "sources": ["https://example.com/linux"],
                    }),
                    json.dumps({
                        "slug": "python-package-installation-failure-on-macos",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on macos",
                        "fix": "install xcode cli",
                        "audit_status": "ok",
                        "sources": ["https://example.com/macos"],
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r22",
                "skill_name": "skill-r22",
                "cli_name": "cli-r22",
                "env_prefix": "CLI_R22",
                "local_dir_name": "r22-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r22"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r22" / "scripts" / "cli-r22"
            up_db = out_dir / "skill-r22" / "data" / "upstream.db"
            r22_home = tmp_path / "r22-home"
            (r22_home / ".local" / "bin").mkdir(parents=True)
            (r22_home / ".agents" / "skills").mkdir(parents=True)
            r22_ldir = tmp_path / "r22-local"
            r22_reg = tmp_path / "r22-reg.db"
            env = _isolated_env(r22_home, {
                "CLI_R22_UPSTREAM_DB": str(up_db),
                "CLI_R22_LOCAL_DIR": str(r22_ldir),
                "OPINIONATED_REGISTRY_DB": str(r22_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r22_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r22_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r22"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

            # F76: Deleting colliding Linux clone and re-cloning macOS reuses macOS's -2 row with zero duplicates.
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-linux"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=env).returncode,
                0,
            )
            ldb = r22_ldir / "local.db"
            c76 = sqlite3.connect(str(ldb))
            rows_before = c76.execute("SELECT id, source_slug FROM local_entries ORDER BY id").fetchall()
            c76.close()
            self.assertEqual(len(rows_before), 2)
            linux_id = next(rid for rid, sslug in rows_before if sslug.endswith("-on-linux"))
            self.assertEqual(run_cli(cli, ["local", "delete", linux_id], env=env).returncode, 0)
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=env).returncode,
                0,
            )
            c76 = sqlite3.connect(str(ldb))
            rows_after = c76.execute("SELECT id, source_slug FROM local_entries ORDER BY id").fetchall()
            c76.close()
            self.assertEqual(len(rows_after), 1)
            self.assertEqual(rows_after[0][1], "python-package-installation-failure-on-macos")

            # F78: Corrupted FTS5 inverted-index postings (matching content/rowid) detected read-only and repaired on search.
            self.assertEqual(
                run_cli(
                    cli,
                    ["override", "add", "--id", "ov-f78", "--title", "Safetyrule Override", "--supersedes", "pip", "--body", "safetyrule body"],
                    env=env,
                ).returncode,
                0,
            )
            c_cor = sqlite3.connect(str(ldb))
            c_cor.execute("DELETE FROM local_fts_data WHERE id > 10")
            c_cor.execute("DELETE FROM local_fts_idx")
            c_cor.commit()
            c_cor.close()

            ro_conn = sqlite3.connect(f"{ldb.resolve().as_uri()}?mode=ro", uri=True)
            try:
                ro_status, _ = engine._inspect_local_db_conn(ro_conn)
            finally:
                ro_conn.close()
            self.assertEqual(ro_status, "needs_upgrade")

            r_srch = run_cli(cli, ["search", "safetyrule", "--source", "override"], env=env)
            self.assertEqual(r_srch.returncode, 0, r_srch.stderr)
            self.assertIn("ov-f78", r_srch.stdout)
            ro_conn2 = sqlite3.connect(f"{ldb.resolve().as_uri()}?mode=ro", uri=True)
            try:
                ro_status2, _ = engine._inspect_local_db_conn(ro_conn2)
            finally:
                ro_conn2.close()
            self.assertEqual(ro_status2, "ok")

    def test_round23_final_convergence(self):
        import time

        # F106, F35b, F96, F105 across _redact_url_credentials(), _die(), CLI parser, and cmd_update.
        r23_cases = [
            (
                "user:SECRET=value@mirror.invalid",
                "<redacted>@mirror.invalid",
                ("SECRET", "value"),
                ("<redacted>@mirror.invalid",),
            ),
            (
                "a=user:SECRET=value@mirror.invalid",
                "a=<redacted>@mirror.invalid",
                ("SECRET", "value"),
                ("a=<redacted>@mirror.invalid",),
            ),
            (
                '[mirror "backup"](//user:SECOND_SEC@mirror.invalid/repo)',
                '[mirror "backup"](//mirror.invalid/repo)',
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "[mirror `backup`](//user:SECOND_SEC@mirror.invalid/repo)",
                "[mirror `backup`](//mirror.invalid/repo)",
                ("SECOND_SEC",),
                ("mirror.invalid/repo",),
            ),
            (
                "(https://user:1234),SECOND_SEC@mirror.invalid",
                "(https://mirror.invalid",
                ("1234", "SECOND_SEC"),
                ("(https://mirror.invalid",),
            ),
            (
                "(https://user:1234),SECOND_SEC@mirror.invalid/repo",
                "(https://mirror.invalid/repo",
                ("1234", "SECOND_SEC"),
                ("(https://mirror.invalid/repo",),
            ),
            (
                "(https://example.com:8443),https://user:SEC@mirror.invalid/repo",
                "(https://example.com:8443),https://mirror.invalid/repo",
                ("SEC",),
                ("(https://example.com:8443)", "https://mirror.invalid/repo"),
            ),
        ]

        # F105: 10000 repeated x= prefixes stay strictly linear (< 0.5s).
        huge_in = ("x=" * 10000) + "user:EXAMPLE@mirror.invalid/repo"
        huge_expected = ("x=" * 10000) + "<redacted>@mirror.invalid/repo"
        t0 = time.monotonic()
        huge_out = engine._redact_url_credentials(huge_in)
        elapsed = time.monotonic() - t0
        self.assertEqual(huge_out, huge_expected)
        self.assertLess(elapsed, 0.5, f"10000-prefix redaction took {elapsed:.3f}s")

        for raw_in, expected_out, secrets, must_keep in r23_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        # F107: build_upstream._validate_source_url redacts credentials/query/fragment in errors.
        with self.assertRaises(ValueError) as cm_bu:
            build_upstream._validate_source_url("https://user:BUILD_SEC@mirror.invalid/repo?token=QSEC#frag", 7)
        self.assertNotIn("BUILD_SEC", str(cm_bu.exception))
        self.assertNotIn("QSEC", str(cm_bu.exception))
        self.assertIn("https://mirror.invalid/repo", str(cm_bu.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "slug": "python-package-installation-failure-on-linux",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on linux",
                        "fix": "install build-essential",
                        "audit_status": "ok",
                        "sources": ["https://example.com/linux"],
                    }),
                    json.dumps({
                        "slug": "python-package-installation-failure-on-macos",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on macos",
                        "fix": "install xcode cli",
                        "audit_status": "ok",
                        "sources": ["https://example.com/macos"],
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r23",
                "skill_name": "skill-r23",
                "cli_name": "cli-r23",
                "env_prefix": "CLI_R23",
                "local_dir_name": "r23-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r23"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r23" / "scripts" / "cli-r23"
            up_db = out_dir / "skill-r23" / "data" / "upstream.db"
            r23_home = tmp_path / "r23-home"
            (r23_home / ".local" / "bin").mkdir(parents=True)
            (r23_home / ".agents" / "skills").mkdir(parents=True)
            r23_ldir = tmp_path / "r23-local"
            r23_reg = tmp_path / "r23-reg.db"
            env = _isolated_env(r23_home, {
                "CLI_R23_UPSTREAM_DB": str(up_db),
                "CLI_R23_LOCAL_DIR": str(r23_ldir),
                "OPINIONATED_REGISTRY_DB": str(r23_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r23_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r23_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r23"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

            # F107: update --apply (both non-JSON and --json) redacts builder failure URL credentials.
            orig_corpus_txt = corpus.read_text(encoding="utf-8")
            try:
                corpus.write_text(
                    json.dumps({
                        "slug": "bad-url-case",
                        "title": "Bad URL",
                        "category": "packaging",
                        "symptom": "bad",
                        "fix": "fix",
                        "audit_status": "ok",
                        "sources": ["https://user:CORPUS_SECRET@mirror.invalid/repo?token=QTOK"],
                    }) + "\n",
                    encoding="utf-8",
                )
                r_bld_txt = run_cli(cli, ["update", "--apply", "--no-install"], env=env)
                self.assertNotEqual(r_bld_txt.returncode, 0)
                self.assertNotIn("CORPUS_SECRET", r_bld_txt.stdout + r_bld_txt.stderr)
                self.assertNotIn("QTOK", r_bld_txt.stdout + r_bld_txt.stderr)
                self.assertIn("https://mirror.invalid/repo", r_bld_txt.stderr)

                r_bld_json = run_cli(cli, ["update", "--apply", "--no-install", "--json"], env=env)
                self.assertNotEqual(r_bld_json.returncode, 0)
                bld_err = json.loads(r_bld_json.stdout)["error"]
                self.assertNotIn("CORPUS_SECRET", bld_err)
                self.assertNotIn("QTOK", bld_err)
                self.assertIn("https://mirror.invalid/repo", bld_err)
            finally:
                corpus.write_text(orig_corpus_txt, encoding="utf-8")

            # F76: Explicit device-printer-1 is not reused when device-printer is free, while -2 collision reuse works.
            self.assertEqual(
                run_cli(cli, ["device", "set", "--id", "device-printer-1", "--title", "Printer", "--body", "explicit-1"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["device", "set", "--title", "Printer", "--body", "auto-new"], env=env).returncode,
                0,
            )
            ldb = r23_ldir / "local.db"
            c_dev = sqlite3.connect(str(ldb))
            dev_rows = dict(c_dev.execute("SELECT id, body FROM local_entries WHERE kind='device'").fetchall())
            c_dev.close()
            self.assertEqual(dev_rows.get("device-printer-1"), "explicit-1")
            self.assertEqual(dev_rows.get("device-printer"), "auto-new")

            # Verify -2 collision reuse still works after deleting -1/base slot.
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-linux"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=env).returncode,
                0,
            )
            c_cl = sqlite3.connect(str(ldb))
            cl_rows = c_cl.execute("SELECT id, source_slug FROM local_entries WHERE relation='clone' ORDER BY id").fetchall()
            c_cl.close()
            self.assertEqual(len(cl_rows), 2)
            lin_id = next(rid for rid, ss in cl_rows if ss.endswith("-on-linux"))
            self.assertEqual(run_cli(cli, ["local", "delete", lin_id], env=env).returncode, 0)
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=env).returncode,
                0,
            )
            c_cl2 = sqlite3.connect(str(ldb))
            cl_rows2 = c_cl2.execute("SELECT id, source_slug FROM local_entries WHERE relation='clone' ORDER BY id").fetchall()
            c_cl2.close()
            self.assertEqual(len(cl_rows2), 1)
            self.assertEqual(cl_rows2[0][1], "python-package-installation-failure-on-macos")

            # F108: Core table constraint corruption returns 'corrupt' (never FTS 'needs_upgrade' or 'ok').
            c_cor = sqlite3.connect(str(ldb))
            c_cor.execute("PRAGMA ignore_check_constraints = ON")
            c_cor.execute(
                "INSERT INTO local_entries(id, kind, title, body, created_at, updated_at, active) "
                "VALUES ('bad-f108', 'corrupt-kind', 'Bad', 'body', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
            )
            c_cor.commit()
            c_cor.close()

            ro_c = sqlite3.connect(f"{ldb.resolve().as_uri()}?mode=ro", uri=True)
            try:
                ro_st, _ = engine._inspect_local_db_conn(ro_c)
            finally:
                ro_c.close()
            self.assertEqual(ro_st, "corrupt")

            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r23"):
                    res_p, st_p, err_p = engine._probe_local_db(ldir=r23_ldir)
                    self.assertIsNone(res_p)
                    self.assertEqual(st_p, "corrupt")
                    self.assertIn("corrupt", err_p)

            r_st_cor = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st_cor.returncode, 0, r_st_cor.stderr)
            st_cor_json = json.loads(r_st_cor.stdout)
            self.assertEqual(st_cor_json["health"], "degraded")
            self.assertFalse(st_cor_json["local"]["integrity_ok"])
            self.assertEqual(st_cor_json["local"]["state"], "corrupt")

    def test_round24_final_convergence(self):
        import time

        # F107: build_upstream._validate_source_url redacts protocol-relative URLs.
        with self.assertRaises(ValueError) as cm_bu:
            build_upstream._validate_source_url("//user:SECRET@mirror.invalid/repo?tok=Q#f", 9)
        self.assertNotIn("SECRET", str(cm_bu.exception))
        self.assertNotIn("Q", str(cm_bu.exception))
        self.assertIn("//mirror.invalid/repo", str(cm_bu.exception))

        # F105: Matching and non-matching 10000-prefix inputs stay O(n) (< 0.5s).
        for huge_tail, exp_tail in (
            ("user:EXAMPLE@mirror.invalid/repo", "<redacted>@mirror.invalid/repo"),
            ("plain", "plain"),
            ("plain/a@b", "plain/a@b"),
        ):
            huge_in = ("x=" * 10000) + huge_tail
            t0 = time.monotonic()
            huge_out = engine._redact_url_credentials(huge_in)
            elapsed = time.monotonic() - t0
            self.assertEqual(huge_out, ("x=" * 10000) + exp_tail)
            self.assertLess(elapsed, 0.5, f"10000-prefix ({huge_tail}) took {elapsed:.3f}s")

        # F35b, F100 across _redact_url_credentials(), _die(), CLI parser, and cmd_update.
        r24_cases = [
            (
                "[see https://a.invalid/repo](//user:SECRET@mirror.invalid/repo)",
                "[see https://a.invalid/repo](//mirror.invalid/repo)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "[see https://a.invalid/repo?tok=FIRST](//user:SECRET@mirror.invalid/repo)",
                "[see https://a.invalid/repo](//mirror.invalid/repo)",
                ("FIRST", "SECRET"),
                ("a.invalid/repo", "mirror.invalid/repo"),
            ),
            (
                "(https://first_sec),second_sec@mirror.invalid/repo",
                "(https://mirror.invalid/repo",
                ("first_sec", "second_sec"),
                ("(https://mirror.invalid/repo",),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r24_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                "\n".join([
                    json.dumps({
                        "slug": "python-package-installation-failure-on-linux",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on linux",
                        "fix": "install build-essential",
                        "audit_status": "ok",
                        "sources": ["https://example.com/linux"],
                    }),
                    json.dumps({
                        "slug": "python-package-installation-failure-on-macos",
                        "title": "Install failed",
                        "category": "packaging",
                        "symptom": "pip fails on macos",
                        "fix": "install xcode cli",
                        "audit_status": "ok",
                        "sources": ["https://example.com/macos"],
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r24",
                "skill_name": "skill-r24",
                "cli_name": "cli-r24",
                "env_prefix": "CLI_R24",
                "local_dir_name": "r24-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r24"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r24" / "scripts" / "cli-r24"
            up_db = out_dir / "skill-r24" / "data" / "upstream.db"
            r24_home = tmp_path / "r24-home"
            (r24_home / ".local" / "bin").mkdir(parents=True)
            (r24_home / ".agents" / "skills").mkdir(parents=True)
            r24_ldir = tmp_path / "r24-local"
            r24_reg = tmp_path / "r24-reg.db"
            env = _isolated_env(r24_home, {
                "CLI_R24_UPSTREAM_DB": str(up_db),
                "CLI_R24_LOCAL_DIR": str(r24_ldir),
                "OPINIONATED_REGISTRY_DB": str(r24_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r24_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r24_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r24"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

            # F76: Explicit device-printer-2 is preserved when device-printer is free, while auto -2 collision reuse works.
            self.assertEqual(
                run_cli(cli, ["device", "set", "--id", "device-printer-2", "--title", "Printer", "--body", "explicit-2"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["device", "set", "--title", "Printer", "--body", "auto-new"], env=env).returncode,
                0,
            )
            ldb = r24_ldir / "local.db"
            c_dev = sqlite3.connect(str(ldb))
            dev_rows = dict(c_dev.execute("SELECT id, body FROM local_entries WHERE kind='device'").fetchall())
            c_dev.close()
            self.assertEqual(dev_rows.get("device-printer-2"), "explicit-2")
            self.assertEqual(dev_rows.get("device-printer"), "auto-new")

            # Also verify if device-printer itself is explicit and device-printer-2 is explicit, auto still skips -2 and picks -3!
            self.assertEqual(
                run_cli(cli, ["local", "delete", "device-printer"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["device", "set", "--id", "device-printer", "--title", "Other", "--body", "explicit-base"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["device", "set", "--title", "Printer", "--body", "auto-3"], env=env).returncode,
                0,
            )
            c_dev2 = sqlite3.connect(str(ldb))
            dev_rows2 = dict(c_dev2.execute("SELECT id, body FROM local_entries WHERE kind='device'").fetchall())
            c_dev2.close()
            self.assertEqual(dev_rows2.get("device-printer-2"), "explicit-2")
            self.assertEqual(dev_rows2.get("device-printer-3"), "auto-3")

            # Verify auto-allocated -2 collision reuse still works after deleting base slot.
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-linux"], env=env).returncode,
                0,
            )
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=env).returncode,
                0,
            )
            c_cl = sqlite3.connect(str(ldb))
            cl_rows = c_cl.execute("SELECT id, source_slug FROM local_entries WHERE relation='clone' ORDER BY id").fetchall()
            c_cl.close()
            self.assertEqual(len(cl_rows), 2)
            lin_id = next(rid for rid, ss in cl_rows if ss.endswith("-on-linux"))
            self.assertEqual(run_cli(cli, ["local", "delete", lin_id], env=env).returncode, 0)
            self.assertEqual(
                run_cli(cli, ["local", "clone", "corpus:python-package-installation-failure-on-macos"], env=env).returncode,
                0,
            )
            c_cl2 = sqlite3.connect(str(ldb))
            cl_rows2 = c_cl2.execute("SELECT id, source_slug FROM local_entries WHERE relation='clone' ORDER BY id").fetchall()
            c_cl2.close()
            self.assertEqual(len(cl_rows2), 1)
            self.assertEqual(cl_rows2[0][1], "python-package-installation-failure-on-macos")

            # F109: active = 2 is rejected as 'corrupt' before any repair and disallowed by _upsert_entries_tx.
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r24"):
                    with self.assertRaises(ValueError):
                        engine.upsert_local_records(
                            [{"id": "bad-act", "kind": "device", "title": "Bad", "body": "b", "active": 2}],
                            ldir=r24_ldir,
                        )
            c_act = sqlite3.connect(str(ldb))
            c_act.execute(
                "INSERT INTO local_entries(id, kind, title, body, created_at, updated_at, active) "
                "VALUES ('bad-f109', 'device', 'BadActive', 'body', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 2)"
            )
            c_act.commit()
            c_act.close()

            ro_c = sqlite3.connect(f"{ldb.resolve().as_uri()}?mode=ro", uri=True)
            try:
                ro_st, _ = engine._inspect_local_db_conn(ro_c)
            finally:
                ro_c.close()
            self.assertEqual(ro_st, "corrupt")

            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r24"):
                    res_p, st_p, _ = engine._probe_local_db(ldir=r24_ldir)
                    self.assertIsNone(res_p)
                    self.assertEqual(st_p, "corrupt")

            r_st_act = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st_act.returncode, 0, r_st_act.stderr)
            st_act_json = json.loads(r_st_act.stdout)
            self.assertEqual(st_act_json["health"], "degraded")
            self.assertFalse(st_act_json["local"]["integrity_ok"])
            self.assertEqual(st_act_json["local"]["state"], "corrupt")

    def test_round25_final_convergence(self):
        # F107: build_upstream._validate_source_url rejects unrecognized URL forms without leaking raw credentials.
        with self.assertRaises(ValueError) as cm_unrec:
            build_upstream._validate_source_url("<https://user:SECRET@mirror.invalid/repo>", 4)
        self.assertNotIn("SECRET", str(cm_unrec.exception))
        self.assertNotIn("mirror.invalid", str(cm_unrec.exception))
        self.assertIn("<redacted invalid URL>", str(cm_unrec.exception))

        with self.assertRaises(ValueError) as cm_proto:
            build_upstream._validate_source_url("//user:SECRET@mirror.invalid/repo?tok=Q#f", 9)
        self.assertNotIn("SECRET", str(cm_proto.exception))
        self.assertNotIn("Q", str(cm_proto.exception))
        self.assertIn("//mirror.invalid/repo", str(cm_proto.exception))

        # F105: huge x= prefixes before Markdown tail wrappers stay strictly linear time.
        for huge_tail, exp_tail in (
            ("https://a.invalid/repo](//user:SECRET@mirror.invalid/repo)", "https://a.invalid/repo](//mirror.invalid/repo)"),
            ("a,b](//user:SECRET@mirror.invalid/repo)", "a,b](//mirror.invalid/repo)"),
        ):
            huge_in = ("x=" * 10000) + huge_tail
            t0 = time.monotonic()
            huge_out = engine._redact_url_credentials(huge_in)
            elapsed = time.monotonic() - t0
            self.assertEqual(huge_out, ("x=" * 10000) + exp_tail)
            self.assertLess(elapsed, 0.5, f"10000-prefix ({huge_tail}) took {elapsed:.3f}s")

        # F35b: Markdown links whose [label] holds a URL/credential even with relative destination like (docs).
        r25_cases = [
            (
                "[one](https://a.invalid/repo),[https://user:SECRET@mirror.invalid/repo](docs)",
                "[one](https://a.invalid/repo),[https://mirror.invalid/repo](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "(docs)"),
            ),
            (
                "[one](https://a.invalid/repo),[//user:SECRET@mirror.invalid/repo](docs)",
                "[one](https://a.invalid/repo),[//mirror.invalid/repo](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "(docs)"),
            ),
            (
                "[https://user:SECRET@mirror.invalid/repo](docs)",
                "[https://mirror.invalid/repo](docs)",
                ("SECRET",),
                ("mirror.invalid/repo", "(docs)"),
            ),
        ]

        for raw_in, expected_out, secrets, must_keep in r25_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r25",
                "skill_name": "skill-r25",
                "cli_name": "cli-r25",
                "env_prefix": "CLI_R25",
                "local_dir_name": "r25-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r25"
            # F111: single-use iterator skills_dirs works for both render_pack and build_upstream.
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=iter([skills_root]),
                pack_dir=REPO_ROOT, git_commit="b" * 40,
            )
            cli = out_dir / "skill-r25" / "scripts" / "cli-r25"
            up_db = out_dir / "skill-r25" / "data" / "upstream.db"
            manifest = json.loads((out_dir / ".skillpack-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["build_config"]["skills_dirs"], [str(skills_root.resolve())])
            c_up = sqlite3.connect(str(up_db))
            skill_names = {r[0] for r in c_up.execute("SELECT name FROM skills").fetchall()}
            c_up.close()
            self.assertEqual(skill_names, {"py-core", "py-packaging"})

            r25_home = tmp_path / "r25-home"
            (r25_home / ".local" / "bin").mkdir(parents=True)
            (r25_home / ".agents" / "skills").mkdir(parents=True)
            r25_ldir = tmp_path / "r25-local"
            r25_reg = tmp_path / "r25-reg.db"
            env = _isolated_env(r25_home, {
                "CLI_R25_UPSTREAM_DB": str(up_db),
                "CLI_R25_LOCAL_DIR": str(r25_ldir),
                "OPINIONATED_REGISTRY_DB": str(r25_reg),
            })

            for raw_in, expected_out, secrets, must_keep in r25_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r25_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r25"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)
                                    for sec in secrets:
                                        self.assertNotIn(sec, err_s, raw_in)
                                    for keep in must_keep:
                                        self.assertIn(keep, err_s, raw_in)

            # F76: local edit preserves auto_allocated_ids provenance across subsequent auto device set.
            self.assertEqual(run_cli(cli, ["device", "set", "--title", "C++", "--body", "cpp-1"], env=env).returncode, 0)
            self.assertEqual(run_cli(cli, ["device", "set", "--title", "C#", "--body", "cs-2"], env=env).returncode, 0)
            self.assertEqual(run_cli(cli, ["local", "edit", "device-c-2", "--body", "cs-2-edited"], env=env).returncode, 0)
            self.assertEqual(run_cli(cli, ["device", "set", "--title", "C#", "--body", "cs-2-updated"], env=env).returncode, 0)
            ldb = r25_ldir / "local.db"
            c_dev = sqlite3.connect(str(ldb))
            dev_rows = dict(c_dev.execute("SELECT id, body FROM local_entries WHERE kind='device'").fetchall())
            c_dev.close()
            self.assertEqual(set(dev_rows.keys()), {"device-c", "device-c-2"})
            self.assertEqual(dev_rows["device-c"], "cpp-1")
            self.assertEqual(dev_rows["device-c-2"], "cs-2-updated")

            # Explicit id set still clears auto_allocated_ids provenance.
            self.assertEqual(
                run_cli(cli, ["device", "set", "--id", "device-c-2", "--title", "C#", "--body", "cs-explicit"], env=env).returncode,
                0,
            )
            self.assertEqual(run_cli(cli, ["device", "set", "--title", "C#", "--body", "cs-auto-3"], env=env).returncode, 0)
            c_dev2 = sqlite3.connect(str(ldb))
            dev_rows2 = dict(c_dev2.execute("SELECT id, body FROM local_entries WHERE kind='device'").fetchall())
            c_dev2.close()
            self.assertEqual(dev_rows2.get("device-c-2"), "cs-explicit")
            self.assertEqual(dev_rows2.get("device-c-3"), "cs-auto-3")

            # F110: BLOB in TEXT column (even on archived row) is rejected as 'corrupt'.
            c_blob = sqlite3.connect(str(ldb))
            c_blob.execute(
                "INSERT INTO local_entries(id, kind, title, body, created_at, updated_at, active) "
                "VALUES ('bad-f110', 'device', X'4142', 'body', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 0)"
            )
            c_blob.commit()
            c_blob.close()

            ro_c = sqlite3.connect(f"{ldb.resolve().as_uri()}?mode=ro", uri=True)
            try:
                ro_st, _ = engine._inspect_local_db_conn(ro_c)
            finally:
                ro_c.close()
            self.assertEqual(ro_st, "corrupt")

            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r25"):
                    res_p, st_p, _ = engine._probe_local_db(ldir=r25_ldir)
                    self.assertIsNone(res_p)
                    self.assertEqual(st_p, "corrupt")

            r_st = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            st_json = json.loads(r_st.stdout)
            self.assertEqual(st_json["health"], "degraded")
            self.assertFalse(st_json["local"]["integrity_ok"])
            self.assertEqual(st_json["local"]["state"], "corrupt")

    def test_round26_final_convergence(self):
        # F107: build_upstream._validate_source_url / _redact_url_for_error never expose credentials in malformed URLs.
        self.assertEqual(
            build_upstream._redact_url_for_error("https://a.invalid/repo,https://user:SECRET@mirror.invalid/repo"),
            "<redacted invalid URL>",
        )
        self.assertEqual(
            build_upstream._redact_url_for_error("https://a.invalid/repo https://user:SECRET@mirror.invalid/repo"),
            "<redacted invalid URL>",
        )
        for bad_url in (
            "https://a.invalid/repo https://user:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo,https://user:SECRET@mirror.invalid/repo",
            "//user:SECRET@mirror.invalid/repo,https://b.invalid/x",
        ):
            with self.assertRaises(ValueError) as cm_bad:
                build_upstream._validate_source_url(bad_url, 12)
            self.assertNotIn("SECRET", str(cm_bad.exception))
            self.assertIn("<redacted invalid URL>", str(cm_bad.exception))

        # F105: huge bracket prefixes stay strictly O(n) (< 0.5s) in both _strip_leading_wrappers and _redact_url_credentials.
        for huge_in, secrets, must_keep in (
            (("[" * 10000) + "https://a.invalid/repo](docs)", (), ("https://a.invalid/repo](docs)",)),
            (("[" * 5000) + "a b" + ("]" * 5000) + "(docs)", (), ("a b", "(docs)")),
            (
                ("[" * 5000) + "https://u:SECRET@a.invalid/repo" + ("]" * 5000) + "(docs)",
                ("SECRET",),
                ("https://a.invalid/repo", "(docs)"),
            ),
        ):
            t0 = time.monotonic()
            out_s = engine._redact_url_credentials(huge_in)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5, f"bracket input took {elapsed:.3f}s")
            for sec in secrets:
                self.assertNotIn(sec, out_s)
            for keep in must_keep:
                self.assertIn(keep, out_s)

        # F35b: unseparated adjacent Markdown links with URL/credential in 2nd label.
        r26_cases = [
            (
                "[one](https://a.invalid/repo)[https://user:SECRET@mirror.invalid/repo](docs)",
                "[one](https://a.invalid/repo)[https://mirror.invalid/repo](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "(docs)"),
            ),
            (
                "[one](https://a.invalid/repo?q=1)[https://user:SECRET@mirror.invalid/repo](docs)",
                "[one](https://a.invalid/repo)[https://mirror.invalid/repo](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "(docs)"),
            ),
            (
                "[one](https://a.invalid/repo)[https://user:SECRET@mirror.invalid/repo](docs),[two](https://u2:SEC2@b.invalid/y)",
                "[one](https://a.invalid/repo)[https://mirror.invalid/repo](docs),[two](https://b.invalid/y)",
                ("SECRET", "SEC2"),
                ("a.invalid/repo", "mirror.invalid/repo", "b.invalid/y", "(docs)"),
            ),
        ]
        for raw_in, expected_out, secrets, must_keep in r26_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r26",
                "skill_name": "skill-r26",
                "cli_name": "cli-r26",
                "env_prefix": "CLI_R26",
                "local_dir_name": "r26-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r26"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="c" * 40,
            )
            cli = out_dir / "skill-r26" / "scripts" / "cli-r26"
            up_db = out_dir / "skill-r26" / "data" / "upstream.db"
            r26_home = tmp_path / "r26-home"
            (r26_home / ".local" / "bin").mkdir(parents=True)
            (r26_home / ".agents" / "skills").mkdir(parents=True)
            r26_ldir = tmp_path / "r26-local"
            r26_reg = tmp_path / "r26-reg.db"
            env = _isolated_env(r26_home, {
                "CLI_R26_UPSTREAM_DB": str(up_db),
                "CLI_R26_LOCAL_DIR": str(r26_ldir),
                "OPINIONATED_REGISTRY_DB": str(r26_reg),
            })

            # F35b across CLI parser and mocked cmd_update.
            for raw_in, expected_out, secrets, must_keep in r26_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r26_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r26"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)

            # F113: build_db=False refreshes inline pack definition in build_config so update --apply works after router changes.
            pack_v2 = {
                **pack,
                "routers": [
                    {
                        **pack["routers"][0],
                        "description": "Updated packaging router description for Round 26.",
                    },
                    {
                        "name": "python-core-r26",
                        "title": "Python Core R26",
                        "description": "Added Round 26 core router.",
                        "skill": "py-core",
                        "steps": ['Run "{cli_var}" skill py-core first.'],
                    },
                ],
            }
            render_pack.render_pack(pack_v2, out_dir, build_db=False)
            manifest_v2 = json.loads((out_dir / ".skillpack-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                [r["name"] for r in manifest_v2["build_config"]["pack"]["routers"]],
                ["python-packaging", "python-core-r26"],
            )
            r_upd = run_cli(cli, ["update", "--apply", "--no-install", "--json"], env=env)
            self.assertEqual(r_upd.returncode, 0, r_upd.stdout + r_upd.stderr)
            upd_json = json.loads(r_upd.stdout)
            self.assertTrue(upd_json["ok"])

            # F110: legacy relation column without CHECK constraint still rejects BLOB relation as 'corrupt'.
            leg_db = tmp_path / "legacy-rel-blob.db"
            c_leg = sqlite3.connect(str(leg_db))
            c_leg.execute("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c_leg.execute("INSERT INTO local_meta(key, value) VALUES ('schema_version', '1')")
            c_leg.execute(
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)"
            )
            c_leg.execute(
                "INSERT INTO local_entries(id, kind, title, body, source_slug, relation, created_at, updated_at, active) "
                "VALUES ('leg-1', 'override', 'T', 'B', 's', X'4142', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
            )
            c_leg.commit()
            c_leg.close()
            ro_leg = sqlite3.connect(f"{leg_db.resolve().as_uri()}?mode=ro", uri=True)
            try:
                leg_st, _ = engine._inspect_local_db_conn(ro_leg)
            finally:
                ro_leg.close()
            self.assertEqual(leg_st, "corrupt")

            # F112: BLOB in problems.danger is rejected by _validate_upstream_conn and status reports degraded.
            c_bad_up = sqlite3.connect(str(up_db))
            c_bad_up.execute("UPDATE problems SET danger = X'4142'")
            c_bad_up.commit()
            c_bad_up.close()

            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)

            r_st = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            st_json = json.loads(r_st.stdout)
            self.assertEqual(st_json["health"], "degraded")
            self.assertFalse(st_json["upstream"]["integrity_ok"])

    def test_round27_final_convergence(self):
        # F114: _validate_source_url rejects concatenated / credential-bearing path/query/fragment URLs without leaking SECRET.
        build_upstream._validate_source_url("https://example.com/@user/post", 1)
        bad_source_urls = (
            "https://a.invalid/repo,https://user:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo,user:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo/user:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:SECRET@mirror.invalid/ok",
            "https://a.invalid/repo#https://user:SECRET@mirror.invalid/ok",
        )
        for bad_url in bad_source_urls:
            with self.assertRaises(ValueError) as cm_src:
                build_upstream._validate_source_url(bad_url, 7)
            self.assertNotIn("SECRET", str(cm_src.exception), bad_url)

        # F105: unanchored regex removal keeps long bracket/at inputs strictly linear time (< 0.5s).
        for huge_in, expected_out in (
            (
                "[one](https://a.invalid/repo)[" + ("a" * 10000) + "](docs)",
                "[one](https://a.invalid/repo)[" + ("a" * 10000) + "](docs)",
            ),
            (("a" * 10000) + "@/", "<redacted>@/"),
            ("[" * 10000, "[" * 10000),
        ):
            t0 = time.monotonic()
            out_s = engine._redact_url_credentials(huge_in)
            elapsed = time.monotonic() - t0
            self.assertEqual(out_s, expected_out)
            self.assertLess(elapsed, 0.5, f"F105 input took {elapsed:.3f}s")

        # F35b: adjacent Markdown links with spaces in the second label redact SECRET across all output paths.
        r27_cases = [
            (
                "[one](https://a.invalid/repo)[https://user:SECRET@mirror.invalid/repo backup](docs)",
                "[one](https://a.invalid/repo)[https://mirror.invalid/repo backup](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "backup](docs)"),
            ),
            (
                "[one](https://a.invalid/repo)[label=https://user:SECRET@mirror.invalid/repo backup](docs)",
                "[one](https://a.invalid/repo)[label=https://mirror.invalid/repo backup](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "backup](docs)"),
            ),
            (
                "https://a.invalid/repo[https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://a.invalid/repo[https://mirror.invalid/repo backup](docs)",
                ("SECRET",),
                ("a.invalid/repo", "mirror.invalid/repo", "backup](docs)"),
            ),
        ]
        for raw_in, expected_out, secrets, must_keep in r27_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")

            # F114 end-to-end: build() rejects concatenated credential URL in corpus without writing upstream.db.
            bad_corpus = tmp_path / "bad-corpus.jsonl"
            bad_corpus.write_text(
                json.dumps({
                    "slug": "concat-source-url-test",
                    "title": "Concat source URL",
                    "category": "packaging",
                    "symptom": "pip fails",
                    "fix": "fix it",
                    "audit_status": "ok",
                    "sources": ["https://a.invalid/repo,https://user:SECRET@mirror.invalid/repo"],
                }) + "\n",
                encoding="utf-8",
            )
            bad_out_db = tmp_path / "should-not-exist.db"
            with self.assertRaises(ValueError) as cm_bld:
                build_upstream.build(bad_corpus, cats, bad_out_db, skills_dirs=[skills_root])
            self.assertNotIn("SECRET", str(cm_bld.exception))
            self.assertFalse(bad_out_db.exists())

            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )

            # F113: pack_dir=A inline -> pack_path=B/pack.json, pack_dir=B, build_db=False refreshes pack_dir.
            dir_a = tmp_path / "pack-a"
            dir_b = tmp_path / "pack-b"
            for pdir, payload in ((dir_a, b"from-A"), (dir_b, b"from-B")):
                asset_sub = pdir / "extra-assets" / "py-packaging"
                asset_sub.mkdir(parents=True)
                (asset_sub / "note.txt").write_bytes(payload)

            base_sample = _sample_pack()
            pack = {
                **base_sample,
                "pack_id": "py-r27",
                "skill_name": "skill-r27",
                "cli_name": "cli-r27",
                "env_prefix": "CLI_R27",
                "local_dir_name": "r27-local",
                "upstream_repo": "",
                "assets": [
                    *base_sample["assets"],
                    {"skill": "py-packaging", "filename": "note.txt", "source_dir": "extra-assets"},
                ],
            }
            out_dir = tmp_path / "dist-r27"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=dir_a, git_commit="d" * 40,
            )
            cli = out_dir / "skill-r27" / "scripts" / "cli-r27"
            up_db = out_dir / "skill-r27" / "data" / "upstream.db"
            r27_home = tmp_path / "r27-home"
            (r27_home / ".local" / "bin").mkdir(parents=True)
            (r27_home / ".agents" / "skills").mkdir(parents=True)
            r27_ldir = tmp_path / "r27-local"
            r27_reg = tmp_path / "r27-reg.db"
            env = _isolated_env(r27_home, {
                "CLI_R27_UPSTREAM_DB": str(up_db),
                "CLI_R27_LOCAL_DIR": str(r27_ldir),
                "OPINIONATED_REGISTRY_DB": str(r27_reg),
            })

            # F35b across CLI parser and mocked cmd_update.
            for raw_in, expected_out, secrets, must_keep in r27_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r27_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r27"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)

            pack_b_path = dir_b / "pack.json"
            pack_b_path.write_text(json.dumps(pack), encoding="utf-8")
            shutil.rmtree(dir_a / "extra-assets")
            render_pack.render_pack(
                pack, out_dir, build_db=False,
                pack_path=pack_b_path, pack_dir=dir_b,
            )
            manifest_b = json.loads((out_dir / ".skillpack-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_b["build_config"]["pack_path"], str(pack_b_path.resolve()))
            self.assertEqual(manifest_b["build_config"]["pack_dir"], str(dir_b.resolve()))
            self.assertIsNone(manifest_b["build_config"]["pack"])
            r_upd = run_cli(cli, ["update", "--apply", "--no-install", "--json"], env=env)
            self.assertEqual(r_upd.returncode, 0, r_upd.stdout + r_upd.stderr)
            self.assertTrue(json.loads(r_upd.stdout)["ok"])
            c_up_b = sqlite3.connect(str(up_db))
            note_bytes = c_up_b.execute(
                "SELECT content FROM assets WHERE name = 'py-packaging/note.txt'"
            ).fetchone()[0]
            c_up_b.close()
            self.assertEqual(note_bytes, b"from-B")

            # F112: strict asset validation under require_full_schema=True vs diagnostic mode (require_full_schema=False).
            c_asset_bad = sqlite3.connect(str(up_db))
            c_asset_bad.execute("UPDATE assets SET mode = 'badmode', content = 'not-bytes' WHERE name = 'py-packaging/note.txt'")
            c_asset_bad.commit()
            c_asset_bad.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            diag_meta = engine._read_upstream_meta_validated(up_db, require_full_schema=False)
            self.assertEqual(diag_meta["pack_id"], "py-r27")
            # Restore valid asset row before testing F115.
            c_asset_fix = sqlite3.connect(str(up_db))
            c_asset_fix.execute(
                "UPDATE assets SET mode = ?, size = ?, sha256 = ?, content = ? WHERE name = 'py-packaging/note.txt'",
                (0o644, len(b"from-B"), hashlib.sha256(b"from-B").hexdigest(), b"from-B"),
            )
            c_asset_fix.commit()
            c_asset_fix.close()

            # F115: invalid UTF-8 bytes cast as TEXT in problems.danger are rejected before publication and degrade status.
            c_utf8_bad = sqlite3.connect(str(up_db))
            c_utf8_bad.execute("UPDATE problems SET danger = CAST(X'80' AS TEXT)")
            c_utf8_bad.commit()
            c_utf8_bad.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            r_st = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            st_json = json.loads(r_st.stdout)
            self.assertEqual(st_json["health"], "degraded")
            self.assertFalse(st_json["upstream"]["integrity_ok"])

    def test_round28_final_convergence(self):
        # F114 + F117: _validate_source_url rejects // and '=' passwords in query/fragment, stays linear on repeated ':'.
        for good_url in (
            "https://example.com/@user/post",
            "https://example.com/search?email=dev@example.invalid",
            "https://example.com/search?url=https://a.invalid/ok",
        ):
            build_upstream._validate_source_url(good_url, 1)

        for colon_url in (
            "https://a.invalid/repo?" + (":" * 10000),
            "https://a.invalid/repo?" + (":" * 10000) + "@mirror.invalid",
        ):
            t0 = time.monotonic()
            build_upstream._validate_source_url(colon_url, 2)
            self.assertLess(time.monotonic() - t0, 0.5)

        for bad_url in (
            "https://a.invalid/repo?next=//user:SECRET==@mirror.invalid/repo",
            "https://a.invalid/repo?next=user:SECRET==@mirror.invalid/repo",
            "https://a.invalid/repo#user:SECRET==@mirror.invalid/repo",
        ):
            with self.assertRaises(ValueError) as cm_bad:
                build_upstream._validate_source_url(bad_url, 3)
            self.assertNotIn("SECRET", str(cm_bad.exception), bad_url)

        # F105 + F35b: 1200-deep nested Markdown links stay linear without RecursionError, and assignment-prefixed labels redact.
        deep_ok = ("[" * 1200) + "https://a.invalid" + ("](docs)" * 1200)
        deep_sec = ("[" * 1200) + "https://u:SECRET@a.invalid" + ("](docs)" * 1200)
        for huge_in, expected_out in (
            (deep_ok, deep_ok),
            (deep_sec, deep_ok),
            ("https://a.invalid/repo[" + ("a=" * 10000), "https://a.invalid/repo[" + ("a=" * 10000)),
        ):
            t0 = time.monotonic()
            out_s = engine._redact_url_credentials(huge_in)
            elapsed = time.monotonic() - t0
            self.assertEqual(out_s, expected_out)
            self.assertNotIn("SECRET", out_s)
            self.assertLess(elapsed, 0.5, f"F105/F35b input took {elapsed:.3f}s")

        r28_cases = [
            (
                "https://a.invalid/repo[label=https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://a.invalid/repo[label=https://mirror.invalid/repo backup](docs)",
                ("SECRET",),
                ("a.invalid/repo", "label=https://mirror.invalid/repo", "backup](docs)"),
            ),
            (
                "https://a.invalid/repo[label:https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://a.invalid/repo[label:https://mirror.invalid/repo backup](docs)",
                ("SECRET",),
                ("a.invalid/repo", "label:https://mirror.invalid/repo", "backup](docs)"),
            ),
            (
                "https://a.invalid/repo[foo=user:SECRET@mirror.invalid/repo backup](docs)",
                "https://a.invalid/repo[foo=<redacted>@mirror.invalid/repo backup](docs)",
                ("SECRET",),
                ("a.invalid/repo", "foo=<redacted>@mirror.invalid/repo", "backup](docs)"),
            ),
        ]
        for raw_in, expected_out, secrets, must_keep in r28_cases:
            self.assertEqual(engine._redact_url_credentials(raw_in), expected_out, raw_in)
            with self.assertRaises(SystemExit) as cm_die:
                engine._die(raw_in)
            self.assertEqual(str(cm_die.exception), expected_out, raw_in)
            for sec in secrets:
                self.assertNotIn(sec, str(cm_die.exception))
            for keep in must_keep:
                self.assertIn(keep, str(cm_die.exception))

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")

            # F114 end-to-end build() rejection.
            bad_corpus = tmp_path / "bad-r28-corpus.jsonl"
            bad_corpus.write_text(
                json.dumps({
                    "slug": "query-proto-creds",
                    "title": "Query proto creds",
                    "category": "packaging",
                    "symptom": "pip fails",
                    "fix": "fix it",
                    "audit_status": "ok",
                    "sources": ["https://a.invalid/repo?next=//user:SECRET==@mirror.invalid/repo"],
                }) + "\n",
                encoding="utf-8",
            )
            bad_db = tmp_path / "bad-r28.db"
            with self.assertRaises(ValueError) as cm_bld:
                build_upstream.build(bad_corpus, cats, bad_db, skills_dirs=[skills_root])
            self.assertNotIn("SECRET", str(cm_bld.exception))
            self.assertFalse(bad_db.exists())

            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r28",
                "skill_name": "skill-r28",
                "cli_name": "cli-r28",
                "env_prefix": "CLI_R28",
                "local_dir_name": "r28-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r28"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="e" * 40,
            )
            cli = out_dir / "skill-r28" / "scripts" / "cli-r28"
            up_db = out_dir / "skill-r28" / "data" / "upstream.db"
            r28_home = tmp_path / "r28-home"
            (r28_home / ".local" / "bin").mkdir(parents=True)
            (r28_home / ".agents" / "skills").mkdir(parents=True)
            r28_ldir = tmp_path / "r28-local"
            r28_reg = tmp_path / "r28-reg.db"
            env = _isolated_env(r28_home, {
                "CLI_R28_UPSTREAM_DB": str(up_db),
                "CLI_R28_LOCAL_DIR": str(r28_ldir),
                "OPINIONATED_REGISTRY_DB": str(r28_reg),
            })

            # F35b across CLI parser and mocked cmd_update.
            for raw_in, expected_out, secrets, must_keep in r28_cases:
                r_parse = run_cli(cli, ["update", "--json", f"--bogus={raw_in}"], env=env)
                self.assertNotEqual(r_parse.returncode, 0)
                parse_err = json.loads(r_parse.stdout)["error"]
                for sec in secrets:
                    self.assertNotIn(sec, parse_err, raw_in)
                for keep in must_keep:
                    self.assertIn(keep, parse_err, raw_in)

                with mock.patch.dict(
                    os.environ,
                    {**env, "OPINIONATED_UPSTREAM_DB": str(up_db), "OPINIONATED_LOCAL_DIR": str(r28_ldir)},
                    clear=True,
                ):
                    with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r28"):
                        with mock.patch("skillpack.engine._detect_source_repo_dir", return_value=tmp_path):
                            with mock.patch("skillpack.engine._verify_pull_checkout", return_value=("origin", "main")):
                                with mock.patch(
                                    "skillpack.engine.subprocess.run",
                                    return_value=subprocess.CompletedProcess(["git"], 128, "", raw_in + "\n"),
                                ):
                                    buf = []
                                    with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(str(x) for x in a))):
                                        with self.assertRaises(SystemExit) as cm_pull:
                                            engine.cmd_update(
                                                engine.build_parser().parse_args(["update", "--apply", "--pull", "--no-install", "--json"])
                                            )
                                    self.assertNotEqual(cm_pull.exception.code, 0)
                                    err_s = json.loads("\n".join(buf))["error"]
                                    self.assertEqual(err_s, expected_out, raw_in)

            # F116: origin/main legacy JSONL cache with deleted local.jsonl is ignored and cleared on upgrade.
            cache_ldir = tmp_path / "legacy-cache-deleted-jsonl"
            cache_ldir.mkdir(mode=0o700)
            cache_db = cache_ldir / "local.db"
            cc = sqlite3.connect(str(cache_db))
            cc.executescript(
                "CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                "CREATE INDEX idx_local_kind_active ON local_entries(kind, active);"
                "CREATE VIRTUAL TABLE local_fts USING fts5("
                "title, summary, supersedes, tags, body, entry_id UNINDEXED, "
                "tokenize = \"unicode61 remove_diacritics 2\");"
                "INSERT INTO local_meta VALUES ('schema_version', '2'), ('jsonl_size', '99'), ('jsonl_mtime_ns', '1700000000000000000');"
                "INSERT INTO local_entries VALUES ('deleted-ov', 'override', 'Stale Deleted Override', '', 'stale body', 'pip', 'pip', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1);"
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                "SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries;"
            )
            cc.commit()
            cc.close()
            self.assertEqual(engine._inspect_local_db_detail(cache_db)[0], "legacy_cache")
            cache_env = {**env, "CLI_R28_LOCAL_DIR": str(cache_ldir)}
            with mock.patch.dict(os.environ, cache_env, clear=True):
                with mock.patch("skillpack.engine.SKILL_DIR", out_dir / "skill-r28"):
                    self.assertEqual(engine._probe_local_db(ldir=cache_ldir), (None, "missing", ""))
            r_ll = run_cli(cli, ["local", "list", "--all"], env=cache_env)
            self.assertEqual(r_ll.returncode, 0, r_ll.stderr)
            self.assertNotIn("deleted-ov", r_ll.stdout)
            r_del = run_cli(cli, ["local", "delete", "deleted-ov"], env=cache_env)
            self.assertNotEqual(r_del.returncode, 0)
            r_add = run_cli(cli, ["device", "set", "--title", "Fresh", "--body", "fresh-only"], env=cache_env)
            self.assertEqual(r_add.returncode, 0, r_add.stderr)
            cc2 = sqlite3.connect(str(cache_db))
            ids_after = [r[0] for r in cc2.execute("SELECT id FROM local_entries").fetchall()]
            meta_after = dict(cc2.execute("SELECT key, value FROM local_meta").fetchall())
            cc2.close()
            self.assertEqual(ids_after, ["device-fresh"])
            self.assertEqual(meta_after.get("storage_mode"), "sqlite")
            self.assertNotIn("jsonl_size", meta_after)
            self.assertNotIn("jsonl_mtime_ns", meta_after)

            # F118: Invalid UTF-8 in archived local_entries row (active = 0) and local_meta returns 'corrupt'.
            r28_ldir.mkdir(parents=True, exist_ok=True)
            self.assertEqual(run_cli(cli, ["device", "set", "--title", "Keep", "--body", "ok"], env=env).returncode, 0)
            ldb = r28_ldir / "local.db"
            cu = sqlite3.connect(str(ldb))
            cu.execute(
                "INSERT INTO local_entries(id, kind, title, body, created_at, updated_at, active) "
                "VALUES ('bad-f118', 'device', CAST(X'80' AS TEXT), 'body', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 0)"
            )
            cu.commit()
            cu.close()
            ro_u = sqlite3.connect(f"{ldb.resolve().as_uri()}?mode=ro", uri=True)
            try:
                self.assertEqual(engine._inspect_local_db_conn(ro_u)[0], "corrupt")
            finally:
                ro_u.close()
            r_st_u = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st_u.returncode, 0, r_st_u.stderr)
            st_u_json = json.loads(r_st_u.stdout)
            self.assertEqual(st_u_json["health"], "degraded")
            self.assertFalse(st_u_json["local"]["integrity_ok"])
            self.assertEqual(st_u_json["local"]["state"], "corrupt")

            # F112: setuid asset mode 0o4755 fails require_full_schema=True while remaining tolerant for diagnostic mode.
            c_mode = sqlite3.connect(str(up_db))
            c_mode.execute("UPDATE assets SET mode = ? WHERE name = 'py-packaging/scaffold.py'", (0o4755,))
            c_mode.commit()
            c_mode.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            self.assertEqual(engine._read_upstream_meta_validated(up_db, require_full_schema=False)["pack_id"], "py-r28")
            c_mode_fix = sqlite3.connect(str(up_db))
            c_mode_fix.execute("UPDATE assets SET mode = ? WHERE name = 'py-packaging/scaffold.py'", (0o644,))
            c_mode_fix.commit()
            c_mode_fix.close()

            # F119: invalid JSON or non-string-list in skills.files_json fails upstream validation and degrades status.
            for bad_fj in ("not-json", '{"bad": 1}', "[123]"):
                c_fj = sqlite3.connect(str(up_db))
                c_fj.execute("UPDATE skills SET files_json = ? WHERE name = 'py-core'", (bad_fj,))
                c_fj.commit()
                c_fj.close()
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            r_st_fj = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st_fj.returncode, 0, r_st_fj.stderr)
            st_fj_json = json.loads(r_st_fj.stdout)
            self.assertEqual(st_fj_json["health"], "degraded")
            self.assertFalse(st_fj_json["upstream"]["integrity_ok"])

    def test_round29_final_convergence(self):
        # F114 + F117: comma/semicolon in query credential value is caught, and 10,000 repeated '@' stays O(n).
        for bad_q_url in (
            "https://a.invalid/repo?next=user:SEC,RET@mirror.invalid/repo",
            "https://a.invalid/repo?next=user:SEC;RET@mirror.invalid/repo",
            "https://a.invalid/repo#user:SEC,RET@mirror.invalid/repo",
        ):
            with self.assertRaises(ValueError) as cm_q:
                build_upstream._validate_source_url(bad_q_url, 1)
            self.assertNotIn("SEC", str(cm_q.exception))
            self.assertNotIn("RET", str(cm_q.exception))

        build_upstream._validate_source_url("https://example.com/q?a=1,email=dev@example.invalid", 2)

        t0 = time.monotonic()
        build_upstream._validate_source_url("https://a.invalid/repo?" + ("a@" * 10000) + "host", 3)
        self.assertLess(time.monotonic() - t0, 0.5)

        # F35b: Markdown label right after host-only (or host:port) URL splits and redacts credentials.
        for raw_in, exp_out in (
            (
                "https://a.invalid[label=https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://a.invalid[label=https://mirror.invalid/repo backup](docs)",
            ),
            (
                "https://a.invalid:8443[label=https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://a.invalid:8443[label=https://mirror.invalid/repo backup](docs)",
            ),
        ):
            out_r = engine._redact_url_credentials(raw_in)
            self.assertEqual(out_r, exp_out)
            self.assertNotIn("SECRET", out_r)

        # F105: 1200-deep Markdown links with BOTH absolute URL destinations and right-nested wrappers stay O(n) without RecursionError.
        deep_abs = ("[" * 1200) + "https://u:SECRET@a.invalid" + ("](https://b.invalid)" * 1200)
        deep_abs_exp = ("[" * 1200) + "https://a.invalid" + ("](https://b.invalid)" * 1200)
        deep_right = ("[a](" * 1200) + "https://u:SECRET@a.invalid" + (")" * 1200)
        deep_right_exp = ("[a](" * 1200) + "https://a.invalid" + (")" * 1200)
        for huge_in, exp_out in (
            (deep_abs, deep_abs_exp),
            (deep_right, deep_right_exp),
        ):
            t0 = time.monotonic()
            got = engine._redact_url_credentials(huge_in)
            self.assertEqual(got, exp_out)
            self.assertNotIn("SECRET", got)
            self.assertLess(time.monotonic() - t0, 0.5)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r29",
                "skill_name": "skill-r29",
                "cli_name": "cli-r29",
                "env_prefix": "CLI_R29",
                "local_dir_name": "r29-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r29"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="f" * 40,
            )
            cli = out_dir / "skill-r29" / "scripts" / "cli-r29"
            up_db = out_dir / "skill-r29" / "data" / "upstream.db"
            r29_home = tmp_path / "r29-home"
            (r29_home / ".local" / "bin").mkdir(parents=True)
            (r29_home / ".agents" / "skills").mkdir(parents=True)
            r29_ldir = tmp_path / "r29-local"
            r29_reg = tmp_path / "r29-reg.db"
            env = _isolated_env(r29_home, {
                "CLI_R29_UPSTREAM_DB": str(up_db),
                "CLI_R29_LOCAL_DIR": str(r29_ldir),
                "OPINIONATED_REGISTRY_DB": str(r29_reg),
            })

            # F116: 12-column local.db marked storage_mode='jsonl-cache' with existing local.jsonl imports local.jsonl cleanly.
            cache_imp_dir = tmp_path / "cache-12col-import"
            cache_imp_dir.mkdir(mode=0o700)
            cdb = cache_imp_dir / "local.db"
            cc = sqlite3.connect(str(cdb))
            cc.executescript(engine.LOCAL_SCHEMA_SQL)
            cc.execute("INSERT INTO local_meta VALUES ('schema_version', '2'), ('storage_mode', 'jsonl-cache')")
            cc.execute(
                "INSERT INTO local_entries VALUES ('stale-cached', 'device', 'Stale Cached', '', 'stale', 'device', '', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
            )
            cc.execute(
                "INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id) "
                "SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id FROM local_entries;"
            )
            cc.commit()
            cc.close()
            (cache_imp_dir / "local.jsonl").write_text(
                json.dumps({
                    "id": "ov-from-jsonl",
                    "kind": "override",
                    "title": "From JSONL",
                    "body": "Use uv always",
                    "supersedes": "pip",
                    "active": True,
                }) + "\n",
                encoding="utf-8",
            )
            cls, _ = engine._classify_existing_local_db_for_jsonl(cdb)
            self.assertEqual(cls, "empty_or_legacy")
            imp_env = {**env, "CLI_R29_LOCAL_DIR": str(cache_imp_dir)}
            r_imp = run_cli(cli, ["local", "list", "--all"], env=imp_env)
            self.assertEqual(r_imp.returncode, 0, r_imp.stderr)
            self.assertIn("ov-from-jsonl", r_imp.stdout)
            self.assertNotIn("stale-cached", r_imp.stdout)

            # F119: deeply nested files_json ('['*1200 + ']'*1200) raises DatabaseError (not RecursionError) and degrades status --json.
            base_up = tmp_path / "base_up.db"
            shutil.copy2(up_db, base_up)
            cf = sqlite3.connect(str(up_db))
            cf.execute("UPDATE skills SET files_json = ? WHERE name = 'py-core'", (("[" * 1200) + ("]" * 1200),))
            cf.commit()
            cf.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            r_st_nest = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st_nest.returncode, 0, r_st_nest.stderr)
            self.assertEqual(json.loads(r_st_nest.stdout)["health"], "degraded")

            # F120: missing referenced skill_doc ('missing.md') or missing SKILL.md fails require_full_schema=True.
            shutil.copy2(base_up, up_db)
            cm1 = sqlite3.connect(str(up_db))
            cm1.execute("UPDATE skills SET files_json = '[\"SKILL.md\", \"missing.md\"]' WHERE name = 'py-core'")
            cm1.commit()
            cm1.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)

            shutil.copy2(base_up, up_db)
            cm2 = sqlite3.connect(str(up_db))
            cm2.execute("DELETE FROM skill_docs WHERE skill_name = 'py-core' AND filename = 'SKILL.md'")
            cm2.commit()
            cm2.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)

            # F121: asset content mismatch against recorded size or sha256 fails require_full_schema=True while remaining diagnostic under False.
            shutil.copy2(base_up, up_db)
            ca1 = sqlite3.connect(str(up_db))
            ca1.execute("UPDATE assets SET content = ? WHERE name = 'py-packaging/scaffold.py'", (b"tampered",))
            ca1.commit()
            ca1.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            self.assertEqual(engine._read_upstream_meta_validated(up_db, require_full_schema=False)["pack_id"], "py-r29")

            shutil.copy2(base_up, up_db)
            ca2 = sqlite3.connect(str(up_db))
            same_len = b"X" * len(ca2.execute("SELECT content FROM assets WHERE name = 'py-packaging/scaffold.py'").fetchone()[0])
            ca2.execute("UPDATE assets SET content = ? WHERE name = 'py-packaging/scaffold.py'", (same_len,))
            ca2.commit()
            ca2.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            self.assertEqual(engine._read_upstream_meta_validated(up_db, require_full_schema=False)["pack_id"], "py-r29")

    def test_round30_final_convergence(self):
        # F114: parentheses and leading '=' + ':' inside URL query/path must not hide credentials.
        for bad_url in (
            "https://a.invalid/repo?next=user:SEC(RET)@mirror.invalid/repo",
            "https://a.invalid/repo?next=:user:SEC_RET@mirror.invalid/repo",
            "https://a.invalid/user:SEC(RET)@mirror.invalid/repo",
        ):
            with self.assertRaises(ValueError) as cm:
                build_upstream._validate_source_url(bad_url, 1)
            self.assertNotIn("SEC", str(cm.exception))
            self.assertNotIn("RET", str(cm.exception))

        # F35b: host-only and host:port IPv6 literals must split before adjacent Markdown labels.
        for raw_in, exp_out in (
            (
                "https://[::1][label=https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://[::1][label=https://mirror.invalid/repo backup](docs)",
            ),
            (
                "https://[::1]:8443[label=https://user:SECRET@mirror.invalid/repo backup](docs)",
                "https://[::1]:8443[label=https://mirror.invalid/repo backup](docs)",
            ),
        ):
            out = engine._redact_url_credentials(raw_in)
            self.assertEqual(out, exp_out)
            self.assertNotIn("SECRET", out)

        # F122: Markdown label containing multiple URLs redacts all embedded credentials even after outer split.
        md_multi = "https://a.invalid/p[https://b.invalid/p,https://u:SECRET@c.invalid](https://d.invalid)"
        md_out = engine._redact_url_credentials(md_multi)
        self.assertEqual(md_out, "https://a.invalid/p[https://b.invalid/p,https://c.invalid](https://d.invalid)")
        self.assertNotIn("SECRET", md_out)

        # F105: 5000-deep right-nested Markdown links run linearly without quadratic slowdown.
        deep_right_5k = ("[a](" * 5000) + "https://u:SECRET@a.invalid" + (")" * 5000)
        t0 = time.monotonic()
        got_5k = engine._redact_url_credentials(deep_right_5k)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(got_5k, ("[a](" * 5000) + "https://a.invalid" + (")" * 5000))
        self.assertNotIn("SECRET", got_5k)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r30",
                "skill_name": "skill-r30",
                "cli_name": "cli-r30",
                "env_prefix": "CLI_R30",
                "local_dir_name": "r30-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r30"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="a" * 40,
            )
            cli = out_dir / "skill-r30" / "scripts" / "cli-r30"
            up_db = out_dir / "skill-r30" / "data" / "upstream.db"
            r30_home = tmp_path / "r30-home"
            (r30_home / ".local" / "bin").mkdir(parents=True)
            (r30_home / ".agents" / "skills").mkdir(parents=True)
            r30_ldir = tmp_path / "r30-local"
            r30_reg = tmp_path / "r30-reg.db"
            env = _isolated_env(r30_home, {
                "CLI_R30_UPSTREAM_DB": str(up_db),
                "CLI_R30_LOCAL_DIR": str(r30_ldir),
                "OPINIONATED_REGISTRY_DB": str(r30_reg),
            })

            base_up = tmp_path / "base_up.db"
            shutil.copy2(up_db, base_up)

            # F119: deeply nested expected_routers_json degrades status --json cleanly without RecursionError.
            nested_routers = ("[" * 1200) + ("]" * 1200)
            with self.assertRaises(ValueError):
                engine._resolve_pack_info({"expected_routers_json": nested_routers})
            cn = sqlite3.connect(str(up_db))
            cn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('expected_routers_json', ?)", (nested_routers,))
            cn.commit()
            cn.close()
            with self.assertRaises(sqlite3.DatabaseError):
                engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            r_st = run_cli(cli, ["status", "--json"], env=env)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertEqual(json.loads(r_st.stdout)["health"], "degraded")

            # F123: invalid meta JSON container types fail validation before reaching .items() / .get() consumers.
            self.assertEqual(engine._meta_json({"aliases_json": "[]"}, "aliases_json", {}), {})
            for mkey in ("aliases_json", "asset_companions_json", "asset_hints_json"):
                shutil.copy2(base_up, up_db)
                cm = sqlite3.connect(str(up_db))
                cm.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, '[]')", (mkey,))
                cm.commit()
                cm.close()
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=True)
            for mkey in ("topic_aliases_json", "discover_probes_json"):
                shutil.copy2(base_up, up_db)
                cm = sqlite3.connect(str(up_db))
                cm.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, '{}')", (mkey,))
                cm.commit()
                cm.close()
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=True)

            # F124: pre-existing 0644 local.db in 0755 dir is tightened to 0700 / 0600 on write.
            shutil.copy2(base_up, up_db)
            perm_ldir = tmp_path / "perm-local"
            perm_ldir.mkdir(mode=0o755)
            os.chmod(perm_ldir, 0o755)
            perm_db = perm_ldir / "local.db"
            cperm = sqlite3.connect(str(perm_db))
            cperm.executescript(engine.LOCAL_SCHEMA_SQL)
            cperm.execute("INSERT INTO local_meta VALUES ('schema_version', '2')")
            cperm.commit()
            cperm.close()
            os.chmod(perm_db, 0o644)
            perm_env = {**env, "CLI_R30_LOCAL_DIR": str(perm_ldir)}
            r_add = run_cli(
                cli,
                ["device", "set", "--id", "perm-check", "--title", "Perm check", "--body", "Private body"],
                env=perm_env,
            )
            self.assertEqual(r_add.returncode, 0, r_add.stderr)
            self.assertEqual(stat.S_IMODE(os.stat(perm_ldir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(perm_db).st_mode), 0o600)
            for side in ("local.db-wal", "local.db-shm"):
                sp = perm_ldir / side
                if sp.exists():
                    self.assertEqual(stat.S_IMODE(os.stat(sp).st_mode), 0o600)

    def test_round31_final_convergence(self):
        # F114: trailing ';' or ',' after password inside URL path does not mask credentials.
        for bad_path_url in (
            "https://a.invalid/user:SECRET;@mirror.invalid/repo",
            "https://a.invalid/user:SECRET,@mirror.invalid/repo",
        ):
            with self.assertRaises(ValueError) as cm_u:
                build_upstream._validate_source_url(bad_path_url, 1)
            self.assertNotIn("SECRET", str(cm_u.exception))

        # F35b: Markdown emphasis markers before embedded URLs or credentials still split and redact SECRET.
        for raw_in, exp_out in (
            (
                "https://a.invalid/p[**https://user:SECRET@mirror.invalid/repo** backup](docs)",
                "https://a.invalid/p[**https://mirror.invalid/repo** backup](docs)",
            ),
            (
                "https://a.invalid/p[**user:SECRET@mirror.invalid/repo** backup](docs)",
                "https://a.invalid/p[**<redacted>@mirror.invalid/repo** backup](docs)",
            ),
        ):
            got = engine._redact_url_credentials(raw_in)
            self.assertEqual(got, exp_out)
            self.assertNotIn("SECRET", got)

        # F105: 5000-deep right-nested Markdown with URL labels runs in O(n log n) without quadratic behavior.
        deep_url_right = ("[https://a.invalid](" * 5000) + "https://u:SECRET@b.invalid" + (")" * 5000)
        deep_url_exp = ("[https://a.invalid](" * 5000) + "https://b.invalid" + (")" * 5000)
        t0 = time.monotonic()
        got_right = engine._redact_url_credentials(deep_url_right)
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(got_right, deep_url_exp)
        self.assertNotIn("SECRET", got_right)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r31",
                "skill_name": "skill-r31",
                "cli_name": "cli-r31",
                "env_prefix": "CLI_R31",
                "local_dir_name": "r31-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r31"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="b" * 40,
            )
            cli = out_dir / "skill-r31" / "scripts" / "cli-r31"
            up_db = out_dir / "skill-r31" / "data" / "upstream.db"
            r31_home = tmp_path / "r31-home"
            (r31_home / ".local" / "bin").mkdir(parents=True)
            (r31_home / ".agents" / "skills").mkdir(parents=True)
            r31_reg = tmp_path / "r31-reg.db"
            base_up = tmp_path / "base_up.db"
            shutil.copy2(up_db, base_up)

            # F125: Populated 10-column legacy v1 local.db without cache marker preserves SQLite rows even with empty local.jsonl.
            leg_ldir = tmp_path / "r31-leg-local"
            leg_ldir.mkdir(mode=0o700)
            leg_db = leg_ldir / "local.db"
            cleg = sqlite3.connect(str(leg_db))
            cleg.executescript(
                "CREATE TABLE local_entries ("
                "id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'logbook')), "
                "title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
            )
            cleg.execute(
                "INSERT INTO local_entries VALUES ('keep-v1-rec', 'logbook', 'Keep V1', '', 'Body V1', 'logbook', '', "
                "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
            )
            cleg.commit()
            cleg.close()
            (leg_ldir / "local.jsonl").write_text("", encoding="utf-8")
            env_leg = _isolated_env(r31_home, {
                "CLI_R31_UPSTREAM_DB": str(up_db),
                "CLI_R31_LOCAL_DIR": str(leg_ldir),
                "OPINIONATED_REGISTRY_DB": str(r31_reg),
            })
            r_list = run_cli(cli, ["log", "list"], env=env_leg)
            self.assertEqual(r_list.returncode, 0, r_list.stderr)
            self.assertIn("keep-v1-rec", r_list.stdout)

            # F120: Missing SKILL.md / incomplete files_json fails partial validation too, and cmd_skill never hits TypeError.
            for sql_stmt in (
                "DELETE FROM skill_docs WHERE skill_name = 'py-core' AND filename = 'SKILL.md'",
                "UPDATE skills SET files_json = '[]' WHERE name = 'py-core'",
            ):
                shutil.copy2(base_up, up_db)
                c120 = sqlite3.connect(str(up_db))
                c120.execute(sql_stmt)
                c120.commit()
                c120.close()
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=False)
                r_sk = run_cli(cli, ["skill", "py-core"], env=env_leg)
                self.assertNotEqual(r_sk.returncode, 0)
                self.assertNotIn("TypeError", r_sk.stderr)
                self.assertNotIn("Traceback", r_sk.stderr)

            # F119: Deeply nested .skillpack-manifest.json returns structured JSON in status --json and update --apply --json.
            shutil.copy2(base_up, up_db)
            manifest_path = out_dir / ".skillpack-manifest.json"
            manifest_path.write_text(("[" * 1200) + ("]" * 1200), encoding="utf-8")
            r_st = run_cli(cli, ["status", "--json"], env=env_leg)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertNotIn("Traceback", r_st.stderr)
            self.assertIsInstance(json.loads(r_st.stdout), dict)
            r_upd = run_cli(cli, ["update", "--apply", "--json"], env=env_leg)
            self.assertNotEqual(r_upd.returncode, 0)
            self.assertNotIn("Traceback", r_upd.stderr)
            upd_payload = json.loads(r_upd.stdout)
            self.assertFalse(upd_payload["ok"])

    def test_round32_final_convergence(self):
        # F114: fragments allow '&' inside passwords while still allowing email/key=val params without ':'.
        with self.assertRaises(ValueError) as cm_frag:
            build_upstream._validate_source_url("https://a.invalid/repo#user:SEC&RET@mirror.invalid/repo", 1)
        self.assertNotIn("SEC", str(cm_frag.exception))
        self.assertNotIn("RET", str(cm_frag.exception))
        build_upstream._validate_source_url("https://a.invalid/repo#a=1&email=dev@example.invalid", 2)

        # F35b: parenthesized wrappers inside Markdown labels still split and redact embedded URLs/credentials.
        for raw_in, exp_out in (
            (
                "https://a.invalid/p[(https://user:SECRET@mirror.invalid/repo) backup](docs)",
                "https://a.invalid/p[(https://mirror.invalid/repo) backup](docs)",
            ),
            (
                "https://a.invalid/p[(user:SECRET@mirror.invalid/repo) backup](docs)",
                "https://a.invalid/p[(<redacted>@mirror.invalid/repo) backup](docs)",
            ),
        ):
            got = engine._redact_url_credentials(raw_in)
            self.assertEqual(got, exp_out)
            self.assertNotIn("SECRET", got)

        # F105: nested Markdown frames with many non-credential '/@x' markers stay sub-linear per frame.
        many_at = ("[" * 2500) + ("/@x" * 2500) + "u:SECRET@h.invalid" + ("](docs)" * 2500)
        t0 = time.monotonic()
        engine._redact_url_credentials(many_at)
        self.assertLess(time.monotonic() - t0, 0.5)

        many_at_comma = ("[" * 2500) + ("/@x" * 2500) + ",u:SECRET@h.invalid" + ("](docs)" * 2500)
        many_at_comma_exp = ("[" * 2500) + ("/@x" * 2500) + ",<redacted>@h.invalid" + ("](docs)" * 2500)
        t1 = time.monotonic()
        got_at = engine._redact_url_credentials(many_at_comma)
        self.assertLess(time.monotonic() - t1, 0.5)
        self.assertEqual(got_at, many_at_comma_exp)
        self.assertNotIn("SECRET", got_at)

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "python-package-installation-failure-on-linux",
                    "title": "Install failed",
                    "category": "packaging",
                    "symptom": "pip fails on linux",
                    "fix": "install build-essential",
                    "audit_status": "ok",
                    "sources": ["https://example.com/linux"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r32",
                "skill_name": "skill-r32",
                "cli_name": "cli-r32",
                "env_prefix": "CLI_R32",
                "local_dir_name": "r32-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r32"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="c" * 40,
            )
            cli = out_dir / "skill-r32" / "scripts" / "cli-r32"
            up_db = out_dir / "skill-r32" / "data" / "upstream.db"
            r32_home = tmp_path / "r32-home"
            (r32_home / ".local" / "bin").mkdir(parents=True)
            (r32_home / ".agents" / "skills").mkdir(parents=True)
            r32_ldir = tmp_path / "r32-local"
            r32_reg = tmp_path / "r32-reg.db"
            env = _isolated_env(r32_home, {
                "CLI_R32_UPSTREAM_DB": str(up_db),
                "CLI_R32_LOCAL_DIR": str(r32_ldir),
                "OPINIONATED_REGISTRY_DB": str(r32_reg),
            })
            base_up = tmp_path / "base_up.db"
            shutil.copy2(up_db, base_up)

            # F126: out-of-range or non-integer skill_sections.level fails both partial and full validation cleanly.
            for bad_lvl in (9223372036854775807, "invalid"):
                shutil.copy2(base_up, up_db)
                cl = sqlite3.connect(str(up_db))
                cl.execute("UPDATE skill_sections SET level = ?", (bad_lvl,))
                cl.commit()
                cl.close()
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=False)
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=True)
                r_toc = run_cli(cli, ["skill", "py-core", "--toc"], env=env)
                self.assertNotEqual(r_toc.returncode, 0)
                self.assertNotIn("OverflowError", r_toc.stderr)
                self.assertNotIn("Traceback", r_toc.stderr)

            # F119: deeply nested pack.json referenced by pack_path returns structured JSON error in update --apply --json.
            shutil.copy2(base_up, up_db)
            deep_pack_cfg = tmp_path / "deep-pack.json"
            deep_pack_cfg.write_text(("[" * 1200) + ("]" * 1200), encoding="utf-8")
            manifest_path = out_dir / ".skillpack-manifest.json"
            mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
            mdata["build_config"]["pack_path"] = str(deep_pack_cfg)
            mdata["build_config"]["pack"] = None
            manifest_path.write_text(json.dumps(mdata), encoding="utf-8")
            r_upd = run_cli(cli, ["update", "--apply", "--json"], env=env)
            self.assertNotEqual(r_upd.returncode, 0)
            self.assertNotIn("Traceback", r_upd.stderr)
            self.assertFalse(json.loads(r_upd.stdout)["ok"])

    def test_round33_final_convergence(self):
        # F114 + F127: empty-username credentials rejected while valid fragment parameters preserved.
        base_rec = {
            "slug": "r33-url-cred-check",
            "title": "R33 check",
            "category": "packaging",
            "symptom": "sym",
            "fix": "fix",
            "audit_status": "ok",
        }
        for bad_url in (
            "https://a.invalid/repo?next=:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo?:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo#next=:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo#user:SEC&RET@mirror.invalid/repo",
            "https://a.invalid/repo#user:SEC&a=b@mirror.invalid/repo",
            "https://a.invalid/repo#time=12:30&next=:SECRET@mirror.invalid/repo",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                build_upstream.norm_problem({**base_rec, "sources": [bad_url]}, 1, {"packaging"})

        for good_url in (
            "https://a.invalid/repo#time=12:30&email=dev@example.invalid",
            "https://a.invalid/repo#time=12:30&foo=bar&email=dev@example.invalid",
            "https://a.invalid/repo?next=:@mirror.invalid/repo",
        ):
            normed = build_upstream.norm_problem({**base_rec, "sources": [good_url]}, 1, {"packaging"})
            self.assertEqual(normed["sources"], [good_url])

        t_col = time.monotonic()
        col_url = "https://a.invalid/repo?" + (":" * 10000) + "@mirror.invalid"
        norm_col = build_upstream.norm_problem({**base_rec, "sources": [col_url]}, 1, {"packaging"})
        self.assertLess(time.monotonic() - t_col, 0.5)
        self.assertEqual(norm_col["sources"], [col_url])

        # F35b: function wrappers inside Markdown labels redact credentials.
        for inp, exp in (
            (
                "https://a.invalid/p[see(https://user:SECRET@mirror.invalid/repo) backup](docs)",
                "https://a.invalid/p[see(https://mirror.invalid/repo) backup](docs)",
            ),
            (
                "https://a.invalid/p[see(https://user:SECRET@mirror.invalid/repo)](docs)",
                "https://a.invalid/p[see(https://mirror.invalid/repo)](docs)",
            ),
            (
                "https://a.invalid/p[see(user:SECRET@mirror.invalid/repo) backup](docs)",
                "https://a.invalid/p[see(<redacted>@mirror.invalid/repo) backup](docs)",
            ),
        ):
            got = engine._redact_url_credentials(inp)
            self.assertNotIn("SECRET", got)
            self.assertEqual(got, exp)

        # F105: comma-separated and repeated "](" URL paths run in linear time while redacting trailing credentials.
        t0 = time.monotonic()
        r0 = engine._redact_url_credentials("https://a.invalid/p" + (",x" * 10000))
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(r0.startswith("https://a.invalid/p"))

        t1 = time.monotonic()
        r1 = engine._redact_url_credentials("https://a.invalid/p" + (",x" * 10000) + ",https://u:SECRET@b.invalid")
        self.assertLess(time.monotonic() - t1, 0.5)
        self.assertNotIn("SECRET", r1)
        self.assertTrue(r1.endswith(",https://b.invalid"), msg=r1)

        t2 = time.monotonic()
        r2 = engine._redact_url_credentials("https://a.invalid" + (",x" * 10000) + ",https://u:SECRET@b.invalid")
        self.assertLess(time.monotonic() - t2, 0.5)
        self.assertNotIn("SECRET", r2)
        self.assertTrue(r2.endswith(",https://b.invalid"), msg=r2)

        t3 = time.monotonic()
        r3 = engine._redact_url_credentials("https://a.invalid/p" + ("](x" * 10000) + ",https://u:SECRET@b.invalid")
        self.assertLess(time.monotonic() - t3, 0.5)
        self.assertNotIn("SECRET", r3)
        self.assertTrue(r3.endswith(",https://b.invalid"), msg=r3)

        # F128: NULL problem_sources.url rejected cleanly in both validation modes and local clone.
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "r33-null-url-prob",
                    "title": "Null source test",
                    "category": "packaging",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com/ok"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r33",
                "skill_name": "skill-r33",
                "cli_name": "cli-r33",
                "env_prefix": "CLI_R33",
                "local_dir_name": "r33-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r33"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="c" * 40,
            )
            cli = out_dir / "skill-r33" / "scripts" / "cli-r33"
            up_db = out_dir / "skill-r33" / "data" / "upstream.db"
            r33_home = tmp_path / "r33-home"
            (r33_home / ".local" / "bin").mkdir(parents=True)
            (r33_home / ".agents" / "skills").mkdir(parents=True)
            env = _isolated_env(r33_home, {
                "CLI_R33_UPSTREAM_DB": str(up_db),
                "CLI_R33_LOCAL_DIR": str(tmp_path / "r33-local"),
                "OPINIONATED_REGISTRY_DB": str(tmp_path / "r33-reg.db"),
            })
            c = sqlite3.connect(str(up_db))
            c.executescript(
                "DROP TABLE problem_sources;"
                "CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT);"
                "INSERT INTO problem_sources VALUES (1, NULL);"
            )
            c.commit()
            c.close()
            for req_full in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=req_full)
            r_clone = run_cli(cli, ["local", "clone", "r33-null-url-prob"], env=env)
            self.assertNotEqual(r_clone.returncode, 0)
            self.assertNotIn("TypeError", r_clone.stderr)
            self.assertNotIn("Traceback", r_clone.stderr)

    def test_round34_final_convergence(self):
        # F35b: non-IPv6 colon prefixes inside brackets must not suppress wrapper redaction, while valid IPv6 stays intact.
        got_db = engine._redact_url_credentials(
            "https://a.invalid/p[db:https://user:SECRET@mirror.invalid/repo backup](docs)"
        )
        self.assertNotIn("SECRET", got_db)
        self.assertEqual(got_db, "https://a.invalid/p[db:https://mirror.invalid/repo backup](docs)")
        self.assertEqual(
            engine._redact_url_credentials("https://[::1]:8080/p"),
            "https://[::1]:8080/p",
        )

        # F114: repeated-colon password with non-empty username rejected; pure colon flood without username allowed.
        base_rec = {
            "slug": "r34-cred-check",
            "title": "R34 check",
            "category": "packaging",
            "symptom": "sym",
            "fix": "fix",
            "audit_status": "ok",
        }
        for bad_url in (
            "https://a.invalid/repo?next=user::@mirror.invalid/repo",
            "https://a.invalid/repo?next=:SECRET@mirror.invalid/repo",
            "https://a.invalid/repo#next=user::@mirror.invalid/repo",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                build_upstream.norm_problem({**base_rec, "sources": [bad_url]}, 1, {"packaging"})
        col_url = "https://a.invalid/repo?" + (":" * 10000) + "@mirror.invalid"
        self.assertEqual(
            build_upstream.norm_problem({**base_rec, "sources": [col_url]}, 1, {"packaging"})["sources"],
            [col_url],
        )

        # F105: comma-separated paths without '@' and deeply nested function wrappers run in linear time.
        t0 = time.monotonic()
        r0 = engine._redact_url_credentials("https://a.invalid/p" + (",x" * 20000))
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertTrue(r0.startswith("https://a.invalid/p"))

        t1 = time.monotonic()
        r1 = engine._redact_url_credentials(("f(" * 4000) + "a(b)@h.invalid")
        self.assertLess(time.monotonic() - t1, 0.5)
        self.assertEqual(r1, ("f(" * 4000) + "a(b)@h.invalid")

        t2 = time.monotonic()
        r2 = engine._redact_url_credentials(("f(" * 4000) + "u:SECRET(x)@h.invalid")
        self.assertLess(time.monotonic() - t2, 0.5)
        self.assertNotIn("SECRET", r2)

        # F129 + F130: NULL skills.description and empty/blank problem_sources.url fail validation cleanly.
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            skills_root = tmp_path / "skills"
            _write_sample_skills(skills_root)
            cats = tmp_path / "categories.json"
            cats.write_text(json.dumps({"packaging": "Packaging"}), encoding="utf-8")
            corpus = tmp_path / "corpus.jsonl"
            corpus.write_text(
                json.dumps({
                    "slug": "r34-blank-src",
                    "title": "Blank src test",
                    "category": "packaging",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com/ok"],
                }) + "\n",
                encoding="utf-8",
            )
            pack = {
                **_sample_pack(),
                "pack_id": "py-r34",
                "skill_name": "skill-r34",
                "cli_name": "cli-r34",
                "env_prefix": "CLI_R34",
                "local_dir_name": "r34-local",
                "upstream_repo": "",
            }
            out_dir = tmp_path / "dist-r34"
            render_pack.render_pack(
                pack, out_dir, build_db=True,
                corpus_path=corpus, categories_path=cats, skills_dirs=[skills_root],
                pack_dir=REPO_ROOT, git_commit="c" * 40,
            )
            cli = out_dir / "skill-r34" / "scripts" / "cli-r34"
            up_db = out_dir / "skill-r34" / "data" / "upstream.db"
            r34_home = tmp_path / "r34-home"
            (r34_home / ".local" / "bin").mkdir(parents=True)
            (r34_home / ".agents" / "skills").mkdir(parents=True)
            env = _isolated_env(r34_home, {
                "CLI_R34_UPSTREAM_DB": str(up_db),
                "CLI_R34_LOCAL_DIR": str(tmp_path / "r34-local"),
                "OPINIONATED_REGISTRY_DB": str(tmp_path / "r34-reg.db"),
            })
            base_up = tmp_path / "base_r34_up.db"
            shutil.copy2(up_db, base_up)

            # F129: NULL skills.description fails both validation modes and skill list without TypeError.
            c = sqlite3.connect(str(up_db))
            c.executescript(
                "CREATE TABLE skills_tmp AS SELECT * FROM skills;"
                "DROP TABLE skills;"
                "CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);"
                "INSERT INTO skills SELECT name, NULL, files_json FROM skills_tmp;"
                "DROP TABLE skills_tmp;"
            )
            c.commit()
            c.close()
            for req_full in (False, True):
                with self.assertRaises(sqlite3.DatabaseError):
                    engine._read_upstream_meta_validated(up_db, require_full_schema=req_full)
            r_skill = run_cli(cli, ["skill"], env=env)
            self.assertNotEqual(r_skill.returncode, 0)
            self.assertNotIn("TypeError", r_skill.stderr)
            self.assertNotIn("Traceback", r_skill.stderr)

            # F130: blank and non-ASCII-space whitespace-only problem_sources.url fail both validation modes and get without citing empty source.
            for bad_src in ("", "   ", "\t", "\n", "\r\n\t", "\u00a0", "\u3000"):
                shutil.copy2(base_up, up_db)
                c = sqlite3.connect(str(up_db))
                c.execute("UPDATE problem_sources SET url = ?", (bad_src,))
                c.commit()
                c.close()
                for req_full in (False, True):
                    with self.assertRaises(sqlite3.DatabaseError):
                        engine._read_upstream_meta_validated(up_db, require_full_schema=req_full)
                r_get = run_cli(cli, ["get", "r34-blank-src"], env=env)
                self.assertNotEqual(r_get.returncode, 0)
                self.assertNotIn("Traceback", r_get.stderr)

    def test_round35_final_convergence(self):
        # F35b: Typographic quotation marks inside Markdown labels or directly adjacent to URLs still split and redact credentials.
        for raw_in, exp_out in (
            (
                "https://a.invalid/p[\u201chttps://user:SECRET@mirror.invalid/repo\u201d backup](docs)",
                "https://a.invalid/p[\u201chttps://mirror.invalid/repo\u201d backup](docs)",
            ),
            (
                "https://a.invalid/p[\u2018https://user:SECRET@mirror.invalid/repo\u2019 backup](docs)",
                "https://a.invalid/p[\u2018https://mirror.invalid/repo\u2019 backup](docs)",
            ),
            (
                "https://a.invalid/p[\u00abhttps://user:SECRET@mirror.invalid/repo\u00bb backup](docs)",
                "https://a.invalid/p[\u00abhttps://mirror.invalid/repo\u00bb backup](docs)",
            ),
            (
                "https://a.invalid/p\u201chttps://user:SECRET@mirror.invalid/repo\u201d",
                "https://a.invalid/p\u201chttps://mirror.invalid/repo\u201d",
            ),
            (
                "https://a.invalid/p?q=\u201cx\u201d&token=SECRET",
                "https://a.invalid/p",
            ),
        ):
            got = engine._redact_url_credentials(raw_in)
            self.assertNotIn("SECRET", got, raw_in)
            self.assertEqual(got, exp_out)

        # F114 + F131: Percent-encoded credentials in query/path/fragment are rejected, while independent query/fragment parameters are accepted.
        for bad_url in (
            "https://a.invalid/repo?next=https%3A%2F%2Fuser%3ASECRET%40mirror.invalid%2Frepo",
            "https://a.invalid/repo?next=https%253A%252F%252Fuser%253ASECRET%2540mirror.invalid%252Frepo",
            "https://a.invalid/repo?next=user%3ASEC%26RET%40mirror.invalid%2Frepo",
            "https://a.invalid/repo?next=%2F%2Fuser%40mirror.invalid%2Frepo",
            "https://a.invalid/p/https%3A%2F%2Fuser%3ASECRET%40mirror.invalid/repo",
            "https://a.invalid/p/user%3ASECRET%40mirror.invalid",
            "https://a.invalid/repo#next=https%3A%2F%2Fuser%3ASECRET%40mirror.invalid%2Frepo",
        ):
            with self.assertRaises(ValueError) as cm_enc:
                build_upstream._validate_source_url(bad_url, 1)
            self.assertNotIn("SECRET", str(cm_enc.exception), bad_url)
            self.assertNotIn("RET", str(cm_enc.exception), bad_url)

        for good_url in (
            "https://example.com/search?url=https://a.invalid/ok&email=dev@example.invalid",
            "https://example.com/search?url=https%3A%2F%2Fa.invalid%2Fok&email=dev%40example.invalid",
            "https://example.com/search#url=https://a.invalid/ok&email=dev@example.invalid",
            "https://example.com/docs/foo%2Fbar?email=dev@example.invalid",
        ):
            build_upstream._validate_source_url(good_url, 2)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prob_path = tmp_path / "problems.jsonl"
            cat_path = tmp_path / "categories.json"
            up_db = tmp_path / "up.db"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            prob_path.write_text(
                json.dumps({
                    "slug": "enc-src",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://a.invalid/repo?next=https%3A%2F%2Fuser%3ASECRET%40mirror.invalid%2Frepo"],
                }) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as cm_bld:
                build_upstream.build(prob_path, cat_path, up_db)
            self.assertIn("invalid source URL", str(cm_bld.exception))
            self.assertNotIn("SECRET", str(cm_bld.exception))
            self.assertFalse(up_db.exists())

        # F105: Large repeated '[' and ']' prefixes stay linear and redact embedded credentials.
        for huge_in, exp_out in (
            ("[" * 25000, "[" * 25000),
            (("]" * 25000) + "x](https://a.invalid)", ("]" * 25000) + "x](https://a.invalid)"),
            (("]" * 25000) + "x](https://u:SECRET@a.invalid)", ("]" * 25000) + "x](https://a.invalid)"),
        ):
            t0 = time.monotonic()
            got = engine._redact_url_credentials(huge_in)
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(got, exp_out)

    def test_round36_final_convergence(self):
        # F35b: Adjacent single-quoted URLs split and redact credentials without breaking apostrophes or query stripping.
        for raw_in, exp_out in (
            (
                "https://a.invalid/p'https://user:SECRET@mirror.invalid/repo'",
                "https://a.invalid/p'https://mirror.invalid/repo'",
            ),
            (
                "https://en.wikipedia.org/wiki/O'Brien",
                "https://en.wikipedia.org/wiki/O'Brien",
            ),
            (
                "https://a.invalid/p?q='x'&token=SECRET",
                "https://a.invalid/p",
            ),
        ):
            got = engine._redact_url_credentials(raw_in)
            self.assertNotIn("SECRET", got, raw_in)
            self.assertEqual(got, exp_out)

        # F114: Encoded '&key=val' inside fragment credentials cannot reset scanner state; end-to-end build fails on URL.
        for bad_url in (
            "https://a.invalid/repo#next=user%3ASECRET%26x%3D1%40mirror.invalid",
            "https://a.invalid/repo#next=user:SECRET&x=1@mirror.invalid",
        ):
            with self.assertRaises(ValueError) as cm_frag:
                build_upstream._validate_source_url(bad_url, 1)
            self.assertIn("invalid source URL", str(cm_frag.exception), bad_url)
            self.assertNotIn("SECRET", str(cm_frag.exception), bad_url)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prob_path = tmp_path / "problems.jsonl"
            cat_path = tmp_path / "categories.json"
            up_db = tmp_path / "up.db"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            prob_path.write_text(
                json.dumps({
                    "slug": "frag-enc-src",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://a.invalid/repo#next=user%3ASECRET%26x%3D1%40mirror.invalid"],
                }) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as cm_bld:
                build_upstream.build(prob_path, cat_path, up_db)
            self.assertIn("invalid source URL", str(cm_bld.exception))
            self.assertNotIn("SECRET", str(cm_bld.exception))
            self.assertFalse(up_db.exists())

        # F131: Valid fragment parameters with explicit ports and independent email parameter are accepted.
        for good_url in (
            "https://example.com/search#url=https://a.invalid:443&email=dev@example.invalid",
            "https://example.com/search#url=https://[::1]:443/ok&email=dev@example.invalid",
            "https://example.com/search#url=https%3A%2F%2Fa.invalid%3A443&email=dev%40example.invalid",
        ):
            build_upstream._validate_source_url(good_url, 2)

        # F105: Repeated markdown link tail closures stay O(n) across shared _MD_TAIL_FORBID_RE scan.
        for huge_in, exp_out in (
            ("https://a.invalid/p" + ("](https://a.invalid/p)" * 8000), "https://a.invalid/p" + ("](https://a.invalid/p)" * 8000)),
            ("https://a.invalid/p" + ("](https://u:SECRET@a.invalid/p)" * 2000), "https://a.invalid/p" + ("](https://a.invalid/p)" * 2000)),
        ):
            t0 = time.monotonic()
            got = engine._redact_url_credentials(huge_in)
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertNotIn("SECRET", got)
            self.assertEqual(got, exp_out)

    def test_round37_final_convergence(self):
        # F114 + F131: Evaluate _piece_is_safe_fragment_param_end across percent-decoded variants.
        bad_url = "https://a.invalid/repo#next=user%3ASECRET&x=1@mirror.invalid"
        with self.assertRaises(ValueError) as cm_bad:
            build_upstream._validate_source_url(bad_url, 1)
        self.assertIn("invalid source URL", str(cm_bad.exception))
        self.assertNotIn("SECRET", str(cm_bad.exception))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prob_path = tmp_path / "problems.jsonl"
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")

            bad_db = tmp_path / "bad.db"
            prob_path.write_text(
                json.dumps({
                    "slug": "frag-r37-bad",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": [bad_url],
                }) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as cm_bld:
                build_upstream.build(prob_path, cat_path, bad_db)
            self.assertIn("invalid source URL", str(cm_bld.exception))
            self.assertNotIn("SECRET", str(cm_bld.exception))
            self.assertFalse(bad_db.exists())

            good_urls = [
                "https://example.com/search#url=https%3A%2F%2Fa.invalid:443&email=dev@example.invalid",
                "https://example.com/search#url=https%3A%2F%2Fa.invalid%3A443&email=dev@example.invalid",
            ]
            for g in good_urls:
                build_upstream._validate_source_url(g, 2)
            good_db = tmp_path / "good.db"
            prob_path.write_text(
                json.dumps({
                    "slug": "frag-r37-good",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": good_urls,
                }) + "\n",
                encoding="utf-8",
            )
            build_upstream.build(prob_path, cat_path, good_db)
            self.assertTrue(good_db.is_file())

            # F35b: Pipe delimiter splits adjacent table-cell URLs while preserving in-query '?q=a|b&token=SECRET' redaction.
            for raw_in, exp_out in (
                ("https://a.invalid/p|https://user:SECRET@mirror.invalid/repo", "https://a.invalid/p|https://mirror.invalid/repo"),
                ("|https://user:SECRET1@a.invalid/p|https://user:SECRET2@b.invalid/p|", "|https://a.invalid/p|https://b.invalid/p|"),
                ("https://a.invalid/p|user:SECRET@b.invalid/repo", "https://a.invalid/p|<redacted>@b.invalid/repo"),
                ("https://a.invalid/p?q=a|b&token=SECRET", "https://a.invalid/p"),
            ):
                got = engine._redact_url_credentials(raw_in)
                self.assertNotIn("SECRET", got, raw_in)
                self.assertEqual(got, exp_out)

            # F105: Quoted markdown links initialize shared bracket_matches at most once on full body (linear O(n)).
            quoted_md = "https://a.invalid/p" + ",'[https://b.invalid](https://c.invalid/p)'" * 2000
            with mock.patch.object(engine, "_compute_bracket_matches", wraps=engine._compute_bracket_matches) as spy_bm:
                t0 = time.monotonic()
                got_md = engine._redact_url_credentials(quoted_md)
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(got_md, quoted_md)
                full_calls = [c for c in spy_bm.call_args_list if len(c.args[0]) > len(quoted_md) // 2]
                self.assertLessEqual(len(full_calls), 1)
                self.assertLess(sum(len(c.args[0]) for c in spy_bm.call_args_list), len(quoted_md) * 3)

            # F5: In-place edit to pack.json changing pack_id (with same pack_path and skill_name) discards build_config.
            pack_cfg = {
                "pack_id": "pack-r37-one",
                "product": "pack-r37-prod",
                "display_name": "Pack R37",
                "skill_name": "pack-r37",
                "cli_name": "packr37",
                "description": "Round 37 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = tmp_path / "out-pack"
            render_pack.render_pack(
                pack_cfg,
                out_pack,
                build_db=True,
                corpus_path=prob_path,
                categories_path=cat_path,
                pack_path=pack_json,
                pack_dir=tmp_path,
            )
            self.assertIn("build_config", json.loads((out_pack / ".skillpack-manifest.json").read_text(encoding="utf-8")))

            # Non-identity update with same pack_path preserves build_config.
            pack_cfg_keep = {**pack_cfg, "invariants": ["Keep paths very clean."]}
            pack_json.write_text(json.dumps(pack_cfg_keep), encoding="utf-8")
            render_pack.render_pack(
                pack_cfg_keep,
                out_pack,
                build_db=False,
                pack_path=pack_json,
                pack_dir=tmp_path,
            )
            self.assertIn("build_config", json.loads((out_pack / ".skillpack-manifest.json").read_text(encoding="utf-8")))

            # In-place pack_id change with same pack_path & skill_name discards build_config with warning.
            pack_cfg_chg = {**pack_cfg, "pack_id": "pack-r37-two"}
            pack_json.write_text(json.dumps(pack_cfg_chg), encoding="utf-8")
            err_buf = []
            with mock.patch("sys.stderr") as mock_err:
                mock_err.write.side_effect = lambda s: err_buf.append(s)
                render_pack.render_pack(
                    pack_cfg_chg,
                    out_pack,
                    build_db=False,
                    pack_path=pack_json,
                    pack_dir=tmp_path,
                )
            self.assertIn("discarding incompatible build_config", "".join(err_buf))
            self.assertNotIn("build_config", json.loads((out_pack / ".skillpack-manifest.json").read_text(encoding="utf-8")))

    def test_round38_final_convergence(self):
        # F35b: Passwords containing commas, semicolons, or pipes are still fully redacted.
        for raw_in, exp_out in (
            ("https://a.invalid/p,user:SECRET,tail@mirror.invalid/repo", "https://a.invalid/p,<redacted>@mirror.invalid/repo"),
            ("https://a.invalid/p;user:SECRET;tail@mirror.invalid/repo", "https://a.invalid/p;<redacted>@mirror.invalid/repo"),
            ("https://a.invalid/p|user:SECRET|tail@mirror.invalid/repo", "https://a.invalid/p|<redacted>@mirror.invalid/repo"),
        ):
            got = engine._redact_url_credentials(raw_in)
            self.assertNotIn("SECRET", got, raw_in)
            self.assertNotIn("tail", got, raw_in)
            self.assertEqual(got, exp_out)

        # F105: Repeated pipe-separated segments + "/(" stay O(n) in _FN_WRAP_AT_RE scanning.
        pipe_in = "https://a.invalid/p" + "|abc" * 5000 + "/(https://b.invalid/p)"
        t0 = time.monotonic()
        self.assertEqual(engine._redact_url_credentials(pipe_in), pipe_in)
        self.assertLess(time.monotonic() - t0, 0.5)

        # F114 + F131: Outer authority percent-encoding rejected without echo; standalone path colons allowed cleanly.
        bad_outer = "https://user%3ASECRET%40mirror.invalid/repo"
        bad_frag_creds = "https://a.invalid/repo#url=https%3A%2F%2Fa.invalid%2Fuser%3ASECRET%26x%3D1%40mirror.invalid"
        good_wiki = "https://example.com/search#url=https%3A%2F%2Fa.invalid%3A443%2Fwiki%2FHelp%3AContents"

        with self.assertRaises(ValueError) as cm_outer:
            build_upstream._validate_source_url(bad_outer, 1)
        self.assertNotIn("SECRET", str(cm_outer.exception))

        build_upstream._validate_source_url(good_wiki, 2)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prob_path = tmp_path / "problems.jsonl"
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")

            for bad_src in (bad_outer, bad_frag_creds):
                bad_db = tmp_path / "bad.db"
                prob_path.write_text(
                    json.dumps({
                        "slug": "r38-bad-src",
                        "category": "cat1",
                        "symptom": "sym",
                        "fix": "fix",
                        "audit_status": "ok",
                        "sources": [bad_src],
                    }) + "\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError) as cm_b:
                    build_upstream.build(prob_path, cat_path, bad_db)
                self.assertIn("invalid source URL", str(cm_b.exception))
                self.assertNotIn("SECRET", str(cm_b.exception))
                self.assertFalse(bad_db.exists())

            good_db = tmp_path / "good.db"
            prob_path.write_text(
                json.dumps({
                    "slug": "r38-good-wiki",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": [good_wiki],
                }) + "\n",
                encoding="utf-8",
            )
            build_upstream.build(prob_path, cat_path, good_db)
            self.assertTrue(good_db.is_file())

            # F133: update --apply --json exposes installer register-pack warnings & registered status.
            skills_dir = tmp_path / "skills"
            skills_dir.mkdir()
            (skills_dir / "pack-r38-sk").mkdir()
            (skills_dir / "pack-r38-sk" / "SKILL.md").write_text("# Pack R38\nBody.\n", encoding="utf-8")
            pack_cfg = {
                "pack_id": "pack-r38",
                "product": "pack-r38-prod",
                "display_name": "Pack R38",
                "skill_name": "pack-r38-sk",
                "cli_name": "packr38",
                "description": "Round 38 F133 test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = tmp_path / "out-r38"
            render_pack.render_pack(
                pack_cfg,
                out_pack,
                build_db=True,
                corpus_path=prob_path,
                categories_path=cat_path,
                skills_dirs=[skills_dir],
                pack_path=pack_json,
                pack_dir=tmp_path,
            )
            cli_path = out_pack / "pack-r38-sk" / "scripts" / "packr38"
            ro_reg = tmp_path / "ro-registry.db"
            fake_home = tmp_path / "home"
            (fake_home / ".agents" / "skills").mkdir(parents=True)
            (fake_home / ".local" / "bin").mkdir(parents=True)
            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home),
                "OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r38"),
                "OPINIONATED_REGISTRY_DB": str(ro_reg),
            }
            r_seed_reg = run_cli(cli_path, ["register-pack"], env=base_env)
            self.assertEqual(r_seed_reg.returncode, 0, r_seed_reg.stdout + r_seed_reg.stderr)
            ro_reg.chmod(0o444)
            r_warn = run_cli(cli_path, ["update", "--apply", "--json"], env=base_env)
            self.assertEqual(r_warn.returncode, 0, r_warn.stdout + r_warn.stderr)
            j_warn = json.loads(r_warn.stdout)
            self.assertTrue(j_warn["ok"])
            self.assertTrue(j_warn["installed"])
            self.assertFalse(j_warn["registered"])
            self.assertTrue(any("register-pack failed" in w for w in j_warn["warnings"]), j_warn)

            good_reg = tmp_path / "reg-r38.db"
            r_ok = run_cli(cli_path, ["update", "--apply", "--json"], env={**base_env, "OPINIONATED_REGISTRY_DB": str(good_reg)})
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
            j_ok = json.loads(r_ok.stdout)
            self.assertTrue(j_ok["ok"])
            self.assertTrue(j_ok["installed"])
            self.assertTrue(j_ok["registered"])
            self.assertEqual(j_ok["warnings"], [])

    def test_round39_final_convergence(self):
        # F35b: Engine diagnostics & installer warning redaction strip percent-encoded authority secrets.
        for raw_in, exp_out in (
            ("https://user%3ASECRET%40mirror.invalid/repo", "https://mirror.invalid/repo"),
            ("https://user%253ASECRET%2540mirror.invalid/repo", "https://mirror.invalid/repo"),
            ("//user%3ASECRET%40mirror.invalid/repo", "//mirror.invalid/repo"),
            ("https://user%3ASECRET/repo", "https://<redacted>/repo"),
            ("warning: register-pack failed (https://user%3ASECRET%40mirror.invalid/repo)", "warning: register-pack failed (https://mirror.invalid/repo)"),
        ):
            got = engine._redact_url_credentials(raw_in)
            self.assertNotIn("SECRET", got, raw_in)
            self.assertEqual(got, exp_out)

        # F105: Typographic quotes before '/(' stay O(n) in _FN_WRAP_AT_RE scanning.
        typo_in = "https://a.invalid/p" + "\u2019abc" * 5000 + "/(https://b.invalid/p)"
        t0 = time.monotonic()
        self.assertEqual(engine._redact_url_credentials(typo_in), typo_in)
        self.assertLess(time.monotonic() - t0, 0.5)

        # F114 fail-closed: path-colon fragment parameter before raw '&x=1@mirror.invalid' rejected without leaking SECRET.
        bad_raw_sep = "https://a.invalid/repo#url=https%3A%2F%2Fa.invalid%2Fuser%3ASECRET&x=1@mirror.invalid"
        with self.assertRaises(ValueError) as cm_f114:
            build_upstream._validate_source_url(bad_raw_sep, 1)
        self.assertIn("invalid source URL", str(cm_f114.exception))
        self.assertNotIn("SECRET", str(cm_f114.exception))

        # Standalone path-colon URLs (without trailing '&key=val@host') remain valid.
        build_upstream._validate_source_url("https://example.com/wiki/Help:Contents", 2)
        build_upstream._validate_source_url("https://example.com/search#url=https%3A%2F%2Fa.invalid%3A443%2Fwiki%2FHelp%3AContents", 3)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            prob_path = tmp_path / "problems.jsonl"
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")

            bad_db = tmp_path / "bad_f114.db"
            prob_path.write_text(
                json.dumps({
                    "slug": "r39-bad-raw-sep",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": [bad_raw_sep],
                }) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as cm_b:
                build_upstream.build(prob_path, cat_path, bad_db)
            self.assertIn("invalid source URL", str(cm_b.exception))
            self.assertNotIn("SECRET", str(cm_b.exception))
            self.assertFalse(bad_db.exists())

            # F134: Compatible build_db=False rerender refreshes build_upstream.py, and _validate_upstream_conn rejects credential URLs.
            good_prob = tmp_path / "good_problems.jsonl"
            good_prob.write_text(
                json.dumps({
                    "slug": "r39-ok",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com/wiki/Help:Contents"],
                }) + "\n",
                encoding="utf-8",
            )
            pack_cfg = {
                "pack_id": "pack-r39",
                "product": "pack-r39-prod",
                "display_name": "Pack R39",
                "skill_name": "pack-r39-sk",
                "cli_name": "packr39",
                "description": "Round 39 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = tmp_path / "out-r39"
            render_pack.render_pack(
                pack_cfg, out_pack, build_db=True, corpus_path=good_prob, categories_path=cat_path,
                pack_path=pack_json, pack_dir=tmp_path,
            )
            builder_file = out_pack / "build_upstream.py"
            builder_file.write_text("# stale-old-builder\n", encoding="utf-8")
            render_pack.render_pack(
                {**pack_cfg, "invariants": ["Updated invariant."]}, out_pack, build_db=False,
                pack_path=pack_json, pack_dir=tmp_path,
            )
            self.assertNotEqual(builder_file.read_text(encoding="utf-8"), "# stale-old-builder\n")
            self.assertIn("def _validate_source_url", builder_file.read_text(encoding="utf-8"))

            tamper_up = tmp_path / "tamper-up.db"
            shutil.copy2(out_pack / "pack-r39-sk" / "data" / "upstream.db", tamper_up)
            tconn = sqlite3.connect(str(tamper_up))
            tconn.execute(
                "INSERT INTO problem_sources(problem_id, url) VALUES (1, ?)",
                ("https://user%3ASECRET%40mirror.invalid/repo",),
            )
            tconn.commit()
            tconn.close()
            rconn = sqlite3.connect(str(tamper_up))
            try:
                with self.assertRaises(sqlite3.DatabaseError) as cm_up:
                    engine._validate_upstream_conn(rconn, require_full_schema=True)
                self.assertIn("problem_sources contains invalid url", str(cm_up.exception))
                self.assertNotIn("SECRET", str(cm_up.exception))
            finally:
                rconn.close()

            # F135: run_cli() without HOME isolates from a poisoned host HOME/.local/share/opinionated/registry.db.
            poison_home = tmp_path / "poison-home"
            poison_reg_dir = poison_home / ".local" / "share" / "opinionated"
            poison_reg_dir.mkdir(parents=True)
            (poison_reg_dir / "registry.db").write_bytes(b"corrupt-host-registry\n")
            with mock.patch.dict(os.environ, {"HOME": str(poison_home)}):
                res_cli = run_cli(
                    out_pack / "pack-r39-sk" / "scripts" / "packr39",
                    ["status", "--json"],
                    env={"OPINIONATED_UPSTREAM_DB": str(out_pack / "pack-r39-sk" / "data" / "upstream.db"),
                         "OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r39")},
                )
                res_reg = run_cli(
                    out_pack / "pack-r39-sk" / "scripts" / "packr39",
                    ["register-pack"],
                    env={"OPINIONATED_UPSTREAM_DB": str(out_pack / "pack-r39-sk" / "data" / "upstream.db"),
                         "OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r39")},
                )
            self.assertEqual(res_cli.returncode, 0, res_cli.stdout + res_cli.stderr)
            st_r39 = json.loads(res_cli.stdout)
            self.assertEqual(st_r39["health"], "incomplete-install", st_r39)
            self.assertTrue(st_r39["upstream"]["integrity_ok"], st_r39)
            self.assertFalse(st_r39["install"]["cli_bin"].startswith(str(poison_home)), st_r39)
            self.assertEqual(res_reg.returncode, 0, res_reg.stdout + res_reg.stderr)
            self.assertIn("registered pack pack-r39", res_reg.stdout)
            self.assertNotIn(str(poison_home), res_reg.stdout)

    def test_round40_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # F35b: Percent-encoded '?' or '#' inside decoded authority is redacted fail-closed.
            for bad_redir in (
                "https://user%3Apass%40mirror.invalid%3Ftoken%3DSECRET/repo",
                "https://user%3Apass%40mirror.invalid%23frag%3DSECRET/repo",
            ):
                red = engine._redact_url_credentials(bad_redir)
                self.assertEqual(red, "https://<redacted>")
                self.assertNotIn("SECRET", red)
            self.assertEqual(
                engine._redact_url_credentials("https://user%3Apass%40mirror.invalid/repo"),
                "https://mirror.invalid/repo",
            )

            # F114: Both builder and engine reject un-keyed '&' inside embedded query URL credentials.
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            bad_query_urls = (
                "https://a.invalid/repo?next=https://user:SEC&RET@mirror.invalid/repo",
                "https://a.invalid/repo?next=https://user:SEC&k=RET@mirror.invalid/repo",
            )
            for idx, bad_q in enumerate(bad_query_urls):
                self.assertFalse(engine._is_valid_problem_source_url(bad_q), bad_q)
                q_prob = tmp_path / f"bad_q_{idx}.jsonl"
                q_prob.write_text(
                    json.dumps({
                        "slug": f"r40-bad-{idx}",
                        "category": "cat1",
                        "symptom": "sym",
                        "fix": "fix",
                        "audit_status": "ok",
                        "sources": [bad_q],
                    }) + "\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError) as cm_q:
                    build_upstream.build(q_prob, cat_path, tmp_path / f"bad_q_{idx}.db")
                self.assertIn("invalid source URL", str(cm_q.exception))
                self.assertNotIn("SEC", str(cm_q.exception))
                self.assertNotIn("RET", str(cm_q.exception))

            ok_multi_q = "https://a.invalid/repo?next=https://example.com/docs&contact=alice@example.com"
            self.assertTrue(engine._is_valid_problem_source_url(ok_multi_q))

            # F105: Deeply nested unclosed paren authority + commas stays linear.
            deep_commas = "(" * 4000 + "https://a.invalid" + ",x" * 4000 + "/p"
            t0 = time.monotonic()
            red_deep = engine._redact_url_credentials(deep_commas)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5, f"deep comma redaction took {elapsed:.3f}s")
            self.assertIn("https://<redacted>/p", red_deep)
            self.assertNotIn(",x", red_deep)

            # F135: Direct engine calls and _isolated_env() stay inside isolated per-test HOME.
            self.assertEqual(
                Path(engine.registry_db_path()).resolve().parent.parent.parent.parent,
                Path(self._test_home_td.name).resolve(),
            )
            iso = _isolated_env()
            self.assertEqual(iso["HOME"], self._test_home_td.name)
            self.assertTrue(iso["OPINIONATED_REGISTRY_DB"].startswith(self._test_home_td.name))

            # F136: Corrective update --apply rebuilds and replaces an older-policy DB with an invalid source URL.
            good_prob = tmp_path / "good_problems.jsonl"
            good_prob.write_text(
                json.dumps({
                    "slug": "r40-ok",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": [ok_multi_q],
                }) + "\n",
                encoding="utf-8",
            )
            pack_cfg = {
                "pack_id": "pack-r40",
                "product": "pack-r40-prod",
                "display_name": "Pack R40",
                "skill_name": "pack-r40-sk",
                "cli_name": "packr40",
                "description": "Round 40 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack40.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = tmp_path / "out-r40"
            render_pack.render_pack(
                pack_cfg, out_pack, build_db=True, corpus_path=good_prob, categories_path=cat_path,
                pack_path=pack_json, pack_dir=tmp_path,
            )
            up_db = out_pack / "pack-r40-sk" / "data" / "upstream.db"
            tconn = sqlite3.connect(str(up_db))
            tconn.execute(
                "INSERT INTO problem_sources(problem_id, url) VALUES (1, ?)",
                ("https://user%3ASECRET%40mirror.invalid/repo",),
            )
            tconn.commit()
            tconn.close()

            rconn = sqlite3.connect(str(up_db))
            try:
                engine._validate_upstream_conn(rconn, require_full_schema=False, allow_legacy_source_urls=True)
                with self.assertRaises(sqlite3.DatabaseError) as cm_full:
                    engine._validate_upstream_conn(rconn, require_full_schema=True)
                self.assertIn("problem_sources contains invalid url", str(cm_full.exception))
            finally:
                rconn.close()

            r40_home = tmp_path / "r40-home"
            r40_home.mkdir()
            res_upd = run_cli(
                out_pack / "pack-r40-sk" / "scripts" / "packr40",
                ["update", "--apply", "--no-install", "--json"],
                env=_isolated_env(r40_home, {"OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r40")}),
            )
            self.assertEqual(res_upd.returncode, 0, res_upd.stdout + res_upd.stderr)
            rconn_after = sqlite3.connect(str(up_db))
            try:
                engine._validate_upstream_conn(rconn_after, require_full_schema=True)
                urls_after = [r[0] for r in rconn_after.execute("SELECT url FROM problem_sources").fetchall()]
            finally:
                rconn_after.close()
            self.assertEqual(urls_after, [ok_multi_q])

    def test_round41_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # F35b: Multi-@ decoded netloc containing query/fragment delimiters fails closed before rsplit('@').
            tricky_red = engine._redact_url_credentials(
                "https://user%3Apass%40mirror.invalid%3Femail%3Da%40b.invalid%26token%3DSECRET/repo"
            )
            self.assertEqual(tricky_red, "https://<redacted>")
            self.assertNotIn("SECRET", tricky_red)
            self.assertEqual(
                engine._redact_url_credentials(
                    "https://user%3Apass%40mirror.invalid%26token%3DSECRET/repo"
                ),
                "https://<redacted>/repo",
            )

            # F114: Numeric port-shaped passwords and multi-'&' chains cannot split credentials from '@'.
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            bad_port_urls = (
                "https://a.invalid/repo?next=https://user:1234&k=SECRET@mirror.invalid/repo",
                "https://a.invalid/repo?next=https://user:1234&a=1&k=SECRET@mirror.invalid/repo",
                "https://a.invalid/repo?next=https://user&k=SECRET@mirror.invalid/repo",
                "https://a.invalid/repo?next=https://a.invalid:1234&k=SECRET@mirror.invalid/repo",
                "https://a.invalid/repo#next=https://user:1234&k=SECRET@mirror.invalid/repo",
            )
            for idx, bad_u in enumerate(bad_port_urls):
                self.assertFalse(engine._is_valid_problem_source_url(bad_u), bad_u)
                bp = tmp_path / f"bad_r41_{idx}.jsonl"
                bp.write_text(
                    json.dumps({
                        "slug": f"r41-bad-{idx}",
                        "category": "cat1",
                        "symptom": "sym",
                        "fix": "fix",
                        "audit_status": "ok",
                        "sources": [bad_u],
                    }) + "\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError) as cm_u:
                    build_upstream.build(bp, cat_path, tmp_path / f"bad_r41_{idx}.db")
                self.assertIn("invalid source URL", str(cm_u.exception))
                self.assertNotIn("SECRET", str(cm_u.exception))

            for ok_u in (
                "https://a.invalid/repo?next=https://example.com/docs&contact=alice@example.com",
                "https://a.invalid/repo?next=https://example.com:8080/docs&contact=alice@example.com",
                "https://a.invalid/repo?next=https://example.com&contact=alice@example.com",
            ):
                self.assertTrue(engine._is_valid_problem_source_url(ok_u), ok_u)

            # F105: Repeated matching closer commas "(https://a.invalid" + "),x" * 4000 stays linear O(n).
            for label, payload, expected in (
                ("parens", "(https://a.invalid" + "),x" * 4000 + "/p", "https://<redacted>/p"),
                ("quotes", '"https://a.invalid' + '",x' * 4000 + "/p", "https://a.invalid"),
            ):
                t0 = time.monotonic()
                red = engine._redact_url_credentials(payload)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5, f"{label} redaction took {elapsed:.3f}s")
                self.assertIn(expected, red)

            # F135: Pack-specific overrides like PACKR40_UPSTREAM_DB are stripped by _isolated_env and setUp.
            with mock.patch.dict(os.environ, {"PACKR40_UPSTREAM_DB": "/tmp/evil-override.db", "FOO_LOCAL_DIR": "/tmp/evil-loc"}):
                cleaned_env = _isolated_env()
                self.assertNotIn("PACKR40_UPSTREAM_DB", cleaned_env)
                self.assertNotIn("FOO_LOCAL_DIR", cleaned_env)

            # F136 & F137: Legacy invalid URL is rejected by ordinary reads (get -v, local clone) yet repairable via update --apply;
            # full validation also rejects orphan problem_sources and audited records without sources.
            good_prob = tmp_path / "good_r41.jsonl"
            good_prob.write_text(
                json.dumps({
                    "slug": "r41-ok",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com/docs"],
                }) + "\n",
                encoding="utf-8",
            )
            repo_dir = tmp_path / "repo-r41"
            repo_dir.mkdir()
            clean_git_env = {k: v for k, v in _isolated_env().items() if not k.startswith("GIT_")}
            clean_git_env["GIT_CONFIG_NOSYSTEM"] = "1"
            clean_git_env["GIT_CONFIG_GLOBAL"] = "/dev/null"
            for argv in (
                ["git", "-C", str(repo_dir), "init"],
                ["git", "-C", str(repo_dir), "config", "user.email", "t@example.invalid"],
                ["git", "-C", str(repo_dir), "config", "user.name", "Test"],
            ):
                subprocess.run(argv, check=True, capture_output=True, env=clean_git_env)
            (repo_dir / "README.md").write_text("seed\n", encoding="utf-8")
            for argv in (
                ["git", "-C", str(repo_dir), "add", "README.md"],
                ["git", "-C", str(repo_dir), "commit", "-m", "init"],
            ):
                subprocess.run(argv, check=True, capture_output=True, env=clean_git_env)

            pack_cfg = {
                "pack_id": "pack-r41",
                "product": "pack-r41-prod",
                "display_name": "Pack R41",
                "skill_name": "pack-r41-sk",
                "cli_name": "packr41",
                "description": "Round 41 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack41.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = tmp_path / "out-r41"
            render_pack.render_pack(
                pack_cfg, out_pack, build_db=True, corpus_path=good_prob, categories_path=cat_path,
                pack_path=pack_json, pack_dir=repo_dir,
            )
            cli_script = out_pack / "pack-r41-sk" / "scripts" / "packr41"
            up_db = out_pack / "pack-r41-sk" / "data" / "upstream.db"

            # F137 checks on copies before legacy tamper.
            no_cit_db = tmp_path / "nocit.db"
            shutil.copy2(up_db, no_cit_db)
            nc = sqlite3.connect(str(no_cit_db))
            nc.execute("DELETE FROM problem_sources")
            nc.commit()
            try:
                with self.assertRaises(sqlite3.DatabaseError) as cm_nc:
                    engine._validate_upstream_conn(nc, require_full_schema=True)
                self.assertIn("missing problem_sources citation", str(cm_nc.exception))
            finally:
                nc.close()

            orphan_db = tmp_path / "orphan.db"
            shutil.copy2(up_db, orphan_db)
            oc = sqlite3.connect(str(orphan_db))
            oc.execute("INSERT INTO problem_sources(problem_id, url) VALUES (99999, 'https://example.com/orphan')")
            oc.commit()
            try:
                with self.assertRaises(sqlite3.DatabaseError) as cm_or:
                    engine._validate_upstream_conn(oc, require_full_schema=True)
                self.assertIn("orphan problem_id", str(cm_or.exception))
            finally:
                oc.close()

            # F136: Inject legacy credential URL into live up_db; verify get -v & local clone fail cleanly, then repair via update --apply.
            lc = sqlite3.connect(str(up_db))
            lc.execute(
                "INSERT INTO problem_sources(problem_id, url) VALUES (1, ?)",
                ("https://user%3ASECRET%40mirror.invalid/repo",),
            )
            lc.commit()
            lc.close()

            r41_home = tmp_path / "r41-home"
            r41_home.mkdir()
            r41_env = _isolated_env(r41_home, {"OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r41")})
            res_get = run_cli(cli_script, ["get", "-v", "r41-ok"], env=r41_env)
            self.assertNotEqual(res_get.returncode, 0)
            self.assertNotIn("SECRET", res_get.stdout + res_get.stderr)
            res_clone = run_cli(cli_script, ["local", "clone", "r41-ok"], env=r41_env)
            self.assertNotEqual(res_clone.returncode, 0)
            self.assertNotIn("SECRET", res_clone.stdout + res_clone.stderr)

            # F117: Mismatched --expected-repo-dir refuses before building; matching repairs legacy DB.
            other_repo = tmp_path / "other-r41"
            other_repo.mkdir()
            res_bad_exp = run_cli(
                cli_script,
                ["update", "--apply", "--no-install", "--expected-repo-dir", str(other_repo), "--json"],
                env=r41_env,
            )
            self.assertNotEqual(res_bad_exp.returncode, 0)
            self.assertIn("does not match expected", res_bad_exp.stdout + res_bad_exp.stderr)

            res_good_exp = run_cli(
                cli_script,
                ["update", "--apply", "--no-install", "--expected-repo-dir", str(repo_dir.resolve()), "--json"],
                env=r41_env,
            )
            self.assertEqual(res_good_exp.returncode, 0, res_good_exp.stdout + res_good_exp.stderr)
            res_get_ok = run_cli(cli_script, ["get", "-v", "r41-ok"], env=r41_env)
            self.assertEqual(res_get_ok.returncode, 0, res_get_ok.stderr)

            # F117: _detect_source_repo_dir(..., fail_on_timeout=True) fails closed on git TimeoutExpired instead of falling back to .git.
            with mock.patch.object(engine, "_run_ro", side_effect=subprocess.TimeoutExpired(["git"], 5)):
                with self.assertRaises(TimeoutError):
                    engine._detect_source_repo_dir(out_pack, fail_on_timeout=True)

    def test_round42_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # F35b: Mixed encoded + literal '@' fails closed in both engine and builder error redactors,
            # and malformed source URL authorities / raw host fallbacks are rejected or redacted.
            mixed_secret = "https://user%3Apass%40mirror.invalid%3Femail%3Da@b.invalid&token=secret42/repo"
            red_eng = engine._redact_url_credentials(mixed_secret)
            red_bld = build_upstream._redact_url_for_error(mixed_secret)
            self.assertEqual(red_eng, "https://<redacted>")
            self.assertEqual(red_bld, "<redacted invalid URL>")
            self.assertNotIn("secret42", red_eng)
            self.assertNotIn("secret42", red_bld)
            self.assertNotIn(
                "secret42",
                engine._redact_url_credentials("https://user:pass@b.invalid&token=secret42:999999/repo"),
            )
            for bad_host_url in (
                "https://b.invalid&token=secret42/repo",
                "https://@example.com/repo",
            ):
                self.assertFalse(engine._is_valid_problem_source_url(bad_host_url), bad_host_url)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(bad_host_url, 1)

            # F114 & F138: Encoded %2F / %252F password delimiter bypasses fail, and 4000-param queries stay O(n).
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            for idx, bad_enc in enumerate((
                "https://a.invalid/repo?next=https://user:1234%2Fpart&k=SECRET@mirror.invalid/repo",
                "https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%252Fpart&k=SECRET@mirror.invalid/repo",
            )):
                self.assertFalse(engine._is_valid_problem_source_url(bad_enc), bad_enc)
                bp = tmp_path / f"bad_r42_{idx}.jsonl"
                bp.write_text(
                    json.dumps({
                        "slug": f"r42-bad-{idx}",
                        "category": "cat1",
                        "symptom": "sym",
                        "fix": "fix",
                        "audit_status": "ok",
                        "sources": [bad_enc],
                    }) + "\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError) as cm_u:
                    build_upstream.build(bp, cat_path, tmp_path / f"bad_r42_{idx}.db")
                self.assertIn("invalid source URL", str(cm_u.exception))
                self.assertNotIn("SECRET", str(cm_u.exception))

            many_params_url = "https://a.invalid/repo?" + "&".join(["next=https://a.invalid"] * 4000)
            t0 = time.monotonic()
            self.assertTrue(engine._is_valid_problem_source_url(many_params_url))
            build_upstream._validate_source_url(many_params_url, 1)
            self.assertLess(time.monotonic() - t0, 0.5)

            # F135: Inherited GIT_DIR / GIT_WORK_TREE / GIT_CONFIG are stripped centrally in _isolated_env.
            with mock.patch.dict(os.environ, {
                "GIT_DIR": "/tmp/evil.git",
                "GIT_WORK_TREE": "/tmp/evil-wt",
                "GIT_CONFIG": "/tmp/evil.gitconfig",
            }):
                cleaned = _isolated_env()
                self.assertNotIn("GIT_DIR", cleaned)
                self.assertNotIn("GIT_WORK_TREE", cleaned)
                self.assertEqual(cleaned["GIT_CONFIG_NOSYSTEM"], "1")
                self.assertEqual(cleaned["GIT_CONFIG_GLOBAL"], "/dev/null")

            # F105: Repeated ")[x" bracket transitions after an authority stay linear O(n).
            bracket_dos = "(https://a.invalid" + ")[x" * 4000 + "/p"
            t1 = time.monotonic()
            red_brk = engine._redact_url_credentials(bracket_dos)
            self.assertLess(time.monotonic() - t1, 0.5)
            self.assertIn("(https://<redacted>", red_brk)
            self.assertTrue(red_brk.endswith("/p"))

            # F117 & F139: --expected-repo-dir "" and broken .git worktree file refuse; audit_status = NULL refuses full validation.
            good_prob = tmp_path / "good_r42.jsonl"
            good_prob.write_text(
                json.dumps({
                    "slug": "r42-ok",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com/docs"],
                }) + "\n",
                encoding="utf-8",
            )
            broken_repo = tmp_path / "broken-wt"
            broken_repo.mkdir()
            (broken_repo / ".git").write_text("gitdir: /nonexistent-r42-gitdir\n", encoding="utf-8")
            pack_cfg = {
                "pack_id": "pack-r42",
                "product": "pack-r42-prod",
                "display_name": "Pack R42",
                "skill_name": "pack-r42-sk",
                "cli_name": "packr42",
                "description": "Round 42 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack42.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = tmp_path / "out-r42"
            render_pack.render_pack(
                pack_cfg, out_pack, build_db=True, corpus_path=good_prob, categories_path=cat_path,
                pack_path=pack_json, pack_dir=broken_repo,
            )
            cli_script = out_pack / "pack-r42-sk" / "scripts" / "packr42"
            up_db = out_pack / "pack-r42-sk" / "data" / "upstream.db"

            r42_home = tmp_path / "r42-home"
            r42_home.mkdir()
            r42_env = _isolated_env(r42_home, {"OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r42")})
            res_empty_exp = run_cli(
                cli_script,
                ["update", "--apply", "--no-install", "--expected-repo-dir", "", "--json"],
                env=r42_env,
            )
            self.assertNotEqual(res_empty_exp.returncode, 0)
            self.assertIn("must not be empty", res_empty_exp.stdout + res_empty_exp.stderr)

            res_brk_exp = run_cli(
                cli_script,
                ["update", "--apply", "--no-install", "--expected-repo-dir", str(broken_repo.resolve()), "--json"],
                env=r42_env,
            )
            self.assertNotEqual(res_brk_exp.returncode, 0)
            self.assertIn("missing", res_brk_exp.stdout + res_brk_exp.stderr)

            # F139: NULL audit_status fails full validation.
            null_aud_db = tmp_path / "null-audit.db"
            shutil.copy2(up_db, null_aud_db)
            nc = sqlite3.connect(str(null_aud_db))
            nc.execute("UPDATE problems SET audit_status = NULL")
            nc.execute("DELETE FROM problem_sources")
            nc.commit()
            try:
                with self.assertRaises(sqlite3.DatabaseError) as cm_na:
                    engine._validate_upstream_conn(nc, require_full_schema=True)
                self.assertIn("missing or invalid audit_status", str(cm_na.exception))
            finally:
                nc.close()

    def test_round43_final_convergence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # F35b: Encoded query/fragment delimiters in authority redact the entire ambiguous URL.
            for ambig in (
                "https://user%3Apass%40mirror.invalid%3Fnext=/docs&token=secret42/repo",
                "https://user%3Apass%40mirror.invalid%3Femail%3Da@b.invalid/docs&token=secret42/repo",
            ):
                red = engine._redact_url_credentials(ambig)
                self.assertEqual(red, "https://<redacted>", ambig)
                self.assertNotIn("secret42", red)
            self.assertEqual(
                engine._redact_url_credentials("//user%3Apass%40mirror.invalid%3Fnext=/docs&token=secret42/repo"),
                "//<redacted>",
            )

            # F114: Mixed encoded delimiters (%3F / %23 + %40) fail source validation in both engine and builder.
            for bad_mix in (
                "https://a.invalid/repo?next=https://user:1234%3Fpart&k=SECRET%40mirror.invalid/repo",
                "https://a.invalid/repo?next=https://user:1234%23part&k=SECRET%40mirror.invalid/repo",
                "https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%3Fpart&k=SECRET%40mirror.invalid/repo",
            ):
                self.assertFalse(engine._is_valid_problem_source_url(bad_mix), bad_mix)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(bad_mix, 1)

            # F140: Absolute trailing-dot DNS and internationalized hostnames remain valid; double-dot/delim hosts rejected.
            for ok_host_url in (
                "https://example.com./docs",
                "https://bücher.example/docs",
            ):
                self.assertTrue(engine._is_valid_problem_source_url(ok_host_url), ok_host_url)
                build_upstream._validate_source_url(ok_host_url, 1)
            for bad_host_url in (
                "https://example..com/docs",
                "https://b.invalid&token=secret42/repo",
            ):
                self.assertFalse(engine._is_valid_problem_source_url(bad_host_url), bad_host_url)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(bad_host_url, 1)

            # F117: Non-Git manifest pack_dir does not fall back to enclosing Git checkout of rendered pack.
            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            good_prob = tmp_path / "good_r43.jsonl"
            good_prob.write_text(
                json.dumps({
                    "slug": "r43-ok",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com./docs"],
                }) + "\n",
                encoding="utf-8",
            )
            nongit_src = tmp_path / "nongit-src"
            nongit_src.mkdir()
            rendered_git = tmp_path / "rendered-git"
            rendered_git.mkdir()
            git_env = _isolated_env()
            subprocess.run(["git", "-C", str(rendered_git), "init", "-q"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(rendered_git), "config", "user.email", "t@example.invalid"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(rendered_git), "config", "user.name", "Test"], env=git_env, check=True)
            (rendered_git / "seed.txt").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(rendered_git), "add", "seed.txt"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(rendered_git), "commit", "-q", "-m", "init"], env=git_env, check=True)

            pack_cfg = {
                "pack_id": "pack-r43",
                "product": "pack-r43-prod",
                "display_name": "Pack R43",
                "skill_name": "pack-r43-sk",
                "cli_name": "packr43",
                "description": "Round 43 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack43.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = rendered_git / "out-r43"
            render_pack.render_pack(
                pack_cfg, out_pack, build_db=True, corpus_path=good_prob, categories_path=cat_path,
                pack_path=pack_json, pack_dir=nongit_src,
            )
            self.assertIsNone(engine._detect_source_repo_dir(out_pack, require_git=True))
            cli_script = out_pack / "pack-r43-sk" / "scripts" / "packr43"
            r43_home = tmp_path / "r43-home"
            r43_home.mkdir()
            r43_env = _isolated_env(r43_home, {"OPINIONATED_LOCAL_DIR": str(tmp_path / "loc-r43")})
            res_exp = run_cli(
                cli_script,
                ["update", "--apply", "--no-install", "--expected-repo-dir", str(rendered_git.resolve()), "--json"],
                env=r43_env,
            )
            self.assertNotEqual(res_exp.returncode, 0)

            # F139: SQLite COLLATE NOCASE / COLLATE RTRIM on audit_status does not bypass BINARY validation.
            up_db = out_pack / "pack-r43-sk" / "data" / "upstream.db"
            for col_decl, bad_val in (("COLLATE NOCASE", "UNAUDITED"), ("COLLATE RTRIM", "unaudited ")):
                src_conn = sqlite3.connect(str(up_db))
                mem_conn = sqlite3.connect(":memory:")
                src_conn.backup(mem_conn)
                src_conn.close()
                mem_conn.executescript(
                    f"""
                    DELETE FROM problem_sources;
                    CREATE TABLE problems_alt (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT {col_decl},
                        audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT
                    );
                    INSERT INTO problems_alt SELECT * FROM problems;
                    DROP TABLE problems;
                    ALTER TABLE problems_alt RENAME TO problems;
                    """,
                )
                mem_conn.execute("UPDATE problems SET audit_status = ?", (bad_val,))
                with self.assertRaises(sqlite3.DatabaseError) as cm_col:
                    engine._validate_upstream_conn(mem_conn, require_full_schema=True)
                self.assertIn("audit_status", str(cm_col.exception))
                mem_conn.close()

    def test_round44_final_convergence(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            # F35b: Multi-encoded query delimiters beyond 5 unquote rounds still redact whole URL without secret leak.
            deep_q = "https://user%3Apass%40mirror.invalid%25252525253Fnext=/docs&token=secret42/repo"
            red_deep = engine._redact_url_credentials(deep_q)
            self.assertEqual(red_deep, "https://<redacted>")
            self.assertNotIn("secret42", red_deep)
            self.assertEqual(
                engine._redact_url_credentials("https://user%3Apass%40mirror.invalid/repo"),
                "https://mirror.invalid/repo",
            )
            self.assertEqual(
                engine._redact_url_credentials("https://user%253ASECRET%2540mirror.invalid/repo"),
                "https://mirror.invalid/repo",
            )

            # F114: Mixed literal colon + encoded slashes + %3F/%23 + %40 rejected by both validators.
            for mixed_url in (
                "https://a.invalid/repo?next=https:%2F%2Fuser:1234%3Fpart&k=SECRET%40mirror.invalid/repo",
                "https://a.invalid/repo?next=https:%2F%2Fuser:1234%23part&k=SECRET%40mirror.invalid/repo",
                "https://a.invalid/repo?next=%2F%2Fuser:1234%3Fpart&k=SECRET%40mirror.invalid/repo",
            ):
                self.assertFalse(engine._is_valid_problem_source_url(mixed_url), mixed_url)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(mixed_url, 1)

            # F114a: Rejected paths never leak encoded credentials in builder error message.
            with self.assertRaises(ValueError) as cm_err:
                build_upstream._validate_source_url(
                    "https://a.invalid/p/user%3ASECRET%3Fpart%40mirror.invalid/repo", 1
                )
            self.assertIn("<redacted invalid URL>", str(cm_err.exception))
            self.assertNotIn("SECRET", str(cm_err.exception))

            # F131: Valid independent parameter URL + email remains accepted.
            valid_multi = (
                "https://a.invalid/repo?url=https%3A%2F%2Fa.invalid%3A443%2Fdocs&email=dev%40example.invalid"
            )
            self.assertTrue(engine._is_valid_problem_source_url(valid_multi))
            build_upstream._validate_source_url(valid_multi, 1)

            # F140: Cross-language IDNA & per-label LDH parity.
            for good_host in ("bücher.example", "example.com.", "مثال.example"):
                good_u = f"https://{good_host}/docs"
                self.assertTrue(engine._is_valid_problem_source_url(good_u), good_host)
                build_upstream._validate_source_url(good_u, 1)
            for bad_host in ("foo.-bar.example", "foo.bar-.example", "مثال1.example"):
                bad_u = f"https://{bad_host}/docs"
                self.assertFalse(engine._is_valid_problem_source_url(bad_u), bad_host)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(bad_u, 1)

            # F117: Inherited GIT_DIR/GIT_WORK_TREE must not hijack _detect_source_repo_dir on non-Git pack_dir.
            nongit_src = tmp_path / "nongit-r44"
            nongit_src.mkdir()
            rendered_git = tmp_path / "rendered-git-r44"
            rendered_git.mkdir()
            git_env = _isolated_env()
            subprocess.run(["git", "-C", str(rendered_git), "init", "-q"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(rendered_git), "config", "user.email", "t@example.invalid"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(rendered_git), "config", "user.name", "Test"], env=git_env, check=True)
            (rendered_git / "seed.txt").write_text("seed\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(rendered_git), "add", "seed.txt"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(rendered_git), "commit", "-q", "-m", "init"], env=git_env, check=True)

            cat_path = tmp_path / "categories.json"
            cat_path.write_text('{"cat1": "Category 1"}\n', encoding="utf-8")
            good_prob = tmp_path / "corpus.jsonl"
            good_prob.write_text(
                json.dumps({
                    "slug": "r44-ok",
                    "category": "cat1",
                    "symptom": "sym",
                    "fix": "fix",
                    "audit_status": "ok",
                    "sources": ["https://example.com./docs"],
                }) + "\n",
                encoding="utf-8",
            )
            pack_cfg = {
                "pack_id": "pack-r44",
                "product": "pack-r44-prod",
                "display_name": "Pack R44",
                "skill_name": "pack-r44-sk",
                "cli_name": "packr44",
                "description": "Round 44 convergence test pack.",
                "dispatch": [{"task": "Search corpus", "command": '"{cli_var}" search "<symptom>"'}],
                "invariants": ["Keep paths clean."],
            }
            pack_json = tmp_path / "pack44.json"
            pack_json.write_text(json.dumps(pack_cfg), encoding="utf-8")
            out_pack = rendered_git / "out-r44"
            render_pack.render_pack(
                pack_cfg, out_pack, build_db=True, corpus_path=good_prob, categories_path=cat_path,
                pack_path=pack_json, pack_dir=nongit_src,
            )
            old_gd = os.environ.get("GIT_DIR")
            old_gwt = os.environ.get("GIT_WORK_TREE")
            try:
                os.environ["GIT_DIR"] = str(rendered_git / ".git")
                os.environ["GIT_WORK_TREE"] = str(rendered_git)
                self.assertIsNone(engine._detect_source_repo_dir(out_pack, require_git=True))
                self.assertIsNone(engine._detect_source_repo_dir(out_pack, require_git=False))
            finally:
                if old_gd is None:
                    os.environ.pop("GIT_DIR", None)
                else:
                    os.environ["GIT_DIR"] = old_gd
                if old_gwt is None:
                    os.environ.pop("GIT_WORK_TREE", None)
                else:
                    os.environ["GIT_WORK_TREE"] = old_gwt

    def test_round45_final_convergence(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)

            # F35b: Comma after ambiguous percent-encoded query authority must not split and leak trailing URL secret.
            for amb in (
                "https://user%3Apass%40mirror.invalid%3Fnext=/docs,https://a.invalid/p&token=secret42/repo",
                "https://user%3Apass%40mirror.invalid%3Fnext=,https://a.invalid/p&token=secret42/repo",
            ):
                red = engine._redact_url_credentials(amb)
                self.assertEqual(red, "https://<redacted>", amb)
                self.assertNotIn("secret42", red, amb)
            prefixed = (
                "https://ok.invalid/a,https://user%3Apass%40mirror.invalid%3Fnext=/docs,"
                "https://a.invalid/p&token=secret42/repo"
            )
            red_pref = engine._redact_url_credentials(prefixed)
            self.assertEqual(red_pref, "https://ok.invalid/a,https://<redacted>")
            self.assertNotIn("secret42", red_pref)

            # F114: Encoded %2F after scheme/user:pass rejects parameter split and fails both validators.
            for f114_url in (
                "https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%40mirror.invalid/repo",
                "https://a.invalid/repo?next=https%3A%2F%2Fuser.name%3A1234%2Fpart&k=SECRET%40mirror.invalid/repo",
            ):
                self.assertFalse(engine._is_valid_problem_source_url(f114_url), f114_url)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(f114_url, 1)

            # F131: Valid encoded IPv6 and FQDN URLs alongside independent email parameter remain accepted.
            for f131_url in (
                "https://a.invalid/repo?url=https%3A%2F%2F%5B%3A%3A1%5D%3A443%2Fdocs&email=dev%40example.invalid",
                "https://a.invalid/repo?url=https%3A%2F%2Fa.invalid%3A443%2Fdocs&email=dev%40example.invalid",
            ):
                self.assertTrue(engine._is_valid_problem_source_url(f131_url), f131_url)
                build_upstream._validate_source_url(f131_url, 1)

            # F140: Raw-label hyphen boundaries and Bidi rules match Qt across Core & build_upstream.
            for good_host in ("bücher.example", "مثال.example", "example.com."):
                u = f"https://{good_host}/docs"
                self.assertTrue(engine._is_valid_problem_source_url(u), good_host)
                build_upstream._validate_source_url(u, 1)
            for bad_host in ("-é.example", "é-.example", "a\u08a0.example", "مثال1.example"):
                u = f"https://{bad_host}/docs"
                self.assertFalse(engine._is_valid_problem_source_url(u), bad_host)
                with self.assertRaises(ValueError):
                    build_upstream._validate_source_url(u, 1)

            # F117 + F163: detect_git_commit ignores inherited GIT_DIR/GIT_WORK_TREE; broken .git fails even when require_git=False.
            repo_a = tmp_path / "repoA"
            repo_b = tmp_path / "repoB"
            git_env = _isolated_env()
            commits = {}
            for name, rdir in (("A", repo_a), ("B", repo_b)):
                rdir.mkdir()
                subprocess.run(["git", "-C", str(rdir), "init", "-q"], env=git_env, check=True)
                subprocess.run(["git", "-C", str(rdir), "config", "user.email", "t@example.invalid"], env=git_env, check=True)
                subprocess.run(["git", "-C", str(rdir), "config", "user.name", "Test"], env=git_env, check=True)
                (rdir / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(rdir), "add", f"{name}.txt"], env=git_env, check=True)
                subprocess.run(["git", "-C", str(rdir), "commit", "-q", "-m", name], env=git_env, check=True)
                commits[name] = subprocess.run(
                    ["git", "-C", str(rdir), "rev-parse", "HEAD"],
                    env=git_env, capture_output=True, text=True, check=True,
                ).stdout.strip().lower()
            self.assertNotEqual(commits["A"], commits["B"])

            broken_wt = tmp_path / "broken_wt"
            broken_wt.mkdir()
            (broken_wt / ".git").write_text("gitdir: /nonexistent-r45-gitdir\n", encoding="utf-8")
            old_gd = os.environ.get("GIT_DIR")
            old_gwt = os.environ.get("GIT_WORK_TREE")
            try:
                os.environ["GIT_DIR"] = str(repo_b / ".git")
                os.environ["GIT_WORK_TREE"] = str(repo_b)
                self.assertEqual(build_upstream.detect_git_commit(repo_a), commits["A"])
                self.assertIsNone(engine._detect_repo_root(broken_wt, require_git=False))
            finally:
                if old_gd is None:
                    os.environ.pop("GIT_DIR", None)
                else:
                    os.environ["GIT_DIR"] = old_gd
                if old_gwt is None:
                    os.environ.pop("GIT_WORK_TREE", None)
                else:
                    os.environ["GIT_WORK_TREE"] = old_gwt

    def test_round46_final_convergence(self):
        # 1. F35b: Non-URL prefix retains independent redaction; encoded '?'/'#' before '[' fails closed.
        non_url_pref = engine._redact_url_credentials("100%,https://user:SECRET@mirror.invalid/repo")
        self.assertEqual(non_url_pref, "100%,https://mirror.invalid/repo")
        self.assertNotIn("SECRET", non_url_pref)

        for amb in (
            "https://user%3Apass%40mirror.invalid%3Fnext=[https://a.invalid/p]&token=secret42/repo",
            "https://user%3Apass%40mirror.invalid%3Fnext=?a=[https://a.invalid/p]&token=secret42/repo",
        ):
            red_amb = engine._redact_url_credentials(amb)
            self.assertEqual(red_amb, "https://<redacted>", amb)
            self.assertNotIn("secret42", red_amb, amb)

        # 2. F105: Linear scaling on comma-heavy authorities with percent escapes.
        t0 = time.monotonic()
        comma_dos = "https://user%3Apass" + ",x" * 4000 + "@example.invalid/p"
        red_dos = engine._redact_url_credentials(comma_dos)
        self.assertLess(time.monotonic() - t0, 0.25)
        self.assertEqual(red_dos, "https://example.invalid/p")

        # 3. F114: 6th-round %252525252540 credential bypass fails in both query and fragment.
        for bad_6 in (
            "https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%252525252540mirror.invalid/repo",
            "https://a.invalid/repo#next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%252525252540mirror.invalid/repo",
        ):
            self.assertFalse(engine._is_valid_problem_source_url(bad_6), bad_6)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(bad_6, 1)

        # 4. F131: Valid encoded single-label host alongside independent email parameter accepted.
        for ok_131 in (
            "https://a.invalid/repo?url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid",
            "https://a.invalid/repo#url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid",
        ):
            self.assertTrue(engine._is_valid_problem_source_url(ok_131), ok_131)
            build_upstream._validate_source_url(ok_131, 1)

        # 5. F140: NFKC fullwidth hyphens and UTS#46 position 3-4 '--' on non-ASCII labels match Qt.
        for bad_h in ("ab--é.example", "－é.example", "é－.example", "ab－－cd.example"):
            u = f"https://{bad_h}/docs"
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)
        for ok_h in ("ab--cd.example", "é--é.example", "bücher.example", "xn--bcher-kva.example"):
            u = f"https://{ok_h}/docs"
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)

    def test_round47_final_convergence(self):
        # 1. F35b: Multi-layer safe '%25%33%41' splits cleanly without leaking subsequent credentials.
        red_safe_split = engine._redact_url_credentials(
            "https://u%25%33%41p@a.invalid/p,https://user:SECRET@mirror.invalid/repo"
        )
        self.assertEqual(red_safe_split, "https://a.invalid/p,https://mirror.invalid/repo")
        self.assertNotIn("SECRET", red_safe_split)

        # 2. F35b: Bracketed adjacent URLs preserve has_scheme_or_proto and fail closed on encoded delimiters.
        red_brk_nest = engine._redact_url_credentials(
            "https://a.invalid/p[https://b.invalid%3Fnext=[https://c.invalid/p]&token=secret42/repo]"
        )
        self.assertEqual(red_brk_nest, "https://a.invalid/p[https://<redacted>]")
        self.assertNotIn("secret42", red_brk_nest)

        # 3. F114: Mixed '%25...%34%30' (6-round and 10-round) fails in both query and fragment.
        for bad_u in (
            "https://a.invalid/repo?next=https://user:SECRET%2525252525%34%30mirror.invalid/repo",
            "https://a.invalid/repo#next=https://user:SECRET%2525252525%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:SECRET" + ("%25" * 9) + "%34%30mirror.invalid/repo",
        ):
            self.assertFalse(engine._is_valid_problem_source_url(bad_u), bad_u)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(bad_u, 1)

        # 4. F140: UTF-16 code-unit offsets and whole-host ACE rules match Qt6 QUrl::toAce.
        for ok_h in (
            "𐐨a--b.example",
            "𠮷野--家.example",
            "ab--cd.example",
            "xn--bcher-kva.bücher.example",
            "ｘｎ--bcher-kva.example",
            "a𠮷--b.example",
        ):
            u = f"https://{ok_h}/docs"
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)
        for bad_h in (
            "𐐨--a.example",
            "𠮷--野.example",
            "ab--cd.bücher.example",
            "ab--𠮷.example",
        ):
            u = f"https://{bad_h}/docs"
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)

    def test_round48_final_convergence(self):
        # 1. F140: Post-IDNA UTF-16 hyphen check and boundary parity across Core validators.
        for ok_h in (
            "ab--cd.example",
            "xn--bcher-kva.example",
        ):
            u = f"https://{ok_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertEqual(build_upstream._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)
        for bad_h in (
            "a\u00ad--b.example",
            "𠮷\u00ad--野.example",
            "𠮷\ufe0f--野.example",
            "𠮷\u200b--野.example",
            "ab\u00ad--cd.example",
            "ab--cd.é.example",
            "\u00ad-é.example",
            "é-\u00ad.example",
        ):
            u = f"https://{bad_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(bad_h), "", bad_h)
            self.assertEqual(build_upstream._sanitize_strict_host(bad_h), "", bad_h)
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)

        # 2. F140: Lone surrogates in host fail closed without unhandled UnicodeEncodeError.
        self.assertEqual(engine._sanitize_strict_host("\ud800.example"), "")
        self.assertEqual(build_upstream._sanitize_strict_host("\udcff.example"), "")
        self.assertEqual(
            engine._redact_url_credentials("https://\ud800.example/docs"),
            "https://<redacted>/docs",
        )
        red_sur = engine._redact_url_credentials("https://user:SECRET@\udcff.example/docs")
        self.assertEqual(red_sur, "https://<redacted>/docs")
        self.assertNotIn("SECRET", red_sur)
        err_sur = build_upstream._redact_url_for_error("https://user:SECRET@\udcff.example/docs")
        self.assertNotIn("SECRET", err_sur)

        # 3. F35b: Markdown [label](wrapper+url) links run leading-wrapper scan before checking scheme.
        for bad_md in (
            "https://a.invalid/p[https://a.invalid/p]((https://b.invalid%3Fnext=[https://c.invalid/p]&token=secret42/repo)",
            "https://a.invalid/p[https://a.invalid/p](link=https://b.invalid%3Fnext=[https://c.invalid/p]&token=secret42/repo)",
            "https://a.invalid/p[https://a.invalid/p]([[https://b.invalid%3Fnext=[https://c.invalid/p]&token=secret42/repo)",
            "https://a.invalid/p[https://a.invalid/p](foo(https://b.invalid%3Fnext=[https://c.invalid/p]&token=secret42/repo)",
            "https://a.invalid/p,[https://a.invalid/p]((https://b.invalid%3Fnext=[https://c.invalid/p]&token=secret42/repo)",
        ):
            red = engine._redact_url_credentials(bad_md)
            self.assertNotIn("secret42", red, bad_md)

        # 4. F114: Hex-digit/%25 pre-decode in _decode_cred_syntax_only catches '%25%34%30' alongside '%3F'/'%23'/'%2F'.
        for bad_u in (
            "https://a.invalid/repo?next=https://user:1234%3Fpart&k=SECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo#next=https://user:1234%3Fpart&k=SECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:S%3FECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo#next=https://user:S%3FECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:S%23ECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:S%2FECRET%25%34%30mirror.invalid/repo",
        ):
            self.assertFalse(engine._is_valid_problem_source_url(bad_u), bad_u)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(bad_u, 1)

        ok_ctrl = "https://a.invalid/repo?url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid"
        self.assertTrue(engine._is_valid_problem_source_url(ok_ctrl))
        build_upstream._validate_source_url(ok_ctrl, 1)

    def test_round49_final_convergence(self):
        # F140 UTS#46 nontransitional parity with Qt6 QUrl::toAce/QUrl::fromAce.
        for ok_h in (
            "ß--b.example",
            "ß--a.example",
            "ß--野.example",
            "ẞ--b.example",
            "ς--b.example",
            "xn--fa-hia.example",
            "xn--fa-hia.é.example",
            "xn--fa-hia.𠮷.example",
            "XN--FA-HIA.é.example",
            "faß.é.example",
            "aİ--b.example",
            "aᾀ--b.example",
            "xn----b-4ka.é.example",
            "xn--a--b-9k5y.é.example",
        ):
            u = f"https://{ok_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertEqual(build_upstream._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)
        for bad_h in (
            "aß--b.example",
            "aß--野.example",
            "aẞ--b.example",
            "aς--b.example",
            "a\u200c--b.example",
            "a\u200d--b.example",
            "İ--b.example",
            "ᾀ--b.example",
            "xn--a--b-vna.é.example",
            "xn--BCHER-2pa.é.example",
            "xn--abc-.é.example",
            "xn----bga.é.example",
            "xn--ab-g1t.é.example",
            "xn--999999999999.é.example",
        ):
            u = f"https://{bad_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(bad_h), "", bad_h)
            self.assertEqual(build_upstream._sanitize_strict_host(bad_h), "", bad_h)
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)

    def test_round50_final_convergence(self):
        # F141 + F142: UTS#46 ACE round-trip / control / PUA / Bidi / mark / 63-byte label parity with Qt6.
        for ok_h in (
            "ß--" + "a" * 53 + ".example",
            "ß" * 31 + ".example",
            "ß" * 32 + ".example",
            "ß" * 57 + ".example",
            "a" * 55 + "ß.example",
        ):
            u = f"https://{ok_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertEqual(build_upstream._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)
        for bad_h in (
            "xn--a.é.example",
            "xn--0y0c.é.example",
            "xn--a-0hc.é.example",
            "xn--lsa.é.example",
            "\u0301a.example",
            "a\ufffd.example",
            "a\ufffc.example",
            "ß--" + "a" * 54 + ".example",
            "ß--" + "b" * 54 + ".example",
            "ß" * 58 + ".example",
            "a" * 56 + "ß.example",
            "a" * 57 + "ß.example",
        ):
            u = f"https://{bad_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(bad_h), "", bad_h)
            self.assertEqual(build_upstream._sanitize_strict_host(bad_h), "", bad_h)
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)

    def test_round51_final_convergence(self):
        # F5/F141 (AN Bidi), F6/F143 (Unicode 16.0 pin), F7 (post-NFC Gurung Khema decomposition).
        for ok_h in (
            "א1א.example",
            "א\u0661א.example",
            "1a.א.example",
        ):
            u = f"https://{ok_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertEqual(build_upstream._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)
        for bad_h in (
            "xn--9hb.é.example",
            "xn--a-bqc.é.example",
            "a\u0661.example",
            "ß" * 32 + "\u0661.example",
            "xn--1-zhcb39c.é.example",
            "\u088f.example",
            "xn--7xb.é.example",
            "ß" * 47 + "\U00016126.example",
            "ß" * 48 + "\U00016126.example",
        ):
            u = f"https://{bad_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(bad_h), "", bad_h)
            self.assertEqual(build_upstream._sanitize_strict_host(bad_h), "", bad_h)
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)

    def test_round52_final_convergence(self):
        # F7/F8/F144/F145: Reject 10 supplementary-plane canonical-composing blocks for 100% Python-Qt6 normalization parity.
        for ok_h in (
            "bücher.example",
            "𠮷野--家.example",
            "𐐨a--b.example",
            "faß.é.example",
            "xn--fa-hia.é.example",
        ):
            u = f"https://{ok_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertEqual(build_upstream._sanitize_strict_host(ok_h), ok_h, ok_h)
            self.assertTrue(engine._is_valid_problem_source_url(u), ok_h)
            build_upstream._validate_source_url(u, 1)
        for bad_h in (
            "ß" * 46 + "\U0001611e\U00016126.example",
            "xn--a-nn1mfaa.é.example",
            "xn--a-pn1mca.é.example",
            "xn--a-ln1mdg.é.example",
            "a" * 49 + "\U000105d2\u0307.example",
            "a" * 51 + "\U00016d69\U00016d67.example",
            "xn--rsa5163k.é.example",
            "xn--9i0fd.é.example",
            "a\U00011099\U000110ba\U00011099\U000110ba.example",
            "a\U00011347\U0001133e\U00011347\U0001133e.example",
            "a\U0001d15e.example",
        ):
            u = f"https://{bad_h}/docs"
            self.assertEqual(engine._sanitize_strict_host(bad_h), "", bad_h)
            self.assertEqual(build_upstream._sanitize_strict_host(bad_h), "", bad_h)
            self.assertFalse(engine._is_valid_problem_source_url(u), bad_h)
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url(u, 1)

    def test_render_core_skill_requires_full_read_through_and_explains_badges(self):
        pack = _sample_pack()
        md = render_pack.render_core_skill(pack)
        self.assertIn("Stage 1 (search)", md)
        self.assertIn("Stage 2 (read in full)", md)
        self.assertIn("--read 3", md)
        self.assertIn('"$OP_PYTHON" get <id>', md)
        self.assertIn("prints full active `[OVERRIDE]` bodies inline", md)
        self.assertIn("[CORPUS]`/`[CORPUS~]` or `[SKILL]`/`[SKILL~]", md)
        self.assertIn('"$OP_PYTHON" skill <name> <topic>', md)
        self.assertIn("never truncate CLI output with `head`, `tail`, or slicing", md)
        self.assertIn("iteration, polish, or bug-fix turns", md)
        self.assertIn("`DANGER` means the record documents a risk or side-effect", md)
        self.assertIn("`UNAUDITED` means the record awaits formal human audit", md)

    def test_unicode14_assigned_table_parity_and_pre_lowercase_urls(self):
        self.assertEqual(engine._UNICODE14_ASSIGNED_B85, build_upstream._UNICODE14_ASSIGNED_B85)
        for mod in (engine, build_upstream):
            for bad_cp in (0x088F, 0xA7CB, 0xA7D2, 0x2EBF0, 0x16126, 0xFDD0, 0xFFFF, 0x10FFFF, 0xE0000, 0x40000):
                self.assertFalse(mod._is_unicode14_assigned(bad_cp), hex(bad_cp))
            for ok_cp in (0x00DF, 0x0264, 0x05D0, 0x0661, 0xA7D3, 0x20BB7, 0x10428, 0x100000):
                self.assertTrue(mod._is_unicode14_assigned(ok_cp), hex(ok_cp))
            self.assertEqual(mod._sanitize_strict_host("\U00100000.example"), "")
            for bad_host in (
                "\u088f.example",
                "xn--7xb.example",
                "XN--7XB.example",
                "xn--7xb.é.example",
                "\ua7cb.example",
                "\ua7d2.example",
                "\U0002ebf0.example",
                "\U00100000.example",
                "\u05d0\U0001171e\u05d0.example",
            ):
                u = f"https://{bad_host}/docs"
                self.assertEqual(mod._sanitize_strict_host(bad_host), "", bad_host)
                if mod is engine:
                    self.assertFalse(engine._is_valid_problem_source_url(u), bad_host)
                else:
                    with self.assertRaises(ValueError):
                        build_upstream._validate_source_url(u, 1)
            for ok_url in (
                "https://EXAMPLE.COM/docs",
                "https://\u0264.example/docs",
                "https://\ua7d3.example/docs",
                "https://" + ("β" * 50) + "aΣΣΣ/docs",
                "https://" + ("β" * 50) + "aΣΣΣ.example/docs",
            ):
                if mod is engine:
                    self.assertTrue(engine._is_valid_problem_source_url(ok_url), ok_url)
                else:
                    build_upstream._validate_source_url(ok_url, 1)
        for bad_raw_u in ("https://\ua7cb.example/docs", "https://\ua7d2.example/docs"):
            self.assertEqual(engine._redact_url_credentials(bad_raw_u), "https://<redacted>/docs", bad_raw_u)
            self.assertEqual(build_upstream._redact_url_for_error(bad_raw_u), "<redacted invalid URL>", bad_raw_u)
        sigma_u = "https://" + ("β" * 50) + "aΣΣΣ/docs"
        red_sigma = engine._redact_url_credentials(sigma_u)
        self.assertEqual(red_sigma, sigma_u)
        self.assertTrue(engine._is_valid_problem_source_url(red_sigma))
        self.assertEqual(build_upstream._redact_url_for_error(sigma_u), sigma_u)
        with mock.patch.object(
            build_upstream, "_sanitize_strict_host", wraps=build_upstream._sanitize_strict_host
        ) as m_san:
            build_upstream._validate_source_url("https://example.com/docs", 1)
            self.assertEqual(m_san.call_count, 1)
            m_san.reset_mock()
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url("https://alpha_beta.example/docs", 1)
            self.assertEqual(m_san.call_count, 1)
            m_san.reset_mock()
            with self.assertRaises(ValueError):
                build_upstream._validate_source_url("https://example.com/docs?token=user:secret@host", 1)
            self.assertEqual(m_san.call_count, 1)
        with mock.patch("encodings.punycode.punycode_decode", side_effect=OverflowError("overflow")):
            self.assertEqual(engine._sanitize_strict_host("xn--bcher-kva.example"), "")
            self.assertEqual(build_upstream._sanitize_strict_host("xn--bcher-kva.example"), "")
        ver = tuple(int(p) for p in unicodedata.unidata_version.split("."))
        if ver == (14, 0, 0):
            for cp in range(0x80, 0x110000):
                self.assertEqual(
                    engine._is_unicode14_assigned(cp),
                    unicodedata.category(chr(cp)) != "Cn",
                    hex(cp),
                )
        elif ver > (14, 0, 0):
            for cp in range(0x80, 0x110000):
                if engine._is_unicode14_assigned(cp):
                    self.assertNotEqual(unicodedata.category(chr(cp)), "Cn", hex(cp))


if __name__ == "__main__":
    unittest.main()
