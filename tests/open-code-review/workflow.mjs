// Helpers for the OpenCodeReview workflow suites.
//
// The workflow keeps its logic in inline `script: |` (actions/github-script) and
// `run: |` (bash) blocks so nothing has to be checked out from the PR head. These
// helpers extract those exact blocks from the committed YAML so the tests exercise
// the bytes that actually run.

import { execFileSync, spawnSync } from 'node:child_process';
import {
  accessSync,
  constants,
  mkdtempSync,
  readFileSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import path from 'node:path';

const inlineRequire = createRequire(path.join(process.cwd(), 'workflow-inline-script.cjs'));

export const WORKFLOW_PATH = '.github/workflows/open-code-review.yml';

export function readWorkflow(relativePath = WORKFLOW_PATH) {
  return readFileSync(path.resolve(process.cwd(), relativePath), 'utf8');
}

// Returns [{ stepName, key, text }] for every `script`/`run` block scalar, in
// document order. Any YAML block scalar header is recognised (`|`, `|-`, `|+`, `>`, …)
// so a reformatted workflow cannot silently stop being covered by the checks that read
// these blocks. Extracted text is dedented by the body's own indentation, which only has
// to be consistent and deeper than the key: an inconsistent body would hand the checks a
// different copy of the bytes that actually run, which is the case that must fail.
export function extractBlocks(source) {
  const lines = source.split('\n');
  const blocks = [];
  let index = 0;
  while (index < lines.length) {
    const match = /^(\s*)(script|run):\s*[|>][-+0-9]*\s*$/.exec(lines[index]);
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
      if (bodyIndent === null) bodyIndent = indentation;
      if (indentation < bodyIndent) {
        throw new Error(`block scalar at line ${index + 1} mixes indentation widths`);
      }
      body.push(line.slice(bodyIndent));
    }
    while (body.length > 0 && body[body.length - 1] === '') body.pop();
    if (bodyIndent === null) {
      // An empty body would otherwise vanish from `blocks`, and a suite that selects a
      // block by step name would then read a different block's bytes or fail with a
      // confusing `undefined`. Fail here, where the cause is visible.
      throw new Error(`block scalar at line ${index + 1} has no body`);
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
  const keyIndent = lines[index].search(/\S/);
  for (let i = index; i >= 0; i -= 1) {
    const match = STEP_NAME_LINE.exec(lines[i]);
    if (match) return (match[1] ?? '').trim().replace(/^['"]|['"]$/g, '');
    // A list item at the step's own indentation starts a new step. If that step has no
    // `name:` of its own, this block belongs to no named step: walking further back would
    // attribute it to the previous step, and a test selecting that name would then assert
    // against the wrong bytes. Block-scalar bodies are indented deeper than their key, so
    // a shell or YAML list inside them can never be mistaken for a step boundary.
    const indent = lines[i].search(/\S/);
    if (indent >= 0 && indent <= keyIndent && /^\s*-(\s|$)/.test(lines[i])) return '';
  }
  return '';
}

// Reads a job-level `env:` value straight out of the workflow, so the tests use the
// same single source of truth the scripts read through process.env. Only the shallowest
// `env:` block — the job's own — is read: a step-level `env:` sits deeper and applies to
// that step alone, so it can neither stand in for nor shadow a job value. Single-quoted,
// double-quoted and bare scalars all resolve to the same value, which is what YAML would
// hand the runner.
export function jobEnv(name, source = readWorkflow()) {
  if (!/^\w+$/.test(name)) {
    throw new Error(`job-level env keys are plain identifiers, got ${JSON.stringify(name)}`);
  }
  const entry = new RegExp(`^(\\s+)${name}:\\s*(?:'([^']*)'|"([^"]*)"|([^#\\s][^#]*?))\\s*$`);
  const lines = source.split('\n');
  // Only the shallowest `env:` block is a job-level one. A step's own `env:` sits deeper
  // and applies to that step alone, so treating it as a source would let a step value stand
  // in for the job value the scripts actually inherit.
  const envHeaderIndents = lines
    .map((line) => /^(\s+)env:\s*$/.exec(line))
    .filter(Boolean)
    .map((header) => header[1].length);
  if (envHeaderIndents.length === 0) {
    throw new Error('the workflow defines no job-level env block');
  }
  const jobEnvIndent = Math.min(...envHeaderIndents);
  for (let i = 0; i < lines.length; i += 1) {
    const header = /^(\s+)env:\s*$/.exec(lines[i]);
    if (!header || header[1].length !== jobEnvIndent) continue;
    for (let j = i + 1; j < lines.length; j += 1) {
      if (lines[j].trim() === '') continue;
      if (lines[j].search(/\S/) <= jobEnvIndent) break;
      const match = entry.exec(lines[j]);
      if (match) return (match[2] ?? match[3] ?? match[4]).trim();
    }
  }
  throw new Error(`job-level env ${name} is not defined in the workflow`);
}

export function blocksNamed(source, fragment) {
  const wanted = fragment.toLowerCase();
  return extractBlocks(source).filter((block) => block.stepName.toLowerCase().includes(wanted));
}

// Every temporary file of a test process lives under this one directory, which is
// removed when the process exits, so a long suite does not leave a temp directory per
// call behind.
let tempRoot = null;

export function tempDirectory() {
  if (tempRoot === null) {
    tempRoot = mkdtempSync(path.join(tmpdir(), 'ocr-workflow-test-'));
    process.once('exit', () => {
      try {
        rmSync(tempRoot, { recursive: true, force: true });
      } catch {
        // A leftover temp directory is not worth failing an otherwise passing test.
      }
    });
  }
  return tempRoot;
}

// Each file gets its own fresh directory under the shared root, so two calls with the
// same file name never resolve to the same path: a module required through one path is
// cached by Node, and a reused path would hand a later test the earlier test's code.
export function tempFile(name, contents, mode = 0o600) {
  const directory = mkdtempSync(path.join(tempDirectory(), 'case-'));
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

export const BASH = resolveBash();
const NODE = process.execPath;

export function bashSyntaxCheck(source) {
  execFileSync(BASH, ['-n', tempFile('step.sh', source)], { stdio: 'pipe' });
}

// Runs a `run:` block the way the runner would (bash with -euo pipefail) and returns
// its exit status and output instead of throwing, so a test can assert on a step that
// is supposed to fail.
export function runBash(source, { cwd = process.cwd(), env = {} } = {}) {
  const result = spawnSync(BASH, ['-euo', 'pipefail', tempFile('step.sh', source)], {
    cwd,
    env: { ...process.env, ...env },
    encoding: 'utf8',
  });
  // A spawn failure or a killed process is not a script result: rethrow it instead of
  // reporting it as a non-zero exit that the caller would read as "the step rejected"
  // and accept.
  if (result.error) throw result.error;
  if (result.status === null) {
    throw new Error(`bash did not exit normally (signal ${String(result.signal)})`);
  }
  return { status: result.status, stdout: result.stdout ?? '', stderr: result.stderr ?? '' };
}

// github-script bodies are CommonJS: they use require() and top-level await, because the
// runner places them inside an async function. The check therefore parses exactly that
// shape as a .cjs module instead of a module file that would reject require() or an
// async function body that would reject top-level await.
export function nodeSyntaxCheck(source) {
  execFileSync(NODE, ['--check', tempFile('step.cjs', wrapAsGithubScript(source))], { stdio: 'pipe' });
}

// Wraps a body the way the runner does, in the one shape both the syntax check and the
// execution share.
function wrapAsGithubScript(source) {
  const body = source.replace(/^/gm, '  ');
  return `module.exports = async function githubScript(github, context, core, require) {\n${body}\n};\n`;
}

// Executes an actions/github-script body the way the runner does: the body becomes the
// body of an async function with `github`, `context` and `core` (and CommonJS `require`)
// in scope. The function is materialised as a CommonJS module in a fresh temporary
// directory and loaded with `require`, so the checked-in bytes are parsed by Node's
// module loader exactly once instead of being compiled in-process from a string.
export function runGithubScript(source, { github, context, core, require: requireImpl = inlineRequire } = {}) {
  const scriptPath = tempFile('github-script-body.cjs', wrapAsGithubScript(source));
  const githubScript = createRequire(scriptPath)(scriptPath);
  if (typeof githubScript !== 'function') {
    throw new TypeError('workflow github-script body did not produce an async function');
  }
  return githubScript(github, context, core, requireImpl);
}

// A recorded `@actions/core` double. `setFailed` is kept apart from `error` on purpose:
// a test that asserted on the error bucket would otherwise also pass when the step
// failed the job instead of reporting a recoverable problem.
export function makeCore(overrides = {}) {
  const outputs = {};
  const messages = { notice: [], warning: [], error: [], info: [], failed: [] };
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
    setFailed: (message) => messages.failed.push(String(message)),
    ...overrides,
  };
}
