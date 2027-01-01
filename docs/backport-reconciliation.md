# Backport reconciliation

The centrally managed **Aakvatech CI** caller now includes a repository-local
schedule every five minutes (UTC, GitHub may delay scheduled runs). It detects
`backport-to-*` labels added or re-added on already merged PRs and dispatches
the same repository's existing workflow with `task=backport` and the source PR
number using its built-in `GITHUB_TOKEN`. This is automatic polling, not an
instant label webhook. It works for historical merges as well as future PRs,
without enabling the restricted public-repository `pull_request_target` event.

The central **Backport Reconciliation** workflow still runs every 15 minutes.
It maintains the exception register and reports on
[`configs/central-ci-apps.json`](../configs/central-ci-apps.json). It dispatches
legacy callers until the updated template is installed on their default branch;
once installed, it reports `repository_local` and leaves dispatch and follow-up
label repair to the app's local scanner, preventing competing writers.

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

- Roll out the updated `templates/workflows/aakvatech-ci.yml` via
  `configs/onboard-central-ci.json` (hotfix branches only, then release backports).
  A schedule only runs if the caller is on the repository's default branch;
  for PropMS this is `version-16-hotfix`. Keep Actions enabled and allow the
  caller's requested Actions/Issues/Pull requests permissions. The local
  scanner needs no additional repository secret.
- `BACKPORT_MONITOR_TOKEN`: read access to registered apps' repository
  contents/branches and pull requests, plus Issues write access in
  frappe-maintenance for the durable exception register.
- For legacy callers only, optional `BACKPORT_RETRY_TOKEN`: write access to
  Actions (workflow dispatch) and Pull requests (label repair) in registered
  apps. If omitted, the monitor token must also have those permissions.
  Local-enabled callers do not need this token. Scope credentials to only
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

The scanner selects at most one eligible source PR per repository per scan
(to avoid replacing pending jobs in the existing repo concurrency group).
Fresh, never-attempted requests precede previously attempted sources, with
merge timestamp/PR number as the tie break. Older open, closed-unmerged,
orphaned, cooling-down or exhausted backports do **not** block other sources,
even on the same destination. A source with multiple missing targets is
dispatched only when its own targets are eligible. A true content dependency
may still cause a cherry-pick conflict; it is reported and retried only
according to the cooldown and attempt budget.
Manual and merge-triggered requests run independently, with the same
execution-time routing and duplicate checks.

- A linked merged PR (including explicit historical manual recovery PRs)
  is completed. An open linked PR is awaiting review. Closed-unmerged PRs
  and an orphaned deterministic backport branch require human review.
- Candidate history is searched independently of the source lookback.
  Only explicit source attribution in the first body paragraph is used;
  copied nested descriptions are not mistaken for the original source.
- A reservation is written **before** dispatch: a central exception issue for
  legacy callers, or an app-local bot-authored comment on the original PR for
  local callers. The local scanner accepts only its bot's exact markers and
  updates the existing comment for subsequent attempts. The retry interval is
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

### Rollout verification

After merging the updated caller on the default hotfix branch, use a reviewed
merged PR not yet backported as a pilot. Add its backport label, observe the
next scheduled Aakvatech CI run and its local-backport-reconciliation artifact,
then confirm a single linked PR or an explicit conflict report. Confirm a second
independent request progresses while the first remains unresolved. Do not
remove the original label until the backport merges or is intentionally cancelled.
