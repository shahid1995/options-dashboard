// Shared guards for paper-execution entry points.
//
// The execution lock is application-wide and synchronous: it is acquired
// before the first await so two event handlers in different components or
// pages cannot both start paper execution or exit work. React busy state reads
// the same lock through useExecutionInFlight().

import { useSyncExternalStore } from "react";

export const MANUAL_ACK_CODE = "MANUAL_ACKNOWLEDGEMENT_REQUIRED";
export const REASSESS_RETRY_LIMIT = 2;

const LOCK_STATE_KEY = "__strikenova_paper_execution_lock_v1__";

function getLockState() {
  if (!globalThis[LOCK_STATE_KEY]) {
    globalThis[LOCK_STATE_KEY] = { active: null, listeners: new Set() };
  }
  return globalThis[LOCK_STATE_KEY];
}

function notifyLockChange() {
  const state = getLockState();
  for (const listener of Array.from(state.listeners)) {
    listener();
  }
}

export function isExecutionInFlight() {
  return getLockState().active !== null;
}

function subscribeExecutionLock(listener) {
  const state = getLockState();
  state.listeners.add(listener);
  return () => state.listeners.delete(listener);
}

function getExecutionLockSnapshot() {
  return isExecutionInFlight();
}

export function useExecutionInFlight() {
  return useSyncExternalStore(
    subscribeExecutionLock,
    getExecutionLockSnapshot,
    getExecutionLockSnapshot
  );
}

export function resetExecutionLockForTests() {
  const state = getLockState();
  if (state.active !== null) {
    state.active = null;
    notifyLockChange();
  }
}

export async function withExecutionLock(task) {
  const state = getLockState();
  if (state.active !== null) return { started: false };
  const token = Symbol("paper-execution-lock");
  state.active = token;
  notifyLockChange();
  try {
    const value = await task();
    return { started: true, value };
  } finally {
    if (state.active === token) {
      state.active = null;
      notifyLockChange();
    }
  }
}

export function acknowledgementErrorCode(error) {
  const detail = error?.response?.data?.detail ?? error?.message ?? "";
  return typeof detail === "string" ? detail.split(":")[0].trim() : "";
}

export function isManualAcknowledgementRequired(error) {
  return acknowledgementErrorCode(error) === MANUAL_ACK_CODE;
}

export function canReassess(code, attempts) {
  return code === MANUAL_ACK_CODE && attempts < REASSESS_RETRY_LIMIT;
}

const CONSENT_TOKEN_FIELDS = new Set(["assessment_token", "acknowledgement_token"]);

function isNonEmptyString(value) {
  return typeof value === "string" && value.length > 0;
}

function isValidConsentAssessment(assessment) {
  if (!assessment || typeof assessment !== "object" || Array.isArray(assessment)) {
    return false;
  }
  if (!isNonEmptyString(assessment.origin)) return false;
  if (!("candidate_id" in assessment)) return false;
  if (
    assessment.candidate_id !== null &&
    !isNonEmptyString(assessment.candidate_id)
  ) {
    return false;
  }
  if (typeof assessment.candidate_backed !== "boolean") return false;
  if (typeof assessment.opportunity_available !== "boolean") return false;
  if (!isNonEmptyString(assessment.day32_status)) return false;
  if (!isNonEmptyString(assessment.day33_status)) return false;
  if (!isNonEmptyString(assessment.risk_status)) return false;
  if (
    !Array.isArray(assessment.warnings) ||
    !assessment.warnings.every((warning) => typeof warning === "string")
  ) {
    return false;
  }
  if (typeof assessment.acknowledgement_required !== "boolean") return false;
  if (!isNonEmptyString(assessment.assessment_token)) return false;
  return true;
}

function compareKeys(a, b) {
  return a.localeCompare(b, "en");
}

function canonicalize(value) {
  if (Array.isArray(value)) return value.map(canonicalize);
  if (value && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort(compareKeys)) {
      out[key] = canonicalize(value[key]);
    }
    return out;
  }
  return value;
}

// Returns a canonical consent-context snapshot, or null when required fields
// are missing or malformed. Token fields are excluded because fresh tokens are
// issued for the same consent context; every other response field is included
// so a change in an existing or future consent-relevant field is detected.
export function buildConsentSnapshot(assessment) {
  if (!isValidConsentAssessment(assessment)) return null;
  const consentFields = {};
  for (const key of Object.keys(assessment).sort(compareKeys)) {
    if (CONSENT_TOKEN_FIELDS.has(key)) continue;
    consentFields[key] = assessment[key];
  }
  return JSON.stringify(canonicalize(consentFields));
}

export function consentSnapshotsEqual(previousSnapshot, nextSnapshot) {
  return (
    typeof previousSnapshot === "string" &&
    typeof nextSnapshot === "string" &&
    previousSnapshot === nextSnapshot
  );
}
