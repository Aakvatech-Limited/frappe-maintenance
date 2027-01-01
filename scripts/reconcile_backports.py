#!/usr/bin/env python3
"""Plan and retry explicitly labeled, reviewed backports without executing app code."""
import argparse
import base64
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
LABEL = "backport-exception"
MARKER = "<!-- aakvatech-backport-exception:"
ATTEMPT = re.compile(r"<!-- aakvatech-backport-retry: (\{[^\n]*\}) -->")
TARGET = re.compile(r"^backport-to-(.+)$")
RELEASE = re.compile(r"^version-([0-9]+)$")
HOTFIX = re.compile(r"^version-([0-9]+)-hotfix$")
# Only the first explicit source reference counts, not links in copied descriptions.
LINK = re.compile(r"^(?:Backport of|Manual recovery of merged) #(\d+)\b", re.I | re.M)
RETRY_LIMIT = 3
COOLDOWN = dt.timedelta(hours=1)
ROOT = Path(__file__).resolve().parents[1]
LOCAL_CALLER_MARKER = "# Repository-local backport reconciliation"
LOCAL_ATTEMPT_MARKER = "<!-- aakvatech-local-backport-attempt:"


class GitHub:
    def __init__(self, token):
        self.token = token

    def request(self, method, path, data=None, params=None):
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method,
            data=None if data is None else json.dumps(data).encode(), headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "frappe-maintenance-backport-reconciler",
            })
        try:
            with urllib.request.urlopen(req, timeout=35) as response:
                # Workflow dispatch succeeds with HTTP 204 and an empty body.
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"GitHub {method} {path}: {exc.code}: "
                               + exc.read().decode("utf-8", "replace")[:500]) from exc

    def get(self, path, params=None):
        return self.request("GET", path, params=params)

    def change(self, method, path, data):
        return self.request(method, path, data=data)

    def pages(self, path, params=None, max_pages=30):
        for page in range(1, max_pages + 1):
            data = self.get(path, dict(params or {}, per_page=100, page=page))
            if not isinstance(data, list):
                raise RuntimeError(f"Expected list from {path}")
            yield from data
            if len(data) < 100:
                return
        raise RuntimeError(f"Pagination safety limit exceeded: {path}")


def key_for(repo, number, branch):
    return f"{repo}#{number}@{branch}"


def labels(pr):
    return {label["name"] for label in pr.get("labels", [])}


def source_link(pr):
    body = (pr.get("body") or "").lstrip()
    if body.startswith("# Description\n"):
        body = body.split("\n", 1)[1].lstrip()
    match = LINK.match(body)
    return int(match.group(1)) if match else None


def branch_heads(client, repo):
    return {branch["name"]: branch["commit"]["sha"]
            for branch in client.pages(f"/repos/{repo}/branches")}


def route_target(source, requested, branches):
    """A versioned release is reached only from its own hotfix branch."""
    if requested == source:
        return requested
    if RELEASE.fullmatch(requested) and source != requested + "-hotfix":
        return requested + "-hotfix"
    return requested


def followup_label(branch, branches, source=None):
    if (HOTFIX.fullmatch(branch) and branch.removesuffix("-hotfix") in branches
            and source != branch.removesuffix("-hotfix")):
        return "backport-to-" + branch.removesuffix("-hotfix")
    return None


def candidate_index(client, repo, branch, cache):
    if branch not in cache:
        # Fetch complete target history, not just recently updated PRs. If the
        # pagination bound is exceeded, fail closed rather than duplicate a PR.
        index = {}
        for pr in client.pages(f"/repos/{repo}/pulls",
                               {"state": "all", "base": branch, "sort": "updated",
                                "direction": "desc"}):
            source = source_link(pr)
            if source is not None and pr.get("base", {}).get("ref", branch) == branch:
                index.setdefault(source, []).append(pr)
        cache[branch] = index
    return cache[branch]


def plan_source(client, repo, pr, branches, now, cache):
    if not pr.get("merged_at"):
        return []
    source = pr["base"]["ref"]
    requested = {}
    for name in sorted(labels(pr)):
        match = TARGET.fullmatch(name)
        if match:
            target = route_target(source, match[1], branches)
            requested.setdefault(target, []).append(match[1])
    records = []
    for branch, original in sorted(requested.items()):
        candidates = []
        repairs = []
        if branch == source:
            status = "completed"
            evidence = "Source already merged into this branch"
        elif branch not in branches:
            status = "missing_branch"
            evidence = "Required destination branch does not exist"
        else:
            candidates = candidate_index(client, repo, branch, cache).get(pr["number"], [])
            merged = [p for p in candidates if p.get("merged_at")]
            opened = [p for p in candidates if p["state"] == "open"]
            if merged:
                status, evidence = "completed", "Linked backport PR merged"
            elif opened:
                status, evidence = "awaiting_merge", "Linked backport PR open"
            elif candidates:
                status, evidence = "closed_unmerged", "Linked PR closed without merge; review before retry"
            elif f"backport-{pr['number']}-to-{branch}" in branches:
                status, evidence = "orphaned_branch", "Existing backport branch without linked PR; review before retry"
            else:
                status, evidence = "unverified", "No linked PR; retry may reveal conflicts"
            label = followup_label(branch, branches, source)
            if label:
                repairs = [{"number": p["number"], "label": label} for p in merged + opened
                           if label not in labels(p)]
        records.append({
            "key": key_for(repo, pr["number"], branch), "repository": repo,
            "source_pr": pr["number"], "source_url": pr["html_url"],
            "source_branch": source, "requested_branches": original,
            "branch": branch, "target_sha": branches.get(branch), "status": status,
            "evidence": evidence, "merged_at": pr["merged_at"], "checked_at": now,
            "candidates": [{"number": p["number"], "html_url": p["html_url"],
                            "state": p["state"], "merged_at": p.get("merged_at")}
                           for p in candidates],
            "followup_label": followup_label(branch, branches, source), "label_repairs": repairs,
        })
    return records


def audit_repo(client, repo, cutoff, now, exclusions):
    if repo in exclusions:
        return []
    branches = branch_heads(client, repo)
    cache = {}
    items = []
    for pr in client.pages(f"/repos/{repo}/pulls",
                           {"state": "closed", "sort": "updated", "direction": "desc"}):
        if pr["updated_at"] < cutoff:
            break
        items.extend(plan_source(client, repo, pr, branches, now, cache))
    return items


def registered_issues(client, registry):
    known = {}
    for issue in client.pages(f"/repos/{registry}/issues", {"state": "all", "labels": LABEL}):
        if "pull_request" in issue:
            continue
        match = re.search(r"<!-- aakvatech-backport-exception:(.*?) -->",
                          issue.get("body") or "")
        if match:
            known[match.group(1)] = issue
    return known


def retry_state(issue, item):
    if issue:
        match = ATTEMPT.search(issue.get("body") or "")
        if match:
            try:
                state = json.loads(match[1])
                if (state.get("target_sha") == item["target_sha"]
                        and isinstance(state.get("attempts"), int) and state["attempts"] >= 0
                        and (state.get("last_attempt") is None
                             or dt.datetime.fromisoformat(state["last_attempt"]).tzinfo is not None)):
                    return state
            except (AttributeError, TypeError, ValueError):
                pass
    return {"target_sha": item["target_sha"], "attempts": 0, "last_attempt": None}


def issue_body(item, state=None):
    lines = [
        f"{MARKER}{item['key']} -->",
        f"<!-- aakvatech-backport-retry: {json.dumps(state or retry_state(None, item), sort_keys=True)} -->",
        "## Outstanding backport", "",
        f"- **Source:** {item['source_url']}",
        f"- **Requested:** {', '.join(item['requested_branches'])}",
        f"- **Routed target:** `{item['branch']}`",
        f"- **Status:** {item['status']}",
        f"- **Source merged:** {item['merged_at']}",
        f"- **Evidence:** {item['evidence']}",
        f"- **Retry:** {item.get('retry_status', 'not planned')}", "",
        "### Backport candidates",
    ]
    lines += [f"- {p['html_url']} ({'merged' if p['merged_at'] else p['state']})"
              for p in item["candidates"]] or ["- None found"]
    lines += ["", "### Resolution",
              "Review and merge linked PRs; manually resolve conflicts or closed PRs.",
              "Unlinked cherry-picks cannot be verified automatically. Remove a label "
              "if the backport is intentionally cancelled. Managed by frappe-maintenance."]
    return "\n".join(lines)


def sync_issue(client, registry, item, issue, state, dry_run):
    key = item["key"]
    done = item["status"] == "completed"
    if not issue and done:
        return None
    title = f"[Backport] {item['repository'].split('/')[-1]} #{item['source_pr']} -> {item['branch']}"
    body = issue_body(item, state)
    if not issue:
        if dry_run:
            return f"OPEN {key}"
        client.change("POST", f"/repos/{registry}/issues",
                      {"title": title, "body": body, "labels": [LABEL]})
        return f"OPEN {key}"
    if done and issue["state"] == "closed":
        return None
    desired = "closed" if done else "open"
    if issue.get("body") == body and issue["state"] == desired:
        return None
    if not dry_run:
        data = {"title": title, "body": body, "state": desired}
        if done:
            data["state_reason"] = "completed"
        client.change("PATCH", f"/repos/{registry}/issues/{issue['number']}", data)
    return f"{'CLOSE' if done else 'UPDATE'} {key}"


def plan_retries(items, known, now):
    """Select one eligible source per repo per scan without target head-of-line blocking.

    Prioritize sources not previously attempted; otherwise keep merge order.
    A source's own unverified targets share a dispatch, so all must be eligible.
    Open, closed, conflicted, orphaned or cooling-down *other* sources never
    block a newer source. The existing executor rechecks duplicate candidates.
    """
    ordered = sorted(items, key=lambda i: (i["merged_at"], i["source_pr"], i["branch"]))
    groups = {}
    for item in ordered:
        if item.get("local_managed"):
            item["retry_status"] = "repository_local"
            continue
        groups.setdefault((item["repository"], item["source_pr"]), []).append(item)

    def previously_attempted(group):
        # A changed target tip resets the budget, not scheduling priority.
        for item in group:
            issue = known.get(item["key"])
            match = ATTEMPT.search((issue or {}).get("body") or "")
            if match:
                try:
                    if json.loads(match[1]).get("attempts", 0) > 0:
                        return True
                except (AttributeError, TypeError, ValueError):
                    pass
        return False

    selected, repos = [], set()
    for (repo, source), group in sorted(groups.items(), key=lambda pair: previously_attempted(pair[1])):
        pending = [i for i in group if i["status"] == "unverified"]
        if not pending:
            continue
        eligible = True
        for item in pending:
            state = retry_state(known.get(item["key"]), item)
            if state["attempts"] >= RETRY_LIMIT:
                item["retry_status"] = "retry_limit_reached"
                eligible = False
            elif state["last_attempt"] and now - dt.datetime.fromisoformat(state["last_attempt"]) < COOLDOWN:
                item["retry_status"] = "cooldown"
                eligible = False
        if not eligible or repo in repos:
            for item in pending:
                item.setdefault("retry_status", "waiting_for_own_target" if not eligible
                                else "next_scan")
            continue
        repos.add(repo)
        for item in pending:
            item["retry_status"] = "eligible"
        selected.append((repo, source, pending))
    return selected


def has_local_reconciler(client, repo):
    """Detect the managed caller on the repository's default branch."""
    try:
        data = client.get(f"/repos/{repo}/contents/.github/workflows/aakvatech-ci.yml")
    except RuntimeError as exc:
        if ": 404:" in str(exc):
            return False
        raise
    if data.get("encoding") != "base64":
        return False
    content = base64.b64decode(data["content"]).decode("utf-8")
    return LOCAL_CALLER_MARKER in content


def local_attempts(client, repo, items):
    """Read durable reservations from bot-authored source PR comments."""
    pending = {i["key"] for i in items if i["status"] == "unverified"}
    sources = {i["source_pr"] for i in items if i["key"] in pending}
    known = {}
    for source in sorted(sources):
        for comment in client.pages(f"/repos/{repo}/issues/{source}/comments"):
            if (comment.get("user") or {}).get("login") != "github-actions[bot]":
                continue
            body = comment.get("body") or ""
            for key in pending:
                if body.startswith(f"{LOCAL_ATTEMPT_MARKER}{key} -->") and ATTEMPT.search(body):
                    if key not in known or comment["id"] > known[key]["id"]:
                        known[key] = comment
    return known


def reconcile_local(client, repo, items, now, dry_run):
    """One local dispatch per scan, using only the app's built-in GITHUB_TOKEN.

    Reservations live on the original PR; no central PAT or local issue label
    is required. The central scanner continues to maintain the exception log.
    """
    known, blocked = {}, set()
    actions, errors = [], []
    # A bad/missing attempt-history response must not block unrelated sources.
    for source in sorted({i["source_pr"] for i in items if i["status"] == "unverified"}):
        group = [i for i in items if i["source_pr"] == source]
        try:
            known.update(local_attempts(client, repo, group))
        except Exception as exc:
            blocked.add(source)
            errors.append(f"{repo}#{source}: cannot read attempt history: {exc}")
            for item in group:
                item["retry_status"] = "attempt_history_unavailable"
    repairs = {(repair["number"], repair["label"])
               for item in items for repair in item["label_repairs"]}
    for number, label in sorted(repairs):
        actions.append(f"LABEL {repo}#{number} {label}")
        if not dry_run:
            try:
                client.change("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": [label]})
            except Exception as exc:
                errors.append(f"{repo}#{number}: {exc}")
    for _, source, group in plan_retries([i for i in items if i["source_pr"] not in blocked], known, now):
        if dry_run:
            actions.append(f"WOULD DISPATCH {repo}#{source}")
            continue
        try:
            for item in group:
                prior = known.get(item["key"])
                state = retry_state(prior, item)
                state.update(attempts=state["attempts"] + 1, last_attempt=now.isoformat())
                body = (f"{LOCAL_ATTEMPT_MARKER}{item['key']} -->\n"
                        f"<!-- aakvatech-backport-retry: {json.dumps(state, sort_keys=True)} -->\n"
                        f"Automatic backport to `{item['branch']}`: dispatch reserved "
                        f"(attempt {state['attempts']}/{RETRY_LIMIT} for this target tip).")
                if prior:
                    client.change("PATCH", f"/repos/{repo}/issues/comments/{prior['id']}", {"body": body})
                else:
                    client.change("POST", f"/repos/{repo}/issues/{source}/comments", {"body": body})
                item["retry_status"] = "dispatch_reserved"
            client.change("POST", f"/repos/{repo}/actions/workflows/aakvatech-ci.yml/dispatches",
                          {"ref": group[0]["source_branch"],
                           "inputs": {"task": "backport", "pr-number": str(source)}})
            actions.append(f"DISPATCH {repo}#{source}")
            for item in group:
                item["retry_status"] = "dispatched"
        except Exception as exc:
            errors.append(f"{repo}#{source}: {exc}")
    return actions, errors


def reconcile(client, writer, registry, items, now, dry_run, retry):
    known = registered_issues(client, registry)
    selected = plan_retries(items, known, now) if retry else []
    actions, errors = [], []
    reserved = set()
    # Label existing linked hotfix PRs before dispatch. Closed, unmerged
    # candidates are never re-opened or relabeled.
    repairs = {(i["repository"], repair["number"], repair["label"])
               for i in items if not i.get("local_managed") for repair in i["label_repairs"]} if retry else set()
    for repo, number, label in sorted(repairs):
        actions.append(f"LABEL {repo}#{number} {label}")
        if not dry_run:
            try:
                writer.change("POST", f"/repos/{repo}/issues/{number}/labels", {"labels": [label]})
            except Exception as exc:
                errors.append(f"{repo}#{number}: {exc}")
    for repo, source, group in selected:
        if dry_run:
            actions.append(f"WOULD DISPATCH {repo}#{source}")
            continue
        # Write the attempt reservation before dispatch; an ambiguous network
        # failure cannot result in an immediate duplicate retry.
        try:
            for item in group:
                state = retry_state(known.get(item["key"]), item)
                state.update(attempts=state["attempts"] + 1, last_attempt=now.isoformat())
                item["retry_status"] = "dispatch_reserved"
                action = sync_issue(client, registry, item, known.get(item["key"]), state, False)
                reserved.add(item["key"])
                if action:
                    actions.append(action)
            # Dispatch the trusted merged source branch, never its PR head.
            writer.change("POST", f"/repos/{repo}/actions/workflows/aakvatech-ci.yml/dispatches",
                          {"ref": group[0]["source_branch"],
                           "inputs": {"task": "backport", "pr-number": str(source)}})
            actions.append(f"DISPATCH {repo}#{source}")
            for item in group:
                item["retry_status"] = "dispatched"
        except Exception as exc:
            errors.append(f"{repo}#{source}: {exc}")
    for item in items:
        if item["key"] in reserved:
            continue
        try:
            issue = known.get(item["key"])
            action = sync_issue(client, registry, item, issue, retry_state(issue, item), dry_run)
            if action:
                actions.append(action)
        except Exception as exc:
            errors.append(f"{item['key']}: {exc}")
    return actions, errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--org", default="Aakvatech-Limited")
    ap.add_argument("--registry", default="Aakvatech-Limited/frappe-maintenance")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--repo", help="Limit to one repository (name or owner/name)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--retry", action="store_true", help="Dispatch eligible outstanding backports")
    ap.add_argument("--local-retry", action="store_true", help="Same-repo scheduled retry using GITHUB_TOKEN")
    ap.add_argument("--audit-all", action="store_true", help="Audit all org repositories; never retry")
    ap.add_argument("--max-repos", type=int, default=150)
    ap.add_argument("--plan-pr", type=int, help="Read-only execution-time plan for one merged PR")
    args = ap.parse_args()
    if not 1 <= args.days <= 730:
        ap.error("--days must be between 1 and 730")
    token = os.environ.get("BACKPORT_MONITOR_TOKEN")
    if not token:
        ap.error("BACKPORT_MONITOR_TOKEN is required, including for dry-run")
    client = GitHub(token)
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = (now - dt.timedelta(days=args.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.plan_pr:
        if not args.repo or args.retry or args.audit_all or args.local_retry:
            ap.error("--plan-pr requires --repo and is read-only")
        repo = args.repo
        pr = client.get(f"/repos/{repo}/pulls/{args.plan_pr}")
        branches = branch_heads(client, repo)
        items = plan_source(client, repo, pr, branches, now.isoformat(), {})
        plan = {"targets": [i["branch"] for i in items if i["status"] == "unverified"],
                "followups": {i["branch"]: i["followup_label"] for i in items if i["followup_label"]},
                "label_repairs": [r for i in items for r in i["label_repairs"]], "items": items}
        print(json.dumps(plan))
        return
    if args.local_retry and (args.retry or args.audit_all
                             or not args.repo or args.repo != os.environ.get("GITHUB_REPOSITORY")):
        ap.error("--local-retry requires --repo matching GITHUB_REPOSITORY and no other retry mode")
    if args.audit_all and args.retry:
        ap.error("--audit-all is audit only; retry is limited to the central CI registry")
    registered = {f"{args.org}/{name}" for name in
                  json.loads((ROOT / "configs/central-ci-apps.json").read_text())["repositories"]}
    if args.repo:
        full = args.repo if "/" in args.repo else args.org + "/" + args.repo
        if args.retry and full.lower() not in {r.lower() for r in registered}:
            ap.error("--retry requires a registered central CI repository")
        repositories = [full]
    elif args.audit_all:
        repositories = [r["full_name"] for r in client.pages(f"/orgs/{args.org}/repos",
                        {"type": "all", "sort": "full_name"}) if not r.get("archived")]
    else:
        repositories = sorted(registered)
    active = [r for r in repositories if r != args.registry]
    if len(active) > args.max_repos:
        ap.error("Repository count exceeds safety limit; narrow --repo")
    all_items, errors = [], []
    for repo in active:
        try:
            items = audit_repo(client, repo, cutoff, now.isoformat(), set())
            all_items.extend(items)
            if args.retry:
                # Fail closed on detection errors to avoid racing the local scanner.
                try:
                    local_managed = has_local_reconciler(client, repo)
                except Exception as exc:
                    local_managed = True
                    errors.append(f"{repo}: cannot determine local trigger: {exc}")
                if local_managed:
                    for item in items:
                        item["local_managed"] = True
        except Exception as exc:
            errors.append(repo + ": " + str(exc))
            print("ERROR", errors[-1], file=sys.stderr, flush=True)
    writer = GitHub(os.environ.get("BACKPORT_RETRY_TOKEN") or token)
    if args.local_retry:
        actions, write_errors = reconcile_local(client, args.repo, all_items, now, args.dry_run)
    else:
        actions, write_errors = reconcile(client, writer, args.registry, all_items, now,
                                          args.dry_run, args.retry)
    errors.extend(write_errors)
    result = {"scanned_repositories": len(active), "expected_targets": len(all_items),
              "unresolved": sum(x["status"] != "completed" for x in all_items),
              "completed": sum(x["status"] == "completed" for x in all_items),
              "actions": actions, "errors": errors, "items": all_items}
    Path("backport-reconciliation.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "items"}, indent=2))
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write("## Backport reconciliation\n\n")
            summary.write(f"Repositories: {len(active)}; completed: {result['completed']}; "
                          f"unresolved: {result['unresolved']}\n\n")
            summary.write("| Repository | PR | Routed target | Status | Retry |\n"
                          "| --- | --- | --- | --- | --- |\n")
            for item in all_items:
                values = (item["repository"], str(item["source_pr"]), item["branch"],
                          item["status"], item.get("retry_status", "-"))
                summary.write("| " + " | ".join(v.replace("|", "\\|") for v in values) + " |\n")
            summary.write("\nSee the JSON artifact for evidence, candidate PRs, actions and errors.\n")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
