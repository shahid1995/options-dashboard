// Focused unit tests for the helpers that read and execute the checked-in workflow
// blocks. These cover the boundary cases of the block extractor, the step-name pattern
// and the github-script runner, independently of the assertions in static.test.mjs.

import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';

import {
  bashSyntaxCheck,
  blocksNamed,
  extractBlocks,
  nodeSyntaxCheck,
  readWorkflow,
  runGithubScript,
} from './workflow.mjs';

test('a block under a step without a name is not attributed to the previous step', () => {
  const synthetic = [
    'jobs:',
    '  review:',
    '    steps:',
    '      - name: first',
    '        run: |',
    '          echo one',
    '      - uses: actions/checkout@0000000000000000000000000000000000000000',
    '        run: |',
    '          echo two',
    '      - name: third',
    '        script: |',
    '          return 3;',
    '',
  ].join('\n');
  const blocks = extractBlocks(synthetic).map((block) => [block.stepName, block.text.trim()]);
  assert.deepEqual(blocks, [
    ['first', 'echo one'],
    // The nameless step keeps its own block instead of inheriting `first`, so a test
    // selecting a step by name can never execute another step's bytes.
    ['', 'echo two'],
    ['third', 'return 3;'],
  ]);
});

test('extractBlocks returns every shell and script block in document order', () => {
  const source = readWorkflow();
  const blocks = extractBlocks(source);
  assert.ok(blocks.length >= 8, `expected several blocks, found ${blocks.length}`);
  assert.deepEqual(
    blocks.map((block) => block.key).filter((key) => key === 'script'),
    ['script', 'script'],
  );
  for (const block of blocks) {
    assert.ok(block.stepName.length > 0, `block without a step name: ${block.key}`);
    assert.ok(!block.text.startsWith(' '), `block is not dedented: ${block.stepName}`);
  }
});

test('an empty block scalar fails loudly instead of vanishing', () => {
  // A dropped block would leave a name-based lookup pointing at another block (or at
  // `undefined`), so a silently emptied step must be reported at its own line.
  assert.throws(
    () =>
      extractBlocks(
        'jobs:\n  demo:\n    steps:\n      - name: empty\n        run: |\n      - name: real\n        run: |\n          true\n',
      ),
    /block scalar at line 5 has no body/,
  );
});

test('extractBlocks does not rescan block bodies for nested block keys', () => {
  const source = [
    'jobs:',
    '  demo:',
    '    steps:',
    '      - name: Outer step',
    '        run: |',
    '          echo one',
    '          run: |', // belongs to the shell body, not a new block
    '          echo two',
    '      - name: Inner step',
    '        script: |',
    '          return 1;',
  ].join('\n');
  const blocks = extractBlocks(source);
  assert.deepEqual(blocks.map((block) => block.stepName), ['Outer step', 'Inner step']);
  assert.equal(blocks[0].text, 'echo one\nrun: |\necho two');
  assert.equal(blocks[1].text, 'return 1;');
});

test('step names parse from quoted, unquoted and indented name lines', () => {
  const cases = [
    ['      - name: Resolve PR and enumerate unreviewed commits', 'Resolve PR and enumerate unreviewed commits'],
    ['      - name: "Quoted double"', 'Quoted double'],
    ["      - name: 'Quoted single'", 'Quoted single'],
    ['      - name: Trailing spaces   ', 'Trailing spaces'],
    ['      - name:    Leading spaces', 'Leading spaces'],
    ['\t- name: Tab indented', 'Tab indented'],
  ];
  for (const [nameLine, expected] of cases) {
    const blocks = blocksNamed(`${nameLine}\n        run: |\n          true\n`, expected);
    assert.equal(blocks.length, 1, `name line did not parse: ${nameLine}`);
    assert.equal(blocks[0].stepName, expected);
  }
});

test('empty and malformed name lines never crash and never invent a name', () => {
  const empty = extractBlocks('      - name:\n        run: |\n          true\n');
  assert.equal(empty.length, 1);
  assert.equal(empty[0].stepName, '');

  // A commented-out name line is not a step name, exactly as the workflow parser reads it.
  const commented = extractBlocks('      - name: Real\n      # - name: commented out\n        run: |\n          true\n');
  assert.equal(commented[0].stepName, 'Real');

  const unnamed = extractBlocks('jobs:\n  demo:\n    run: |\n      true\n');
  assert.equal(unnamed.length, 1);
  assert.equal(unnamed[0].stepName, '');

  const notAName = extractBlocks('      - name: "unterminated\n        run: |\n          true\n');
  assert.equal(notAName[0].stepName, 'unterminated');
});

test('long and near-longest step names parse without backtracking', () => {
  const long = `long${' name'.repeat(4000)}`;
  const blocks = blocksNamed(`      - name: ${long}\n        run: |\n          true\n`, 'long');
  assert.equal(blocks[0].stepName, long);

  // Near-misses that a backtracking pattern would rescan: no trailing newline, a very
  // long run of spaces after the key, and a long line that is not a name key at all.
  const spaced = extractBlocks(`      - name:${' '.repeat(50000)}padded\n        run: |\n          true\n`);
  assert.equal(spaced[0].stepName, 'padded');

  const notAKey = `${' '.repeat(20000)}- description: not a step name`;
  const workflow = `      - name: Nearest\n        run: |\n          true\n${notAKey}\n`;
  assert.equal(extractBlocks(workflow)[0].stepName, 'Nearest');

  const huge = `      - name: ${'x'.repeat(100000)}\n        run: |\n          true\n`;
  assert.equal(blocksNamed(huge, 'x'.repeat(64))[0].stepName.length, 100000);
});

test('runGithubScript executes the body as an async function with injected globals', async () => {
  const github = { rest: { issues: { createComment: () => 'ok' } } };
  const context = { repo: { owner: 'o', repo: 'r' }, issue: { number: 7 } };
  const core = { setOutput: () => {} };
  const value = await runGithubScript(
    [
      'const comment = await github.rest.issues.createComment({});',
      'core.setOutput("seen", `${context.repo.owner}/${context.repo.repo}#${context.issue.number}`);',
      'return comment;',
    ].join('\n'),
    { github, context, core },
  );
  assert.equal(value, 'ok');
});

test('runGithubScript propagates body failures and injects the given require', async () => {
  assert.equal(await runGithubScript('return 1 + 1;'), 2);
  assert.equal(await runGithubScript('return require("sentinel");', { require: () => 'sentinel' }), 'sentinel');
  await assert.rejects(runGithubScript('throw new Error("boom");'), /boom/);
  // A syntax error surfaces while the generated module is being compiled, so it is thrown
  // by the call itself rather than becoming a rejected promise.
  assert.throws(() => runGithubScript('return (;'), /Unexpected token/);
});

test('runGithubScript isolates each body in its own module scope', async () => {
  // The body sees only the injected parameters; a binding declared by a previous body is
  // not visible to the next one. This is module-scope isolation, not a security sandbox:
  // the executed bytes are always the checked-in workflow source.
  const first = await runGithubScript('const previous = "leak"; return previous;');
  assert.equal(first, 'leak');
  const second = await runGithubScript('return typeof previous;');
  assert.equal(second, 'undefined');
});

test('syntax checks use fixed absolute executables and still reject broken blocks', () => {
  assert.doesNotThrow(() => bashSyntaxCheck('set -euo pipefail\necho ok\n'));
  assert.doesNotThrow(() => nodeSyntaxCheck('const value = 1;\n'));
  // Assert on the failure the check reports, not on execFileSync's own message wording.
  const failed = (error) => typeof error.status === 'number' && error.status !== 0;
  assert.throws(() => bashSyntaxCheck('if [ -z "x" ]; then\n'), failed);
  assert.throws(() => nodeSyntaxCheck('const = ;'), failed);
});

test('syntax checks ignore a poisoned PATH', () => {
  const originalPath = process.env.PATH;
  const directory = mkdtempSync(path.join(tmpdir(), 'ocr-poisoned-path-'));
  for (const name of process.platform === 'win32' ? ['bash.cmd', 'node.cmd'] : ['bash', 'node']) {
    const file = path.join(directory, name);
    writeFileSync(file, '#!/bin/sh\nexit 1\n', { mode: 0o755 });
  }
  try {
    process.env.PATH = directory;
    assert.doesNotThrow(() => bashSyntaxCheck('echo ok\n'));
    assert.doesNotThrow(() => nodeSyntaxCheck('const value = 1;\n'));
  } finally {
    process.env.PATH = originalPath;
    // The poisoned directory is created outside the suite's shared root, so it is removed
    // here rather than by the shared exit hook.
    rmSync(directory, { recursive: true, force: true });
  }
});
