import base64
import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import Mock

import yaml

from scripts.reconcile_backports import (
    ATTEMPT, LOCAL_ATTEMPT_MARKER, LOCAL_CALLER_MARKER, GitHub, audit_repo,
    has_local_reconciler, issue_body, key_for, local_attempts, plan_retries, plan_source,
    reconcile, reconcile_local, retry_state, route_target, source_link,
)

REPO = "Aakvatech-Limited/PropMS"
REGISTRY = "Aakvatech-Limited/frappe-maintenance"
NOW = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
CUTOFF = "2026-10-01T00:00:00Z"
BRANCHES = {"version-15": "15", "version-15-hotfix": "15h",
            "version-16": "16", "version-16-hotfix": "16h",
            "version-17": "17", "version-17-hotfix": "17h"}


def source(number=12, base="version-16-hotfix", targets=("version-15",),
           merged_at="2026-12-24T10:00:00Z"):
    return {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "base": {"ref": base}, "merged_at": merged_at,
            "updated_at": "2026-12-31T10:00:00Z", "state": "closed",
            "labels": [{"name": "backport-to-" + branch} for branch in targets]}


def backport(number, branch, original=12, merged=False, closed=False, label=None,
             body=None):
    return {"number": number, "title": f"[Backport {branch}] Fix",
            "body": body if body is not None else f"Backport of #{original} to {branch}",
            "base": {"ref": branch}, "updated_at": "2026-01-01T10:00:00Z",
            "html_url": f"https://github.com/{REPO}/pull/{number}",
            "state": "closed" if merged or closed else "open",
            "merged_at": "2026-01-02T10:00:00Z" if merged else None,
            "labels": [{"name": label}] if label else []}


class FakeClient:
    def __init__(self, sources=(), candidates=(), branches=None, issues=None, comments=None):
        self.sources = list(sources)
        self.candidates = list(candidates)
        self.branches = BRANCHES.copy() if branches is None else branches
        self.issues = list(issues or [])
        self.comments = list(comments or [])
        self.writes = []
        self.reads = []

    def pages(self, path, params=None, max_pages=30):
        self.reads.append((path, params))
        if path.endswith("/branches"):
            yield from ({"name": name, "commit": {"sha": sha}}
                        for name, sha in self.branches.items())
        elif path.endswith("/issues"):
            yield from self.issues
        elif path.endswith("/comments"):
            yield from (c for c in self.comments if str(c["source"]) == path.split("/")[-2])
        elif params.get("state") == "closed":
            yield from self.sources
        else:
            yield from (p for p in self.candidates if p["base"]["ref"] == params["base"])

    def change(self, method, path, data):
        self.writes.append((method, path, data))
        if path.endswith("/issues"):
            self.issues.append({"number": len(self.issues) + 100, "state": "open", **data})
        elif path.endswith("/comments") and method == "POST":
            self.comments.append({"id": len(self.comments) + 100,
                                  "source": int(path.split("/")[-2]),
                                  "user": {"login": "github-actions[bot]"}, **data})
        elif "/issues/comments/" in path and method == "PATCH":
            number = int(path.rsplit("/", 1)[-1])
            next(c for c in self.comments if c["id"] == number).update(data)
        elif "/issues/" in path and method == "PATCH":
            number = int(path.rsplit("/", 1)[-1])
            next(i for i in self.issues if i["number"] == number).update(data)


def audit(client):
    return audit_repo(client, REPO, CUTOFF, NOW.isoformat(), set())


class RoutingTests(unittest.TestCase):
    def test_cross_version_release_routes_via_hotfix(self):
        p = source(targets=("version-15", "version-15-hotfix", "version-16",
                            "version-17"))
        records = audit(FakeClient([p]))
        self.assertEqual({r["branch"] for r in records},
                         {"version-15-hotfix", "version-16", "version-17-hotfix"})
        first = next(r for r in records if r["branch"] == "version-15-hotfix")
        self.assertEqual(first["requested_branches"], ["version-15", "version-15-hotfix"])
        self.assertEqual(first["followup_label"], "backport-to-version-15")

    def test_same_version_release_and_future_versions(self):
        for v in (15, 16, 17, 99):
            self.assertEqual(route_target(f"version-{v}-hotfix", f"version-{v}", {}),
                             f"version-{v}")
            self.assertEqual(route_target("develop", f"version-{v}", {}), f"version-{v}-hotfix")

    def test_missing_hotfix_never_falls_back_to_release(self):
        c = FakeClient([source()], branches={"version-15": "15", "version-16-hotfix": "16h"})
        result = audit(c)[0]
        self.assertEqual((result["branch"], result["status"]), ("version-15-hotfix", "missing_branch"))

    def test_self_target_is_completed(self):
        result = audit(FakeClient([source(base="version-15", targets=("version-15",))]))[0]
        self.assertEqual(result["status"], "completed")

    def test_existing_release_to_its_hotfix_does_not_cycle(self):
        result = audit(FakeClient([source(base="version-15", targets=("version-15-hotfix",))]))[0]
        self.assertIsNone(result["followup_label"])


class EvidenceTests(unittest.TestCase):
    def test_old_linked_merge_is_not_retried(self):
        p = backport(191, "version-15", original=190, merged=True,
                     body="Backport of #190 (156d761) from version-15-hotfix to version-15.")
        c = FakeClient([source(190, base="version-15-hotfix")], [p])
        item = audit(c)[0]
        self.assertEqual(item["status"], "completed")
        self.assertEqual(plan_retries([item], {}, NOW), [])

    def test_manual_recovery_and_nested_copied_body_are_distinct(self):
        self.assertEqual(source_link({"body": "Manual recovery of merged #189, whose backport failed."}), 189)
        self.assertEqual(source_link({"body": "Backport of #219 to version-15.\n---\nBackport of #189"}), 219)
        self.assertIsNone(source_link({"body": "A related change\nBackport of #189"}))

    def test_existing_hotfix_pr_repaired_not_recreated(self):
        c = FakeClient([source()], [backport(219, "version-15-hotfix", merged=True)])
        item = audit(c)[0]
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item["label_repairs"], [{"number": 219, "label": "backport-to-version-15"}])
        actions, errors = reconcile(c, c, REGISTRY, [item], NOW, False, True)
        self.assertEqual(errors, [])
        self.assertEqual(actions, [f"LABEL {REPO}#219 backport-to-version-15"])
        self.assertEqual(c.writes[0][2], {"labels": ["backport-to-version-15"]})

    def test_open_and_closed_candidates_are_not_redispatched(self):
        for closed, expected in [(False, "awaiting_merge"), (True, "closed_unmerged")]:
            c = FakeClient([source()], [backport(219, "version-15-hotfix", closed=closed)])
            item = audit(c)[0]
            self.assertEqual(item["status"], expected)
            self.assertFalse(plan_retries([item], {}, NOW))

    def test_existing_orphan_branch_blocks_automatic_retry(self):
        branches = dict(BRANCHES, **{"backport-12-to-version-15-hotfix": "orphan"})
        item = audit(FakeClient([source()], branches=branches))[0]
        self.assertEqual(item["status"], "orphaned_branch")
        self.assertFalse(plan_retries([item], {}, NOW))

    def test_source_not_merged(self):
        p = source()
        p["merged_at"] = None
        self.assertEqual(audit(FakeClient([p])), [])

    def test_index_is_cached_per_target(self):
        c = FakeClient([source(1), source(2)])
        audit(c)
        calls = [params for path, params in c.reads if params and params.get("base")]
        self.assertEqual(len(calls), 1)


class RetryTests(unittest.TestCase):
    def test_dry_run_never_writes(self):
        c = FakeClient([source()])
        actions, errors = reconcile(c, c, REGISTRY, audit(c), NOW, True, True)
        self.assertEqual(errors, [])
        self.assertIn(f"WOULD DISPATCH {REPO}#12", actions)
        self.assertEqual(c.writes, [])

    def test_dispatch_uses_source_branch_and_pr_number_and_reserves_first(self):
        c = FakeClient([source()])
        item = audit(c)[0]
        actions, errors = reconcile(c, c, REGISTRY, [item], NOW, False, True)
        self.assertEqual(errors, [])
        self.assertIn(f"DISPATCH {REPO}#12", actions)
        self.assertEqual(c.writes[0][1], f"/repos/{REGISTRY}/issues")
        state = json.loads(ATTEMPT.search(c.writes[0][2]["body"])[1])
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(c.writes[1], ("POST", f"/repos/{REPO}/actions/workflows/aakvatech-ci.yml/dispatches",
                                      {"ref": "version-16-hotfix",
                                       "inputs": {"task": "backport", "pr-number": "12"}}))
        self.assertEqual(plan_retries(audit(c), {item["key"]: c.issues[0]}, NOW), [])
        self.assertTrue(plan_retries(audit(c), {item["key"]: c.issues[0]}, NOW + dt.timedelta(hours=2)))

    def test_dispatch_failure_reservation_persists(self):
        c = FakeClient([source()])
        writer = Mock()
        writer.change.side_effect = RuntimeError("timeout")
        _, errors = reconcile(c, writer, REGISTRY, audit(c), NOW, False, True)
        self.assertEqual(len(errors), 1)
        item = audit(c)[0]
        self.assertFalse(plan_retries([item], {item["key"]: c.issues[0]}, NOW))

    def test_retry_limit_and_target_change_reset_budget(self):
        c = FakeClient([source()])
        item = audit(c)[0]
        state = {"target_sha": item["target_sha"], "attempts": 3, "last_attempt": None}
        issue = {"body": issue_body(item, state)}
        self.assertEqual(plan_retries([item], {item["key"]: issue}, NOW), [])
        item["target_sha"] = "new-tip"
        self.assertEqual(retry_state(issue, item)["attempts"], 0)
        self.assertTrue(plan_retries([item], {item["key"]: issue}, NOW))

    def test_older_open_or_closed_target_does_not_block_later_source(self):
        for closed in (False, True):
            c = FakeClient([source(14), source(12)],
                           [backport(219, "version-15-hotfix", original=12, closed=closed)])
            items = audit(c)
            self.assertEqual([s[1] for s in plan_retries(items, {}, NOW)], [14])

    def test_older_orphan_target_does_not_block_later_source(self):
        branches = dict(BRANCHES, **{"backport-12-to-version-15-hotfix": "orphan"})
        items = audit(FakeClient([source(14), source(12)], branches=branches))
        self.assertEqual([s[1] for s in plan_retries(items, {}, NOW)], [14])

    def test_older_failed_retry_never_starves_fresh_source(self):
        items = audit(FakeClient([source(14), source(12)]))
        old = next(i for i in items if i["source_pr"] == 12)
        for attempts, last in [(1, NOW.isoformat()), (3, None),
                               (1, (NOW - dt.timedelta(hours=2)).isoformat())]:
            issue = {"body": issue_body(old, {"target_sha": old["target_sha"],
                                              "attempts": attempts, "last_attempt": last})}
            self.assertEqual([s[1] for s in plan_retries(items, {old["key"]: issue}, NOW)], [14])

    def test_cooldown_on_own_target_does_not_block_other_source(self):
        items = audit(FakeClient([source(12, targets=("version-15", "version-17")),
                                 source(14)]))
        item = next(i for i in items if i["source_pr"] == 12 and i["branch"] == "version-17-hotfix")
        issue = {"body": issue_body(item, {"target_sha": item["target_sha"],
                                           "attempts": 1, "last_attempt": NOW.isoformat()})}
        self.assertEqual([s[1] for s in plan_retries(items, {item["key"]: issue}, NOW)], [14])

    def test_central_does_not_dispatch_or_repair_local_managed_repo(self):
        c = FakeClient([source(12), source(14)],
                       [backport(219, "version-15-hotfix", original=12)])
        items = audit(c)
        for item in items:
            item["local_managed"] = True
        _, errors = reconcile(c, c, REGISTRY, items, NOW, False, True)
        self.assertEqual(errors, [])
        self.assertTrue(all(path.startswith(f"/repos/{REGISTRY}/issues") for _, path, _ in c.writes))
        self.assertTrue(all(i["retry_status"] == "repository_local" for i in items))

    def test_propms_198_before_199_and_cross_version_target(self):
        # Both fresh sources are eligible; preserve merge order among fresh
        # requests, but a failed older source cannot block later requests.
        p198 = source(198, base="version-15-hotfix",
                      targets=("version-15", "version-16-hotfix"),
                      merged_at="2026-12-24T08:35:27Z")
        p199 = source(199, base="version-15-hotfix", targets=("version-15",),
                      merged_at="2026-12-27T07:13:02Z")
        items = audit(FakeClient([p199, p198]))
        selected = plan_retries(items, {}, NOW)
        self.assertEqual(selected[0][1], 198)
        self.assertEqual({i["branch"] for i in selected[0][2]},
                         {"version-15", "version-16-hotfix"})
        follow = next(i for i in items if i["branch"] == "version-16-hotfix")
        self.assertEqual(follow["followup_label"], "backport-to-version-16")

    def test_oldest_source_selected_first(self):
        c = FakeClient([source(14), source(12)])
        self.assertEqual(plan_retries(audit(c), {}, NOW)[0][1], 12)

    def test_audit_only_never_dispatches_or_repairs(self):
        c = FakeClient([source()], [backport(219, "version-15-hotfix", merged=True)])
        self.assertEqual(reconcile(c, c, REGISTRY, audit(c), NOW, False, False), ([], []))

    def test_stable_issue_key(self):
        item = audit(FakeClient([source()]))[0]
        self.assertIn("<!-- aakvatech-backport-exception:" + item["key"] + " -->", issue_body(item))
        self.assertEqual(key_for("a/b", 12, "v15"), "a/b#12@v15")

    def test_http_204_dispatch_success(self):
        from unittest.mock import patch
        response = Mock()
        response.read.return_value = b""
        manager = Mock()
        manager.__enter__ = Mock(return_value=response)
        manager.__exit__ = Mock(return_value=False)
        with patch("urllib.request.urlopen", return_value=manager):
            self.assertIsNone(GitHub("test-token").change("POST", "/dispatch", {}))


class LocalRetryTests(unittest.TestCase):
    def test_local_caller_detection(self):
        c = Mock()
        c.get.return_value = {"encoding": "base64",
                              "content": base64.b64encode(LOCAL_CALLER_MARKER.encode()).decode()}
        self.assertTrue(has_local_reconciler(c, REPO))
        c.get.return_value["content"] = base64.b64encode(b"legacy caller").decode()
        self.assertFalse(has_local_reconciler(c, REPO))
        c.get.side_effect = RuntimeError("GitHub GET path: 404: Not found")
        self.assertFalse(has_local_reconciler(c, REPO))
        c.get.side_effect = RuntimeError("GitHub GET path: 403: Forbidden")
        with self.assertRaises(RuntimeError):
            has_local_reconciler(c, REPO)

    def test_late_label_local_dispatch_without_central_token(self):
        c = FakeClient([source(200, base="version-15-hotfix")])
        items = audit(c)
        actions, errors = reconcile_local(c, REPO, items, NOW, False)
        self.assertEqual(errors, [])
        self.assertEqual(actions, [f"DISPATCH {REPO}#200"])
        self.assertEqual(c.writes[0][1], f"/repos/{REPO}/issues/200/comments")
        self.assertEqual(c.writes[1], ("POST", f"/repos/{REPO}/actions/workflows/aakvatech-ci.yml/dispatches",
                                      {"ref": "version-15-hotfix",
                                       "inputs": {"task": "backport", "pr-number": "200"}}))
        c.writes.clear()
        self.assertEqual(reconcile_local(c, REPO, audit(c), NOW, False), ([], []))
        self.assertEqual(c.writes, [])

    def test_local_failure_reservation_and_newer_source_progress(self):
        c = FakeClient([source(12)])
        write = c.change
        def fail_dispatch(method, path, data):
            if path.endswith("/dispatches"):
                raise RuntimeError("temporary dispatch error")
            return write(method, path, data)
        c.change = fail_dispatch
        _, errors = reconcile_local(c, REPO, audit(c), NOW, False)
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(c.comments), 1)
        c.change = write
        c.sources.append(source(14))
        actions, errors = reconcile_local(c, REPO, audit(c), NOW, False)
        self.assertEqual(errors, [])
        self.assertEqual(actions, [f"DISPATCH {REPO}#14"])

    def test_local_history_failure_isolated_to_source(self):
        c = FakeClient([source(12), source(14)])
        pages = c.pages
        def broken_history(path, *args, **kwargs):
            if path.endswith("/issues/12/comments"):
                raise RuntimeError("temporary read error")
            yield from pages(path, *args, **kwargs)
        c.pages = broken_history
        actions, errors = reconcile_local(c, REPO, audit(c), NOW, False)
        self.assertEqual(actions, [f"DISPATCH {REPO}#14"])
        self.assertEqual(len(errors), 1)

    def test_local_comment_spoof_ignored_and_dry_run_read_only(self):
        c = FakeClient([source(12)])
        item = audit(c)[0]
        c.comments.append({"source": 12, "id": 1, "user": {"login": "someone"},
                           "body": f"{LOCAL_ATTEMPT_MARKER}{item['key']} -->\n"
                                   f"<!-- aakvatech-backport-retry: {json.dumps({'target_sha': item['target_sha'], 'attempts': 3, 'last_attempt': None})} -->"})
        self.assertEqual(local_attempts(c, REPO, [item]), {})
        actions, errors = reconcile_local(c, REPO, [item], NOW, True)
        self.assertEqual(errors, [])
        self.assertEqual(actions, [f"WOULD DISPATCH {REPO}#12"])
        self.assertEqual(c.writes, [])

    def test_local_existing_candidate_not_duplicated(self):
        for merged, closed in ((True, False), (False, True), (False, False)):
            c = FakeClient([source(12)], [backport(219, "version-15-hotfix", merged=merged,
                           closed=closed, label="backport-to-version-15")])
            self.assertEqual(reconcile_local(c, REPO, audit(c), NOW, False), ([], []))
            self.assertEqual(c.writes, [])

    def test_local_retry_updates_comment_after_cooldown(self):
        c = FakeClient([source(12)])
        reconcile_local(c, REPO, audit(c), NOW, False)
        later = NOW + dt.timedelta(hours=2)
        reconcile_local(c, REPO, audit(c), later, False)
        self.assertEqual(len(c.comments), 1)
        self.assertEqual(json.loads(ATTEMPT.search(c.comments[0]["body"])[1])["attempts"], 2)

class WorkflowTests(unittest.TestCase):
    def test_scheduled_workflow_and_runtime_planner_contract(self):
        root = Path(__file__).resolve().parents[1]
        read = lambda name: yaml.load((root / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
        caller = yaml.load((root / "templates/workflows/aakvatech-ci.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(caller["on"]["schedule"][0]["cron"], "3-58/5 * * * *")
        self.assertNotIn("pull_request_target", caller["on"])
        router = read("router.yml")
        self.assertEqual(router["jobs"]["reconcile-backports"]["if"], "github.event_name == 'schedule'")
        local = read("backport-local-reconciliation-reusable.yml")
        steps_local = local["jobs"]["reconcile"]["steps"]
        self.assertEqual(steps_local[0]["with"]["repository"], "Aakvatech-Limited/frappe-maintenance")
        self.assertEqual(steps_local[1]["env"]["BACKPORT_MONITOR_TOKEN"], "${{ github.token }}")
        self.assertIn("--local-retry", steps_local[1]["run"])
        self.assertEqual(local["permissions"]["actions"], "write")
        schedule = read("backport-reconciliation.yml")
        self.assertEqual(schedule["on"]["schedule"][0]["cron"], "*/15 * * * *")
        job = read("backport-reusable.yml")["jobs"]["backport"]
        self.assertEqual(job["concurrency"]["cancel-in-progress"], "false")
        steps = {s.get("id"): s for s in job["steps"]}
        self.assertIn("--plan-pr", steps["plan"]["run"])
        action = steps["backport_action"]["with"]
        self.assertIn("steps.plan.outputs.targets", action["target_branches"])
        self.assertEqual(action["label_pattern"], "^(?!)(.+)$")
        self.assertEqual(action["auto_merge_enabled"], "false")
        self.assertIn("promote/", action["copy_labels_pattern"])
        self.assertIn("PLANNED_TARGETS", steps["report"]["env"])


if __name__ == "__main__":
    unittest.main()
