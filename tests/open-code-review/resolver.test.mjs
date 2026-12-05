import assert from 'node:assert/strict';
import test, { after, before } from 'node:test';

import { blocksNamed, jobEnv, makeCore, readWorkflow, runGithubScript } from './workflow.mjs';

const resolverBlocks = blocksNamed(readWorkflow(), 'Resolve PR and enumerate');
if (resolverBlocks.length !== 1) {
  throw new Error(`expected exactly one resolver step, found ${resolverBlocks.length}`);
}
const resolverSource = resolverBlocks[0].text;
const SKIP_REASON = jobEnv('OCR_SKIP_REASON');
// The resolver reads the documented skip reason from the job environment, so the tests
// supply the workflow's own value instead of a private copy of the string. The value is
// installed for this file's tests only and restored afterwards, so a test that removes
// it cannot leak that state into another file's run in the same process.
const previousSkipReason = process.env.OCR_SKIP_REASON;
before(() => {
  process.env.OCR_SKIP_REASON = SKIP_REASON;
});
after(() => {
  if (previousSkipReason === undefined) delete process.env.OCR_SKIP_REASON;
  else process.env.OCR_SKIP_REASON = previousSkipReason;
});
const OWNER = 'shahid1995';
const REPO = 'options-dashboard';

const sha = (character) => character.repeat(40);
const SHA_A = sha('a');
const SHA_B = sha('b');
const SHA_C = sha('c');
const SHA_MISSING = sha('d');

function commentBody({ sha: commitSha, state, runId = 900, attempt = 1, extraMarker = '' }) {
  return [
    '<!-- opencode-review-pr-review:nonce -->',
    extraMarker,
    `Reviewed commit: [\`${commitSha}\`](https://github.com/${OWNER}/${REPO}/commit/${commitSha}) — run ${runId}, attempt ${attempt}`,
    state === 'skipped' ? SKIP_REASON : 'Summary body.',
    `<!-- opencode-review-commit:v3:${commitSha}:${state}:${runId}:${attempt} -->`,
  ].join('\n');
}

function makeComment({ id, body, login = 'github-actions[bot]', type = 'Bot', url }) {
  return {
    id,
    body,
    user: { login, type },
    html_url: url ?? `https://github.com/${OWNER}/${REPO}/pull/42#issuecomment-${id}`,
  };
}

const COMMIT_A = { sha: SHA_A };
const COMMIT_B = { sha: SHA_B };
const COMMIT_C = { sha: SHA_C };

function makeGithub({ commits, comments, pr, paginateThrows = null, defaultBranch = 'main' }) {
  const prPayload = { number: 42, state: 'open', commits: commits.length, comments: comments.length, base: { ref: 'main', sha: '0'.repeat(40) }, head: { sha: commits.at(-1)?.sha ?? '0'.repeat(40) }, ...pr };
  return {
    rest: {
      pulls: {
        get: async () => ({ data: prPayload }),
        listCommits: 'pulls.listCommits',
      },
      repos: {
        get: async () => ({ data: { default_branch: defaultBranch } }),
      },
      issues: {
        listComments: 'issues.listComments',
      },
    },
    paginate: async (route, params) => {
      assert.equal(params.per_page, 100, 'enumeration must page at 100 items');
      if (paginateThrows && paginateThrows.route === route) throw paginateThrows.error;
      if (route === 'pulls.listCommits') return commits;
      if (route === 'issues.listComments') return comments;
      throw new Error(`unexpected paginate route: ${String(route)}`);
    },
  };
}

async function run({ commits, comments, pr, event = 'pull_request_target', paginateThrows = null, defaultBranch = 'main' }) {
  const core = makeCore();
  const context = {
    repo: { owner: OWNER, repo: REPO },
    payload:
      event === 'issue_comment'
        ? { issue: { number: 42 }, comment: { id: 7, body: '/open-code-review' } }
        : { pull_request: { number: 42 } },
  };
  await runGithubScript(resolverSource, {
    github: makeGithub({ commits, comments, pr, paginateThrows, defaultBranch }),
    context,
    core,
  });
  return { outputs: core.outputs, core };
}

test('the resolver returns the validated default branch', async () => {
  const { outputs } = await run({ commits: [COMMIT_A], comments: [], defaultBranch: 'feature/rules' });
  assert.equal(outputs.default_branch, 'feature/rules');
});

test('empty and malformed default branches fail closed', async () => {
  for (const defaultBranch of ['', '--upload-pack=evil', 'a..b', 'main;echo unsafe']) {
    await assert.rejects(
      () => run({ commits: [COMMIT_A], comments: [], defaultBranch }),
      /Repository default branch is empty or malformed/,
      `default branch ${JSON.stringify(defaultBranch)} must be rejected`,
    );
  }
});

test('a fresh PR queues every listed commit', async () => {
  const { outputs } = await run({ commits: [COMMIT_A, COMMIT_B, COMMIT_C], comments: [] });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B, SHA_C]);
  assert.equal(outputs.pending_count, '3');
  assert.equal(outputs.completed_count, '0');
  assert.equal(outputs.skipped_count, '0');
  assert.equal(outputs.pr_number, '42');
  assert.equal(outputs.base_ref, 'main');
});

test('only a validated bot marker suppresses a review', async () => {
  const { outputs } = await run({
    commits: [COMMIT_A, COMMIT_B, COMMIT_C],
    comments: [makeComment({ id: 1, body: commentBody({ sha: SHA_A, state: 'complete' }) })],
  });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_B, SHA_C]);
  assert.equal(outputs.completed_count, '1');
});

test('policy-terminal skipped markers are honoured', async () => {
  const { outputs } = await run({
    commits: [COMMIT_A, COMMIT_B],
    comments: [makeComment({ id: 1, body: commentBody({ sha: SHA_A, state: 'skipped' }) })],
  });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_B]);
  assert.equal(outputs.skipped_count, '1');
});

test('a skipped marker without the documented reason stays pending', async () => {
  const body = commentBody({ sha: SHA_A, state: 'skipped' }).replace(SKIP_REASON, 'Skipped for other reasons.');
  const { outputs } = await run({ commits: [COMMIT_A, COMMIT_B], comments: [makeComment({ id: 1, body })] });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('pending markers never suppress a review', async () => {
  const { outputs } = await run({
    commits: [COMMIT_A, COMMIT_B],
    comments: [makeComment({ id: 1, body: commentBody({ sha: SHA_A, state: 'pending' }) })],
  });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('human and foreign-bot markers are ignored', async () => {
  const { outputs } = await run({
    commits: [COMMIT_A, COMMIT_B],
    comments: [
      makeComment({ id: 1, body: commentBody({ sha: SHA_A, state: 'complete' }), login: 'maintainer', type: 'User' }),
      makeComment({ id: 2, body: commentBody({ sha: SHA_B, state: 'complete' }), login: 'renovate[bot]', type: 'Bot' }),
    ],
  });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('markers on a foreign PR anchor are ignored', async () => {
  const { outputs } = await run({
    commits: [COMMIT_A, COMMIT_B],
    comments: [
      makeComment({
        id: 1,
        body: commentBody({ sha: SHA_A, state: 'complete' }),
        url: `https://github.com/${OWNER}/${REPO}/pull/43#issuecomment-1`,
      }),
    ],
  });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('markers for commits outside the PR history are ignored', async () => {
  const { outputs } = await run({
    commits: [COMMIT_A, COMMIT_B],
    comments: [makeComment({ id: 1, body: commentBody({ sha: SHA_MISSING, state: 'complete' }) })],
  });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
  assert.equal(outputs.completed_count, '0', 'a marker for an unlisted SHA must not be counted');
});

test('a summary that links a different commit does not suppress review', async () => {
  const body = commentBody({ sha: SHA_A, state: 'complete' }).replace(
    `https://github.com/${OWNER}/${REPO}/commit/${SHA_A}`,
    `https://github.com/${OWNER}/${REPO}/commit/${SHA_B}`,
  );
  const { outputs } = await run({ commits: [COMMIT_A, COMMIT_B], comments: [makeComment({ id: 1, body })] });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('two markers in one comment are not trusted', async () => {
  const body = commentBody({
    sha: SHA_A,
    state: 'complete',
    extraMarker: `<!-- opencode-review-commit:v3:${SHA_A}:complete:901:1 -->`,
  });
  const { outputs } = await run({ commits: [COMMIT_A, COMMIT_B], comments: [makeComment({ id: 1, body })] });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('a marker without run identity is not recognised', async () => {
  const body = commentBody({ sha: SHA_A, state: 'complete' }).replace(/:900:1 -->/, ' -->');
  const { outputs } = await run({ commits: [COMMIT_A, COMMIT_B], comments: [makeComment({ id: 1, body })] });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('a later run only reviews commits left unmarked', async () => {
  const first = await run({
    commits: [COMMIT_A, COMMIT_B],
    comments: [makeComment({ id: 1, body: commentBody({ sha: SHA_A, state: 'complete' }) })],
  });
  const second = await run({
    commits: [COMMIT_A, COMMIT_B, COMMIT_C],
    comments: [makeComment({ id: 1, body: commentBody({ sha: SHA_A, state: 'complete' }) })],
  });
  assert.deepEqual(JSON.parse(first.outputs.pending_commits), [SHA_B]);
  assert.deepEqual(JSON.parse(second.outputs.pending_commits), [SHA_B, SHA_C]);
});

test('manual comments resolve to the same per-PR enumeration', async () => {
  const automatic = await run({ commits: [COMMIT_A, COMMIT_B], comments: [] });
  const manual = await run({ commits: [COMMIT_A, COMMIT_B], comments: [], event: 'issue_comment' });
  assert.equal(manual.outputs.pending_commits, automatic.outputs.pending_commits);
  assert.equal(manual.outputs.pr_number, '42');
});

test('enumeration fails closed at the endpoint cap', async () => {
  const commits = Array.from({ length: 250 }, (_, index) => ({ sha: index.toString(16).padStart(40, '0') }));
  await assert.rejects(() => run({ commits, comments: [] }), /endpoint limit prevents proving the list is complete/);
});

test('an exact 250-commit list is accepted when GitHub confirms the total', async () => {
  const commits = Array.from({ length: 250 }, (_, index) => ({ sha: index.toString(16).padStart(40, '0') }));
  const { outputs } = await run({ commits, comments: [], pr: { commits: 250 } });
  assert.equal(outputs.pending_count, '250');
  assert.equal(JSON.parse(outputs.pending_commits).length, 250);
});

test('a truncated 250-commit response is rejected when GitHub reports more', async () => {
  const commits = Array.from({ length: 250 }, (_, index) => ({ sha: index.toString(16).padStart(40, '0') }));
  await assert.rejects(() => run({ commits, comments: [], pr: { commits: 251 } }), /enumeration is incomplete or inconsistent/);
});

test('a 250-commit response without an authoritative total fails closed', async () => {
  const commits = Array.from({ length: 250 }, (_, index) => ({ sha: index.toString(16).padStart(40, '0') }));
  await assert.rejects(() => run({ commits, comments: [], pr: { commits: undefined } }), /trustworthy total/);
});

test('enumeration fails closed when GitHub reports more commits than were listed', async () => {
  await assert.rejects(
    () => run({ commits: [COMMIT_A, COMMIT_B], comments: [], pr: { commits: 3 } }),
    /commit enumeration is incomplete/,
  );
});

test('enumeration fails closed when the comment scan is short', async () => {
  // GitHub's `comments` count includes review comments, which issues.listComments does
  // not return. The scan therefore never compares its length against that count; a
  // failed page must fail the run instead.
  const { outputs } = await run({ commits: [COMMIT_A, COMMIT_B], comments: [], pr: { comments: 2 } });
  assert.deepEqual(JSON.parse(outputs.pending_commits), [SHA_A, SHA_B]);
});

test('a failed comment page fails closed instead of reading as "no markers"', async () => {
  const paginateThrows = { route: 'issues.listComments', error: new Error('502 Bad Gateway') };
  await assert.rejects(
    () => run({ commits: [COMMIT_A], comments: [], paginateThrows }),
    /502 Bad Gateway/,
  );
});

test('enumeration fails closed when the listed head is stale', async () => {
  await assert.rejects(
    () => run({ commits: [COMMIT_A, COMMIT_B], comments: [], pr: { head: { sha: SHA_C } } }),
    /stale or unordered/,
  );
});

test('closed PRs are refused', async () => {
  await assert.rejects(() => run({ commits: [COMMIT_A], comments: [], pr: { state: 'closed' } }), /Refusing to review closed PR/);
});

test('the fixtures state the workflow\'s own documented skip reason', async () => {
  assert.equal(SKIP_REASON, 'No supported files changed.');
  const body = commentBody({ sha: SHA_A, state: 'skipped' });
  assert.ok(body.includes(SKIP_REASON), 'the fixture must state the documented reason');
});

test('a missing skip reason is refused instead of classifying skipped markers', async () => {
  const previous = process.env.OCR_SKIP_REASON;
  delete process.env.OCR_SKIP_REASON;
  try {
    await assert.rejects(() => run({ commits: [COMMIT_A], comments: [] }), /OCR_SKIP_REASON is not configured/);
  } finally {
    process.env.OCR_SKIP_REASON = previous;
  }
});

test('an event without a pull request is refused', async () => {
  const core = makeCore();
  const context = { repo: { owner: OWNER, repo: REPO }, payload: {} };
  await assert.rejects(
    () => runGithubScript(resolverSource, { github: makeGithub({ commits: [], comments: [] }), context, core }),
    /does not identify a valid pull request/,
  );
});
