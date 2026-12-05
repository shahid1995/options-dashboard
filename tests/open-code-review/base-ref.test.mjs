// The base-ref step turns event data (`pull_request.base.ref`) into a fetch refspec and
// a checkout argument, so it is the one place where a crafted branch name would reach a
// git command line. These tests run the committed step body with hostile values and
// assert it refuses them before any git command runs, while still accepting ordinary
// hyphenated and slash-separated branch names.

import assert from 'node:assert/strict';
import { mkdtempSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';

import { blocksNamed, readWorkflow, runBash, tempDirectory } from './workflow.mjs';

const source = readWorkflow();
const baseRefSteps = blocksNamed(source, 'Materialize trusted PR base tree');
if (baseRefSteps.length !== 1) {
  throw new Error(
    `expected exactly one 'Materialize trusted PR base tree' step, found ${baseRefSteps.length}`,
  );
}
const step = baseRefSteps[0];

// A local path that cannot be a remote: reaching git at all proves the guard passed,
// and the fetch then fails loudly instead of touching the network.
const ENV = {
  GITHUB_SERVER_URL: 'file:///nonexistent',
  GITHUB_REPOSITORY: 'example/nonexistent',
  GIT_TERMINAL_PROMPT: '0',
  GIT_CONFIG_GLOBAL: '/dev/null',
  GIT_CONFIG_SYSTEM: '/dev/null',
};

function runStep(baseRef) {
  // Under the suite's shared root, which is removed when the process exits, so the
  // per-case working directory does not leak one temp directory per test.
  const cwd = mkdtempSync(path.join(tempDirectory(), 'base-ref-'));
  return runBash(step.text, { cwd, env: { ...ENV, BASE_REF: baseRef } });
}

test('the base ref step is still the one these tests exercise', () => {
  assert.match(step.text, /git check-ref-format --branch/);
  // fetch accepts '--' before the refspec; checkout would read it as a pathspec and
  // fail on every valid branch, so the checkout line must not carry one.
  assert.match(step.text, /git fetch --no-tags origin -- "refs\/heads\/\$\{BASE_REF\}:/);
  assert.doesNotMatch(step.text, /checkout[^\n]*\s--\s+"refs/);
});

for (const baseRef of [
  '',
  '   ',
  '-x',
  '--upload-pack=evil',
  'a..b',
  'refs/heads/main',
  'feat@{1}',
  'main\nnext',
  'a b',
  'topic.lock',
]) {
  test(`base ref ${JSON.stringify(baseRef)} is refused before git runs`, () => {
    const result = runStep(baseRef);
    assert.notEqual(result.status, 0);
    assert.match(result.stdout + result.stderr, /Resolved PR base ref/);
    assert.doesNotMatch(result.stdout, /Checked out trusted base/);
  });
}

for (const baseRef of ['main', 'release-1.0', 'feature/foo-bar', 'ci/opencode-review-every-pr-head']) {
  test(`base ref ${JSON.stringify(baseRef)} passes the guard`, () => {
    const result = runStep(baseRef);
    // The guard emits no ::error:: for an accepted ref.
    assert.doesNotMatch(result.stdout + result.stderr, /Resolved PR base ref/);
    assert.doesNotMatch(result.stdout, /Checked out trusted base/);
    // Git really ran: the fetch fails on the bogus remote instead of the guard failing,
    // so the accepted branch name reached the refspec rather than being dropped earlier.
    assert.notEqual(result.status, 0);
    // Git's own failure prefix rather than its exact wording: every fetch failure
    // against the bogus remote starts a line with "fatal: ", and nothing else in this
    // step prints that prefix, so a git build that rephrases the reason cannot make
    // the assertion pass or fail spuriously.
    assert.match(
      result.stderr,
      /^fatal: /m,
      `accepted ref ${JSON.stringify(baseRef)} should reach git; stderr was: ${result.stderr.slice(0, 400)}`,
    );
  });
}
