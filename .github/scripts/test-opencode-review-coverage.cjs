'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const {
  inspectReviewResult,
  isNoSupportedFilesResult,
  isProviderRateLimited,
  validateCoverage,
  validateCoverageReport,
  aggregateCoverage,
  selectionStats,
  invalidJsonDiagnostics,
} = require('./opencode-review-coverage.cjs');

const item = (id, path) => ({ item_id: id, path, fingerprint: id + '-fingerprint' });
const completeCoverage = {
  selected: [item('a', 'app/a.py'), item('b', 'tests/test_a.py'), item('c', 'docs/a.md')],
  completed: [item('a', 'app/a.py'), item('b', 'tests/test_a.py')],
  reused: [item('c', 'docs/a.md')],
  failed: [],
  waived: [],
};

assert.equal(validateCoverage(completeCoverage).complete, true, 'completed + reused should cover every selected item');
const mixedMalformedCoverage = structuredClone(completeCoverage);
mixedMalformedCoverage.completed[0] = null;
const mixedMalformedResult = validateCoverage(mixedMalformedCoverage);
assert.equal(mixedMalformedResult.complete, false);
assert.equal(mixedMalformedResult.selectedFiles, null,
  'an invalid item in one otherwise well-formed bucket must make coverage counts unknown');
assert.equal(mixedMalformedResult.completedFiles, null);

const missingCoverageShape = validateCoverage(null);
assert.equal(missingCoverageShape.selectedFiles, null,
  'missing coverage must report unknown counts rather than fabricated zeroes');
assert.equal(missingCoverageShape.providerFailedFiles, null);

const partialCoverage = structuredClone(completeCoverage);
partialCoverage.completed.pop();
partialCoverage.failed.push({
  ...item('b', 'tests/test_a.py'),
  classification: 'provider',
  reason: 'provider or subtask request failed',
});
partialCoverage.reused = [];
assert.equal(validateCoverage(partialCoverage).complete, false, 'a failed item must block completion');

const waivedCoverage = structuredClone(completeCoverage);
waivedCoverage.waived.push(waivedCoverage.reused.pop());
assert.equal(validateCoverage(waivedCoverage).complete, false, 'a waived item must block completion');

const underAccountedCoverage = structuredClone(completeCoverage);
underAccountedCoverage.reused = [];
assert.ok(validateCoverage(underAccountedCoverage).errors.includes('selected_items_not_fully_accounted'));

const overlappingCoverage = structuredClone(completeCoverage);
overlappingCoverage.completed.push(overlappingCoverage.reused[0]);
assert.ok(validateCoverage(overlappingCoverage).errors.includes('coverage_outcome_overlap'));

const duplicateCoverage = structuredClone(completeCoverage);
duplicateCoverage.completed.push(duplicateCoverage.completed[0]);
const duplicateResult = validateCoverage(duplicateCoverage);
assert.equal(duplicateResult.shapeValid, false);
assert.ok(duplicateResult.errors.includes('completed_duplicate_item'));
assert.equal(duplicateResult.errors.includes('coverage_outcome_overlap'), false,
  'a duplicate in one bucket should not emit a second overlap diagnostic');

const unknownCoverage = structuredClone(completeCoverage);
unknownCoverage.completed[0] = item('not-selected', 'app/other.py');
assert.ok(validateCoverage(unknownCoverage).errors.includes('completed_item_not_selected'));

const identityMismatch = structuredClone(completeCoverage);
identityMismatch.completed[0] = { ...identityMismatch.completed[0], path: 'app/renamed.py' };
const pathMismatchResult = validateCoverage(identityMismatch);
assert.equal(pathMismatchResult.shapeValid, false);
assert.ok(pathMismatchResult.errors.includes('completed_item_identity_mismatch'),
  'an outcome must preserve the selected item path and fingerprint');

const fingerprintMismatch = structuredClone(completeCoverage);
fingerprintMismatch.completed[0] = { ...fingerprintMismatch.completed[0], fingerprint: 'different' };
assert.ok(validateCoverage(fingerprintMismatch).errors.includes('completed_item_identity_mismatch'),
  'an outcome must preserve the selected item fingerprint');

const missingFingerprint = structuredClone(completeCoverage);
delete missingFingerprint.selected[0].fingerprint;
assert.equal(validateCoverage(missingFingerprint).shapeValid, false,
  'every selected item must provide a fingerprint');

const providerFailureCoverage = structuredClone(completeCoverage);
providerFailureCoverage.failed.push({
  ...providerFailureCoverage.selected[0],
  classification: 'provider',
  reason: 'provider or subtask request failed',
});
providerFailureCoverage.completed.shift();
const providerFailureResult = {
  manifest: {
    terminal_state: 'partial',
    input: { resolved_head: 'd'.repeat(40) },
    coverage: providerFailureCoverage,
  },
  retry_report: { failed_requests: 2 },
};
const providerInspection = inspectReviewResult(providerFailureResult, 'd'.repeat(40), '');
assert.equal(providerInspection.providerFailedFiles, 1);
assert.equal(providerInspection.providerRetryFailedRequests, 2);

assert.equal(isProviderRateLimited('HTTP 429'), true, 'a standalone HTTP 429 response line must be classified');
assert.equal(isProviderRateLimited('HTTP/1.1 429 Too Many Requests'), true);
assert.equal(isProviderRateLimited('status_code: 429'), false,
  'a bare status field in unstructured stderr is not sufficient provider-response evidence');
assert.equal(isProviderRateLimited('429 Too Many Requests'), false,
  'a status phrase without an HTTP response context is not sufficient evidence');
assert.equal(isProviderRateLimited('payload echoed HTTP 429 from an earlier request'), false,
  'HTTP status tokens embedded in echoed content must not classify this invocation');
assert.equal(isProviderRateLimited('HTTP 503 unavailable'), false);
assert.equal(isProviderRateLimited('this documentation mentions a rate limit but no request failed', ''),
  false, 'generic rate-limit mentions must not classify an unrelated process failure');
assert.equal(isProviderRateLimited('a log line contains the number 429 but no HTTP status', ''),
  false, 'an unrelated 429 token must not classify a provider failure');
const failed429RetryReport = {
  retry_report: {
    requests: [{
      outcome: 'failed',
      attempts: [{
        outcome: 'error',
        error_class: 'rate_limited',
        status_code: 429,
      }],
    }],
  },
};
assert.equal(isProviderRateLimited('', JSON.stringify(failed429RetryReport)), true,
  'a terminally failed structured provider request with HTTP 429 must be classified');
const recovered429RetryReport = {
  retry_report: {
    requests: [{
      outcome: 'recovered',
      attempts: [
        { outcome: 'error', error_class: 'rate_limited', status_code: 429 },
        { outcome: 'success', status_code: 200 },
      ],
    }],
  },
};
assert.equal(isProviderRateLimited('', JSON.stringify(recovered429RetryReport)), false,
  'a recovered 429 must not misclassify a different terminal process failure');
assert.deepEqual(invalidJsonDiagnostics('', new SyntaxError()), {
  stdoutBytes: 0,
  stdoutEmpty: true,
  stdoutParseError: 'SyntaxError',
}, 'empty invalid stdout should retain only bounded parse diagnostics');
assert.deepEqual(invalidJsonDiagnostics('not json', new SyntaxError()), {
  stdoutBytes: 8,
  stdoutEmpty: false,
  stdoutParseError: 'SyntaxError',
});
assert.deepEqual(invalidJsonDiagnostics('é', new SyntaxError()), {
  stdoutBytes: 2,
  stdoutEmpty: false,
  stdoutParseError: 'SyntaxError',
}, 'stdout byte counts must use UTF-8 bytes rather than JavaScript code units');
assert.deepEqual(invalidJsonDiagnostics('not json', {}), {
  stdoutBytes: 8,
  stdoutEmpty: false,
  stdoutParseError: 'SyntaxError',
}, 'missing parse-error names must use a stable safe fallback');

const shaA = 'a'.repeat(40);
const shaB = 'b'.repeat(40);
const shaC = 'c'.repeat(40);
const validCoverageReport = {
  schema_version: 'strikenova.opencodereview-coverage/v1',
  commits: [{ sha: shaA, status: 'complete' }, { sha: shaB, status: 'failed' }],
  failures: [{ sha: shaB, reason: 'provider failure' }],
};
assert.equal(validateCoverageReport(validCoverageReport, [shaA, shaB]).complete, true,
  'each pending commit must have exactly one coverage record');
const missingFailureEntry = structuredClone(validCoverageReport);
missingFailureEntry.failures = [];
assert.ok(validateCoverageReport(missingFailureEntry, [shaA, shaB]).errors.includes('coverage_failure_status_mismatch'),
  'a failed commit status must have a matching failure entry');
const mismatchedFailureEntry = structuredClone(validCoverageReport);
mismatchedFailureEntry.failures.push({ sha: shaA, reason: 'spurious failure' });
assert.ok(validateCoverageReport(mismatchedFailureEntry, [shaA, shaB]).errors.includes('coverage_failure_status_mismatch'),
  'a complete commit must not have a failure entry');
const duplicateFailureEntry = structuredClone(validCoverageReport);
duplicateFailureEntry.failures.push({ sha: shaB, reason: 'duplicate failure' });
assert.ok(validateCoverageReport(duplicateFailureEntry, [shaA, shaB]).errors.includes('coverage_failure_sha_duplicate'));
assert.ok(validateCoverageReport({
  schema_version: 'strikenova.opencodereview-coverage/v1',
  commits: [],
  failures: [],
}, []).errors.includes('expected_shas_empty'),
  'a non-empty pending review cannot be satisfied by an empty expected-SHA list');
const missingCoverageReport = structuredClone(validCoverageReport);
missingCoverageReport.commits.pop();
assert.ok(validateCoverageReport(missingCoverageReport, [shaA, shaB]).errors.includes('coverage_record_sha_missing'));
const duplicateCoverageReport = structuredClone(validCoverageReport);
duplicateCoverageReport.commits.push({ sha: shaA, status: 'complete' });
assert.ok(validateCoverageReport(duplicateCoverageReport, [shaA, shaB]).errors.includes('coverage_record_sha_duplicate'));
const unexpectedCoverageReport = structuredClone(validCoverageReport);
unexpectedCoverageReport.commits.push({ sha: shaC, status: 'complete' });
assert.ok(validateCoverageReport(unexpectedCoverageReport, [shaA, shaB]).errors.includes('coverage_record_sha_unexpected'));
assert.ok(validateCoverageReport(validCoverageReport, [shaA, shaA]).errors.includes('expected_sha_duplicate'));

assert.ok(validateCoverage({ selected: [], completed: [], reused: [], failed: [], waived: [] })
  .errors.includes('no_selected_items'), 'zero selected items must be represented as an explicit skip');


const aggregateRows = [
  { sha: shaA, status: 'complete', changedFiles: 8, providerRetryFailedRequests: 0 },
  { sha: shaB, status: 'skipped', changedFiles: null, providerRetryFailedRequests: null },
  { sha: shaC, status: 'complete', changedFiles: 3, providerRetryFailedRequests: 2 },
];
const changedFileAggregate = aggregateCoverage(aggregateRows, 'changedFiles', { excludeSkipped: true });
assert.equal(changedFileAggregate.value, 11,
  'skipped commits must not make measured changed-file totals unknown');
assert.equal(changedFileAggregate.knownSubtotal, 11);
assert.equal(changedFileAggregate.measuredCommitCount, 2);
assert.equal(changedFileAggregate.totalCommitCount, 3);
assert.equal(changedFileAggregate.includedCommitCount, 2);
assert.equal(changedFileAggregate.excludedSkippedCommitCount, 1);
assert.deepEqual(changedFileAggregate.unmeasuredCommits, []);
const retryAggregate = aggregateCoverage(aggregateRows, 'providerRetryFailedRequests', { excludeSkipped: true });
assert.equal(retryAggregate.value, 2,
  'skipped commits must not contaminate retry-failure totals');
const unknownAggregate = aggregateCoverage([
  { sha: shaA, status: 'complete' },
], 'changedFiles', { excludeSkipped: true });
assert.equal(unknownAggregate.value, null,
  'a real reviewed commit with an unavailable metric must keep the total unknown');
assert.deepEqual(unknownAggregate.unmeasuredCommits, [shaA]);

const result = {
  manifest: {
    terminal_state: 'complete',
    input: { resolved_head: 'a'.repeat(40) },
    coverage: completeCoverage,
  },
};
const inspected = inspectReviewResult(
  result,
  'a'.repeat(40),
  '[ocr] 5 file(s) changed, reviewing 3 in /repo\n[ocr] Skipping generated.py — filtered by path/extension rules'
);
assert.equal(inspected.complete, true);
assert.equal(inspected.changedFiles, 5);
assert.equal(inspected.notSelectedFiles, 2);
assert.equal(inspected.filteredPaths.length, 1);
assert.equal(inspected.providerRateLimitedReviewInvocations, 0,
  'a readable result manifest records zero invocations that failed without a manifest');
assert.equal(inspected.providerRetryFailedRequests, 0,
  'an omitted retry report means no retry requests failed');
const malformedRetryReport = { ...result, retry_report: {} };
assert.equal(inspectReviewResult(malformedRetryReport, 'a'.repeat(40), '').providerRetryFailedRequests, null,
  'a present retry report with an invalid count remains unknown');
assert.equal(inspected.selectionWarning, null);
const missingSelectionHeader = selectionStats('upstream OCR log format changed', 3);
assert.equal(missingSelectionHeader.changedFiles, null);
assert.equal(missingSelectionHeader.notSelectedFiles, null);
assert.ok(missingSelectionHeader.selectionWarning,
  'an unrecognized non-empty OCR log must make selection-metric degradation visible');

assert.equal(
  inspectReviewResult(result, 'b'.repeat(40), '').errors[0],
  'manifest_sha_mismatch',
  'a result for a different commit must be rejected'
);

const partialResult = structuredClone(result);
partialResult.manifest.terminal_state = 'partial';
assert.equal(inspectReviewResult(partialResult, 'a'.repeat(40), '').complete, false);

const skipped = {
  status: 'skipped',
  message: 'No supported files changed.',
  comments: [],
};
assert.equal(isNoSupportedFilesResult(skipped), true);
const skippedInspection = inspectReviewResult(skipped, 'c'.repeat(40), '');
assert.equal(skippedInspection.kind, 'skipped');
assert.equal(skippedInspection.providerFailedFiles, 0,
  'a policy-skipped commit must contribute a known zero provider-failed-file count');
assert.equal(skippedInspection.providerRetryFailedRequests, 0,
  'a policy-skipped commit must contribute a known zero retry-failure count');
assert.deepEqual(skippedInspection.failedDetails, []);
const skippedProviderAggregate = aggregateCoverage([
  { sha: 'd'.repeat(40), status: 'complete', providerFailedFiles: 2 },
  { sha: 'e'.repeat(40), status: 'skipped', ...skippedInspection },
], 'providerFailedFiles');
assert.equal(skippedProviderAggregate.value, 2,
  'a skipped commit must not turn measured provider-failure totals into unknown');

const malformed = structuredClone(result);
malformed.manifest.coverage.failed = null;
assert.equal(inspectReviewResult(malformed, 'a'.repeat(40), '').complete, false);
assert.equal(inspectReviewResult(malformed, 'a'.repeat(40), '').selectedFiles, null,
  'malformed coverage arrays must not be presented as zero selected files');


const workflowSource = fs.readFileSync('.github/workflows/open-code-review.yml', 'utf8');
const gitEnvironmentStart = workflowSource.indexOf('const gitEnv = { ...process.env };');
assert.notEqual(gitEnvironmentStart, -1,
  'Git child processes must receive an explicit scrubbed environment');
assert.ok(workflowSource.includes('delete gitEnv.OCR_LLM_TOKEN;'),
  'the OCR credential must be removed from the Git subprocess environment');
const gitVerificationStart = workflowSource.indexOf('actualSha = execFileSync(');
const gitVerificationEnd = workflowSource.indexOf(').trim();', gitVerificationStart);
assert.ok(gitVerificationStart !== -1 && gitVerificationEnd > gitVerificationStart,
  'the commit-object verification subprocess must exist');
assert.ok(workflowSource.slice(gitVerificationStart, gitVerificationEnd).includes('env: gitEnv'),
  'git rev-parse must use the credential-scrubbed environment');
const ocrInvocationStart = workflowSource.indexOf("const run = spawnSync('ocr', args, {");
const ocrInvocationEnd = workflowSource.indexOf('\n            });', ocrInvocationStart);
assert.ok(ocrInvocationStart !== -1 && ocrInvocationEnd > ocrInvocationStart,
  'the OCR CLI subprocess must exist');
assert.ok(workflowSource.slice(ocrInvocationStart, ocrInvocationEnd).includes('env: process.env'),
  'the OCR CLI must retain its token environment for authenticated provider calls');
const failureGateStart = workflowSource.indexOf('- name: Fail if any commit remains incomplete');
assert.notEqual(failureGateStart, -1, 'the fail-closed workflow gate must exist');
const failureGateEnd = workflowSource.indexOf('\n        shell: bash', failureGateStart);
assert.notEqual(failureGateEnd, -1, 'the fail-closed workflow gate must have a shell step');
const failureGate = workflowSource.slice(failureGateStart, failureGateEnd);
for (const stepId of [
  'resolve',
  'materialize_base',
  'fetch_publisher',
  'patch_publisher',
  'review_rules',
  'coverage_contract_test',
  'fetch_objects',
  'install_ocr',
  'configure_ocr',
  'review',
  'publish',
  'evidence',
  'artifacts',
  'coverage_artifact',
]) {
  assert.ok(
    failureGate.includes(`steps.${stepId}.outcome == 'failure'`),
    `fail-closed gate must catch failure of ${stepId}`
  );
}

console.log('OpenCodeReview coverage contract assertions passed.');
