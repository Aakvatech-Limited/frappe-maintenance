import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("mass_pr_hotfix", ROOT / "scripts/mass_pr.py")
mass_pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mass_pr)
CFG = mass_pr.load_config(ROOT / "configs/migrate-backport-callers.json")
REPO = "Aakvatech-Limited/PropMS"
LABEL = "backport-to-version-17"


class HotfixPolicyTests(unittest.TestCase):
    def test_general_version_campaigns_use_hotfix_first(self):
        for name in ("migrate-backport-callers", "migrate-reusable-workflows", "onboard-central-ci", "frappe-maintenance"):
            with self.subTest(campaign=name):
                cfg = mass_pr.load_config(ROOT / "configs" / (name + ".json"))
                self.assertTrue(cfg["hotfix_first"])
                for branch in ("version-15-hotfix", "version-17-hotfix", "version-100-hotfix"):
                    self.assertTrue(mass_pr.branch_matches_config(branch, "version-17", cfg))
                for branch in ("version-17", "main", "version-17-test", "feature/fix"):
                    self.assertFalse(mass_pr.branch_matches_config(branch, branch, cfg))

    def test_central_onboarding_removes_signal_and_requires_modern_packaging(self):
        cfg = mass_pr.load_config(ROOT / "configs/onboard-central-ci.json")
        self.assertIn({"target": ".github/workflows/pr-label-signal.yml", "mode": "delete"}, cfg["files"])
        for paths, expected in ((["propms/hooks.py"], False), (["propms/hooks.py", "pyproject.toml"], True)):
            self.assertEqual(mass_pr.path_requirements_match(paths, cfg["required_paths"],
                                                            cfg["required_paths_mode"])[0], expected)

    def test_hotfix_guard_and_explicit_exclusion(self):
        cfg = CFG | {"branch_include_regex": ".*", "branch_exclude_regex": "^version-13-hotfix$"}
        self.assertFalse(mass_pr.branch_matches_config("version-13-hotfix", "version-13-hotfix", cfg))
        self.assertFalse(mass_pr.branch_matches_config("version-17", "version-17", cfg))
        self.assertTrue(mass_pr.branch_matches_config("version-17-hotfix", "version-17", cfg))

    def test_validation_rejects_invalid_or_conflicting_policy(self):
        for extra in ({"hotfix_first": "true"}, {"default_branch_only": True}, {"include_default_branch": True}):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                p = Path(tmp) / "config.json"
                p.write_text(json.dumps(CFG | extra))
                with self.assertRaisesRegex(ValueError, "hotfix_first"):
                    mass_pr.load_config(p)

    def test_future_version_labels_require_existing_release_branch(self):
        for version in (15, 16, 17, 100):
            hotfix, release = f"version-{version}-hotfix", f"version-{version}"
            self.assertEqual(mass_pr.backport_label_for_branch(hotfix, [hotfix, release], CFG), f"backport-to-{release}")
        with redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(mass_pr.backport_label_for_branch("version-17-hotfix", ["version-17-hotfix"], CFG))
        self.assertIn("No release branch version-17", out.getvalue())
        self.assertIsNone(mass_pr.backport_label_for_branch("version-17-hotfix", ["version-17"], CFG | {"hotfix_first": False}))
        self.assertIsNone(mass_pr.backport_label_for_branch("version-17", ["version-17"], CFG))

    def test_branch_discovery_handles_multiple_api_pages(self):
        with patch.object(mass_pr, "gh_text", return_value="version-17-hotfix\nversion-17") as gh:
            self.assertEqual(mass_pr.list_branches(REPO), ["version-17-hotfix", "version-17"])
            self.assertIn("--paginate", gh.call_args.args[0])
            self.assertEqual(gh.call_args.args[0][-2:], ["--jq", ".[].name"])


class LabelTests(unittest.TestCase):
    def ensure(self, dry_run=False, create_if_missing=True):
        return mass_pr.ensure_pr(REPO, "PropMS", "version-17-hotfix", "automation-version-17-hotfix",
                                 CFG, dry_run, backport_label=LABEL, create_if_missing=create_if_missing)

    def test_new_pr_has_backport_label_before_merge(self):
        with patch.object(mass_pr, "gh_json", return_value=[]), patch.object(mass_pr, "ensure_label") as label, patch.object(mass_pr, "gh_text", return_value="PR URL") as gh:
            self.ensure()
        label.assert_called_once_with(REPO, LABEL)
        self.assertEqual(gh.call_args.args[0][-2:], ["--label", LABEL])
        self.assertIn("version-17-hotfix", gh.call_args.args[0])

    def test_existing_pr_missing_label_is_repaired(self):
        pr = {"number": 7, "url": "PR URL", "labels": [{"name": "other"}]}
        with patch.object(mass_pr, "gh_json", return_value=[pr]), patch.object(mass_pr, "ensure_label") as label, patch.object(mass_pr, "gh_text") as gh:
            self.ensure(create_if_missing=False)
        label.assert_called_once_with(REPO, LABEL)
        gh.assert_called_once_with(["pr", "edit", "7", "--repo", REPO, "--add-label", LABEL])

    def test_existing_correct_label_is_unchanged(self):
        pr = {"number": 7, "labels": [{"name": LABEL}]}
        with patch.object(mass_pr, "gh_json", return_value=[pr]), patch.object(mass_pr, "ensure_label") as label, patch.object(mass_pr, "gh_text") as gh:
            self.ensure()
        label.assert_not_called()
        gh.assert_not_called()

    def test_dry_run_never_writes_labels_or_prs(self):
        for prs in ([], [{"number": 7, "labels": []}]):
            with self.subTest(prs=prs), patch.object(mass_pr, "gh_json", return_value=prs), patch.object(mass_pr, "ensure_label") as label, patch.object(mass_pr, "gh_text") as gh, redirect_stdout(io.StringIO()) as out:
                self.ensure(dry_run=True)
                label.assert_not_called()
                gh.assert_not_called()
                self.assertIn(LABEL, out.getvalue())

    def test_no_changes_does_not_create_empty_pr(self):
        with patch.object(mass_pr, "gh_json", return_value=[]), patch.object(mass_pr, "ensure_label") as label, patch.object(mass_pr, "gh_text") as gh:
            self.ensure(create_if_missing=False)
        label.assert_not_called()
        gh.assert_not_called()

    def test_label_creation_only_on_confirmed_404(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        missing = subprocess.CompletedProcess([], 1, "", "HTTP 404")
        with patch.object(mass_pr, "run", side_effect=[missing, ok]) as run:
            mass_pr.ensure_label(REPO, LABEL)
            self.assertEqual(run.call_args.args[0][:4], ["gh", "label", "create", LABEL])
        with patch.object(mass_pr, "run", return_value=ok) as run:
            mass_pr.ensure_label(REPO, LABEL)
            self.assertEqual(run.call_count, 1)
        with patch.object(mass_pr, "run", return_value=subprocess.CompletedProcess([], 1, "", "HTTP 403")) as run:
            with self.assertRaisesRegex(RuntimeError, "Could not inspect label"):
                mass_pr.ensure_label(REPO, LABEL)
            self.assertEqual(run.call_count, 1)

    def test_concurrent_label_creation_is_idempotent(self):
        missing = subprocess.CompletedProcess([], 1, "", "HTTP 404")
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 422")
        ok = subprocess.CompletedProcess([], 0, "", "")
        with patch.object(mass_pr, "run", side_effect=[missing, failed, ok]) as run:
            mass_pr.ensure_label(REPO, LABEL)
            self.assertEqual(run.call_count, 3)


if __name__ == "__main__":
    unittest.main()
