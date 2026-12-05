test('the job fails when any commit stays incomplete', () => {
  const steps = parseWorkflowDocument().jobs['open-code-review'].steps;
  const gate = steps.find((step) => step.name === 'Fail if any commit remains incomplete');
  assert.ok(gate, 'the failure gate step must exist');
  assert.equal(gate.if, 'always()', 'the gate must run even when an earlier step failed or was skipped');
  for (const key of [
    'RESOLVE_OUTCOME',
    'FETCH_OUTCOME',
    'RULES_OUTCOME',
    'REVIEW_OUTCOME',
    'PUBLISH_OUTCOME',
    'PENDING_COUNT',
    'REVIEW_FAILURES',
    'PUBLISH_FAILURES',
    'COMPLETION_MARKERS',
  ]) {
    assert.ok(gate.env[key], `the gate must receive ${key} instead of inferring it`);
  }
  const text = gate.run;
  assert.match(text, /\[ "\$\{COMPLETION_MARKERS\}" = "\$\{PENDING_COUNT\}" \]/);
  assert.match(text, /\[ "\$\{REVIEW_OUTCOME\}" = 'success' \]/);
  assert.match(text, /\[ "\$\{PUBLISH_OUTCOME\}" = 'success' \]/);
  assert.match(text, /exit 0/, 'a run with no pending commits must not require a skipped publish step');
  assert.doesNotMatch(text, /\|\| true/, 'the gate must never swallow a failure');
});


test('trusted review rules are materialized from a validated default branch', () => {
  const resolver = blocksNamed(source, 'Resolve PR and enumerate')[0];
  assert.ok(resolver, 'the resolver step must exist');
  assert.match(resolver.text, /github\.rest\.repos\.get/);
  assert.match(resolver.text, /defaultBranch\.startsWith\('-'\)/);
  assert.match(resolver.text, /defaultBranch\.includes\('\.\.'\)/);
  assert.match(resolver.text, /core\.setOutput\('default_branch', defaultBranch\)/);

  const rules = blocksNamed(source, 'Materialize trusted review rules')[0];
  assert.ok(rules, 'the trusted rules step must exist');
  assert.match(rules.text, /refs\/heads\/\$\{DEFAULT_BRANCH\}/);
  assert.match(rules.text, /git show/);
});

test('missing commit objects are reported individually while unexpected Git errors fail', () => {
  const fetchStep = blocksNamed(source, 'Fetch PR Git objects')[0];
  assert.ok(fetchStep, 'the PR object-fetch step must exist');
  assert.match(fetchStep.text, /available\.push\(sha\)/);
  assert.match(fetchStep.text, /missing\.push\(sha\)/);
  assert.match(fetchStep.text, /Not a valid object name/);
  assert.match(fetchStep.text, /git cat-file failed for/);
  assert.match(fetchStep.text, /available_commits=/);
  assert.match(fetchStep.text, /missing_commits=/);

  const review = blocksNamed(source, 'Review each pending commit independently')[0];
  assert.match(review.text, /MISSING_COMMITS_JSON/);
  assert.match(review.text, /commit_object_unavailable_after_pr_head_update/);
});

test('provider configuration fails closed and only a verified publisher source is executed', () => {
  const configure = blocksNamed(source, 'Configure OpenCodeReview')[0];
  assert.match(configure.text, /ocr config unset provider/);
  assert.doesNotMatch(configure.text, /ocr config unset provider[^\n]*\|\| true/);

  const fetchSource = blocksNamed(source, 'Fetch pinned OpenCodeReview publisher source')[0];
  assert.match(fetchSource.text, /install -m 600/);
  assert.match(fetchSource.text, /OCR_PUBLISHER_SOURCE_PATH/);

  const patchStep = blocksNamed(source, 'Apply repository-owned publisher patch')[0];
  assert.match(patchStep.text, /sha256sum -c -/);
});
