"""Unit and CLI tests for skillpack.memory_audit (F1-F5)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from skillpack import audit, memory_audit  # noqa: E402


class MemoryAuditTests(unittest.TestCase):
    def test_claude_path_decoder_hyphens_hidden_and_orphan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hyph = root / "my-proj" / "sub-dir"
            hidden = root / ".config" / "tool-name"
            hyph.mkdir(parents=True)
            hidden.mkdir(parents=True)

            enc_hyph = "-" + str(hyph).lstrip("/").replace("/", "-")
            enc_hidden = "-" + str(hidden).lstrip("/").replace("/", "-").replace("/.", "--")
            # Build exact Claude hidden-dir encoding (/.config -> --config).
            enc_hidden = str(hidden).replace("/.", "--").replace("/", "-")
            enc_orphan = str(root / "does-not-exist-dir").replace("/", "-")

            dec_h, ok_h = memory_audit.decode_claude_project_path(enc_hyph)
            self.assertTrue(ok_h)
            self.assertEqual(dec_h, str(hyph))

            dec_hid, ok_hid = memory_audit.decode_claude_project_path(enc_hidden)
            self.assertTrue(ok_hid)
            self.assertEqual(dec_hid, str(hidden))

            dec_o, ok_o = memory_audit.decode_claude_project_path(enc_orphan)
            self.assertFalse(ok_o)
            self.assertIn("does", dec_o)

    def test_adapters_toggles_lint_no_secret_leak_and_ignore_memtrace(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            droot = Path(tmp) / "data"
            proj = home / "projects" / "demo-app"
            proj.mkdir(parents=True)

            # Claude Markdown memory (with synthetic high, medium, low lint matches).
            enc_proj = str(proj).replace("/", "-")
            c_mem = home / ".claude" / "projects" / enc_proj / "memory"
            c_mem.mkdir(parents=True)
            fake_secret = "sk-TESTDUMMYKEY0123456789ABCDEF"
            (c_mem / "notes.md").write_text(
                f"# Demo Notes\n\nToken: {fake_secret}\nHost: box.internal (10.20.30.40)\nEmail: test@example.com\nPath: /home/demo/app\n",
                encoding="utf-8",
            )
            (home / ".claude" / "settings.json").write_text(json.dumps({"autoMemoryEnabled": False}), encoding="utf-8")

            # Claude orphan memory directory.
            c_orph = home / ".claude" / "projects" / "-nonexistent-orphan-proj" / "memory"
            c_orph.mkdir(parents=True)
            (c_orph / "stale.md").write_text("# Stale Note\n\nOld context.\n", encoding="utf-8")

            # Codex SQLite memories + state_5.sqlite + config.toml with fake header secret that must never appear.
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True)
            (codex_dir / "config.toml").write_text(
                '[features]\nmemories = false\n\n[mcp_servers.demo]\nhttp_headers = { Authorization = "Bearer NEVERLEAKTOKEN123456789" }\n',
                encoding="utf-8",
            )
            mcon = sqlite3.connect(codex_dir / "memories_1.sqlite")
            mcon.execute(
                "CREATE TABLE stage1_outputs (thread_id TEXT PRIMARY KEY, raw_memory TEXT, rollout_summary TEXT, rollout_slug TEXT, generated_at INTEGER)"
            )
            mcon.execute(
                "INSERT INTO stage1_outputs VALUES ('t1', 'Use strict checks.', 'Summary text.', 'strict-checks', 1760000000)"
            )
            mcon.commit()
            mcon.close()

            scon = sqlite3.connect(codex_dir / "state_5.sqlite")
            scon.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, memory_mode TEXT)")
            scon.execute("INSERT INTO threads VALUES ('t1', 'enabled')")
            scon.execute("INSERT INTO threads VALUES ('t2', 'disabled')")
            scon.commit()
            scon.close()

            # Grok memory-v2 (memtrace must be ignored).
            g_top = home / ".grok" / "memory-v2" / "global" / "topics"
            g_top.mkdir(parents=True)
            (g_top / "prefs.md").write_text("# Prefs\n\nPrefer concise diffs.\n", encoding="utf-8")
            (home / ".grok" / "memory-v2" / "global" / "MEMORY.md").write_text("# Global\n", encoding="utf-8")
            g_tr = home / ".grok" / "memtrace"
            g_tr.mkdir(parents=True)
            (g_tr / "trace.jsonl").write_text('{"kind":"sample","pid":1}\n', encoding="utf-8")
            (home / ".grok" / "config.toml").write_text("[memory_v2]\nenabled = true\n", encoding="utf-8")

            # Antigravity conversation_summaries.db + shallow brain/ inventory.
            agy_dir = home / ".gemini" / "antigravity-cli"
            (agy_dir / "brain" / "sess1").mkdir(parents=True)
            (agy_dir / "brain" / "sess1" / "note.md").write_text("artifact\n", encoding="utf-8")
            acon = sqlite3.connect(agy_dir / "conversation_summaries.db")
            acon.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, workspace_uris TEXT, last_modified_time TEXT)"
            )
            acon.execute(
                "INSERT INTO conversation_summaries VALUES ('c1', 'Build Check', 'Checked tests.', ?, '2026-12-20T00:00:00Z')",
                (json.dumps([f"file://{proj}"]),),
            )
            acon.commit()
            acon.close()

            # OpenCode instruction_entry.
            oc_db = home / ".local" / "share" / "opencode" / "opencode.db"
            oc_db.parent.mkdir(parents=True)
            ocon = sqlite3.connect(oc_db)
            ocon.execute("CREATE TABLE instruction_entry (session_id TEXT, key TEXT, value TEXT, removed INTEGER)")
            ocon.execute("INSERT INTO instruction_entry VALUES ('s1', 'rule-a', 'Keep it simple.', 0)")
            ocon.execute("INSERT INTO instruction_entry VALUES ('s1', 'old-rule', 'Removed.', 1)")
            ocon.commit()
            ocon.close()

            # Hermes simple markdown memory.
            h_mem = home / ".hermes" / "memories"
            h_mem.mkdir(parents=True)
            (h_mem / "hermes-note.md").write_text("# Hermes Note\n\nRemember X.\n", encoding="utf-8")

            report = memory_audit.scan_agent_memories(home_dir=home, data_root=droot)
            serialized = json.dumps(report)
            self.assertNotIn("NEVERLEAKTOKEN123456789", serialized)

            by_agent = {a["agent"]: a for a in report["by_agent"]}
            self.assertEqual(by_agent["claude"]["entry_count"], 2)
            self.assertEqual(by_agent["codex"]["sqlite_count"], 1)
            self.assertEqual(by_agent["grok"]["markdown_count"], 2)
            self.assertEqual(by_agent["antigravity"]["sqlite_count"], 1)
            self.assertEqual(by_agent["opencode"]["sqlite_count"], 1)
            self.assertEqual(by_agent["hermes"]["markdown_count"], 1)
            self.assertEqual(report["summary"]["orphan_entries"], 1)
            self.assertEqual(report["summary"]["lint_high_entries"], 1)

            # Verify lint findings contain NO raw secret string.
            secret_entry = next(e for e in report["entries"] if e["agent"] == "claude" and e["scope"] == "workspace")
            self.assertNotIn(fake_secret, json.dumps(secret_entry["lint_findings"]))
            sevs = {f["rule"]: f["severity"] for f in secret_entry["lint_findings"]}
            self.assertEqual(sevs.get("api_key_prefix"), "high")
            self.assertEqual(sevs.get("rfc1918_ipv4"), "medium")
            self.assertEqual(sevs.get("internal_hostname"), "medium")
            self.assertEqual(sevs.get("email"), "medium")
            self.assertEqual(sevs.get("abs_local_path"), "low")

            # Verify toggles & shallow inventory.
            togs = {t["agent"]: t for t in report["toggles"]}
            self.assertEqual(togs["claude"]["memory_status"], "disabled")
            self.assertEqual(togs["codex"]["memory_status"], "disabled")
            self.assertIn("enabled=1", togs["codex"]["inventory_notes"])
            self.assertEqual(togs["grok"]["memory_status"], "enabled")
            self.assertIn("brain: 1 files", togs["antigravity"]["inventory_notes"])

    def test_purge_guards_digest_restore_rollback_and_promote_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            droot = root / "data"
            reg = droot / "registry.db"
            c_mem = home / ".claude" / "projects" / "-tmp-demo" / "memory"
            c_mem.mkdir(parents=True)
            md_ok = c_mem / "clean.md"
            md_ok.write_text("# Clean Memory\n\nHelpful rule.\n", encoding="utf-8")
            md_sec = c_mem / "secret.md"
            md_sec.write_text("# Secret Memory\n\nKey: sk-DUMMYSECRETKEY1234567890ABCD\n", encoding="utf-8")

            # Refuse SQLite, symlink, and out-of-root paths.
            outside = root / "outside.md"
            outside.write_text("# Outside\n", encoding="utf-8")
            sym = c_mem / "sym.md"
            sym.symlink_to(outside)
            fake_db = c_mem / "mem.sqlite"
            fake_db.write_bytes(b"sqlite")
            for bad in (outside, sym, fake_db):
                with self.assertRaises(ValueError):
                    memory_audit.plan_memory_purge([bad], home_dir=home, data_root=droot)

            # Dry-run default + digest mismatch refusal.
            plan = memory_audit.apply_memory_purge([md_ok], apply=False, home_dir=home, data_root=droot)
            self.assertFalse(plan["apply"])
            self.assertTrue(md_ok.exists())
            with self.assertRaises(ValueError):
                memory_audit.apply_memory_purge(
                    [md_ok],
                    apply=True,
                    expected_plan_sha256="0" * 64,
                    home_dir=home,
                    data_root=droot,
                )

            # Rollback preserves original file if move fails after in-progress manifest creation.
            with mock.patch("skillpack.memory_audit.shutil.move", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    memory_audit.apply_memory_purge(
                        [md_ok],
                        apply=True,
                        expected_plan_sha256=plan["plan_sha256"],
                        home_dir=home,
                        data_root=droot,
                    )
            self.assertTrue(md_ok.is_file())

            # Successful purge + restore.
            purged = memory_audit.apply_memory_purge(
                [md_ok],
                apply=True,
                expected_plan_sha256=plan["plan_sha256"],
                home_dir=home,
                data_root=droot,
            )
            self.assertEqual(purged["purged_count"], 1)
            self.assertFalse(md_ok.exists())
            restored = memory_audit.restore_memory_purge(purged["manifest_path"])
            self.assertEqual(restored["restored_count"], 1)
            self.assertTrue(md_ok.is_file())
            mf = json.loads(Path(purged["manifest_path"]).read_text(encoding="utf-8"))
            self.assertTrue(mf.get("restored_at"))

            # Promote to local.db (F5) + export redaction.
            audit.init_user_pack("mem-pack", name="Mem Pack", home_dir=home, data_root=droot, registry_path=reg)
            rep = memory_audit.scan_agent_memories(home_dir=home, data_root=droot)
            clean_ent = next(e for e in rep["entries"] if e["source_path"] == str(md_ok))
            sec_ent = next(e for e in rep["entries"] if e["source_path"] == str(md_sec))

            # High lint blocks promotion unless allow_sensitive=True.
            with self.assertRaises(ValueError):
                memory_audit.promote_memory_to_local(
                    sec_ent["id"], "mem-pack", apply=True, home_dir=home, data_root=droot, registry_path=reg
                )
            prom_ok = memory_audit.promote_memory_to_local(
                clean_ent["id"], "mem-pack", kind="env", apply=True, home_dir=home, data_root=droot, registry_path=reg
            )
            self.assertTrue(prom_ok["apply"])
            lcon = sqlite3.connect(prom_ok["local_db"])
            row = lcon.execute("SELECT id, kind, title, source_slug, relation FROM local_entries WHERE id = ?", (prom_ok["local_id"],)).fetchone()
            fts_row = lcon.execute("SELECT entry_id FROM local_fts WHERE entry_id = ?", (prom_ok["local_id"],)).fetchone()
            lcon.close()
            self.assertEqual(row[1], "env")
            self.assertEqual(row[4], "note")
            self.assertIsNotNone(fts_row)

            # Export redacts high-severity lines by default.
            exp = memory_audit.export_memory_markdown([sec_ent["id"]], redact_high=True, home_dir=home, data_root=droot)
            self.assertEqual(exp["redacted_entries"], 1)
            self.assertIn("[REDACTED: api_key_prefix]", exp["markdown"])
            self.assertNotIn("sk-DUMMYSECRETKEY1234567890ABCD", exp["markdown"])

            # CLI end-to-end smoke check.
            p_aud = subprocess.run(
                [sys.executable, "-m", "skillpack.memory_audit", "audit", "--home", str(home), "--data-root", str(droot), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(p_aud.stdout)["summary"]["total_entries"], 2)


if __name__ == "__main__":
    unittest.main()
