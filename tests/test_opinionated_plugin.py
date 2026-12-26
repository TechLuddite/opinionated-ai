#!/usr/bin/env python3
"""Unit tests for the Opinionated AI companion bar plugin backend and QML safety.

    python3 -m unittest discover -s tests
"""

import importlib.util
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "plugin"
STATUS_PY = PLUGIN_DIR / "backend" / "status.py"
BAR_QML = PLUGIN_DIR / "BarWidget.qml"
MANIFEST = PLUGIN_DIR / "manifest.json"

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("opinionated_plugin_status", str(STATUS_PY))
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)


def make_upstream(path, commit="1" * 40, corpus_count=10, extra_meta=None, include_content=True, full_schema=False):
    conn = sqlite3.connect(path)
    conn.executescript(
        f"""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '1');
        INSERT INTO meta VALUES ('git_commit', '{commit}');
        INSERT INTO meta VALUES ('corpus_count', '{corpus_count}');
        INSERT INTO meta VALUES ('skill_count', '8');
        INSERT INTO meta VALUES ('corpus_sha256', '{"0" * 64}');
        """
    )
    if include_content or full_schema:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS assets (name TEXT PRIMARY KEY, skill_name TEXT, filename TEXT, mode INTEGER, sha256 TEXT, size INTEGER, content BLOB)"
        )
    if full_schema:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS categories (key TEXT PRIMARY KEY, label TEXT);
            CREATE TABLE IF NOT EXISTS problems (
                id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                severity TEXT, frequency TEXT, danger TEXT,
                audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                cause_reconciled TEXT, checked_against TEXT
            );
            CREATE TABLE IF NOT EXISTS problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
            CREATE VIRTUAL TABLE IF NOT EXISTS problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
            CREATE TABLE IF NOT EXISTS skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
            CREATE TABLE IF NOT EXISTS skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
            CREATE TABLE IF NOT EXISTS skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE VIRTUAL TABLE IF NOT EXISTS skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
            """
        )
    if extra_meta:
        conn.executemany(
            "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
            list(extra_meta.items()),
        )
    conn.commit()
    conn.close()


def _save_env(keys):
    return {k: os.environ.get(k) for k in keys}


def _restore_env(saved):
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def _clean_test_git_env():
    env = st._sanitized_git_env()
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    return env


class PluginTests(unittest.TestCase):
    def test_multi_pack_status_aggregation_and_prefs(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            reg = td / "registry.db"
            prefs = td / "prefs.db"
            up1 = td / "up1.db"
            loc1 = td / "loc1" / "local.db"
            make_upstream(up1, commit="a" * 40, corpus_count=790)

            conn = sqlite3.connect(reg)
            conn.executescript(
                """
                CREATE TABLE packs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                    upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '',
                    repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '',
                    expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO packs VALUES ('ok-pack', 'Healthy Pack', '', ?, ?, '', '', '', '', '2026-12-15T00:00:00Z')",
                (str(up1), str(loc1)),
            )
            conn.execute(
                "INSERT INTO packs VALUES ('bad-pack', 'Missing Pack', '', ?, ?, '', '', '', '', '2026-12-15T00:00:00Z')",
                (str(td / "missing.db"), str(td / "loc2" / "local.db")),
            )
            conn.commit()
            conn.close()

            old_reg = os.environ.get("OPINIONATED_REGISTRY_DB")
            old_prefs = os.environ.get("OPINIONATED_PREFS_DB")
            try:
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                os.environ["OPINIONATED_PREFS_DB"] = str(prefs)

                self.assertEqual(st.read_auto_check_minutes(), 0)
                st.write_auto_check_minutes(360)
                self.assertEqual(st.read_auto_check_minutes(), 360)
                with self.assertRaises(ValueError):
                    st.write_auto_check_minutes(7)

                summary = st.collect_all(check_upstream=False)
                self.assertEqual(summary["overallHealth"], "degraded")
                self.assertEqual(summary["autoCheckMinutes"], 360)
                self.assertEqual(len(summary["packs"]), 2)
                by_id = {p["id"]: p for p in summary["packs"]}
                self.assertEqual(by_id["ok-pack"]["health"], "healthy")
                self.assertEqual(by_id["ok-pack"]["corpusCount"], 790)
                self.assertEqual(len(by_id["ok-pack"]["upstreamSha"]), 16)
                self.assertEqual(by_id["bad-pack"]["health"], "degraded")
            finally:
                if old_reg is None:
                    os.environ.pop("OPINIONATED_REGISTRY_DB", None)
                else:
                    os.environ["OPINIONATED_REGISTRY_DB"] = old_reg
                if old_prefs is None:
                    os.environ.pop("OPINIONATED_PREFS_DB", None)
                else:
                    os.environ["OPINIONATED_PREFS_DB"] = old_prefs

    def test_sanitize_strips_markup_and_qml_has_no_unsafe_sinks(self):
        self.assertNotIn("<", st.sanitize_text('<img src="https://evil.invalid/x">hello'))
        self.assertNotIn(">", st.sanitize_text('<img src="https://evil.invalid/x">hello'))

        qml = BAR_QML.read_text(encoding="utf-8")
        text_blocks = re.findall(r"\bText\s*\{[^}]*\}", qml, re.S)
        self.assertGreaterEqual(len(text_blocks), 6)
        for blk in text_blocks:
            self.assertIn("textFormat: Text.PlainText", blk, f"Text missing PlainText:\n{blk}")

        for banned in ("sh -c", "bash -c", "su" + "do", "pk" + "exec"):
            self.assertNotIn(banned, qml)

        self.assertIn("decodeURIComponent", qml)
        self.assertIn("Style.cornerRadius", qml)
        self.assertNotIn("Style.radius", qml)
        self.assertIn("Flickable", qml)
        self.assertIn("remoteCache", qml)
        self.assertNotIn(".slice(0, 20)", qml)
        self.assertIn("import QtQuick.Layouts", qml)
        self.assertIn("Style.space(500)", qml)
        self.assertIn("RowLayout", qml)
        self.assertIn("ColumnLayout", qml)
        self.assertIn("Layout.minimumWidth: 0", qml)
        self.assertIn("wrapMode: Text.Wrap", qml)
        self.assertIn("Text.WrapAtWordBoundaryOrAnywhere", qml)
        self.assertIn("elide: Text.ElideRight", qml)
        self.assertIn("Flow", qml)
        self.assertIn("KeyboardPanel", qml)
        self.assertIn("Keys.onEscapePressed", qml)

        m = json.loads(MANIFEST.read_text(encoding="utf-8"))
        self.assertEqual(m["id"], "io.github.techluddite.opinionated")
        self.assertEqual(m["entryPoints"]["barWidget"], "BarWidget.qml")

    def test_empty_registry_returns_empty_when_no_packs_exist(self):
        env_keys = (
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "TDOS_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
            "TDOS_LOCAL_DIR",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                home.mkdir()
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["XDG_STATE_HOME"] = str(td / "state")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing-registry.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)
                os.environ.pop("OPINIONATED_LOCAL_DIR", None)
                os.environ.pop("TDOS_LOCAL_DIR", None)

                summary = st.collect_all(check_upstream=False)
                self.assertEqual(summary["overallHealth"], "healthy")
                self.assertEqual(summary["packs"], [])
        finally:
            _restore_env(saved)

    def test_empty_registry_generic_autodiscovery_and_hash_in_db_paths(self):
        env_keys = (
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "TDOS_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
            "TDOS_LOCAL_DIR",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                # Include '#' and '?' in path to verify safe as_uri() SQLite RO URI handling.
                pack_root = td / "packs #1 ? v1"
                real_skill = pack_root / "opinionated-python"
                data_dir = real_skill / "data"
                scripts_dir = real_skill / "scripts"
                data_dir.mkdir(parents=True)
                scripts_dir.mkdir(parents=True)
                (pack_root / ".skillpack-manifest.json").write_text('{"pack_id":"python"}', encoding="utf-8")
                inst = pack_root / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                (real_skill / "SKILL.md").write_text("# router\n", encoding="utf-8")
                cli_script = scripts_dir / "pypack"
                cli_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_script.chmod(0o755)

                skills_base = home / ".agents" / "skills"
                skills_base.mkdir(parents=True)
                skill_dir = skills_base / "opinionated-python#v1"
                os.symlink(real_skill, skill_dir)

                # Create one installed router skill so routersInstalled == 1 / routersExpected == 2.
                router_dir = skills_base / "opinionated-python"
                os.symlink(real_skill, router_dir)

                up_db = data_dir / "upstream.db"
                make_upstream(
                    up_db,
                    commit="b" * 40,
                    corpus_count=42,
                    full_schema=True,
                    extra_meta={
                        "pack_id": "python",
                        "pack_name": "Python 3.13",
                        "upstream_repo": "TechLuddite/opinionated-python",
                        "expected_routers_json": json.dumps(["opinionated-python", "python-debug"]),
                        "local_dir_name": "python-local",
                        "cli_name": "pypack",
                        "skill_name": "opinionated-python",
                    },
                )

                local_dir = td / "data" / "python-local"
                local_dir.mkdir(parents=True)
                loc_db = local_dir / "local.db"
                lconn = sqlite3.connect(loc_db)
                lconn.executescript(
                    """
                    CREATE TABLE local_entries (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')),
                        title TEXT NOT NULL,
                        summary TEXT,
                        body TEXT NOT NULL,
                        tags TEXT,
                        supersedes TEXT,
                        source_slug TEXT NOT NULL DEFAULT '',
                        relation TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 1
                    );
                    INSERT INTO local_entries VALUES ('ov-1', 'override', 'T1', '', 'B1', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1);
                    INSERT INTO local_entries VALUES ('dev-1', 'device', 'T2', '', 'B2', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1);
                    INSERT INTO local_entries VALUES ('env-1', 'env', 'T3', '', 'B3', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1);
                    INSERT INTO local_entries VALUES ('log-1', 'logbook', 'T4', '', 'B4', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1);
                    INSERT INTO local_entries VALUES ('arch-1', 'env', 'T5', '', 'B5', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 0);
                    CREATE VIRTUAL TABLE local_fts USING fts5(
                        title, summary, supersedes, tags, body, entry_id UNINDEXED,
                        tokenize = "unicode61 remove_diacritics 2"
                    );
                    INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
                    SELECT rowid, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body, id
                    FROM local_entries WHERE active = 1;
                    """
                )
                lconn.commit()
                lconn.close()

                reg_db = td / "reg#empty.db"
                rconn = sqlite3.connect(reg_db)
                rconn.execute(
                    "CREATE TABLE packs ("
                    "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '', "
                    "expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                rconn.commit()
                rconn.close()

                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["XDG_STATE_HOME"] = str(td / "state")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg_db)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs#1.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)
                os.environ.pop("OPINIONATED_LOCAL_DIR", None)
                os.environ.pop("TDOS_LOCAL_DIR", None)

                summary = st.collect_all(check_upstream=False)
                self.assertEqual(len(summary["packs"]), 1)
                pack = summary["packs"][0]
                self.assertEqual(pack["id"], "python")
                self.assertEqual(pack["name"], "Python 3.13")
                self.assertTrue(pack["upstreamOk"])
                self.assertEqual(pack["corpusCount"], 42)
                self.assertEqual(pack["localActive"], 4)
                self.assertEqual(pack["localOverrides"], 1)
                self.assertEqual(pack["routersInstalled"], 1)
                self.assertEqual(pack["routersExpected"], 2)
                self.assertEqual(pack["health"], "incomplete-install")
                self.assertEqual(summary["overallHealth"], "incomplete-install")
        finally:
            _restore_env(saved)

    def test_paths_with_hash_question_percent_and_spaces(self):
        env_keys = ("OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB")
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp) / "pack #1 ? 50% test"
                loc_dir = base / "local dir #2 ? 100%"
                loc_dir.mkdir(parents=True)
                reg = base / "reg #1 ? 50%.db"
                prefs = base / "prefs #1 ? 50%.db"
                up = base / "upstream #1 ? 50%.db"
                loc = loc_dir / "local.db"

                make_upstream(up, commit="c" * 40, corpus_count=17)
                lconn = sqlite3.connect(loc)
                lconn.executescript(
                    """
                    CREATE TABLE local_entries (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')),
                        title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT,
                        supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '',
                        relation TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
                    );
                    INSERT INTO local_entries VALUES ('env-1', 'env', 'Special', '', 'Body', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1);
                    CREATE VIRTUAL TABLE local_fts USING fts5(
                        title, summary, supersedes, tags, body, entry_id UNINDEXED,
                        tokenize = "unicode61 remove_diacritics 2"
                    );
                    INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
                    SELECT rowid, title, COALESCE(summary, ''), COALESCE(supersedes, ''), COALESCE(tags, ''), body, id
                    FROM local_entries WHERE active = 1;
                    """
                )
                lconn.commit()
                lconn.close()

                rconn = sqlite3.connect(reg)
                rconn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '', "
                    "expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('sp-pack', 'Special Pack', '', ?, ?, '', '', '', '', '2026-12-15T00:00:00Z')",
                    (str(up), str(loc)),
                )
                rconn.commit()
                rconn.close()

                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                os.environ["OPINIONATED_PREFS_DB"] = str(prefs)
                st.write_auto_check_minutes(30)
                self.assertEqual(st.read_auto_check_minutes(), 30)

                summary = st.collect_all(check_upstream=False)
                self.assertEqual(summary["overallHealth"], "healthy")
                self.assertEqual(len(summary["packs"]), 1)
                self.assertEqual(summary["packs"][0]["corpusCount"], 17)
                self.assertEqual(summary["packs"][0]["localActive"], 1)
                self.assertEqual(len(summary["packs"][0]["corpusSha256"]), 64)
        finally:
            _restore_env(saved)

    def test_corrupt_registry_does_not_fallback_and_isolates_pack_errors(self):
        env_keys = (
            "HOME", "XDG_DATA_HOME", "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skill_up = home / ".agents" / "skills" / "good-pack" / "data" / "upstream.db"
                skill_up.parent.mkdir(parents=True)
                make_upstream(skill_up, corpus_count=5, extra_meta={"pack_id": "good-pack", "pack_name": "Good"})

                corrupt_reg = td / "corrupt-registry.db"
                corrupt_reg.write_text("not a sqlite database", encoding="utf-8")

                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(corrupt_reg)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # Must NOT silently fall back to auto-discovering good-pack.
                summary = st.collect_all(check_upstream=False)
                self.assertEqual(summary["overallHealth"], "degraded")
                self.assertTrue(summary.get("error"))
                self.assertEqual(len(summary["packs"]), 1)
                self.assertEqual(summary["packs"][0]["id"], "invalid:registry")
                self.assertFalse(summary["packs"][0]["launchable"])

                # Empty DB without meta + malformed corpus_count + >20 packs aggregation.
                empty_up = td / "empty_up.db"
                sqlite3.connect(empty_up).close()
                bad_num_up = td / "bad_num.db"
                make_upstream(bad_num_up, extra_meta={"corpus_count": "unknown", "skill_count": "nan"})

                many_up = td / "many_up.db"
                make_upstream(many_up, corpus_count=5)
                reg = td / "many-registry.db"
                rconn = sqlite3.connect(reg)
                rconn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "repo_dir TEXT NOT NULL DEFAULT '', upstream_repo TEXT NOT NULL DEFAULT '', "
                    "expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                for i in range(1, 24):
                    m_up = td / f"many_up_{i:02d}.db"
                    make_upstream(m_up, corpus_count=5)
                    rconn.execute(
                        "INSERT INTO packs VALUES (?, ?, '', ?, ?, '', '', '', '', '2026-12-15T00:00:00Z')",
                        (f"p-{i:02d}", f"Pack {i:02d}", str(m_up), str(td / f"l{i}" / "local.db")),
                    )
                rconn.execute(
                    "INSERT INTO packs VALUES ('p-24', 'Bad Num', '', ?, ?, '', '', '', '', '2026-12-15T00:00:00Z')",
                    (str(bad_num_up), str(td / "l24" / "local.db")),
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('p-25', 'Empty Meta', '', ?, ?, '', '', '', '', '2026-12-15T00:00:00Z')",
                    (str(empty_up), str(td / "l25" / "local.db")),
                )
                rconn.commit()
                rconn.close()

                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                summary2 = st.collect_all(check_upstream=False)
                self.assertEqual(len(summary2["packs"]), 25)
                by_id = {p["id"]: p for p in summary2["packs"]}
                self.assertEqual(by_id["p-24"]["corpusCount"], 0)
                self.assertEqual(by_id["p-24"]["health"], "healthy")
                self.assertEqual(by_id["p-25"]["health"], "degraded")
                self.assertFalse(by_id["p-25"]["upstreamOk"])
                self.assertEqual(summary2["overallHealth"], "degraded")
        finally:
            _restore_env(saved)

    def test_autodiscovery_rejects_traversal_metadata(self):
        env_keys = (
            "HOME", "XDG_DATA_HOME", "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                evil_up = home / ".agents" / "skills" / "evil" / "data" / "upstream.db"
                evil_up.parent.mkdir(parents=True)
                make_upstream(
                    evil_up,
                    extra_meta={"pack_id": "evil", "local_dir_name": "../outside"},
                )
                good_up = home / ".agents" / "skills" / "ok" / "data" / "upstream.db"
                good_up.parent.mkdir(parents=True)
                make_upstream(
                    good_up,
                    extra_meta={
                        "pack_id": "ok-pack",
                        "pack_name": "OK Pack",
                        "expected_routers_json": json.dumps(["valid-router"]),
                    },
                )
                evil_router_up = home / ".agents" / "skills" / "evil-router" / "data" / "upstream.db"
                evil_router_up.parent.mkdir(parents=True)
                make_upstream(
                    evil_router_up,
                    extra_meta={
                        "pack_id": "evil-router-pack",
                        "pack_name": "Evil Router Pack",
                        "expected_routers_json": json.dumps(["valid-router", "../bad-router"]),
                    },
                )

                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                summary = st.collect_all(check_upstream=False)
                self.assertEqual([p["id"] for p in summary["packs"]], ["ok-pack"])
                self.assertEqual(summary["packs"][0]["routersExpected"], 1)
        finally:
            _restore_env(saved)

    def test_round3_upstream_tables_pack_root_routers_remote_bounds_and_id_len(self):
        env_keys = (
            "HOME", "XDG_DATA_HOME", "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills_dir = home / ".agents" / "skills"
                skills_dir.mkdir(parents=True)
                bin_dir = home / ".local" / "bin"
                bin_dir.mkdir(parents=True)

                # Trap CLI in ~/.local/bin must NOT be selected by auto-discovery.
                trap_cli = bin_dir / "gopack"
                trap_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                trap_cli.chmod(0o755)

                pack_root = td / "packs" / "go-pack"
                skill_dir = pack_root / "go"
                (skill_dir / "data").mkdir(parents=True)
                (skill_dir / "scripts").mkdir(parents=True)
                (pack_root / "routers" / "go-guide").mkdir(parents=True)
                long_id = "go-" + ("a" * 77)  # 80 chars (> 64, <= 128)
                (pack_root / ".skillpack-manifest.json").write_text(json.dumps({"pack_id": long_id}), encoding="utf-8")
                inst = pack_root / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                real_cli = skill_dir / "scripts" / "gopack"
                real_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                real_cli.chmod(0o755)
                (pack_root / "routers" / "go-guide" / "SKILL.md").write_text("# Go\n", encoding="utf-8")

                os.symlink(skill_dir, skills_dir / "go")
                decoy = td / "decoy"
                decoy.mkdir()
                (decoy / "SKILL.md").write_text("# Decoy\n", encoding="utf-8")
                os.symlink(decoy, skills_dir / "go-guide")

                make_upstream(
                    skill_dir / "data" / "upstream.db",
                    commit="",
                    full_schema=True,
                    extra_meta={
                        "pack_id": long_id,
                        "pack_name": "Go Long Pack",
                        "skill_name": "go",
                        "cli_name": "gopack",
                        "upstream_repo": "owner/repo",
                        "expected_routers_json": json.dumps(["go-guide"]),
                    },
                )

                # Corrupt candidate with non-string/broken file alongside valid pack must be isolated.
                broken_dir = skills_dir / "broken" / "data"
                broken_dir.mkdir(parents=True)
                (broken_dir / "upstream.db").write_text("not sqlite", encoding="utf-8")

                # Meta-only upstream DB without content tables must be degraded.
                meta_only = td / "meta_only.db"
                make_upstream(meta_only, include_content=False)

                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing-reg.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                raw_packs, reg_err = st.load_registered_packs()
                self.assertEqual(reg_err, "")
                self.assertEqual(len(raw_packs), 1)
                self.assertEqual(raw_packs[0]["cli_path"], str(real_cli.resolve()))
                self.assertEqual(raw_packs[0]["pack_root"], str(pack_root.resolve()))

                # Remote check without local baseline commit -> updateState == "unknown" (never "up-to-date").
                fake_sha = "b" * 40
                payload = json.dumps({"sha": fake_sha}).encode("utf-8")

                class FakeResp(io.BytesIO):
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False

                with mock.patch.object(st.urllib.request, "urlopen", return_value=FakeResp(payload)):
                    summary = st.collect_all(check_upstream=True)
                self.assertEqual(len(summary["packs"]), 1)
                p = summary["packs"][0]
                self.assertEqual(p["id"], long_id)
                self.assertEqual(p["routersInstalled"], 0)
                self.assertEqual(p["health"], "incomplete-install")
                self.assertEqual(p["remoteUpdateState"], "unknown")
                self.assertEqual(p["updateState"], "unknown")

                # Oversized remote response (> 262144 bytes) rejected cleanly.
                oversized = b"{" + (b" " * 262200)
                with mock.patch.object(st.urllib.request, "urlopen", return_value=FakeResp(oversized)):
                    sha, err = st.fetch_remote_head("owner/repo")
                self.assertEqual(sha, "")
                self.assertIn("too large", err)

                # Meta-only upstream DB rejected cleanly.
                degraded = st.inspect_pack({"id": "mo", "name": "MO", "upstream_db": str(meta_only), "local_db": str(td / "mo" / "local.db")})
                self.assertEqual(degraded["health"], "degraded")
                self.assertFalse(degraded["upstreamOk"])

                # BarWidget.qml checks: 128-char ID regex + local/remote update state merge.
                qml = BAR_QML.read_text(encoding="utf-8")
                self.assertIn("{0,127}", qml)
                self.assertIn("remoteUpdateState", qml)
                self.assertIn("localUpdateState", qml)
        finally:
            _restore_env(saved)

    def test_round4_convergence_parity(self):
        env_keys = (
            "HOME", "XDG_DATA_HOME", "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                home.mkdir()
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F13: Incomplete assets(x) schema must degrade even with valid meta.
                bad_assets = td / "bad_assets.db"
                conn = sqlite3.connect(bad_assets)
                conn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1');"
                    "CREATE TABLE assets (x TEXT);"
                )
                conn.close()
                res_bad = st.inspect_pack({"id": "bad-a", "name": "BadA", "upstream_db": str(bad_assets), "local_db": str(td / "ba" / "local.db")})
                self.assertEqual(res_bad["health"], "degraded")
                self.assertFalse(res_bad["upstreamOk"])

                # UI F14: BLOB-valued field in one registry row must NOT degrade or crash an unrelated healthy pack.
                good_up = td / "good_up.db"
                make_upstream(good_up, commit="a" * 40, corpus_count=3)
                good_loc = td / "good_loc" / "local.db"
                reg = td / "mixed_reg.db"
                rconn = sqlite3.connect(reg)
                rconn.executescript(
                    "CREATE TABLE packs ("
                    "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL);"
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('good-pack', 'Good Pack', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')",
                    (str(good_up), str(good_loc)),
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('blob-pack', 'Blob Pack', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')",
                    (b"\x80\x81blob", str(td / "bl" / "local.db")),
                )
                rconn.commit()
                rconn.close()

                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                mixed = st.collect_all(check_upstream=False)
                by_id = {p["id"]: p for p in mixed["packs"]}
                self.assertTrue(by_id["good-pack"]["upstreamOk"])
                self.assertEqual(by_id["good-pack"]["health"], "healthy")
                self.assertEqual(by_id["blob-pack"]["health"], "degraded")

                # UI F14: Rejected discovery candidates retain diagnostics in 'warnings'.
                skills_dir = home / ".agents" / "skills"
                (skills_dir / "corrupt-cand" / "data").mkdir(parents=True)
                (skills_dir / "corrupt-cand" / "data" / "upstream.db").write_text("bad", encoding="utf-8")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "absent-reg.db")
                disc = st.collect_all(check_upstream=False)
                self.assertTrue(disc.get("warnings"))
                self.assertTrue(any("corrupt-cand" in w for w in disc["warnings"]))

                # UI F30: Strict UTF-8 decoding rejects invalid UTF-8 bytes even when 'sha' looks valid.
                class FakeResp(io.BytesIO):
                    def __enter__(self):
                        return self
                    def __exit__(self, *args):
                        return False

                bad_utf8 = b'{"sha":"' + (b"a" * 40) + b'","msg":"\xff\xfe"}'
                with mock.patch.object(st.urllib.request, "urlopen", return_value=FakeResp(bad_utf8)):
                    sha, err = st.fetch_remote_head("owner/repo")
                self.assertEqual(sha, "")
                self.assertTrue(err)

                # UI F26: 128-char ID is preserved verbatim without truncation.
                id128 = "p" + ("z" * 127)
                p128 = st.inspect_pack({"id": id128, "name": "Long", "upstream_db": str(good_up), "local_db": str(good_loc)})
                self.assertEqual(p128["id"], id128)
        finally:
            _restore_env(saved)

    def test_round5_convergence_parity(self):
        env_keys = (
            "HOME", "XDG_DATA_HOME", "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        )
        saved = _save_env(env_keys)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                home.mkdir()
                bin_dir = home / ".local" / "bin"
                bin_dir.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F4 & F32 & G10: cli_name filename validation, pack_id mismatch, build_config.pack_dir repo discovery.
                src_repo = td / "src-pack-repo"
                src_repo.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(src_repo)], check=True)
                pack_root = td / "rendered" / "py-pack"
                skill_dir = pack_root / "py"
                (skill_dir / "data").mkdir(parents=True)
                (skill_dir / "scripts").mkdir(parents=True)
                (pack_root / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "pack_id": "pypack", "build_config": {"pack_dir": str(src_repo)}}),
                    encoding="utf-8",
                )
                inst = pack_root / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                good_cli = skill_dir / "scripts" / "pycli"
                good_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                good_cli.chmod(0o755)
                wrong_cli = skill_dir / "scripts" / "other"
                wrong_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                wrong_cli.chmod(0o755)
                os.symlink(good_cli, bin_dir / "pycli")

                up_py = skill_dir / "data" / "upstream.db"
                make_upstream(
                    up_py,
                    commit="a" * 40,
                    full_schema=True,
                    extra_meta={"pack_id": "pypack", "pack_name": "PyPack", "skill_name": "py", "cli_name": "pycli"},
                )
                loc_py = td / "loc_py" / "local.db"

                # G10: autodiscovery detects build_config.pack_dir repo even outside pack_root.
                (home / ".agents" / "skills").mkdir(parents=True)
                os.symlink(skill_dir, home / ".agents" / "skills" / "py")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "absent_reg.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                disc_packs, _ = st.load_registered_packs()
                self.assertEqual(len(disc_packs), 1)
                self.assertEqual(disc_packs[0]["repo_dir"], str(src_repo.resolve()))

                # F4: wrong CLI filename rejected; matching filename passes.
                bad_cli_res = st.inspect_pack({
                    "id": "pypack", "name": "PyPack", "upstream_db": str(up_py),
                    "local_db": str(loc_py), "cli_path": str(wrong_cli), "pack_root": str(pack_root),
                })
                self.assertEqual(bad_cli_res["health"], "degraded")
                self.assertIn("cli_name", bad_cli_res["updateError"])

                ok_cli_res = st.inspect_pack({
                    "id": "pypack", "name": "PyPack", "upstream_db": str(up_py),
                    "local_db": str(loc_py), "cli_path": str(good_cli), "pack_root": str(pack_root),
                })
                self.assertEqual(ok_cli_res["health"], "healthy")

                # F32: pack id mismatch with meta.pack_id is degraded.
                mismatch_res = st.inspect_pack({
                    "id": "cpppack", "name": "CppPack", "upstream_db": str(up_py),
                    "local_db": str(td / "loc_cpp" / "local.db"),
                })
                self.assertEqual(mismatch_res["health"], "degraded")
                self.assertIn("pack_id", mismatch_res["updateError"])

                # F13: ordinary non-FTS5 problems_fts and orphaned problem_id in problems_fts both fail validation.
                fake_fts_up = td / "fake_fts_up.db"
                fconn = sqlite3.connect(fake_fts_up)
                fconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE TABLE problems_fts (title, symptom, cause, fix, tags, problem_id);"
                    "INSERT INTO problems VALUES (1, 's1', 'Kernel bug', 'boot', 'Panic', '', 'Fix', '', 'high', 'common', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problems_fts VALUES ('Kernel bug', 'Panic', '', 'Fix', '', 1);"
                )
                fconn.close()
                fake_res = st.inspect_pack({"id": "fk", "name": "FK", "upstream_db": str(fake_fts_up), "local_db": str(td / "fk" / "local.db")})
                self.assertEqual(fake_res["health"], "degraded")
                self.assertFalse(fake_res["upstreamOk"])

                orphan_fts_up = td / "orphan_fts_up.db"
                oconn = sqlite3.connect(orphan_fts_up)
                oconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', 'Kernel bug', 'boot', 'Panic', '', 'Fix', '', 'high', 'common', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problems_fts VALUES ('Panic', 'Kernel bug', '', 'Fix', '', 999);"
                )
                oconn.close()
                orphan_res = st.inspect_pack({"id": "or", "name": "OR", "upstream_db": str(orphan_fts_up), "local_db": str(td / "or" / "local.db")})
                self.assertEqual(orphan_res["health"], "degraded")
                self.assertFalse(orphan_res["upstreamOk"])

                # F14 & F26: NUL-containing path and two >128-char IDs sharing 128-char prefix are isolated without breaking healthy pack.
                reg = td / "r5_reg.db"
                rconn = sqlite3.connect(reg)
                rconn.executescript(
                    "CREATE TABLE packs ("
                    "id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', "
                    "updated_at TEXT NOT NULL);"
                )
                long_pfx = "x" * 128
                rconn.execute(
                    "INSERT INTO packs VALUES ('pypack', 'PyPack', '', ?, ?, ?, ?, '', '', '', '2026-12-15T00:00:00Z')",
                    (str(up_py), str(loc_py), str(good_cli), str(pack_root)),
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('nul-pack', 'Nul', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')",
                    ("/tmp/bad\x00path/up.db", str(td / "nul_loc" / "local.db")),
                )
                rconn.execute(
                    "INSERT INTO packs VALUES (?, 'LongA', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')",
                    (long_pfx + "a", str(up_py), str(td / "la" / "local.db")),
                )
                rconn.execute(
                    "INSERT INTO packs VALUES (?, 'LongB', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')",
                    (long_pfx + "b", str(up_py), str(td / "lb" / "local.db")),
                )
                rconn.commit()
                rconn.close()

                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                r5_sum = st.collect_all(check_upstream=False)
                self.assertEqual(len(r5_sum["packs"]), 4)
                py_out = [p for p in r5_sum["packs"] if p["id"] == "pypack"]
                self.assertEqual(len(py_out), 1)
                self.assertEqual(py_out[0]["health"], "healthy")
                self.assertTrue(py_out[0]["launchable"])
                nul_out = [p for p in r5_sum["packs"] if p["id"] == "nul-pack"]
                self.assertEqual(nul_out[0]["health"], "degraded")
                self.assertFalse(nul_out[0]["launchable"])
                long_outs = [p for p in r5_sum["packs"] if p["id"].startswith("invalid:" + long_pfx[:20])]
                self.assertEqual(len(long_outs), 2)
                self.assertNotEqual(long_outs[0]["id"], long_outs[1]["id"])
                self.assertEqual(long_outs[0]["health"], "degraded")
                self.assertEqual(long_outs[1]["health"], "degraded")
                self.assertFalse(long_outs[0]["launchable"])
                self.assertFalse(long_outs[1]["launchable"])

                # F33: OPINIONATED_PREFS_DB targeting local.db or registry.db is refused without altering DB schema.
                target_loc_dir = td / "target_loc"
                target_loc_dir.mkdir()
                target_loc = target_loc_dir / "local.db"
                lconn = sqlite3.connect(target_loc)
                lconn.executescript(
                    "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, "
                    "summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '', "
                    "relation TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);"
                )
                lconn.close()
                os.environ["OPINIONATED_PREFS_DB"] = str(target_loc)
                with self.assertRaises(ValueError):
                    st.write_auto_check_minutes(30)
                self.assertEqual(st.read_auto_check_minutes(), 0)
                chk = sqlite3.connect(target_loc)
                tbls = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                chk.close()
                self.assertNotIn("prefs", tbls)

                # Even renamed copy of a local.db (not named local.db) is rejected by schema validation.
                renamed_loc = td / "sneaky_prefs.db"
                renamed_loc.write_bytes(target_loc.read_bytes())
                os.environ["OPINIONATED_PREFS_DB"] = str(renamed_loc)
                with self.assertRaises(sqlite3.DatabaseError):
                    st.write_auto_check_minutes(30)
                chk2 = sqlite3.connect(renamed_loc)
                tbls2 = {r[0] for r in chk2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                chk2.close()
                self.assertNotIn("prefs", tbls2)
        finally:
            _restore_env(saved)

    def test_round6_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB", "PYCLI_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                bin_dir = home / ".local" / "bin"
                bin_dir.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F34 & Core F33: Absent upstream.db validates manifest skill_name/cli_name and honors <ENV_PREFIX>_UPSTREAM_DB.
                pack_root = td / "packs" / "py-pack"
                skill_dir = pack_root / "py"
                (skill_dir / "scripts").mkdir(parents=True)
                (pack_root / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "pack_id": "pypack", "skill_name": "py", "cli_name": "pycli", "env_prefix": "PYCLI"}),
                    encoding="utf-8",
                )
                inst = pack_root / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                good_cli = skill_dir / "scripts" / "pycli"
                decoy_cli = skill_dir / "scripts" / "other"
                for c in (good_cli, decoy_cli):
                    c.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    c.chmod(0o755)

                missing_up = skill_dir / "data" / "upstream.db"
                ok_decoy, _, err_decoy = st._verify_registered_cli_path(str(decoy_cli), str(pack_root), str(missing_up))
                self.assertFalse(ok_decoy)
                self.assertIn("cli_name", err_decoy)

                env_up = td / "override_up.db"
                make_upstream(
                    env_up,
                    commit="a" * 40,
                    extra_meta={"pack_id": "pypack", "skill_name": "py", "cli_name": "pycli", "env_prefix": "PYCLI"},
                )
                os.environ["PYCLI_UPSTREAM_DB"] = str(env_up)
                ok_good, resolved_root, err_good = st._verify_registered_cli_path(str(good_cli), str(pack_root), str(env_up))
                self.assertTrue(ok_good, err_good)
                self.assertEqual(Path(resolved_root), pack_root.resolve())

                # UI F36: Unique value constraint on prefs is rejected; valid upsert preserves unrelated prefs.
                bad_prefs = td / "bad_prefs.db"
                bp = sqlite3.connect(bad_prefs)
                bp.execute("CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL UNIQUE)")
                bp.commit()
                bp.close()
                os.environ["OPINIONATED_PREFS_DB"] = str(bad_prefs)
                with self.assertRaises(sqlite3.DatabaseError):
                    st.write_auto_check_minutes(30)

                good_prefs = td / "good_prefs.db"
                gp = sqlite3.connect(good_prefs)
                gp.execute("CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                gp.execute("INSERT INTO prefs VALUES ('theme_hint', 'dark')")
                gp.commit()
                gp.close()
                os.environ["OPINIONATED_PREFS_DB"] = str(good_prefs)
                st.write_auto_check_minutes(1440)
                chk = sqlite3.connect(good_prefs)
                rows = dict(chk.execute("SELECT key, value FROM prefs").fetchall())
                chk.close()
                self.assertEqual(rows, {"theme_hint": "dark", "auto_check_minutes": "1440"})

                # UI F37 + Core F36 + Core F39: Unicode 'Café' passes; partial FTS5 columns and foreign local_entries fail.
                uni_up = td / "unicode_up.db"
                uconn = sqlite3.connect(uni_up)
                uconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'uni');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', 'Café', 'cat', 'Sym', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1');"
                    "INSERT INTO problems_fts VALUES ('Sym', 'Café', '', 'Fix', '', 1);"
                )
                uconn.close()
                uni_res = st.inspect_pack({"id": "uni", "name": "Uni", "upstream_db": str(uni_up), "local_db": str(td / "u_loc" / "local.db")})
                self.assertEqual(uni_res["health"], "healthy")
                self.assertTrue(uni_res["upstreamOk"])

                part_up = td / "part_fts_up.db"
                pconn = sqlite3.connect(part_up)
                pconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5(title, problem_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', 'Title', 'cat', 'Sym', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1');"
                    "INSERT INTO problems_fts VALUES ('Title', 1);"
                )
                pconn.close()
                part_res = st.inspect_pack({"id": "part", "name": "Part", "upstream_db": str(part_up), "local_db": str(td / "p_loc" / "local.db")})
                self.assertEqual(part_res["health"], "degraded")
                self.assertFalse(part_res["upstreamOk"])

                foreign_up = td / "foreign_up.db"
                foreign_up.write_bytes(uni_up.read_bytes())
                fconn = sqlite3.connect(foreign_up)
                fconn.execute("CREATE TABLE local_entries (id TEXT PRIMARY KEY)")
                fconn.commit()
                fconn.close()
                foreign_res = st.inspect_pack({"id": "uni", "name": "Foreign", "upstream_db": str(foreign_up), "local_db": str(td / "f_loc" / "local.db")})
                self.assertEqual(foreign_res["health"], "degraded")
                self.assertFalse(foreign_res["upstreamOk"])

                # UI F39 & Core F41: Path vs str comparisons work cleanly.
                self.assertTrue(st._same_file_or_path(uni_up, str(uni_up)))

                # UI F44: BarWidget disables MouseArea when launchable === false or invalid pack ID.
                qml_text = BAR_QML.read_text(encoding="utf-8")
                self.assertIn("modelData.launchable !== false", qml_text)
                self.assertIn("root.validPackIdRe.test", qml_text)
        finally:
            _restore_env(saved)

    def test_round7_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB", "_3D_TOOL_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F45 + UI F51 + Core F33: Rendered manifest with pack=null & pack_path derives _3D_TOOL,
                # rejects decoy scripts/other when upstream.db is absent, and honors _3D_TOOL_UPSTREAM_DB + >64-char prefix.
                pack_root = td / "packs" / "3d-pack"
                skill_dir = pack_root / "3d-tool"
                (skill_dir / "scripts").mkdir(parents=True)
                pack_json = td / "pack.json"
                pack_json.write_text(
                    json.dumps({"pack_id": "3d-pack", "skill_name": "3d-tool", "cli_name": "3d-tool"}),
                    encoding="utf-8",
                )
                (pack_root / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(pack_json)}}),
                    encoding="utf-8",
                )
                inst = pack_root / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                good_cli = skill_dir / "scripts" / "3d-tool"
                decoy_cli = skill_dir / "scripts" / "other"
                for c in (good_cli, decoy_cli):
                    c.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                    c.chmod(0o755)

                missing_up = skill_dir / "data" / "upstream.db"
                ok_decoy, _, err_decoy = st._verify_registered_cli_path(str(decoy_cli), str(pack_root), str(missing_up))
                self.assertFalse(ok_decoy)
                self.assertIn("cli_name", err_decoy)

                # Even with manifest lacking skill_name/cli_name and missing upstream.db, scripts/other is refused!
                empty_root = td / "packs" / "empty-id-pack"
                empty_skill = empty_root / "sk"
                (empty_skill / "scripts").mkdir(parents=True)
                (empty_root / ".skillpack-manifest.json").write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
                (empty_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (empty_root / "install.sh").chmod(0o755)
                unverified_cli = empty_skill / "scripts" / "other"
                unverified_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                unverified_cli.chmod(0o755)
                ok_unver, _, _ = st._verify_registered_cli_path(str(unverified_cli), str(empty_root), str(empty_skill / "data" / "upstream.db"))
                self.assertFalse(ok_unver)

                env_up = td / "3d_override_up.db"
                make_upstream(
                    env_up,
                    commit="a" * 40,
                    extra_meta={"pack_id": "3d-pack", "skill_name": "3d-tool", "cli_name": "3d-tool"},
                )
                os.environ["_3D_TOOL_UPSTREAM_DB"] = str(env_up)
                ok_3d, _, err_3d = st._verify_registered_cli_path(str(good_cli), str(pack_root), str(env_up))
                self.assertTrue(ok_3d, err_3d)

                long_pfx = "VERYLONG_" + ("X" * 70) + "_PFX"
                os.environ.pop("_3D_TOOL_UPSTREAM_DB", None)
                os.environ[f"{long_pfx}_UPSTREAM_DB"] = str(env_up)
                try:
                    ok_lp, _, err_lp = st._verify_registered_cli_path(
                        str(good_cli), str(pack_root), str(env_up), meta_env_prefix=long_pfx
                    )
                    self.assertTrue(ok_lp, err_lp)
                finally:
                    os.environ.pop(f"{long_pfx}_UPSTREAM_DB", None)

                # UI F48 + Core F5 + Core F39: 11-row tokenless prefix, single-char '猫', decomposed Unicode, and skill_sections content priority.
                rows11_up = td / "rows11_up.db"
                rconn = sqlite3.connect(rows11_up)
                rconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'r11');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                )
                for i in range(1, 11):
                    rconn.execute(
                        "INSERT INTO problems VALUES (?, ?, '---', 'c', '---', '', '---', '', 'low', 'rare', '', 'ok', 'high', '', '', '')",
                        (i, f"s-{i}"),
                    )
                    rconn.execute("INSERT INTO problem_sources VALUES (?, ?)", (i, f"https://example.invalid/source/{i}"))
                    rconn.execute("INSERT INTO problems_fts VALUES ('', '', '', '', '', ?)", (i,))
                rconn.execute(
                    "INSERT INTO problems VALUES (11, 's-11', 'Real', 'c', 'realmatch', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '')"
                )
                rconn.execute("INSERT INTO problem_sources VALUES (11, 'https://example.invalid/source/11')")
                rconn.execute("INSERT INTO problems_fts VALUES ('', '', '', '', '', 11)")
                rconn.commit()
                rconn.close()
                r11_res = st.inspect_pack({"id": "r11", "name": "R11", "upstream_db": str(rows11_up), "local_db": str(td / "l11" / "local.db")})
                self.assertEqual(r11_res["health"], "degraded")
                self.assertFalse(r11_res["upstreamOk"])

                cat_bad = td / "cat_bad.db"
                cconn = sqlite3.connect(cat_bad)
                cconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'catb');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 'c1', '猫', 'c', '---', '', '---', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1');"
                    "INSERT INTO problems_fts VALUES ('', '', '', '', '', 1);"
                )
                cconn.close()
                cat_res = st.inspect_pack({"id": "catb", "name": "CatB", "upstream_db": str(cat_bad), "local_db": str(td / "lcat" / "local.db")})
                self.assertEqual(cat_res["health"], "degraded")
                self.assertFalse(cat_res["upstreamOk"])

                decomp_ok = td / "decomp_ok.db"
                dconn = sqlite3.connect(decomp_ok)
                dconn.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'decok');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 'd1', 'cafe\u0301teria', 'c', 'a\u0301b 猫', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1');"
                    "INSERT INTO problems_fts VALUES ('a\u0301b 猫', 'cafe\u0301teria', '', 'Fix', '', 1);"
                    "CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);"
                    "CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));"
                    "CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);"
                    "CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO skills VALUES ('sk', 'desc', '[\"SKILL.md\"]');"
                    "INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'T', 'body');"
                    "INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', '', 1, 1, 'hiddenbody');"
                    "INSERT INTO skill_sections_fts VALUES ('', 'sk', 'SKILL.md', '', 'sk:SKILL.md#1');"
                )
                dconn.close()
                # Empty heading + unindexed body fails skill_sections_fts probe!
                sec_bad_res = st.inspect_pack({"id": "decok", "name": "DecOk", "upstream_db": str(decomp_ok), "local_db": str(td / "ldec" / "local.db")})
                self.assertEqual(sec_bad_res["health"], "degraded")
                self.assertFalse(sec_bad_res["upstreamOk"])

                # Index the body too -> passes with decomposed Unicode!
                dconn2 = sqlite3.connect(decomp_ok)
                dconn2.execute("DELETE FROM skill_sections_fts")
                dconn2.execute("INSERT INTO skill_sections_fts VALUES ('', 'sk', 'SKILL.md', 'hiddenbody', 'sk:SKILL.md#1')")
                dconn2.commit()
                dconn2.close()
                dec_res = st.inspect_pack({"id": "decok", "name": "DecOk", "upstream_db": str(decomp_ok), "local_db": str(td / "ldec" / "local.db")})
                self.assertEqual(dec_res["health"], "healthy")
                self.assertTrue(dec_res["upstreamOk"])

                # UI F50 + UI F53: Noncanonical local.db filename and cross-pack upstream alias are both non-launchable.
                noncanon = st.inspect_pack({"id": "decok", "name": "BadLoc", "upstream_db": str(decomp_ok), "local_db": str(td / "other.db")})
                self.assertEqual(noncanon["health"], "degraded")
                self.assertFalse(noncanon["launchable"])

                p1 = {"id": "p1", "name": "P1", "upstream_db": str(decomp_ok), "local_db": str(td / "p1" / "local.db")}
                p2 = {"id": "p2", "name": "P2", "upstream_db": str(decomp_ok), "local_db": str(td / "p2" / "local.db")}
                p2_res = st.inspect_pack(p2, all_packs=[p1, p2])
                self.assertEqual(p2_res["health"], "degraded")
                self.assertFalse(p2_res["launchable"])

                # UI F52: Fallback git walk without build_config.pack_dir crosses >3 ancestor dirs.
                deep_repo = td / "deep_repo"
                deep_skill = deep_repo / "a" / "b" / "c" / "d" / "packs" / "p" / "sk"
                deep_skill.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(deep_repo)], check=True)
                self.assertEqual(st._find_repo_dir(deep_skill), str(deep_repo.resolve()))
        finally:
            _restore_env(saved)

    def test_round8_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F54: Symlink immediate parent of pack_path and foreign owner of pack.json are both refused.
                pack_root = td / "packs" / "f54-pack"
                skill_dir = pack_root / "f54"
                (skill_dir / "scripts").mkdir(parents=True)
                real_cfg_dir = td / "real_cfg_dir"
                real_cfg_dir.mkdir()
                real_cfg = real_cfg_dir / "pack.json"
                real_cfg.write_text(
                    json.dumps({"pack_id": "f54-pack", "skill_name": "f54", "cli_name": "f54cli"}),
                    encoding="utf-8",
                )
                sym_cfg_dir = td / "sym_cfg_dir"
                os.symlink(real_cfg_dir, sym_cfg_dir)
                (pack_root / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(sym_cfg_dir / "pack.json")}}),
                    encoding="utf-8",
                )
                inst = pack_root / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                cli = skill_dir / "scripts" / "f54cli"
                cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli.chmod(0o755)
                ok_sym, _, _ = st._verify_registered_cli_path(str(cli), str(pack_root), str(skill_dir / "data" / "upstream.db"))
                self.assertFalse(ok_sym)

                # Foreign-owned pack.json (even in real_cfg_dir) refused via os.fstat st_uid check.
                (pack_root / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(real_cfg)}}),
                    encoding="utf-8",
                )
                real_fstat = os.fstat
                with mock.patch("os.fstat") as mock_fstat:
                    def fake_fstat(fd):
                        sr = real_fstat(fd)
                        return os.stat_result((
                            sr.st_mode, sr.st_ino, sr.st_dev, sr.st_nlink,
                            sr.st_uid + 1000, sr.st_gid, sr.st_size, sr.st_atime, sr.st_mtime, sr.st_ctime
                        ))
                    mock_fstat.side_effect = fake_fstat
                    ok_uid, _, _ = st._verify_registered_cli_path(str(cli), str(pack_root), str(skill_dir / "data" / "upstream.db"))
                self.assertFalse(ok_uid)

                # UI F57 + G16: valid SQLite DB named <other>-wal passes standalone, degrades only when aliased.
                up_a = td / "f57_up.db"
                make_upstream(up_a, extra_meta={"pack_id": "a"})
                wal_up = td / "f57_up.db-wal"
                make_upstream(wal_up, extra_meta={"pack_id": "b"})
                p_a = {"id": "a", "name": "A", "upstream_db": str(up_a), "local_db": str(td / "la" / "local.db")}
                p_wal = {"id": "b", "name": "B", "upstream_db": str(wal_up), "local_db": str(td / "lb" / "local.db")}
                res_wal_solo = st.inspect_pack(p_wal, all_packs=[p_wal])
                self.assertEqual(res_wal_solo["health"], "healthy")
                self.assertTrue(res_wal_solo["launchable"])
                res_wal = st.inspect_pack(p_wal, all_packs=[p_a, p_wal])
                self.assertEqual(res_wal["health"], "degraded")
                self.assertFalse(res_wal["launchable"])

                loc_dir = td / "loc_jsonl_alias"
                loc_dir.mkdir()
                jsonl_up = loc_dir / "local.jsonl"
                make_upstream(jsonl_up, extra_meta={"pack_id": "jl"})
                res_jl = st.inspect_pack({"id": "jl", "name": "JL", "upstream_db": str(jsonl_up), "local_db": str(loc_dir / "local.db")})
                self.assertEqual(res_jl["health"], "degraded")
                self.assertFalse(res_jl["launchable"])

                # UI F58: ALL degraded packs (missing upstream, mismatched pack_id, CLI failure, exception) have launchable=False!
                res_missing = st.inspect_pack({"id": "m", "name": "Missing", "upstream_db": str(td / "no.db"), "local_db": str(td / "lm" / "local.db")})
                self.assertEqual(res_missing["health"], "degraded")
                self.assertFalse(res_missing["launchable"])

                res_mismatch = st.inspect_pack({"id": "wrong", "name": "Wrong", "upstream_db": str(up_a), "local_db": str(td / "lw" / "local.db")})
                self.assertEqual(res_mismatch["health"], "degraded")
                self.assertFalse(res_mismatch["launchable"])

                res_cli = st.inspect_pack({
                    "id": "a", "name": "BadCli", "upstream_db": str(up_a),
                    "local_db": str(td / "lc" / "local.db"), "cli_path": str(td / "missing_cli"),
                })
                self.assertEqual(res_cli["health"], "degraded")
                self.assertFalse(res_cli["launchable"])

                with mock.patch.object(st, "_inspect_pack_inner", side_effect=RuntimeError("boom")):
                    res_exc = st.inspect_pack({"id": "a", "name": "Exc", "upstream_db": str(up_a), "local_db": str(td / "le" / "local.db")})
                self.assertEqual(res_exc["health"], "degraded")
                self.assertFalse(res_exc["launchable"])

                # UI F59 + Core F5 + Core F39 + Core F47: All-row FTS5/vocab, \uE000/\U0001F9EAtest, and BLOB rejection.
                row2_unidx = td / "r8_row2_unidx.db"
                c1 = sqlite3.connect(row2_unidx)
                c1.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'r2u');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', 'First', 'c', 'Sym1', '', 'Fix1', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problems VALUES (2, 's2', 'Second', 'c', 'Sym2', '', 'Fix2', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1'), (2, 'https://example.invalid/source/2');"
                    "INSERT INTO problems_fts VALUES ('Sym1', 'First', '', 'Fix1', '', 1);"
                    "INSERT INTO problems_fts VALUES ('', '', '', '', '', 2);"
                )
                c1.close()
                r2_res = st.inspect_pack({"id": "r2u", "name": "R2U", "upstream_db": str(row2_unidx), "local_db": str(td / "l2u" / "local.db")})
                self.assertEqual(r2_res["health"], "degraded")
                self.assertFalse(r2_res["upstreamOk"])

                # UI G16 + F61: matching punctuation-only / PUA-only fields trigger _sqlite_has_tokens() and pass as healthy.
                pua_punct = td / "r8_pua_punct.db"
                c2 = sqlite3.connect(pua_punct)
                c2.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'pua');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', '\uE000', 'c', '---', '---', '---', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1');"
                    "INSERT INTO problems_fts VALUES ('---', '\uE000', '---', '---', '', 1);"
                )
                c2.close()
                pua_res = st.inspect_pack({"id": "pua", "name": "PUA", "upstream_db": str(pua_punct), "local_db": str(td / "lpua" / "local.db")})
                self.assertEqual(pua_res["health"], "healthy", pua_res.get("updateError"))
                self.assertTrue(pua_res["upstreamOk"])
                self.assertTrue(pua_res["launchable"])

                pua_good = td / "r8_pua_good.db"
                c3 = sqlite3.connect(pua_good)
                c3.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'puag');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', '\uE000abc', 'c', '\U0001F9EAtest', '', 'Fix', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1');"
                    "INSERT INTO problems_fts VALUES ('\U0001F9EAtest', '\uE000abc', '', 'Fix', '', 1);"
                )
                c3.close()
                pg_res = st.inspect_pack({"id": "puag", "name": "PUAG", "upstream_db": str(pua_good), "local_db": str(td / "lpg" / "local.db")})
                self.assertEqual(pg_res["health"], "healthy")
                self.assertTrue(pg_res["upstreamOk"])

                blob_up = td / "r8_blob.db"
                c4 = sqlite3.connect(blob_up)
                c4.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'blb');"
                    "CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);"
                    "CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));"
                    "CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);"
                    "CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO skills VALUES ('sk', 'desc', '[\"SKILL.md\"]');"
                    "INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'T', 'body');"
                    "INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', X'DEADBEEF', 1, 1, 'body');"
                    "INSERT INTO skill_sections_fts VALUES (X'DEADBEEF', 'sk', 'SKILL.md', 'body', 'sk:SKILL.md#1');"
                )
                c4.close()
                blb_res = st.inspect_pack({"id": "blb", "name": "Blob", "upstream_db": str(blob_up), "local_db": str(td / "lblb" / "local.db")})
                self.assertEqual(blb_res["health"], "degraded")
                self.assertFalse(blb_res["upstreamOk"])
        finally:
            _restore_env(saved)

    def test_round9_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F61: valid skill_sections.body = '---' exercises _sqlite_has_tokens without NameError.
                sec_punct = td / "r9_sec_punct.db"
                cs = sqlite3.connect(sec_punct)
                cs.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'sp');"
                    "CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);"
                    "CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));"
                    "CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);"
                    "CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO skills VALUES ('sk', 'desc', '[\"SKILL.md\"]');"
                    "INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'Heading', '---');"
                    "INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', 'Heading', 1, 1, '---');"
                    "INSERT INTO skill_sections_fts VALUES ('Heading', 'sk', 'SKILL.md', '---', 'sk:SKILL.md#1');"
                )
                cs.close()
                sp_res = st.inspect_pack({"id": "sp", "name": "SP", "upstream_db": str(sec_punct), "local_db": str(td / "lsp" / "local.db")})
                self.assertEqual(sp_res["health"], "healthy", sp_res.get("updateError"))
                self.assertTrue(sp_res["upstreamOk"])
                self.assertTrue(sp_res["launchable"])

                # Core F62: stale FTS5 shadow postings rejected by PRAGMA quick_check(1).
                stale_up = td / "r9_stale_fts.db"
                cst = sqlite3.connect(stale_up)
                cst.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'stl');"
                    "CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT NOT NULL);"
                    "CREATE TABLE problems ("
                    "id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT, "
                    "symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT, "
                    "severity TEXT, frequency TEXT, danger TEXT, audit_status TEXT, "
                    "audit_confidence TEXT, audit_note TEXT, cause_reconciled TEXT, checked_against TEXT);"
                    "CREATE TABLE problem_tags (problem_id INTEGER, tag TEXT, PRIMARY KEY (problem_id, tag));"
                    "CREATE TABLE problem_sources (problem_id INTEGER, url TEXT);"
                    "CREATE VIRTUAL TABLE problems_fts USING fts5("
                    "symptom, title, cause, fix, tags, problem_id UNINDEXED, "
                    "tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO problems VALUES (1, 's1', 'First', 'c', 'alpha', '', 'Fix1', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problems VALUES (2, 's2', 'Second', 'c', 'beta', '', 'Fix2', '', 'low', 'rare', '', 'ok', 'high', '', '', '');"
                    "INSERT INTO problem_sources VALUES (1, 'https://example.invalid/source/1'), (2, 'https://example.invalid/source/2');"
                    "INSERT INTO problems_fts VALUES ('alpha', 'First', '', 'Fix1', '', 1);"
                    "INSERT INTO problems_fts VALUES ('beta', 'Second', '', 'Fix2', '', 2);"
                    "UPDATE problems SET symptom = 'raretoken' WHERE id = 2;"
                    "UPDATE problems_fts_content SET c0 = 'raretoken' WHERE id = 2;"
                )
                cst.close()
                _, stale_ok, stale_err = st.read_upstream_meta_and_validate(stale_up)
                self.assertFalse(stale_ok)
                self.assertIn("quick_check", stale_err)
                stl_res = st.inspect_pack({"id": "stl", "name": "Stale", "upstream_db": str(stale_up), "local_db": str(td / "lstl" / "local.db")})
                self.assertEqual(stl_res["health"], "degraded")
                self.assertFalse(stl_res["launchable"])

                # UI F66: matching BLOB section_id in skill_sections and skill_sections_fts rejected.
                blob_sid = td / "r9_blob_sid.db"
                cbs = sqlite3.connect(blob_sid)
                cbs.executescript(
                    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                    "INSERT INTO meta VALUES ('schema_version', '1'), ('pack_id', 'bsid');"
                    "CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);"
                    "CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));"
                    "CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);"
                    "CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = \"unicode61 remove_diacritics 2\");"
                    "INSERT INTO skills VALUES ('sk', 'desc', '[\"SKILL.md\"]');"
                    "INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'Heading', 'Body');"
                    "INSERT INTO skill_sections VALUES (1, X'CAFE', 'sk', 'SKILL.md', 'Heading', 1, 1, 'Body');"
                    "INSERT INTO skill_sections_fts VALUES ('Heading', 'sk', 'SKILL.md', 'Body', X'CAFE');"
                )
                cbs.close()
                bsid_res = st.inspect_pack({"id": "bsid", "name": "BlobSid", "upstream_db": str(blob_sid), "local_db": str(td / "lbsid" / "local.db")})
                self.assertEqual(bsid_res["health"], "degraded")
                self.assertFalse(bsid_res["upstreamOk"])
                self.assertFalse(bsid_res["launchable"])

                # UI F62: derived pack_id from product enforced with and without CLI when upstream meta.pack_id is missing.
                pr_drv = td / "packs" / "python-pack"
                sk_drv = pr_drv / "python"
                (sk_drv / "data").mkdir(parents=True)
                (sk_drv / "scripts").mkdir(parents=True)
                drv_cfg = td / "drv_pack.json"
                drv_cfg.write_text(
                    json.dumps({"product": "Python", "skill_name": "python", "cli_name": "pypack"}),
                    encoding="utf-8",
                )
                (pr_drv / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(drv_cfg)}}),
                    encoding="utf-8",
                )
                (pr_drv / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr_drv / "install.sh").chmod(0o755)
                cli_drv = sk_drv / "scripts" / "pypack"
                cli_drv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_drv.chmod(0o755)
                (home / ".local" / "bin" / "pypack").symlink_to(cli_drv)

                up_drv = sk_drv / "data" / "upstream.db"
                make_upstream(up_drv, full_schema=True, extra_meta={"pack_id": "python", "skill_name": "python", "cli_name": "pypack"})
                good_drv = st.inspect_pack({
                    "id": "python", "name": "Python", "upstream_db": str(up_drv),
                    "local_db": str(td / "ldrv_ok" / "local.db"),
                    "cli_path": str(cli_drv), "pack_root": str(pr_drv),
                })
                self.assertEqual(good_drv["health"], "healthy", good_drv.get("updateError"))
                self.assertTrue(good_drv["launchable"])

                up_no_pid = td / "up_no_pid.db"
                up_no_pid.write_bytes(up_drv.read_bytes())
                cnp = sqlite3.connect(up_no_pid)
                cnp.execute("DELETE FROM meta WHERE key = 'pack_id'")
                cnp.commit()
                cnp.close()
                os.environ["PYPACK_UPSTREAM_DB"] = str(up_no_pid)
                try:
                    bad_with_cli = st.inspect_pack({
                        "id": "python", "name": "Python", "upstream_db": str(up_no_pid),
                        "local_db": str(td / "ldrv_b1" / "local.db"),
                        "cli_path": str(cli_drv), "pack_root": str(pr_drv),
                    })
                    self.assertEqual(bad_with_cli["health"], "degraded")
                    self.assertFalse(bad_with_cli["launchable"])

                    bad_no_cli = st.inspect_pack({
                        "id": "python", "name": "Python", "upstream_db": str(up_no_pid),
                        "local_db": str(td / "ldrv_b2" / "local.db"),
                        "cli_path": "", "pack_root": str(pr_drv),
                    })
                    self.assertEqual(bad_no_cli["health"], "degraded")
                    self.assertFalse(bad_no_cli["launchable"])
                finally:
                    os.environ.pop("PYPACK_UPSTREAM_DB", None)

                # UI F63 & F64: '..' symlink traversal and FIFO O_NONBLOCK on pack_path.
                real_cfg_dir = td / "r9_real_cfg"
                real_cfg_dir.mkdir()
                real_pack_json = real_cfg_dir / "pack.json"
                real_pack_json.write_text(json.dumps({"pack_id": "f63", "skill_name": "sk", "cli_name": "skcli"}), encoding="utf-8")
                sym_jump = td / "r9_sym_jump"
                sym_jump.symlink_to(real_cfg_dir)
                dotdot_pack = str(sym_jump) + "/../r9_real_cfg/pack.json"
                self.assertIsNone(st._read_safe_pack_json_bytes(dotdot_pack))

                fifo_path = real_cfg_dir / "fifo.json"
                os.mkfifo(fifo_path)
                self.assertIsNone(st._read_safe_pack_json_bytes(str(fifo_path)))

                # UI F65: resolved canonical DB family catches symlinked upstream vs target -wal/-shm/-journal.
                real_up_f65 = td / "real_target_up.db"
                make_upstream(real_up_f65, extra_meta={"pack_id": "p1"})
                sym_up_f65 = td / "sym_up.db"
                sym_up_f65.symlink_to(real_up_f65)
                p1 = {"id": "p1", "name": "P1", "upstream_db": str(sym_up_f65), "local_db": str(td / "lf65_1" / "local.db")}
                for sfx in ("-wal", "-shm", "-journal"):
                    sc_up = td / ("real_target_up.db" + sfx)
                    make_upstream(sc_up, extra_meta={"pack_id": "p2"})
                    p2 = {"id": "p2", "name": "P2", "upstream_db": str(sc_up), "local_db": str(td / ("lf65_" + sfx) / "local.db")}
                    res_sc = st.inspect_pack(p2, all_packs=[p1, p2])
                    self.assertEqual(res_sc["health"], "degraded", f"expected degraded for {sfx}")
                    self.assertFalse(res_sc["launchable"])
        finally:
            _restore_env(saved)

    def test_round10_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F69: Unreadable and malformed JSON pack_path degrade both with and without CLI; generic DB stays healthy.
                pr = td / "packs" / "r10-f69"
                sk = pr / "py"
                (sk / "data").mkdir(parents=True)
                (sk / "scripts").mkdir(parents=True)
                (pr / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr / "install.sh").chmod(0o755)
                cli = sk / "scripts" / "pypack"
                cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli.chmod(0o755)
                up = sk / "data" / "upstream.db"
                make_upstream(up, extra_meta={"skill_name": "py", "cli_name": "pypack"})  # missing pack_id

                unreadable_cfg = td / "f69_unreadable.json"
                unreadable_cfg.write_text(json.dumps({"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}), encoding="utf-8")
                unreadable_cfg.chmod(0o000)
                try:
                    (pr / ".skillpack-manifest.json").write_text(
                        json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(unreadable_cfg)}}),
                        encoding="utf-8",
                    )
                    for reg_cli in (str(cli), ""):
                        res = st.inspect_pack({
                            "id": "pypack", "name": "Py", "upstream_db": str(up),
                            "local_db": str(td / "lf69_1" / "local.db"),
                            "cli_path": reg_cli, "pack_root": str(pr),
                        })
                        self.assertEqual(res["health"], "degraded")
                        self.assertFalse(res["launchable"])
                finally:
                    unreadable_cfg.chmod(0o600)

                bad_cfg = td / "f69_bad.json"
                bad_cfg.write_text("{malformed", encoding="utf-8")
                (pr / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(bad_cfg)}}),
                    encoding="utf-8",
                )
                for reg_cli in (str(cli), ""):
                    res = st.inspect_pack({
                        "id": "pypack", "name": "Py", "upstream_db": str(up),
                        "local_db": str(td / "lf69_2" / "local.db"),
                        "cli_path": reg_cli, "pack_root": str(pr),
                    })
                    self.assertEqual(res["health"], "degraded")
                    self.assertFalse(res["launchable"])

                gen_up = td / "f69_generic.db"
                make_upstream(gen_up, extra_meta={"pack_id": "gen"})
                res_gen = st.inspect_pack({
                    "id": "gen", "name": "Gen", "upstream_db": str(gen_up),
                    "local_db": str(td / "lf69_gen" / "local.db"),
                })
                self.assertEqual(res_gen["health"], "healthy", res_gen.get("updateError"))
                self.assertTrue(res_gen["launchable"])

                # UI F70: Space-padded pack_id, skill_name, cli_name are compared verbatim and degraded.
                good_cfg = td / "f70_good.json"
                good_cfg.write_text(json.dumps({"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}), encoding="utf-8")
                (pr / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack": None, "pack_path": str(good_cfg)}}),
                    encoding="utf-8",
                )
                (home / ".local" / "bin" / "pypack").symlink_to(cli)
                for field, val in (("pack_id", " pypack "), ("skill_name", " py "), ("cli_name", " pypack ")):
                    meta = {"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}
                    meta[field] = val
                    pad_up = td / f"f70_{field}.db"
                    make_upstream(pad_up, extra_meta=meta)
                    os.environ["PYPACK_UPSTREAM_DB"] = str(pad_up)
                    try:
                        for reg_cli in (str(cli), ""):
                            res_pad = st.inspect_pack({
                                "id": "pypack", "name": "Py", "upstream_db": str(pad_up),
                                "local_db": str(td / f"lf70_{field}" / "local.db"),
                                "cli_path": reg_cli, "pack_root": str(pr),
                            })
                            self.assertEqual(res_pad["health"], "degraded", f"expected degraded for padded {field}")
                            self.assertFalse(res_pad["launchable"])
                    finally:
                        os.environ.pop("PYPACK_UPSTREAM_DB", None)

                # UI F71: Explicit role-only DB family expansion (no filename sniffing).
                reg_dir = td / "f71_reg_dir"
                reg_dir.mkdir()
                reg_local_name = reg_dir / "local.db"
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg_local_name)
                up_lock_alias = reg_dir / "local.db.lock"
                make_upstream(up_lock_alias, extra_meta={"pack_id": "f71a"})
                res_reg_alias = st.inspect_pack({
                    "id": "f71a", "name": "F71A", "upstream_db": str(up_lock_alias),
                    "local_db": str(td / "lf71_a" / "local.db"),
                })
                self.assertEqual(res_reg_alias["health"], "degraded")
                self.assertFalse(res_reg_alias["launchable"])
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_f71_reg.db")

                up_dir = td / "f71_up_dir"
                up_dir.mkdir()
                u_loc = up_dir / "local.db"
                u_jsonl = up_dir / "local.jsonl"
                u_reg = up_dir / "registry.db"
                u_reg_lock = up_dir / "registry.db.lock"
                make_upstream(u_loc, extra_meta={"pack_id": "u1"})
                make_upstream(u_jsonl, extra_meta={"pack_id": "u2"})
                make_upstream(u_reg, extra_meta={"pack_id": "u3"})
                make_upstream(u_reg_lock, extra_meta={"pack_id": "u4"})
                p_u1 = {"id": "u1", "name": "U1", "upstream_db": str(u_loc), "local_db": str(td / "lf71_1" / "local.db")}
                p_u2 = {"id": "u2", "name": "U2", "upstream_db": str(u_jsonl), "local_db": str(td / "lf71_2" / "local.db")}
                p_u3 = {"id": "u3", "name": "U3", "upstream_db": str(u_reg), "local_db": str(td / "lf71_3" / "local.db")}
                p_u4 = {"id": "u4", "name": "U4", "upstream_db": str(u_reg_lock), "local_db": str(td / "lf71_4" / "local.db")}
                all_u = [p_u1, p_u2, p_u3, p_u4]
                for p in all_u:
                    rp = st.inspect_pack(p, all_packs=all_u)
                    self.assertEqual(rp["health"], "healthy", rp.get("updateError"))
                    self.assertTrue(rp["launchable"])
        finally:
            _restore_env(saved)

    def test_round11_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                pr = td / "packs" / "r11-mf"
                sk = pr / "py"
                (sk / "data").mkdir(parents=True)
                (sk / "scripts").mkdir(parents=True)
                (pr / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr / "install.sh").chmod(0o755)
                cli = sk / "scripts" / "pypack"
                cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli.chmod(0o755)
                (home / ".local" / "bin" / "pypack").symlink_to(cli)
                up = sk / "data" / "upstream.db"
                make_upstream(up, full_schema=True, extra_meta={"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"})
                ext_cfg = td / "r11_pack.json"
                ext_cfg.write_text(json.dumps({"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}), encoding="utf-8")

                bad_manifests = [
                    # F76: build_config: null, bad schema_version, bad routers.
                    {"schema_version": 1, "build_config": None},
                    {"schema_version": 2},
                    {"schema_version": True},
                    {"schema_version": 1, "routers": "bad"},
                    # F77: conflicting top-level vs inline pack; inline pack + missing pack_path.
                    {"schema_version": 1, "pack_id": "other", "build_config": {"pack": {"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}}},
                    {"schema_version": 1, "build_config": {"pack": {"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}, "pack_path": str(td / "missing.json")}},
                    # F78: trailing-space pack_path; space-padded config fields.
                    {"schema_version": 1, "build_config": {"pack": None, "pack_path": str(ext_cfg) + " "}},
                    {"schema_version": 1, "build_config": {"pack": {"pack_id": " pypack ", "skill_name": "py", "cli_name": "pypack"}}},
                    {"schema_version": 1, "build_config": {"pack": {"pack_id": "pypack", "skill_name": " py", "cli_name": "pypack"}}},
                    {"schema_version": 1, "build_config": {"pack": {"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack "}}},
                ]
                for idx, mf_obj in enumerate(bad_manifests):
                    (pr / ".skillpack-manifest.json").write_text(json.dumps(mf_obj), encoding="utf-8")
                    for reg_cli in (str(cli), ""):
                        res = st.inspect_pack({
                            "id": "pypack", "name": "Py", "upstream_db": str(up),
                            "local_db": str(td / f"lr11_{idx}" / "local.db"),
                            "cli_path": reg_cli, "pack_root": str(pr),
                        })
                        self.assertEqual(res["health"], "degraded", f"expected degraded for mf #{idx} cli={reg_cli!r}")
                        self.assertFalse(res["launchable"])

                # Valid matching pack_path + inline pack + matching top-level passes cleanly.
                (pr / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "pypack",
                        "build_config": {
                            "pack": {"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"},
                            "pack_path": str(ext_cfg),
                        },
                    }),
                    encoding="utf-8",
                )
                good = st.inspect_pack({
                    "id": "pypack", "name": "Py", "upstream_db": str(up),
                    "local_db": str(td / "lr11_good" / "local.db"),
                    "cli_path": str(cli), "pack_root": str(pr),
                })
                self.assertEqual(good["health"], "healthy", good.get("updateError"))
                self.assertTrue(good["launchable"])
        finally:
            _restore_env(saved)

    def test_round12_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # UI F82: Manifest with empty/null build_config still enforces meta pack_id, skill_name, cli_name.
                pr = td / "packs" / "r12-f82"
                sk = pr / "py"
                (sk / "data").mkdir(parents=True)
                (sk / "scripts").mkdir(parents=True)
                (pr / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr / "install.sh").chmod(0o755)
                cli = sk / "scripts" / "pypack"
                cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli.chmod(0o755)
                (home / ".local" / "bin" / "pypack").symlink_to(cli)
                up_nopid = sk / "data" / "upstream.db"
                make_upstream(up_nopid, extra_meta={"skill_name": "py", "cli_name": "pypack"})

                for idx, mf_obj in enumerate([
                    {"schema_version": 1, "build_config": {}},
                    {"schema_version": 1},
                    {"schema_version": 1, "build_config": {"pack": None, "pack_path": None}},
                ]):
                    (pr / ".skillpack-manifest.json").write_text(json.dumps(mf_obj), encoding="utf-8")
                    for reg_cli in (str(cli), ""):
                        res = st.inspect_pack({
                            "id": "pypack", "name": "Py", "upstream_db": str(up_nopid),
                            "local_db": str(td / f"lf82_{idx}" / "local.db"),
                            "cli_path": reg_cli, "pack_root": str(pr),
                        })
                        self.assertEqual(res["health"], "degraded", f"F82 failed for mf#{idx} cli={reg_cli!r}")
                        self.assertFalse(res["launchable"])

                # Generic DB without .skillpack-manifest.json remains healthy & launchable.
                gen_up = td / "r12_generic.db"
                make_upstream(gen_up)
                res_gen = st.inspect_pack({
                    "id": "gen", "name": "Gen", "upstream_db": str(gen_up),
                    "local_db": str(td / "lf82_gen" / "local.db"),
                })
                self.assertEqual(res_gen["health"], "healthy", res_gen.get("updateError"))
                self.assertTrue(res_gen["launchable"])

                # UI F83 & F85: Explicit null pack_id/env_prefix, trailing newline env_prefix, uncapped >128 skill/cli, schema_version 1.0.
                long_skill = "sk-" + ("a" * 127)
                long_cli = "cli-" + ("b" * 126)
                pr83 = td / "packs" / "r12-f83"
                sk83 = pr83 / long_skill
                (sk83 / "data").mkdir(parents=True)
                (sk83 / "scripts").mkdir(parents=True)
                (pr83 / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr83 / "install.sh").chmod(0o755)
                cli83 = sk83 / "scripts" / long_cli
                cli83.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli83.chmod(0o755)
                (home / ".local" / "bin" / long_cli).symlink_to(cli83)
                up83 = sk83 / "data" / "upstream.db"
                make_upstream(up83, full_schema=True, extra_meta={"pack_id": "f83", "skill_name": long_skill, "cli_name": long_cli})
                cfg83 = td / "f83_cfg.json"
                (pr83 / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1.0, "build_config": {"pack": None, "pack_path": str(cfg83)}}),
                    encoding="utf-8",
                )
                for bad_cfg in (
                    {"pack_id": None, "product": "f83", "skill_name": long_skill, "cli_name": long_cli},
                    {"pack_id": "f83", "skill_name": long_skill, "cli_name": long_cli, "env_prefix": None},
                    {"pack_id": "f83", "skill_name": long_skill, "cli_name": long_cli, "env_prefix": "PYCLI\n"},
                ):
                    cfg83.write_text(json.dumps(bad_cfg), encoding="utf-8")
                    r_bad = st.inspect_pack({
                        "id": "f83", "name": "F83", "upstream_db": str(up83),
                        "local_db": str(td / "lf83_bad" / "local.db"),
                        "cli_path": str(cli83), "pack_root": str(pr83),
                    })
                    self.assertEqual(r_bad["health"], "degraded", f"expected degraded for {bad_cfg!r}")
                    self.assertFalse(r_bad["launchable"])

                cfg83.write_text(
                    json.dumps({"pack_id": "f83", "skill_name": long_skill, "cli_name": long_cli}),
                    encoding="utf-8",
                )
                r_good = st.inspect_pack({
                    "id": "f83", "name": "F83", "upstream_db": str(up83),
                    "local_db": str(td / "lf83_good" / "local.db"),
                    "cli_path": str(cli83), "pack_root": str(pr83),
                })
                self.assertEqual(r_good["health"], "healthy", r_good.get("updateError"))
                self.assertTrue(r_good["launchable"])

                # UI F87: Plugin degrades desynced local_fts (obsolete indexed text) while allowing SQL NULL == '' parity.
                loc_dir = td / "lf87"
                loc_dir.mkdir()
                loc_db = loc_dir / "local.db"
                lc = sqlite3.connect(loc_db)
                lc.executescript(
                    """
                    CREATE TABLE local_entries (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL CHECK (kind IN ('override', 'device', 'env', 'logbook')),
                        title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT,
                        supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '',
                        relation TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE VIRTUAL TABLE local_fts USING fts5(
                        title, summary, supersedes, tags, body, entry_id UNINDEXED,
                        tokenize = "unicode61 remove_diacritics 2"
                    );
                    INSERT INTO local_entries VALUES ('e1', 'device', 'GPU', '', '', '', '', '', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z', 1);
                    INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
                    VALUES (1, 'GPU', NULL, NULL, NULL, NULL, 'e1');
                    """
                )
                lc.commit()
                lc.close()
                r_null_ok = st.inspect_pack({
                    "id": "gen", "name": "Gen", "upstream_db": str(gen_up), "local_db": str(loc_db),
                })
                self.assertEqual(r_null_ok["health"], "healthy", r_null_ok.get("updateError"))
                self.assertTrue(r_null_ok["launchable"])

                lc2 = sqlite3.connect(loc_db)
                lc2.execute("UPDATE local_fts SET body = 'obsolete-fts-text' WHERE entry_id = 'e1'")
                lc2.commit()
                self.assertEqual(lc2.execute("PRAGMA quick_check").fetchone()[0], "ok")
                lc2.close()
                r_desync = st.inspect_pack({
                    "id": "gen", "name": "Gen", "upstream_db": str(gen_up), "local_db": str(loc_db),
                })
                self.assertEqual(r_desync["health"], "degraded")
                self.assertFalse(r_desync["launchable"])
        finally:
            _restore_env(saved)

    def test_round13_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # F82: Registry row / pack dict with empty pack_root="" and cli_path="" still recovers pack_root
                # from upstream_db and enforces meta identity across all 4 manifest shapes.
                pr = td / "packs" / "r13-f82"
                sk = pr / "py"
                (sk / "data").mkdir(parents=True)
                (sk / "scripts").mkdir(parents=True)
                (pr / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr / "install.sh").chmod(0o755)
                cli = sk / "scripts" / "pypack"
                cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli.chmod(0o755)
                up_nopid = sk / "data" / "upstream.db"
                make_upstream(up_nopid, extra_meta={"skill_name": "py", "cli_name": "pypack"})

                reg = td / "r13_reg.db"
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                rconn = sqlite3.connect(reg)
                rconn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('pypack', 'Py', '', ?, ?, '', '', '', '', '', '2026-12-15T00:00:00Z')",
                    (str(up_nopid), str(td / "lf82_reg" / "local.db")),
                )
                rconn.commit()
                rconn.close()

                for idx, mf_obj in enumerate([
                    {"schema_version": 1},
                    {"schema_version": 1, "build_config": {}},
                    {"schema_version": 1, "build_config": {"pack": None, "pack_path": None}},
                    {"schema_version": 1, "build_config": None},
                ]):
                    (pr / ".skillpack-manifest.json").write_text(json.dumps(mf_obj), encoding="utf-8")
                    res = st.inspect_pack({
                        "id": "pypack", "name": "Py", "upstream_db": str(up_nopid),
                        "local_db": str(td / f"lf82_dir_{idx}" / "local.db"),
                        "cli_path": "", "pack_root": "",
                    })
                    self.assertEqual(res["health"], "degraded", f"F82 inspect_pack failed on #{idx}")
                    self.assertFalse(res["launchable"])
                    summary = st.collect_all(check_upstream=False)
                    self.assertEqual(summary["packs"][0]["health"], "degraded", f"F82 collect_all failed on #{idx}")
                    self.assertFalse(summary["packs"][0]["launchable"])

                # Generic DB without .skillpack-manifest.json stays healthy and launchable.
                gen_up = td / "r13_generic.db"
                make_upstream(gen_up)
                res_gen = st.inspect_pack({
                    "id": "gen", "name": "Gen", "upstream_db": str(gen_up),
                    "local_db": str(td / "lf82_gen" / "local.db"),
                })
                self.assertEqual(res_gen["health"], "healthy", res_gen.get("updateError"))
                self.assertTrue(res_gen["launchable"])

                # F83: Top-level manifest explicit null on pack_id, skill_name, cli_name, env_prefix is rejected.
                up_full = sk / "data" / "upstream.db"
                up_full.unlink(missing_ok=True)
                make_upstream(up_full, extra_meta={"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"})
                (home / ".local" / "bin" / "pypack").symlink_to(cli)
                for null_key in ("pack_id", "skill_name", "cli_name", "env_prefix"):
                    mf_null = {
                        "schema_version": 1,
                        "build_config": {"pack": {"pack_id": "pypack", "skill_name": "py", "cli_name": "pypack"}},
                        null_key: None,
                    }
                    (pr / ".skillpack-manifest.json").write_text(json.dumps(mf_null), encoding="utf-8")
                    r_null = st.inspect_pack({
                        "id": "pypack", "name": "Py", "upstream_db": str(up_full),
                        "local_db": str(td / f"lf83_{null_key}" / "local.db"),
                        "cli_path": str(cli), "pack_root": str(pr),
                    })
                    self.assertEqual(r_null["health"], "degraded", f"expected degraded for top-level {null_key}: null")
                    self.assertFalse(r_null["launchable"])
        finally:
            _restore_env(saved)

    def test_round14_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # F82: Missing install.sh AND upstream file symlink aliases still enforce rendered pack identity.
                pr = td / "packs" / "r14-f82"
                sk = pr / "py"
                (sk / "data").mkdir(parents=True)
                (sk / "scripts").mkdir(parents=True)
                inst = pr / "install.sh"
                inst.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                inst.chmod(0o755)
                cli = sk / "scripts" / "pypack"
                cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli.chmod(0o755)

                up_nopid = sk / "data" / "upstream.db"
                make_upstream(up_nopid, extra_meta={"skill_name": "py", "cli_name": "pypack"})

                alias_up = td / "alias_upstream.db"
                alias_up.symlink_to(up_nopid)

                reg = td / "r14_reg.db"
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                rconn = sqlite3.connect(reg)
                rconn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                rconn.execute(
                    "INSERT INTO packs VALUES ('pypack', 'Py', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')",
                    (str(alias_up), str(td / "lf82_alias_reg" / "local.db")),
                )
                rconn.commit()
                rconn.close()

                shapes = [
                    {"schema_version": 1},
                    {"schema_version": 1, "build_config": {}},
                    {"schema_version": 1, "build_config": {"pack": None, "pack_path": None}},
                    {"schema_version": 1, "build_config": None},
                ]
                for idx, mf_obj in enumerate(shapes):
                    (pr / ".skillpack-manifest.json").write_text(json.dumps(mf_obj), encoding="utf-8")
                    res = st.inspect_pack({
                        "id": "pypack", "name": "Py", "upstream_db": str(alias_up),
                        "local_db": str(td / f"lf82_alias_{idx}" / "local.db"),
                        "cli_path": "", "pack_root": "",
                    })
                    self.assertEqual(res["health"], "degraded", f"F82 alias inspect_pack failed on #{idx}")
                    self.assertFalse(res["launchable"])
                    summary = st.collect_all(check_upstream=False)
                    self.assertEqual(summary["packs"][0]["health"], "degraded", f"F82 alias collect_all failed on #{idx}")
                    self.assertFalse(summary["packs"][0]["launchable"])

                # Remove install.sh and switch registry row to direct up_nopid with pack_root="" / cli_path="".
                inst.unlink()
                rconn = sqlite3.connect(reg)
                rconn.execute("UPDATE packs SET upstream_db = ? WHERE id = 'pypack'", (str(up_nopid),))
                rconn.commit()
                rconn.close()
                for idx, mf_obj in enumerate(shapes):
                    (pr / ".skillpack-manifest.json").write_text(json.dumps(mf_obj), encoding="utf-8")
                    res = st.inspect_pack({
                        "id": "pypack", "name": "Py", "upstream_db": str(up_nopid),
                        "local_db": str(td / f"lf82_noinst_{idx}" / "local.db"),
                        "cli_path": "", "pack_root": "",
                    })
                    self.assertEqual(res["health"], "degraded", f"F82 missing install.sh failed on #{idx}")
                    self.assertFalse(res["launchable"])
                    summary = st.collect_all(check_upstream=False)
                    self.assertEqual(summary["packs"][0]["health"], "degraded", f"F82 missing install.sh collect_all failed on #{idx}")
                    self.assertFalse(summary["packs"][0]["launchable"])

                # Generic DB without .skillpack-manifest.json stays healthy and launchable.
                gen_up = td / "r14_generic.db"
                make_upstream(gen_up)
                res_gen = st.inspect_pack({
                    "id": "gen", "name": "Gen", "upstream_db": str(gen_up),
                    "local_db": str(td / "lf82_gen" / "local.db"),
                })
                self.assertEqual(res_gen["health"], "healthy", res_gen.get("updateError"))
                self.assertTrue(res_gen["launchable"])
        finally:
            _restore_env(saved)

    def test_round16_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                (home / ".agents" / "skills").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # 1. F82: Symlinked skill in rendered pack whose data/ points externally still retains rendered pack_root.
                pr = td / "packs" / "r16-extdata"
                sk = pr / "sk82d"
                sk.mkdir(parents=True)
                (pr / ".skillpack-manifest.json").write_text('{"schema_version":1}\n', encoding="utf-8")
                ext_data = td / "ext_data"
                ext_data.mkdir()
                ext_up = ext_data / "upstream.db"
                make_upstream(ext_up, full_schema=True, extra_meta={"pack_id": ""})
                with sqlite3.connect(ext_up) as conn:
                    conn.execute("DELETE FROM meta WHERE key = 'pack_id'")
                    conn.commit()
                (sk / "data").symlink_to(ext_data)
                (home / ".agents" / "skills" / "sk82d").symlink_to(sk)

                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg16.db")
                discovered, _ = st.load_registered_packs()
                self.assertEqual(len(discovered), 1)
                self.assertEqual(Path(discovered[0]["pack_root"]).resolve(), pr.resolve())
                res = st.inspect_pack(discovered[0])
                self.assertEqual(res["health"], "degraded")
                self.assertFalse(res["launchable"])
                (home / ".agents" / "skills" / "sk82d").unlink()

                # 2. F97: Invalid later-check candidate with same pack_id does not block subsequent valid candidate.
                sk_bad = home / ".agents" / "skills" / "aaa-bad97" / "data"
                sk_good = home / ".agents" / "skills" / "zzz-good97" / "data"
                sk_bad.mkdir(parents=True)
                sk_good.mkdir(parents=True)
                make_upstream(sk_bad / "upstream.db", extra_meta={"pack_id": "p97", "pack_name": "Bad 97", "local_dir_name": "../bad"})
                make_upstream(sk_good / "upstream.db", extra_meta={"pack_id": "p97", "pack_name": "Good 97", "local_dir_name": "good97"})
                discovered2, _ = st.load_registered_packs()
                self.assertEqual(len(discovered2), 1)
                self.assertEqual(discovered2[0]["id"], "p97")
                self.assertEqual(discovered2[0]["name"], "Good 97")
        finally:
            _restore_env(saved)

    def test_round17_convergence_parity(self):
        saved = _save_env([
            "HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
            "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB", "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                (home / ".local" / "bin").mkdir(parents=True)
                (home / ".agents" / "skills").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg17.db")

                # 1. F82: OPINIONATED_UPSTREAM_DB pointing to external DB still acquires rendered pack_root from symlinked skill alias.
                pr = td / "packs" / "r17-extenv"
                sk = pr / "sk82env"
                sk.mkdir(parents=True)
                (pr / ".skillpack-manifest.json").write_text('{"schema_version":1}\n', encoding="utf-8")
                ext_data = td / "ext_env_data"
                ext_data.mkdir()
                ext_up = ext_data / "upstream.db"
                make_upstream(ext_up, full_schema=True, extra_meta={"pack_id": ""})
                with sqlite3.connect(ext_up) as conn:
                    conn.execute("DELETE FROM meta WHERE key = 'pack_id'")
                    conn.commit()
                (sk / "data").symlink_to(ext_data)
                (home / ".agents" / "skills" / "sk82env").symlink_to(sk)
                os.environ["OPINIONATED_UPSTREAM_DB"] = str(ext_up)
                try:
                    discovered, _ = st.load_registered_packs()
                    self.assertEqual(len(discovered), 1)
                    self.assertEqual(Path(discovered[0]["pack_root"]).resolve(), pr.resolve())
                    res = st.inspect_pack(discovered[0])
                    self.assertEqual(res["health"], "degraded")
                    self.assertFalse(res["launchable"])
                finally:
                    os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                    (home / ".agents" / "skills" / "sk82env").unlink()

                # 2. F97: Candidate whose local.db is a symlink does not reserve pack_id or block later valid candidate.
                sk_bad = home / ".agents" / "skills" / "aaa-badloc" / "data"
                sk_good = home / ".agents" / "skills" / "zzz-goodloc" / "data"
                sk_bad.mkdir(parents=True)
                sk_good.mkdir(parents=True)
                make_upstream(sk_bad / "upstream.db", extra_meta={"pack_id": "p97loc", "pack_name": "Bad Loc", "local_dir_name": "badloc"})
                make_upstream(sk_good / "upstream.db", extra_meta={"pack_id": "p97loc", "pack_name": "Good Loc", "local_dir_name": "goodloc"})
                bad_ldir = Path(os.environ["XDG_DATA_HOME"]) / "badloc"
                bad_ldir.mkdir(parents=True)
                decoy = td / "decoy.db"
                decoy.write_text("decoy", encoding="utf-8")
                (bad_ldir / "local.db").symlink_to(decoy)

                discovered2, _ = st.load_registered_packs()
                self.assertEqual(len(discovered2), 1)
                self.assertEqual(discovered2[0]["id"], "p97loc")
                self.assertEqual(discovered2[0]["name"], "Good Loc")

                # 3. F98: Persistent stat drift during inspect_pack upstream reads degrades instead of mixing digest & metadata.
                counter = {"n": 0}
                real_stat = os.stat
                good_up = sk_good / "upstream.db"

                def drifting_stat(path, *args, **kwargs):
                    res_st = real_stat(path, *args, **kwargs)
                    if Path(path) == good_up:
                        counter["n"] += 1
                        return os.stat_result((
                            res_st.st_mode, res_st.st_ino, res_st.st_dev, res_st.st_nlink,
                            res_st.st_uid, res_st.st_gid, res_st.st_size + counter["n"],
                            res_st.st_atime, res_st.st_mtime, res_st.st_ctime,
                        ))
                    return res_st

                with mock.patch.object(st.os, "stat", side_effect=drifting_stat):
                    res_drift = st.inspect_pack(discovered2[0])
                self.assertEqual(res_drift["health"], "degraded")
                self.assertFalse(res_drift["upstreamOk"])
                self.assertEqual(res_drift["upstreamSha"], "")
                self.assertEqual(res_drift["corpusCount"], 0)
        finally:
            _restore_env(saved)

    def test_round18_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")

                # 1. F82: Registry row lacking pack_root recovers rendered pack_root via installed skill alias.
                pack_root82 = td / "packs" / "p82-pack"
                rendered_skill82 = pack_root82 / "p82-alias"
                (rendered_skill82 / "data").mkdir(parents=True)
                (rendered_skill82 / "scripts").mkdir(parents=True)
                real_up82 = rendered_skill82 / "data" / "upstream.db"
                make_upstream(
                    real_up82,
                    commit="a" * 40,
                    corpus_count=2,
                    full_schema=True,
                    extra_meta={"pack_id": "p82", "skill_name": "p82-alias", "cli_name": "p82pack"},
                )
                (pack_root82 / ".skillpack-manifest.json").write_text('{"pack_id":"p82"}\n', encoding="utf-8")
                inst_sh = pack_root82 / "install.sh"
                inst_sh.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(inst_sh, 0o755)
                cli82 = rendered_skill82 / "scripts" / "p82pack"
                cli82.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                os.chmod(cli82, 0o755)
                os.symlink(rendered_skill82, skills / "p82-alias")
                alias_up82 = skills / "p82-alias" / "data" / "upstream.db"
                (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
                os.symlink(cli82, home / ".local" / "bin" / "p82pack")

                reg82 = td / "reg82.db"
                conn82 = sqlite3.connect(reg82)
                conn82.executescript(
                    """
                    CREATE TABLE packs (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                        upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '',
                        pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '',
                        upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn82.execute(
                    "INSERT INTO packs VALUES ('p82', 'Pack 82', '', ?, ?, ?, '', '', '', '', '2026-12-16T00:00:00Z')",
                    (str(alias_up82), str(td / "loc82" / "local.db"), str(cli82)),
                )
                conn82.commit()
                conn82.close()
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg82)

                # F98: Verify _verify_registered_cli_path receives preloaded_up_meta inside the stat loop.
                reg_rows82, _ = st.load_registered_packs()
                self.assertEqual(len(reg_rows82), 1)
                with mock.patch.object(st, "_verify_registered_cli_path", wraps=st._verify_registered_cli_path) as m_cli:
                    p82 = st.inspect_pack(reg_rows82[0], check_upstream=False)
                self.assertEqual(p82["id"], "p82")
                self.assertTrue(p82["launchable"], msg=p82)
                self.assertTrue(p82["upstreamOk"], msg=p82)
                self.assertEqual(p82["updateError"], "", msg=p82)
                self.assertEqual(p82["health"], "healthy", msg=p82)
                self.assertTrue(m_cli.called)
                for c in m_cli.call_args_list:
                    meta_passed = c.kwargs.get("preloaded_up_meta") if "preloaded_up_meta" in c.kwargs else (c.args[7] if len(c.args) > 7 else None)
                    self.assertIsInstance(meta_passed, dict)
                    self.assertEqual(meta_passed.get("pack_id"), "p82")

                # Manifest pack_id mismatch degrades cleanly.
                (pack_root82 / ".skillpack-manifest.json").write_text('{"pack_id":"wrong-pack"}\n', encoding="utf-8")
                res82_deg = st.collect_all(check_upstream=False)
                self.assertEqual(res82_deg["packs"][0]["health"], "degraded", msg=res82_deg)

                # 2. F97: Symlinked local.db-wal sidecar is rejected in _inspect_pack_inner AND before load_registered_packs reserves pack_id.
                loc_dir = td / "loc97"
                loc_dir.mkdir()
                loc97 = loc_dir / "local.db"
                lconn = sqlite3.connect(loc97)
                lconn.execute("CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                lconn.execute("INSERT INTO local_meta VALUES ('schema_version', '2')")
                lconn.commit()
                lconn.close()
                wal_target = td / "wal-target.bin"
                wal_target.write_bytes(b"trap")
                os.symlink(wal_target, str(loc97) + "-wal")

                up97 = skills / "p97-skill" / "data" / "upstream.db"
                up97.parent.mkdir(parents=True)
                make_upstream(
                    up97,
                    commit="b" * 40,
                    corpus_count=3,
                    extra_meta={"pack_id": "p97-sym", "pack_name": "Discovered 97"},
                )

                reg97 = td / "reg97.db"
                conn97 = sqlite3.connect(reg97)
                conn97.executescript(
                    """
                    CREATE TABLE packs (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                        upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '',
                        pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '',
                        upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn97.execute(
                    "INSERT INTO packs VALUES ('p97-sym', 'Bad Registry Row', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')",
                    (str(up97), str(loc97)),
                )
                conn97.commit()
                conn97.close()
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg97)

                insp97 = st.inspect_pack({
                    "id": "p97-sym",
                    "name": "Direct Inspect",
                    "upstream_db": str(up97),
                    "local_db": str(loc97),
                })
                self.assertEqual(insp97["health"], "degraded")

                # Exercise auto-discovery seen_ids skipping: env candidate has poisoned loc97/local.db-wal;
                # load_registered_packs rejects it before reserving 'p97-sym', so skills candidate still surfaces.
                ext_up97 = td / "ext97" / "upstream.db"
                ext_up97.parent.mkdir(parents=True)
                make_upstream(
                    ext_up97,
                    commit="c" * 40,
                    corpus_count=1,
                    extra_meta={"pack_id": "p97-sym", "pack_name": "Bad Env Pack"},
                )
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg97.db")
                os.environ["OPINIONATED_UPSTREAM_DB"] = str(ext_up97)
                os.environ["OPINIONATED_LOCAL_DIR"] = str(loc_dir)

                all97 = st.collect_all(check_upstream=False)
                p97_ids = [p for p in all97["packs"] if p["id"] == "p97-sym"]
                self.assertEqual(len(p97_ids), 1)
                self.assertEqual(p97_ids[0]["name"], "Discovered 97")
                self.assertEqual(p97_ids[0]["health"], "healthy")
        finally:
            _restore_env(saved)

    def test_round19_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")

                # 1. F82: Missing manifest pack_id degrades cleanly even when upstream meta.pack_id is valid;
                # external-alias recovery with cli_path="" and pack_root="" recovers pack_root and rejects missing pack_id.
                ext_up = td / "ext19" / "upstream.db"
                ext_up.parent.mkdir(parents=True)
                make_upstream(
                    ext_up,
                    commit="a" * 40,
                    corpus_count=2,
                    extra_meta={"pack_id": "p82r19", "skill_name": "sk82r19", "cli_name": "cli82r19"},
                )
                pr = td / "packs" / "p82r19"
                sk = pr / "sk82r19"
                (sk / "data").mkdir(parents=True)
                (pr / ".skillpack-manifest.json").write_text('{"schema_version":1}\n', encoding="utf-8")
                os.symlink(ext_up, sk / "data" / "upstream.db")
                os.symlink(sk, skills / "sk82r19")

                reg = td / "reg19.db"
                conn = sqlite3.connect(reg)
                conn.executescript(
                    """
                    CREATE TABLE packs (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                        upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '',
                        pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '',
                        upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO packs VALUES ('p82r19', 'Pack 82 R19', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')",
                    (str(ext_up), str(td / "loc82" / "local.db")),
                )
                conn.commit()
                conn.close()
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)

                res82 = st.collect_all(check_upstream=False)
                self.assertEqual(len(res82["packs"]), 1)
                self.assertEqual(res82["packs"][0]["health"], "degraded")
                self.assertIn("pack_id", res82["packs"][0]["updateError"])

                # 2. F97: Env candidate pointing to same canonical upstream.db with unsafe local dir must not reserve seen_paths.
                os.unlink(skills / "sk82r19")
                up97 = skills / "p97-dup" / "data" / "upstream.db"
                up97.parent.mkdir(parents=True)
                make_upstream(
                    up97,
                    commit="b" * 40,
                    corpus_count=2,
                    extra_meta={"pack_id": "p97-dup", "pack_name": "Clean Installed 97"},
                )
                bad_loc_dir = td / "bad_env_loc"
                bad_loc_dir.mkdir()
                trap = td / "trap_wal.bin"
                trap.write_bytes(b"trap")
                os.symlink(trap, bad_loc_dir / "local.db-wal")

                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg19.db")
                os.environ["OPINIONATED_UPSTREAM_DB"] = str(up97)
                os.environ["OPINIONATED_LOCAL_DIR"] = str(bad_loc_dir)

                res97 = st.collect_all(check_upstream=False)
                p97_matches = [p for p in res97["packs"] if p["id"] == "p97-dup"]
                self.assertEqual(len(p97_matches), 1, msg=res97)
                self.assertEqual(p97_matches[0]["name"], "Clean Installed 97")
                self.assertEqual(p97_matches[0]["health"], "healthy", msg=p97_matches[0])
        finally:
            _restore_env(saved)

    def test_round20_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
            "TDOS_UPSTREAM_DB",
            "TDOS_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg20.db")

                # 1. F97: Conflicting TDOS env candidate sharing OPINIONATED_LOCAL_DIR must be rejected
                # before reserving seen_ids/seen_paths so valid installed pack-two fallback loads cleanly.
                shared_loc_dir = td / "shared_loc_20"
                shared_loc_dir.mkdir()
                up1 = td / "env1" / "upstream.db"
                up1.parent.mkdir()
                make_upstream(up1, commit="1" * 40, corpus_count=1, extra_meta={"pack_id": "pack-one", "pack_name": "Env One"})

                up2_env = td / "env2" / "upstream.db"
                up2_env.parent.mkdir()
                make_upstream(up2_env, commit="2" * 40, corpus_count=1, extra_meta={"pack_id": "pack-two", "pack_name": "Env Two Bad"})

                up2_inst = skills / "pack-two" / "data" / "upstream.db"
                up2_inst.parent.mkdir(parents=True)
                make_upstream(up2_inst, commit="2" * 40, corpus_count=1, extra_meta={"pack_id": "pack-two", "pack_name": "Installed Two"})

                os.environ["OPINIONATED_UPSTREAM_DB"] = str(up1)
                os.environ["OPINIONATED_LOCAL_DIR"] = str(shared_loc_dir)
                os.environ["TDOS_UPSTREAM_DB"] = str(up2_env)
                os.environ["TDOS_LOCAL_DIR"] = str(shared_loc_dir)

                discovered, warnings = st.load_registered_packs()
                by_id = {p["id"]: p for p in discovered}
                self.assertIn("pack-one", by_id, msg=discovered)
                self.assertIn("pack-two", by_id, msg=(discovered, warnings))
                self.assertEqual(by_id["pack-two"]["name"], "Installed Two")
                self.assertNotEqual(Path(by_id["pack-two"]["local_db"]).parent, shared_loc_dir)

                all_status = st.collect_all(check_upstream=False)
                st_by_id = {p["id"]: p for p in all_status["packs"]}
                self.assertEqual(st_by_id["pack-one"]["health"], "healthy", msg=st_by_id)
                self.assertEqual(st_by_id["pack-two"]["health"], "healthy", msg=st_by_id)

                # 2. F106: Missing upstream.db + another pack's valid CLI/manifest fails verification.
                pr_b = td / "packs" / "r20-pack-b"
                sk_b = pr_b / "sk-b"
                (sk_b / "data").mkdir(parents=True)
                (sk_b / "scripts").mkdir(parents=True)
                (pr_b / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "pack_id": "pack-b", "skill_name": "sk-b", "cli_name": "cli-b"}),
                    encoding="utf-8",
                )
                (pr_b / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pr_b / "install.sh").chmod(0o755)
                cli_b = sk_b / "scripts" / "cli-b"
                cli_b.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_b.chmod(0o755)
                make_upstream(sk_b / "data" / "upstream.db", extra_meta={"pack_id": "pack-b", "skill_name": "sk-b", "cli_name": "cli-b"})

                insp_a = st.inspect_pack({
                    "id": "pack-a",
                    "name": "Pack A",
                    "upstream_db": str(td / "missing_a" / "upstream.db"),
                    "local_db": str(td / "loc_a" / "local.db"),
                    "cli_path": str(cli_b),
                    "pack_root": "",
                })
                self.assertEqual(insp_a["health"], "degraded")
                self.assertFalse(insp_a["launchable"])
                self.assertIn("pack_id", insp_a["updateError"])
        finally:
            _restore_env(saved)

    def test_round21_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
            "TDOS_UPSTREAM_DB",
            "TDOS_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg21.db")

                # 1. F97: TDOS_UPSTREAM_DB points to pack-one env's missing $OPINIONATED_LOCAL_DIR/local.db;
                # pack-one has a valid installed fallback under ~/.agents/skills/pack-one/data/upstream.db.
                env_loc_dir = td / "env1_loc"
                env_loc_dir.mkdir()
                up1_env = td / "env1" / "upstream.db"
                up1_env.parent.mkdir()
                make_upstream(up1_env, commit="1" * 40, corpus_count=1, extra_meta={"pack_id": "pack-one", "pack_name": "Bad Env One"})

                up1_inst = skills / "pack-one" / "data" / "upstream.db"
                up1_inst.parent.mkdir(parents=True)
                make_upstream(up1_inst, commit="1" * 40, corpus_count=1, extra_meta={"pack_id": "pack-one", "pack_name": "Installed One"})

                os.environ["OPINIONATED_UPSTREAM_DB"] = str(up1_env)
                os.environ["OPINIONATED_LOCAL_DIR"] = str(env_loc_dir)
                os.environ["TDOS_UPSTREAM_DB"] = str(env_loc_dir / "local.db")
                os.environ.pop("TDOS_LOCAL_DIR", None)

                discovered, warnings = st.load_registered_packs()
                by_id = {p["id"]: p for p in discovered}
                self.assertIn("pack-one", by_id, msg=(discovered, warnings))
                self.assertEqual(by_id["pack-one"]["name"], "Installed One")
                self.assertNotEqual(Path(by_id["pack-one"]["local_db"]).parent, env_loc_dir)

                summary = st.collect_all(check_upstream=False)
                st_by_id = {p["id"]: p for p in summary["packs"]}
                self.assertEqual(st_by_id["pack-one"]["health"], "healthy", msg=st_by_id)

                # 2. F109: Single-snapshot inspect_pack verifies integrity, counts, and FTS parity cleanly.
                insp = st.inspect_pack(by_id["pack-one"])
                self.assertEqual(insp["health"], "healthy", msg=insp)
                self.assertEqual(insp["localActive"], 0)
        finally:
            _restore_env(saved)

    def test_round22_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg22.db")

                # 1. F109 + F116: Populated local.db + FTS snapshot succeeds cleanly, stale FTS degrades, active=2 degrades & zeroes counts.
                up = td / "r22_up.db"
                make_upstream(up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p22", "pack_name": "Pack 22"})
                loc = td / "r22_loc" / "local.db"
                loc.parent.mkdir(parents=True)
                lconn = sqlite3.connect(loc)
                lconn.executescript(
                    """
                    CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT INTO local_meta VALUES ('schema_version', '2');
                    INSERT INTO local_meta VALUES ('storage_mode', 'sqlite');
                    CREATE TABLE local_entries (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')),
                        title TEXT NOT NULL,
                        summary TEXT,
                        body TEXT NOT NULL,
                        tags TEXT,
                        supersedes TEXT,
                        source_slug TEXT NOT NULL DEFAULT '',
                        relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE VIRTUAL TABLE local_fts USING fts5(
                        title, summary, supersedes, tags, body, entry_id UNINDEXED,
                        tokenize = "unicode61 remove_diacritics 2"
                    );
                    INSERT INTO local_entries VALUES (
                        'ov-1', 'override', 'T1', 'S1', 'B1', 'override', '', '', '',
                        '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 1
                    );
                    INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
                    VALUES (1, 'T1', 'S1', '', 'override', 'B1', 'ov-1');
                    """
                )
                lconn.commit()
                lconn.close()

                pack_rec = {
                    "id": "p22",
                    "name": "Pack 22",
                    "upstream_db": str(up),
                    "local_db": str(loc),
                    "cli_path": "",
                    "pack_root": "",
                }
                ok_insp = st.inspect_pack(pack_rec)
                self.assertEqual(ok_insp["health"], "healthy", msg=ok_insp)
                self.assertEqual(ok_insp["localActive"], 1)
                self.assertEqual(ok_insp["localOverrides"], 1)

                # F109: Stale local_fts content must fail snapshot verification.
                lconn = sqlite3.connect(loc)
                lconn.execute("UPDATE local_entries SET body = 'Tampered' WHERE id = 'ov-1'")
                lconn.commit()
                lconn.close()
                stale_insp = st.inspect_pack(pack_rec)
                self.assertEqual(stale_insp["health"], "degraded", msg=stale_insp)
                self.assertEqual(stale_insp["localActive"], 0)

                # F116: Fix FTS on ov-1, add active=2 row without FTS -> must fail and zero counts.
                lconn = sqlite3.connect(loc)
                lconn.execute("UPDATE local_entries SET body = 'B1' WHERE id = 'ov-1'")
                lconn.execute(
                    "INSERT INTO local_entries VALUES ("
                    "'bad-act', 'device', 'Bad', '', 'B2', 'device', '', '', '', "
                    "'2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 2)"
                )
                lconn.commit()
                lconn.close()
                bad_act_insp = st.inspect_pack(pack_rec)
                self.assertEqual(bad_act_insp["health"], "degraded", msg=bad_act_insp)
                self.assertEqual(bad_act_insp["localActive"], 0)

                # 2. F118: built_commit != repo_commit and remote == repo_commit -> rebuild-needed (not update-available).
                repo_dir = td / "repo22"
                repo_dir.mkdir()
                a_sha = "a" * 40
                b_sha = "b" * 40
                c_sha = "c" * 40
                up_upd = td / "up_f118.db"
                make_upstream(up_upd, commit=a_sha, corpus_count=1, extra_meta={"pack_id": "p118", "pack_name": "Pack 118"})
                rec_118 = {
                    "id": "p118",
                    "name": "Pack 118",
                    "upstream_db": str(up_upd),
                    "local_db": str(td / "loc118" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                    "repo_dir": str(repo_dir),
                    "upstream_repo": "owner/repo",
                }
                orig_git_head = st.git_head
                orig_fetch = st.fetch_remote_head
                try:
                    st.git_head = lambda _rd: b_sha
                    st.fetch_remote_head = lambda _ur: (b_sha, "")
                    res_rebuilt = st.inspect_pack(rec_118, check_upstream=True)
                    self.assertEqual(res_rebuilt["updateState"], "rebuild-needed", msg=res_rebuilt)
                    self.assertEqual(res_rebuilt["health"], "rebuild-needed", msg=res_rebuilt)

                    st.fetch_remote_head = lambda _ur: (c_sha, "")
                    res_remote = st.inspect_pack(rec_118, check_upstream=True)
                    self.assertEqual(res_remote["updateState"], "update-available", msg=res_remote)
                finally:
                    st.git_head = orig_git_head
                    st.fetch_remote_head = orig_fetch
        finally:
            _restore_env(saved)

    def test_round23_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs23.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg23.db")

                up = td / "r23_up.db"
                make_upstream(up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p23", "pack_name": "Pack 23"})
                loc = td / "r23_loc" / "local.db"
                loc.parent.mkdir(parents=True)
                lconn = sqlite3.connect(loc)
                lconn.executescript(
                    """
                    CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT INTO local_meta VALUES ('schema_version', '2');
                    INSERT INTO local_meta VALUES ('storage_mode', 'sqlite');
                    CREATE TABLE local_entries (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL CHECK (kind IN ('override','device','env','logbook')),
                        title TEXT NOT NULL,
                        summary TEXT,
                        body TEXT NOT NULL,
                        tags TEXT,
                        supersedes TEXT,
                        source_slug TEXT NOT NULL DEFAULT '',
                        relation TEXT NOT NULL DEFAULT '' CHECK (relation IN ('','override','clone','note')),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        active INTEGER NOT NULL DEFAULT 1
                    );
                    CREATE VIRTUAL TABLE local_fts USING fts5(
                        title, summary, supersedes, tags, body UNINDEXED, entry_id UNINDEXED,
                        tokenize = "unicode61 remove_diacritics 2"
                    );
                    INSERT INTO local_entries VALUES (
                        'ov-23', 'override', 'T23', 'S23', 'Body23', 'override', '', '', '',
                        '2026-12-16T00:00:00Z', '2026-12-16T00:00:00Z', 1
                    );
                    INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
                    VALUES (1, 'T23', 'S23', '', 'override', 'Body23', 'ov-23');
                    """
                )
                lconn.commit()
                lconn.close()

                pack_rec = {
                    "id": "p23",
                    "name": "Pack 23",
                    "upstream_db": str(up),
                    "local_db": str(loc),
                    "cli_path": "",
                    "pack_root": "",
                }
                # F109: body UNINDEXED in local_fts fails snapshot verification.
                bad_fts_insp = st.inspect_pack(pack_rec)
                self.assertEqual(bad_fts_insp["health"], "degraded", msg=bad_fts_insp)
                self.assertEqual(bad_fts_insp["localActive"], 0)

                # Fix FTS, then test F120 unsupported schema_version='99' and storage_mode='bogus'.
                lconn = sqlite3.connect(loc)
                lconn.executescript(
                    """
                    DROP TABLE local_fts;
                    CREATE VIRTUAL TABLE local_fts USING fts5(
                        title, summary, supersedes, tags, body, entry_id UNINDEXED,
                        tokenize = "unicode61 remove_diacritics 2"
                    );
                    INSERT INTO local_fts(rowid, title, summary, supersedes, tags, body, entry_id)
                    SELECT rowid, title, COALESCE(summary,''), COALESCE(supersedes,''), COALESCE(tags,''), body, id
                    FROM local_entries WHERE active = 1;
                    UPDATE local_meta SET value = '99' WHERE key = 'schema_version';
                    """
                )
                lconn.commit()
                lconn.close()
                bad_sv = st.inspect_pack(pack_rec)
                self.assertEqual(bad_sv["health"], "degraded", msg=bad_sv)
                self.assertEqual(bad_sv["localActive"], 0)

                lconn = sqlite3.connect(loc)
                lconn.execute("UPDATE local_meta SET value = '2' WHERE key = 'schema_version'")
                lconn.execute("UPDATE local_meta SET value = 'bogus' WHERE key = 'storage_mode'")
                lconn.commit()
                lconn.close()
                bad_sm = st.inspect_pack(pack_rec)
                self.assertEqual(bad_sm["health"], "degraded", msg=bad_sm)

                # Restore storage_mode='sqlite' -> healthy!
                lconn = sqlite3.connect(loc)
                lconn.execute("UPDATE local_meta SET value = 'sqlite' WHERE key = 'storage_mode'")
                lconn.commit()
                lconn.close()
                ok_insp = st.inspect_pack(pack_rec)
                self.assertEqual(ok_insp["health"], "healthy", msg=ok_insp)
                self.assertEqual(ok_insp["localActive"], 1)

                # F118: inspect_pack emits repoCommit and BarWidget.qml reconciles cached remoteCommit against repoCommit.
                repo_dir = td / "repo23"
                repo_dir.mkdir()
                b_sha = "b" * 40
                rec_118 = dict(pack_rec, repo_dir=str(repo_dir), upstream_repo="owner/repo")
                orig_git_head = st.git_head
                try:
                    st.git_head = lambda _rd: b_sha
                    insp_rc = st.inspect_pack(rec_118, check_upstream=False)
                    self.assertEqual(insp_rc["repoCommit"], b_sha[:10], msg=insp_rc)
                    self.assertEqual(insp_rc["updateState"], "rebuild-needed", msg=insp_rc)
                finally:
                    st.git_head = orig_git_head

                qml = BAR_QML.read_text(encoding="utf-8")
                self.assertIn("repoCommit", qml)
                self.assertIn("cachedRemoteCommit !== curRepo", qml)
        finally:
            _restore_env(saved)

    def test_round24_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs24.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg24.db")

                up = td / "r24_up.db"
                make_upstream(up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p24", "pack_name": "Pack 24"})
                pack_rec = {
                    "id": "p24",
                    "name": "Pack 24",
                    "upstream_db": str(up),
                    "local_db": str(td / "loc24" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                    "upstream_repo": "TechLuddite/repo-one",
                }
                insp = st.inspect_pack(pack_rec)
                self.assertEqual(insp["upstreamRepo"], "TechLuddite/repo-one", msg=insp)

                qml = BAR_QML.read_text(encoding="utf-8")
                self.assertIn("upstreamRepo: upRepo", qml)
                self.assertIn('String(cached.upstreamRepo || "") === upRepo', qml)
        finally:
            _restore_env(saved)

    def test_round25_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs25.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg25.db")

                # F124: long upstream_repo (>120 chars sharing same prefix) preserves full repository string.
                up = td / "r25_up.db"
                make_upstream(up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p25", "pack_name": "Pack 25"})
                prefix_120 = "org-with-very-long-name/" + ("r" * 96)
                repo_a = prefix_120 + "-repo-one"
                repo_b = prefix_120 + "-repo-two"
                rec_a = {
                    "id": "p25",
                    "name": "Pack 25",
                    "upstream_db": str(up),
                    "local_db": str(td / "loc25" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                    "upstream_repo": repo_a,
                }
                rec_b = dict(rec_a, upstream_repo=repo_b)
                self.assertEqual(st.inspect_pack(rec_a)["upstreamRepo"], repo_a)
                self.assertEqual(st.inspect_pack(rec_b)["upstreamRepo"], repo_b)
                self.assertNotEqual(st.inspect_pack(rec_a)["upstreamRepo"], st.inspect_pack(rec_b)["upstreamRepo"])

                # F127: BLOB skill_docs.body, malformed/deep files_json, and missing SKILL.md fail upstream validation.
                base_up = td / "r25_skills_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p25s", "pack_name": "Pack 25S"})
                sconn = sqlite3.connect(base_up)
                sconn.executescript(
                    """
                    CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
                    CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
                    CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
                    CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO skills VALUES ('sk', 'desc', '["SKILL.md"]');
                    INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'Title', 'Body');
                    INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', 'Heading', 1, 1, 'Body');
                    INSERT INTO skill_sections_fts VALUES ('Heading', 'sk', 'SKILL.md', 'Body', 'sk:SKILL.md#1');
                    """
                )
                sconn.commit()
                sconn.close()

                base_rec = {
                    "id": "p25s",
                    "name": "Pack 25S",
                    "upstream_db": str(base_up),
                    "local_db": str(td / "loc25s" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                }
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")

                for sql_stmt in (
                    "UPDATE skill_docs SET body = CAST('blob' AS BLOB) WHERE skill_name = 'sk'",
                    "UPDATE skills SET files_json = '[\"SKILL.md\", \"missing.md\"]' WHERE name = 'sk'",
                    "UPDATE skills SET files_json = '" + ("[" * 1200) + ("]" * 1200) + "' WHERE name = 'sk'",
                ):
                    bad_up = td / "bad_r25_up.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.execute(sql_stmt)
                    bc.commit()
                    bc.close()
                    bad_insp = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(bad_insp["health"], "degraded", msg=(sql_stmt[:60], bad_insp))
        finally:
            _restore_env(saved)

    def test_round26_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs26.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg26.db")
                base_up = td / "r26_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p26", "pack_name": "Pack 26"})
                digest = "092c79e8f80e559e404bcf660c48f3522b67aba9ff1484b0367e1a4ddef7431d"
                conn = sqlite3.connect(base_up)
                conn.executescript(
                    f"""
                    CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
                    CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
                    CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
                    CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    CREATE TABLE IF NOT EXISTS assets (name TEXT PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, mode INTEGER NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, content BLOB NOT NULL);
                    INSERT INTO skills VALUES ('sk', 'desc', '["SKILL.md", "other.md"]');
                    INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'Title', 'Body');
                    INSERT INTO skill_docs VALUES (2, 'sk', 'other.md', 'Other', 'Body 2');
                    INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', 'Heading', 1, 1, 'Body');
                    INSERT INTO skill_sections_fts VALUES ('Heading', 'sk', 'SKILL.md', 'Body', 'sk:SKILL.md#1');
                    INSERT INTO assets VALUES ('a.sh', 'sk', 'a.sh', 493, '{digest}', 4, X'6563686f');
                    """
                )
                conn.commit()
                conn.close()

                base_rec = {
                    "id": "p26",
                    "name": "Pack 26",
                    "upstream_db": str(base_up),
                    "local_db": str(td / "loc26" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                }
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")

                for idx, sql_stmt in enumerate((
                    "UPDATE skills SET files_json = '[]' WHERE name = 'sk'",
                    "UPDATE skills SET files_json = '[\"other.md\"]' WHERE name = 'sk'",
                    "UPDATE assets SET size = 99 WHERE name = 'a.sh'",
                    "UPDATE assets SET sha256 = 'deadbeef' WHERE name = 'a.sh'",
                    "UPDATE assets SET mode = 999 WHERE name = 'a.sh'",
                    "UPDATE assets SET content = 'not-blob' WHERE name = 'a.sh'",
                )):
                    bad_up = td / f"bad_r26_{idx}.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.execute(sql_stmt)
                    bc.commit()
                    bc.close()
                    res = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(res["health"], "degraded", msg=(sql_stmt, res))
        finally:
            _restore_env(saved)

    def test_round27_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs27.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg27.db")

                base_up = td / "r27_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p27", "pack_name": "Pack 27"})
                conn = sqlite3.connect(base_up)
                conn.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO categories VALUES ('cat1', 'Cat 1');
                    INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, audit_status) VALUES (1, 'p1', 'T1', 'cat1', 'sym', 'cau', 'fix', 'ver', 'ok');
                    INSERT INTO problem_tags VALUES (1, 'cat1');
                    INSERT INTO problem_sources VALUES (1, 'https://example.com');
                    INSERT INTO problems_fts VALUES ('sym', 'T1', 'cau', 'fix', 'cat1', 1);
                    CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
                    CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
                    CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
                    CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO skills VALUES ('sk', 'desc', '["SKILL.md"]');
                    INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'Title', 'Body');
                    INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', 'Heading', 1, 1, 'Body');
                    INSERT INTO skill_sections_fts VALUES ('Heading', 'sk', 'SKILL.md', 'Body', 'sk:SKILL.md#1');
                    """
                )
                conn.commit()
                conn.close()

                # F132: Invalid UTF-8 in archived local_entries.body fails health check.
                loc_dir = td / "loc27"
                loc_dir.mkdir(mode=0o700)
                loc_db = loc_dir / "local.db"
                lc = sqlite3.connect(loc_db)
                lc.executescript(
                    """
                    PRAGMA journal_mode = WAL;
                    CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, summary TEXT, body TEXT NOT NULL, tags TEXT, supersedes TEXT, source_slug TEXT NOT NULL DEFAULT '', relation TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active INTEGER NOT NULL);
                    CREATE VIRTUAL TABLE local_fts USING fts5(title, summary, supersedes, tags, body, entry_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    CREATE TABLE local_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    INSERT INTO local_meta VALUES ('schema_version', '2'), ('fts_rowid_synced', '1'), ('storage_mode', 'sqlite');
                    INSERT INTO local_entries VALUES ('e-arch', 'override', 'Arch', '', 'CleanBody', 'override', '', '', '', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 0);
                    """
                )
                lc.commit()
                lc.close()
                rec_loc = {"id": "p27", "name": "Pack 27", "upstream_db": str(base_up), "local_db": str(loc_db), "cli_path": "", "pack_root": ""}
                self.assertEqual(st.inspect_pack(rec_loc)["health"], "healthy")

                lc = sqlite3.connect(loc_db)
                lc.execute("UPDATE local_entries SET body = CAST(X'80' AS TEXT) WHERE id = 'e-arch'")
                lc.commit()
                lc.close()
                self.assertEqual(st.inspect_pack(rec_loc)["health"], "degraded")

                # F133: problems.verify BLOB and invalid/out-of-range skill_sections.level fail validation.
                base_rec = {"id": "p27", "name": "Pack 27", "upstream_db": str(base_up), "local_db": str(td / "loc27_clean" / "local.db"), "cli_path": "", "pack_root": ""}
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")
                for idx, sql_stmt in enumerate((
                    "UPDATE problems SET verify = X'80'",
                    "DROP TABLE problem_sources; CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT); INSERT INTO problem_sources VALUES (1, NULL)",
                    "UPDATE skill_sections SET level = 'invalid'",
                    "UPDATE skill_sections SET level = 99",
                )):
                    bad_up = td / f"bad_r27_{idx}.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.executescript(sql_stmt)
                    bc.commit()
                    bc.close()
                    res = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(res["health"], "degraded", msg=(sql_stmt, res))
        finally:
            _restore_env(saved)

    def test_round28_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs28.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg28.db")

                base_up = td / "r28_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p28", "pack_name": "Pack 28"})
                conn = sqlite3.connect(base_up)
                conn.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO categories VALUES ('cat1', 'Cat 1');
                    INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, audit_status) VALUES (1, 'p1', 'T1', 'cat1', 'sym', 'cau', 'fix', 'ver', 'ok');
                    INSERT INTO problem_tags VALUES (1, 'cat1');
                    INSERT INTO problem_sources VALUES (1, 'https://example.com');
                    INSERT INTO problems_fts VALUES ('sym', 'T1', 'cau', 'fix', 'cat1', 1);
                    """
                )
                conn.commit()
                conn.close()

                base_rec = {
                    "id": "p28",
                    "name": "Pack 28",
                    "upstream_db": str(base_up),
                    "local_db": str(td / "loc28" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                }
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")

                # F133 + F134: NULL categories.label, bad meta values, and invalid UTF-8 meta fail validation.
                for idx, sql_stmt in enumerate((
                    "DROP TABLE categories; CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT); INSERT INTO categories VALUES ('cat1', NULL)",
                    "INSERT OR REPLACE INTO meta VALUES ('git_commit', 'not-a-sha')",
                    "INSERT OR REPLACE INTO meta VALUES ('aliases_json', '[]')",
                    "INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[\"../bad\"]')",
                    "INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'bad repo')",
                    "INSERT OR REPLACE INTO meta VALUES ('discover_probes_json', '{}')",
                    "INSERT OR REPLACE INTO meta VALUES ('asset_companions_json', '{\"a\":\"not-list\"}')",
                    "INSERT OR REPLACE INTO meta VALUES ('pack_name', CAST(X'80' AS TEXT))",
                )):
                    bad_up = td / f"bad_r28_{idx}.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.executescript(sql_stmt)
                    bc.commit()
                    bc.close()
                    res = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(res["health"], "degraded", msg=(sql_stmt, res))

                # F134: valid uppercase git_commit normalizes cleanly without false rebuild-needed against lowercase git HEAD.
                repo_dir = td / "repo28"
                repo_dir.mkdir()
                upper_up = td / "r28_upper.db"
                upper_up.write_bytes(base_up.read_bytes())
                uc = sqlite3.connect(upper_up)
                uc.execute("INSERT OR REPLACE INTO meta VALUES ('git_commit', ?)", ("  " + ("A" * 40) + "  ",))
                uc.commit()
                uc.close()
                orig_git_head = st.git_head
                try:
                    st.git_head = lambda _rd: "a" * 40
                    insp = st.inspect_pack(
                        dict(base_rec, upstream_db=str(upper_up), repo_dir=str(repo_dir)),
                        check_upstream=False,
                    )
                    self.assertEqual(insp["health"], "healthy", msg=insp)
                    self.assertEqual(insp["builtCommit"], "a" * 10)
                    self.assertEqual(insp["localUpdateState"], "unchecked")
                finally:
                    st.git_head = orig_git_head
        finally:
            _restore_env(saved)


    def test_round29_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs29.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg29.db")

                base_up = td / "r29_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p29", "pack_name": "Pack 29"})
                conn = sqlite3.connect(base_up)
                conn.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO categories VALUES ('cat1', 'Cat 1');
                    INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, audit_status) VALUES (1, 'p1', 'T1', 'cat1', 'sym', 'cau', 'fix', 'ver', 'ok');
                    INSERT INTO problem_tags VALUES (1, 'cat1');
                    INSERT INTO problem_sources VALUES (1, 'https://example.com');
                    INSERT INTO problems_fts VALUES ('sym', 'T1', 'cau', 'fix', 'cat1', 1);
                    CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
                    CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
                    CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
                    CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO skills VALUES ('sk', 'desc', '["SKILL.md"]');
                    INSERT INTO skill_docs VALUES (1, 'sk', 'SKILL.md', 'Title', 'Body');
                    INSERT INTO skill_sections VALUES (1, 'sk:SKILL.md#1', 'sk', 'SKILL.md', 'Heading', 1, 1, 'Body');
                    INSERT INTO skill_sections_fts VALUES ('Heading', 'sk', 'SKILL.md', 'Body', 'sk:SKILL.md#1');
                    """
                )
                conn.commit()
                conn.close()

                base_rec = {
                    "id": "p29",
                    "name": "Pack 29",
                    "upstream_db": str(base_up),
                    "local_db": str(td / "loc29" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                }
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")

                for idx, sql_stmt in enumerate((
                    "UPDATE skills SET description = NULL WHERE name = 'sk'",
                    "UPDATE problem_sources SET url = '' WHERE problem_id = 1",
                    "UPDATE problem_sources SET url = '   ' WHERE problem_id = 1",
                )):
                    bad_up = td / f"bad_r29_{idx}.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.execute(sql_stmt)
                    bc.commit()
                    bc.close()
                    res = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(res["health"], "degraded", msg=(sql_stmt, res))
        finally:
            _restore_env(saved)

    def test_round30_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs30.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg30.db")

                base_up = td / "r30_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "p30", "pack_name": "Pack 30"})
                conn = sqlite3.connect(base_up)
                conn.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO categories VALUES ('cat1', 'Cat 1');
                    INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, audit_status) VALUES (1, 'p1', 'T1', 'cat1', 'sym', 'cau', 'fix', 'ver', 'ok');
                    INSERT INTO problem_tags VALUES (1, 'cat1');
                    INSERT INTO problem_sources VALUES (1, 'https://example.com');
                    INSERT INTO problems_fts VALUES ('sym', 'T1', 'cau', 'fix', 'cat1', 1);
                    """
                )
                conn.commit()
                conn.close()

                base_rec = {
                    "id": "p30",
                    "name": "Pack 30",
                    "upstream_db": str(base_up),
                    "local_db": str(td / "loc30" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                }
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")

                # F130 parity: tab, newline, and NBSP problem_sources.url degrade health cleanly.
                for idx, bad_src in enumerate(("\t", "\n", "\r\n\t", "\u00a0")):
                    bad_up = td / f"bad_r30_{idx}.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.execute("UPDATE problem_sources SET url = ? WHERE problem_id = 1", (bad_src,))
                    bc.commit()
                    bc.close()
                    res = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(res["health"], "degraded", msg=(bad_src, res))
        finally:
            _restore_env(saved)

    def test_round31_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs31.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg31.db")

                up = td / "r31_up.db"
                make_upstream(
                    up,
                    commit="a" * 40,
                    corpus_count=1,
                    extra_meta={
                        "pack_id": "p31",
                        "pack_name": "Pack 31",
                        "expected_routers_json": "[]",
                    },
                )
                rec = {
                    "id": "p31",
                    "name": "Pack 31",
                    "upstream_db": str(up),
                    "local_db": str(td / "loc31" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                    "expected_routers": "",
                }
                insp = st.inspect_pack(rec)
                self.assertEqual(insp["routersExpected"], 0, msg=insp)
                self.assertEqual(insp["health"], "healthy", msg=insp)
        finally:
            _restore_env(saved)

    def test_round32_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                reg = td / "reg.db"
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs32.db")
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("OPINIONATED_LOCAL_DIR", None)

                # F145: Deeply nested JSON in .skillpack-manifest.json and build_config.pack_path must not crash collect_status().
                deep_json = ("[" * 2500) + ("]" * 2500)
                root_a = td / "rootA"
                cli_a = root_a / "skA" / "scripts" / "cliA"
                cli_a.parent.mkdir(parents=True)
                cli_a.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_a.chmod(0o755)
                (root_a / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_a / "install.sh").chmod(0o755)
                (root_a / ".skillpack-manifest.json").write_text(deep_json, encoding="utf-8")
                up_a = td / "upA.db"
                make_upstream(up_a, commit="a" * 40, corpus_count=1, extra_meta={"pack_id": "pa", "pack_name": "Pack A"})

                root_a2 = td / "rootA2"
                root_a2.mkdir(parents=True)
                deep_cfg = td / "deep_pack.json"
                deep_cfg.write_text(deep_json, encoding="utf-8")
                (root_a2 / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "build_config": {"pack_path": str(deep_cfg)}}),
                    encoding="utf-8",
                )
                up_a2 = td / "upA2.db"
                make_upstream(up_a2, commit="b" * 40, corpus_count=1, extra_meta={"pack_id": "pa2", "pack_name": "Pack A2"})

                up_b = td / "upB.db"
                make_upstream(
                    up_b,
                    commit="c" * 40,
                    corpus_count=1,
                    extra_meta={"pack_id": "pb", "pack_name": "Pack B", "expected_routers_json": "[\"missing-router\"]"},
                )

                conn = sqlite3.connect(str(reg))
                conn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO packs VALUES ('pa', 'Pack A', '', ?, ?, ?, '', '', '', '', '2026-12-16T00:00:00Z')",
                    (str(up_a), str(td / "locA" / "local.db"), str(cli_a)),
                )
                conn.execute(
                    "INSERT INTO packs VALUES ('pa2', 'Pack A2', '', ?, ?, '', ?, '', '', '', '2026-12-16T00:00:00Z')",
                    (str(up_a2), str(td / "locA2" / "local.db"), str(root_a2)),
                )
                conn.execute(
                    "INSERT INTO packs VALUES ('pb', 'Pack B', '', ?, ?, '', '', '', '', 'missing-router', '2026-12-16T00:00:00Z')",
                    (str(up_b), str(td / "locB" / "local.db")),
                )
                conn.commit()
                conn.close()

                res = st.collect_all()
                by_id = {p["id"]: p for p in res["packs"]}
                self.assertEqual(by_id["pa"]["health"], "degraded", msg=by_id["pa"])
                self.assertEqual(by_id["pa2"]["health"], "degraded", msg=by_id["pa2"])
                self.assertEqual(by_id["pb"]["routersExpected"], 1, msg=by_id["pb"])
                self.assertEqual(by_id["pb"]["health"], "incomplete-install", msg=by_id["pb"])

                # F146: Same-path upstream update clearing expected_routers_json to [] and packs.expected_routers to '' recovers pb to healthy.
                c_up = sqlite3.connect(str(up_b))
                c_up.execute("INSERT OR REPLACE INTO meta VALUES ('expected_routers_json', '[]')")
                c_up.commit()
                c_up.close()
                c_reg = sqlite3.connect(str(reg))
                c_reg.execute("UPDATE packs SET expected_routers = '' WHERE id = 'pb'")
                c_reg.commit()
                c_reg.close()

                res_after = st.collect_all()
                pb_after = next(p for p in res_after["packs"] if p["id"] == "pb")
                self.assertEqual(pb_after["routersExpected"], 0, msg=pb_after)
                self.assertEqual(pb_after["health"], "healthy", msg=pb_after)
        finally:
            _restore_env(saved)

    def test_round33_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                reg = td / "reg33.db"
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("OPINIONATED_LOCAL_DIR", None)

                real_dir = td / "real"
                alias_dir = td / "alias"
                real_dir.mkdir()
                os.symlink(real_dir, alias_dir)

                custom_up = real_dir / "absent_up" / "custom.db"
                custom_loc = real_dir / "absent_loc" / "my_local.db"
                conn = sqlite3.connect(str(reg))
                conn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO packs VALUES ('p33', 'Pack 33', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')",
                    (str(custom_up), str(custom_loc)),
                )
                conn.commit()
                conn.close()

                # F148: Registered custom upstream_db / local_db (even when absent or accessed via symlinked ancestor / sidecar) must be rejected for prefs writes.
                for bad_prefs in (
                    custom_up,
                    Path(str(custom_up) + "-wal"),
                    alias_dir / "absent_up" / "custom.db",
                    custom_loc,
                    real_dir / "absent_loc" / "local.lock",
                ):
                    os.environ["OPINIONATED_PREFS_DB"] = str(bad_prefs)
                    with self.assertRaises(ValueError):
                        st.write_auto_check_minutes(30)
                    self.assertFalse(custom_up.exists())
                    self.assertFalse(custom_loc.exists())

                # Distinct prefs DB succeeds normally.
                good_prefs = td / "prefs_ok.db"
                os.environ["OPINIONATED_PREFS_DB"] = str(good_prefs)
                self.assertEqual(st.write_auto_check_minutes(30), 30)
                self.assertEqual(st.read_auto_check_minutes(), 30)
        finally:
            _restore_env(saved)

    def test_round34_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
            *st._GIT_OVERRIDE_ENV_KEYS,
        ])
        try:
            import fcntl
            import subprocess
            import threading

            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                reg = td / "reg34.db"
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("OPINIONATED_LOCAL_DIR", None)

                # F148 / F155: write_auto_check_minutes holds registry.db.lock and re-validates after lock acquisition.
                conn = sqlite3.connect(str(reg))
                conn.execute(
                    "CREATE TABLE packs (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '', "
                    "pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '', "
                    "upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
                )
                conn.commit()
                conn.close()

                custom_up = td / "raced_custom.db"
                os.environ["OPINIONATED_PREFS_DB"] = str(custom_up)
                lock_path = Path(str(reg) + ".lock")
                lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
                worker_done = threading.Event()
                worker_blocked = threading.Event()
                worker_exc = []
                real_flock = st.fcntl.flock

                def _spy_flock(fd_arg, op):
                    try:
                        return real_flock(fd_arg, op)
                    except BlockingIOError:
                        worker_blocked.set()
                        raise

                try:
                    real_flock(lock_fd, fcntl.LOCK_EX)

                    def _writer():
                        try:
                            st.write_auto_check_minutes(30)
                        except Exception as exc:  # noqa: BLE001
                            worker_exc.append(exc)
                        finally:
                            worker_done.set()

                    with mock.patch.object(st.fcntl, "flock", side_effect=_spy_flock):
                        t = threading.Thread(target=_writer)
                        t.start()
                        # Wait deterministically until the worker observes BlockingIOError on registry.db.lock.
                        self.assertTrue(worker_blocked.wait(5.0))
                        self.assertFalse(worker_done.is_set())

                        # Concurrent registration registers custom_up before releasing the lock.
                        c_reg = sqlite3.connect(str(reg))
                        c_reg.execute(
                            "INSERT INTO packs VALUES ('p34r', 'Pack 34 R', '', ?, ?, '', '', '', '', '', '2026-12-16T00:00:00Z')",
                            (str(custom_up), str(td / "loc34r" / "local.db")),
                        )
                        c_reg.commit()
                        c_reg.close()
                finally:
                    real_flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                t.join(timeout=5)
                self.assertTrue(worker_done.is_set())
                self.assertTrue(worker_exc and isinstance(worker_exc[0], ValueError), worker_exc)
                self.assertFalse(custom_up.exists())

                # F150 / F153: git_head strips GIT_* overrides, and setup git commands run with sanitized env.
                clean_git_env = _clean_test_git_env()
                repo_a = td / "repoA"
                repo_b = td / "repoB"
                for rdir, msg in ((repo_a, "commitA"), (repo_b, "commitB")):
                    rdir.mkdir()
                    subprocess.run(["git", "-C", str(rdir), "init"], check=True, capture_output=True, env=clean_git_env)
                    subprocess.run(["git", "-C", str(rdir), "config", "user.email", "t@example.invalid"], check=True, capture_output=True, env=clean_git_env)
                    subprocess.run(["git", "-C", str(rdir), "config", "user.name", "Test"], check=True, capture_output=True, env=clean_git_env)
                    (rdir / "f.txt").write_text(msg, encoding="utf-8")
                    subprocess.run(["git", "-C", str(rdir), "add", "f.txt"], check=True, capture_output=True, env=clean_git_env)
                    subprocess.run(["git", "-C", str(rdir), "commit", "-m", msg], check=True, capture_output=True, env=clean_git_env)
                head_a = subprocess.run(["git", "-C", str(repo_a), "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=clean_git_env).stdout.strip()
                os.environ["GIT_DIR"] = str(repo_b / ".git")
                os.environ["GIT_WORK_TREE"] = str(repo_b)
                self.assertEqual(st.git_head(repo_a), head_a)
                os.environ.pop("GIT_DIR", None)
                os.environ.pop("GIT_WORK_TREE", None)

                # F151 / F156: Conflicting upstream_repo across build_config.pack_path and inline build_config.pack fails manifest validation.
                root_c = td / "rootC"
                cli_c = root_c / "sk34" / "scripts" / "cli34"
                cli_c.parent.mkdir(parents=True)
                cli_c.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_c.chmod(0o755)
                (root_c / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_c / "install.sh").chmod(0o755)
                cfg_file = td / "pack34.json"
                cfg_file.write_text(
                    json.dumps({"pack_id": "p34c", "skill_name": "sk34", "cli_name": "cli34", "upstream_repo": "acme/one"}),
                    encoding="utf-8",
                )
                up_c = root_c / "sk34" / "data" / "upstream.db"
                up_c.parent.mkdir(parents=True, exist_ok=True)
                make_upstream(
                    up_c,
                    commit="a" * 40,
                    corpus_count=1,
                    full_schema=True,
                    extra_meta={
                        "pack_id": "p34c",
                        "pack_name": "Pack 34 C",
                        "skill_name": "sk34",
                        "cli_name": "cli34",
                        "upstream_repo": "acme/one",
                        "expected_routers_json": "[]",
                    },
                )
                cli_bin_dir = home / ".local" / "bin"
                cli_bin_dir.mkdir(parents=True, exist_ok=True)
                (cli_bin_dir / "cli34").symlink_to(cli_c)
                pack_entry = {
                    "id": "p34c",
                    "name": "Pack 34 C",
                    "upstream_db": str(up_c),
                    "local_db": str(td / "locC" / "local.db"),
                    "cli_path": str(cli_c),
                    "pack_root": str(root_c),
                    "upstream_repo": "acme/one",
                    "expected_routers": [],
                }
                (root_c / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "build_config": {
                            "pack_path": str(cfg_file),
                            "pack": {"pack_id": "p34c", "skill_name": "sk34", "cli_name": "cli34", "upstream_repo": "acme/one"},
                        },
                    }),
                    encoding="utf-8",
                )
                base_insp = st.inspect_pack(pack_entry)
                self.assertEqual(base_insp["health"], "healthy", msg=base_insp)
                self.assertTrue(base_insp["launchable"], msg=base_insp)

                (root_c / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "build_config": {
                            "pack_path": str(cfg_file),
                            "pack": {"pack_id": "p34c", "skill_name": "sk34", "cli_name": "cli34", "upstream_repo": "acme/two"},
                        },
                    }),
                    encoding="utf-8",
                )
                insp = st.inspect_pack(pack_entry)
                self.assertEqual(insp["health"], "degraded", msg=insp)
                self.assertFalse(insp["launchable"], msg=insp)
                self.assertIn("conflicting", insp["updateError"].lower(), msg=insp)
        finally:
            _restore_env(saved)

    def test_round35_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            import fcntl
            import threading

            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)

                # F154: Under umask 0002, absent registry and prefs parent dirs are created 0700 (Qt-compatible).
                reg_parent = td / "fresh-reg-dir"
                prefs_parent = td / "fresh-prefs-dir"
                reg_path = reg_parent / "registry.db"
                prefs_path = prefs_parent / "plugin-prefs.db"
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg_path)
                os.environ["OPINIONATED_PREFS_DB"] = str(prefs_path)
                old_umask = os.umask(0o002)
                try:
                    self.assertEqual(st.write_auto_check_minutes(360), 360)
                finally:
                    os.umask(old_umask)
                self.assertEqual(os.stat(reg_parent).st_mode & 0o777, 0o700)
                self.assertEqual(os.stat(prefs_parent).st_mode & 0o777, 0o700)
                self.assertEqual(st.read_auto_check_minutes(), 360)

                # F148: Replacing registry.db.lock while a writer waits on flock forces retry onto the replacement inode.
                lock_path = Path(str(reg_path) + ".lock")
                old_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
                real_flock = st.fcntl.flock
                worker_blocked = threading.Event()
                worker_done = threading.Event()
                acquired_dev_inos = []
                worker_exc = []

                def _spy_flock(fd_arg, op):
                    try:
                        res = real_flock(fd_arg, op)
                        if (op & fcntl.LOCK_UN) == 0:
                            st_f = os.fstat(fd_arg)
                            acquired_dev_inos.append((st_f.st_dev, st_f.st_ino))
                        return res
                    except BlockingIOError:
                        worker_blocked.set()
                        raise

                def _writer():
                    try:
                        st.write_auto_check_minutes(30)
                    except Exception as exc:  # noqa: BLE001
                        worker_exc.append(exc)
                    finally:
                        worker_done.set()

                real_flock(old_fd, fcntl.LOCK_EX)
                with mock.patch.object(st.fcntl, "flock", side_effect=_spy_flock):
                    try:
                        t = threading.Thread(target=_writer)
                        t.start()
                        self.assertTrue(worker_blocked.wait(5.0))
                        self.assertFalse(worker_done.is_set())

                        os.unlink(lock_path)
                        rep_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC, 0o600)
                        rep_st = os.fstat(rep_fd)
                        new_dev_ino = (rep_st.st_dev, rep_st.st_ino)
                        os.close(rep_fd)
                    finally:
                        real_flock(old_fd, fcntl.LOCK_UN)
                        os.close(old_fd)
                    t.join(timeout=5)
                self.assertTrue(worker_done.is_set())
                self.assertFalse(worker_exc, worker_exc)
                self.assertEqual(st.read_auto_check_minutes(), 30)
                self.assertIn(new_dev_ino, acquired_dev_inos)
                self.assertEqual(acquired_dev_inos[-1], new_dev_ino)
        finally:
            _restore_env(saved)

    def test_round36_convergence_parity(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
            *st._GIT_OVERRIDE_ENV_KEYS,
        ])
        try:
            import subprocess

            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "data")
                os.environ["XDG_STATE_HOME"] = str(td / "state")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "reg36.db")

                # F153: Setup git commands and st.git_head() do not touch external GIT_CONFIG sentinel file.
                sentinel_cfg = td / "sentinel.gitconfig"
                sentinel_bytes = b"[core]\n\tbare = false\n# sentinel-unchanged\n"
                sentinel_cfg.write_bytes(sentinel_bytes)
                os.environ["GIT_CONFIG"] = str(sentinel_cfg)
                os.environ["GIT_CONFIG_GLOBAL"] = str(sentinel_cfg)
                os.environ["GIT_OBJECT_DIRECTORY"] = str(td / "missing-objects")

                clean_git_env = _clean_test_git_env()
                repo_a = td / "repo36"
                repo_a.mkdir()
                for argv in (
                    ["git", "-C", str(repo_a), "init"],
                    ["git", "-C", str(repo_a), "config", "user.email", "t@example.invalid"],
                    ["git", "-C", str(repo_a), "config", "user.name", "Test"],
                ):
                    subprocess.run(argv, check=True, capture_output=True, env=clean_git_env)
                (repo_a / "f.txt").write_text("seed\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo_a), "add", "f.txt"], check=True, capture_output=True, env=clean_git_env)
                subprocess.run(["git", "-C", str(repo_a), "commit", "-m", "init"], check=True, capture_output=True, env=clean_git_env)
                head_a = subprocess.run(
                    ["git", "-C", str(repo_a), "rev-parse", "HEAD"],
                    check=True, capture_output=True, text=True, env=clean_git_env,
                ).stdout.strip()
                self.assertEqual(sentinel_cfg.read_bytes(), sentinel_bytes)
                self.assertEqual(st.git_head(repo_a), head_a)
                self.assertEqual(sentinel_cfg.read_bytes(), sentinel_bytes)

                # F157: Registered upstream_repo disagreeing with verified pack identity degrades without calling fetch_remote_head.
                root_p = td / "root36"
                cli_p = root_p / "sk36" / "scripts" / "cli36"
                cli_p.parent.mkdir(parents=True)
                cli_p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_p.chmod(0o755)
                (root_p / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_p / "install.sh").chmod(0o755)
                (root_p / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "build_config": {
                            "pack_dir": str(repo_a),
                            "pack": {"pack_id": "p36", "skill_name": "sk36", "cli_name": "cli36", "upstream_repo": "acme/owner"}
                        },
                    }),
                    encoding="utf-8",
                )
                up_p = root_p / "sk36" / "data" / "upstream.db"
                up_p.parent.mkdir(parents=True, exist_ok=True)
                make_upstream(
                    up_p,
                    commit=head_a,
                    corpus_count=1,
                    extra_meta={
                        "pack_id": "p36",
                        "pack_name": "Pack 36",
                        "skill_name": "sk36",
                        "cli_name": "cli36",
                        "upstream_repo": "acme/owner",
                        "expected_routers_json": "[]",
                    },
                    full_schema=True,
                )
                bin_dir = home / ".local" / "bin"
                bin_dir.mkdir(parents=True, exist_ok=True)
                (bin_dir / "cli36").symlink_to(cli_p)
                base_pack = {
                    "id": "p36",
                    "name": "Pack 36",
                    "upstream_db": str(up_p),
                    "local_db": str(td / "loc36" / "local.db"),
                    "cli_path": str(cli_p),
                    "pack_root": str(root_p),
                    "repo_dir": str(repo_a),
                    "upstream_repo": "acme/owner",
                    "expected_routers": [],
                }
                with mock.patch.object(st, "fetch_remote_head", return_value=(head_a, "")) as mock_fetch:
                    good_insp = st.inspect_pack(base_pack, check_upstream=True)
                    self.assertEqual(good_insp["health"], "healthy", msg=good_insp)
                    self.assertTrue(good_insp["launchable"], msg=good_insp)
                    mock_fetch.assert_called_once_with("acme/owner")

                with mock.patch.object(st, "fetch_remote_head", side_effect=AssertionError("must not query remote")) as mock_fetch:
                    bad_insp = st.inspect_pack({**base_pack, "upstream_repo": "acme/other"}, check_upstream=True)
                    self.assertEqual(bad_insp["health"], "degraded", msg=bad_insp)
                    self.assertFalse(bad_insp["launchable"], msg=bad_insp)
                    self.assertIn("upstream_repo", bad_insp["updateError"], msg=bad_insp)
                    mock_fetch.assert_not_called()

                # F158: Non-sticky 0775 ancestor blocks registry and prefs directory creation/acceptance.
                grp_dir = td / "group-writable-anc"
                grp_dir.mkdir(mode=0o755)
                os.chmod(grp_dir, 0o775)
                priv_reg_dir = grp_dir / "regpriv"
                priv_reg_dir.mkdir(mode=0o700)
                os.chmod(priv_reg_dir, 0o700)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(priv_reg_dir / "registry.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "good-prefs" / "prefs.db")
                with self.assertRaises(OSError):
                    st.write_auto_check_minutes(30)

                good_reg_dir = td / "good-reg"
                good_reg_dir.mkdir(mode=0o700)
                os.chmod(good_reg_dir, 0o700)
                priv_prefs_dir = grp_dir / "prefspriv"
                priv_prefs_dir.mkdir(mode=0o700)
                os.chmod(priv_prefs_dir, 0o700)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(good_reg_dir / "registry.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(priv_prefs_dir / "prefs.db")
                with self.assertRaises(OSError):
                    st.write_auto_check_minutes(30)
        finally:
            _restore_env(saved)

    def test_round37_final_convergence(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)

                # 1. F158: read_auto_check_minutes refuses an existing prefs.db under a non-sticky 0775 ancestor.
                good_reg_dir = td / "good_reg"
                good_reg_dir.mkdir(mode=0o700)
                os.chmod(good_reg_dir, 0o700)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(good_reg_dir / "registry.db")

                grp_dir = td / "grp_anc"
                grp_dir.mkdir(mode=0o755)
                os.chmod(grp_dir, 0o775)
                priv_prefs_dir = grp_dir / "prefs_priv"
                priv_prefs_dir.mkdir(mode=0o700)
                os.chmod(priv_prefs_dir, 0o700)
                unsafe_prefs = priv_prefs_dir / "prefs.db"
                pc = sqlite3.connect(unsafe_prefs)
                pc.execute("CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                pc.execute("INSERT INTO prefs VALUES ('auto_check_minutes', '30')")
                pc.commit()
                pc.close()
                os.environ["OPINIONATED_PREFS_DB"] = str(unsafe_prefs)
                self.assertEqual(st.read_auto_check_minutes(), 0)

                safe_prefs_dir = td / "safe_prefs"
                safe_prefs_dir.mkdir(mode=0o700)
                os.chmod(safe_prefs_dir, 0o700)
                os.environ["OPINIONATED_PREFS_DB"] = str(safe_prefs_dir / "prefs.db")
                st.write_auto_check_minutes(30)
                self.assertEqual(st.read_auto_check_minutes(), 30)

                # 2. F160: Full schema parity for problem_sources URLs, orphan problem_sources, audit_status, and citations.
                base_up = td / "r37_up.db"
                make_upstream(base_up, commit="a" * 40, corpus_count=2, extra_meta={"pack_id": "p37", "pack_name": "Pack 37"})
                uc = sqlite3.connect(base_up)
                uc.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO categories VALUES ('cat1', 'Cat 1');
                    INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, audit_status) VALUES
                        (1, 'p1', 'T1', 'cat1', 'sym1', 'cau1', 'fix1', 'ver1', 'ok'),
                        (2, 'p2', 'T2', 'cat1', 'sym2', 'cau2', 'fix2', 'ver2', 'unaudited');
                    INSERT INTO problem_tags VALUES (1, 'cat1'), (2, 'cat1');
                    INSERT INTO problem_sources VALUES (1, 'https://a.invalid/repo?next=https://example.com/docs&contact=alice@example.com');
                    INSERT INTO problems_fts VALUES ('sym1', 'T1', 'cau1', 'fix1', 'cat1', 1);
                    INSERT INTO problems_fts VALUES ('sym2', 'T2', 'cau2', 'fix2', 'cat1', 2);
                    """
                )
                uc.commit()
                uc.close()
                base_rec = {
                    "id": "p37",
                    "name": "Pack 37",
                    "upstream_db": str(base_up),
                    "local_db": str(td / "loc37" / "local.db"),
                    "cli_path": "",
                    "pack_root": "",
                }
                self.assertEqual(st.inspect_pack(base_rec)["health"], "healthy")

                for idx, (sql_stmt, expected_substr) in enumerate((
                    ("UPDATE problem_sources SET url = 'https://a.invalid/repo?next=https://user:1234%2Fpart&k=SECRET@mirror.invalid/repo'", "invalid url"),
                    ("UPDATE problem_sources SET url = 'https://b.invalid&token=secret42/repo'", "invalid url"),
                    ("UPDATE problem_sources SET url = 'https://user:pass@example.invalid/repo'", "invalid url"),
                    ("INSERT INTO problem_sources VALUES (999, 'https://example.com/orphan')", "orphan problem_id"),
                    ("UPDATE problems SET audit_status = NULL WHERE id = 2", "audit_status"),
                    ("UPDATE problems SET audit_status = 'bogus' WHERE id = 2", "audit_status"),
                    ("DELETE FROM problem_sources WHERE problem_id = 1", "citation"),
                )):
                    bad_up = td / f"bad_r37_{idx}.db"
                    bad_up.write_bytes(base_up.read_bytes())
                    bc = sqlite3.connect(bad_up)
                    bc.execute(sql_stmt)
                    bc.commit()
                    bc.close()
                    res = st.inspect_pack(dict(base_rec, upstream_db=str(bad_up)))
                    self.assertEqual(res["health"], "degraded", msg=(sql_stmt, res))
                    self.assertFalse(res["upstreamOk"], msg=(sql_stmt, res))
                    self.assertIn(expected_substr, res["updateError"], msg=(sql_stmt, res))

                # 3. F161: inspect_pack verifies registered repo_dir against pack_dir checkout before reading HEAD.
                repo_a = td / "repo_a"
                repo_b = td / "repo_b"
                for rdir, fname in ((repo_a, "a.txt"), (repo_b, "b.txt")):
                    rdir.mkdir()
                    subprocess.run(["git", "-C", str(rdir), "init", "-q"], env=_clean_test_git_env(), check=True)
                    subprocess.run(["git", "-C", str(rdir), "config", "user.email", "t@example.com"], env=_clean_test_git_env(), check=True)
                    subprocess.run(["git", "-C", str(rdir), "config", "user.name", "Test"], env=_clean_test_git_env(), check=True)
                    (rdir / fname).write_text("v1\n", encoding="utf-8")
                    subprocess.run(["git", "-C", str(rdir), "add", fname], env=_clean_test_git_env(), check=True)
                    subprocess.run(["git", "-C", str(rdir), "commit", "-q", "-m", "init"], env=_clean_test_git_env(), check=True)
                head_a = subprocess.run(["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, env=_clean_test_git_env(), check=True).stdout.strip()
                head_b = subprocess.run(["git", "-C", str(repo_b), "rev-parse", "HEAD"], capture_output=True, text=True, env=_clean_test_git_env(), check=True).stdout.strip()

                pack_root = td / "pack37_root"
                sk_dir = pack_root / "sk37"
                (sk_dir / "data").mkdir(parents=True)
                (sk_dir / "scripts").mkdir(parents=True)
                (pack_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pack_root / "install.sh").chmod(0o755)
                (sk_dir / "SKILL.md").write_text("---\nname: sk37\ndescription: d\n---\n", encoding="utf-8")
                cli_p = sk_dir / "scripts" / "cli37"
                cli_p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_p.chmod(0o755)
                up_37 = sk_dir / "data" / "upstream.db"
                up_37.write_bytes(base_up.read_bytes())
                u37c = sqlite3.connect(up_37)
                u37c.execute("UPDATE meta SET value = 'sk37' WHERE key = 'skill_name'")
                u37c.execute("INSERT OR REPLACE INTO meta VALUES ('skill_name', 'sk37')")
                u37c.execute("INSERT OR REPLACE INTO meta VALUES ('cli_name', 'cli37')")
                u37c.execute("INSERT OR REPLACE INTO meta VALUES ('git_commit', ?)", (head_a,))
                u37c.execute("INSERT OR REPLACE INTO meta VALUES ('upstream_repo', 'acme/r37')")
                u37c.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
                    CREATE TABLE IF NOT EXISTS skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
                    CREATE TABLE IF NOT EXISTS skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
                    CREATE VIRTUAL TABLE IF NOT EXISTS skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    """
                )
                u37c.commit()
                u37c.close()
                (pack_root / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "p37",
                        "build_config": {
                            "pack_dir": str(repo_b),
                            "pack": {
                                "pack_id": "p37",
                                "skill_name": "sk37",
                                "cli_name": "cli37",
                                "upstream_repo": "acme/r37",
                            },
                        },
                    }),
                    encoding="utf-8",
                )
                bin_dir = home / ".local" / "bin"
                bin_dir.mkdir(parents=True, exist_ok=True)
                (bin_dir / "cli37").symlink_to(cli_p)
                pack_37 = {
                    "id": "p37",
                    "name": "Pack 37",
                    "upstream_db": str(up_37),
                    "local_db": str(td / "loc37_git" / "local.db"),
                    "cli_path": str(cli_p),
                    "pack_root": str(pack_root),
                    "repo_dir": str(repo_a),
                    "upstream_repo": "acme/r37",
                    "expected_routers": [],
                }
                with mock.patch.object(st, "fetch_remote_head", side_effect=AssertionError("must not query remote")):
                    bad_repo_insp = st.inspect_pack(pack_37, check_upstream=True)
                self.assertEqual(bad_repo_insp["health"], "degraded", msg=bad_repo_insp)
                self.assertFalse(bad_repo_insp["launchable"], msg=bad_repo_insp)
                self.assertEqual(bad_repo_insp["repoCommit"], "", msg=bad_repo_insp)
                self.assertEqual(bad_repo_insp["localUpdateState"], "unchecked", msg=bad_repo_insp)
                self.assertIn("repo_dir", bad_repo_insp["updateError"], msg=bad_repo_insp)

                good_repo_insp = st.inspect_pack({**pack_37, "repo_dir": str(repo_b)})
                self.assertEqual(good_repo_insp["health"], "rebuild-needed", msg=good_repo_insp)
                self.assertEqual(good_repo_insp["repoCommit"], head_b[:10], msg=good_repo_insp)
                self.assertEqual(good_repo_insp["localUpdateState"], "rebuild-needed", msg=good_repo_insp)

                # 4. F162: BarWidget.qml queues auto-check interval selections made while statusProc is busy.
                qml_src = BAR_QML.read_text(encoding="utf-8")
                self.assertIn("property int pendingAutoCheckMinutes: -1", qml_src)
                self.assertIn("function flushPendingInterval()", qml_src)
                self.assertIn("if (root.pendingAutoCheckMinutes < 0)", qml_src)
        finally:
            _restore_env(saved)

    def test_round38_final_convergence(self):
        saved = _save_env([
            "HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "OPINIONATED_LOCAL_DIR",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)

                # 1. F158: /safe/jump/../prefs.db where jump -> /group/child under 0775 /group is rejected before collapsing '..'.
                safe_dir = td / "safe"
                safe_dir.mkdir(mode=0o700)
                os.chmod(safe_dir, 0o700)
                grp_dir = td / "group"
                grp_dir.mkdir(mode=0o755)
                os.chmod(grp_dir, 0o775)
                child_dir = grp_dir / "child"
                child_dir.mkdir(mode=0o700)
                os.chmod(child_dir, 0o700)
                jump_link = safe_dir / "jump"
                jump_link.symlink_to(child_dir)
                evil_prefs = grp_dir / "prefs.db"
                pc = sqlite3.connect(evil_prefs)
                pc.execute("CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                pc.execute("INSERT INTO prefs VALUES ('auto_check_minutes', '30')")
                pc.commit()
                pc.close()

                reg_dir = td / "reg38"
                reg_dir.mkdir(mode=0o700)
                os.chmod(reg_dir, 0o700)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg_dir / "registry.db")
                os.environ["OPINIONATED_PREFS_DB"] = f"{safe_dir}/jump/../prefs.db"
                self.assertEqual(st.read_auto_check_minutes(), 0)
                with self.assertRaises(OSError):
                    st.write_auto_check_minutes(30)

                # 2. F160 + Core R43: Rendered packs require all 3 schema groups, manual partial DBs remain allowed,
                #    mixed %3F/%23+%40 rejected, example.com./bücher.example accepted, and COLLATE NOCASE/RTRIM rejected.
                repo_a = td / "repo38_a"
                repo_a.mkdir()
                for argv in (
                    ["git", "-C", str(repo_a), "init", "-q"],
                    ["git", "-C", str(repo_a), "config", "user.email", "t@example.invalid"],
                    ["git", "-C", str(repo_a), "config", "user.name", "Test"],
                ):
                    subprocess.run(argv, env=_clean_test_git_env(), check=True)
                (repo_a / "f.txt").write_text("seed\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo_a), "add", "f.txt"], env=_clean_test_git_env(), check=True)
                subprocess.run(["git", "-C", str(repo_a), "commit", "-q", "-m", "init"], env=_clean_test_git_env(), check=True)
                head_a = subprocess.run(["git", "-C", str(repo_a), "rev-parse", "HEAD"], capture_output=True, text=True, env=_clean_test_git_env(), check=True).stdout.strip()

                partial_up = td / "partial38.db"
                make_upstream(partial_up, commit=head_a, corpus_count=1, extra_meta={"pack_id": "p38", "pack_name": "Pack 38"}, include_content=True)
                pc2 = sqlite3.connect(partial_up)
                pc2.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    INSERT INTO categories VALUES ('cat1', 'Cat 1');
                    INSERT INTO problems(id, slug, title, category, symptom, cause, fix, verify, audit_status) VALUES
                        (1, 'p1', 'T1', 'cat1', 'sym1', 'cau1', 'fix1', 'ver1', 'ok');
                    INSERT INTO problem_tags VALUES (1, 'cat1');
                    INSERT INTO problem_sources VALUES (1, 'https://bücher.example/docs');
                    INSERT INTO problems_fts VALUES ('sym1', 'T1', 'cau1', 'fix1', 'cat1', 1);
                    """
                )
                pc2.commit()
                pc2.close()

                # Manual pack with partial schema stays healthy.
                man_rec = {"id": "p38", "name": "Pack 38", "upstream_db": str(partial_up), "local_db": str(td / "loc_man" / "local.db"), "cli_path": "", "pack_root": ""}
                self.assertEqual(st.inspect_pack(man_rec)["health"], "healthy")

                # Valid trailing-dot & IDNA URLs pass, mixed %3F/%23+%40 fail.
                self.assertTrue(st._is_valid_problem_source_url("https://example.com./docs"))
                self.assertTrue(st._is_valid_problem_source_url("https://bücher.example/docs"))
                self.assertFalse(st._is_valid_problem_source_url("https://a.invalid/repo?next=https://user:1234%3Fpart&k=SECRET%40mirror.invalid/repo"))
                self.assertFalse(st._is_valid_problem_source_url("https://a.invalid/repo?next=https://user:1234%23part&k=SECRET%40mirror.invalid/repo"))

                # COLLATE NOCASE / RTRIM rejection in _read_upstream_meta_and_schema.
                for col_decl, bad_val in (("COLLATE NOCASE", "UNAUDITED"), ("COLLATE RTRIM", "unaudited ")):
                    col_up = td / f"col_{bad_val.strip()}.db"
                    col_up.write_bytes(partial_up.read_bytes())
                    cc = sqlite3.connect(col_up)
                    cc.executescript(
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
                        """
                    )
                    cc.execute("UPDATE problems SET audit_status = ?", (bad_val,))
                    cc.commit()
                    cc.close()
                    _, ok_col, err_col = st.read_upstream_meta_and_validate(col_up)
                    self.assertFalse(ok_col, col_decl)
                    self.assertIn("audit_status", err_col)

                # Rendered pack with missing skills table is degraded!
                pack_root = td / "root38"
                sk_dir = pack_root / "sk38"
                (sk_dir / "data").mkdir(parents=True)
                (sk_dir / "scripts").mkdir(parents=True)
                (pack_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (pack_root / "install.sh").chmod(0o755)
                cli_p = sk_dir / "scripts" / "cli38"
                cli_p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_p.chmod(0o755)
                (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
                (home / ".local" / "bin" / "cli38").symlink_to(cli_p)
                up_rend = sk_dir / "data" / "upstream.db"
                up_rend.write_bytes(partial_up.read_bytes())
                uc = sqlite3.connect(up_rend)
                uc.execute("INSERT OR REPLACE INTO meta VALUES ('skill_name', 'sk38')")
                uc.execute("INSERT OR REPLACE INTO meta VALUES ('cli_name', 'cli38')")
                uc.commit()
                uc.close()
                mf_path = pack_root / ".skillpack-manifest.json"
                mf_path.write_text(
                    json.dumps({"schema_version": 1, "pack_id": "p38", "build_config": {"pack_dir": str(repo_a)}}),
                    encoding="utf-8",
                )
                rend_rec = {
                    "id": "p38",
                    "name": "Pack 38",
                    "upstream_db": str(up_rend),
                    "local_db": str(td / "loc_rend" / "local.db"),
                    "cli_path": str(cli_p),
                    "pack_root": str(pack_root),
                    "repo_dir": str(repo_a),
                    "expected_routers": [],
                }
                bad_part = st.inspect_pack(rend_rec)
                self.assertEqual(bad_part["health"], "degraded", msg=bad_part)
                self.assertFalse(bad_part["upstreamOk"], msg=bad_part)
                self.assertIn("skills", bad_part["updateError"], msg=bad_part)

                # Adding skills tables makes it healthy.
                uc = sqlite3.connect(up_rend)
                uc.executescript(
                    """
                    CREATE TABLE skills (name TEXT PRIMARY KEY, description TEXT, files_json TEXT);
                    CREATE TABLE skill_docs (id INTEGER PRIMARY KEY, skill_name TEXT NOT NULL, filename TEXT NOT NULL, title TEXT, body TEXT NOT NULL, UNIQUE(skill_name, filename));
                    CREATE TABLE skill_sections (id INTEGER PRIMARY KEY, section_id TEXT NOT NULL UNIQUE, skill_name TEXT NOT NULL, filename TEXT NOT NULL, heading TEXT NOT NULL, level INTEGER NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL);
                    CREATE VIRTUAL TABLE skill_sections_fts USING fts5(heading, skill_name, filename, body, section_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    """
                )
                uc.commit()
                uc.close()
                good_rend = st.inspect_pack(rend_rec)
                self.assertEqual(good_rend["health"], "healthy", msg=good_rend)

                # 3. F161: Missing manifest suppresses repoCommit and localUpdateState even when repo_dir is registered!
                # Advance repo_a by 1 commit so git HEAD differs from built_commit.
                (repo_a / "f2.txt").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(repo_a), "add", "f2.txt"], env=_clean_test_git_env(), check=True)
                subprocess.run(["git", "-C", str(repo_a), "commit", "-q", "-m", "second"], env=_clean_test_git_env(), check=True)
                mf_path.unlink()
                nomf_insp = st.inspect_pack(rend_rec)
                self.assertEqual(nomf_insp["health"], "degraded", msg=nomf_insp)
                self.assertEqual(nomf_insp["repoCommit"], "", msg=nomf_insp)
                self.assertEqual(nomf_insp["localUpdateState"], "unchecked", msg=nomf_insp)
                self.assertEqual(nomf_insp["updateState"], "unchecked", msg=nomf_insp)

                # 4. F117: Non-Git manifest pack_dir does not fall back to enclosing repo of pack_root.
                nongit_dir = td / "nongit38"
                nongit_dir.mkdir()
                git_wrap = td / "git_wrap"
                git_wrap.mkdir()
                subprocess.run(["git", "-C", str(git_wrap), "init", "-q"], env=_clean_test_git_env(), check=True)
                subprocess.run(["git", "-C", str(git_wrap), "config", "user.email", "t@example.invalid"], env=_clean_test_git_env(), check=True)
                subprocess.run(["git", "-C", str(git_wrap), "config", "user.name", "Test"], env=_clean_test_git_env(), check=True)
                (git_wrap / "w.txt").write_text("w\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(git_wrap), "add", "w.txt"], env=_clean_test_git_env(), check=True)
                subprocess.run(["git", "-C", str(git_wrap), "commit", "-q", "-m", "init"], env=_clean_test_git_env(), check=True)
                wrap_root = git_wrap / "rend"
                w_sk = wrap_root / "sk38"
                (w_sk / "data").mkdir(parents=True)
                (w_sk / "scripts").mkdir(parents=True)
                (wrap_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (wrap_root / "install.sh").chmod(0o755)
                w_cli = w_sk / "scripts" / "cli38"
                w_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                w_cli.chmod(0o755)
                (home / ".local" / "bin" / "cli38").unlink()
                (home / ".local" / "bin" / "cli38").symlink_to(w_cli)
                w_up = w_sk / "data" / "upstream.db"
                w_up.write_bytes(up_rend.read_bytes())
                (wrap_root / ".skillpack-manifest.json").write_text(
                    json.dumps({"schema_version": 1, "pack_id": "p38", "build_config": {"pack_dir": str(nongit_dir)}}),
                    encoding="utf-8",
                )
                f117_insp = st.inspect_pack({
                    "id": "p38",
                    "name": "Pack 38",
                    "upstream_db": str(w_up),
                    "local_db": str(td / "loc_w" / "local.db"),
                    "cli_path": str(w_cli),
                    "pack_root": str(wrap_root),
                    "repo_dir": str(git_wrap),
                    "expected_routers": [],
                })
                self.assertEqual(f117_insp["health"], "degraded", msg=f117_insp)
                self.assertEqual(f117_insp["repoCommit"], "", msg=f117_insp)
        finally:
            _restore_env(saved)

    def test_round39_final_convergence(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # 1. F160 / F97: Discovery requires full schema for rendered packs before reserving pack_id.
                root_bad = td / "packs" / "a-bad"
                sk_bad = root_bad / "sk-bad"
                (sk_bad / "data").mkdir(parents=True)
                (sk_bad / "scripts").mkdir(parents=True)
                (root_bad / ".skillpack-manifest.json").write_text('{"schema_version":1,"pack_id":"dup-id"}\n', encoding="utf-8")
                (root_bad / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_bad / "install.sh").chmod(0o755)
                cli_bad = sk_bad / "scripts" / "dupcli"
                cli_bad.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_bad.chmod(0o755)
                up_bad = sk_bad / "data" / "upstream.db"
                make_upstream(up_bad, include_content=True, full_schema=False, extra_meta={
                    "pack_id": "dup-id", "pack_name": "Bad Partial", "skill_name": "sk-bad", "cli_name": "dupcli",
                })
                bc = sqlite3.connect(up_bad)
                bc.executescript(
                    """
                    CREATE TABLE categories (key TEXT PRIMARY KEY, label TEXT);
                    CREATE TABLE problems (
                        id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, title TEXT, category TEXT,
                        symptom TEXT NOT NULL, cause TEXT, fix TEXT NOT NULL, verify TEXT,
                        severity TEXT, frequency TEXT, danger TEXT,
                        audit_status TEXT, audit_confidence TEXT, audit_note TEXT,
                        cause_reconciled TEXT, checked_against TEXT
                    );
                    CREATE TABLE problem_tags (problem_id INTEGER NOT NULL, tag TEXT NOT NULL);
                    CREATE TABLE problem_sources (problem_id INTEGER NOT NULL, url TEXT NOT NULL);
                    CREATE VIRTUAL TABLE problems_fts USING fts5(symptom, title, cause, fix, tags, problem_id UNINDEXED, tokenize = "unicode61 remove_diacritics 2");
                    """
                )
                bc.commit()
                bc.close()
                os.symlink(sk_bad, skills / "a-bad-link")

                root_ok = td / "packs" / "b-ok"
                sk_ok = root_ok / "sk-ok"
                (sk_ok / "data").mkdir(parents=True)
                (sk_ok / "scripts").mkdir(parents=True)
                (root_ok / ".skillpack-manifest.json").write_text('{"schema_version":1,"pack_id":"dup-id"}\n', encoding="utf-8")
                (root_ok / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_ok / "install.sh").chmod(0o755)
                cli_ok = sk_ok / "scripts" / "dupcli"
                cli_ok.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_ok.chmod(0o755)
                up_ok = sk_ok / "data" / "upstream.db"
                make_upstream(up_ok, full_schema=True, extra_meta={
                    "pack_id": "dup-id", "pack_name": "Good Full", "skill_name": "sk-ok", "cli_name": "dupcli",
                })
                os.symlink(sk_ok, skills / "b-ok-link")

                warnings = []
                packs, reg_err = st.load_registered_packs(warnings_out=warnings)
                self.assertEqual(reg_err, "")
                self.assertEqual(len(packs), 1, warnings)
                self.assertEqual(packs[0]["id"], "dup-id")
                self.assertEqual(packs[0]["upstream_db"], str(up_ok.resolve()))
                self.assertTrue(any("skills" in w for w in warnings), warnings)

                # 2. F140 + F114 + F131 parity: cross-language host & mixed-encoding URL checks.
                for good_host in ("bücher.example", "example.com.", "مثال.example"):
                    self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
                for bad_host in ("مثال1.example", "foo.-bar.example", "foo.bar-.example"):
                    self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)
                self.assertFalse(
                    st._is_valid_problem_source_url(
                        "https://a.invalid/repo?next=https:%2F%2Fuser:1234%3Fpart&k=SECRET%40mirror.invalid/repo"
                    )
                )
                self.assertTrue(
                    st._is_valid_problem_source_url(
                        "https://a.invalid/repo?url=https%3A%2F%2Fa.invalid%3A443%2Fdocs&email=dev%40example.invalid"
                    )
                )
        finally:
            _restore_env(saved)

    def test_round40_final_convergence(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg40.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs40.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                # 1. F160 / F97 / F117: Missing declared pack_dir or broken .git at pack root must not reserve pack_id.
                root_bad = td / "packs" / "a-bad-r40"
                sk_bad = root_bad / "sk-bad"
                (sk_bad / "data").mkdir(parents=True)
                (sk_bad / "scripts").mkdir(parents=True)
                (root_bad / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "dup40",
                        "build_config": {"pack_dir": str(td / "nonexistent-src")},
                    }),
                    encoding="utf-8",
                )
                (root_bad / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_bad / "install.sh").chmod(0o755)
                cli_bad = sk_bad / "scripts" / "dup40cli"
                cli_bad.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_bad.chmod(0o755)
                make_upstream(
                    sk_bad / "data" / "upstream.db",
                    full_schema=True,
                    extra_meta={"pack_id": "dup40", "pack_name": "Bad R40", "skill_name": "sk-bad", "cli_name": "dup40cli"},
                )
                os.symlink(sk_bad, skills / "a-bad40")

                root_ok = td / "packs" / "b-ok-r40"
                sk_ok = root_ok / "sk-ok"
                (sk_ok / "data").mkdir(parents=True)
                (sk_ok / "scripts").mkdir(parents=True)
                (root_ok / ".skillpack-manifest.json").write_text('{"schema_version":1,"pack_id":"dup40"}\n', encoding="utf-8")
                (root_ok / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (root_ok / "install.sh").chmod(0o755)
                cli_ok = sk_ok / "scripts" / "dup40cli"
                cli_ok.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                cli_ok.chmod(0o755)
                up_ok = sk_ok / "data" / "upstream.db"
                make_upstream(
                    up_ok,
                    full_schema=True,
                    extra_meta={"pack_id": "dup40", "pack_name": "Good R40", "skill_name": "sk-ok", "cli_name": "dup40cli"},
                )
                os.symlink(sk_ok, skills / "b-ok40")

                warnings = []
                packs, reg_err = st.load_registered_packs(warnings_out=warnings)
                self.assertEqual(reg_err, "")
                self.assertEqual(len(packs), 1, warnings)
                self.assertEqual(packs[0]["id"], "dup40")
                self.assertEqual(packs[0]["upstream_db"], str(up_ok.resolve()))
                self.assertTrue(any("pack_dir" in w for w in warnings), warnings)

                # 2. F140 + F114 + F131 parity: hyphen boundaries, U+08A0, IPv6, and %2F parameter split.
                for good_host in ("bücher.example", "مثال.example", "example.com."):
                    self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
                for bad_host in ("-é.example", "é-.example", "a\u08a0.example", "مثال1.example"):
                    self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)
                self.assertFalse(
                    st._is_valid_problem_source_url(
                        "https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%40mirror.invalid/repo"
                    )
                )
                self.assertTrue(
                    st._is_valid_problem_source_url(
                        "https://a.invalid/repo?url=https%3A%2F%2F%5B%3A%3A1%5D%3A443%2Fdocs&email=dev%40example.invalid"
                    )
                )
        finally:
            _restore_env(saved)

    def test_round41_final_convergence(self):
        saved = _save_env([
            "HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "OPINIONATED_SKILLS_DIRS",
            "OPINIONATED_REGISTRY_DB",
            "OPINIONATED_PREFS_DB",
            "OPINIONATED_UPSTREAM_DB",
            "TDOS_UPSTREAM_DB",
        ])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                home = td / "home"
                skills = home / ".agents" / "skills"
                skills.mkdir(parents=True)
                (home / ".local" / "bin").mkdir(parents=True)
                os.environ["HOME"] = str(home)
                os.environ["XDG_DATA_HOME"] = str(td / "xdg_data")
                os.environ["XDG_STATE_HOME"] = str(td / "xdg_state")
                os.environ["OPINIONATED_SKILLS_DIRS"] = str(skills)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(td / "missing_reg41.db")
                os.environ["OPINIONATED_PREFS_DB"] = str(td / "prefs41.db")
                os.environ.pop("OPINIONATED_UPSTREAM_DB", None)
                os.environ.pop("TDOS_UPSTREAM_DB", None)

                git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

                def _init_git(rdir, marker_file="README.md"):
                    rdir.mkdir(parents=True, exist_ok=True)
                    subprocess.run(["git", "-C", str(rdir), "init", "-q"], env=git_env, check=True)
                    subprocess.run(["git", "-C", str(rdir), "config", "user.email", "t@example.invalid"], env=git_env, check=True)
                    subprocess.run(["git", "-C", str(rdir), "config", "user.name", "Test"], env=git_env, check=True)
                    (rdir / marker_file).write_text("seed\n", encoding="utf-8")
                    subprocess.run(["git", "-C", str(rdir), "add", marker_file], env=git_env, check=True)
                    subprocess.run(["git", "-C", str(rdir), "commit", "-q", "-m", "init"], env=git_env, check=True)
                    return subprocess.run(
                        ["git", "-C", str(rdir), "rev-parse", "HEAD"],
                        env=git_env, capture_output=True, text=True, check=True,
                    ).stdout.strip().lower()

                # 1. F147 / F117 / F163: Dangling .git symlink at pack root degrades inspect_pack & blocks remote fetch.
                dang_root = td / "packs" / "a-dangling"
                dang_sk = dang_root / "sk-dang"
                (dang_sk / "data").mkdir(parents=True)
                (dang_sk / "scripts").mkdir(parents=True)
                (dang_root / ".skillpack-manifest.json").write_text(
                    '{"schema_version":1,"pack_id":"dup41"}\n', encoding="utf-8"
                )
                (dang_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (dang_root / "install.sh").chmod(0o755)
                (dang_sk / "scripts" / "cli41").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (dang_sk / "scripts" / "cli41").chmod(0o755)
                dang_up = dang_sk / "data" / "upstream.db"
                make_upstream(
                    dang_up,
                    full_schema=True,
                    extra_meta={"pack_id": "dup41", "pack_name": "Dang 41", "skill_name": "sk-dang", "cli_name": "cli41"},
                )
                os.symlink(td / "no-such-git-target", dang_root / ".git")
                self.assertTrue(st._dir_or_ancestor_has_git_marker(dang_root))
                fetch_calls = []
                orig_fetch = st.fetch_remote_head
                try:
                    st.fetch_remote_head = lambda _ur: (fetch_calls.append(_ur) or ("c" * 40, ""))
                    res_dang = st.inspect_pack(
                        {
                            "id": "dup41",
                            "name": "Dang 41",
                            "upstream_db": str(dang_up),
                            "local_db": str(td / "loc_dang" / "local.db"),
                            "cli_path": str(dang_sk / "scripts" / "cli41"),
                            "pack_root": str(dang_root),
                            "repo_dir": "",
                            "upstream_repo": "owner/repo",
                        },
                        check_upstream=True,
                    )
                    self.assertEqual(res_dang["health"], "degraded", msg=res_dang)
                    self.assertEqual(fetch_calls, [])
                finally:
                    st.fetch_remote_head = orig_fetch
                os.symlink(dang_sk, skills / "a1-dang")

                # 2. F160: Missing install.sh + missing declared pack_dir, AND broken pack-root .git + valid nested skill repo.
                noinst_root = td / "packs" / "a2-noinst"
                noinst_sk = noinst_root / "sk-noinst"
                (noinst_sk / "data").mkdir(parents=True)
                (noinst_sk / "scripts").mkdir(parents=True)
                (noinst_root / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "dup41",
                        "build_config": {"pack_dir": str(td / "nonexistent-r41-dir")},
                    }),
                    encoding="utf-8",
                )
                (noinst_sk / "scripts" / "cli41").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (noinst_sk / "scripts" / "cli41").chmod(0o755)
                make_upstream(
                    noinst_sk / "data" / "upstream.db",
                    full_schema=True,
                    extra_meta={"pack_id": "dup41", "pack_name": "NoInst", "skill_name": "sk-noinst", "cli_name": "cli41"},
                )
                os.symlink(noinst_sk, skills / "a2-noinst")

                nest_root = td / "packs" / "a3-nested"
                nest_sk = nest_root / "sk-nest"
                (nest_sk / "data").mkdir(parents=True)
                (nest_sk / "scripts").mkdir(parents=True)
                _init_git(nest_sk, "SKILL.md")
                (nest_root / ".skillpack-manifest.json").write_text(
                    '{"schema_version":1,"pack_id":"dup41"}\n', encoding="utf-8"
                )
                (nest_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (nest_root / "install.sh").chmod(0o755)
                (nest_root / ".git").write_text("gitdir: /nonexistent-r41-root\n", encoding="utf-8")
                (nest_sk / "scripts" / "cli41").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (nest_sk / "scripts" / "cli41").chmod(0o755)
                make_upstream(
                    nest_sk / "data" / "upstream.db",
                    full_schema=True,
                    extra_meta={"pack_id": "dup41", "pack_name": "NestBad", "skill_name": "sk-nest", "cli_name": "cli41"},
                )
                os.symlink(nest_sk, skills / "a3-nested")

                ok_root = td / "packs" / "b-ok-r41"
                ok_sk = ok_root / "sk-ok"
                (ok_sk / "data").mkdir(parents=True)
                (ok_sk / "scripts").mkdir(parents=True)
                (ok_root / ".skillpack-manifest.json").write_text(
                    '{"schema_version":1,"pack_id":"dup41"}\n', encoding="utf-8"
                )
                (ok_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (ok_root / "install.sh").chmod(0o755)
                (ok_sk / "scripts" / "cli41").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (ok_sk / "scripts" / "cli41").chmod(0o755)
                ok_up = ok_sk / "data" / "upstream.db"
                make_upstream(
                    ok_up,
                    full_schema=True,
                    extra_meta={"pack_id": "dup41", "pack_name": "Good R41", "skill_name": "sk-ok", "cli_name": "cli41"},
                )
                os.symlink(ok_sk, skills / "b-ok41")

                warnings = []
                packs, reg_err = st.load_registered_packs(warnings_out=warnings)
                self.assertEqual(reg_err, "")
                self.assertEqual(len(packs), 1, warnings)
                self.assertEqual(packs[0]["id"], "dup41")
                self.assertEqual(packs[0]["upstream_db"], str(ok_up.resolve()))

                # 3. F161: Empty registered repo_dir still verifies resolved checkout & invalidates on broken pack_dir.
                repo_r41 = td / "repo_r41"
                sha_r41 = _init_git(repo_r41)
                f161_root = td / "packs" / "f161"
                f161_sk = f161_root / "sk-f161"
                (f161_sk / "data").mkdir(parents=True)
                (f161_sk / "scripts").mkdir(parents=True)
                (f161_root / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "p161py",
                        "build_config": {"pack_dir": str(repo_r41)},
                    }),
                    encoding="utf-8",
                )
                (f161_root / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                (f161_root / "install.sh").chmod(0o755)
                f161_cli = f161_sk / "scripts" / "cli161"
                f161_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                f161_cli.chmod(0o755)
                f161_up = f161_sk / "data" / "upstream.db"
                make_upstream(
                    f161_up,
                    commit="a" * 40,
                    full_schema=True,
                    extra_meta={
                        "pack_id": "p161py",
                        "pack_name": "Pack 161",
                        "skill_name": "sk-f161",
                        "cli_name": "cli161",
                        "upstream_repo": "owner/repo",
                    },
                )
                f161_rec = {
                    "id": "p161py",
                    "name": "Pack 161",
                    "upstream_db": str(f161_up),
                    "local_db": str(td / "loc161" / "local.db"),
                    "cli_path": str(f161_cli),
                    "pack_root": str(f161_root),
                    "repo_dir": "",
                    "upstream_repo": "owner/repo",
                }
                os.symlink(f161_cli, home / ".local" / "bin" / "cli161")
                res_empty_reg = st.inspect_pack(f161_rec, check_upstream=False)
                self.assertEqual(res_empty_reg["localUpdateState"], "rebuild-needed", msg=res_empty_reg)
                self.assertEqual(res_empty_reg["repoCommit"], sha_r41[:10], msg=res_empty_reg)

                # Existing plain non-git build_config.pack_dir (as created by render_pack.py) stays healthy when repo_dir is empty.
                plain_dir = td / "plain_existing_nongit_161"
                plain_dir.mkdir()
                (f161_root / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "p161py",
                        "build_config": {"pack_dir": str(plain_dir)},
                    }),
                    encoding="utf-8",
                )
                res_plain_src = st.inspect_pack(f161_rec, check_upstream=False)
                self.assertEqual(res_plain_src["health"], "healthy", msg=res_plain_src)

                # Missing or broken-.git declared pack_dir degrades even with empty repo_dir and blocks remote fetch.
                (f161_root / ".skillpack-manifest.json").write_text(
                    json.dumps({
                        "schema_version": 1,
                        "pack_id": "p161py",
                        "build_config": {"pack_dir": str(td / "missing_nongit_161")},
                    }),
                    encoding="utf-8",
                )
                orig_fetch2 = st.fetch_remote_head
                fetch_calls2 = []
                try:
                    st.fetch_remote_head = lambda _ur: (fetch_calls2.append(_ur) or ("c" * 40, ""))
                    res_bad_src = st.inspect_pack(f161_rec, check_upstream=True)
                    self.assertEqual(res_bad_src["health"], "degraded", msg=res_bad_src)
                    self.assertEqual(fetch_calls2, [])
                finally:
                    st.fetch_remote_head = orig_fetch2

                # 4. F140 + F114 + F131 parity: NFKC fullwidth hyphens, '--' at [2:4], 6th-round %2540, localhost:443/docs.
                for bad_host in ("ab--é.example", "－é.example", "é－.example", "ab－－cd.example"):
                    self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)
                for good_host in ("ab--cd.example", "é--é.example"):
                    self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
                for bad_u in (
                    "https://a.invalid/repo?next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%252525252540mirror.invalid/repo",
                    "https://a.invalid/repo#next=https%3A%2F%2Fuser%3A1234%2Fpart&k=SECRET%252525252540mirror.invalid/repo",
                ):
                    self.assertFalse(st._is_valid_problem_source_url(bad_u), bad_u)
                for good_u in (
                    "https://a.invalid/repo?url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid",
                    "https://a.invalid/repo#url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid",
                ):
                    self.assertTrue(st._is_valid_problem_source_url(good_u), good_u)
        finally:
            _restore_env(saved)

    def test_round42_final_convergence(self):
        # F140 + F114 parity: supplementary Unicode UTF-16 positions, whole-host non-ASCII '--', and mixed %25...%34%30.
        for good_host in (
            "𐐨a--b.example",
            "𠮷野--家.example",
            "ab--cd.example",
            "xn--bcher-kva.bücher.example",
            "ｘｎ--bcher-kva.example",
            "a𠮷--b.example",
        ):
            self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
        for bad_host in (
            "𐐨--a.example",
            "𠮷--野.example",
            "ab--cd.bücher.example",
            "ab--𠮷.example",
        ):
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)
        for bad_u in (
            "https://a.invalid/repo?next=https://user:SECRET%2525252525%34%30mirror.invalid/repo",
            "https://a.invalid/repo#next=https://user:SECRET%2525252525%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:SECRET" + ("%25" * 9) + "%34%30mirror.invalid/repo",
        ):
            self.assertFalse(st._is_valid_problem_source_url(bad_u), bad_u)

    def test_round43_final_convergence(self):
        # 1. F140: Post-IDNA UTF-16 hyphen check, boundary checks, and lone surrogate safety.
        for good_host in (
            "ab--cd.example",
            "xn--bcher-kva.example",
        ):
            self.assertEqual(st._sanitize_strict_host(good_host), good_host, good_host)
            self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
        for bad_host in (
            "a\u00ad--b.example",
            "𠮷\u00ad--野.example",
            "𠮷\ufe0f--野.example",
            "𠮷\u200b--野.example",
            "ab\u00ad--cd.example",
            "ab--cd.é.example",
            "\u00ad-é.example",
            "é-\u00ad.example",
            "\ud800.example",
            "\udcff.example",
        ):
            self.assertEqual(st._sanitize_strict_host(bad_host), "", bad_host)
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)

        # 2. F114: Hex-digit/%25 pre-decode catches '%25%34%30' alongside '%3F'/'%23'/'%2F'.
        for bad_u in (
            "https://a.invalid/repo?next=https://user:1234%3Fpart&k=SECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo#next=https://user:1234%3Fpart&k=SECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:S%3FECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo#next=https://user:S%3FECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:S%23ECRET%25%34%30mirror.invalid/repo",
            "https://a.invalid/repo?next=https://user:S%2FECRET%25%34%30mirror.invalid/repo",
        ):
            self.assertFalse(st._is_valid_problem_source_url(bad_u), bad_u)

        self.assertTrue(
            st._is_valid_problem_source_url(
                "https://a.invalid/repo?url=https%3A%2F%2Flocalhost%3A443%2Fdocs&email=dev%40example.invalid"
            )
        )

    def test_round44_final_convergence(self):
        # F140 UTS#46 nontransitional parity with Qt6 QUrl::toAce/QUrl::fromAce.
        for good_host in (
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
            self.assertEqual(st._sanitize_strict_host(good_host), good_host, good_host)
            self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
        for bad_host in (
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
            self.assertEqual(st._sanitize_strict_host(bad_host), "", bad_host)
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)

    def test_round45_final_convergence(self):
        # F141 + F142: UTS#46 ACE round-trip / control / PUA / Bidi / mark / 63-byte label parity with Qt6.
        for good_host in (
            "ß--" + "a" * 53 + ".example",
            "ß" * 31 + ".example",
            "ß" * 32 + ".example",
            "ß" * 57 + ".example",
            "a" * 55 + "ß.example",
        ):
            self.assertEqual(st._sanitize_strict_host(good_host), good_host, good_host)
            self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
        for bad_host in (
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
            self.assertEqual(st._sanitize_strict_host(bad_host), "", bad_host)
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)

    def test_round46_final_convergence(self):
        # F141 (AN Bidi), F143 (Unicode 16.0 pin), F7 (post-NFC Gurung Khema decomposition).
        for good_host in (
            "א1א.example",
            "א\u0661א.example",
            "1a.א.example",
        ):
            self.assertEqual(st._sanitize_strict_host(good_host), good_host, good_host)
            self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
        for bad_host in (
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
            self.assertEqual(st._sanitize_strict_host(bad_host), "", bad_host)
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)

    def test_round47_final_convergence(self):
        # F7/F8/F144/F145: Reject 10 supplementary-plane canonical-composing blocks for 100% Python-Qt6 normalization parity.
        for good_host in (
            "bücher.example",
            "𠮷野--家.example",
            "𐐨a--b.example",
            "faß.é.example",
            "xn--fa-hia.é.example",
        ):
            self.assertEqual(st._sanitize_strict_host(good_host), good_host, good_host)
            self.assertTrue(st._is_valid_problem_source_url(f"https://{good_host}/docs"), good_host)
        for bad_host in (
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
            self.assertEqual(st._sanitize_strict_host(bad_host), "", bad_host)
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)

    def test_unicode14_assigned_table_and_pre_lowercase_urls(self):
        eng_spec = importlib.util.spec_from_file_location(
            "opinionated_skillpack_engine", str(REPO_ROOT / "skillpack" / "engine.py")
        )
        eng = importlib.util.module_from_spec(eng_spec)
        eng_spec.loader.exec_module(eng)
        self.assertEqual(st._UNICODE14_ASSIGNED_B85, eng._UNICODE14_ASSIGNED_B85)
        for bad_cp in (0x088F, 0xA7CB, 0xA7D2, 0x2EBF0):
            self.assertFalse(st._is_unicode14_assigned(bad_cp), hex(bad_cp))
        for ok_cp in (0x00DF, 0x0264, 0xA7D3, 0x100000):
            self.assertTrue(st._is_unicode14_assigned(ok_cp), hex(ok_cp))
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
            self.assertEqual(st._sanitize_strict_host(bad_host), "", bad_host)
            self.assertFalse(st._is_valid_problem_source_url(f"https://{bad_host}/docs"), bad_host)
        for ok_url in (
            "https://EXAMPLE.COM/docs",
            "https://\u0264.example/docs",
            "https://\ua7d3.example/docs",
            "https://" + ("β" * 50) + "aΣΣΣ/docs",
            "https://" + ("β" * 50) + "aΣΣΣ.example/docs",
        ):
            self.assertTrue(st._is_valid_problem_source_url(ok_url), ok_url)
        with mock.patch("encodings.punycode.punycode_decode", side_effect=OverflowError("overflow")):
            self.assertEqual(st._sanitize_strict_host("xn--bcher-kva.example"), "")

    def test_skill_drift_detection_and_qml_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            home = td / "home"
            droot = td / "data"
            reg = droot / "registry.db"
            prefs = td / "prefs.db"
            droot.mkdir(parents=True)
            up = td / "up.db"
            loc = td / "loc" / "local.db"
            make_upstream(up, commit="a" * 40, corpus_count=3)

            conn = sqlite3.connect(reg)
            conn.executescript(
                """
                CREATE TABLE packs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
                    upstream_db TEXT NOT NULL, local_db TEXT NOT NULL, cli_path TEXT NOT NULL DEFAULT '',
                    pack_root TEXT NOT NULL DEFAULT '', repo_dir TEXT NOT NULL DEFAULT '',
                    upstream_repo TEXT NOT NULL DEFAULT '', expected_routers TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO packs VALUES ('demo', 'Demo Pack', '', ?, ?, '', '', '', '', '', '2026-12-20T00:00:00Z')",
                (str(up), str(loc)),
            )
            conn.commit()
            conn.close()

            # Prepare an external skill and a matching user-pack source skill.
            sk_dir = home / ".agents" / "skills" / "sample-skill"
            sk_dir.mkdir(parents=True)
            sk_md = "---\nname: sample-skill\ndescription: Sample.\n---\n\n# Sample\n"
            (sk_dir / "SKILL.md").write_text(sk_md, encoding="utf-8")
            import hashlib
            sk_sha = hashlib.sha256(sk_md.encode("utf-8")).hexdigest()

            env_keys = ("HOME", "OPINIONATED_REGISTRY_DB", "OPINIONATED_PREFS_DB", "OPINIONATED_DATA_ROOT")
            saved = _save_env(env_keys)
            try:
                os.environ["HOME"] = str(home)
                os.environ["OPINIONATED_REGISTRY_DB"] = str(reg)
                os.environ["OPINIONATED_PREFS_DB"] = str(prefs)
                os.environ["OPINIONATED_DATA_ROOT"] = str(droot)

                # 1. No snapshot / source / displaced manifests -> healthy and zero drift.
                res0 = st.collect_all()
                self.assertEqual(res0["overallHealth"], "healthy")
                self.assertEqual(res0["skillDrift"]["totalChanges"], 0)
                self.assertFalse(res0["skillDrift"]["hasSnapshot"])

                # 2. Matching snapshot-manifest.json -> still healthy.
                obs_dir = droot / "packs" / "installed-skills"
                obs_dir.mkdir(parents=True)
                snap_path = obs_dir / "snapshot-manifest.json"
                snap_path.write_text(
                    json.dumps({
                        "skills": [{
                            "slug": "agents--sample-skill",
                            "canonical_key": f"user-actionable:{sk_dir.resolve()}",
                            "skill_md_sha256": sk_sha,
                            "file_hashes": {"SKILL.md": sk_sha},
                        }],
                    }),
                    encoding="utf-8",
                )
                res1 = st.collect_all()
                self.assertEqual(res1["overallHealth"], "healthy")
                self.assertTrue(res1["skillDrift"]["hasSnapshot"])
                self.assertEqual(res1["skillDrift"]["totalChanges"], 0)

                # 3. Modify skill + add new skill + modify imported source + reappear displaced slot.
                (sk_dir / "SKILL.md").write_text(sk_md + "extra\n", encoding="utf-8")
                added_dir = home / ".grok" / "skills" / "new-grok"
                added_dir.mkdir(parents=True)
                (added_dir / "SKILL.md").write_text("---\nname: new-grok\ndescription: New.\n---\n", encoding="utf-8")

                # Active override on agents--sample-skill triggers overrideReviews count.
                obs_loc = obs_dir / "local" / "local.db"
                obs_loc.parent.mkdir(parents=True)
                lcon = sqlite3.connect(obs_loc)
                lcon.execute(
                    "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_slug TEXT, active INTEGER NOT NULL)"
                )
                lcon.execute(
                    "INSERT INTO local_entries VALUES ('ov-1', 'override', 'skill:agents--sample-skill', 1)"
                )
                lcon.commit()
                lcon.close()

                # Imported source drift.
                demo_src_dir = droot / "packs" / "demo" / "source" / "skills" / "ext-src"
                demo_src_dir.mkdir(parents=True)
                (demo_src_dir / "SKILL.md").write_text(sk_md, encoding="utf-8")
                ext_origin = td / "origin-skill"
                ext_origin.mkdir()
                (ext_origin / "SKILL.md").write_text(sk_md + "changed\n", encoding="utf-8")
                (droot / "packs" / "demo" / "imported-sources.json").write_text(
                    json.dumps({
                        "skills": {
                            "ext-src": {
                                "resolved_dir": str(ext_origin),
                                "file_hashes": {"SKILL.md": sk_sha},
                            }
                        }
                    }),
                    encoding="utf-8",
                )

                # Reappeared displaced slot.
                reap_path = home / ".claude" / "skills" / "ext-src"
                reap_path.parent.mkdir(parents=True)
                reap_path.symlink_to(ext_origin)
                batch_dir = droot / "displaced" / "20261223T000000Z-demo"
                batch_dir.mkdir(parents=True)
                (batch_dir / "manifest.json").write_text(
                    json.dumps({
                        "status": "committed",
                        "records": [{
                            "entry_path": str(reap_path),
                            "imported_pack_id": "demo",
                            "imported_slug": "ext-src",
                        }],
                    }),
                    encoding="utf-8",
                )

                res2 = st.collect_all()
                self.assertEqual(res2["overallHealth"], "skills-drift")
                sd = res2["skillDrift"]
                self.assertEqual(sd["modified"], 1)
                self.assertEqual(sd["added"], 2)  # new-grok + reappeared ext-src symlink
                self.assertEqual(sd["removed"], 0)
                self.assertEqual(sd["sourceDrifts"], 1)
                self.assertEqual(sd["reappeared"], 1)
                self.assertEqual(sd["overrideReviews"], 1)
                self.assertEqual(sd["totalChanges"], 5)

                # 4. Fail closed on symlinked/oversized/malformed manifests.
                snap_path.unlink()
                real_bad = td / "real-bad.json"
                real_bad.write_text('{"skills":[]}', encoding="utf-8")
                snap_path.symlink_to(real_bad)
                (droot / "packs" / "demo" / "imported-sources.json").write_text(
                    "{" * 2000 + "}" * 2000, encoding="utf-8"
                )
                (batch_dir / "manifest.json").unlink()
                res3 = st.collect_all()
                self.assertEqual(res3["overallHealth"], "healthy")
                self.assertEqual(res3["skillDrift"]["totalChanges"], 0)
            finally:
                _restore_env(saved)

        # Static QML wiring check for skills-drift state and allowlisted launchTab.
        qml_text = BAR_QML.read_text(encoding="utf-8")
        self.assertIn('"skills-drift": 1', qml_text)
        self.assertIn("function launchTab(tabName)", qml_text)
        self.assertIn('["upstream", "local", "maintenance", "audit", "drift"]', qml_text)
        self.assertIn('root.launchTab("drift")', qml_text)
        en_keys = set(json.loads((PLUGIN_DIR / "i18n" / "en.json").read_text(encoding="utf-8")))
        da_keys = set(json.loads((PLUGIN_DIR / "i18n" / "da.json").read_text(encoding="utf-8")))
        self.assertEqual(en_keys, da_keys)
        for req in ("status.skillsDrift", "drift.banner", "drift.overrideReviews"):
            self.assertIn(req, en_keys)


if __name__ == "__main__":
    unittest.main()
