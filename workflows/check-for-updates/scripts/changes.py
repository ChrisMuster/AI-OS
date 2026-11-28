"""The change table: the only definition of a result row's ``change`` values.

Every checker gives each row one of these values, and the report derives its
totals, its upgrade commands and its list of failed sources from this mapping
alone. A row whose change is not a key here is a build fault, and the test suite
collects every row the checkers produce to prove none is.

Kinds:
    update   - counted in the update total; the only kind given an upgrade command.
    problem  - counted in the problems total.
    failed   - the row's source counts as failed, so the run is incomplete.
    neither  - shown, never counted.
"""

UPDATE = "update"
PROBLEM = "problem"
FAILED = "failed"
NEITHER = "neither"

CHANGE_KINDS = {
    "patch": UPDATE,
    "minor": UPDATE,
    "major": UPDATE,
    "unknown": UPDATE,
    "rebuild": UPDATE,
    "missing": PROBLEM,
    "mismatch": PROBLEM,
    "broken": PROBLEM,
    "invalid": PROBLEM,
    "lookup failed": FAILED,
    "up to date": NEITHER,
    "held": NEITHER,
    "stale": NEITHER,
    "not for this platform": NEITHER,
    "checked by hand": NEITHER,
    "not found on PATH": NEITHER,
    "not checked": NEITHER,
}


def kind(change):
    """Return the kind of *change*, or None when it is not in the table."""
    return CHANGE_KINDS.get(change)


def is_update(row):
    return kind(row.get("change")) == UPDATE


def is_problem(row):
    return kind(row.get("change")) == PROBLEM


def is_failed(row):
    return kind(row.get("change")) == FAILED
