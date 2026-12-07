import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { blocksNamed, jobEnv, makeCore, readWorkflow, runGithubScript, tempDirectory } from './workflow.mjs';

const publishSource = blocksNamed(readWorkflow(), 'Publish one PR review and summary per commit')[0].text;
const OWNER = 'shahid1995';
const REPO = 'options-dashboard';
const PR = 42;
const SHA = 'a'.repeat(40);
const OTHER_SHA = 'b'.repeat(40);
const COMMENT_URL = `https://github.com/${OWNER}/${REPO}/pull/${PR}#issuecomment-`;

// The workflow requires the pinned publisher at this exact path inside the
// workspace. The tests install a stub there that honours the same contract:
// it writes the pending marker at anchor creation, replaces it with the final
// marker on finalization, and reports `summary_comment_url` / `comments_failed`.
const STUB_SOURCE = `
const fs = require('fs');
exports.runPostReviewComments = async (options) => {
  const spec = (JSON.parse(fs.readFileSync(options.resultPath, 'utf8')) || {}).stub || {};
  const join = (parts) => parts.filter(Boolean).join('\\n\\n');
  const created = await options.github.rest.issues.createComment({
    owner: '${OWNER}',
    repo: '${REPO}',
    issue_number: options.prNumber,
    body: join([options.commitAttribution, spec.extraText, options.summaryMarkerPending]),
  });
  if (options.summaryMarkerFinal) {
    await options.github.rest.issues.updateComment({
      owner: '${OWNER}',
      repo: '${REPO}',
      comment_id: created.data.id,
      body: join([options.commitAttribution, spec.extraText, spec.finalMarkerOverride || options.summaryMarkerFinal, spec.finalExtraText]),
    });
  }
  options.core.setOutput('summary_comment_url', spec.summaryUrlOverride === undefined ? created.data.html_url : spec.summaryUrlOverride);
  options.core.setOutput('comments_failed', spec.commentsFailed === undefined ? '0' : String(spec.commentsFailed));
  if (spec.throwAfterCreate) throw new Error('publisher failed after creating the anchor');
  globalThis.__ocrLastCall = { runTagOverride: options.runTagOverride, commitAttribution: options.commitAttribution };
};
`;

function makeWorkspace() {
  // Under the suite's shared root, which is removed when the process exits, so a
  // workspace per test does not leak a temp directory per case.
  const workspace = mkdtempSync(path.join(tempDirectory(), 'ocr-publish-test-'));
  const helperDir = path.join(workspace, '.ci-tools', 'open-code-review-action-source', 'scripts', 'github-actions');
  mkdirSync(helperDir, { recursive: true });
  writeFileSync(path.join(helperDir, 'post-review-comments.js'), STUB_SOURCE);
  // No shared stderr file: publish() writes a per-item `result-<n>.stderr.log` for
  // each commit, so a single workspace-level file would only mislead.
  const outcomesPath = path.join(workspace, 'outcomes.json');
  return { workspace, outcomesPath };
}

function makeGithub({ spec }) {
  const comments = new Map();
  let nextId = 1000;
  return {
    comments,
    rest: {
      issues: {
        createComment: async ({ body }) => {
          const id = nextId;
          nextId += 1;
          const comment = {
            id,
            body,
            html_url: `${COMMENT_URL}${id}`,
            user: { login: 'github-actions[bot]', type: 'Bot' },
          };
          comments.set(id, comment);
          return { data: { ...comment } };
        },
        updateComment: async ({ comment_id: id, body }) => {
          const existing = comments.get(id);
          if (!existing) throw new Error(`no such comment: ${id}`);
          existing.body = body;
          return { data: { ...existing } };
        },
        getComment: async ({ comment_id: id }) => {
          const existing = comments.get(id);
          if (!existing) throw new Error(`no such comment: ${id}`);
          const returned = { ...existing };
          if (spec.authorOverride) returned.user = { login: spec.authorOverride, type: spec.authorOverride === 'github-actions[bot]' ? 'Bot' : 'User' };
          if (spec.urlOverride) returned.html_url = spec.urlOverride;
          return { data: returned };
        },
      },
    },
  };
}

const ENV_KEYS = [
  'GITHUB_WORKSPACE',
  'GITHUB_WORKSPACE_DIR',
  'RUNNER_TEMP_DIR',
  'OUTCOMES_PATH',
  'PR_NUMBER',
  'OCR_SKIP_REASON',
];

async function publish({
  published,
  spec = {},
  runId = 900,
  runAttempt = 1,
  prNumber = PR,
  outcomesOverride,
  outcomesPathOverride,
}) {
  const { workspace, outcomesPath } = makeWorkspace();
  // Each attempt reads its own result file, so a per-commit publisher outcome
  // (including a per-commit failure) can be modelled independently.
  const items = published.map((item, index) => {
    const itemResultPath = path.join(workspace, `result-${index}.json`);
    writeFileSync(
      itemResultPath,
      JSON.stringify({ findings: [], stub: { ...spec, ...(item.spec || {}) } }),
    );
    // Each item gets its own stderr file too, mirroring the per-item result file: with a
    // shared path a later item's log would clobber or read an earlier item's.
    const itemStderrPath = path.join(workspace, `result-${index}.stderr.log`);
    writeFileSync(itemStderrPath, '');
    return {
      sha: SHA,
      stderrPath: itemStderrPath,
      complete: true,
      skipped: false,
      ...item,
      resultPath: itemResultPath,
    };
  });
  const resolvedOutcomesPath = outcomesPathOverride ?? outcomesPath;
  const outcomes = outcomesOverride === undefined ? { published: items, failures: [] } : outcomesOverride;
  // A relative override is the subject of a refusal test: writing it would drop a file
  // in the repository root, so only the absolute paths this suite means to use exist.
  if (path.isAbsolute(resolvedOutcomesPath)) {
    writeFileSync(
      resolvedOutcomesPath,
      typeof outcomes === 'string' ? outcomes : JSON.stringify(outcomes),
    );
  }

  const previous = Object.fromEntries(ENV_KEYS.map((key) => [key, process.env[key]]));
  process.env.GITHUB_WORKSPACE = workspace;
  process.env.GITHUB_WORKSPACE_DIR = workspace;
  process.env.RUNNER_TEMP_DIR = workspace;
  process.env.OUTCOMES_PATH = resolvedOutcomesPath;
  process.env.PR_NUMBER = String(prNumber);
  process.env.OCR_SKIP_REASON = jobEnv('OCR_SKIP_REASON');
  const core = makeCore();
  const github = makeGithub({ spec });
  const context = { repo: { owner: OWNER, repo: REPO }, runId, runAttempt };
  try {
    await runGithubScript(publishSource, { github, context, core });
  } finally {
    for (const key of ENV_KEYS) {
      if (previous[key] === undefined) delete process.env[key];
      else process.env[key] = previous[key];
    }
  }
  return { outputs: core.outputs, core, github, comments: [...github.comments.values()] };
}

test('a completed commit publishes one summary carrying a complete marker and its own commit link', async () => {
  const { outputs, comments } = await publish({ published: [{ complete: true }] });
  assert.equal(outputs.completion_markers, '1');
  assert.equal(outputs.failure_count, '0');
  assert.equal(comments.length, 1);
  const body = comments[0].body;
  assert.match(body, new RegExp(`<!-- opencode-review-commit:v3:${SHA}:complete:900:1 -->`));
  assert.ok(body.includes(`https://github.com/${OWNER}/${REPO}/commit/${SHA}`), 'summary must link the reviewed commit');
  assert.match(body, /Reviewed commit: \[`a{40}`\].* — run 900, attempt 1/);
  assert.doesNotMatch(body, /:pending:/, 'the final body must not keep the pending marker');
});

test('the deterministic per-SHA tag keeps retries on the same summary identity', async () => {
  const first = await publish({ published: [{ complete: true }], runId: 900, runAttempt: 1 });
  const firstCall = globalThis.__ocrLastCall;
  const second = await publish({ published: [{ complete: true }], runId: 901, runAttempt: 2 });
  const secondCall = globalThis.__ocrLastCall;
  assert.equal(firstCall.runTagOverride, `pr${PR}-commit-${SHA}`);
  assert.equal(secondCall.runTagOverride, firstCall.runTagOverride, 'tag must not depend on the run');
  assert.notEqual(first.comments[0].body, second.comments[0].body, 'a later run re-publishes with its own run identity');
  assert.equal(first.outputs.failure_count, '0');
  assert.equal(second.outputs.failure_count, '0');
});

test('a policy-terminal skip is marked skipped and counted', async () => {
  const { outputs, comments } = await publish({
    published: [{ complete: false, skipped: true }],
    spec: { extraText: jobEnv('OCR_SKIP_REASON') },
  });
  assert.equal(outputs.completion_markers, '1');
  assert.equal(outputs.failure_count, '0');
  assert.match(comments[0].body, new RegExp(`:skipped:900:1 -->`));
});

test('a partial review keeps a pending marker and stays retryable', async () => {
  const { outputs, comments, core } = await publish({ published: [{ complete: false, skipped: false }] });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
  assert.match(comments[0].body, new RegExp(`:pending:900:1 -->`));
  assert.ok(core.messages.warning.some((message) => /partial review/.test(message)));
});

test('a skip without the documented policy reason is not terminal', async () => {
  const { outputs, core } = await publish({ published: [{ complete: false, skipped: true }], spec: { extraText: 'Skipped without a reason.' } });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
  assert.ok(core.messages.error.some((message) => /policy reason/.test(message)));
});

test('a failed comment write blocks completion even when the summary exists', async () => {
  const { outputs, core } = await publish({ published: [{ complete: true }], spec: { commentsFailed: 2 } });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
  assert.ok(core.messages.error.some((message) => /failed comment write/.test(message)));
});

test('a summary published on another PR is rejected', async () => {
  const { outputs } = await publish({
    published: [{ complete: true }],
    spec: { summaryUrlOverride: `https://github.com/${OWNER}/${REPO}/pull/43#issuecomment-1000` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a summary whose re-read URL moved is rejected', async () => {
  const { outputs, core } = await publish({
    published: [{ complete: true }],
    spec: { urlOverride: `${COMMENT_URL}9999` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
  // The specific refusal, not just any failure: a comment re-read at another address means
  // the URL the publisher validated and the comment it inspected are not the same object.
  assert.ok(
    core.messages.error.some((message) => /does not match the re-read comment/.test(message)),
    'the mismatch must be reported as its own refusal',
  );
});

test('a missing summary URL is rejected', async () => {
  const { outputs } = await publish({ published: [{ complete: true }], spec: { summaryUrlOverride: '' } });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a summary without a comment id is rejected', async () => {
  const { outputs } = await publish({
    published: [{ complete: true }],
    spec: { summaryUrlOverride: `${COMMENT_URL}` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a marker for a different commit is rejected', async () => {
  const { outputs } = await publish({
    published: [{ complete: true }],
    spec: { finalMarkerOverride: `<!-- opencode-review-commit:v3:${OTHER_SHA}:complete:900:1 -->` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a final body with two markers is rejected', async () => {
  const { outputs } = await publish({
    published: [{ complete: true }],
    spec: { finalExtraText: `<!-- opencode-review-commit:v3:${SHA}:complete:900:1 -->` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a summary not authored by the Actions bot is rejected', async () => {
  const { outputs } = await publish({ published: [{ complete: true }], spec: { authorOverride: 'maintainer' } });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a marker carrying another run identity is rejected', async () => {
  const { outputs } = await publish({
    published: [{ complete: true }],
    spec: { finalMarkerOverride: `<!-- opencode-review-commit:v3:${SHA}:complete:1234:9 -->` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a marker in the wrong state is rejected', async () => {
  const { outputs } = await publish({
    published: [{ complete: true }],
    spec: { finalMarkerOverride: `<!-- opencode-review-commit:v3:${SHA}:pending:900:1 -->` },
  });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
});

test('a publisher exception after the anchor is written is a failure, not a completion', async () => {
  const { outputs, core } = await publish({ published: [{ complete: true }], spec: { throwAfterCreate: true } });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
  assert.ok(core.messages.error.some((message) => /after creating the anchor/.test(message)));
});

test('a malformed commit SHA is refused before publication', async () => {
  const { outputs, core, comments } = await publish({ published: [{ sha: 'not-a-sha' }] });
  assert.equal(outputs.completion_markers, '0');
  assert.equal(outputs.failure_count, '1');
  assert.equal(comments.length, 0);
  assert.ok(core.messages.error.some((message) => /malformed/.test(message)));
});

test('one failed commit does not hide a successful one', async () => {
  const { outputs } = await publish({
    published: [
      { sha: SHA, complete: true },
      { sha: OTHER_SHA, complete: true, spec: { commentsFailed: 4 } },
    ],
  });
  assert.equal(outputs.completion_markers, '1');
  assert.equal(outputs.failure_count, '1');
});

test('publication refuses to run without a real run identity', async () => {
  await assert.rejects(() => publish({ published: [{ complete: true }], runId: 0 }), /run id is not available/);
  await assert.rejects(() => publish({ published: [{ complete: true }], runAttempt: 0 }), /run attempt is not available/);
});

test('an invalid PR number aborts before any publication', async () => {
  await assert.rejects(() => publish({ published: [], prNumber: 0 }), /Resolved PR number is invalid/);
});

test('a relative or missing outcomes path is refused', async () => {
  await assert.rejects(
    () => publish({ published: [], outcomesPathOverride: 'outcomes.json' }),
    /no absolute outcomes path/,
  );
});

test('an outcomes file outside the workspace and temp roots is refused', async (t) => {
  // A directory of its own under the system temp root: outside both roots the publish
  // step allows, and removed afterwards so the refusal test leaves nothing behind.
  const outsideDirectory = mkdtempSync(path.join(tmpdir(), 'ocr-outside-'));
  t.after(() => rmSync(outsideDirectory, { recursive: true, force: true }));
  const outside = path.join(outsideDirectory, 'outcomes.json');
  writeFileSync(outside, JSON.stringify({ published: [], failures: [] }));
  await assert.rejects(
    () => publish({ published: [], outcomesPathOverride: outside }),
    /escapes the workspace and temp roots/,
  );
});

test('malformed outcomes JSON fails closed instead of publishing nothing', async () => {
  await assert.rejects(
    () => publish({ published: [], outcomesOverride: '{ not json' }),
    (error) => {
      // The JSON parser's own message is used on purpose: the point is that a parse
      // failure reaches the caller as a hard error, not that a particular wording holds.
      assert.ok(error instanceof SyntaxError, `expected a JSON SyntaxError, got ${error}`);
      return true;
    },
  );
});

test('outcomes that are not an object are refused', async () => {
  await assert.rejects(() => publish({ published: [], outcomesOverride: [] }), /not an object/);
});

test('outcomes without the failures array are refused', async () => {
  await assert.rejects(
    () => publish({ published: [], outcomesOverride: { published: [] } }),
    /published and failures arrays/,
  );
});

test('a malformed published item is refused before any publication', async () => {
  await assert.rejects(
    () => publish({ published: [], outcomesOverride: { published: [{ sha: SHA }], failures: [] } }),
    /Outcomes item 0 is malformed/,
  );
});

test('an item marked both complete and skipped is refused', async () => {
  await assert.rejects(
    () =>
      publish({
        published: [],
        outcomesOverride: {
          published: [
            { sha: SHA, resultPath: path.join(tmpdir(), 'ocr-result.json'), complete: true, skipped: true },
          ],
          failures: [],
        },
      }),
    /both complete and skipped/,
  );
});

test('a malformed failure entry is refused', async () => {
  await assert.rejects(
    () =>
      publish({
        published: [],
        outcomesOverride: { published: [], failures: [{ sha: SHA }] },
      }),
    /failure entry 0 is malformed/,
  );
});

for (const [label, resultPath, message] of [
  ['a result path outside the temp and workspace roots', '/etc/passwd', /escapes the workspace and temp roots/],
  ['a missing result file inside the roots', '__MISSING__', /is missing or not a regular file/],
]) {
  test(`${label} fails that item closed and publishes nothing`, async () => {
    const { workspace, outcomesPath } = makeWorkspace();
    const crafted = resultPath === '__MISSING__' ? path.join(workspace, 'absent.json') : resultPath;
    writeFileSync(outcomesPath, JSON.stringify({
      published: [{ sha: SHA, resultPath: crafted, complete: true }],
      failures: [],
    }));
    const previous = Object.fromEntries(ENV_KEYS.map((key) => [key, process.env[key]]));
    process.env.GITHUB_WORKSPACE = workspace;
    process.env.GITHUB_WORKSPACE_DIR = workspace;
    process.env.RUNNER_TEMP_DIR = workspace;
    process.env.OUTCOMES_PATH = outcomesPath;
    process.env.PR_NUMBER = String(PR);
    process.env.OCR_SKIP_REASON = jobEnv('OCR_SKIP_REASON');
    const core = makeCore();
    const github = makeGithub({ spec: {} });
    const context = { repo: { owner: OWNER, repo: REPO }, runId: 900, runAttempt: 1 };
    try {
      await runGithubScript(publishSource, { github, context, core });
    } finally {
      for (const key of ENV_KEYS) {
        if (previous[key] === undefined) delete process.env[key];
        else process.env[key] = previous[key];
      }
    }
    // One item, refused before the publisher ran: no comment, no completion marker.
    assert.equal(core.outputs.failure_count, '1');
    assert.equal(core.outputs.completion_markers, '0');
    assert.deepEqual(github.comments.size, 0);
    assert.match(core.messages.error.join('\n'), message);
  });
}
