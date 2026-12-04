import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

import { blocksNamed, readWorkflow } from './workflow.mjs';

const workflow = readWorkflow();
const patchStep = blocksNamed(workflow, 'Apply repository-owned publisher patch')[0];
const patchDigest = /OCR_PUBLISHER_PATCHED_SHA256:\s*([0-9a-f]{64})/.exec(workflow)[1];
const upstreamDigest = /OCR_PUBLISHER_SCRIPT_SHA256:\s*([0-9a-f]{64})/.exec(workflow)[1];
const pinnedSourceCommit = /a758d9cbfb689937c7857ad64b2dd66adb58c0c2/.test(workflow);
const patchedPublisher =
  process.env.OCR_PATCHED_PUBLISHER && existsSync(process.env.OCR_PATCHED_PUBLISHER)
    ? process.env.OCR_PATCHED_PUBLISHER
    : null;

// Runs the real patch step against a fixture file. `expectFailure` asserts the
// step refuses to execute an unexpectedly unpatched or ambiguous publisher.
function runPatchStep(fixtureSource) {
  const directory = mkdtempSync(path.join(tmpdir(), 'ocr-patch-test-'));
  const fixture = path.join(directory, 'post-review-comments.js');
  writeFileSync(fixture, fixtureSource);
  const script = path.join(directory, 'patch.sh');
  writeFileSync(script, patchStep.text);
  return () =>
    execFileSync('bash', [script], {
      stdio: 'pipe',
      env: { ...process.env, OCR_PUBLISHER_PATH: fixture, OCR_PUBLISHER_PATCHED_SHA256: patchDigest },
    });
}

test('the patch step fails closed when no anchor matches', () => {
  assert.throws(runPatchStep('// unrelated upstream source\n'), /anchor not found: options/);
});

test('the patch step fails closed when an anchor is ambiguous', () => {
  const anchor = '  resolveOutdated = "",\n}) {\n';
  assert.throws(runPatchStep(`${anchor}\n${anchor}\n`), /anchor is not unique: options/);
});

test('the pinned source and patch digests are distinct and immutable', () => {
  assert.ok(pinnedSourceCommit, 'the upstream publisher commit must stay pinned');
  assert.match(upstreamDigest, /^[0-9a-f]{64}$/);
  assert.match(patchDigest, /^[0-9a-f]{64}$/);
  assert.notEqual(upstreamDigest, patchDigest);
});

test('the checked-in patched digest matches the patched publisher', { skip: patchedPublisher === null ? 'set OCR_PATCHED_PUBLISHER to the patched publisher file' : false }, () => {
  const actual = createHash('sha256').update(readFileSync(patchedPublisher)).digest('hex');
  assert.equal(actual, patchDigest);
});

const publisher = patchedPublisher ? await import(pathToFileURL(patchedPublisher).href) : null;

const OWNER = 'shahid1995';
const REPO = 'options-dashboard';
const PR = 42;
const SHA = 'a'.repeat(40);
const SUMMARY_TAG = `<!-- ocr-summary-run:pr${PR}-commit-${SHA} -->`;
const log = () => {};

function pageOf(count, total, { tag } = {}) {
  return Array.from({ length: count }, (_, index) => ({
    id: index + 1,
    body: tag && index === count - 1 ? `${SUMMARY_TAG}\nbody` : 'ordinary comment',
    html_url: `https://github.com/${OWNER}/${REPO}/pull/${PR}#issuecomment-${index + 1}`,
  }));
}

function pagedGithub({ pages, perPage = 100 }) {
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
    perPage,
  };
}

const behaviour = publisher === null ? { skip: 'set OCR_PATCHED_PUBLISHER to the patched publisher file' } : {};

test('a truncated issue-comment scan fails closed instead of reporting "no marker"', behaviour, async () => {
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

test('a summary marker on a later page is still found', behaviour, async () => {
  const pages = [pageOf(100), pageOf(100), pageOf(3, 203, { tag: true })];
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

test('non-sticky lookup ignores a summary that carries only the shared marker', behaviour, async () => {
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

test('a retry reuses the existing summary comment instead of creating another', behaviour, async () => {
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

// MORE_PATCH_TESTS
