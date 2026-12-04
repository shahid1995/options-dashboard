import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import test from 'node:test';

import {
  WORKFLOW_PATH,
  bashSyntaxCheck,
  blocksNamed,
  extractBlocks,
  nodeSyntaxCheck,
  readWorkflow,
} from './workflow.mjs';

const source = readWorkflow();

test('workflow is parseable YAML', () => {
  // PyYAML is present on GitHub's ubuntu runners and in any environment that
  // installs it (or uses a virtualenv). The structural checks below do not
  // depend on it.
  execFileSync('python3', [
    '-c',
    'import sys, yaml; yaml.safe_load(open(sys.argv[1], "r", encoding="utf-8"))',
    WORKFLOW_PATH,
  ]);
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
  assert.match(source, /concurrency:\n\s+group: open-code-review-pr-\$\{\{ github\.event\.pull_request\.number \|\| github\.event\.issue\.number \}\}/);
  assert.match(source, /cancel-in-progress:\s*false/);
  assert.doesNotMatch(source, /queue:\s*max/, 'queue: max requires a separate documented decision');
  const group = /group: (.+)/.exec(source)[1];
  assert.doesNotMatch(group, /head\.sha|comment\.id|run_id|run_attempt/, 'group must not carry per-event identity');
  assert.match(group, /pull_request\.number \|\| github\.event\.issue\.number/, 'both trigger kinds must map to the PR number');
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

test('marker contract is versioned and carries run identity', () => {
  const marker = /opencode-review-commit:v3:\(\[0-9a-f\]\{40\}\):\(complete\|skipped\|pending\):\(\[1-9\]\[0-9\]\*\):\(\[1-9\]\[0-9\]\*\)/;
  assert.match(source, marker, 'the v3 marker regex must appear in both scripts');
  assert.doesNotMatch(source, /opencode-review-commit:v2/, 'v2 markers must not be honoured any more');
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
  assert.match(source, /Fail if any commit remains incomplete/);
  const gate = blocksNamed(source, 'Fail if any commit remains incomplete');
  assert.equal(gate.length, 1);
  assert.match(gate[0].text, /exit 1/);
});
