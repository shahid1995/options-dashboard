'use strict';

const COVERAGE_BUCKETS = ['selected', 'completed', 'reused', 'failed', 'waived'];
const OUTCOME_BUCKETS = ['completed', 'reused', 'failed', 'waived'];

function itemIds(items, bucket, errors) {
  const ids = [];
  const seen = new Set();
  const uniqueItems = [];
  let valid = true;
  for (const item of items) {
    if (!item || typeof item.item_id !== 'string' || item.item_id.length === 0 ||
        typeof item.path !== 'string' || item.path.length === 0 ||
        typeof item.fingerprint !== 'string' || item.fingerprint.length === 0) {
      errors.push(bucket + '_item_invalid');
      valid = false;
      continue;
    }
    // Do not add duplicates to uniqueItems: one malformed duplicate must not
    // also create a misleading cross-bucket overlap diagnostic.
    if (seen.has(item.item_id)) {
      errors.push(bucket + '_duplicate_item');
      valid = false;
      continue;
    }
    seen.add(item.item_id);
    ids.push(item.item_id);
    uniqueItems.push(item);
  }
  return { ids, seen, uniqueItems, valid };
}

function invalidCoverage(errors) {
  return {
    shapeValid: false,
    complete: false,
    errors,
    selectedFiles: null,
    completedFiles: null,
    reusedFiles: null,
    failedFiles: null,
    waivedFiles: null,
    selectedPaths: null,
    failedPaths: null,
    waivedPaths: null,
    failedDetails: null,
    providerFailedFiles: null,
  };
}

function validateCoverage(coverage) {
  const errors = [];
  if (!coverage || typeof coverage !== 'object' || Array.isArray(coverage)) {
    return invalidCoverage(['coverage_missing']);
  }

  let shapeValid = true;
  for (const bucket of COVERAGE_BUCKETS) {
    if (!Array.isArray(coverage[bucket])) {
      errors.push(bucket + '_not_array');
      shapeValid = false;
    }
  }
  if (!shapeValid) {
    return invalidCoverage(errors);
  }

  const parsedBuckets = new Map();
  for (const bucket of COVERAGE_BUCKETS) {
    const parsed = itemIds(coverage[bucket], bucket, errors);
    parsedBuckets.set(bucket, parsed);
    if (!parsed.valid) shapeValid = false;
  }

  const selected = parsedBuckets.get('selected');
  const selectedById = new Map(
    selected.uniqueItems.map((item) => [item.item_id, item])
  );
  const outcomeIds = new Set();

  for (const bucket of OUTCOME_BUCKETS) {
    const parsed = parsedBuckets.get(bucket);
    for (const item of parsed.uniqueItems) {
      const selectedItem = selectedById.get(item.item_id);
      if (!selected.seen.has(item.item_id)) {
        errors.push(bucket + '_item_not_selected');
        shapeValid = false;
      } else if (
        selectedItem.path !== item.path ||
        selectedItem.fingerprint !== item.fingerprint
      ) {
        errors.push(bucket + '_item_identity_mismatch');
        shapeValid = false;
      }

      if (outcomeIds.has(item.item_id)) {
        errors.push('coverage_outcome_overlap');
        shapeValid = false;
      } else {
        outcomeIds.add(item.item_id);
      }
    }
  }

  if (selected.ids.length === 0) {
    errors.push('no_selected_items');
    shapeValid = false;
  }
  if (outcomeIds.size !== selected.ids.length) {
    errors.push('selected_items_not_fully_accounted');
    shapeValid = false;
  }

  const failedDetails = coverage.failed.map((item) => ({
    path: item?.path,
    classification: typeof item?.classification === 'string' ? item.classification : 'unknown',
    reason: typeof item?.reason === 'string' ? item.reason : 'unspecified',
  }));
  const counts = {
    selectedFiles: coverage.selected.length,
    completedFiles: coverage.completed.length,
    reusedFiles: coverage.reused.length,
    failedFiles: coverage.failed.length,
    waivedFiles: coverage.waived.length,
    selectedPaths: coverage.selected.map((item) => item?.path).filter((p) => typeof p === 'string'),
    failedPaths: coverage.failed.map((item) => item?.path).filter((p) => typeof p === 'string'),
    waivedPaths: coverage.waived.map((item) => item?.path).filter((p) => typeof p === 'string'),
    failedDetails,
    providerFailedFiles: failedDetails.filter((item) => item.classification === 'provider').length,
  };

  if (counts.failedFiles > 0) errors.push('failed_items_present');
  if (counts.waivedFiles > 0) errors.push('waived_items_present');

  const complete = shapeValid &&
    counts.failedFiles === 0 &&
    counts.waivedFiles === 0 &&
    counts.completedFiles + counts.reusedFiles === counts.selectedFiles;

  return { shapeValid, complete, errors, ...counts };
}

function isNoSupportedFilesResult(result) {
  return !result?.manifest &&
    result?.status === 'skipped' &&
    result?.message === 'No supported files changed.' &&
    Array.isArray(result?.comments) &&
    result.comments.length === 0;
}

function isProviderRateLimited(stderr, stdout) {
  // Prefer the OCR CLI's structured retry report when it is available. Only
  // classify a terminally failed provider request with an explicit HTTP 429.
  try {
    const parsed = JSON.parse(String(stdout || ''));
    const requests = parsed?.retry_report?.requests;
    if (Array.isArray(requests) && requests.some((request) =>
      request?.outcome === 'failed' &&
      Array.isArray(request.attempts) &&
      request.attempts.some((attempt) =>
        attempt?.outcome === 'error' &&
        attempt?.error_class === 'rate_limited' &&
        attempt?.status_code === 429
      )
    )) {
      return true;
    }
  } catch {
    // The CLI can emit non-JSON stdout on a failed invocation; inspect only
    // explicit HTTP/status-code evidence in stderr below.
  }

  const log = String(stderr || '');
  return /(?:^|\n)[^\n]*(?:\bHTTP(?:\/\d(?:\.\d)?)?\s*[:=]?\s*429\b|\bstatus(?:[_ -]?code)\s*[:=]\s*429\b|\b429\s+too many requests\b)[^\n]*/i.test(log);
}

function invalidJsonDiagnostics(stdout, parseError) {
  const text = String(stdout || '');
  return {
    stdoutBytes: Buffer.byteLength(text, 'utf8'),
    stdoutEmpty: text.length === 0,
    stdoutParseError: typeof parseError?.name === 'string' && parseError.name.length > 0
      ? parseError.name
      : 'SyntaxError',
  };
}

function selectionStats(stderr, selectedFiles) {
  const log = String(stderr || '');
  const header = log.match(/\[ocr\]\s+(\d+)\s+file\(s\)\s+changed,\s+reviewing\s+\d+/i);
  const changedFiles = header ? Number(header[1]) : null;
  const filteredPaths = [];
  for (const line of log.split(/\r?\n/)) {
    const match = line.match(/^\[ocr\] Skipping (.+?) — (.+)$/);
    if (match) filteredPaths.push({ path: match[1], reason: match[2] });
  }
  return {
    changedFiles,
    notSelectedFiles: Number.isInteger(changedFiles) && Number.isInteger(selectedFiles)
      ? Math.max(0, changedFiles - selectedFiles)
      : null,
    filteredPaths,
    selectionWarning: log.trim() && !header
      ? 'OCR changed-file header was not found in stderr; changed/not-selected counts are unavailable.'
      : null,
  };
}

function inspectReviewResult(result, expectedSha, stderr) {
  if (isNoSupportedFilesResult(result)) {
    const selection = selectionStats(stderr, 0);
    return {
      kind: 'skipped',
      complete: false,
      errors: [],
      selectedFiles: 0,
      completedFiles: 0,
      reusedFiles: 0,
      failedFiles: 0,
      waivedFiles: 0,
      providerRateLimitedReviewInvocations: 0,
      selectedPaths: [],
      failedPaths: [],
      waivedPaths: [],
      ...selection,
    };
  }

  const manifest = result?.manifest;
  if (!manifest || typeof manifest !== 'object') {
    return { kind: 'invalid', complete: false, errors: ['manifest_missing'] };
  }
  if (manifest.input?.resolved_head !== expectedSha) {
    return { kind: 'invalid', complete: false, errors: ['manifest_sha_mismatch'] };
  }
  const terminalState = manifest.terminal_state;
  if (!['complete', 'partial'].includes(terminalState)) {
    return {
      kind: 'invalid',
      complete: false,
      terminalState,
      errors: ['manifest_terminal_state_invalid'],
    };
  }

  const coverage = validateCoverage(manifest.coverage);
  const errors = [...coverage.errors];
  if (terminalState !== 'complete') errors.push('terminal_state_' + terminalState);
  const selection = selectionStats(stderr, coverage.selectedFiles);
  const providerRetryFailedRequests = Number.isInteger(result?.retry_report?.failed_requests)
    ? result.retry_report.failed_requests
    : null;

  return {
    kind: 'review',
    complete: terminalState === 'complete' && coverage.complete,
    terminalState,
    errors,
    shapeValid: coverage.shapeValid,
    selectedFiles: coverage.selectedFiles,
    completedFiles: coverage.completedFiles,
    reusedFiles: coverage.reusedFiles,
    failedFiles: coverage.failedFiles,
    waivedFiles: coverage.waivedFiles,
    selectedPaths: coverage.selectedPaths,
    failedPaths: coverage.failedPaths,
    waivedPaths: coverage.waivedPaths,
    failedDetails: coverage.failedDetails,
    providerFailedFiles: coverage.providerFailedFiles,
    providerRetryFailedRequests,
    // A readable result manifest proves this invocation produced a result;
    // 429 invocations without a manifest are recorded on the failure path.
    providerRateLimitedReviewInvocations: 0,
    ...selection,
  };
}

function validateCoverageReport(report, expectedShas) {
  const errors = [];
  if (!Array.isArray(expectedShas)) {
    return { complete: false, errors: ['expected_shas_not_array'] };
  }
  const expected = new Set();
  if (expectedShas.length === 0) errors.push('expected_shas_empty');
  for (const sha of expectedShas) {
    if (typeof sha !== 'string' || !/^[0-9a-f]{40}$/.test(sha)) {
      errors.push('expected_sha_invalid');
      continue;
    }
    if (expected.has(sha)) errors.push('expected_sha_duplicate');
    expected.add(sha);
  }

  if (!report || typeof report !== 'object' || Array.isArray(report)) {
    errors.push('report_invalid');
    return { complete: false, errors };
  }
  if (report.schema_version !== 'strikenova.opencodereview-coverage/v1') {
    errors.push('report_schema_invalid');
  }
  if (!Array.isArray(report.commits)) errors.push('report_commits_not_array');
  if (!Array.isArray(report.failures)) errors.push('report_failures_not_array');

  if (!Array.isArray(report.commits)) {
    return { complete: false, errors };
  }

  const recorded = new Set();
  const failedStatusShas = new Set();
  const allowedStatuses = new Set(['complete', 'skipped', 'partial', 'failed', 'invalid']);
  for (const record of report.commits) {
    const sha = record?.sha;
    if (typeof sha !== 'string' || !/^[0-9a-f]{40}$/.test(sha)) {
      errors.push('coverage_record_sha_invalid');
      continue;
    }
    if (!expected.has(sha)) errors.push('coverage_record_sha_unexpected');
    if (recorded.has(sha)) errors.push('coverage_record_sha_duplicate');
    recorded.add(sha);

    if (!allowedStatuses.has(record?.status)) {
      errors.push('coverage_record_status_invalid');
    } else if (['partial', 'failed', 'invalid'].includes(record.status)) {
      failedStatusShas.add(sha);
    }
  }
  for (const sha of expected) {
    if (!recorded.has(sha)) errors.push('coverage_record_sha_missing');
  }

  const failureShas = new Set();
  if (Array.isArray(report.failures)) {
    for (const failure of report.failures) {
      const sha = failure?.sha;
      if (typeof sha !== 'string' || !/^[0-9a-f]{40}$/.test(sha)) {
        errors.push('coverage_failure_sha_invalid');
        continue;
      }
      if (!expected.has(sha)) errors.push('coverage_failure_sha_unexpected');
      if (failureShas.has(sha)) errors.push('coverage_failure_sha_duplicate');
      failureShas.add(sha);
    }

    // The two structures are generated from the same per-commit outcomes.
    // A failed/partial/invalid status must have one failure record, and a
    // failure record must never accompany a complete or skipped status.
    for (const sha of new Set([...failedStatusShas, ...failureShas])) {
      if (failedStatusShas.has(sha) !== failureShas.has(sha)) {
        errors.push('coverage_failure_status_mismatch');
      }
    }
  }
  return { complete: errors.length === 0, errors };
}

module.exports = {
  isNoSupportedFilesResult,
  isProviderRateLimited,
  invalidJsonDiagnostics,
  validateCoverageReport,
  inspectReviewResult,
  selectionStats,
  validateCoverage,
};
