"""Unit and CLI tests for skillpack.audit (4-tier audit, observed mirror, drift diff, import, cleanup)."""

import fcntl
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from skillpack import audit, engine  # noqa: E402
from plugin.backend import status as plugin_status  # noqa: E402


def _write_skill(
    root: Path,
    rel: str,
    *,
    name: str | None = None,
    desc: str = "Skill summary.",
    body: str = "# Guide\n\nBody text.\n",
    extra_docs: dict[str, str] | None = None,
) -> Path:
    sdir = root / rel
    sdir.mkdir(parents=True, exist_ok=True)
    fm_name = name or sdir.name
    (sdir / "SKILL.md").write_text(
        f"---\nname: {fm_name}\ndescription: {desc}\n---\n\n{body}",
        encoding="utf-8",
    )
    for fn, content in (extra_docs or {}).items():
        fpath = sdir / fn
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    return sdir


class AuditWorkflowTests(unittest.TestCase):
    def setUp(self):
        self._env_backup = {
            k: os.environ.get(k)
            for k in ("XDG_DATA_HOME", "OPINIONATED_LOCAL_DIR", "OPINIONATED_REGISTRY_DB")
        }
        for k in self._env_backup:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _setup_fake_home(self, root: Path):
        home = root / "home"
        droot = home / ".local" / "share" / "opinionated"
        reg_db = droot / "registry.db"
        stock_root = root / "usr-share-omarchy" / "default" / "agents" / "skills"
        managed_pack_root = root / "managed-pack"

        (home / ".agents" / "skills").mkdir(parents=True)
        (home / ".claude" / "skills").mkdir(parents=True)
        (home / ".codex" / "skills" / ".system").mkdir(parents=True)
        (home / ".gemini" / "config" / "skills").mkdir(parents=True)
        (home / ".gemini" / "antigravity-cli" / "builtin" / "skills").mkdir(parents=True)
        (home / ".claude" / "skills" / "synced" / "sess-1").mkdir(parents=True)
        (home / ".claude" / "skills" / ".trash" / "old").mkdir(parents=True)
        (home / ".claude" / "plugins" / "marketplaces" / "cache-pkg").mkdir(parents=True)
        stock_root.mkdir(parents=True)

        # Create a registered Opinionated AI managed pack and symlink into ~/.agents/skills
        res = audit.init_user_pack(
            "managed-demo",
            name="Managed Demo",
            home_dir=home,
            data_root=droot,
            registry_path=reg_db,
        )
        m_skill = Path(res["pack_dir"]) / "rendered" / "managed-demo"
        (home / ".agents" / "skills" / "managed-demo").symlink_to(m_skill)
        (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
        (home / ".local" / "bin" / "managed-demo-cli").symlink_to(res["cli_path"])

        # OS stock skill symlinked in two user roots (shared canonical target)
        stock_omarchy = _write_skill(stock_root, "omarchy-helper", desc="Stock OS helper.")
        (home / ".agents" / "skills" / "omarchy-helper").symlink_to(stock_omarchy)
        (home / ".claude" / "skills" / "omarchy-helper").symlink_to(stock_omarchy)

        # User actionable standalone skill + companion doc
        user_skill = _write_skill(
            home / ".gemini" / "config" / "skills",
            "custom-scout",
            desc="Standalone custom skill.",
            body="# Custom Scout\n\nInspect repos.\n",
            extra_docs={"reference/checks.md": "# Checks\n\nCheck inputs.\n"},
        )

        # Vendor built-in skills (underscore name + nested doc)
        _write_skill(
            home / ".codex" / "skills" / ".system",
            "skill-creator",
            desc="Codex system creator.",
            body="# Skill Creator\n\nOriginal codex instructions.\n",
        )
        _write_skill(
            home / ".gemini" / "antigravity-cli" / "builtin" / "skills",
            "run_workflow",
            name="run-workflow",
            desc="Antigravity builtin workflow runner.",
            body="# Run Workflow\n\nOriginal workflow doc.\n",
            extra_docs={"reference/primitives.md": "# Primitives\n\n`agent` and `parallel`.\n"},
        )

        # Plugin-managed synced skill + inactive .trash / marketplaces caches
        _write_skill(
            home / ".claude" / "skills" / "synced" / "sess-1",
            "deep-research",
            desc="Synced plugin skill.",
        )
        _write_skill(home / ".claude" / "skills" / ".trash" / "old", "trashed-skill", desc="Trashed.")
        _write_skill(home / ".claude" / "plugins" / "marketplaces" / "cache-pkg", "cached-skill", desc="Cached.")

        # Broken symlink
        (home / ".codex" / "skills" / "dangling-skill").symlink_to(root / "does-not-exist")

        return {
            "home": home,
            "data_root": droot,
            "registry_db": reg_db,
            "stock_prefixes": (str(root / "usr-share-omarchy"),),
            "user_skill": user_skill,
            "stock_skill": stock_omarchy,
        }

    def test_four_tier_audit_classification_dedup_and_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = self._setup_fake_home(Path(td))
            report = audit.scan_installed_skills(
                home_dir=ctx["home"],
                data_root=ctx["data_root"],
                registry_path=ctx["registry_db"],
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            tiers = {s["name"]: s["tier"] for s in report["skills"]}
            self.assertEqual(tiers["managed-demo"], audit.TIER_MANAGED)
            self.assertEqual(tiers["omarchy-helper"], audit.TIER_OS_STOCK)
            self.assertEqual(tiers["custom-scout"], audit.TIER_USER)
            self.assertEqual(tiers["skill-creator"], audit.TIER_VENDOR)
            self.assertEqual(tiers["run_workflow"], audit.TIER_VENDOR)
            self.assertEqual(tiers["deep-research"], audit.TIER_PLUGIN)
            self.assertNotIn("trashed-skill", tiers)
            self.assertNotIn("cached-skill", tiers)

            # Shared OS stock symlink across 2 roots counts 1 unique skill with 2 install locations.
            os_entry = next(s for s in report["skills"] if s["name"] == "omarchy-helper")
            self.assertEqual(len(os_entry["locations"]), 2)
            self.assertEqual(report["tier_totals"][audit.TIER_OS_STOCK]["unique_skills"], 1)
            self.assertEqual(report["tier_totals"][audit.TIER_OS_STOCK]["install_locations"], 2)

            self.assertEqual(report["summary"]["broken_symlink_count"], 1)
            self.assertEqual(report["summary"]["excluded_cache_entries"], 2)
            self.assertGreater(report["summary"]["reclaimable_user_frontmatter_bytes"], 0)
            self.assertGreater(report["summary"]["baseline_non_reclaimable_frontmatter_bytes"], 0)

    def test_observed_mirror_sync_override_preservation_and_drift_diff(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = self._setup_fake_home(Path(td))
            home = ctx["home"]
            droot = ctx["data_root"]
            reg = ctx["registry_db"]

            # Dry-run writes nothing
            dry = audit.sync_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
                apply=False,
            )
            self.assertFalse(dry["apply"])
            self.assertEqual(dry["skill_count"], 5)  # excludes managed-demo
            self.assertFalse((droot / "packs" / audit.OBSERVED_PACK_ID / "upstream.db").exists())

            # Apply builds headless installed-skills dual DBs + registers healthy in registry.db
            applied = audit.sync_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
                apply=True,
            )
            self.assertTrue(applied["apply"])
            up_db = Path(applied["upstream_db"])
            loc_db = Path(applied["local_db"])
            self.assertTrue(up_db.is_file())
            self.assertTrue(loc_db.is_file())
            self.assertEqual(os.stat(loc_db).st_mode & 0o777, 0o600)

            # Verify plugin/backend/status.py sees both managed-demo and installed-skills as healthy & launchable
            env = {
                **os.environ,
                "HOME": str(home),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "OPINIONATED_REGISTRY_DB": str(reg),
            }
            status_out = json.loads(subprocess.check_output(
                [sys.executable, str(REPO_ROOT / "plugin" / "backend" / "status.py")],
                env=env,
                text=True,
            ))
            self.assertEqual(status_out["overallHealth"], "healthy", status_out)
            by_id = {p["id"]: p for p in status_out["packs"]}
            self.assertIn(audit.OBSERVED_PACK_ID, by_id)
            obs_status = by_id[audit.OBSERVED_PACK_ID]
            self.assertTrue(obs_status["launchable"], obs_status)
            self.assertEqual(obs_status["health"], "healthy", obs_status)
            self.assertEqual(obs_status["skillCount"], 5)

            # Verify nested companion doc flattened & indexed inside installed-skills upstream.db
            with sqlite3.connect(str(up_db)) as uc:
                docs = [
                    r[0]
                    for r in uc.execute(
                        "SELECT filename FROM skill_docs WHERE skill_name = 'agy--run-workflow' ORDER BY filename"
                    ).fetchall()
                ]
            self.assertEqual(docs, ["SKILL.md", "reference--primitives.md"])

            # Clean diff right after sync
            d0 = audit.diff_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(d0["added"], [])
            self.assertEqual(d0["removed"], [])
            self.assertEqual(d0["modified"], [])
            self.assertEqual(d0["unchanged_count"], 5)

            # Add an active local override linked to codex-sys--skill-creator
            subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "skillpack" / "engine.py"),
                    "override",
                    "add",
                    "--title", "Prefer lean router wording",
                    "--supersedes", "codex-sys--skill-creator",
                    "--body", "Always keep frontmatter compact.",
                    "--source-slug", "skill:codex-sys--skill-creator",
                    "--relation", "override",
                ],
                check=True,
                env={
                    **env,
                    "OPINIONATED_UPSTREAM_DB": str(up_db),
                    "OPINIONATED_LOCAL_DIR": str(loc_db.parent),
                },
            )

            # Simulate vendor update to Codex system skill, add a Gemini user skill, remove plugin skill
            _write_skill(
                home / ".codex" / "skills" / ".system",
                "skill-creator",
                desc="Codex system creator v2.",
                body="# Skill Creator\n\nUpdated vendor instructions.\n",
            )
            _write_skill(home / ".gemini" / "config" / "skills", "extra-helper", desc="New helper.")
            deep_md = home / ".claude" / "skills" / "synced" / "sess-1" / "deep-research" / "SKILL.md"
            deep_md.unlink()

            d1 = audit.diff_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual([x["name"] for x in d1["added"]], ["extra-helper"])
            self.assertEqual([x["name"] for x in d1["removed"]], ["deep-research"])
            self.assertEqual(len(d1["modified"]), 1)
            mod = d1["modified"][0]
            self.assertEqual(mod["slug"], "codex-sys--skill-creator")
            self.assertTrue(mod["has_active_override"])
            self.assertTrue(mod["override_review_needed"])
            self.assertEqual(d1["override_review_needed_count"], 1)
            self.assertIn("Updated vendor instructions.", mod["file_diffs"][0]["unified_diff"])

            # Re-sync must update upstream.db while preserving the active local.db override
            audit.sync_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
                apply=True,
            )
            with sqlite3.connect(str(up_db)) as uc:
                new_body = uc.execute(
                    "SELECT body FROM skill_docs WHERE skill_name = 'codex-sys--skill-creator' AND filename = 'SKILL.md'"
                ).fetchone()[0]
            self.assertIn("Updated vendor instructions.", new_body)
            with sqlite3.connect(str(loc_db)) as lc:
                cnt = lc.execute("SELECT count(*) FROM local_entries WHERE active = 1 AND kind = 'override'").fetchone()[0]
            self.assertEqual(cnt, 1)

    def test_import_scout_gates_cleanup_and_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home = ctx["home"]
            droot = ctx["data_root"]
            reg = ctx["registry_db"]

            audit.init_user_pack(
                "my-corpus",
                name="My Corpus",
                home_dir=home,
                data_root=droot,
                registry_path=reg,
            )

            # Refuse vendor built-in and plugin-managed sources on import
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    home / ".codex" / "skills" / ".system" / "skill-creator",
                    "my-corpus",
                    skip_scout=True,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                )
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    home / ".claude" / "skills" / "synced" / "sess-1" / "deep-research",
                    "my-corpus",
                    skip_scout=True,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                )
            # Refuse OS stock without include_os_stock=True
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    home / ".agents" / "skills" / "omarchy-helper",
                    "my-corpus",
                    skip_scout=True,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=ctx["stock_prefixes"],
                )

            # Mock scout rejecting findings, then passing with allow_scout_findings=True
            bad_scout = root / "bad-scout"
            bad_scout.write_text("#!/bin/sh\necho 'RULE-001 finding'\nexit 2\n", encoding="utf-8")
            os.chmod(bad_scout, 0o755)
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    ctx["user_skill"],
                    "my-corpus",
                    scout_bin=bad_scout,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                )

            good_scout = root / "good-scout"
            good_scout.write_text("#!/bin/sh\necho 'clean'\nexit 0\n", encoding="utf-8")
            os.chmod(good_scout, 0o755)

            # Dry-run import writes nothing
            dry_imp = audit.import_skill_to_pack(
                ctx["user_skill"],
                "my-corpus",
                scout_bin=good_scout,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
            )
            self.assertEqual(dry_imp["scout"]["status"], "clean")
            self.assertFalse(Path(dry_imp["target_dir"]).exists())

            # Apply import builds upstream.db and renders custom pack
            imp = audit.import_skill_to_pack(
                ctx["user_skill"],
                "my-corpus",
                scout_bin=good_scout,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
            )
            self.assertEqual(imp["file_count"], 2)
            with sqlite3.connect(imp["upstream_db"]) as uc:
                names = [r[0] for r in uc.execute("SELECT name FROM skills").fetchall()]
            self.assertEqual(names, ["custom-scout"])

            # Plan cleanup must include custom-scout ONLY and never vendor/plugin/os-stock
            plan = audit.plan_cleanup(
                pack_id="my-corpus",
                include_os_stock=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual([d["name"] for d in plan["displaceable"]], ["custom-scout"])

            # Apply cleanup reversibly moves custom-scout
            cleaned = audit.apply_cleanup(
                pack_id="my-corpus",
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(cleaned["displaced_count"], 1)
            self.assertFalse(ctx["user_skill"].exists())
            manifest_path = Path(cleaned["manifest_path"])
            self.assertTrue(manifest_path.is_file())

            # Restore brings back custom-scout with companion files intact
            restored = audit.restore_cleanup(manifest_path)
            self.assertEqual(restored["restored_count"], 1)
            self.assertTrue((ctx["user_skill"] / "SKILL.md").is_file())
            self.assertTrue((ctx["user_skill"] / "reference" / "checks.md").is_file())
            with self.assertRaises(FileExistsError):
                audit.restore_cleanup(manifest_path, force=False)

    def test_edge_cases_project_roots_non_utf8_and_os_stock_symlink_restore(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home = ctx["home"]
            droot = ctx["data_root"]
            reg = ctx["registry_db"]

            # Project-local .agents/skills + non-UTF-8 companion file warning handling
            proj = root / "project"
            _write_skill(proj / ".agents" / "skills", "proj-helper", desc="Project helper.")
            (ctx["user_skill"] / "reference" / "bad.md").write_bytes(b"\xff\xfe\xfd")
            # Symlinked companion inside user skill must be skipped cleanly
            (ctx["user_skill"] / "escape.md").symlink_to("/etc/passwd")

            report = audit.scan_installed_skills(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                project_dir=proj,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            names = {s["name"] for s in report["skills"]}
            self.assertIn("proj-helper", names)
            cs = next(s for s in report["skills"] if s["name"] == "custom-scout")
            self.assertTrue(any("non-UTF-8" in w or "symlink" in w for w in cs["warnings"]))

            sync_res = audit.sync_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                project_dir=proj,
                os_stock_prefixes=ctx["stock_prefixes"],
                apply=True,
            )
            self.assertTrue(sync_res["warnings"])

            # Import OS stock explicitly, displace its 2 symlinks, then restore symlinks cleanly
            audit.init_user_pack("stock-pack", home_dir=home, data_root=droot, registry_path=reg)
            imp_stock = audit.import_skill_to_pack(
                home / ".agents" / "skills" / "omarchy-helper",
                "stock-pack",
                include_os_stock=True,
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(imp_stock["source_tier"], audit.TIER_OS_STOCK)

            dry_clean = audit.apply_cleanup(
                pack_id="stock-pack",
                include_os_stock=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(len(dry_clean["displaceable"]), 2)
            self.assertTrue((home / ".agents" / "skills" / "omarchy-helper").is_symlink())

            app_clean = audit.apply_cleanup(
                pack_id="stock-pack",
                include_os_stock=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(app_clean["displaced_count"], 2)
            self.assertFalse((home / ".agents" / "skills" / "omarchy-helper").exists())
            self.assertFalse((home / ".claude" / "skills" / "omarchy-helper").exists())

            restored = audit.restore_cleanup(app_clean["manifest_path"])
            self.assertEqual(restored["restored_count"], 2)
            self.assertTrue((home / ".agents" / "skills" / "omarchy-helper").is_symlink())
            self.assertTrue((home / ".claude" / "skills" / "omarchy-helper").is_symlink())

    def test_cli_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = self._setup_fake_home(Path(td))
            home = ctx["home"]
            droot = ctx["data_root"]
            reg = ctx["registry_db"]
            env = {
                **os.environ,
                "HOME": str(home),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "OPINIONATED_REGISTRY_DB": str(reg),
            }
            audit_cmd = [sys.executable, str(REPO_ROOT / "skillpack" / "audit.py")]

            out = json.loads(subprocess.check_output(
                [*audit_cmd, "audit", "--home", str(home), "--data-root", str(droot), "--registry", str(reg), "--json"],
                env=env,
                text=True,
            ))
            self.assertGreaterEqual(out["summary"]["unique_skills"], 5)

            sync_out = json.loads(subprocess.check_output(
                [*audit_cmd, "sync-observed", "--home", str(home), "--data-root", str(droot), "--registry", str(reg), "--apply", "--json"],
                env=env,
                text=True,
            ))
            self.assertEqual(sync_out["pack_id"], audit.OBSERVED_PACK_ID)

            diff_out = json.loads(subprocess.check_output(
                [*audit_cmd, "diff-observed", "--home", str(home), "--data-root", str(droot), "--registry", str(reg), "--json"],
                env=env,
                text=True,
            ))
            self.assertTrue(diff_out["has_snapshot"])

    def test_f1_f10_cleanup_rollback_and_manifest_validation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home, droot, reg = ctx["home"], ctx["data_root"], ctx["registry_db"]

            audit.init_user_pack("p1", home_dir=home, data_root=droot, registry_path=reg)
            _write_skill(home / ".agents" / "skills", "skill-two", desc="Second skill.")
            audit.import_skill_to_pack(ctx["user_skill"], "p1", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(home / ".agents" / "skills" / "skill-two", "p1", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)

            real_move = shutil.move
            calls = {"n": 0}

            def flaky_move(src, dst):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("injected disk full")
                return real_move(src, dst)

            with mock.patch("skillpack.audit.shutil.move", side_effect=flaky_move):
                with self.assertRaises(OSError):
                    audit.apply_cleanup(
                        pack_id="p1",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=ctx["stock_prefixes"],
                    )
            # F1: first entry rolled back and staging batch_dir removed
            self.assertTrue(ctx["user_skill"].exists())
            self.assertTrue((home / ".agents" / "skills" / "skill-two").exists())
            displaced_root = droot / "displaced"
            batches = list(displaced_root.iterdir()) if displaced_root.exists() else []
            self.assertEqual(batches, [])

            # F1a: if destination is recreated before move #2 fails, backup stays preserved in displaced/
            recreated_dir = ctx["user_skill"]
            calls["n"] = 0

            def recreate_then_fail(src, dst):
                calls["n"] += 1
                if calls["n"] == 1:
                    res = real_move(src, dst)
                    recreated_dir.mkdir(parents=True, exist_ok=True)
                    (recreated_dir / "marker.txt").write_text("recreated", encoding="utf-8")
                    return res
                raise OSError("injected move 2 failure")

            with mock.patch("skillpack.audit.shutil.move", side_effect=recreate_then_fail):
                with self.assertRaises(OSError):
                    audit.apply_cleanup(
                        pack_id="p1",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=ctx["stock_prefixes"],
                    )
            preserved_batches = list(displaced_root.iterdir())
            self.assertEqual(len(preserved_batches), 1)
            preserved_manifest = preserved_batches[0] / "manifest.json"
            self.assertEqual(json.loads(preserved_manifest.read_text(encoding="utf-8"))["status"], "in-progress")
            self.assertEqual((recreated_dir / "marker.txt").read_text(encoding="utf-8"), "recreated")
            # Remove recreated marker, then restore_cleanup recovers partial in-progress manifest (skips untouched item #2)
            shutil.rmtree(recreated_dir)
            partial_restored = audit.restore_cleanup(preserved_manifest)
            self.assertEqual(partial_restored["restored_count"], 1)
            self.assertTrue((ctx["user_skill"] / "SKILL.md").is_file())
            shutil.rmtree(preserved_batches[0])

            # F1b: failure during final manifest commit rolls back all displaced items
            real_atomic = audit._atomic_write_text
            atomic_calls = {"n": 0}

            def fail_commit_manifest(path, text, mode=0o600):
                atomic_calls["n"] += 1
                if atomic_calls["n"] == 2:
                    raise OSError("manifest commit failure")
                return real_atomic(path, text, mode=mode)

            with mock.patch("skillpack.audit._atomic_write_text", side_effect=fail_commit_manifest):
                with self.assertRaises(OSError):
                    audit.apply_cleanup(
                        pack_id="p1",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=ctx["stock_prefixes"],
                    )
            self.assertTrue(ctx["user_skill"].exists())
            self.assertTrue((home / ".agents" / "skills" / "skill-two").exists())
            self.assertEqual(list(displaced_root.iterdir()), [])

            # F1c: interrupt AFTER shutil.move completes BEFORE completed.append() via custom move returning normally after raising KeyboardInterrupt
            move_after_calls = {"n": 0}

            def move_then_interrupt(src, dst):
                move_after_calls["n"] += 1
                res = real_move(src, dst)
                if move_after_calls["n"] == 1:
                    raise KeyboardInterrupt("interrupted right after move before append")
                return res

            with mock.patch("skillpack.audit.shutil.move", side_effect=move_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    audit.apply_cleanup(
                        pack_id="p1",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=ctx["stock_prefixes"],
                    )
            self.assertTrue(ctx["user_skill"].exists())
            self.assertEqual(list(displaced_root.iterdir()), [])

            # F1d: interrupted symlink cleanup restores unlinked first OS-stock symlink with exact target
            audit.init_user_pack("p1-stock", home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(
                ctx["stock_skill"],
                "p1-stock",
                include_os_stock=True,
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            real_unlink = Path.unlink
            unlink_calls = {"n": 0}

            def interrupt_second_symlink(self_path, missing_ok=False):
                if self_path.is_symlink() and self_path.name == "omarchy-helper":
                    unlink_calls["n"] += 1
                    if unlink_calls["n"] == 2:
                        raise KeyboardInterrupt("interrupted during symlink cleanup")
                return real_unlink(self_path, missing_ok=missing_ok)

            with mock.patch("skillpack.audit.Path.unlink", autospec=True, side_effect=interrupt_second_symlink):
                with self.assertRaises(KeyboardInterrupt):
                    audit.apply_cleanup(
                        pack_id="p1-stock",
                        include_os_stock=True,
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=ctx["stock_prefixes"],
                    )
            self.assertTrue((home / ".agents" / "skills" / "omarchy-helper").is_symlink())
            self.assertTrue((home / ".claude" / "skills" / "omarchy-helper").is_symlink())
            self.assertEqual(os.readlink(home / ".agents" / "skills" / "omarchy-helper"), str(ctx["stock_skill"]))
            self.assertEqual(list(displaced_root.iterdir()), [])

            # F10a: overlapping destinations (lexical AND symlinked-parent --extra-root alias -> outer)
            # plan_cleanup, apply_cleanup, and restore_cleanup keep batch restorable without dangling alias
            outer_skill = _write_skill(home / ".agents" / "skills", "outer-pkg", desc="Outer.")
            inner_skill = _write_skill(outer_skill, "inner-pkg", desc="Inner.")
            alias_outer = home / "alias-outer"
            alias_outer.symlink_to(outer_skill)
            audit.init_user_pack("p-overlap", home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(outer_skill, "p-overlap", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(inner_skill, "p-overlap", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)

            ov_lex_plan = audit.plan_cleanup(
                pack_id="p-overlap",
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                extra_roots=(outer_skill,),
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(len(ov_lex_plan["displaceable"]), 1)
            self.assertTrue(any("overlaps" in s["reason"] for s in ov_lex_plan["skipped"]))

            ov_sym_app = audit.apply_cleanup(
                pack_id="p-overlap",
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                extra_roots=(alias_outer,),
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(ov_sym_app["displaced_count"], 1)
            self.assertTrue(any("overlaps" in s["reason"] for s in ov_sym_app["skipped"]))
            ov_restored = audit.restore_cleanup(ov_sym_app["manifest_path"])
            self.assertEqual(ov_restored["restored_count"], 1)
            self.assertTrue((outer_skill / "SKILL.md").is_file())
            self.assertTrue((inner_skill / "SKILL.md").is_file())
            alias_outer.unlink()
            shutil.rmtree(outer_skill)
            self.assertEqual(list(displaced_root.iterdir()), [Path(ov_sym_app["batch_dir"])])
            shutil.rmtree(ov_sym_app["batch_dir"])
            self.assertEqual(list(displaced_root.iterdir()), [])

            # F10b: chained symlinks (~/real/inner, ~/.agents/skills/outer -> ~/real, ~/alias -> ~/.agents/skills/outer)
            # AND .. resolution after symlink (~/.agents/skills/dotdot-outer -> ~/real-tree/target, ~/alias-dotdot -> .agents/skills/dotdot-outer/../pool)
            real_outer = root / "real-outer"
            _write_skill(root, "real-outer", desc="Real outer.")
            _write_skill(real_outer, "chained-inner", desc="Chained inner.")
            outer_sym = home / ".agents" / "skills" / "chained-outer"
            outer_sym.symlink_to(real_outer)
            alias_chain = home / "alias-chain"
            alias_chain.symlink_to(outer_sym)
            audit.init_user_pack("p-chain", home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(outer_sym, "p-chain", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(real_outer / "chained-inner", "p-chain", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)

            chain_app = audit.apply_cleanup(
                pack_id="p-chain",
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                extra_roots=(alias_chain,),
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(chain_app["displaced_count"], 1)
            self.assertTrue(any("overlaps" in s["reason"] for s in chain_app["skipped"]))
            chain_res = audit.restore_cleanup(chain_app["manifest_path"])
            self.assertEqual(chain_res["restored_count"], 1)
            self.assertTrue(outer_sym.is_symlink())
            self.assertTrue((real_outer / "chained-inner" / "SKILL.md").is_file())
            self.assertTrue(alias_chain.is_symlink())
            alias_chain.unlink()
            outer_sym.unlink()
            shutil.rmtree(real_outer)
            shutil.rmtree(chain_app["batch_dir"])

            # F10c: chained symlink with .. preserves symlink dep without false-positive overlap on unrelated sibling
            real_tree = root / "real-tree"
            real_target = _write_skill(real_tree, "target", desc="Real target.")
            real_pool = real_tree / "pool"
            pool_inner = _write_skill(real_pool, "pool-inner", desc="Pool inner.")
            dotdot_outer = home / ".agents" / "skills" / "dotdot-outer"
            dotdot_outer.symlink_to(real_target)
            alias_dotdot = home / "alias-dotdot"
            alias_dotdot.symlink_to(".agents/skills/dotdot-outer/../pool")
            unrelated_pool = _write_skill(home / ".agents" / "skills", "pool", desc="Unrelated pool.")

            spec_inner = audit._entry_overlap_spec(alias_dotdot / "pool-inner")
            spec_outer = audit._entry_overlap_spec(dotdot_outer)
            spec_unrel = audit._entry_overlap_spec(unrelated_pool)
            self.assertIsNotNone(audit._find_entry_conflict(spec_outer, [spec_inner]))
            self.assertIsNone(audit._find_entry_conflict(spec_unrel, [spec_inner]))

            audit.init_user_pack("p-dotdot", home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(dotdot_outer, "p-dotdot", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(pool_inner, "p-dotdot", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(unrelated_pool, "p-dotdot", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)

            dd_app = audit.apply_cleanup(
                pack_id="p-dotdot",
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                extra_roots=(alias_dotdot,),
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(dd_app["displaced_count"], 2)
            self.assertTrue(any("overlaps" in s["reason"] for s in dd_app["skipped"]))
            dd_rest = audit.restore_cleanup(dd_app["manifest_path"])
            self.assertEqual(dd_rest["restored_count"], 2)

            # Tampering a manifest to combine overlapping chained paths must fail restore_cleanup preflight with ValueError
            shutil.rmtree(pool_inner)
            dotdot_outer.unlink()
            dd_m_path = Path(dd_app["manifest_path"])
            dd_bad = json.loads(dd_m_path.read_text(encoding="utf-8"))
            bak_extra = Path(dd_app["batch_dir"]) / "099-fake-outer"
            bak_extra.mkdir()
            dd_bad["records"] = [
                {
                    "entry_path": str(alias_dotdot / "pool-inner"),
                    "kind": "directory",
                    "backup_rel": "099-fake-outer",
                },
                {
                    "entry_path": str(dotdot_outer),
                    "kind": "symlink",
                    "symlink_target": str(real_target),
                    "backup_rel": "",
                },
            ]
            dd_bad_path = dd_m_path.with_name("bad-chained-overlap.json")
            dd_bad_path.write_text(json.dumps(dd_bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit.restore_cleanup(dd_bad_path)

            alias_dotdot.unlink()
            shutil.rmtree(unrelated_pool)
            shutil.rmtree(real_tree)
            shutil.rmtree(dd_app["batch_dir"])

            # F10d: directory consumed by .. in symlink chain (S/pool used before ..) is tracked in deps
            skills_root = home / ".agents" / "skills"
            s_pool = _write_skill(skills_root, "pool", desc="Consumable pool skill.")
            s_other_target = skills_root / "other" / "target"
            s_other_target.mkdir(parents=True)
            s_other_inner = _write_skill(skills_root / "other" / "pool", "d10-inner", desc="Deep inner.")
            s_outer = skills_root / "d10-outer"
            s_outer.symlink_to("pool/../other/target")
            bridge_d = home / "bridge-d10"
            bridge_d.symlink_to(".agents/skills/d10-outer/../pool")

            audit.init_user_pack("p-d10", home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(s_pool, "p-d10", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            audit.import_skill_to_pack(s_other_inner, "p-d10", skip_scout=True, apply=True, home_dir=home, data_root=droot, registry_path=reg)
            d10_app = audit.apply_cleanup(
                pack_id="p-d10",
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                extra_roots=(bridge_d,),
                os_stock_prefixes=ctx["stock_prefixes"],
            )
            self.assertEqual(d10_app["displaced_count"], 1)
            self.assertTrue(any("overlaps" in s["reason"] for s in d10_app["skipped"]))
            d10_rest = audit.restore_cleanup(d10_app["manifest_path"])
            self.assertEqual(d10_rest["restored_count"], 1)
            bridge_d.unlink()
            s_outer.unlink()
            shutil.rmtree(s_pool)
            shutil.rmtree(skills_root / "other")
            shutil.rmtree(d10_app["batch_dir"])

            # F10e: manifest overlap under a symlinked parent root rejects BOTH record orders cleanly
            e_home = root / "f10e-home"
            e_actual = root / "f10e-actual"
            e_actual.mkdir(parents=True)
            (e_home / ".agents").mkdir(parents=True)
            (e_home / ".agents" / "skills").symlink_to(e_actual)
            e_bridge = e_home / "bridge"
            e_bridge.symlink_to(".agents/skills/dotdot-outer/../pool")
            e_batch = root / "f10e-batch"
            e_batch.mkdir()
            (e_batch / "000-dir").mkdir()
            rec_dir = {"entry_path": str(e_bridge / "inner"), "kind": "directory", "backup_rel": "000-dir"}
            rec_sym = {
                "entry_path": str(e_home / ".agents" / "skills" / "dotdot-outer"),
                "kind": "symlink",
                "symlink_target": str(root / "some-target"),
                "backup_rel": "",
            }
            for order_name, ordered in (("dir-first", [rec_dir, rec_sym]), ("sym-first", [rec_sym, rec_dir])):
                mp = e_batch / f"manifest-{order_name}.json"
                mp.write_text(json.dumps({"status": "committed", "records": ordered}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    audit.restore_cleanup(mp)

            # F10: relative home_dir normalizes manifest entry_path to abs and restores from a different cwd
            other_cwd = root / "other-cwd"
            other_cwd.mkdir()
            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                cleaned = audit.apply_cleanup(
                    pack_id="p1",
                    apply=True,
                    home_dir=Path("home"),
                    data_root=Path("home/.local/share/opinionated"),
                    registry_path=Path("home/.local/share/opinionated/registry.db"),
                    os_stock_prefixes=ctx["stock_prefixes"],
                )
            finally:
                os.chdir(old_cwd)
            mpath = Path(cleaned["manifest_path"])
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            self.assertEqual(mdata["status"], "committed")
            self.assertTrue(all(os.path.isabs(r["entry_path"]) for r in mdata["records"]))

            # F10: tampered second record leaves record 0 untouched; duplicate entry_path and duplicate backup_rel rejected
            bad_second = json.loads(json.dumps(mdata))
            bad_second["records"][1]["entry_path"] = "relative/escape"
            bad_m2 = mpath.with_name("bad-manifest-idx1.json")
            bad_m2.write_text(json.dumps(bad_second), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit.restore_cleanup(bad_m2)
            self.assertFalse(Path(mdata["records"][0]["entry_path"]).exists())

            dup_dest = json.loads(json.dumps(mdata))
            dup_dest["records"][1]["entry_path"] = dup_dest["records"][0]["entry_path"]
            bad_m_dup = mpath.with_name("bad-manifest-dup-dest.json")
            bad_m_dup.write_text(json.dumps(dup_dest), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit.restore_cleanup(bad_m_dup)

            dup_bak = json.loads(json.dumps(mdata))
            dup_bak["records"][1]["backup_rel"] = dup_bak["records"][0]["backup_rel"]
            bad_m_bak = mpath.with_name("bad-manifest-dup-bak.json")
            bad_m_bak.write_text(json.dumps(dup_bak), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit.restore_cleanup(bad_m_bak)

            overlap_m = json.loads(json.dumps(mdata))
            overlap_m["records"][1]["entry_path"] = overlap_m["records"][0]["entry_path"] + "/nested"
            bad_m_ov = mpath.with_name("bad-manifest-overlap.json")
            bad_m_ov.write_text(json.dumps(overlap_m), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit.restore_cleanup(bad_m_ov)

            sym_bak_m = json.loads(json.dumps(mdata))
            sym_bak_name = "sym-backup-entry"
            (mpath.parent / sym_bak_name).symlink_to(root)
            sym_bak_m["records"][0]["backup_rel"] = sym_bak_name
            bad_m_sym = mpath.with_name("bad-manifest-sym-bak.json")
            bad_m_sym.write_text(json.dumps(sym_bak_m), encoding="utf-8")
            with self.assertRaises(ValueError):
                audit.restore_cleanup(bad_m_sym)
            (mpath.parent / sym_bak_name).unlink()

            # Restore from other_cwd succeeds cleanly
            os.chdir(other_cwd)
            try:
                restored = audit.restore_cleanup(mpath)
            finally:
                os.chdir(old_cwd)
            self.assertEqual(restored["restored_count"], 2)
            self.assertTrue(ctx["user_skill"].exists())

    def test_f2_f3_reimport_backup_isolation_and_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home, droot, reg = ctx["home"], ctx["data_root"], ctx["registry_db"]

            audit.init_user_pack("p2", home_dir=home, data_root=droot, registry_path=reg)
            first = audit.import_skill_to_pack(
                ctx["user_skill"],
                "p2",
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
            )
            self.assertEqual(first["file_count"], 2)

            # F3a: Mutate skill then fail engine.register_pack AFTER render_pack -> source, pack.json, AND upstream.db roll back
            prev_pack_json = (droot / "packs" / "p2" / "source" / "pack.json").read_text(encoding="utf-8")
            prev_up_bytes = Path(first["upstream_db"]).read_bytes()
            (ctx["user_skill"] / "SKILL.md").write_text("---\nname: custom-scout\ndescription: v2.\n---\n\n# V2\n", encoding="utf-8")
            with mock.patch("skillpack.audit._register_pack_locked", side_effect=RuntimeError("late register boom")):
                with self.assertRaises(RuntimeError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "p2",
                        skip_scout=True,
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                    )
            orig_skill_md = (droot / "packs" / "p2" / "source" / "skills" / "custom-scout" / "SKILL.md").read_text(encoding="utf-8")
            self.assertNotIn("# V2", orig_skill_md)
            self.assertEqual((droot / "packs" / "p2" / "source" / "pack.json").read_text(encoding="utf-8"), prev_pack_json)
            self.assertEqual(Path(first["upstream_db"]).read_bytes(), prev_up_bytes)

            # F3b: On fresh pack (no default_skill yet), failing engine.register_pack also reverts pack.json (no default_skill)
            audit.init_user_pack("p2-fresh", home_dir=home, data_root=droot, registry_path=reg)
            fresh_pack_json = droot / "packs" / "p2-fresh" / "source" / "pack.json"
            prev_fresh_json = fresh_pack_json.read_text(encoding="utf-8")
            self.assertNotIn("default_skill", json.loads(prev_fresh_json))
            fresh_up_bytes = (droot / "packs" / "p2-fresh" / "rendered" / "p2-fresh" / "data" / "upstream.db").read_bytes()
            with mock.patch("skillpack.audit._register_pack_locked", side_effect=RuntimeError("late register boom")):
                with self.assertRaises(RuntimeError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "p2-fresh",
                        skip_scout=True,
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                    )
            self.assertEqual(fresh_pack_json.read_text(encoding="utf-8"), prev_fresh_json)
            self.assertFalse((droot / "packs" / "p2-fresh" / "source" / "skills" / "custom-scout").exists())
            self.assertEqual(
                (droot / "packs" / "p2-fresh" / "rendered" / "p2-fresh" / "data" / "upstream.db").read_bytes(),
                fresh_up_bytes,
            )

            # F3c: Injecting OSError into shutil.copytree (rendered snapshot) leaves source/skills/custom-scout intact and removes staging
            with mock.patch("skillpack.audit.shutil.copytree", side_effect=OSError("snapshot copytree failure")):
                with self.assertRaises(OSError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "p2",
                        skip_scout=True,
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                    )
            self.assertTrue((droot / "packs" / "p2" / "source" / "skills" / "custom-scout" / "SKILL.md").is_file())
            self.assertIn("# Custom Scout", (droot / "packs" / "p2" / "source" / "skills" / "custom-scout" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertEqual(list((droot / "packs" / "p2").glob(".stage-import-*")), [])

            # F3d: Fail engine.register_pack AFTER render_pack changed upstream.db AND fail os.replace on prev-skill:
            # BOTH pack.json and rendered upstream.db still roll back while staging preserves prev-skill.
            real_replace = os.replace

            def fail_restore_skill(src, dst):
                if Path(src).name == "prev-skill":
                    raise OSError("cannot move prev-skill back")
                return real_replace(src, dst)

            with mock.patch("skillpack.audit._register_pack_locked", side_effect=RuntimeError("late register boom")):
                with mock.patch("skillpack.audit.os.replace", side_effect=fail_restore_skill):
                    with self.assertRaises(RuntimeError):
                        audit.import_skill_to_pack(
                            ctx["user_skill"],
                            "p2",
                            skip_scout=True,
                            apply=True,
                            home_dir=home,
                            data_root=droot,
                            registry_path=reg,
                        )
            self.assertEqual((droot / "packs" / "p2" / "source" / "pack.json").read_text(encoding="utf-8"), prev_pack_json)
            self.assertEqual(Path(first["upstream_db"]).read_bytes(), prev_up_bytes)
            preserved_stages = list((droot / "packs" / "p2").glob(".stage-import-*"))
            self.assertEqual(len(preserved_stages), 1)
            self.assertIn("# Custom Scout", (preserved_stages[0] / "prev-skill" / "SKILL.md").read_text(encoding="utf-8"))
            # F2: Restore existing skill before final successful reimport so reimport exercises live prev-skill backup replacement
            dest_skill = droot / "packs" / "p2" / "source" / "skills" / "custom-scout"
            real_replace(str(preserved_stages[0] / "prev-skill"), str(dest_skill))
            shutil.rmtree(preserved_stages[0])

            # Succeeding reimport over existing skill cleans up staging and does not duplicate skills inside upstream.db
            reimp = audit.import_skill_to_pack(
                ctx["user_skill"],
                "p2",
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
            )
            self.assertEqual(list((droot / "packs" / "p2").glob(".stage-import-*")), [])
            with sqlite3.connect(reimp["upstream_db"]) as uc:
                slugs = [r[0] for r in uc.execute("SELECT name FROM skills").fetchall()]
            self.assertEqual(slugs, ["custom-scout"])

    def test_f4_f5_xdg_defaults_local_db_and_status_health(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home = ctx["home"]
            xdg = home / ".xdg-data"
            reg = root / "custom-reg" / "reg.db"
            env_patch = {
                "HOME": str(home),
                "XDG_DATA_HOME": str(xdg),
                "OPINIONATED_REGISTRY_DB": str(reg),
            }
            with mock.patch.dict(os.environ, env_patch, clear=False):
                # F5: default home_dir=None, data_root=None, registry_path=None honors env
                sync = audit.sync_observed_pack(apply=True, os_stock_prefixes=ctx["stock_prefixes"])
                self.assertEqual(Path(sync["registry_db"]), reg)
                self.assertEqual(
                    Path(sync["local_db"]),
                    xdg / "opinionated" / "packs" / audit.OBSERVED_PACK_ID / "local" / "local.db",
                )
                # F14: build_summary out, size_bytes, and sha256 match finalized upstream.db
                up_path = Path(sync["upstream_db"])
                disk_sha = hashlib.sha256(up_path.read_bytes()).hexdigest()
                self.assertEqual(sync["build_summary"]["out"], sync["upstream_db"])
                self.assertEqual(sync["build_summary"]["size_bytes"], up_path.stat().st_size)
                self.assertEqual(sync["build_summary"]["sha256"], disk_sha)

                # F15: failing _register_headless_pack on sync #2 rolls back BOTH upstream.db and snapshot-manifest.json
                snap1_up_bytes = up_path.read_bytes()
                snap1_manifest = Path(sync["manifest_path"]).read_text(encoding="utf-8")
                _write_skill(home / ".agents" / "skills", "drift-added", desc="Added after snap1.")
                with mock.patch("skillpack.audit._register_headless_pack", side_effect=RuntimeError("reg boom")):
                    with self.assertRaises(RuntimeError):
                        audit.sync_observed_pack(apply=True, os_stock_prefixes=ctx["stock_prefixes"])
                self.assertEqual(up_path.read_bytes(), snap1_up_bytes)
                self.assertEqual(Path(sync["manifest_path"]).read_text(encoding="utf-8"), snap1_manifest)
                shutil.rmtree(home / ".agents" / "skills" / "drift-added")

                # F15b: concurrent sync_observed_pack calls serialize via per-pack lock (OS flock contention proof, zero sleep)
                real_build = audit.build_upstream.build
                real_flock = fcntl.flock
                a_entered = threading.Event()
                b_contended = threading.Event()
                allow_a_finish = threading.Event()
                build_calls = {"count": 0}
                conc_errors: list[BaseException] = []

                def contended_flock(fd, op):
                    if op == fcntl.LOCK_EX:
                        try:
                            real_flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            b_contended.set()
                            return real_flock(fd, op)
                        return None
                    return real_flock(fd, op)

                def gated_build(*args, **kwargs):
                    build_calls["count"] += 1
                    if build_calls["count"] == 1:
                        a_entered.set()
                        if not allow_a_finish.wait(timeout=15):
                            raise TimeoutError("timed out waiting for thread A gate")
                    return real_build(*args, **kwargs)

                def worker_sync():
                    try:
                        audit.sync_observed_pack(apply=True, os_stock_prefixes=ctx["stock_prefixes"])
                    except BaseException as exc:  # pragma: no cover
                        conc_errors.append(exc)

                with mock.patch("skillpack.engine.fcntl.flock", side_effect=contended_flock):
                    with mock.patch("skillpack.audit.build_upstream.build", side_effect=gated_build):
                        t1 = threading.Thread(target=worker_sync)
                        t1.start()
                        self.assertTrue(a_entered.wait(timeout=15))
                        # While t1 holds .sync.lock, add sync-b-skill and start t2; wait until flock(LOCK_EX|LOCK_NB) raises BlockingIOError
                        _write_skill(home / ".agents" / "skills", "sync-b-skill", desc="Added before t2.")
                        t2 = threading.Thread(target=worker_sync)
                        t2.start()
                        self.assertTrue(b_contended.wait(timeout=15))
                        self.assertEqual(build_calls["count"], 1)
                        allow_a_finish.set()
                        t1.join(timeout=30)
                        t2.join(timeout=30)

                self.assertFalse(t1.is_alive())
                self.assertFalse(t2.is_alive())
                self.assertEqual(build_calls["count"], 2)
                self.assertEqual(conc_errors, [])
                final_snap = json.loads(Path(sync["manifest_path"]).read_text(encoding="utf-8"))
                snap_slugs = sorted(sk["slug"] for sk in final_snap["skills"])
                self.assertTrue(any("sync-b-skill" in s for s in snap_slugs))
                with sqlite3.connect(sync["upstream_db"]) as ucon:
                    db_slugs = sorted(r[0] for r in ucon.execute("SELECT name FROM skills").fetchall())
                self.assertEqual(db_slugs, snap_slugs)
                shutil.rmtree(home / ".agents" / "skills" / "sync-b-skill")

                # F4: user pack created with omitted data_root writes local.db to $XDG_DATA_HOME/<pack_id>/local.db,
                # and explicit home_dir=home still honors XDG_DATA_HOME matching engine.local_dir_path()
                upack = audit.init_user_pack("xdg-pack")
                self.assertEqual(Path(upack["local_db"]), xdg / "xdg-pack" / "local.db")
                explicit_home_pack = audit.init_user_pack("xdg-home-pack", home_dir=root / "other-home")
                self.assertEqual(Path(explicit_home_pack["local_db"]), xdg / "xdg-home-pack" / "local.db")
                audit.import_skill_to_pack(ctx["user_skill"], "xdg-pack", skip_scout=True, apply=True)

                # CLI override add writes into the exact same local.db registered in registry.db
                cli_out = subprocess.check_output(
                    [
                        upack["cli_path"],
                        "override",
                        "add",
                        "--title",
                        "My override",
                        "--supersedes",
                        "skill:custom-scout",
                        "--source-slug",
                        "skill:custom-scout",
                        "--relation",
                        "override",
                        "--body",
                        "Override line",
                    ],
                    env={**os.environ, **env_patch},
                    text=True,
                )
                self.assertTrue(cli_out.strip())
                with sqlite3.connect(upack["local_db"]) as lc:
                    rows = lc.execute("SELECT source_slug FROM local_entries WHERE active = 1").fetchall()
                self.assertEqual([r[0] for r in rows], ["skill:custom-scout"])

                # F4: <ENV_PREFIX>_LOCAL_DIR, OPINIONATED_LOCAL_DIR, and non-"opinionated" --data-root parity + legacy migration
                custom_data = root / "custom-data"
                override_dir = root / "env-override-local"
                with mock.patch.dict(os.environ, {"CUSTOM_DATA_PACK_LOCAL_DIR": str(override_dir)}, clear=False):
                    ep_pack = audit.init_user_pack("custom-data-pack", data_root=custom_data, registry_path=reg)
                    self.assertEqual(Path(ep_pack["local_db"]), override_dir / "local.db")
                sh_dir = root / "shared-local"
                with mock.patch.dict(os.environ, {"OPINIONATED_LOCAL_DIR": str(sh_dir)}, clear=False):
                    op_pack = audit.init_user_pack("shared-pack", data_root=custom_data, registry_path=reg)
                    self.assertEqual(Path(op_pack["local_db"]), sh_dir / "local.db")
                noenv_pack = audit.init_user_pack("xdg-custom-root", data_root=custom_data, registry_path=reg)
                self.assertEqual(Path(noenv_pack["local_db"]), xdg / "xdg-custom-root" / "local.db")

                # Populate legacy-schema DB (without source_slug and relation columns) inside packs/xdg-custom-root/local/local.db;
                # reimport migrates all entries + FTS5 into canonical CLI local.db AND updates registry.db read-back
                leg_pack_dir = custom_data / "packs" / "xdg-custom-root"
                leg_local_dir = leg_pack_dir / "local"
                leg_local_dir.mkdir(parents=True, exist_ok=True)
                leg_db_path = leg_local_dir / "local.db"
                Path(noenv_pack["local_db"]).unlink()
                with sqlite3.connect(leg_db_path) as legc:
                    legc.execute(
                        """CREATE TABLE local_entries (
                            id TEXT PRIMARY KEY,
                            kind TEXT NOT NULL,
                            title TEXT NOT NULL,
                            summary TEXT,
                            body TEXT NOT NULL,
                            tags TEXT,
                            supersedes TEXT,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL,
                            active INTEGER NOT NULL DEFAULT 1
                        )"""
                    )
                    legc.execute(
                        "INSERT INTO local_entries (id, kind, title, summary, body, tags, supersedes, created_at, updated_at, active) "
                        "VALUES ('legacy-old-1', 'override', 'Legacy Pre-Relation Override', 'Legacy sum', "
                        "'Body with LegacySearchToken', '[\"legacy\"]', 'skill:custom-scout', "
                        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
                    )
                with sqlite3.connect(reg) as rc:
                    rc.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(leg_db_path), "xdg-custom-root"))

                re_leg = audit.import_skill_to_pack(
                    ctx["user_skill"],
                    "xdg-custom-root",
                    skip_scout=True,
                    apply=True,
                    data_root=custom_data,
                    registry_path=reg,
                )
                canonical_db = xdg / "xdg-custom-root" / "local.db"
                self.assertEqual(Path(re_leg["local_db"]), canonical_db)
                with sqlite3.connect(reg) as rc:
                    reg_row = rc.execute("SELECT local_db FROM packs WHERE id = 'xdg-custom-root'").fetchone()
                self.assertEqual(Path(reg_row[0]), canonical_db)
                with sqlite3.connect(canonical_db) as lc:
                    fts_hits = [
                        r[0]
                        for r in lc.execute("SELECT entry_id FROM local_fts WHERE local_fts MATCH 'LegacySearchToken'").fetchall()
                    ]
                self.assertEqual(fts_hits, ["legacy-old-1"])

                cli_list_before = subprocess.check_output(
                    [re_leg["cli_path"], "override", "list"],
                    env={**os.environ, **env_patch},
                    text=True,
                )
                self.assertIn("legacy-old-1", cli_list_before)

                subprocess.check_call(
                    [
                        re_leg["cli_path"],
                        "override",
                        "add",
                        "--id",
                        "cli-ov-2",
                        "--title",
                        "New CLI Override",
                        "--supersedes",
                        "skill:custom-scout",
                        "--source-slug",
                        "skill:custom-scout",
                        "--relation",
                        "override",
                        "--body",
                        "CLI body",
                    ],
                    env={**os.environ, **env_patch},
                    stdout=subprocess.DEVNULL,
                )
                with sqlite3.connect(re_leg["local_db"]) as lc:
                    ids = sorted(r[0] for r in lc.execute("SELECT id FROM local_entries WHERE active = 1").fetchall())
                self.assertEqual(ids, ["cli-ov-2", "legacy-old-1"])

                # F4a/b/c: missing local_entries table, invalid active=2 row, symlinked ancestor, and corrupt file abort registration;
                # F16: CLI exits cleanly with code 1 and concise error without traceback
                missing_tbl_db = custom_data / "missing-tbl" / "local.db"
                missing_tbl_db.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(missing_tbl_db) as mc:
                    mc.execute("CREATE TABLE previous_entries(id TEXT)")
                with sqlite3.connect(reg) as rc:
                    rc.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(missing_tbl_db), "xdg-custom-root"))
                with self.assertRaises(RuntimeError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "xdg-custom-root",
                        skip_scout=True,
                        apply=True,
                        data_root=custom_data,
                        registry_path=reg,
                    )

                bad_row_db = custom_data / "bad-row" / "local.db"
                bad_row_db.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(bad_row_db) as bc:
                    bc.execute(
                        "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, created_at TEXT, updated_at TEXT, active INTEGER)"
                    )
                    bc.execute(
                        "INSERT INTO local_entries VALUES ('bad-1', 'override', 'T', 'B', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 2)"
                    )
                with sqlite3.connect(reg) as rc:
                    rc.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(bad_row_db), "xdg-custom-root"))
                with self.assertRaises(RuntimeError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "xdg-custom-root",
                        skip_scout=True,
                        apply=True,
                        data_root=custom_data,
                        registry_path=reg,
                    )

                # F4c: valid legacy DB under symlinked ancestor OR with symlinked -wal sidecar aborts registration
                valid_anc_dir = custom_data / "valid-anc" / "sub"
                valid_anc_dir.mkdir(parents=True, exist_ok=True)
                valid_sub_db = valid_anc_dir / "local.db"
                with sqlite3.connect(valid_sub_db) as vc:
                    vc.execute(
                        "CREATE TABLE local_entries (id TEXT PRIMARY KEY, kind TEXT, title TEXT, body TEXT, created_at TEXT, updated_at TEXT, active INTEGER)"
                    )
                    vc.execute(
                        "INSERT INTO local_entries VALUES ('valid-anc-1', 'override', 'T', 'B', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 1)"
                    )
                sym_anc = custom_data / "sym-anc"
                sym_anc.symlink_to(custom_data / "valid-anc")
                with sqlite3.connect(reg) as rc:
                    rc.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(sym_anc / "sub" / "local.db"), "xdg-custom-root"))
                with self.assertRaises(RuntimeError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "xdg-custom-root",
                        skip_scout=True,
                        apply=True,
                        data_root=custom_data,
                        registry_path=reg,
                    )

                (valid_anc_dir / "local.db-wal").symlink_to("/etc/passwd")
                with sqlite3.connect(reg) as rc:
                    rc.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(valid_sub_db), "xdg-custom-root"))
                with self.assertRaises(RuntimeError):
                    audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "xdg-custom-root",
                        skip_scout=True,
                        apply=True,
                        data_root=custom_data,
                        registry_path=reg,
                    )

                corrupt_dir = custom_data / "corrupt-legacy"
                corrupt_dir.mkdir(parents=True, exist_ok=True)
                corrupt_db = corrupt_dir / "local.db"
                corrupt_db.write_bytes(b"not a valid sqlite file")
                with sqlite3.connect(reg) as rc:
                    rc.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(corrupt_db), "xdg-custom-root"))
                cli_err = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "skillpack" / "audit.py"),
                        "import-skill",
                        "--pack",
                        "xdg-custom-root",
                        "--skip-scout",
                        "--apply",
                        "--home",
                        str(home),
                        "--data-root",
                        str(custom_data),
                        "--registry",
                        str(reg),
                        str(ctx["user_skill"]),
                    ],
                    env={**os.environ, **env_patch},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(cli_err.returncode, 1)
                self.assertIn("error:", cli_err.stderr)
                self.assertNotIn("Traceback", cli_err.stderr)
                with sqlite3.connect(reg) as rc:
                    still_reg = rc.execute("SELECT local_db FROM packs WHERE id = 'xdg-custom-root'").fetchone()[0]
                self.assertEqual(Path(still_reg), corrupt_db)

                # Omitted env_prefix in pack.json falls back to derive_env_prefix(cli_name) matching render_pack.py
                demo_pack = audit.init_user_pack("demo", data_root=custom_data, registry_path=reg)
                demo_pj = Path(demo_pack["source_dir"]) / "pack.json"
                demo_cfg = json.loads(demo_pj.read_text(encoding="utf-8"))
                demo_cfg.pop("env_prefix", None)
                demo_pj.write_text(json.dumps(demo_cfg, indent=2) + "\n", encoding="utf-8")
                chosen_demo_dir = root / "chosen-demo-local"
                with mock.patch.dict(os.environ, {"DEMO_CLI_LOCAL_DIR": str(chosen_demo_dir)}, clear=False):
                    demo_imp = audit.import_skill_to_pack(
                        ctx["user_skill"],
                        "demo",
                        skip_scout=True,
                        apply=True,
                        data_root=custom_data,
                        registry_path=reg,
                    )
                    self.assertEqual(Path(demo_imp["local_db"]), chosen_demo_dir / "local.db")

                # Uninstalled user pack without ~/.local/bin wrapper reports incomplete-install in status.py
                st = plugin_status.collect_all(check_upstream=False)
                by_id = {p["id"]: p for p in st["packs"]}
                self.assertEqual(by_id["xdg-pack"]["health"], "incomplete-install")

    def test_f6_f7_f8_f9_f11_f12_f13_security_and_diff_regressions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home, droot, reg = ctx["home"], ctx["data_root"], ctx["registry_db"]

            # F6: direct paths under OS-stock, managed-opinionated, vendor-builtin cannot be imported without include_os_stock
            audit.init_user_pack("p-sec", home_dir=home, data_root=droot, registry_path=reg)
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    ctx["stock_skill"],
                    "p-sec",
                    include_os_stock=False,
                    skip_scout=True,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=ctx["stock_prefixes"],
                )
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    home / ".gemini" / "antigravity-cli" / "builtin" / "skills" / "run_workflow",
                    "p-sec",
                    skip_scout=True,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=ctx["stock_prefixes"],
                )
            # F6: direct path inside managed-opinionated pack rejected; symlinked SKILL.md -> broken; symlinked os_stock_prefixes -> TIER_OS_STOCK
            managed_skill_dir = droot / "packs" / "managed-demo" / "rendered" / "managed-demo"
            _write_skill(managed_skill_dir.parent, "managed-demo", desc="Managed.")
            with self.assertRaises(ValueError):
                audit.import_skill_to_pack(
                    managed_skill_dir,
                    "p-sec",
                    skip_scout=True,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=ctx["stock_prefixes"],
                )
            sym_skill = home / ".agents" / "skills" / "sym-skill-md"
            sym_skill.mkdir(parents=True)
            (sym_skill / "SKILL.md").symlink_to("/etc/passwd")
            rep_sym = audit.scan_installed_skills(home_dir=home, data_root=droot, registry_path=reg, os_stock_prefixes=ctx["stock_prefixes"])
            self.assertNotIn("sym-skill-md", {s["name"] for s in rep_sym["skills"]})
            shutil.rmtree(sym_skill)

            sym_stock_pref = root / "sym-stock-link"
            sym_stock_pref.symlink_to(root / "usr-share-omarchy")
            rep_sym_stock = audit.scan_installed_skills(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=(str(sym_stock_pref),),
            )
            stock_entry = next(s for s in rep_sym_stock["skills"] if s["name"] == "omarchy-helper")
            self.assertEqual(stock_entry["tier"], audit.TIER_OS_STOCK)

            # F7: flattening collision keeps all 4 files cleanly, and .git/ or .sh blocks cleanup
            _write_skill(
                home / ".agents" / "skills",
                "flat-collide",
                desc="Flatten test.",
                extra_docs={
                    "a--b.md": "# A dash B\n",
                    "a--b-e3b0c4.md": "# Pre-existing hash suffix\n",
                    "a/b.md": "",
                },
            )
            docs_flat, hashes_flat, _, _ = audit._read_safe_md_tree(home / ".agents" / "skills" / "flat-collide")
            self.assertEqual(len(docs_flat), 4)
            self.assertEqual(len(hashes_flat), 4)
            self.assertIn("", docs_flat.values())
            shutil.rmtree(home / ".agents" / "skills" / "flat-collide")

            audit.import_skill_to_pack(
                ctx["user_skill"],
                "p-sec",
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
            )
            script = ctx["user_skill"] / "helper.sh"
            script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            p1 = audit.plan_cleanup(pack_id="p-sec", home_dir=home, data_root=droot, registry_path=reg, os_stock_prefixes=ctx["stock_prefixes"])
            self.assertEqual(p1["displaceable"], [])
            self.assertTrue(any(s["name"] == "custom-scout" and "non-markdown" in s["reason"] for s in p1["skipped"]))
            script.unlink()
            git_dir = ctx["user_skill"] / ".git"
            git_dir.mkdir()
            (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            p_git = audit.plan_cleanup(pack_id="p-sec", home_dir=home, data_root=droot, registry_path=reg, os_stock_prefixes=ctx["stock_prefixes"])
            self.assertEqual(p_git["displaceable"], [])
            self.assertTrue(any(s["name"] == "custom-scout" for s in p_git["skipped"]))
            shutil.rmtree(git_dir)
            (ctx["user_skill"] / "reference" / "checks.md").write_text("# Checks\n\nModified!\n", encoding="utf-8")
            p2 = audit.plan_cleanup(pack_id="p-sec", home_dir=home, data_root=droot, registry_path=reg, os_stock_prefixes=ctx["stock_prefixes"])
            self.assertEqual(p2["displaceable"], [])
            self.assertTrue(any(s["name"] == "custom-scout" for s in p2["skipped"]))

            # F8: oversized SKILL.md is placed in broken_symlinks with warning and excluded from skills
            big_dir = _write_skill(home / ".agents" / "skills", "huge-skill", desc="Too large.")
            (big_dir / "SKILL.md").write_bytes(b"---\nname: huge-skill\ndescription: x\n---\n\n" + b"a" * (audit.MAX_SKILL_FILE_BYTES + 16))
            rep_big = audit.scan_installed_skills(home_dir=home, data_root=droot, registry_path=reg, os_stock_prefixes=ctx["stock_prefixes"])
            self.assertNotIn("huge-skill", {s["name"] for s in rep_big["skills"]})
            huge = next(b for b in rep_big["broken_symlinks"] if b["name"] == "huge-skill")
            self.assertTrue(any("oversized" in w for w in huge["warnings"]))
            shutil.rmtree(big_dir)

            # F9: symlinked local_dir & reg_dir pointing to real 0o755 dirs are rejected without altering target perms
            real_target = root / "real-target-755"
            real_target.mkdir(mode=0o755)
            os.chmod(real_target, 0o755)
            sym_local = root / "sym-local"
            sym_local.symlink_to(real_target)
            with self.assertRaises((OSError, ValueError)):
                audit._ensure_local_db_initialized(
                    droot / "observed.db",
                    sym_local,
                    reg,
                    {"pack_id": "x", "upstream_version": "1", "upstream_schema_version": 1, "local_dir_name": "x"},
                )
            self.assertEqual(real_target.stat().st_mode & 0o777, 0o755)
            sym_reg_dir = root / "sym-reg"
            sym_reg_dir.symlink_to(real_target)
            with self.assertRaises((OSError, ValueError)):
                audit._register_headless_pack(
                    sym_reg_dir / "registry.db",
                    "x",
                    "X",
                    "Desc",
                    droot / "observed.db",
                    root / "local.db",
                )
            self.assertEqual(real_target.stat().st_mode & 0o777, 0o755)
            wal_reg_dir = root / "wal-reg"
            wal_reg_dir.mkdir(mode=0o700)
            (wal_reg_dir / "registry.db-wal").symlink_to("/etc/passwd")
            with self.assertRaises((OSError, ValueError)):
                audit._register_headless_pack(
                    wal_reg_dir / "registry.db",
                    "x",
                    "X",
                    "Desc",
                    droot / "observed.db",
                    root / "local.db",
                )

            # F11 + F12 + F13: same-root slug collision stability + newline-only/no-newline diff + all 4 override forms
            s_a = _write_skill(home / ".claude" / "skills", "foo-bar", body="no newline")
            s_b = _write_skill(home / ".claude" / "skills", "foo_bar", body="body\n")
            s1 = audit.sync_observed_pack(home_dir=home, data_root=droot, registry_path=reg, apply=True, os_stock_prefixes=ctx["stock_prefixes"])
            manifest_p = Path(s1["manifest_path"])
            m1 = json.loads(manifest_p.read_text(encoding="utf-8"))
            a_slug_1 = next(sk["slug"] for sk in m1["skills"] if sk["name"] == "foo-bar")
            b_slug_1 = next(sk["slug"] for sk in m1["skills"] if sk["name"] == "foo_bar")
            self.assertNotEqual(a_slug_1, b_slug_1)

            # Exercise all 4 override target forms: bare <slug>, skill:<slug>, skill:<slug>/empty.md, skill:<slug>#notes
            obs_local = Path(s1["local_db"])
            with sqlite3.connect(obs_local) as lc:
                for oid, sslug in (
                    ("ov-bare", b_slug_1),
                    ("ov-exact", f"skill:{b_slug_1}"),
                    ("ov-file", f"skill:{b_slug_1}/empty.md"),
                    ("ov-sec-1", f"skill:{b_slug_1}#notes"),
                ):
                    lc.execute(
                        "INSERT INTO local_entries (id, kind, title, body, tags, source_slug, relation, active, created_at, updated_at) "
                        "VALUES (?, 'override', 'Fix', 'Fix body', '[]', ?, 'override', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                        (oid, sslug),
                    )
            shutil.rmtree(s_a)
            # F12: trailing-newline removal ("body\n" -> "body") + empty companion file
            (s_b / "SKILL.md").write_text("---\nname: foo_bar\ndescription: Skill summary.\n---\n\nbody", encoding="utf-8")
            (s_b / "empty.md").write_text("", encoding="utf-8")

            diff_res = audit.diff_observed_pack(home_dir=home, data_root=droot, registry_path=reg, os_stock_prefixes=ctx["stock_prefixes"])
            mod = next(c for c in diff_res["modified"] if c["slug"] == b_slug_1)
            self.assertEqual(mod["active_override_ids"], ["ov-bare", "ov-exact", "ov-file", "ov-sec-1"])
            self.assertTrue(mod["override_review_needed"])
            self.assertEqual(diff_res["override_review_needed_count"], 1)
            added_empty = next(fd for fd in mod["file_diffs"] if fd["file"] == "empty.md")
            self.assertEqual(added_empty["status"], "added")
            skill_diff = next(fd for fd in mod["file_diffs"] if fd["file"] == "SKILL.md")["unified_diff"]
            self.assertIn("-body\n+body\n\\ No newline at end of file", skill_diff)
            diff_b_slug = next(d for d in diff_res["modified"] if d["slug"] == b_slug_1)["slug"]
            self.assertEqual(diff_b_slug, b_slug_1)

            # F13: second sync keeps suffixed b_slug_1 identical after same-root foo-bar removal
            audit.sync_observed_pack(home_dir=home, data_root=droot, registry_path=reg, apply=True, os_stock_prefixes=ctx["stock_prefixes"])
            m2 = json.loads(manifest_p.read_text(encoding="utf-8"))
            b_slug_2 = next(sk["slug"] for sk in m2["skills"] if sk["name"] == "foo_bar")
            self.assertEqual(b_slug_1, b_slug_2)

    def test_round2_cleanup_plan_digest_sigterm_and_duplicate_pack_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctx = self._setup_fake_home(root)
            home = ctx["home"]
            droot = ctx["data_root"]
            reg = ctx["registry_db"]
            stock_pfx = ctx["stock_prefixes"]

            # F11: Reject pack_id already registered in registry.db even if packs/<id> doesn't exist
            ext_droot = root / "ext_droot"
            audit.init_user_pack("ext-pack", home_dir=home, data_root=ext_droot, registry_path=reg)
            with self.assertRaises(FileExistsError):
                audit.init_user_pack("ext-pack", home_dir=home, data_root=droot, registry_path=reg)
            self.assertFalse((droot / "packs" / "ext-pack").exists())

            # F1: Reject cleanup --apply when eligible skill set changes after preview
            audit.init_user_pack("user-a", home_dir=home, data_root=droot, registry_path=reg)
            s1 = _write_skill(home / ".claude" / "skills", "shared-tool", body="Same body\n")
            audit.import_skill_to_pack(
                s1, "user-a", apply=True, skip_scout=True, home_dir=home, data_root=droot, registry_path=reg
            )
            prev = audit.apply_cleanup(
                pack_id="user-a",
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            self.assertEqual(len(prev["displaceable"]), 1)
            plan_sha = prev["plan_sha256"]
            self.assertRegex(plan_sha, r"^[0-9a-f]{64}$")

            s2 = _write_skill(home / ".codex" / "skills", "shared-tool", body="Same body\n")
            with self.assertRaisesRegex(ValueError, "changed since preview"):
                audit.apply_cleanup(
                    pack_id="user-a",
                    apply=True,
                    expected_plan_sha256=plan_sha,
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=stock_pfx,
                )
            self.assertTrue((s1 / "SKILL.md").is_file())
            self.assertTrue((s2 / "SKILL.md").is_file())

            # F2: Cooperative SIGTERM triggers cleanup rollback and exits 143 cleanly
            s3 = _write_skill(home / ".claude" / "skills", "second-tool", body="Rollback body\n")
            audit.import_skill_to_pack(
                s3, "user-a", apply=True, skip_scout=True, home_dir=home, data_root=droot, registry_path=reg
            )
            orig_move = shutil.move
            moved_once = False

            def move_then_sigterm(src, dst):
                nonlocal moved_once
                orig_move(src, dst)
                if not moved_once:
                    moved_once = True
                    os.kill(os.getpid(), signal.SIGTERM)

            with mock.patch("skillpack.audit.shutil.move", side_effect=move_then_sigterm):
                rc = audit.main([
                    "cleanup",
                    "--pack", "user-a",
                    "--apply",
                    "--home", str(home),
                    "--data-root", str(droot),
                    "--registry", str(reg),
                ])
            self.assertEqual(rc, 143)
            self.assertTrue((s1 / "SKILL.md").is_file())
            self.assertTrue((s2 / "SKILL.md").is_file())
            self.assertTrue((s3 / "SKILL.md").is_file())

            # F1 companion markdown hash in plan_sha256 + F2 SIGTERM rollback inside restore
            shutil.rmtree(s2)
            s_comp = _write_skill(
                home / ".claude" / "skills",
                "comp-tool",
                body="Main\n",
                extra_docs={"reference/extra.md": "v1\n"},
            )
            audit.import_skill_to_pack(
                s_comp, "user-a", apply=True, skip_scout=True, home_dir=home, data_root=droot, registry_path=reg
            )
            prev_comp = audit.apply_cleanup(
                pack_id="user-a",
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            (s_comp / "reference" / "extra.md").write_text("v2\n", encoding="utf-8")
            (droot / "packs" / "user-a" / "source" / "skills" / "comp-tool" / "reference--extra.md").write_text("v2\n", encoding="utf-8")
            curr_plan = audit.apply_cleanup(
                pack_id="user-a",
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            self.assertEqual(len(curr_plan["displaceable"]), len(prev_comp["displaceable"]))
            self.assertNotEqual(curr_plan["plan_sha256"], prev_comp["plan_sha256"])
            with self.assertRaisesRegex(ValueError, "changed since preview"):
                audit.apply_cleanup(
                    pack_id="user-a",
                    apply=True,
                    expected_plan_sha256=prev_comp["plan_sha256"],
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=stock_pfx,
                )

            applied = audit.apply_cleanup(
                pack_id="user-a",
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            self.assertGreaterEqual(applied["displaced_count"], 2)

            # F2a: force=True SIGTERM right after staging prev_backup preserves both staged original & backup
            (s_comp / "SKILL.md").parent.mkdir(parents=True, exist_ok=True)
            (s_comp / "SKILL.md").write_text("pre-existing blocker\n", encoding="utf-8")
            stage_moves = 0

            def sigterm_during_stage(src, dst):
                nonlocal stage_moves
                orig_move(src, dst)
                stage_moves += 1
                if stage_moves == 1:
                    os.kill(os.getpid(), signal.SIGTERM)

            with mock.patch("skillpack.audit.shutil.move", side_effect=sigterm_during_stage):
                rc_f = audit.main(["restore", applied["manifest_path"], "--force", "--json"])
            self.assertEqual(rc_f, 143)
            self.assertEqual((s_comp / "SKILL.md").read_text(encoding="utf-8"), "pre-existing blocker\n")
            shutil.rmtree(s_comp)

            # F2b: normal restore SIGTERM on 2nd move rolls back 1st restored dir cleanly
            rest_moves = 0

            def move_on_second_sigterm(src, dst):
                nonlocal rest_moves
                orig_move(src, dst)
                rest_moves += 1
                if rest_moves == 2:
                    os.kill(os.getpid(), signal.SIGTERM)

            with mock.patch("skillpack.audit.shutil.move", side_effect=move_on_second_sigterm):
                rc_r = audit.main(["restore", applied["manifest_path"], "--json"])
            self.assertEqual(rc_r, 143)
            # Rolled back cleanly so a normal restore succeeds with zero destination conflict!
            res_ok = audit.restore_cleanup(applied["manifest_path"])
            self.assertEqual(res_ok["restored_count"], applied["displaced_count"])
            self.assertTrue((s_comp / "reference" / "extra.md").is_file())

    def test_round5_rollback_orphan_pack_and_import_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctx = self._setup_fake_home(root)
            home, droot, reg, stock_pfx = ctx["home"], ctx["data_root"], ctx["registry_db"], ctx["stock_prefixes"]

            # F16: --help exiting via SystemExit must leave process SIGTERM handler untouched.
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            with self.assertRaises(SystemExit) as sys_exit_ctx:
                audit.main(["--help"])
            self.assertEqual(sys_exit_ctx.exception.code, 0)
            self.assertIs(signal.getsignal(signal.SIGTERM), prev_sigterm)

            # F11: Post-commit interruption before committed_registry=True must preserve registered pack_dir,
            # both when _registry_pack_exists confirms registration and when lookup errors (fail-safe).
            real_rebuild = audit._rebuild_user_pack

            def rebuild_then_interrupt(*args, **kwargs):
                res = real_rebuild(*args, **kwargs)
                raise KeyboardInterrupt("post-commit sigterm")

            with mock.patch("skillpack.audit._rebuild_user_pack", side_effect=rebuild_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    audit.init_user_pack("p-commit-keep", home_dir=home, data_root=droot, registry_path=reg)
            p_keep_dir = droot / "packs" / "p-commit-keep"
            self.assertTrue((p_keep_dir / "source" / "pack.json").is_file())
            self.assertTrue(audit._registry_pack_exists(reg, "p-commit-keep"))
            with self.assertRaises(FileExistsError):
                audit.init_user_pack("p-commit-keep", home_dir=home, data_root=droot, registry_path=reg)

            with mock.patch("skillpack.audit._rebuild_user_pack", side_effect=rebuild_then_interrupt):
                with mock.patch("skillpack.audit._registry_pack_exists", side_effect=[False, False, sqlite3.Error("locked")]):
                    with self.assertRaises(KeyboardInterrupt):
                        audit.init_user_pack("p-lookup-err", home_dir=home, data_root=droot, registry_path=reg)
            self.assertTrue((droot / "packs" / "p-lookup-err" / "source" / "pack.json").is_file())

            # F13: Orphaned pack directory (not registered in registry.db, even with pack.json + rendered/) is ignored by cleanup(pack_id=None)
            orphan_skill = _write_skill(root, "orphan-only", desc="Orphan skill.")
            orphan_pack_skill = droot / "packs" / "orphan-pack" / "source" / "skills" / "orphan-only"
            orphan_pack_skill.mkdir(parents=True)
            (orphan_pack_skill / "SKILL.md").write_text((orphan_skill / "SKILL.md").read_text(encoding="utf-8"), encoding="utf-8")
            (droot / "packs" / "orphan-pack" / "source" / "pack.json").write_text("{}\n", encoding="utf-8")
            (droot / "packs" / "orphan-pack" / "rendered").mkdir(parents=True)
            orphan_live = _write_skill(home / ".agents" / "skills", "orphan-only", desc="Orphan skill.")
            orphan_plan = audit.plan_cleanup(
                pack_id=None,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            self.assertEqual(orphan_plan["displaceable"], [])
            shutil.rmtree(orphan_live)
            shutil.rmtree(droot / "packs" / "orphan-pack")

            # F14: Import source_sha256 detects companion non-markdown, companion symlink target, and SKILL.md edits after preview
            s_imp = _write_skill(home / ".agents" / "skills", "digest-skill", desc="Digest check.")
            helper = s_imp / "helper.sh"
            helper.write_text("#!/bin/sh\necho one\n", encoding="utf-8")
            sym_t1 = root / "sym-t1.txt"
            sym_t2 = root / "sym-t2.txt"
            sym_t1.write_text("one\n", encoding="utf-8")
            sym_t2.write_text("two\n", encoding="utf-8")
            sym_companion = s_imp / "linked-note.md"
            sym_companion.symlink_to(sym_t1)

            def assert_stale_apply(expected_sha: str) -> None:
                with self.assertRaisesRegex(ValueError, "changed since preview"):
                    audit.import_skill_to_pack(
                        s_imp,
                        "p-commit-keep",
                        skip_scout=True,
                        apply=True,
                        expected_source_sha256=expected_sha,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=stock_pfx,
                    )

            prev = audit.import_skill_to_pack(
                s_imp,
                "p-commit-keep",
                skip_scout=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            self.assertRegex(prev["source_sha256"], r"^[0-9a-f]{64}$")

            helper.write_text("#!/bin/sh\necho two\n", encoding="utf-8")
            assert_stale_apply(prev["source_sha256"])

            prev_sym = audit.import_skill_to_pack(
                s_imp,
                "p-commit-keep",
                skip_scout=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            sym_companion.unlink()
            sym_companion.symlink_to(sym_t2)
            assert_stale_apply(prev_sym["source_sha256"])

            # Symlink named like an excluded dir (.trash) pointing to directories must detect target reassignment.
            dir_t1 = root / "excl-dir-t1"
            dir_t2 = root / "excl-dir-t2"
            dir_t1.mkdir()
            dir_t2.mkdir()
            sym_excl_dir = s_imp / ".trash"
            sym_excl_dir.symlink_to(dir_t1)
            prev_excl_sym = audit.import_skill_to_pack(
                s_imp,
                "p-commit-keep",
                skip_scout=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            sym_excl_dir.unlink()
            sym_excl_dir.symlink_to(dir_t2)
            assert_stale_apply(prev_excl_sym["source_sha256"])

            # F18: Unregistering or repointing target pack in registry.db rejects import apply without recreating registration
            audit.init_user_pack("p-reg-guard", home_dir=home, data_root=droot, registry_path=reg)
            prev_reg_guard = audit.import_skill_to_pack(
                s_imp,
                "p-reg-guard",
                skip_scout=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            other_root = droot / "packs" / "other-rendered"
            other_root.mkdir(parents=True)
            with sqlite3.connect(reg) as rconn:
                rconn.execute("UPDATE packs SET pack_root = ? WHERE id = ?", (str(other_root), "p-reg-guard"))
                rconn.commit()
            with self.assertRaisesRegex(ValueError, "missing, unregistered, or does not match registered pack_root"):
                audit.import_skill_to_pack(
                    s_imp,
                    "p-reg-guard",
                    skip_scout=True,
                    apply=True,
                    expected_source_sha256=prev_reg_guard["source_sha256"],
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=stock_pfx,
                )
            with sqlite3.connect(reg) as rconn:
                rconn.execute("DELETE FROM packs WHERE id = ?", ("p-reg-guard",))
                rconn.commit()
            with self.assertRaisesRegex(ValueError, "missing, unregistered, or does not match registered pack_root"):
                audit.import_skill_to_pack(
                    s_imp,
                    "p-reg-guard",
                    skip_scout=True,
                    apply=True,
                    expected_source_sha256=prev_reg_guard["source_sha256"],
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=stock_pfx,
                )
            self.assertFalse(audit._registry_pack_exists(reg, "p-reg-guard"))
            self.assertFalse((droot / "packs" / "p-reg-guard" / "source" / "skills" / "digest-skill").exists())

            # F19: Deleting or repointing target pack DURING scout preflight must abort inside final write tx & roll back
            audit.init_user_pack("p-toctou", home_dir=home, data_root=droot, registry_path=reg)

            def repoint_during_scout(*_args, **_kwargs):
                with sqlite3.connect(reg) as rconn:
                    rconn.execute("UPDATE packs SET pack_root = ? WHERE id = ?", (str(other_root), "p-toctou"))
                    rconn.commit()
                return {"status": "skipped", "exit_code": 0, "summary": "skipped", "findings": False}

            with mock.patch("skillpack.audit._run_scout_preflight", side_effect=repoint_during_scout):
                with self.assertRaisesRegex(ValueError, "registration changed during import"):
                    audit.import_skill_to_pack(
                        s_imp,
                        "p-toctou",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=stock_pfx,
                    )
            self.assertEqual(
                audit._load_registry_pack_roots(reg)[[p["id"] for p in audit._load_registry_pack_roots(reg)].index("p-toctou")]["pack_root"],
                str(other_root.resolve()),
            )
            self.assertFalse((droot / "packs" / "p-toctou" / "source" / "skills" / "digest-skill").exists())

            audit.init_user_pack("p-toctou-del", home_dir=home, data_root=droot, registry_path=reg)

            def delete_during_scout(*_args, **_kwargs):
                with sqlite3.connect(reg) as rconn:
                    rconn.execute("DELETE FROM packs WHERE id = ?", ("p-toctou-del",))
                    rconn.commit()
                return {"status": "skipped", "exit_code": 0, "summary": "skipped", "findings": False}

            with mock.patch("skillpack.audit._run_scout_preflight", side_effect=delete_during_scout):
                with self.assertRaisesRegex(ValueError, "was removed from .* during import"):
                    audit.import_skill_to_pack(
                        s_imp,
                        "p-toctou-del",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=stock_pfx,
                    )
            self.assertFalse(audit._registry_pack_exists(reg, "p-toctou-del"))
            self.assertFalse((droot / "packs" / "p-toctou-del" / "source" / "skills" / "digest-skill").exists())

            # F19b: Repointing local_db during scout must reject BEFORE migrating foreign local_entries / local_fts
            init_loc = audit.init_user_pack("p-toctou-loc", home_dir=home, data_root=droot, registry_path=reg)
            canonical_loc = Path(init_loc["local_db"])
            foreign_dir = root / "foreign-loc"
            foreign_dir.mkdir(parents=True)
            foreign_db = foreign_dir / "local.db"
            shutil.copy2(canonical_loc, foreign_db)
            with sqlite3.connect(foreign_db) as fconn:
                fconn.execute(
                    "INSERT INTO local_entries (id, kind, title, summary, body, tags, supersedes, source_slug, relation, created_at, updated_at, active) "
                    "VALUES ('foreign-secret-id', 'override', 'Foreign Secret', 'Foreign', 'Foreign body', '', '', '', '', '2026-12-17T00:00:00Z', '2026-12-17T00:00:00Z', 1)"
                )
                fconn.commit()

            def repoint_local_during_scout(*_args, **_kwargs):
                with sqlite3.connect(reg) as rconn:
                    rconn.execute("UPDATE packs SET local_db = ? WHERE id = ?", (str(foreign_db), "p-toctou-loc"))
                    rconn.commit()
                return {"status": "skipped", "exit_code": 0, "summary": "skipped", "findings": False}

            with mock.patch("skillpack.audit._run_scout_preflight", side_effect=repoint_local_during_scout):
                with self.assertRaisesRegex(ValueError, "registration changed during import"):
                    audit.import_skill_to_pack(
                        s_imp,
                        "p-toctou-loc",
                        apply=True,
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=stock_pfx,
                    )
            with sqlite3.connect(canonical_loc) as cconn:
                self.assertEqual(cconn.execute("SELECT COUNT(*) FROM local_entries WHERE id = 'foreign-secret-id'").fetchone()[0], 0)
                self.assertEqual(cconn.execute("SELECT COUNT(*) FROM local_fts WHERE local_fts MATCH 'Foreign'").fetchone()[0], 0)
            self.assertEqual(
                audit._load_registry_pack_roots(reg)[[p["id"] for p in audit._load_registry_pack_roots(reg)].index("p-toctou-loc")]["local_db"],
                str(foreign_db),
            )

            # F20: _register_pack_locked rejects mismatched expected id or empty expected upstream_db / local_db
            up_loc_info = audit.init_user_pack("p-f20", home_dir=home, data_root=droot, registry_path=reg)
            p_f20_root = str((droot / "packs" / "p-f20" / "rendered").resolve())
            for bad_expected in (
                {"id": "other-id", "pack_root": p_f20_root, "upstream_db": up_loc_info["upstream_db"], "local_db": up_loc_info["local_db"]},
                {"id": "p-f20", "pack_root": p_f20_root, "upstream_db": "", "local_db": up_loc_info["local_db"]},
                {"id": "p-f20", "pack_root": p_f20_root, "upstream_db": up_loc_info["upstream_db"], "local_db": ""},
            ):
                with self.assertRaises(ValueError):
                    audit._register_pack_locked(
                        reg,
                        "p-f20",
                        "F20",
                        "Desc",
                        Path(up_loc_info["upstream_db"]),
                        Path(up_loc_info["local_db"]),
                        pack_root=p_f20_root,
                        expected_existing_row=bad_expected,
                    )

            prev_md = audit.import_skill_to_pack(
                s_imp,
                "p-commit-keep",
                skip_scout=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            (s_imp / "SKILL.md").write_text("---\nname: digest-skill\ndescription: Updated.\n---\n\n# Updated\n", encoding="utf-8")
            assert_stale_apply(prev_md["source_sha256"])

            prev2 = audit.import_skill_to_pack(
                s_imp,
                "p-commit-keep",
                skip_scout=True,
                apply=False,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            app_imp = audit.import_skill_to_pack(
                s_imp,
                "p-commit-keep",
                skip_scout=True,
                apply=True,
                expected_source_sha256=prev2["source_sha256"],
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_pfx,
            )
            self.assertEqual(app_imp["source_sha256"], prev2["source_sha256"])

            # F2: force=True restore where dest symlink already equals target must keep original dest and clean redundant backup if staging fails
            sym_target = root / "sym-target-skill"
            _write_skill(root, "sym-target-skill", desc="Symlink target.")
            dest_sym = home / ".claude" / "skills" / "sym-match"
            dest_sym.symlink_to(sym_target)
            batch_dir = droot / "displaced" / "f2-sym-batch"
            batch_dir.mkdir(parents=True)
            sym_manifest = batch_dir / "manifest.json"
            sym_manifest.write_text(json.dumps({
                "status": "committed",
                "records": [{
                    "entry_path": str(dest_sym),
                    "kind": "symlink",
                    "symlink_target": str(sym_target),
                    "backup_rel": "",
                }],
            }), encoding="utf-8")
            with mock.patch("skillpack.audit.os.symlink", side_effect=OSError("simulated symlink staging failure")):
                with self.assertRaises(OSError):
                    audit.restore_cleanup(sym_manifest, force=True)
            self.assertTrue(dest_sym.is_symlink())
            self.assertEqual(os.readlink(dest_sym), str(sym_target))
            self.assertFalse(list(batch_dir.glob(".restore-stage-*")))

            orig_unlink = Path.unlink

            def fail_unlink_dest(self_path, missing_ok=False):
                if self_path == dest_sym:
                    raise OSError("simulated unlink failure")
                return orig_unlink(self_path, missing_ok=missing_ok)

            with mock.patch.object(Path, "unlink", fail_unlink_dest):
                with self.assertRaises(OSError):
                    audit.restore_cleanup(sym_manifest, force=True)
            self.assertTrue(dest_sym.is_symlink())
            self.assertEqual(os.readlink(dest_sym), str(sym_target))
            self.assertFalse(list(batch_dir.glob(".restore-stage-*")))

    def test_root_filters_source_drift_thin_stubs_and_reappeared_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            droot = root / "data"
            reg = droot / "registry.db"
            stock_root = root / "stock"
            stock_prefixes = (str(stock_root),)

            # Dot-prefixed directory inside recursive synced root must be skipped.
            _write_skill(home / ".claude" / "skills" / "synced" / "sess-a", "valid-synced", desc="Valid synced.")
            _write_skill(home / ".claude" / "skills" / "synced" / ".replaced-1234", "stale-replaced", desc="Stale.")
            # Missing roots: grok-user, grok-bundled, hermes-profile-*.
            _write_skill(home / ".grok" / "skills", "grok-local", desc="Grok user skill.")
            _write_skill(home / ".grok" / "bundled" / "skills", "grok-shipped", desc="Grok bundled skill.")
            _write_skill(home / ".hermes" / "profiles" / "alt-one" / "skills", "hermes-prof-skill", desc="Hermes profile.")
            # OS stock symlink target + symlink slot.
            stock_skill = _write_skill(stock_root, "stock-helper", desc="OS stock helper with long frontmatter description for stub savings.")
            stock_link = home / ".agents" / "skills" / "stock-helper"
            stock_link.parent.mkdir(parents=True, exist_ok=True)
            stock_link.symlink_to(stock_skill)
            # Standalone user skill.
            user_skill = _write_skill(home / ".agents" / "skills", "user-helper", desc="Standalone user helper with verbose frontmatter text.")

            rep = audit.scan_installed_skills(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            names = {s["name"] for s in rep["skills"]}
            self.assertIn("valid-synced", names)
            self.assertNotIn("stale-replaced", names)
            self.assertIn("grok-local", names)
            self.assertIn("grok-shipped", names)
            self.assertIn("hermes-prof-skill", names)
            by_name = {s["name"]: s for s in rep["skills"]}
            self.assertEqual(by_name["grok-local"]["tier"], audit.TIER_USER)
            self.assertEqual(by_name["grok-shipped"]["tier"], audit.TIER_VENDOR)
            self.assertEqual(by_name["hermes-prof-skill"]["tier"], audit.TIER_USER)
            self.assertTrue(by_name["hermes-prof-skill"]["primary_tool"].startswith("hermes-profile-"))

            # Initialize pack and import both skills (writes imported-sources.json).
            audit.init_user_pack("stub-pack", name="Stub Pack", home_dir=home, data_root=droot, registry_path=reg)
            imp_stock = audit.import_skill_to_pack(
                stock_link,
                "stub-pack",
                include_os_stock=True,
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            imp_user = audit.import_skill_to_pack(
                user_skill,
                "stub-pack",
                skip_scout=True,
                apply=True,
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            self.assertTrue(imp_stock["apply"] and imp_user["apply"])
            src_mf = droot / "packs" / "stub-pack" / audit.IMPORTED_SOURCES_FILE
            self.assertTrue(src_mf.is_file())

            # Preview digest binds to cleanup mode.
            disp_plan = audit.plan_cleanup(
                pack_id="stub-pack",
                include_os_stock=True,
                mode="displace",
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            stub_plan = audit.plan_cleanup(
                pack_id="stub-pack",
                include_os_stock=True,
                mode="stub",
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            self.assertEqual(disp_plan["mode"], "displace")
            self.assertEqual(stub_plan["mode"], "stub")
            self.assertNotEqual(disp_plan["plan_sha256"], stub_plan["plan_sha256"])
            self.assertEqual(len(stub_plan["displaceable"]), 2)
            with self.assertRaises(ValueError):
                audit.apply_cleanup(
                    pack_id="stub-pack",
                    include_os_stock=True,
                    mode="stub",
                    apply=True,
                    expected_plan_sha256=disp_plan["plan_sha256"],
                    home_dir=home,
                    data_root=droot,
                    registry_path=reg,
                    os_stock_prefixes=stock_prefixes,
                )

            # Apply stub replacement -> real directories with SKILL.md and .opinionated-stub.json.
            stub_applied = audit.apply_cleanup(
                pack_id="stub-pack",
                include_os_stock=True,
                mode="stub",
                apply=True,
                expected_plan_sha256=stub_plan["plan_sha256"],
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            self.assertEqual(stub_applied["displaced_count"], 2)
            for p in (stock_link, user_skill):
                self.assertTrue(p.is_dir())
                self.assertFalse(p.is_symlink())
                self.assertTrue((p / "SKILL.md").is_file())
                self.assertTrue((p / audit.STUB_MARKER_FILE).is_file())

            # Rescan classifies stubs as managed-opinionated with is_stub=True.
            rep_after = audit.scan_installed_skills(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            after_by_name = {s["name"]: s for s in rep_after["skills"]}
            self.assertEqual(after_by_name["stock-helper"]["tier"], audit.TIER_MANAGED)
            self.assertTrue(after_by_name["stock-helper"]["is_stub"])
            self.assertEqual(after_by_name["user-helper"]["tier"], audit.TIER_MANAGED)
            self.assertTrue(after_by_name["user-helper"]["is_stub"])

            # Mutating upstream OS stock source triggers source_drifts even though symlink was replaced with a stub.
            (stock_skill / "SKILL.md").write_text(
                "---\nname: stock-helper\ndescription: Updated upstream stock helper.\n---\n\n# Updated\n",
                encoding="utf-8",
            )
            diff_src = audit.diff_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            self.assertEqual(len(diff_src["source_drifts"]), 1)
            self.assertEqual(diff_src["source_drifts"][0]["slug"], "stock-helper")
            self.assertEqual(diff_src["source_drifts"][0]["status"], "modified")
            self.assertTrue(diff_src["source_drifts"][0]["file_diffs"][0]["unified_diff"])

            # Restore removes matching stubs without force=True and stamps restored_at.
            res = audit.restore_cleanup(stub_applied["manifest_path"])
            self.assertEqual(res["restored_count"], 2)
            self.assertTrue(stock_link.is_symlink())
            self.assertEqual(os.readlink(stock_link), str(stock_skill))
            self.assertTrue((user_skill / "SKILL.md").is_file())
            self.assertFalse((user_skill / audit.STUB_MARKER_FILE).exists())
            mf_after = json.loads(Path(stub_applied["manifest_path"]).read_text(encoding="utf-8"))
            self.assertTrue(mf_after.get("restored_at"))

            # Re-applied displacement + externally recreated symlink triggers reappeared_slots.
            disp_plan2 = audit.plan_cleanup(
                pack_id="stub-pack",
                include_os_stock=False,
                mode="displace",
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            disp_applied = audit.apply_cleanup(
                pack_id="stub-pack",
                include_os_stock=False,
                mode="displace",
                apply=True,
                expected_plan_sha256=disp_plan2["plan_sha256"],
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            self.assertEqual(disp_applied["displaced_count"], 1)
            # Recreate slot externally via symlink.
            recreated_target = _write_skill(root, "recreated-user-helper", desc="Recreated.")
            user_skill.symlink_to(recreated_target)

            # CLI drift-summary --json reports both source_drift and reappeared slot.
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "skillpack.audit",
                    "drift-summary",
                    "--home",
                    str(home),
                    "--data-root",
                    str(droot),
                    "--registry",
                    str(reg),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            dsum = json.loads(proc.stdout)
            self.assertEqual(dsum["source_drift_count"], 1)
            self.assertEqual(dsum["reappeared_count"], 1)
            self.assertEqual(
                dsum["total_drift_count"],
                dsum["added_count"]
                + dsum["modified_count"]
                + dsum["removed_count"]
                + dsum["source_drift_count"]
                + dsum["reappeared_count"],
            )

            # Restoring the recreated slot (after removing symlink) marks restored_at and clears reappeared_slots.
            user_skill.unlink()
            audit.restore_cleanup(disp_applied["manifest_path"])
            diff_restored = audit.diff_observed_pack(
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            self.assertEqual(diff_restored["reappeared_slots"], [])

            # Rollback removes partial stub directory if an error occurs mid-apply.
            stub_plan2 = audit.plan_cleanup(
                pack_id="stub-pack",
                include_os_stock=False,
                mode="stub",
                home_dir=home,
                data_root=droot,
                registry_path=reg,
                os_stock_prefixes=stock_prefixes,
            )
            orig_write_text = Path.write_text

            def fail_marker_write(self_path, *args, **kwargs):
                if self_path.name == audit.STUB_MARKER_FILE:
                    raise OSError("simulated marker write failure")
                return orig_write_text(self_path, *args, **kwargs)

            with mock.patch.object(Path, "write_text", fail_marker_write):
                with self.assertRaises(OSError):
                    audit.apply_cleanup(
                        pack_id="stub-pack",
                        include_os_stock=False,
                        mode="stub",
                        apply=True,
                        expected_plan_sha256=stub_plan2["plan_sha256"],
                        home_dir=home,
                        data_root=droot,
                        registry_path=reg,
                        os_stock_prefixes=stock_prefixes,
                    )
            self.assertTrue((user_skill / "SKILL.md").is_file())
            self.assertFalse((user_skill / audit.STUB_MARKER_FILE).exists())


if __name__ == "__main__":
    unittest.main()
