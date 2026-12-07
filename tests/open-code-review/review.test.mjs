// Executes the workflow's review step the way the runner does: bash -euo pipefail
// around the inline Node driver, with a stub `ocr` on PATH and a throwaway Git
// repository so the step's own `git rev-parse --verify` check resolves a commit.
//
// The skip fixture is the JSON that `@alibaba-group/open-code-review@1.12.11` emits
// for `ocr review` when no item is selected: status "skipped", the CLI's own
// "Review skipped: no items were selected." message, and a run manifest whose
// terminal_state is "skipped" (see internal/session/manifest.go and
// cmd/opencodereview/output.go). It is deliberately not the manifest-less
// "No supported files changed." shape the step used to require, so a predicate that
// only accepts that older shape fails these tests.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';

import { blocksNamed, jobEnv, readWorkflow, runBash, tempDirectory } from './workflow.mjs';

const reviewBlocks = blocksNamed(readWorkflow(), 'Review each pending commit independently');
if (reviewBlocks.length !== 1) {
  throw new Error(`expected exactly one review step, found ${reviewBlocks.length}`);
}
const reviewSource = reviewBlocks[0].text;
const SKIP_REASON = jobEnv('OCR_SKIP_REASON');

// The CLI's documented no-item message. It is not OCR_SKIP_REASON, which is the
// workflow's own wording for the older manifest-less output.
const CLI_SKIP_MESSAGE = 'Review skipped: no items were selected.';

function makeRepository() {
  const directory = mkdtempSync(path.join(tempDirectory(), 'review-repo-'));
  execFileSync('git', ['init', '--quiet', directory], { stdio: 'pipe' });
  execFileSync(
    'git',
    [
      '-C', directory,
      '-c', 'user.name=Fixture',
      '-c', 'user.email=fixture@example.invalid',
      '-c', 'commit.gpgsign=false',
      'commit', '--quiet', '--allow-empty', '--no-gpg-sign', '-m', 'fixture commit',
    ],
    { stdio: 'pipe' },
  );
  const sha = execFileSync('git', ['-C', directory, 'rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
  return { directory, sha };
}

// A stub `ocr` that prints the fixture payload on stdout and one marker line on
// stderr, so the outcome can prove both streams were captured. Stands in for PATH
// lookup only; the step still parses and classifies the JSON itself.
function makeOcrStub(payload, raw = null) {
  const directory = mkdtempSync(path.join(tempDirectory(), 'review-bin-'));
  const payloadPath = path.join(directory, 'payload.json');
  const executable = path.join(directory, 'ocr');
  writeFileSync(payloadPath, raw ?? JSON.stringify(payload, null, 2));
  writeFileSync(
    executable,
    `#!/bin/bash\nprintf 'stub ocr ran\\n' >&2\ncat '${payloadPath}'\nexit 0\n`,
    { mode: 0o755 },
  );
  return { directory, executable };
}

// One `ocr review` result for a commit where no item was selected: the fields the
// CLI actually emits, with only the identifying values replaced.
function cliSkipPayload(resolvedHead, { comments = [], terminalState = 'skipped' } = {}) {
  return {
    status: terminalState,
    llm: { provider: 'openai', model: 'qwen3-coder-plus' },
    trace_id: '4f1d7c3a2b6e48f0a9c5d7e1b3f5a7c9',
    message: terminalState === 'skipped' ? CLI_SKIP_MESSAGE : 'Review finished.',
    summary: {
      files_reviewed: 0,
      comments: comments.length,
      total_tokens: 0,
      input_tokens: 0,
      output_tokens: 0,
      elapsed: '0s',
    },
    tool_calls: { total: 0, by_tool: {}, failure: 0, failure_by_tool: {}, failure_details: [] },
    comments,
    groups: [],
    session_id: '0f5f0c62-4f1e-4c02-9d3f-6d7a8b9c0d1e',
    manifest: {
      schema_version: 'ocr.run-manifest/v1',
      run_id: '9d0c1a2e-3b4c-4d5e-8f90-a1b2c3d4e5f6',
      operation: 'review',
      terminal_state: terminalState,
      repository: {
        identity_sha256: '5f0d8c1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6',
      },
      input: { mode: 'commit', requested_head: resolvedHead, resolved_head: resolvedHead },
      execution: {
        ocr_version: '1.12.11',
        provider: 'openai',
        model: 'qwen3-coder-plus',
        configured_concurrency: 5,
      },
      coverage: { selected: [], completed: [], reused: [], failed: [], waived: [] },
      elapsed_ms: 1200,
    },
  };
}

// Runs the committed review block with the stub CLI and returns its exit status plus
// the artifacts the step is expected to leave behind.
function runReview({ repository, payload, raw, bin, source = reviewSource, pending } = {}) {
  const repo = repository ?? makeRepository();
  const ocr = { directory: bin ?? makeOcrStub(payload, raw).directory };
  const runnerTemp = mkdtempSync(path.join(tempDirectory(), 'review-temp-'));
  const githubOutput = path.join(runnerTemp, 'github-output');
  writeFileSync(githubOutput, '');

  const result = runBash(source, {
    cwd: repo.directory,
    env: {
      PENDING_COMMITS_JSON: JSON.stringify(pending ?? [repo.sha]),
      RUNNER_TEMP: runnerTemp,
      GITHUB_OUTPUT: githubOutput,
      OCR_SKIP_REASON: SKIP_REASON,
      PATH: `${ocr.directory}${path.delimiter}${process.env.PATH ?? ''}`,
    },
  });

  const outcomesPath = path.join(runnerTemp, 'ocr-commit-review-outcomes.json');
  if (!existsSync(outcomesPath)) {
    throw new Error(
      `review step left no outcomes file (exit ${result.status}):\n${result.stderr || result.stdout}`,
    );
  }
  return {
    sha: repo.sha,
    result,
    outcomes: JSON.parse(readFileSync(outcomesPath, 'utf8')),
    outputs: readFileSync(githubOutput, 'utf8'),
    reviewDir: path.join(runnerTemp, 'ocr-commit-reviews'),
  };
}

test('a real CLI skip (manifest terminal_state skipped) takes the skip path', () => {
  const repository = makeRepository();
  const payload = cliSkipPayload(repository.sha);
  assert.notEqual(
    payload.message,
    SKIP_REASON,
    'the fixture must carry the CLI message, not the workflow reason, or it cannot catch a predicate bound to the old shape',
  );

  const { sha, result, outcomes, outputs, reviewDir } = runReview({ repository, payload });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.failures, []);
  assert.equal(outcomes.published.length, 1);
  assert.equal(outcomes.published[0].sha, sha);
  assert.equal(outcomes.published[0].complete, false);
  assert.equal(outcomes.published[0].skipped, true);
  assert.match(outputs, /^failure_count=0$/m);
  assert.match(outputs, /^outcomes_path=\/.+\.json$/m);
  // The CLI's stderr must still be kept for the audit trail even on a skip.
  assert.equal(
    readFileSync(path.join(reviewDir, `${sha}.stderr.log`), 'utf8'),
    'stub ocr ran\n',
  );
});

test('the manifest-less skip shape is still accepted', () => {
  const repository = makeRepository();
  const legacyPayload = {
    status: 'skipped',
    trace_id: '4f1d7c3a2b6e48f0a9c5d7e1b3f5a7c9',
    message: SKIP_REASON,
    tool_calls: { total: 0, by_tool: {}, failure: 0, failure_by_tool: {}, failure_details: [] },
    comments: [],
  };

  // The pinned CLI omits the property entirely; nothing here may declare one.
  assert.equal(Object.hasOwn(legacyPayload, 'manifest'), false);

  const { sha, result, outcomes, outputs } = runReview({ repository, payload: legacyPayload });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.failures, []);
  assert.equal(outcomes.published.length, 1);
  assert.equal(outcomes.published[0].sha, sha);
  assert.equal(outcomes.published[0].complete, false);
  assert.equal(outcomes.published[0].skipped, true);
  assert.match(outputs, /^failure_count=0$/m, 'a genuine legacy skip must not count as a failure');
});

test('a manifest skip that still carries findings is not treated as a policy skip', () => {
  const repository = makeRepository();
  const payload = cliSkipPayload(repository.sha, {
    comments: [{ path: 'src/app.js', line: 12, content: 'Unrelated finding.' }],
  });

  const { result, outcomes } = runReview({ repository, payload });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.published, []);
  assert.deepEqual(outcomes.failures.map((failure) => failure.reason), ['terminal_state_skipped']);
});

test('a manifest skip for another commit is refused', () => {
  const repository = makeRepository();
  const payload = cliSkipPayload('0'.repeat(40));

  const { result, outcomes } = runReview({ repository, payload });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.published, []);
  assert.deepEqual(outcomes.failures.map((failure) => failure.reason), ['manifest_sha_mismatch']);
});

test('the CLI invocation is bounded so one wedged review cannot consume the job', () => {
  const call = /spawnSync\('ocr', args, \{([\s\S]*?)\n\s*\}\);/.exec(reviewSource);
  assert.ok(call, 'the review step no longer calls spawnSync(\'ocr\', args, {...}); update this check');
  const options = call[1];
  const timeout = /timeout:\s*(\d+)\s*\*\s*60\s*\*\s*1000/.exec(options);
  assert.ok(timeout, 'spawnSync must carry a whole-minute timeout');
  // The job is capped at 60 minutes (pinned in static.test.mjs), so the per-commit
  // bound has to stay under it to leave the remaining commits any budget at all.
  assert.ok(Number(timeout[1]) > 0 && Number(timeout[1]) < 60, `timeout ${timeout[1]}m leaves no room inside the job budget`);
  assert.match(options, /killSignal: 'SIGKILL'/, 'a CLI that ignores SIGTERM would still hang the job');
});

// The production bound is 25 minutes. Exercising it literally would stall the suite, so
// the timeout test runs the committed block with only that one literal lowered. The
// substitution asserts the production value appears exactly once first, and the static
// test above pins the real value, so losing the bound cannot leave this test passing.
const TEST_TIMEOUT_MS = 1500;

function reviewSourceWithShortTimeout() {
  const productionBound = /timeout:\s*25\s*\*\s*60\s*\*\s*1000/g;
  assert.equal(
    (reviewSource.match(productionBound) ?? []).length,
    1,
    'the production bound must appear exactly once, or the shortened copy no longer mirrors it',
  );
  return reviewSource.replace(/timeout:\s*25\s*\*\s*60\s*\*\s*1000/, `timeout: ${TEST_TIMEOUT_MS}`);
}

// A stub `ocr` that never finishes. It records that it started and tries to catch every
// polite termination signal, so a normal exit or a catchable signal would be visible in
// the log. The `sleep` is backgrounded with its stdio detached so the grandchild cannot
// hold the step's captured pipes open after the direct child is killed.
function makeHangingOcrStub() {
  const directory = mkdtempSync(path.join(tempDirectory(), 'review-hang-bin-'));
  const signals = path.join(directory, 'signals.log');
  writeFileSync(
    path.join(directory, 'ocr'),
    `#!/bin/bash\nprintf 'started\\n' >> '${signals}'\ntrap 'printf "caught\\n" >> "${signals}"' TERM INT QUIT HUP\nsleep 30 >/dev/null 2>&1 &\nwait $!\nprintf 'finished\\n' >> '${signals}'\n`,
    { mode: 0o755 },
  );
  return { directory, signals };
}

test('a review that outlives its bound is killed, classified as a timeout, and fails the gate', () => {
  const repository = makeRepository();
  const hang = makeHangingOcrStub();
  const startedAt = Date.now();
  const { sha, result, outcomes, outputs, reviewDir } = runReview({
    repository,
    bin: hang.directory,
    source: reviewSourceWithShortTimeout(),
  });
  const elapsed = Date.now() - startedAt;

  assert.equal(result.status, 0, result.stderr || result.stdout);
  // The child was waiting on a 30s sleep: returning promptly can only mean it was killed
  // at the bound, not that it finished or that the test never waited.
  assert.ok(elapsed >= TEST_TIMEOUT_MS - 100, `returned after ${elapsed}ms, before the bound`);
  assert.ok(elapsed < 20_000, `returned after ${elapsed}ms, so the child was not stopped`);
  assert.equal(
    readFileSync(hang.signals, 'utf8'),
    'started\n',
    'a normal exit or a catchable signal would have been logged, so the child was killed outright',
  );

  assert.deepEqual(outcomes.failures, [{ sha, reason: 'timeout' }]);
  assert.deepEqual(outcomes.published, []);
  assert.match(outputs, /^failure_count=1$/m);
  assert.match(
    result.stdout,
    /0 result\(s\) ready to publish; 1 failure\(s\) require retry/,
    'a timed-out commit must be counted as retryable, not as reviewed',
  );
  // The process died before it could print a result: the audit artifacts exist but are
  // empty, so nothing downstream can parse a complete or skipped result out of them.
  assert.equal(readFileSync(path.join(reviewDir, `${sha}.json`), 'utf8'), '');
  assert.equal(readFileSync(path.join(reviewDir, `${sha}.stderr.log`), 'utf8'), '');

  // The commit has no published item, so the publish step has nothing to attach a
  // terminal marker to; the gate must still fail rather than infer success.
  const gate = blocksNamed(readWorkflow(), 'Fail if any commit remains incomplete')[0].text;
  const gateResult = runBash(gate, {
    env: {
      ...process.env,
      RESOLVE_OUTCOME: 'success',
      REVIEW_OUTCOME: 'success',
      PUBLISH_OUTCOME: 'success',
      PENDING_COUNT: '1',
      REVIEW_FAILURES: '1',
      PUBLISH_FAILURES: '0',
      COMPLETION_MARKERS: '0',
    },
  });
  assert.equal(gateResult.status, 1, 'the gate accepted a run whose only pending commit timed out');
  assert.match(gateResult.stdout, /1 commit review\(s\) failed and remain unreviewed/);
});

test('a CLI exit status is classified on its own, not as a timeout', () => {
  const repository = makeRepository();
  const bin = mkdtempSync(path.join(tempDirectory(), 'review-exit-bin-'));
  writeFileSync(path.join(bin, 'ocr'), '#!/bin/bash\nexit 7\n', { mode: 0o755 });

  const { result, outcomes } = runReview({ repository, bin });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.failures, [{ sha: repository.sha, reason: 'exit_7' }]);
  assert.deepEqual(outcomes.published, []);
});

// The skip path is the only place the workflow trusts a result without publishing it, so
// every malformed or contradictory manifest must fall through to a failure instead.

// The historical manifest-less skip wording, applied to a fixture that still carries an
// explicit `manifest` property: exactly the shape a falsy-manifest predicate misreads as
// property absence and accepts as a policy skip.
function legacySkipWording(payload) {
  payload.status = 'skipped';
  payload.message = SKIP_REASON;
  payload.comments = [];
  payload.summary.comments = 0;
  return payload;
}

const malformedManifests = [
  {
    name: 'a result with no manifest is not a skip',
    shape: (payload) => {
      delete payload.manifest;
      payload.status = 'success';
      payload.message = 'No comments generated. Looks good to me.';
    },
    reason: 'missing_manifest_sha',
  },
  {
    name: 'an unsupported manifest schema is refused before its terminal state is read',
    shape: (payload) => {
      payload.manifest.schema_version = 'ocr.run-manifest/v9';
    },
    reason: 'manifest_schema_unsupported',
  },
  {
    name: 'a manifest without a schema version is refused',
    shape: (payload) => {
      delete payload.manifest.schema_version;
    },
    reason: 'manifest_schema_missing',
  },
  {
    name: 'a manifest that is a string is refused',
    shape: (payload) => {
      payload.manifest = 'ocr.run-manifest/v1';
    },
    reason: 'manifest_invalid',
  },
  // An explicit falsy manifest is not property absence. The pinned CLI omits the
  // property entirely, so these shapes are malformed runs that must not borrow the
  // legacy skip path even when they carry its exact wording.
  {
    name: 'an explicit null manifest is not treated as a missing manifest',
    shape: (payload) => {
      payload.manifest = null;
      legacySkipWording(payload);
    },
    reason: 'manifest_invalid',
  },
  {
    name: 'an explicit false manifest is not treated as a missing manifest',
    shape: (payload) => {
      payload.manifest = false;
      legacySkipWording(payload);
    },
    reason: 'manifest_invalid',
  },
  {
    name: 'an explicit empty-string manifest is not treated as a missing manifest',
    shape: (payload) => {
      payload.manifest = '';
      legacySkipWording(payload);
    },
    reason: 'manifest_invalid',
  },
  {
    name: 'an explicit zero manifest is not treated as a missing manifest',
    shape: (payload) => {
      payload.manifest = 0;
      legacySkipWording(payload);
    },
    reason: 'manifest_invalid',
  },
  {
    name: 'an explicit array manifest is not treated as a missing manifest',
    shape: (payload) => {
      payload.manifest = [];
      legacySkipWording(payload);
    },
    reason: 'manifest_invalid',
  },
  {
    name: 'a status that disagrees with the terminal state is refused',
    shape: (payload) => {
      payload.status = 'complete';
    },
    reason: 'status_manifest_mismatch',
  },
  {
    name: 'a manifest without a terminal state is not a skip',
    shape: (payload) => {
      delete payload.manifest.terminal_state;
    },
    reason: 'terminal_state_missing',
  },
  {
    name: 'a manifest without a resolved head is not accepted',
    shape: (payload) => {
      delete payload.manifest.input.resolved_head;
    },
    reason: 'missing_manifest_sha',
  },
  {
    name: 'a skipped manifest whose comments field is not a list fails closed',
    shape: (payload) => {
      payload.comments = null;
      payload.summary.comments = 0;
    },
    reason: 'terminal_state_skipped',
  },
  {
    name: 'a skipped manifest with an empty comments object fails closed',
    shape: (payload) => {
      payload.comments = {};
    },
    reason: 'terminal_state_skipped',
  },
  {
    name: 'an unknown terminal state fails closed rather than being guessed',
    shape: (payload) => {
      payload.manifest.terminal_state = 'cancelled';
      payload.status = 'cancelled';
    },
    reason: 'terminal_state_cancelled',
  },
  {
    name: 'a legacy-shaped skip that carries findings fails closed',
    shape: (payload) => {
      delete payload.manifest;
      payload.status = 'skipped';
      payload.message = SKIP_REASON;
      payload.comments = [{ path: 'src/app.js', line: 3, content: 'Unrelated finding.' }];
    },
    reason: 'missing_manifest_sha',
  },
];

for (const { name, shape, reason } of malformedManifests) {
  test(name, () => {
    const repository = makeRepository();
    const payload = cliSkipPayload(repository.sha);
    shape(payload);

    const { sha, result, outcomes, outputs } = runReview({ repository, payload });

    assert.equal(result.status, 0, result.stderr || result.stdout);
    assert.deepEqual(outcomes.published, [], 'a malformed result must not reach publication');
    assert.deepEqual(outcomes.failures.map((failure) => failure.reason), [reason]);
    assert.deepEqual(
      outcomes.failures.map((failure) => failure.sha),
      [sha],
      'the failing commit itself must stay the retry target',
    );
    assert.equal(
      outcomes.published.filter((entry) => entry.complete).length,
      0,
      'a malformed result must never generate a completion marker',
    );
    assert.match(outputs, /^failure_count=1$/m, 'a malformed result must count as a failure');
  });
}

test('malformed JSON fails closed without a skip or a completion', () => {
  const repository = makeRepository();

  const { result, outcomes, outputs } = runReview({ repository, raw: '{"status": "skipped", ' });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.published, []);
  assert.deepEqual(outcomes.failures.map((failure) => failure.reason), ['invalid_json']);
  assert.match(outputs, /^failure_count=1$/m);
});

test('a completed review is published as complete and does not fail the gate', () => {
  const repository = makeRepository();
  const payload = cliSkipPayload(repository.sha, {
    terminalState: 'complete',
    comments: [{ path: 'src/app.js', line: 12, content: 'Consider narrowing this type.' }],
  });

  const { sha, result, outcomes, outputs } = runReview({ repository, payload });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  assert.deepEqual(outcomes.failures, []);
  assert.equal(outcomes.published.length, 1);
  assert.equal(outcomes.published[0].sha, sha);
  assert.equal(outcomes.published[0].complete, true);
  assert.equal(outcomes.published[0].skipped, undefined);
  assert.match(outputs, /^failure_count=0$/m);
});

test('a partial review is published for its findings but still fails as incomplete', () => {
  const repository = makeRepository();
  const payload = cliSkipPayload(repository.sha, { terminalState: 'partial' });

  const { result, outcomes } = runReview({ repository, payload });

  assert.equal(result.status, 0, result.stderr || result.stdout);
  // Not a terminal completion: the item is published so its findings survive, and the
  // failure count keeps the gate red so the commit is reviewed again.
  assert.equal(outcomes.published.length, 1);
  assert.equal(outcomes.published[0].complete, false);
  assert.equal(outcomes.published[0].skipped, undefined);
  assert.deepEqual(outcomes.failures.map((failure) => failure.reason), ['terminal_state_partial']);
});
