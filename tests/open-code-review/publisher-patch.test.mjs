import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

import { BASH, blocksNamed, readWorkflow, tempDirectory } from './workflow.mjs';

const workflow = readWorkflow();
const patchStep = blocksNamed(workflow, 'Apply repository-owned publisher patch')[0];
const patchedDigestMatch = /OCR_PUBLISHER_PATCHED_SHA256:\s*([0-9a-f]{64})/.exec(workflow);
const upstreamDigestMatch = /OCR_PUBLISHER_SCRIPT_SHA256:\s*([0-9a-f]{64})/.exec(workflow);
assert.ok(patchedDigestMatch, 'the workflow must define OCR_PUBLISHER_PATCHED_SHA256');
assert.ok(upstreamDigestMatch, 'the workflow must define OCR_PUBLISHER_SCRIPT_SHA256');
const patchDigest = patchedDigestMatch[1];
const upstreamDigest = upstreamDigestMatch[1];
const pinnedSourceCommit = /a758d9cbfb689937c7857ad64b2dd66adb58c0c2/.test(workflow);
// The publisher behaviour below is the reason this suite exists, so the patched file is
// mandatory: an unset or missing OCR_PATCHED_PUBLISHER fails the run instead of quietly
// skipping every behavioural test.
const patchedPublisher = process.env.OCR_PATCHED_PUBLISHER ?? '';
if (patchedPublisher === '') {
  throw new Error(
    'OCR_PATCHED_PUBLISHER must point at the patched publisher built by the workflow',
  );
}
if (!existsSync(patchedPublisher)) {
  throw new Error(`OCR_PATCHED_PUBLISHER does not exist: ${patchedPublisher}`);
}

// The anchor the patch step expects, read out of the step's own `apply('options', ...)`
// call, so this suite cannot drift from the workflow it exercises.
const OPTIONS_ANCHOR = (() => {
  const call = /apply\(\s*'options',\s*join\(([\s\S]*?)\),\s*join\(/.exec(patchStep.text);
  assert.ok(call, 'the patch step must still patch the options destructuring');
  const literals = [...call[1].matchAll(/'((?:[^'\\]|\\.)*)'/g)].map((match) => match[1]);
  assert.ok(literals.length >= 2, 'the options anchor must be a multi-line literal');
  return `${literals.join('\n')}\n`;
})();

// Runs the real patch step against a fixture file; the assertions here check that the
// step refuses to execute an unexpectedly unpatched or ambiguous publisher.
function runPatchStep(fixtureSource) {
  // Under the suite's shared root, removed when the process exits: the fixture directory
  // must not leak on every invocation of the patch step.
  const directory = mkdtempSync(path.join(tempDirectory(), 'patch-'));
  const fixture = path.join(directory, 'post-review-comments.js');
  writeFileSync(fixture, fixtureSource);
  const script = path.join(directory, 'patch.sh');
  writeFileSync(script, patchStep.text);
  return () =>
    // The fixed absolute bash, not whatever PATH resolves: the patch step is the one
    // place a substituted interpreter would change the bytes under test.
    execFileSync(BASH, [script], {
      stdio: 'pipe',
      env: { ...process.env, OCR_PUBLISHER_PATH: fixture, OCR_PUBLISHER_PATCHED_SHA256: patchDigest },
    });
}

test('the patch step fails closed when no anchor matches', () => {
  assert.throws(runPatchStep('// unrelated upstream source\n'), /anchor not found: options/);
});

test('the patch step fails closed when an anchor is ambiguous', () => {
  assert.throws(runPatchStep(`${OPTIONS_ANCHOR}\n${OPTIONS_ANCHOR}\n`), /anchor is not unique: options/);
});

test('the pinned source and patch digests are distinct and immutable', () => {
  assert.ok(pinnedSourceCommit, 'the upstream publisher commit must stay pinned');
  assert.match(upstreamDigest, /^[0-9a-f]{64}$/);
  assert.match(patchDigest, /^[0-9a-f]{64}$/);
  assert.notEqual(upstreamDigest, patchDigest);
});

test('the checked-in patched digest matches the patched publisher', () => {
  const actual = createHash('sha256').update(readFileSync(patchedPublisher)).digest('hex');
  assert.equal(actual, patchDigest);
});

const publisher = await import(pathToFileURL(patchedPublisher).href);

const OWNER = 'shahid1995';
const REPO = 'options-dashboard';
const PR = 42;
const SHA = 'a'.repeat(40);
const SUMMARY_TAG = `<!-- ocr-summary-run:pr${PR}-commit-${SHA} -->`;
const log = () => {};

function pageOf(count, { tag } = {}) {
  return Array.from({ length: count }, (_, index) => ({
    id: index + 1,
    body: tag && index === count - 1 ? `${SUMMARY_TAG}\nbody` : 'ordinary comment',
    html_url: `https://github.com/${OWNER}/${REPO}/pull/${PR}#issuecomment-${index + 1}`,
  }));
}

function pagedGithub({ pages }) {
  let calls = 0;
  return {
    get calls() {
      return calls;
    },
    rest: {
      issues: {
        listComments: async ({ page }) => {
          calls += 1;
          return { data: pages[page - 1] ?? [] };
        },
      },
    },
  };
}

test('a truncated issue-comment scan fails closed instead of reporting "no marker"', async () => {
  const fullPages = Array.from({ length: 50 }, () => pageOf(100));
  const github = pagedGithub({ pages: fullPages });
  await assert.rejects(
    () =>
      publisher.findSummaryIssueComment({
        github,
        owner: OWNER,
        repo: REPO,
        prNumber: PR,
        sticky: false,
        tag: SUMMARY_TAG,
        log,
      }),
    /pagination limit reached/,
  );
  assert.equal(github.calls, 50);
});

test('a summary marker on a later page is still found', async () => {
  const pages = [pageOf(100), pageOf(100), pageOf(3, { tag: true })];
  const github = pagedGithub({ pages });
  const found = await publisher.findSummaryIssueComment({
    github,
    owner: OWNER,
    repo: REPO,
    prNumber: PR,
    sticky: false,
    tag: SUMMARY_TAG,
    log,
  });
  assert.ok(found, 'the comment carrying this commit\'s tag must be located');
  assert.equal(found.id, 3);
});

test('non-sticky lookup ignores a summary that carries only the shared marker', async () => {
  const pages = [[{ id: 1, body: '<!-- ocr-summary -->\nsticky summary from another commit' }]];
  const github = pagedGithub({ pages });
  const found = await publisher.findSummaryIssueComment({
    github,
    owner: OWNER,
    repo: REPO,
    prNumber: PR,
    sticky: false,
    tag: SUMMARY_TAG,
    log,
  });
  assert.equal(found, null, 'a shared-marker summary must not be adopted as this commit\'s summary');
});

test('a retry reuses the existing summary comment instead of creating another', async () => {
  const existing = { id: 7, body: `${SUMMARY_TAG}\nexisting`, html_url: `https://github.com/${OWNER}/${REPO}/pull/${PR}#issuecomment-7` };
  let created = 0;
  const github = {
    rest: {
      issues: {
        listComments: async () => ({ data: [existing] }),
        createComment: async () => {
          created += 1;
          return { data: { id: 8, html_url: 'https://github.com/example/example/pull/1#issuecomment-8' } };
        },
      },
    },
  };
  const anchor = await publisher.ensureSummaryAnchor({
    github,
    owner: OWNER,
    repo: REPO,
    prNumber: PR,
    body: `${SUMMARY_TAG}\nbody`,
    sticky: false,
    tag: SUMMARY_TAG,
    log,
  });
  assert.equal(anchor.id, 7);
  assert.equal(created, 0, 'a retry must not create a second summary');
});

