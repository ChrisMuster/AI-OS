"""Formatting for the check-for-updates report (text and the --json shape).

Totals, upgrade commands and failed sources come from the change table in
changes.py alone. The closing line never reads "Everything is up to date." over
a check that did not run, or over a problem a check found.
"""
import changes

SECTION_ORDER = ["Config", "Python packages", "Declarations", "Python", "Node and Volta",
                 "CLI tools", "Docker", "MCP configs"]


def count_updates(results):
    """Number of rows that represent an available update."""
    return sum(1 for r in results if changes.is_update(r))


def count_problems(results):
    """Number of rows that represent a problem (missing, mismatch, broken, invalid)."""
    return sum(1 for r in results if changes.is_problem(r))


def failed_sources(results, source_status):
    """Labels of the version-check sources that did not run cleanly.

    A source whose status is not "ok", plus the section of any row of the failed
    kind whose source status did not already say so, plus every row whose change
    is not in the change table: an unlisted value fails closed, so a misspelt or
    new value can never pass for a clean run.
    """
    failed = [f"{label}: {status}" for label, status in source_status.items() if status != "ok"]
    named = {entry.split(":", 1)[0] for entry in failed}
    for row in results:
        if changes.kind(row.get("change")) is None:
            failed.append(f"{row.get('category')}: unlisted change value "
                          f"{row.get('change')!r} on {row.get('name')}")
    for row in results:
        if changes.is_failed(row) and row["category"] not in named:
            named.add(row["category"])
            failed.append(f"{row['category']}: lookup failed")
    return failed


def closing_line(results, failed):
    updates, problems = count_updates(results), count_problems(results)
    parts = [f"{updates} update(s) available"]
    if problems:
        parts.append(f"{problems} problem(s) found")
    if failed:
        parts.append(f"{len(failed)} check(s) did not run - results are incomplete")
    if not failed and not problems:
        return f"{updates} update(s) available." if updates else "Everything is up to date."
    return "; ".join(parts) + "."


def _upgrade_command(result):
    if result.get("upgrade"):
        return result["upgrade"]
    if result.get("note"):
        return "(no command: see the note)"
    return "(no command: see the vendor's instructions)"


def _ordered_categories(results):
    present = []
    for r in results:
        if r["category"] not in present:
            present.append(r["category"])
    return ([c for c in SECTION_ORDER if c in present]
            + [c for c in present if c not in SECTION_ORDER])


def build_report(results, source_status, timestamp, suggest_commands=False, verbose=False):
    """Return the human-readable text report."""
    lines = ["Book Dragon - Update Check", f"Run at: {timestamp}", ""]
    for category in _ordered_categories(results):
        rows = [r for r in results if r["category"] == category]
        shown = rows
        if category == "Python packages" and not verbose:
            shown = [r for r in rows if r["change"] != "up to date"]
        lines.append(category.upper())
        for r in shown:
            installed = r["installed"] if r["installed"] is not None else "-"
            latest = r["latest"] if r["latest"] is not None else "-"
            note = f"  {r['note']}" if r.get("note") else ""
            lines.append(
                f"  {r['name']:<30} {str(installed):<20} {str(latest):<20} {r['change']}{note}")
            if suggest_commands and changes.is_update(r):
                lines.append(f"      -> {_upgrade_command(r)}")
        hidden = len(rows) - len(shown)
        if hidden:
            lines.append(f"  ({hidden} up to date; --verbose to list them)")
        lines.append("")

    status = " | ".join(f"{k}: {v}" for k, v in source_status.items()) or "none"
    lines.append(f"SOURCE STATUS  {status}")
    lines.append("")
    failed = failed_sources(results, source_status)
    if failed:
        lines.append("CHECKS THAT DID NOT RUN")
        lines.extend(f"  {entry}" for entry in failed)
        lines.append("")
    lines.append(closing_line(results, failed))
    return "\n".join(lines)


def build_landscape_report(findings, status):
    """Return the advisory AI-tool-landscape section as text.

    *status* is "ok", "disabled", or a short error string from check_landscape.
    Flagged products list their matched signals and the sources behind them;
    products whose own research failed are listed separately so a partial run is
    never silently dropped. Landscape never affects completeness.
    """
    lines = ["AI TOOL LANDSCAPE  (advisory - verify before acting)"]
    if status == "disabled":
        lines.append("  Landscape watch is disabled in config.")
        return "\n".join(lines)
    if status != "ok":
        lines.append(f"  Could not run landscape watch: {status}")
        return "\n".join(lines)

    flagged = [f for f in findings if f.get("signals")]
    if not flagged:
        total_read = sum(f.get("sources_read", 0) for f in findings)
        if total_read == 0:
            lines.append("  No sources could be read - web research returned nothing "
                         "(check connectivity and API keys). Result is not conclusive.")
        else:
            lines.append("  No status-change signals found for any watched product.")
    for finding in flagged:
        lines.append(f"  {finding['name']}: possible change - {', '.join(finding['signals'])}")
        for hit in finding.get("hits", []):
            tier = f"T{hit['tier']}" if hit.get("tier") else "T?"
            lines.append(f"      [{tier}] {hit.get('title', '')}")
            if hit.get("url"):
                lines.append(f"           {hit['url']}")

    errors = [f for f in findings if f.get("status") not in ("ok", None)]
    if errors:
        lines.append("")
        for finding in errors:
            lines.append(f"  ! {finding['name']}: {finding['status']}")
    return "\n".join(lines)
