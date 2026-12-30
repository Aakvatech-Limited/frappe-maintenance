import importlib.util
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("mass_pr", ROOT / "scripts/mass_pr.py")
mass_pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mass_pr)

CONFIG = ROOT / "configs/migrate-backport-callers.json"


class BranchSelectionTests(unittest.TestCase):
    def test_actual_backport_campaign_includes_hotfix_branches(self):
        cfg = mass_pr.load_config(CONFIG)
        for branch in ("version-15-hotfix", "version-16-hotfix", "version-17-hotfix", "version-100-hotfix"):
            with self.subTest(branch=branch):
                self.assertTrue(mass_pr.branch_matches_config(branch, "version-16-hotfix", cfg))
        for branch in ("feature/fix", "version-15", "version-16", "version-17", "main"):
            self.assertFalse(mass_pr.branch_matches_config(branch, "version-16-hotfix", cfg))

    def test_missing_empty_and_null_exclusions_do_not_exclude(self):
        cfg = {"branch_include_regex": r"^version-\d+$", "include_default_branch": True}
        for extra in ({}, {"branch_exclude_regex": ""}, {"branch_exclude_regex": None}):
            with self.subTest(extra=extra):
                self.assertTrue(mass_pr.branch_matches_config("version-16", "main", cfg | extra))
                self.assertTrue(mass_pr.branch_matches_config("main", "main", cfg | extra))
                self.assertFalse(mass_pr.branch_matches_config("feature/fix", "main", cfg | extra))

    def test_explicit_exclusion_still_overrides_default_and_include(self):
        cfg = {
            "branch_include_regex": r"^version-\d+$",
            "branch_exclude_regex": r"^(main|version-15)$",
            "include_default_branch": True,
        }
        self.assertFalse(mass_pr.branch_matches_config("main", "main", cfg))
        self.assertFalse(mass_pr.branch_matches_config("version-15", "main", cfg))
        self.assertTrue(mass_pr.branch_matches_config("version-16", "main", cfg))


class CampaignSummaryTests(unittest.TestCase):
    def run_campaign(self, cfg, branches, paths, changes, dry_run=True, work_branch_exists=False):
        args = ["mass_pr.py", str(CONFIG), "--repository", "PropMS"]
        if dry_run:
            args.append("--dry-run")
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp:
            summary = Path(temp) / "summary.md"
            with (
                patch("sys.argv", args),
                patch.dict("os.environ", {"GH_TOKEN": "test", "GITHUB_STEP_SUMMARY": str(summary)}),
                patch.object(mass_pr, "load_config", return_value=cfg),
                patch.object(mass_pr, "check_workflow_source"),
                patch.object(mass_pr, "list_repositories", return_value=[
                    {"name": "PropMS", "default_branch": "version-16-hotfix"},
                    {"name": "OtherApp", "default_branch": "version-16-hotfix"},
                ]),
                patch.object(mass_pr, "list_branches", return_value=branches) as discover,
                patch.object(mass_pr, "tree_paths", side_effect=lambda repo, branch: paths.get(branch, [])),
                patch.object(mass_pr, "branch_exists", return_value=work_branch_exists),
                patch.object(mass_pr, "get_ref_sha", return_value="base-sha"),
                patch.object(mass_pr, "create_branch") as create,
                patch.object(mass_pr, "apply_files", side_effect=changes) as apply,
                patch.object(mass_pr, "ensure_pr") as pr,
                redirect_stdout(out),
            ):
                self.assertEqual(mass_pr.main(), 0)
            return out.getvalue(), summary.read_text(), discover, create, apply, pr

    def test_dry_run_summary_and_empty_repository_exclusion(self):
        cfg = mass_pr.load_config(CONFIG) | {"repository_exclude_regex": ""}
        branches = ["version-15-hotfix", "version-15", "version-16-hotfix", "version-16", "version-13-hotfix", "version-12", "feature/fix"]
        paths = {"version-15-hotfix": ["propms/hooks.py"], "version-16-hotfix": ["propms/hooks.py"]}
        out, summary, discover, create, apply, pr = self.run_campaign(cfg, branches, paths, [2, 0])
        discover.assert_called_once_with("Aakvatech-Limited/PropMS")
        create.assert_not_called()
        self.assertEqual(apply.call_count, 2)
        self.assertTrue(all(call.args[-1] for call in apply.call_args_list))
        pr.assert_called_once_with(
            "Aakvatech-Limited/PropMS", "PropMS", "version-15-hotfix",
            "automation-central-backport-caller-version-15-hotfix", cfg, True,
            backport_label="backport-to-version-15",
        )
        expected = {
            "Branches discovered": 7,
            "Branches excluded by filters": 4,
            "Branches skipped by required paths": 1,
            "Branches eligible": 2,
            "Branches processed": 2,
            "Branches with file changes": 1,
            "Branches without file changes": 1,
        }
        self.assertIn("Branch summary for Aakvatech-Limited/PropMS", out)
        self.assertIn("Branch processing summary (dry run)", out)
        for label, count in expected.items():
            self.assertIn(f"{label}: {count}", out)
            self.assertIn(f"| {label} | {count} |", summary)
        self.assertNotIn("::warning::", out)

    def test_live_summary_counts_completed_changes(self):
        cfg = mass_pr.load_config(CONFIG)
        out, summary, _, create, apply, pr = self.run_campaign(
            cfg, ["version-16-hotfix", "version-16"], {"version-16-hotfix": ["propms/hooks.py"]}, [2], dry_run=False,
        )
        create.assert_called_once_with(
            "Aakvatech-Limited/PropMS", "automation-central-backport-caller-version-16-hotfix", "base-sha",
        )
        self.assertFalse(apply.call_args.args[-1])
        self.assertFalse(pr.call_args.args[-1])
        self.assertEqual(pr.call_args.kwargs["backport_label"], "backport-to-version-16")
        self.assertIn("Branch processing summary (live run)", out)
        self.assertIn("| Branches processed | 1 |", summary)
        self.assertIn("| Branches with file changes | 1 |", summary)

    def test_propms_inventory_only_rolls_out_hotfix_branches(self):
        cfg = mass_pr.load_config(CONFIG)
        branches = [
            "version-12", "version-13-hotfix", "version-14",
            "version-15-hotfix", "version-15", "version-16-hotfix", "version-16",
        ]
        paths = {branch: ["propms/hooks.py"] for branch in branches}
        out, summary, _, create, apply, pr = self.run_campaign(cfg, branches, paths, [2, 2, 2])
        create.assert_not_called()
        self.assertEqual([call.args[2] for call in apply.call_args_list],
                         ["version-13-hotfix", "version-15-hotfix", "version-16-hotfix"])
        self.assertEqual([call.kwargs["backport_label"] for call in pr.call_args_list],
                         [None, "backport-to-version-15", "backport-to-version-16"])
        self.assertIn("No release branch version-13", out)
        self.assertIn("| Branches eligible | 3 |", summary)

    def test_no_file_changes_repairs_existing_rollout_pr_label(self):
        cfg = mass_pr.load_config(CONFIG)
        _, _, _, create, _, pr = self.run_campaign(
            cfg, ["version-17-hotfix", "version-17"],
            {"version-17-hotfix": ["propms/hooks.py"]}, [0], work_branch_exists=True,
        )
        create.assert_not_called()
        pr.assert_called_once_with(
            "Aakvatech-Limited/PropMS", "PropMS", "version-17-hotfix",
            "automation-central-backport-caller-version-17-hotfix", cfg, True,
            backport_label="backport-to-version-17", create_if_missing=False,
        )

    def test_zero_eligible_branches_warn_without_mutation(self):
        cfg = mass_pr.load_config(CONFIG) | {"branch_exclude_regex": ".*"}
        out, summary, _, create, apply, pr = self.run_campaign(cfg, ["version-16-hotfix"], {}, [])
        create.assert_not_called()
        apply.assert_not_called()
        pr.assert_not_called()
        self.assertIn("::warning::No eligible branches found", out)
        self.assertIn("| Branches excluded by filters | 1 |", summary)
        self.assertIn("| Branches processed | 0 |", summary)
        self.assertIn("**Warning:** No eligible branches found", summary)

    def test_explicit_repository_exclusion_still_applies(self):
        cfg = mass_pr.load_config(CONFIG) | {"repository_exclude_regex": "^PropMS$"}
        out, summary, discover, create, apply, pr = self.run_campaign(cfg, [], {}, [])
        discover.assert_not_called()
        create.assert_not_called()
        apply.assert_not_called()
        pr.assert_not_called()
        self.assertIn("repository excluded by configuration", out)
        self.assertIn("| Branches discovered | 0 |", summary)


if __name__ == "__main__":
    unittest.main()
