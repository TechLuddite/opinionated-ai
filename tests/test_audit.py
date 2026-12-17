"""Unit and CLI tests for skillpack.audit (4-tier audit, observed mirror, drift diff, import, cleanup)."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from skillpack import audit  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
