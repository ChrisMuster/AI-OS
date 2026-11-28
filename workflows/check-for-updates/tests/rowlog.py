"""Shared record of every result row the tests produce.

Each test passes the rows it builds through record(); test_zz_change_table.py
then checks every recorded row's change against the change table. The file name
is not test_*.py, so discovery does not run it as a test module.
"""
ROWS = []


def record(rows):
    """Add *rows* (a list or a single row) to the record and return them unchanged."""
    if isinstance(rows, dict):
        ROWS.append(rows)
    else:
        ROWS.extend(rows)
    return rows
