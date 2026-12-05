import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import test from 'node:test';

import {
  WORKFLOW_PATH,
  bashSyntaxCheck,
  blocksNamed,
  extractBlocks,
  jobEnv,
  nodeSyntaxCheck,
  readWorkflow,
} from './workflow.mjs';

const source = readWorkflow();

// PyYAML is present on GitHub's ubuntu runners and in any environment that installs it
// (or uses a virtualenv). Parsing in Python keeps the harness dependency-free while the
// assertions below still run against the parsed document rather than a process exit code.
const YAML_TO_JSON = [
  'import json, sys, yaml',
  'document = yaml.safe_load(open(sys.argv[1], "r", encoding="utf-8"))',
  'print(json.dumps(document))',
].join('\n');

function parseWorkflowDocument() {
  const json = execFileSync('python3', ['-c', YAML_TO_JSON, WORKFLOW_PATH], { encoding: 'utf8' });
  return JSON.parse(json);
}

test('workflow parses as YAML with the expected trigger, job and permissions', () => {
  const document = parseWorkflowDocument();
  assert.ok(document && typeof document === 'object', 'workflow YAML must parse to a mapping');
  assert.ok(!Array.isArray(document), 'workflow YAML must parse to a mapping, not a sequence');

  // PyYAML implements YAML 1.1, where the bare `on` key is the boolean true, and JSON
  // object keys are strings, so the trigger block arrives as document['true'].
  const triggers = document.on ?? document['true'];
  assert.ok(triggers && typeof triggers === 'object', 'the workflow must declare an `on` trigger');
  assert.deepEqual(
    triggers.pull_request_target?.types,
    ['opened', 'synchronize', 'reopened', 'ready_for_review'],
    'pull_request_target must fire on opened/synchronize/reopened/ready_for_review',
  );
  assert.deepEqual(triggers.issue_comment?.types, ['created'], 'issue_comment must fire on created');

  const job = document.jobs?.['open-code-review'];
  assert.ok(job && typeof job === 'object', 'the open-code-review job must exist');
  assert.equal(job['runs-on'], 'ubuntu-latest');
  assert.deepEqual(
    job.permissions,
    { contents: 'read', 'pull-requests': 'write' },
    'job permissions must stay contents:read / pull-requests:write',
  );
  assert.equal(job.concurrency?.['cancel-in-progress'], false, 'concurrency must not cancel in progress');
  assert.equal(
    job.concurrency?.group,
    'open-code-review-pr-${{ github.event.pull_request.number || github.event.issue.number || github.run_id }}',
    'the concurrency group must key on the PR number for both triggers',
  );
  assert.equal(
    job['timeout-minutes'],
    60,
    'the job must carry the documented 60-minute bound instead of the 6-hour default',
  );

  const steps = job.steps;
  assert.ok(Array.isArray(steps) && steps.length >= 10, `expected the full step list, found ${steps?.length}`);
  for (const step of steps) {
    assert.ok(
      typeof step.name === 'string' || typeof step.uses === 'string',
      'every step must declare a name or a pinned action',
    );
    if (typeof step.uses === 'string') {
      assert.match(step.uses, /@[0-9a-f]{40}$/, `step action is not pinned: ${step.uses}`);
    }
  }
  const names = steps.map((step) => step.name).filter(Boolean);
  for (const required of [
    'Resolve PR and enumerate unreviewed commits',
    'Review each pending commit independently',
    'Publish one PR review and summary per commit',
    'Fail if any commit remains incomplete',
  ]) {
    assert.ok(names.includes(required), `required step is missing: ${required}`);
  }
});

test('every inline shell block passes bash -n', () => {
  const blocks = extractBlocks(source).filter((block) => block.key === 'run');
  assert.ok(blocks.length >= 6, `expected several shell blocks, found ${blocks.length}`);
  for (const block of blocks) {
    assert.doesNotThrow(() => bashSyntaxCheck(block.text), `bash -n failed in step: ${block.stepName}`);
  }
});

test('every inline JavaScript block passes node --check', () => {
  const blocks = extractBlocks(source).filter((block) => block.key === 'script');
  assert.equal(blocks.length, 2, 'expected the resolver and publisher github-script blocks');
  for (const block of blocks) {
    assert.doesNotThrow(() => nodeSyntaxCheck(block.text), `node --check failed in step: ${block.stepName}`);
  }
});

test('permissions stay least privilege', () => {
  const permissions = /permissions:\n((?:\s{6}\S.*\n)+)/.exec(source);
  assert.ok(permissions, 'workflow permissions block is missing');
  const body = permissions[1];
  assert.match(body, /contents:\s*read/);
  assert.match(body, /pull-requests:\s*write/);
  assert.doesNotMatch(body, /contents:\s*write/, 'contents: write must never be granted');
  assert.doesNotMatch(body, /actions:\s*(write|read)/, 'no extra workflow permissions are allowed');
  assert.doesNotMatch(body, /write-all|id-token:\s*write/);
});

test('concurrency is stable per PR and never cancels a running review', () => {
  const job = parseWorkflowDocument().jobs['open-code-review'];
  assert.equal(job.concurrency['cancel-in-progress'], false);
  assert.doesNotMatch(source, /queue:\s*max/, 'queue: max requires a separate documented decision');
  const group = job.concurrency.group;
  assert.doesNotMatch(group, /head\.sha|comment\.id|run_attempt/, 'group must not carry per-event identity');
  assert.match(group, /pull_request\.number \|\| github\.event\.issue\.number/, 'both trigger kinds must map to the PR number');
  assert.match(
    group,
    /\|\| github\.run_id \}\}$/,
    'an event that exposes neither PR number must still get a non-empty, non-shared group',
  );
});

test('the documented skip reason has exactly one definition', () => {
  const reason = jobEnv('OCR_SKIP_REASON');
  assert.equal(reason, 'No supported files changed.');
  const definitions = [...source.matchAll(/OCR_SKIP_REASON:/g)];
  assert.equal(definitions.length, 1, 'the skip reason must be defined only at job level');
  const occurrences = [...source.matchAll(new RegExp(reason.replace(/\./g, '\\.'), 'g'))];
  assert.equal(occurrences.length, 1, 'no script may repeat the skip-reason literal');
  for (const fragment of ['Resolve PR and enumerate', 'Publish one PR review']) {
    const block = blocksNamed(source, fragment)[0];
    assert.match(block.text, /process\.env\.OCR_SKIP_REASON/, `${fragment} must read the job-level value`);
  }
});

test('no workflow step checks out PR-controlled code', () => {
  assert.doesNotMatch(source, /actions\/checkout@/, 'actions/checkout must not run in the privileged job');
  assert.doesNotMatch(source, /ref:\s*\$\{\{\s*github\.event\.pull_request\.head/);
  assert.doesNotMatch(source, /checkout[^\n]*pull_request/);
});

test('third-party actions are pinned to immutable commits', () => {
  for (const match of source.matchAll(/uses:\s*([^\s#]+)@([0-9a-f]{40})\s*#\s*\S+/g)) {
    assert.equal(match[2].length, 40, `unpinned action: ${match[1]}`);
  }
  const uses = [...source.matchAll(/uses:\s*(\S+)/g)].map((match) => match[1]);
  assert.ok(uses.length >= 3);
  for (const use of uses) {
    assert.match(use, /@[0-9a-f]{40}$/, `action is not pinned to a full SHA: ${use}`);
  }
  // The self-test workflow is the one place that also runs PR-authored tests, so it
  // gets the same pinning rule and an explicit read-only token.
  const selfTest = readWorkflow('.github/workflows/open-code-review-selftest.yml');
  const selfTestUses = [...selfTest.matchAll(/uses:\s*(\S+)/g)].map((match) => match[1]);
  assert.ok(selfTestUses.length >= 1);
  for (const use of selfTestUses) {
    assert.match(use, /@[0-9a-f]{40}$/, `self-test action is not pinned to a full SHA: ${use}`);
  }
  assert.match(selfTest, /^permissions:\n  contents: read$/m, 'the self-test job must stay read-only');
  assert.match(selfTest, /^  pull_request:$/m, 'the self-test must run on pull_request');
  assert.doesNotMatch(
    selfTest,
    /^ {2}pull_request_target:/m,
    'PR-authored tests must never get a write token through pull_request_target',
  );
});

test('the self-test run blocks contain no action expressions', () => {
  // Actions expands the whole run body before bash sees it, so a literal expression in a
  // comment or a python string is a parse error for the workflow file: the run ends with
  // no jobs at all. Only env values may use the expression syntax.
  const selfTest = readWorkflow('.github/workflows/open-code-review-selftest.yml');
  for (const block of extractBlocks(selfTest)) {
    assert.doesNotMatch(
      block.text,
      /\$\{\{/,
      `the run block of "${block.stepName}" contains an action expression`,
    );
  }
});

test('CLI and publisher sources remain immutable and content-addressed', () => {
  assert.match(source, /OCR_VERSION:\s*'1\.12\.11'/);
  assert.match(source, /a758d9cbfb689937c7857ad64b2dd66adb58c0c2/, 'publisher source commit must stay pinned');
  assert.match(source, /OCR_PUBLISHER_SCRIPT_SHA256:\s*[0-9a-f]{64}/);
  assert.match(source, /OCR_PUBLISHER_PATCHED_SHA256:\s*[0-9a-f]{64}/);
  const upstream = /OCR_PUBLISHER_SCRIPT_SHA256:\s*([0-9a-f]{64})/.exec(source)[1];
  const patched = /OCR_PUBLISHER_PATCHED_SHA256:\s*([0-9a-f]{64})/.exec(source)[1];
  assert.notEqual(upstream, patched, 'the patched artifact must never reuse the upstream digest');
  assert.match(source, /sha256sum -c -/, 'the executed publisher must be verified before use');
  assert.match(source, /node --check/, 'the patched publisher must be syntax-checked');
  assert.doesNotMatch(source, /curl[^\n]*\|\s*(bash|sh)\b/, 'no download-to-shell execution');
});

test('publication is non-sticky, per commit, and gated on the publisher failure counter', () => {
  assert.match(source, /stickySummary:\s*false/);
  assert.match(source, /runTagOverride:\s*`pr\$\{prNumber\}-commit-\$\{item\.sha\}`/);
  assert.match(source, /summaryMarkerPending/);
  assert.match(source, /summaryMarkerFinal/);
  assert.match(source, /commitAttribution/);
  assert.match(
    source,
    /hasOwnProperty\.call\(helperOutputs, 'comments_failed'\)/,
    'a missing or failed comment counter must block completion'
  );
  assert.match(source, /issues\.getComment/, 'the published summary must be re-read and validated');
});

test('marker contract is versioned and carries run identity in every script that uses it', () => {
  const contract = 'opencode-review-commit:v3:([0-9a-f]{40}):(complete|skipped|pending):([1-9][0-9]*):([1-9][0-9]*)';
  const blocks = extractBlocks(source).filter((block) => block.key === 'script');
  assert.equal(blocks.length, 2, 'expected the resolver and publisher scripts');
  for (const block of blocks) {
    assert.ok(
      block.text.includes(contract),
      `${block.stepName} must match the v3 marker contract exactly`,
    );
  }
  assert.doesNotMatch(source, /opencode-review-commit:v2/, 'v2 markers must not be honoured any more');
  assert.match(
    blocksNamed(source, 'Publish one PR review')[0].text,
    /markerFor = \(sha, state\) =>/,
    'the publisher must build the marker from the SHA, the state and the run identity',
  );
});

test('the resolver step and the publish step are the expected blocks', () => {
  const resolver = blocksNamed(source, 'Resolve PR and enumerate');
  const publish = blocksNamed(source, 'Publish one PR review');
  assert.equal(resolver.length, 1);
  assert.equal(publish.length, 1);
  assert.equal(resolver[0].key, 'script');
  assert.equal(publish[0].key, 'script');
  assert.match(resolver[0].text, /core\.setOutput\('pending_commits'/);
  assert.match(publish[0].text, /runPostReviewComments/);
});

test('the job fails when any commit stays incomplete', () => {
  const steps = parseWorkflowDocument().jobs['open-code-review'].steps;
  const gate = steps.find((step) => step.name === 'Fail if any commit remains incomplete');
  assert.ok(gate, 'the failure gate step must exist');
  assert.equal(gate.if, 'always()', 'the gate must run even when an earlier step failed or was skipped');
  for (const key of [
    'RESOLVE_OUTCOME',
    'FETCH_OUTCOME',
    'RULES_OUTCOME',
    'REVIEW_OUTCOME',
    'PUBLISH_OUTCOME',
    'PENDING_COUNT',
    'REVIEW_FAILURES',
    'PUBLISH_FAILURES',
    'COMPLETION_MARKERS',
  ]) {
    assert.ok(gate.env[key], `the gate must receive ${key} instead of inferring it`);
  }
  const text = gate.run;
  assert.match(text, /\[ "\$\{COMPLETION_MARKERS\}" = "\$\{PENDING_COUNT\}" \]/);
  assert.match(text, /\[ "\$\{REVIEW_OUTCOME\}" = 'success' \]/);
  assert.match(text, /\[ "\$\{PUBLISH_OUTCOME\}" = 'success' \]/);
  assert.match(text, /exit 0/, 'a run with no pending commits must not require a skipped publish step');
  assert.doesNotMatch(text, /\|\| true/, 'the gate must never swallow a failure');
});



test('trusted review rules are materialized from a validated default branch', () => {
  const resolver = blocksNamed(source, 'Resolve PR and enumerate')[0];
  assert.ok(resolver, 'the resolver step must exist');
  assert.match(resolver.text, /github\.rest\.repos\.get/);
  assert.match(resolver.text, /defaultBranch\.startsWith\('-'\)/);
  assert.match(resolver.text, /defaultBranch\.includes\('\.\.'\)/);
  assert.match(resolver.text, /core\.setOutput\('default_branch', defaultBranch\)/);

  const rules = blocksNamed(source, 'Materialize trusted review rules')[0];
  assert.ok(rules, 'the trusted rules step must exist');
  assert.match(rules.text, /refs\/heads\/\$\{DEFAULT_BRANCH\}/);
  assert.match(rules.text, /git show/);
  assert.match(rules.text, /refs\/remotes\/origin\/\$\{DEFAULT_BRANCH\}:\.github\/open-code-review-rules\.json/);
});

test('missing commit objects are reported individually while unexpected Git errors fail', () => {
  const fetchStep = blocksNamed(source, 'Fetch PR Git objects')[0];
  assert.ok(fetchStep, 'the PR object-fetch step must exist');
  assert.match(fetchStep.text, /available\.push\(sha\)/);
  assert.match(fetchStep.text, /missing\.push\(sha\)/);
  assert.match(fetchStep.text, /Not a valid object name/);
  assert.match(fetchStep.text, /git cat-file failed for/);
  assert.match(fetchStep.text, /available_commits=/);
  assert.match(fetchStep.text, /missing_commits=/);

  const review = blocksNamed(source, 'Review each pending commit independently')[0];
  assert.ok(review, 'the per-commit review step must exist');
  assert.match(review.text, /MISSING_COMMITS_JSON/);
  assert.match(review.text, /commit_object_unavailable_after_pr_head_update/);
});

test('provider configuration fails closed and only a verified publisher source is executed', () => {
  const configure = blocksNamed(source, 'Configure OpenCodeReview')[0];
  assert.ok(configure, 'configuration step must exist');
  assert.match(configure.text, /ocr config unset provider/);
  assert.doesNotMatch(configure.text, /ocr config unset provider[\s\S]{0,200}?\|\|\s*true/);

  const fetchSource = blocksNamed(source, 'Fetch pinned OpenCodeReview publisher source')[0];
  assert.ok(fetchSource, 'pinned publisher-source step must exist');
  assert.match(fetchSource.text, /install -m 600/);
  assert.match(fetchSource.text, /OCR_PUBLISHER_SOURCE_PATH/);

  const patchStep = blocksNamed(source, 'Apply repository-owned publisher patch')[0];
  assert.ok(patchStep, 'publisher patch step must exist');
  assert.match(patchStep.text, /sha256sum -c -/);

  const publish = blocksNamed(source, 'Publish one PR review and summary per commit')[0];
  assert.ok(publish, 'publisher step must exist');
  assert.match(publish.text, /process\.env\.OCR_PUBLISHER_PATH/);
  assert.match(publish.text, /!path\.isAbsolute\(helperPath\)/);
  assert.match(publish.text, /fs\.existsSync\(helperPath\)/);
  assert.doesNotMatch(publish.text, /open-code-review-action-source/);
  assert.match(
    source,
    /OCR_PUBLISHER_PATH:\s*\$\{\{\s*github\.workspace\s*\}\}\/\.ci-tools\/verified-open-code-review-publisher\/post-review-comments\.js/,
    'the publishing step must receive the exact verified patched publisher path',
  );
});
