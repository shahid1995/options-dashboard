// Executes the workflow's final failure gate the way the runner does: the exact
// committed shell block, with the step's own environment. A gate that only checks
// "no pending commits" would pass a run that never published anything, so these
// cases pin the required upstream outcomes as well.

import assert from 'node:assert/strict';
import test from 'node:test';

import { blocksNamed, readWorkflow, runBash } from './workflow.mjs';

const gate = blocksNamed(readWorkflow(), 'Fail if any commit remains incomplete')[0];
assert.ok(gate, 'the final failure-gate step must exist');

const SUCCESS = {
  RESOLVE_OUTCOME: 'success',
  FETCH_OUTCOME: 'success',
  RULES_OUTCOME: 'success',
  REVIEW_OUTCOME: 'success',
  PUBLISH_OUTCOME: 'success',
  PENDING_COUNT: '2',
  REVIEW_FAILURES: '0',
  PUBLISH_FAILURES: '0',
  COMPLETION_MARKERS: '2',
};

// Runs the committed gate body with bash -euo pipefail, exactly as the runner would, and
// reports its exit status. A runner failure (bash missing, script killed) is rethrown by
// runBash instead of being read as "the gate rejected the run".
function runGate(overrides = {}) {
  const env = { ...process.env, ...SUCCESS, ...overrides };
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete env[key];
  }
  return runBash(gate.text, { env });
}

test('the gate passes only when every pending commit carries a terminal marker', () => {
  const result = runGate();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /All 2 pending commit\(s\) are reviewed/);
});

test('the gate passes a run that had nothing to do', () => {
  const result = runGate({
    PENDING_COUNT: '0',
    REVIEW_OUTCOME: 'skipped',
    PUBLISH_OUTCOME: 'skipped',
    COMPLETION_MARKERS: '',
    REVIEW_FAILURES: '',
    PUBLISH_FAILURES: '',
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /nothing to review or publish/);
});

test('the gate fails when publishing was skipped although commits were pending', () => {
  const result = runGate({ PUBLISH_OUTCOME: 'skipped' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /Publication step did not succeed/);
});

test('the gate fails when the review step did not succeed', () => {
  const result = runGate({ REVIEW_OUTCOME: 'failure', REVIEW_FAILURES: '1' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /review step did not succeed/i);
});

test('the gate fails when commit resolution did not succeed', () => {
  const result = runGate({ RESOLVE_OUTCOME: 'failure' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /Commit resolution did not succeed/);
});

test('the gate fails when the pending count is missing or malformed', () => {
  for (const pending of ['', 'two', '2.5']) {
    const result = runGate({ PENDING_COUNT: pending });
    assert.notEqual(result.status, 0, `pending count ${JSON.stringify(pending)} must not pass`);
    assert.match(result.stderr + result.stdout, /missing or malformed/);
  }
  // The runner always exports the variable; an unset one must still never pass.
  assert.notEqual(runGate({ PENDING_COUNT: undefined }).status, 0);
});

test('the gate fails when fewer commits carry a terminal marker than were pending', () => {
  const result = runGate({ COMPLETION_MARKERS: '1' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /Only 1 of 2 pending commit\(s\)/);
});

test('the gate fails when a commit review failed despite a success outcome', () => {
  const result = runGate({ REVIEW_FAILURES: '1' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /remain unreviewed/);
});

test('the gate fails when a publication was not confirmed', () => {
  const result = runGate({ PUBLISH_FAILURES: '3' });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr + result.stdout, /not confirmed published/);
});

test('the gate rejects skipped or cancelled required upstream steps', () => {
  const requiredOutcomes = [
    'RESOLVE_OUTCOME',
    'FETCH_OUTCOME',
    'RULES_OUTCOME',
    'REVIEW_OUTCOME',
    'PUBLISH_OUTCOME',
  ];
  for (const key of requiredOutcomes) {
    for (const outcome of ['skipped', 'cancelled']) {
      const result = runGate({ [key]: outcome });
      assert.notEqual(result.status, 0, `${key}=${outcome} must fail closed`);
    }
  }
});
