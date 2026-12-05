// Helpers for the OpenCodeReview workflow suites.
//
// The workflow keeps its logic in inline `script: |` (actions/github-script) and
// `run: |` (bash) blocks so nothing has to be checked out from the PR head. These
// helpers extract those exact blocks from the committed YAML so the tests exercise
// the bytes that actually run.

import { execFileSync, spawnSync } from 'node:child_process';
import { accessSync, constants, mkdtempSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';

const inlineRequire = createRequire(path.join(process.cwd(), 'workflow-inline-script.cjs'));

export const WORKFLOW_PATH = '.github/workflows/open-code-review.yml';

export function readWorkflow(relativePath = WORKFLOW_PATH) {
  return readFileSync(path.resolve(process.cwd(), relativePath), 'utf8');
}

// Returns [{ stepName, key, text }] for every `script: |` / `run: |` block, in
// document order. Extracted text is dedented by the body's own indentation, which
// must be exactly two columns deeper than the `script:`/`run:` key: anything else
// would hand the checks a differently indented copy of the bytes that actually run.
export function extractBlocks(source) {
  const lines = source.split('\n');
  const blocks = [];
  let index = 0;
  while (index < lines.length) {
    const match = /^(\s*)(script|run):\s*\|\s*$/.exec(lines[index]);
    if (!match) {
      index += 1;
      continue;
    }
    const indent = match[1].length;
    const body = [];
    let bodyIndent = null;
    let cursor = index + 1;
    for (; cursor < lines.length; cursor += 1) {
      const line = lines[cursor];
      if (line.trim() === '') {
        body.push('');
        continue;
      }
      const indentation = line.length - line.trimStart().length;
      if (indentation <= indent) break;
      if (bodyIndent === null) {
        bodyIndent = indentation;
        if (bodyIndent !== indent + 2) {
          throw new Error(
            `block scalar at line ${index + 1} is indented by ${bodyIndent - indent} column(s) instead of 2`,
          );
        }
      }
      if (indentation < bodyIndent) {
        throw new Error(`block scalar at line ${index + 1} mixes indentation widths`);
      }
      body.push(line.slice(bodyIndent));
    }
    while (body.length > 0 && body[body.length - 1] === '') body.pop();
    if (bodyIndent === null) {
      index += 1;
      continue;
    }
    blocks.push({ stepName: precedingStepName(lines, index), key: match[2], text: body.join('\n') });
    index = cursor;
  }
  return blocks;
}

// A step key line is one literal prefix followed by the rest of the line. The value starts
// on a non-blank character, so the leading and trailing whitespace quantifiers can never
// overlap and the match stays linear. Whitespace and quoting are normalised afterwards,
// which keeps the extracted name identical to the old pattern.
const STEP_NAME_LINE = /^[ \t]*- name:[ \t]*(\S.*)?/;

function precedingStepName(lines, index) {
  for (let i = index; i >= 0; i -= 1) {
    const match = STEP_NAME_LINE.exec(lines[i]);
    if (match) return (match[1] ?? '').trim().replace(/^['"]|['"]$/g, '');
  }
  return '';
}

// Reads a job-level `env:` value straight out of the workflow, so the tests use the
// same single source of truth the scripts read through process.env.
export function jobEnv(name) {
  const pattern = new RegExp(`^\\s+${name}:\\s*'([^']*)'\\s*$`, 'm');
  const match = pattern.exec(readWorkflow());
  if (!match) throw new Error(`job-level env ${name} is not defined in the workflow`);
  return match[1];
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

// Executables are resolved to fixed, absolute paths instead of being looked up through
// PATH, so a writable PATH entry cannot substitute a different binary for the check.
const BASH_CANDIDATES = process.platform === 'win32'
  ? [
      'C:\\Program Files\\Git\\bin\\bash.exe',
      'C:\\Program Files\\Git\\usr\\bin\\bash.exe',
      'C:\\Program Files (x86)\\Git\\bin\\bash.exe',
    ]
  : ['/bin/bash', '/usr/bin/bash', '/usr/local/bin/bash', '/opt/homebrew/bin/bash'];

function isExecutableFile(candidate) {
  try {
    if (!statSync(candidate).isFile()) return false;
    if (process.platform !== 'win32') accessSync(candidate, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

function resolveBash() {
  const candidate = BASH_CANDIDATES.find(isExecutableFile);
  if (!candidate) {
    throw new Error(`No fixed bash executable found in: ${BASH_CANDIDATES.join(', ')}`);
  }
  return candidate;
}

const BASH = resolveBash();
const NODE = process.execPath;

export function bashSyntaxCheck(source) {
  execFileSync(BASH, ['-n', tempFile('step.sh', source)], { stdio: 'pipe' });
}

// Runs a `run:` block the way the runner would (bash with -euo pipefail) and returns
// its exit status and output instead of throwing, so a test can assert on a step that
// is supposed to fail.
export function runBash(source, { cwd = process.cwd(), env = {} } = {}) {
  const result = spawnSync('bash', ['-euo', 'pipefail', tempFile('step.sh', source)], {
    cwd,
    env: { ...process.env, ...env },
    encoding: 'utf8',
  });
  return { status: result.status, stdout: result.stdout ?? '', stderr: result.stderr ?? '' };
}

// github-script bodies are CommonJS: they use require() and top-level await, because the
// runner places them inside an async function. The check therefore parses exactly that
// shape as a .cjs module instead of a module file that would reject require() or an
// async function body that would reject top-level await.
export function nodeSyntaxCheck(source) {
  const wrapper = `module.exports = async function githubScript(github, context, core, require) {\n${source}\n};\n`;
  execFileSync(NODE, ['--check', tempFile('step.cjs', wrapper)], { stdio: 'pipe' });
}

// Executes an actions/github-script body the way the runner does: the body becomes the
// body of an async function with `github`, `context` and `core` (and CommonJS `require`)
// in scope. The function is materialised as a CommonJS module in a fresh temporary
// directory and loaded with `require`, so the checked-in bytes are parsed by Node's
// module loader exactly once instead of being compiled in-process from a string.
export function runGithubScript(source, { github, context, core, require: requireImpl = inlineRequire } = {}) {
  const body = source.replace(/^/gm, '  ');
  const wrapper = `module.exports = async function githubScript(github, context, core, require) {\n${body}\n};\n`;
  const scriptPath = tempFile('github-script-body.cjs', wrapper);
  const githubScript = createRequire(scriptPath)(scriptPath);
  if (typeof githubScript !== 'function') {
    throw new TypeError('workflow github-script body did not produce an async function');
  }
  return githubScript(github, context, core, requireImpl);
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
