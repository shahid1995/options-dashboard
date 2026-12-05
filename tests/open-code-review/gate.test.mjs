// Executes the workflow's final failure gate the way the runner does: the exact
// committed shell block, with the step's own environment. A gate that only checks
// "no pending commits" would pass a run that never published anything, so these
// cases pin the required upstream outcomes as well.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import test from 'node:test';

import { blocksNamed, readWorkflow, tempFile } from './workflow.mjs';

const gate = blocksNamed(readWorkflow(), 'Fail if any commit remains incomplete')[0];
assert.ok(gate, 'the final failure-gate step must exist');
const scriptPath = tempFile('gate.sh', gate.text);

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

function runGate(overrides = {}) {
  const env = { ...process.env, ...SUCCESS, ...overrides };
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete env[key];
  }
  try {
    const stdout = execFileSync('bash', [scriptPath], { encoding: 'utf8', env, stdio: 'pipe' });
    return { ok: true, stdout };
  } catch (error) {
    return { ok: false, stdout: String(error.stdout ?? ''), stderr: String(error.stderr ?? '') };
  }
}

test('the gate passes only when every pending commit carries a terminal marker', () => {
  const result = runGate();
  assert.equal(result.ok, true, result.stderr);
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
  assert.equal(result.ok, true, result.stderr);
  assert.match(result.stdout, /nothing to review or publish/);
});

test('the gate fails when publishing was skipped although commits were pending', () => {
  const result = runGate({ PUBLISH_OUTCOME: 'skipped' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /Publication step did not succeed/);
});


test('the gate fails when PR commit objects could not be fetched', () => {
  const result = runGate({ FETCH_OUTCOME: 'failure' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /PR commit-object fetch did not succeed/);
});

test('the gate fails when trusted review rules could not be materialized', () => {
  const result = runGate({ RULES_OUTCOME: 'failure' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /Trusted default-branch review-rules materialization did not succeed/);
});

test('the gate fails when the review step did not succeed', () => {
  const result = runGate({ REVIEW_OUTCOME: 'failure', REVIEW_FAILURES: '1' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /review step did not succeed/i);
});

test('the gate fails when commit resolution did not succeed', () => {
  const result = runGate({ RESOLVE_OUTCOME: 'failure' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /Commit resolution did not succeed/);
});

test('the gate fails when the pending count is missing or malformed', () => {
  for (const pending of ['', 'two', '2.5']) {
    const result = runGate({ PENDING_COUNT: pending });
    assert.equal(result.ok, false, `pending count ${JSON.stringify(pending)} must not pass`);
    assert.match(result.stderr + result.stdout, /missing or malformed/);
  }
  // The runner always exports the variable; an unset one must still never pass.
  assert.equal(runGate({ PENDING_COUNT: undefined }).ok, false);
});

test('the gate fails when fewer commits carry a terminal marker than were pending', () => {
  const result = runGate({ COMPLETION_MARKERS: '1' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /Only 1 of 2 pending commit\(s\)/);
});

test('the gate fails when a commit review failed despite a success outcome', () => {
  const result = runGate({ REVIEW_FAILURES: '1' });
  assert.equal(result.ok, false);
  assert.match(result.stderr + result.stdout, /remain unreviewed/);
});

test('the gate fails when a publication was not confirmed', () => {
  const result = runGate({ PUBLISH_FAILURES: '3' });
  assert.equal(result.ok, false);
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
      assert.equal(result.ok, false, `${key}=${outcome} must fail closed`);
    }
  }
});
