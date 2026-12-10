"""Fail-closed gate over the pytest JUnit reports produced by CI.

The PostgreSQL workflows keep pytest's exit status in a side file and write a
JUnit XML report, so the job can upload sanitized evidence before deciding the
outcome. This script makes that decision, for **every** suite, from the
artifacts CI actually produced:

    python scripts/pytest_gate.py \
        --suite 'integration|issue145-application.xml|issue145-application.rc' \
        --suite 'regression|issue145-regression.xml|issue145-regression.rc'

A three-part ``--suite`` spec takes its minimum from the version-controlled
floor file (``scripts/pytest_floors.json`` next to this script). The floors path
is a module constant, not an argument: the only file that may supply a floor is
the committed one next to this script, so an invocation can neither point the
gate at an arbitrary path on the runner nor override a floor with a file of its
own. The workflows therefore name a suite and its artifacts only, and the
integer floor exists in exactly one place. A four-part spec
(``label|MIN|xml|rc``) is still accepted for an ad-hoc check and carries its own
explicit minimum.

The floors are the complete collected populations of those suites as the
workflows select them, not estimates: each is
``pytest --collect-only <selection> | tail -1`` on the same interpreter. They
are committed by hand and never derived from a test run, because a floor read
back from the run would silently drop when tests disappear.

A suite passes only when all of the following hold:

* its recorded exit code exists, is readable and is exactly ``0`` — a
  missing, unreadable or non-zero status fails the suite and suppresses its
  passing count entirely, so a failed suite never prints ``N passed`` beside
  its error;
* its JUnit XML report exists and parses;
* the report has a ``testsuite``/``testsuites`` root with at least one
  ``testsuite`` and every suite carries consistent, non-negative ``tests``,
  ``failures``, ``errors`` and ``skipped`` counts;
* the recorded counts agree with the ``testcase`` elements actually present
  (a report that claims more or fewer tests than it lists is rejected);
* there are no failures, errors or skips;
* the derived passed count (``tests - failures - errors - skipped``) is at
  least the declared minimum.

The JUnit XML is the only acceptance-count source. The text logs are retained
for diagnostics and are never parsed by this gate, so arbitrary test or
teardown output — including a fabricated ``999999 failed`` or ``999 passed``
line before or after the real summary — cannot change the decision.

The minimum is a floor, not a target: dropping or silently skipping tests
lowers the passed count and fails the gate until the change is made explicit
in the workflow alongside the test that added or removed coverage.

Exit status: ``0`` all suites pass, ``1`` at least one suite fails, ``2`` the
gate itself was invoked incorrectly.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat

#: The largest report the gate will read. A CI report is far smaller; the cap
#: keeps a corrupt or hostile artifact from consuming the runner's memory.
_MAX_REPORT_BYTES = 64 * 1024 * 1024

#: The authoritative minimum-passed floors, one per required suite. This file is
#: the single source: the workflows pass a suite label and its artifact paths,
#: and this gate refuses to run a required suite without a configured floor.
_FLOORS_PATH = pathlib.Path(__file__).resolve().with_name("pytest_floors.json")


class GateError(Exception):
    """The report cannot be trusted as acceptance evidence."""


def _count_attr(element: ET.Element, name: str) -> int:
    raw = element.get(name)
    if raw is None:
        raise GateError(f"<{element.tag}> is missing the {name!r} attribute")
    try:
        value = int(raw)
    except ValueError:
        raise GateError(
            f"<{element.tag}> has a non-integer {name!r} attribute ({raw!r})"
        ) from None
    if value < 0:
        raise GateError(
            f"<{element.tag}> has a negative {name!r} attribute ({value})"
        )
    return value


def _suite_counts(suite: ET.Element) -> tuple[int, int, int, int]:
    """Validate one ``<testsuite>`` and return (tests, failures, errors, skipped).

    The declared counters must agree with the ``testcase`` elements the report
    actually lists. That cross-check is what stops a report whose summary says
    everything passed while individual cases are marked failed/skipped.
    """
    tests = _count_attr(suite, "tests")
    failures = _count_attr(suite, "failures")
    errors = _count_attr(suite, "errors")
    skipped = _count_attr(suite, "skipped")
    if failures + errors + skipped > tests:
        raise GateError(
            f"<testsuite {suite.get('name', '?')!r}> reports "
            f"{failures} failure(s), {errors} error(s) and {skipped} skip(s) "
            f"for only {tests} test(s)"
        )
    if suite.find("testsuite") is not None:
        raise GateError(
            f"<testsuite {suite.get('name', '?')!r}> contains a nested "
            "<testsuite>; nested reports are ambiguous and are rejected"
        )

    cases = suite.findall("testcase")
    if len(cases) != tests:
        raise GateError(
            f"<testsuite {suite.get('name', '?')!r}> declares {tests} test(s) "
            f"but lists {len(cases)} <testcase> element(s)"
        )

    observed_failures = sum(1 for case in cases if case.find("failure") is not None)
    observed_errors = sum(1 for case in cases if case.find("error") is not None)
    observed_skipped = sum(1 for case in cases if case.find("skipped") is not None)
    if (observed_failures, observed_errors, observed_skipped) != (
        failures,
        errors,
        skipped,
    ):
        raise GateError(
            f"<testsuite {suite.get('name', '?')!r}> counters do not match its "
            f"<testcase> elements (declared failures/errors/skips "
            f"{failures}/{errors}/{skipped}, observed "
            f"{observed_failures}/{observed_errors}/{observed_skipped})"
        )
    return tests, failures, errors, skipped


def _reject_declarations(raw: bytes, path: pathlib.Path) -> None:
    """Refuse DOCTYPE and entity declarations at the parser boundary.

    A byte-prefix scan can be defeated by a comment that pushes the
    declaration past the prefix, so the decision comes from expat's own
    declaration events. That also keeps ordinary text honest: the literal
    string ``<!DOCTYPE`` inside a comment or CDATA is never a declaration
    event, and a UTF-16 document (BOM or ``encoding`` declaration) is read as
    the parser reads it.

    A malformed document raises ``ExpatError``; it is left to
    ``ET.fromstring`` below, which reports the precise parse failure and is
    the only path that accepts a report. ``LookupError``/``ValueError`` are
    left to it for the same reason: an XML declaration naming an encoding
    expat does not know raises ``LookupError`` (``unknown encoding: ...``)
    here, before any element is seen, and a conflicting multi-byte declaration
    is rejected with ``ValueError`` on some runtimes. Both are the *document's*
    problem, not a declaration, and ``_read_report`` converts them into a
    controlled ``GateError`` instead of letting them escape as a traceback.
    """
    parser = expat.ParserCreate()

    def _refuse(*_args):
        raise GateError(f"{path} contains a DOCTYPE/ENTITY declaration")

    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.UnparsedEntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _refuse
    try:
        parser.Parse(raw, True)
    except (expat.ExpatError, LookupError, ValueError):
        pass


def _read_report(path: pathlib.Path) -> tuple[int, int, int, int]:
    """Parse and validate a JUnit XML report; return summed counts."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise GateError(f"cannot read {path} ({type(exc).__name__})") from None
    if size <= 0:
        raise GateError(f"{path} is empty")
    if size > _MAX_REPORT_BYTES:
        raise GateError(f"{path} is larger than {_MAX_REPORT_BYTES} bytes")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise GateError(f"cannot read {path} ({type(exc).__name__})") from None
    # JUnit is a plain data document. Entities/DOCTYPEs are never needed and
    # are refused wherever they appear, not just in a fixed prefix.
    _reject_declarations(raw, path)
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError, LookupError) as exc:
        # ``ET.fromstring`` raises more than ``ParseError`` for a document whose
        # XML declaration cannot be honoured: a conflicting ``encoding``
        # attribute raises ``ValueError`` on some runtimes and an encoding expat
        # does not know raises ``LookupError`` (``unknown encoding: ...``).
        # Neither is a ``GateError``, so without this they would escape
        # ``check()`` as an unhandled traceback that hides every later suite —
        # the failure mode the surrounding code exists to prevent. Converting
        # them keeps the gate fail-closed and controlled: the report is refused
        # with the parser's own message, and processing continues.
        raise GateError(f"{path} is not well-formed XML ({exc})") from None

    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = [child for child in root if child.tag == "testsuite"]
        if len(suites) != len(list(root)):
            raise GateError(
                f"{path} has a <testsuites> root with non-<testsuite> children"
            )
    else:
        raise GateError(
            f"{path} has root <{root.tag}>, expected <testsuite> or <testsuites>"
        )
    if not suites:
        raise GateError(f"{path} contains no <testsuite>")

    totals = [0, 0, 0, 0]
    for suite in suites:
        counts = _suite_counts(suite)
        for index, value in enumerate(counts):
            totals[index] += value
    return totals[0], totals[1], totals[2], totals[3]


def load_floors(path: pathlib.Path) -> dict[str, int]:
    """Read and validate the version-controlled floor configuration.

    Fail closed on anything ambiguous: a missing/unreadable/malformed file, a
    non-object document, an empty label, a non-integer (``bool`` included) or
    non-positive floor. A floor of zero would make a completely empty suite
    indistinguishable from a real one.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        # A non-UTF-8 floors file is a configuration error, not a traceback:
        # report it through the documented status-2 path like any other
        # malformed configuration.
        raise GateError(
            f"the floors file {path} is not valid UTF-8"
        ) from None
    except OSError as exc:
        raise GateError(f"cannot read the floors file {path} ({type(exc).__name__})") from None

    duplicate_keys: list[str] = []

    def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        seen: dict[str, object] = {}
        for key, value in pairs:
            if key in seen:
                duplicate_keys.append(key)
            seen[key] = value
        return seen

    try:
        document = json.loads(raw, object_pairs_hook=_pairs)
    except ValueError as exc:
        raise GateError(f"the floors file {path} is not valid JSON ({exc})") from None
    if duplicate_keys:
        # A repeated key would silently keep the last value; the ceiling that
        # applies must be unambiguous.
        raise GateError(
            f"the floors file {path} repeats suite label(s): "
            + ", ".join(sorted(set(duplicate_keys)))
        )
    if not isinstance(document, dict):
        raise GateError(f"the floors file {path} must contain a JSON object")
    floors: dict[str, int] = {}
    for label, value in document.items():
        if not isinstance(label, str) or not label.strip():
            raise GateError(f"the floors file {path} has an empty suite label")
        if isinstance(value, bool) or not isinstance(value, int):
            raise GateError(
                f"the floors file {path} has a non-integer floor for {label!r}"
            )
        if value <= 0:
            raise GateError(
                f"the floors file {path} has a non-positive floor for {label!r}"
            )
        normalized = label.strip()
        if normalized in floors:
            # ``"integration"`` and ``" integration "`` are the same suite;
            # keeping the last value would make the effective floor depend on
            # document order.
            raise GateError(
                f"the floors file {path} declares {normalized!r} more than once "
                "after normalisation"
            )
        floors[normalized] = value
    if not floors:
        raise GateError(f"the floors file {path} declares no suites")
    return floors


class Suite:
    def __init__(self, spec: str, floors: dict[str, int] | None = None) -> None:
        parts = spec.split("|")
        if len(parts) not in (3, 4):
            raise ValueError(
                f"invalid --suite {spec!r}: expected 'label|xml|rc' "
                "(floor from the floors file) or 'label|min_passed|xml|rc'"
            )
        if len(parts) == 4:
            label, minimum, report, rc = parts
        else:
            label, report, rc = parts
            minimum = None
        self.label = label.strip()
        if minimum is None:
            configured = (floors or {}).get(self.label)
            if configured is None:
                raise ValueError(
                    f"invalid --suite {spec!r}: {self.label!r} has no floor in the "
                    "floors file; add it there rather than repeating a number here"
                )
            self.minimum = configured
        else:
            try:
                self.minimum = int(minimum)
            except ValueError:
                # ``int()``'s own message names the value but not which --suite
                # it came from, and an operator pasting several specs needs to
                # know which one to fix.
                raise ValueError(
                    f"invalid --suite {spec!r}: {minimum!r} is not an integer minimum"
                ) from None
        self.report = pathlib.Path(report.strip())
        self.rc = pathlib.Path(rc.strip())


def check(suite: Suite, errors: list[str]) -> int | None:
    """Validate one suite, appending ``::error::`` lines to ``errors``."""

    def fail(message: str) -> None:
        errors.append(f"::error::{suite.label}: {message}")

    if not suite.label:
        fail("empty suite label")
        return None
    if not suite.minimum > 0:
        fail(f"declared minimum {suite.minimum} is not positive")
        return None
    # The artifact is checked and then read, so the read itself can still fail:
    # a permission change, a path replaced by a directory, or a file that is
    # unlinked in between. ``_read_report`` guards its own I/O the same way, and
    # an unreadable artifact must fail this suite rather than escape ``check()``
    # as an unhandled traceback that hides every later suite.
    try:
        rc_is_file = suite.rc.is_file()
    except OSError as exc:
        # e.g. PermissionError while traversing the parent directory (3.12+).
        fail(f"cannot inspect pytest exit code at {suite.rc} ({type(exc).__name__})")
        rc_is_file = False
    if not rc_is_file:
        fail(f"no recorded pytest exit code at {suite.rc}")
        exit_code = None
    else:
        try:
            raw = suite.rc.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            fail(f"cannot read pytest exit code at {suite.rc} ({type(exc).__name__})")
            exit_code = None
        else:
            try:
                exit_code = int(raw)
            except ValueError:
                fail(f"unreadable pytest exit code {raw!r} in {suite.rc}")
                exit_code = None
    # Each branch above reported the specific reason, so there is no generic
    # follow-up line to duplicate it here. The exit status is acceptance
    # evidence, not a value this gate may skip: a suite whose recorded status is
    # missing, unreadable or non-zero has already failed, so it must not go on
    # to return a passing count either. ``main()`` prints the success-style
    # line only for a non-``None`` count, so this is what keeps a failed suite
    # from reporting "N passed" beside its error.
    if exit_code is None:
        return None
    if exit_code == 5:
        # pytest collected nothing. It writes no ``--junitxml`` report in that
        # case, so a report left by an earlier run says nothing about this one:
        # reading it would report another run's tests as this run's result.
        # The suite fails here, before any report is opened, and the message
        # names the real cause instead of a bare ``pytest exited 5``.
        fail("pytest collected no tests (exit 5); nothing was verified")
        return None
    if exit_code != 0:
        fail(f"pytest exited {exit_code}")
        return None
    try:
        report_is_file = suite.report.is_file()
    except OSError as exc:
        fail(f"cannot inspect JUnit XML report at {suite.report} ({type(exc).__name__})")
        return None
    if not report_is_file:
        fail(f"no JUnit XML report at {suite.report}")
        return None
    try:
        tests, failures, errors_count, skipped = _read_report(suite.report)
    except GateError as exc:
        fail(str(exc))
        return None

    # A report that recorded failures or skips has already failed this suite,
    # so it must not go on to return a count: ``main()`` prints the
    # success-style line for any non-``None`` count, and a report with enough
    # passing cases would otherwise print "N passed" beside its own error.
    # Each branch returns for the same reason the exit-status branches above
    # do.
    if failures or errors_count:
        fail(f"{failures + errors_count} failed/errored test(s) in the JUnit report")
        return None
    if skipped:
        fail(f"{skipped} skipped test(s) in the JUnit report")
        return None
    passed = tests - failures - errors_count - skipped
    if passed <= 0:
        fail("the JUnit report contains no passed tests")
        return None
    if passed < suite.minimum:
        fail(f"only {passed} test(s) passed, expected at least {suite.minimum}")
        return None
    return passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pytest_gate", description="Fail-closed gate over pytest JUnit reports."
    )
    parser.add_argument(
        "--suite",
        action="append",
        required=True,
        metavar="LABEL|XML|RC",
        help=(
            "one suite to validate (floor from the floors file); repeat the flag "
            "for each suite. 'LABEL|MIN_PASSED|XML|RC' is also accepted for an "
            "ad-hoc check with an explicit minimum"
        ),
    )
    args = parser.parse_args(argv)

    try:
        floors = load_floors(_FLOORS_PATH)
    except GateError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2
    try:
        suites = [Suite(spec, floors) for spec in args.suite]
    except ValueError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2

    errors: list[str] = []
    for suite in suites:
        count = check(suite, errors)
        if count is not None:
            print(f"{suite.label}: {count} passed (minimum {suite.minimum})")
    if errors:
        for message in errors:
            print(message)
        return 1
    print("all suites passed the gate")
    return 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
