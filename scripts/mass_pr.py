#!/usr/bin/env python3

import argparse
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path


HOTFIX_BRANCH = re.compile(r"^(version-\d+)-hotfix$")


def run(cmd, check=True, capture=True):
    result = subprocess.run(cmd, text=True, capture_output=capture, check=False)
    if check and result.returncode != 0:
        if result.stdout:
            print(result.stdout, file=sys.stderr)
        if result.stderr:
            print(result.stderr, file=sys.stderr)
        raise RuntimeError("Command failed: " + " ".join(cmd))
    return result


def gh_json(args):
    result = run(["gh", *args])
    text = result.stdout.strip()
    return json.loads(text) if text else None


def gh_text(args, check=True):
    result = run(["gh", *args], check=check)
    return result.stdout.strip()


def slug(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")


def render_text(text, context):
    rendered = text
    for key, value in context.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def template_context(cfg, full_repo, repo_name, base_branch):
    return {"ORG": cfg["organization"], "REPO_NAME": repo_name, "FULL_REPO": full_repo, "BRANCH": base_branch}


def render_template(item, context, root=Path(".")):
    """Return the bytes a campaign writes for one non-delete files entry."""
    source = root / item["source"]
    if not source.is_file():
        raise FileNotFoundError(f"Template not found: {source}")
    raw = source.read_bytes()
    return render_text(raw.decode("utf-8"), context).encode("utf-8") if item.get("render", True) else raw


def load_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        cfg = json.load(handle)

    required = ["organization", "files", "work_branch_prefix", "commit_message", "pr_title", "pr_body"]
    missing = [key for key in required if key not in cfg]
    if missing:
        raise ValueError("Missing config keys: " + ", ".join(missing))

    if not isinstance(cfg["files"], list) or not cfg["files"]:
        raise ValueError("files must be a non-empty list")

    if not isinstance(cfg.get("default_branch_only", False), bool):
        raise ValueError("default_branch_only must be a boolean")

    if not isinstance(cfg.get("include_default_branch", False), bool):
        raise ValueError("include_default_branch must be a boolean")

    if not isinstance(cfg.get("hotfix_first", False), bool):
        raise ValueError("hotfix_first must be a boolean")
    if cfg.get("hotfix_first") and (cfg.get("default_branch_only") or cfg.get("include_default_branch")):
        raise ValueError("hotfix_first cannot be combined with default branch overrides")

    for item in cfg["files"]:
        mode = item.get("mode", "create_or_update")
        if mode not in {"create_only", "update_only", "create_or_update", "delete"}:
            raise ValueError("Unsupported file mode: " + mode)
        if not item.get("target"):
            raise ValueError("Each files entry requires target")
        if mode == "delete":
            validate_delete_target(item["target"])
        elif not item.get("source"):
            raise ValueError("Non-delete files entries require source and target")

    return cfg


def validate_delete_target(target):
    """Deletion accepts explicit repository-relative file paths, never patterns."""
    if not isinstance(target, str) or any(part in {"", ".", ".."} for part in target.split("/")):
        raise ValueError("Delete target must be an explicit repository-relative file path")
    if any(char in target for char in "*?[]\\"):
        raise ValueError("Delete target cannot contain glob patterns or backslashes")


def list_repositories(org):
    data = gh_json(["repo", "list", org, "--limit", "1000", "--json", "name,isArchived,isFork,defaultBranchRef"]) or []
    return [
        {"name": r["name"], "default_branch": (r.get("defaultBranchRef") or {}).get("name")}
        for r in data
        if not r.get("isArchived") and not r.get("isFork")
    ]


def select_repositories(repositories, repository=None):
    if not repository:
        return repositories

    matches = [repo for repo in repositories if repo["name"] == repository]
    if matches:
        return matches

    available = ", ".join(sorted(repo["name"] for repo in repositories))
    raise ValueError(
        f"Repository '{repository}' was not found among eligible organization repositories. "
        f"Available repositories: {available}"
    )


def list_branches(full_repo):
    # Extract names per page so paginated arrays are not concatenated as invalid JSON.
    names = gh_text(["api", "--paginate", f"repos/{full_repo}/branches?per_page=100", "--jq", ".[].name"])
    return names.splitlines()


def branch_matches_config(branch, default_branch, cfg):
    """Include the default branch when requested, but always honor exclusions."""
    if cfg.get("hotfix_first") and not HOTFIX_BRANCH.fullmatch(branch):
        return False
    is_default = cfg.get("include_default_branch", False) and branch == default_branch
    included = is_default or re.search(cfg.get("branch_include_regex", ".*"), branch)
    excluded = re.search(cfg.get("branch_exclude_regex") or r"$^", branch)
    return bool(included and not excluded)


def tree_paths(full_repo, branch):
    data = gh_json(["api", f"repos/{full_repo}/git/trees/{branch}?recursive=1"]) or {}
    return [item.get("path", "") for item in data.get("tree", [])]


def check_workflow_source(cfg):
    """Fail before creating app branches when the central channel is not ready."""
    source = cfg.get("required_workflow_source")
    if not source:
        return
    repository, ref = source["repository"], source["ref"]
    available = set(tree_paths(repository, ref))
    for item in cfg["files"]:
        if item.get("mode") == "delete":
            continue
        text = Path(item["source"]).read_text(encoding="utf-8")
        pattern = re.escape(repository) + r"/(\.github/workflows/[^@\s]+)@" + re.escape(ref) + r"(?=\s|$)"
        for workflow in re.findall(pattern, text):
            if workflow not in available:
                raise ValueError(f"Central workflow {workflow}@{ref} is missing in {repository}; merge it first")


def path_requirements_match(paths, patterns, mode):
    if not patterns:
        return True, ""
    counts = {pattern: sum(1 for path in paths if fnmatch.fnmatch(path, pattern)) for pattern in patterns}
    if mode == "at_least_one_each":
        ok = all(count > 0 for count in counts.values())
    elif mode == "exactly_one_each":
        ok = all(count == 1 for count in counts.values())
    elif mode == "any":
        ok = any(count > 0 for count in counts.values())
    else:
        raise ValueError("Unknown required_paths_mode: " + mode)
    details = ", ".join(f"{pattern}={count}" for pattern, count in counts.items())
    return ok, details


def get_ref_sha(full_repo, branch):
    data = gh_json(["api", f"repos/{full_repo}/git/ref/heads/{branch}"])
    return data["object"]["sha"]


def branch_exists(full_repo, branch):
    return run(["gh", "api", f"repos/{full_repo}/git/ref/heads/{branch}"], check=False).returncode == 0


def create_branch(full_repo, branch, sha):
    gh_text(["api", "-X", "POST", f"repos/{full_repo}/git/refs", "-f", f"ref=refs/heads/{branch}", "-f", f"sha={sha}"])


def fetch_file_meta(full_repo, target, branch):
    result = run(["gh", "api", f"repos/{full_repo}/contents/{target}?ref={branch}"], check=False)
    if result.returncode != 0:
        if "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(f"Could not inspect {full_repo}/{target}@{branch}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def delete_file(full_repo, target, branch, message, existing_sha):
    gh_text(["api", "-X", "DELETE", f"repos/{full_repo}/contents/{target}",
             "-f", f"message={message}", "-f", f"sha={existing_sha}", "-f", f"branch={branch}"])


def put_file(full_repo, target, branch, content, message, existing_sha=None):
    args = ["api", "-X", "PUT", f"repos/{full_repo}/contents/{target}", "-f", f"message={message}", "-f", "content=" + base64.b64encode(content).decode("ascii"), "-f", f"branch={branch}"]
    if existing_sha:
        args += ["-f", f"sha={existing_sha}"]
    gh_text(args)


def apply_files(full_repo, repo_name, base_branch, work_branch, cfg, dry_run):
    changes = 0
    context = template_context(cfg, full_repo, repo_name, base_branch)
    for item in cfg["files"]:
        target = render_text(item["target"], context)
        mode = item.get("mode", "create_or_update")
        if mode == "delete":
            validate_delete_target(target)
            existing = fetch_file_meta(full_repo, target, work_branch)
            if existing is None:
                print(f"    skip {target}: delete and file does not exist")
                continue
            if not isinstance(existing, dict) or existing.get("type") != "file" or not existing.get("sha"):
                raise ValueError(f"Delete target is not a regular file: {target}")
            changes += 1
            print(f"    delete {target}")
            if not dry_run:
                delete_file(full_repo, target, work_branch, render_text(cfg["commit_message"], context), existing["sha"])
            continue
        desired = render_template(item, context)
        existing = fetch_file_meta(full_repo, target, work_branch)
        if existing is None and mode == "update_only":
            print(f"    skip {target}: update_only and file does not exist")
            continue
        if existing is not None and mode == "create_only":
            print(f"    skip {target}: create_only and file already exists")
            continue
        if existing is not None:
            current = base64.b64decode(existing.get("content", ""))
            if current == desired:
                print(f"    unchanged {target}")
                continue
        changes += 1
        action = "update" if existing else "create"
        print(f"    {action} {target}")
        if not dry_run:
            put_file(full_repo, target, work_branch, desired, render_text(cfg["commit_message"], context), existing_sha=existing.get("sha") if existing else None)
    return changes


def backport_label_for_branch(branch, branches, cfg):
    if not cfg.get("hotfix_first"):
        return None
    match = HOTFIX_BRANCH.fullmatch(branch)
    if not match:
        return None
    target = match.group(1)
    if target not in branches:
        print(f"::warning::No release branch {target}; skipping automatic backport label for {branch}")
        return None
    return f"backport-to-{target}"


def ensure_label(full_repo, label):
    """Create the repository label if absent, preserving existing label metadata."""
    endpoint = f"repos/{full_repo}/labels/{label}"
    result = run(["gh", "api", endpoint], check=False)
    if result.returncode == 0:
        return
    if "HTTP 404" not in result.stderr:
        raise RuntimeError(f"Could not inspect label {label}: {result.stderr.strip()}")
    result = run([
        "gh", "label", "create", label, "--repo", full_repo, "--color", "0052CC",
        "--description", "Backport merged PR to " + label.removeprefix("backport-to-"),
    ], check=False)
    if result.returncode != 0:
        # Another campaign may have created the label after our inspection.
        if run(["gh", "api", endpoint], check=False).returncode != 0:
            raise RuntimeError(f"Could not create label {label}: {result.stderr.strip()}")


def ensure_pr(full_repo, repo_name, base_branch, work_branch, cfg, dry_run,
              backport_label=None, create_if_missing=True):
    context = template_context(cfg, full_repo, repo_name, base_branch)
    prs = gh_json([
        "pr", "list", "--repo", full_repo, "--head", work_branch, "--base", base_branch,
        "--state", "open", "--json", "number,url,labels",
    ]) or []
    if prs:
        pr = prs[0]
        print(f"    PR already open: {pr.get('url', pr['number'])}")
        if backport_label and backport_label not in {label["name"] for label in pr.get("labels", [])}:
            if dry_run:
                print(f"    would add label {backport_label} to existing PR")
            else:
                ensure_label(full_repo, backport_label)
                gh_text(["pr", "edit", str(pr["number"]), "--repo", full_repo,
                         "--add-label", backport_label])
                print(f"    added label {backport_label} to existing PR")
        return
    if not create_if_missing:
        return
    if dry_run:
        print("    would create PR" + (f" with label {backport_label}" if backport_label else ""))
        return
    args = ["pr", "create", "--repo", full_repo, "--base", base_branch, "--head", work_branch,
            "--title", render_text(cfg["pr_title"], context), "--body", render_text(cfg["pr_body"], context)]
    if backport_label:
        ensure_label(full_repo, backport_label)
        args.extend(["--label", backport_label])
    url = gh_text(args)
    print(f"    PR created: {url}" + (f" with label {backport_label}" if backport_label else ""))


BRANCH_COUNTS = (
    ("discovered", "Branches discovered"),
    ("filtered", "Branches excluded by filters"),
    ("path_skipped", "Branches skipped by required paths"),
    ("eligible", "Branches eligible"),
    ("processed", "Branches processed"),
    ("changed", "Branches with file changes"),
    ("unchanged", "Branches without file changes"),
)


def branch_summary(counts):
    return "\n".join(f"{label}: {counts[key]}" for key, label in BRANCH_COUNTS)


def report_campaign_summary(counts, dry_run):
    mode = "dry run" if dry_run else "live run"
    summary = f"Branch processing summary ({mode})\n{branch_summary(counts)}"
    if not counts["eligible"]:
        warning = "No eligible branches found; check repository/branch filters and required paths."
        print(f"::warning::{warning}")
        summary += f"\nWARNING: {warning}"
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(f"## Branch processing summary ({mode})\n\n")
            handle.write("| Metric | Count |\n| --- | ---: |\n")
            for key, label in BRANCH_COUNTS:
                handle.write(f"| {label} | {counts[key]} |\n")
            if not counts["eligible"]:
                handle.write(f"\n**Warning:** {warning}\n")


def main():
    parser = argparse.ArgumentParser(description="Create configuration-driven PRs across GitHub organization repositories")
    parser.add_argument("config", help="Path to JSON configuration")
    parser.add_argument(
        "--repository",
        help="Optional exact repository name to process. Omit to process all eligible repositories.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report without making changes")
    args = parser.parse_args()

    if not os.environ.get("GH_TOKEN"):
        print("GH_TOKEN is required", file=sys.stderr)
        return 2

    cfg = load_config(args.config)
    check_workflow_source(cfg)
    org = cfg["organization"]
    repo_include = re.compile(cfg.get("repository_include_regex", ".*"))
    repo_exclude = re.compile(cfg.get("repository_exclude_regex") or r"$^")
    default_branch_only = cfg.get("default_branch_only", False)
    required_paths = cfg.get("required_paths", [])
    required_mode = cfg.get("required_paths_mode", "at_least_one_each")

    repositories = select_repositories(list_repositories(org), args.repository)
    if args.repository:
        print(f"Targeting single repository: {org}/{args.repository}")
    else:
        print("No repository selected; processing all eligible repositories")

    totals = Counter()
    for repo_info in repositories:
        repo = repo_info["name"]
        if not repo_include.search(repo) or repo_exclude.search(repo):
            if args.repository:
                print(f"== {org}/{repo} ==")
                print("  skip: repository excluded by configuration")
            continue
        full_repo = f"{org}/{repo}"
        print(f"== {full_repo} ==")

        if default_branch_only:
            default_branch = repo_info.get("default_branch")
            if not default_branch:
                print("  skip: repository has no default branch")
                continue
            branches = [default_branch]
        else:
            branches = list_branches(full_repo)

        counts = Counter(discovered=len(branches))
        for branch in branches:
            if not branch_matches_config(branch, repo_info.get("default_branch"), cfg):
                counts["filtered"] += 1
                continue
            paths = tree_paths(full_repo, branch)
            matched, details = path_requirements_match(paths, required_paths, required_mode)
            if not matched:
                counts["path_skipped"] += 1
                print(f"  skip {branch}: required path check failed ({details})")
                continue
            counts["eligible"] += 1
            work_branch = slug(f"{cfg['work_branch_prefix']}-{branch}")
            print(f"  {branch} -> {work_branch}")

            backport_label = backport_label_for_branch(branch, branches, cfg)
            work_branch_exists = branch_exists(full_repo, work_branch)
            if args.dry_run:
                inspect_branch = work_branch if work_branch_exists else branch
            else:
                if not work_branch_exists:
                    create_branch(full_repo, work_branch, get_ref_sha(full_repo, branch))
                inspect_branch = work_branch

            changes = apply_files(full_repo, repo, branch, inspect_branch, cfg, args.dry_run)
            if changes:
                ensure_pr(full_repo, repo, branch, work_branch, cfg, args.dry_run,
                          backport_label=backport_label)
                counts["changed"] += 1
            else:
                print("    no changes required")
                if backport_label and work_branch_exists:
                    # Earlier runs may have created the rollout PR without its label.
                    ensure_pr(full_repo, repo, branch, work_branch, cfg, args.dry_run,
                              backport_label=backport_label, create_if_missing=False)
                counts["unchanged"] += 1
            counts["processed"] += 1

        print(f"  Branch summary for {full_repo}:")
        print(branch_summary(counts))
        totals.update(counts)

    report_campaign_summary(totals, args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
