// Helpers for the OpenCodeReview workflow suites.
//
// The workflow keeps its logic in inline `script: |` (actions/github-script) and
// `run: |` (bash) blocks so nothing has to be checked out from the PR head. These
// helpers extract those exact blocks from the committed YAML so the tests exercise
// the bytes that actually run.

import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';

const inlineRequire = createRequire(path.join(process.cwd(), 'workflow-inline-script.cjs'));

export const WORKFLOW_PATH = '.github/workflows/open-code-review.yml';

export function readWorkflow(relativePath = WORKFLOW_PATH) {
  return readFileSync(path.resolve(process.cwd(), relativePath), 'utf8');
}

// Returns [{ stepName, key, text }] for every `script: |` / `run: |` block, in
// document order. Extracted text is dedented by the block scalar's own indentation.
export function extractBlocks(source) {
  const lines = source.split('\n');
  const blocks = [];
  for (let i = 0; i < lines.length; i += 1) {
    const match = /^(\s*)(script|run):\s*\|\s*$/.exec(lines[i]);
    if (!match) continue;
    const indent = match[1].length;
    const body = [];
    let cursor = i + 1;
    for (; cursor < lines.length; cursor += 1) {
      const line = lines[cursor];
      if (line.trim() === '') {
        body.push('');
        continue;
      }
      const indentation = line.length - line.trimStart().length;
      if (indentation <= indent) break;
      body.push(line.slice(Math.min(indentation, indent + 2)));
    }
    while (body.length > 0 && body[body.length - 1] === '') body.pop();
    blocks.push({ stepName: precedingStepName(lines, i), key: match[2], text: body.join('\n') });
    i = cursor - 1;
  }
  return blocks;
}

function precedingStepName(lines, index) {
  for (let i = index; i >= 0; i -= 1) {
    const match = /^\s*- name:\s*(.+?)\s*$/.exec(lines[i]);
    if (match) return match[1].replace(/^['"]|['"]$/g, '');
  }
  return '';
}

export function blocksNamed(source, fragment) {
  const wanted = fragment.toLowerCase();
  return extractBlocks(source).filter((block) => block.stepName.toLowerCase().includes(wanted));
}

export function tempFile(name, contents, mode = 0o600) {
  const directory = mkdtempSync(path.join(tmpdir(), 'ocr-workflow-test-'));
  const file = path.join(directory, name);
  writeFileSync(file, contents, { mode });
  return file;
}

export function bashSyntaxCheck(source) {
  execFileSync('bash', ['-n', tempFile('step.sh', source)], { stdio: 'pipe' });
}

export function nodeSyntaxCheck(source) {
  execFileSync('node', ['--check', tempFile('step.mjs', source)], { stdio: 'pipe' });
}

// Executes an actions/github-script body the way the runner does: as the body of an
// async function with `github`, `context` and `core` (and CommonJS `require`) in scope.
export function runGithubScript(source, { github, context, core, require: requireImpl = inlineRequire }) {
  const body = source.replace(/^/gm, '  ');
  const wrapper = `(async () => {\n${body}\n})()`;
  // eslint-disable-next-line no-new-func
  return new Function('github', 'context', 'core', 'require', `return ${wrapper};`)(
    github,
    context,
    core,
    requireImpl,
  );
}

export function makeCore() {
  const outputs = {};
  const messages = { notice: [], warning: [], error: [], info: [] };
  return {
    outputs,
    messages,
    setOutput: (name, value) => {
      outputs[name] = String(value);
    },
    notice: (message) => messages.notice.push(String(message)),
    warning: (message) => messages.warning.push(String(message)),
    error: (message) => messages.error.push(String(message)),
    info: (message) => messages.info.push(String(message)),
    setFailed: (message) => messages.error.push(String(message)),
  };
}
