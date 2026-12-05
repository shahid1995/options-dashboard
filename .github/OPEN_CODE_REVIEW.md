# OpenCodeReview GitHub PR Reviewer

## Overview

OpenCodeReview is configured as an independent AI code reviewer for StrikeNova pull requests. It provides repository-aware analysis, line-level inline comments, and one review summary per reviewed commit.

The reviewer is **per-commit, not per-PR-head**: every executing workflow run enumerates the pull request's *current* commit list and reviews each commit that does not already carry a valid completion record. Each reviewed commit gets its own non-sticky summary comment that names and links that exact commit, so a historical commit review can never be mistaken for the current head review.

For the audit that motivated this architecture, see the review-publication audit referenced from PR #165.

## Installation

### Workflow

**Path:** `.github/workflows/open-code-review.yml`

**Publisher source:** pinned commit `a758d9cbfb689937c7857ad64b2dd66adb58c0c2` (OpenCodeReview v1.12.11), fetched from its immutable source archive. The archive download is HTTPS-only (SonarCloud S6506) and the helper script is verified in two stages:

1. `OCR_PUBLISHER_SCRIPT_SHA256` — the **unmodified upstream** `scripts/github-actions/post-review-comments.js` digest `1d5decf90627353f1e7a2cad291d4ee4ec0a661d9724b93b2d7d5246f33462e2`, checked before any local change is applied.
2. `OCR_PUBLISHER_PATCHED_SHA256` — the digest of the **repository-owned patch**'s output, `b74f687fea60b13f6e831f1731f4e65da38a42c45858f9cf6e7204700a7f2ab2`, checked before the script is executed (`sha256sum -c -`).

**The patched file is not, and must never be claimed to be, the upstream file.** The patch is applied by the "Apply repository-owned publisher patch and verify patched digest" step, which only matches exact, asserted-unique anchors and fails the job if an anchor is missing or ambiguous. After patching, the workflow also runs `node --check` on the result. Any upstream change breaks patching loudly instead of silently executing unverified code.

After verifying the upstream helper's SHA-256, the workflow copies only that self-contained helper into a clean execution directory; the pinned helper uses only Node's built-in `crypto` module, so other archive members cannot enter its module-resolution path.

The patch is limited to publication mechanics and adds three inputs to the publisher:

| Added input | Purpose |
|---|---|
| `runTagOverride` | Deterministic per-commit run tag so a retry in a different workflow run updates the same summary comment instead of creating a second one. |
| `summaryMarkerPending` | Versioned marker written into the summary anchor at creation time. |
| `summaryMarkerFinal` | Versioned marker that replaces the pending marker in the same comment update that publishes the final summary, and only when the publisher's own failure counter is zero. |
| `commitAttribution` | "Reviewed commit: [\<sha\>](commit URL) — run …, attempt …" line injected into every summary body. |

It also converts silent page-cap truncation into a fail-closed error (see *Pagination and lookup integrity*).

**OCR CLI Version:** `1.12.11` (pinned for reproducibility). The workflow accepts exactly one standalone `1.12.11` version token and requires `ocr review --help` to advertise every option it passes (`--commit`, `--format`, `--timeout`, `--concurrency`, `--effort`, `--rule`, `--audience`). The complete job is bounded to 60 minutes; a timeout or failed upstream step leaves affected commits without terminal markers for retry.

### Triggers

The workflow automatically runs on:
- `pull_request_target`: opened, synchronize, reopened, ready_for_review
- `issue_comment`: created (restricted — see Security section)

### Manual Trigger

Comment on any pull request with:
- `/open-code-review`
- `@open-code-review`

A manual trigger reviews **all currently pending commits** the same way an automatic trigger does; it does not scope the run to the comment or to a single commit. There is no separate per-commit manual command, and no command that re-reviews an already-completed commit (see *Manual re-review semantics*).

**Restrictions:** Manual trigger requires:
- Comment is attached to a pull request (not an issue)
- Comment contains the exact trigger phrase
- Comment author has OWNER, MEMBER, or COLLABORATOR association

## Security

### GitHub Permissions

```yaml
permissions:
  contents: read
  pull-requests: write
```

- **contents: read** — Required to fetch PR diff and repository context
- **pull-requests: write** — Required to post inline review comments and summary

### Secret Handling

- LLM credentials are stored as GitHub Actions secrets/variables
- Secrets are only exposed to the OpenCodeReview step
- No credentials are committed to the repository
- `GITHUB_TOKEN` is automatically provided by GitHub Actions, and it is never persisted into `.git/config` because the workflow does not use `actions/checkout`

### Fork/PR Security

The workflow uses `pull_request_target` which:
- Runs in the context of the base repository (not the fork)
- Has access to secrets (required for LLM API calls)
- Reviews PR code as untrusted input
- Does not execute PR code
- Uses no `actions/checkout` in the privileged job: the trusted base tree is materialized from the resolved base ref and PR code is fetched only as read-only git objects, so no repository credential is present in the workspace while third-party code runs
- Installs the pinned CLI with `--ignore-scripts`, so package lifecycle scripts never execute in the privileged job
- Reads the review rules from the repository's **default branch** (materialized with `git show`, never `actions/checkout`), so a PR that targets a non-default branch cannot weaken the rules applied to it
- Verifies the installed CLI reports exactly the pinned version and advertises every option the review step uses, before any review runs
- Runs the CLI with `--audience agent` (summary-only output) and redacts the LLM token from captured stderr before writing it to disk

### Issue Comment Trigger Restriction

The workflow does NOT execute for arbitrary issue comments. The job's `if`
condition requires that the event is attached to a pull request, that the comment
body is exactly `/open-code-review` or `@open-code-review`, that the commenter is
not a bot, and that the commenter's author association is `OWNER`, `MEMBER` or
`COLLABORATOR`. `pull_request_target` runs are likewise limited to same-repository
PRs or PRs opened by one of those associations; the authoritative condition is in
`.github/workflows/open-code-review.yml`.

This prevents:
- Arbitrary users from triggering reviews
- Spending the OpenRouter credential without authorization
- Running reviews on non-PR comments

### What OpenCodeReview Does NOT Do

- ❌ Modify application source code
- ❌ Merge PRs
- ❌ Deploy anything
- ❌ Alter product architecture
- ❌ Override ADRs
- ❌ Access production systems

## Configuration

### Required Secrets and Variables

Configure in **Settings → Secrets and variables → Actions**:

| Name | Type | Description |
|------|------|-------------|
| `OCR_LLM_URL` | Secret | OpenRouter endpoint: `https://openrouter.ai/api/v1/chat/completions` |
| `OCR_LLM_AUTH_TOKEN` | Secret | OpenRouter API key |
| `OCR_LLM_MODEL` | Variable | Model slug (e.g., `openai/gpt-4o`) |
| `OCR_LLM_USE_ANTHROPIC` | Variable | `false` for OpenRouter (OpenAI-compatible) |

### LLM Protocol

The workflow explicitly sets `llm_protocol: openai` for OpenRouter compatibility.

## Capabilities Enabled

| Feature | Status | Configuration |
|---------|--------|---------------|
| Inline review | ✅ Enabled | Default behavior |
| Per-commit summary | ✅ Enabled | `stickySummary: false`, `runTagOverride: pr<N>-commit-<sha>` |
| Sticky summary | ❌ Disabled | `sticky_summary: 'false'` — each commit keeps its own summary |
| Incremental review | ✅ Enabled | `incremental: true` |
| Manual trigger | ✅ Enabled | `/open-code-review` or `@open-code-review` |
| Artifacts upload | ✅ Enabled | per-commit result JSON (`*.json`) |
| Review effort | ✅ High | `--effort high` |
| Review concurrency | ✅ 5 | `--concurrency 5` |
| Commit coverage | ✅ All pending commits | API enumeration per run |
| Completion markers | ✅ v3 | in-comment, bot-validated |
| Custom rules | ✅ Enabled | `.github/open-code-review-rules.json` from the **default branch** |

## Custom Rules

Custom rules are defined in `.github/open-code-review-rules.json` and focus on:

- **Security**: Credential exposure, SQL injection, authentication/authorization, session handling, broker token exposure
- **Database**: Alembic migrations, transaction boundaries, race conditions, query patterns
- **Financial**: Decimal precision, GEX conventions, timezone handling, server-authoritative paper trading
- **WebSocket**: Session authentication, connection cleanup
- **API**: Error handling, HTTP status codes, rate limiting
- **Testing**: Test coverage, regression tests, security tests
- **Performance**: Query limits, database indexes
- **Maintainability**: Environment-based configuration, type hints

At review time the rules file is read from the repository's default branch and
copied to `.ci-tools/strikenova-review-rules/.github/open-code-review-rules.json`,
which is the path passed to `ocr review --rule`. Editing the rules on a feature
branch therefore does not change the rules applied to that branch's PRs.

## Review Flow

```
PR event (opened/synchronize/reopened/ready_for_review) or manual comment
        ↓
Join stable per-PR concurrency group (cancel-in-progress: false)
        ↓
Enumerate the PR's CURRENT commit list via the API (fail closed if the list
cannot be proven complete), scan PR comments for valid v3 completion markers
        ↓
Skip commits whose marker is terminal (`complete`, or policy-terminal `skipped`)
        ↓
Materialize the trusted PR base tree, then the review rules from the repository's
DEFAULT branch (git only, no PR code checked out, no repository credential)
        ↓
For each remaining commit, independently:
    ocr review --commit <sha> (JSON result, manifest resolved_head must equal sha)
        ↓
Publish inline comments + that commit's own non-sticky summary comment
(summary is created first with a `pending` marker, then updated in place with
 the final body and terminal marker; attribution line names the commit)
        ↓
Re-read the summary comment and validate author, anchor, marker, SHA, state and run id
        ↓
Fail the job if any commit did not reach a terminal, validated state
```

## Artifacts

- `ocr-per-commit-reviews-<run_id>-<run_attempt>` — one `<sha>.json` result per attempted commit. Only `*.json` is uploaded; the per-commit stderr logs stay in the runner's temporary directory (they are still redacted, see below).

Download from the workflow run's **Artifacts** section. Artifacts contain model findings for reviewed commits only; no credentials or tokens are written to them.

## Concurrency

```yaml
concurrency:
  group: open-code-review-pr-${{ github.event.pull_request.number || github.event.issue.number }}
  cancel-in-progress: false
```

The group is the **PR number only** — it is identical for `pull_request_target` and
`issue_comment`, contains no head SHA and no comment id, and carries no workflow-run
identity. Properties that follow from it:

- Automatic and manual reviews of the same PR serialize instead of racing.
- A run that is already reviewing is never cancelled (`cancel-in-progress: false`).
- Different PRs never share a group.
- GitHub keeps at most one **pending** run per group and replaces an existing pending
  run when a newer one arrives. This repository accepts that default behaviour; the
  workflow does not use `queue: max`, which would be a separate operational decision.

The old per-head design (`<pr>-<head sha>`) is superseded: it allowed concurrent
reviews whose summaries could interleave, and it made a superseded pending run lose
commits. Both failure modes are handled by the per-PR group plus per-run enumeration.

### Coverage after pending-run replacement

Because GitHub can replace a pending run, a run may never observe some individual
push event. That is acceptable here only because of two properties:

1. Every executing run enumerates the PR's **current** commit list from the GitHub
   API (`pulls.listCommits`, paginated at 100 per page) and reviews every commit that
   lacks a valid terminal marker. It never reviews only the triggering event's commit.
2. A commit that is present in the PR's current history therefore cannot be skipped
   because multiple pushes were coalesced into one surviving run.

### Enumeration limits (documented, fail-closed)

- The `pulls.listCommits` endpoint returns at most 250 commits. If the paginated list
  reaches 250 the workflow aborts with a diagnostic instead of claiming the list is
  complete.
- If GitHub's `pr.commits` count exceeds the enumerated list length, the run aborts.
- If the last enumerated commit is not the current `head.sha`, the run aborts (stale or
  unordered list).
- A pull request whose size exceeds these limits is **not reviewed**, loudly, rather
  than partially reviewed silently.

### Force-push coverage boundary

A commit that a force-push removes from the PR history is no longer enumerable, so its
review status is never revisited. If it was reviewed before the force-push, its summary
comment remains on the PR and continues to identify its own SHA; it will not be
deleted. If it was never reviewed, it can no longer be reviewed by this workflow.
The workflow therefore does **not** claim that every commit ever pushed to a branch was
reviewed — only that every commit in the PR's current history carries a terminal,
validated record.

## Per-commit summaries and completion markers

### Identity

Each reviewed commit gets its own non-sticky summary comment. Every summary body
contains, in the same comment:

- the repository/PR context implied by the comment anchor,
- an attribution line `Reviewed commit: [<full sha>](https://github.com/<owner>/<repo>/commit/<sha>) — run <id>, attempt <n>`,
- the review status of that commit,
- exactly one versioned machine-readable marker:

```html
<!-- opencode-review-commit:v3:<40-hex sha>:<complete|skipped|pending>:<run-id>:<run-attempt> -->
```

Marker version `v3` (not `v2`) exists because v2 carried no run identity, so a marker
could not be tied to the run that produced it for audit purposes.

### Marker and summary are co-published

The publisher creates the summary comment **before** the review's inline comments
(the "summary anchor") and rewrites it once the review is done. The workflow patch
places a marker inside that comment's own create request and its own update request:

1. Anchor creation writes the summary body plus `<sha>:pending:<run>`.
2. Finalization writes the final body plus either `<sha>:complete:<run>` /
   `<sha>:skipped:<run>` (terminal) or the `pending` marker again for a partial
   review.

The patch only emits a terminal marker when the publisher's own `stats.failed === 0`,
and the workflow additionally refuses completion when the publisher reports
`comments_failed != 0`. A `complete` marker can therefore not attest to a review whose
required publication calls failed. There is no second "marker comment"; the previous
implementation's window between summary and marker publication is gone.

### Validation

Before a marker suppresses a review, the resolver requires **all** of:

| Check | Requirement |
|---|---|
| Author identity | `user.login == 'github-actions[bot]'` **and** `user.type == 'Bot'` |
| Anchor | `html_url == https://github.com/<owner>/<repo>/pull/<pr>#issuecomment-<id>` |
| Marker count | exactly one v3 marker in the body |
| SHA | the marker SHA is in the PR's current commit list |
| Commit link | the body contains `https://github.com/<owner>/<repo>/commit/<sha>` |
| State | `complete` is terminal; `skipped` is terminal **only** with the documented policy reason (`No supported files changed`); `pending` is never terminal |
| Run metadata | marker carries a positive run id and run attempt |

A human comment, a comment from any other app or bot, a marker for a SHA outside the
current history, a body linking a different commit, or a marker without run metadata
is ignored, so it can never suppress a legitimate review. The publish step re-reads the
comment it just wrote (`issues.getComment`) and repeats the same checks, including that
the marker carries *this* run id and attempt, before it counts the commit as covered.

### Terminal-state semantics

| State | Meaning | Retried later? |
|---|---|---|
| `complete` | Review finished and its summary was published and verified | No |
| `skipped` | Policy-terminal: the commit's own diff contained no files the reviewer supports (a commit's diff cannot change) | No |
| `pending` | Review published partially, or finalization did not complete | Yes |
| no marker / non-terminal marker | Review failed before publication, or publication failed | Yes |

A transient failure — CLI error, `git` object mismatch, invalid JSON, `partial`
terminal state, missing manifest SHA, publisher exception, failed inline write,
unverifiable summary — never produces a terminal marker and never suppresses a retry.

## Retry, recovery and duplicate publication

### Recovery paths

| Situation | Behaviour |
|---|---|
| Review fails before publication | No comment, no marker; commit stays pending; the job fails |
| Inline comments publish, summary finalization fails | Anchor still holds a `pending` marker; commit stays pending; summary comment is reusable |
| Summary publishes, later bookkeeping fails | Marker already terminal inside the comment; the next run validates it and skips the commit |
| Comment created but response lost | The next run validates the marker it finds rather than trusting the lost response; a missing terminal marker means a retry, not a completion claim |
| Runner terminates mid-run | Whatever was published keeps its pending/final marker as written; unmarked commits are retried |
| Retry in a later workflow run | The deterministic tag `pr<N>-commit-<sha>` makes the publisher find the existing summary comment and update it in place, so the retry does not add a second summary |
| Two events close together | Serialized by the per-PR concurrency group; the later run re-enumerates and reviews whatever the first left unmarked |
| Manual + automatic overlap | Same group; same per-commit logic; no cancellation |
| Terminal marker on a missing/malformed summary | Resolution ignores any marker that fails the table above and re-reviews the commit |
| Policy changes after a `skipped` marker | Not re-reviewed automatically; a policy change is a manual decision, see below |

### What is guaranteed, and what is not

- **Strictly guaranteed by the implementation:** a terminal marker is only ever written
  inside the same comment body as its summary, only for a manifest-verified commit SHA,
  and only after the publisher reports zero failed comment writes; markers for other
  repositories, PRs, authors or SHAs are never accepted.
- **Guaranteed under the stated concurrency assumption** (one workflow, per-PR group,
  `cancel-in-progress: false`): reviews of the same PR never publish concurrently, so a
  single execution path owns publication for a PR at a time.
- **Best-effort / effectively-once:** duplicate suppression is *not* exactly-once.
  GitHub provides no atomic "create comment if absent". Two publishers could in
  principle both observe an absent marker and both create a summary; the per-PR group
  makes that window practically unreachable, and the deterministic tag makes any
  duplicate detectable and updatable, but the workflow does not claim an API guarantee
  that does not exist. For the same reason, issue-comment scans are subject to GitHub's
  eventual consistency, so a marker created milliseconds earlier could be missed.
- **Not guaranteed:** review of commits removed from the PR history by a force-push;
  review of PRs whose commit list exceeds the documented API limit; exactly-once
  comment creation; any live `pull_request_target` verification before merge.

## Pagination and lookup integrity

The upstream publisher's `readAllPages` stopped after 50 pages of 100 items and
silently treated the truncated result as complete. For issue comments that meant a
completion marker on a later page could be missed, and for review comments that meant
a partial scan.

The repository patch makes it fail closed. When a page returns a full 100 items and the
page cap is reached, it throws with an actionable diagnostic naming the tag, the page
count and the accumulated item count instead of returning a partial list. Every caller
(`listIssueComments`, `listReviews`, `listReviewComments`) now either sees a complete
list or a failure:

- a failed lookup aborts publication (`postSummary`, `finalizeSummary` degrade as before
  rather than risk a duplicate),
- the workflow's own enumeration uses `github.paginate` and its own fail-closed guards,
- no code path interprets an incomplete scan as "this SHA has no marker".

GitHub's own API limits are the reason the caps exist (issue/review comment listing is
paginated at 100 items per page; a PR's commit listing is capped at 250 items). The
workflow therefore refuses, rather than guesses, when a list cannot be proven complete.

## Manual re-review semantics

- `/open-code-review` and `@open-code-review` run the same per-commit pass as an
  automatic event: every commit without a terminal marker is reviewed.
- There is **no** command to re-review an already-complete commit, and none is invented
  here. Because `complete` is terminal, manually re-running on a PR whose head is
  already complete will not produce a second review of that commit.
- Whether a maintainer needs a way to force re-review of a completed commit (for
  example after a rules change) is an open product decision for the founder. Until that
  decision is made, the documented behaviour above is authoritative.

## Troubleshooting

### Common Issues

1. **Job fails / "Failed to parse OCR output"**
   - Check `OCR_LLM_URL` and `OCR_LLM_AUTH_TOKEN` are set correctly
   - Inspect the uploaded `ocr-stderr.log` artifact

2. **"Cannot find merge-base"**
   - Ensure `permissions: contents: read` is set
   - Verify the base branch is accessible

3. **Review comments not on expected lines**
   - Comments are attached to the PR head commit
   - If the PR was force-pushed mid-review, GitHub rejects inline posts
   - The comment is rendered in the summary instead

4. **No summary or comments at all**
   - Confirm `permissions: pull-requests: write` is set
   - Verify `github_token` has the required scopes

### Debugging

- **Artifacts**: Download `ocr-review-result-*.json` and `ocr-stderr.log` from the run
- **Step log**: The "Run OpenCodeReview" step prints JSON result and stderr
- **Action outputs**: `comments_total`, `comments_inline`, `comments_skipped`, `comments_routed`, `comments_failed`, `comments_resolved`, `summary_comment_url`
- **GitHub step debug**: Set repository secret `ACTIONS_STEP_DEBUG=true`

## Updating

To update OpenCodeReview:

1. Check the [releases page](https://github.com/alibaba/open-code-review/releases)
2. Update the pinned publisher commit SHA, the upstream `post-review-comments.js` digest and the CLI version together
3. Re-derive and update `OCR_PUBLISHER_PATCHED_SHA256` from the patched output — never reuse the upstream digest for the patched file
4. Re-check that every patch anchor still matches exactly once; the patch step fails loudly if upstream moved
5. Run `node --test tests/open-code-review/*.test.mjs` and a real PR before merging

## Verification

### Local Validation

```bash
# Validate YAML syntax
python3 -c "import yaml; yaml.safe_load(open('.github/workflows/open-code-review.yml', 'r'))"

# Validate JSON syntax
python3 -c "import json; json.load(open('.github/open-code-review-rules.json', 'r'))"

# Focused workflow suites; PyYAML and the checked-in patched publisher are required.
OCR_PATCHED_PUBLISHER=/path/to/patched/post-review-comments.js \
  node --test tests/open-code-review/*.test.mjs
```


The focused suites extract the workflow's own inline scripts and exercise them against
stubbed GitHub API clients. They prove the resolver, marker validation, patching and
gates behave as documented; they cannot prove live GitHub behaviour.

The `.github/workflows/open-code-review-selftest.yml` workflow runs the same suite in CI
on any pull request that touches the review workflow, its rules or these tests. It builds
the publisher by executing the review workflow's own preparation steps (pinned upstream
archive, both digests verified) and passes that file as `OCR_PATCHED_PUBLISHER`, so the
publisher suites run on the real patched bytes rather than being skipped. It uses
`pull_request` with a read-only token because the tests execute code from the PR.

### GitHub Actions Verification

1. Create a test PR
2. Verify the workflow triggers
3. Check that each pending commit produced its own summary, with its own SHA, commit link and exactly one v3 marker
4. Verify inline comments appear (if findings exist)
5. Verify artifacts are uploaded
6. Test manual trigger with `/open-code-review` and confirm it reviews only unmarked commits
7. Confirm the job log shows the default-branch rules path and that `--audience agent` was used

### Post-merge live verification (required)

`pull_request_target` always executes the workflow definition from the **default
branch**, so the rewritten workflow cannot be exercised on PR #165 or #168 before
merge. Static suites passing is not evidence that it works live. After merge, verify on
a real PR:

1. Open/update a two-commit PR and confirm two summaries, each naming its own commit.
2. Push a third commit and confirm only that commit is reviewed.
3. Trigger `/open-code-review` and confirm no completed commit is re-reviewed.
4. Re-run a failed job and confirm no duplicate summary appears for a completed SHA.
5. Force-push and record what happens to reviews of removed commits.

## Other Reviewers

OpenCodeReview operates independently alongside:
- **CodeRabbit** — AI code review
- **Greptile** — AI code review
- **CI/tests** — Automated testing
- **Human/authorized agent** — Final decision

No AI reviewer depends on another. Each provides independent analysis.
