'use strict';

const COVERAGE_BUCKETS = ['selected', 'completed', 'reused', 'failed', 'waived'];

function itemIds(items, bucket, errors) {
  const ids = [];
  const seen = new Set();
  for (const item of items) {
    if (!item || typeof item.item_id !== 'string' || item.item_id.length === 0 ||
        typeof item.path !== 'string' || item.path.length === 0) {
      errors.push(bucket + '_item_invalid');
      continue;
    }
    if (seen.has(item.item_id)) errors.push(bucket + '_duplicate_item');
    seen.add(item.item_id);
    ids.push(item.item_id);
  }
  return { ids, seen };
}

function validateCoverage(coverage) {
  const errors = [];
  if (!coverage || typeof coverage !== 'object' || Array.isArray(coverage)) {
    return { shapeValid: false, complete: false, errors: ['coverage_missing'] };
  }

  for (const bucket of COVERAGE_BUCKETS) {
    if (!Array.isArray(coverage[bucket])) errors.push(bucket + '_not_array');
  }
  if (errors.length) {
    return { shapeValid: false, complete: false, errors };
  }

  const selected = itemIds(coverage.selected, 'selected', errors);
  const selectedSet = selected.seen;
  const outcomeIds = new Set();

  const selectedById = new Map(
    coverage.selected
      .filter((item) => item && typeof item.item_id === 'string')
      .map((item) => [item.item_id, item])
  );
  for (const bucket of ['completed', 'reused', 'failed', 'waived']) {
    itemIds(coverage[bucket], bucket, errors);
    for (const item of coverage[bucket]) {
      if (!item || typeof item.item_id !== 'string') continue;
      const selectedItem = selectedById.get(item.item_id);
      if (!selectedSet.has(item.item_id)) {
        errors.push(bucket + '_item_not_selected');
      } else if (
        selectedItem.path !== item.path ||
        (selectedItem.fingerprint !== undefined && selectedItem.fingerprint !== item.fingerprint)
      ) {
        errors.push(bucket + '_item_identity_mismatch');
      }
      if (outcomeIds.has(item.item_id)) errors.push('coverage_outcome_overlap');
      outcomeIds.add(item.item_id);
    }
  }

  if (selected.ids.length === 0) errors.push('no_selected_items');
  if (outcomeIds.size !== selected.ids.length) errors.push('selected_items_not_fully_accounted');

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

  const shapeValid = !errors.some((error) =>
    error.endsWith('_not_array') ||
    error.endsWith('_item_invalid') ||
    error.endsWith('_duplicate_item') ||
    error.endsWith('_item_not_selected') ||
    error.endsWith('_item_identity_mismatch') ||
    error === 'coverage_outcome_overlap' ||
    error === 'selected_items_not_fully_accounted' ||
    error === 'no_selected_items'
  );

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
    notSelectedFiles: Number.isInteger(changedFiles)
      ? Math.max(0, changedFiles - selectedFiles)
      : null,
    filteredPaths,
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
  const selection = selectionStats(stderr, coverage.selectedFiles || 0);
  const providerRetryFailedRequests = Number.isInteger(result?.retry_report?.failed_requests)
    ? result.retry_report.failed_requests
    : null;

  return {
    kind: 'review',
    complete: terminalState === 'complete' && coverage.complete,
    terminalState,
    errors,
    shapeValid: coverage.shapeValid,
    selectedFiles: coverage.selectedFiles || 0,
    completedFiles: coverage.completedFiles || 0,
    reusedFiles: coverage.reusedFiles || 0,
    failedFiles: coverage.failedFiles || 0,
    waivedFiles: coverage.waivedFiles || 0,
    selectedPaths: coverage.selectedPaths || [],
    failedPaths: coverage.failedPaths || [],
    waivedPaths: coverage.waivedPaths || [],
    failedDetails: coverage.failedDetails || [],
    providerFailedFiles: coverage.providerFailedFiles || 0,
    providerRetryFailedRequests,
    ...selection,
  };
}

module.exports = {
  isNoSupportedFilesResult,
  inspectReviewResult,
  selectionStats,
  validateCoverage,
};
