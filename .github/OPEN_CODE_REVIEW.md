# OpenCodeReview GitHub PR Reviewer

## Overview

OpenCodeReview is configured as an independent AI code reviewer for StrikeNova pull requests. It provides repository-aware analysis, line-level inline comments, PR summaries, and incremental non-destructive review behavior.

## Installation

### Workflow

**Path:** `.github/workflows/open-code-review.yml`

**Publisher source:** pinned commit `a758d9cbfb689937c7857ad64b2dd66adb58c0c2`, fetched from its immutable source archive. The `scripts/github-actions/post-review-comments.js` helper that is executed is verified against a pinned SHA-256 digest before use.

**OCR CLI Version:** `1.12.9` (pinned for reproducibility)

### Triggers

The workflow automatically runs on:
- `pull_request_target`: opened, synchronize, reopened, ready_for_review
- `issue_comment`: created (restricted — see Security section)

### Manual Trigger

Comment on any pull request with:
- `/open-code-review`
- `@open-code-review`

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

### Issue Comment Trigger Restriction

The workflow does NOT execute for arbitrary issue comments. The `if` condition enforces:

```yaml
if: |
  github.event_name == 'pull_request_target' ||
  (
    github.event_name == 'issue_comment' &&
    github.event.issue.pull_request != null &&
    (
      contains(github.event.comment.body, '/open-code-review') ||
      contains(github.event.comment.body, '@open-code-review')
    ) &&
    (
      github.event.comment.author_association == 'OWNER' ||
      github.event.comment.author_association == 'MEMBER' ||
      github.event.comment.author_association == 'COLLABORATOR'
    )
  )
```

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
| PR summary | ✅ Enabled | Default behavior |
| Incremental review | ✅ Enabled | `incremental: 'true'` |
| Sticky summary | ✅ Enabled | `sticky_summary: 'true'` |
| Manual trigger | ✅ Enabled | `/open-code-review` or `@open-code-review` |
| Artifacts upload | ✅ Enabled | `upload_artifacts: 'true'` |
| Review effort | ✅ High | `effort: high` |
| Concurrency | ✅ 5 | `review_concurrency: 5` |
| Repository context | ✅ Enabled | Default behavior |
| Progress logging | ✅ Enabled | `stream_progress: 'true'` |
| Custom rules | ✅ Enabled | `.github/open-code-review-rules.json` |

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

## Review Flow

```
GitHub PR Opened/Updated
        ↓
OpenCodeReview Triggered
        ↓
OCR Installs & Configures LLM (OpenRouter)
        ↓
Repository-Aware Diff Analysis
        ↓
Custom Rules Applied
        ↓
Inline Comments Posted (if findings)
        ↓
Summary Comment Posted (sticky)
        ↓
Artifacts Uploaded
```

## Artifacts

When enabled, the following artifacts are uploaded:
- `ocr-review-result-<run_id>-<run_attempt>` — Raw JSON review result
- `ocr-stderr.log` — OCR stderr log

Download from the workflow run's **Artifacts** section.

## Concurrency

```yaml
concurrency:
  group: open-code-review-${{ github.event.pull_request.number || github.event.issue.number }}-${{ github.event.pull_request.head.sha || github.event.comment.id || github.run_id }}
  cancel-in-progress: false
```

- Every PR head SHA gets its own concurrency group, so a review for a newer commit
  never cancels a review already running for an earlier commit
- Manual `/open-code-review` requests use their comment ID as the suffix, so they
  neither block nor cancel automatic reviews (and vice versa)
- Runs for different PRs never share a group
- Repeated triggers for the same PR and head SHA join one group; GitHub keeps at most
  one *pending* run per group, so duplicate requests are replaced rather than queued
- `cancel-in-progress: false` is deliberate: a cancelled run can stop between posting
  inline comments and updating the sticky summary, and the review of an earlier commit
  is still wanted
- Trade-off: reviews of successive commits on one PR run concurrently, so a review of
  an older commit can finish after a newer one and briefly overwrite the sticky
  summary until the newer run completes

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
2. Update the pinned publisher commit SHA and the `post-review-comments.js` SHA-256 digest in the workflow
3. Update `ocr_version` to match the new CLI version
4. Test on a PR before merging

## Verification

### Local Validation

```bash
# Validate YAML syntax
python3 -c "import yaml; yaml.safe_load(open('.github/workflows/open-code-review.yml', 'r'))"

# Validate JSON syntax
python3 -c "import json; json.load(open('.github/open-code-review-rules.json', 'r'))"
```

### GitHub Actions Verification

1. Create a test PR
2. Verify the workflow triggers
3. Check the OpenCodeReview step completes
4. Verify inline comments appear (if findings exist)
5. Verify summary comment is posted
6. Verify artifacts are uploaded
7. Test manual trigger with `/open-code-review`

## Other Reviewers

OpenCodeReview operates independently alongside:
- **CodeRabbit** — AI code review
- **Greptile** — AI code review
- **CI/tests** — Automated testing
- **Human/authorized agent** — Final decision

No AI reviewer depends on another. Each provides independent analysis.
