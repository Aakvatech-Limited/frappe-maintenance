# Backport reconciliation

The central **Backport Reconciliation** workflow runs every 15 minutes (UTC).
It scans merged PRs with `backport-to-*` labels in
[`configs/central-ci-apps.json`](../configs/central-ci-apps.json), including labels
added or re-added after the merge. It dispatches the app's existing **Aakvatech
CI** workflow with `task=backport` and the source PR number. No app workflow
template rollout or `pull_request_target` is needed.

## Routing

| Source merged into | Requested label | Actual initial target |
| --- | --- | --- |
| `version-16-hotfix` | `backport-to-version-15` | `version-15-hotfix` |
| `version-16-hotfix` | `backport-to-version-15-hotfix` | `version-15-hotfix` |
| `version-15-hotfix` | `backport-to-version-15` | `version-15` |
| `version-16-hotfix` | `backport-to-version-17` | `version-17-hotfix` |

A cross-version request never falls back to the release branch when the
hotfix branch is missing. Explicit non-version targets retain their meaning.
On a generated hotfix backport PR, the reusable workflow adds the matching
release backport label when that branch exists. The scheduled job repairs
missing labels on linked open/merged hotfix PRs. The release backport starts
after the hotfix PR is **reviewed and merged**. No auto-merge or automatic
promotion label is applied, including when the source has an auto-merge or
promotion label. A release tag remains separately authorized and checked.

The same routing and duplicate check is applied at execution time in
`backport-reusable.yml` for push, existing standalone callers and manual runs.
The backport action receives only planned target branches and does not
re-process the original label pattern. Per-repository job concurrency
serializes backport attempts. Required checks still start on created PRs.

## Setup and pilot

- `BACKPORT_MONITOR_TOKEN`: read access to registered apps' repository
  contents/branches and pull requests, plus Issues write access in
  frappe-maintenance for the durable exception register.
- Optional `BACKPORT_RETRY_TOKEN`: write access to Actions (workflow dispatch)
  and Pull requests (label repair) in registered apps. If omitted, the
  monitor token must also have those permissions. Scope credentials to only
  the relevant repositories; never commit tokens.
- Create the `backport-exception` issue label in frappe-maintenance.
- Ensure the target app is registered and the source branch has the
  centrally managed Aakvatech CI caller with manual backport support.
- Manually run **Backport Reconciliation** with `repository=PropMS`,
  `days=90`, `dry_run=true` to preview. Dry runs do not create/update issues,
  change labels or dispatch workflows. Review the report; then use
  `dry_run=false` to enable writes for that run. The schedule retries
  automatically after the PR is merged and the credentials are configured.
- Manual `audit_all=true` retains organization-wide reporting without retry
  or app-label writes. Scheduled retries are restricted to the central registry.
  The default lookback is 90 days based on PR **updated_at**, so relabeling an
  older PR brings it into scope; use up to 730 days for a historical audit.

## Retry and duplicate safeguards

The scanner sorts by merge timestamp/PR number, selects the oldest unresolved
PR per target, and dispatches at most one source PR per repository per scan.
An open or closed-unmerged earlier backport blocks newer changes to that
target; unrelated targets/repositories can progress. A source with multiple
targets is dispatched only when all its missing targets are eligible.
Manual and merge-triggered requests still run independently, with the same
execution-time routing and duplicate checks.

- A linked merged PR (including explicit historical manual recovery PRs)
  is completed. An open linked PR is awaiting review. Closed-unmerged PRs
  and an orphaned deterministic backport branch require human review.
- Candidate history is searched independently of the source lookback.
  Only explicit source attribution in the first body paragraph is used;
  copied nested descriptions are not mistaken for the original source.
- An issue reservation is written **before** dispatch. The retry interval is
  at least one hour, with at most three attempts per unchanged target tip;
  a changed target tip permits another budget. HTTP 204 is a successful
  dispatch, not proof of a merged backport.
- Missing candidates are unverified, not proof of conflicts. The existing
  backport report describes actual cherry-pick outcomes. No forced pushes,
  conflict-marker commits, auto-merges or direct release writes are used.
- Unlinked manual cherry-picks cannot be proven equivalent automatically.
  Link the reviewed historical PR or resolve/remove the obsolete label.
  Pagination limits fail closed rather than infer that no duplicate exists.

The Actions summary and `backport-reconciliation.json` show routed targets,
candidate PRs, evidence, retry decisions, actions and errors. The durable
exception issues store attempt state. Only a linked merged PR (or a source
already merged on that exact target) establishes automatic completion.
