#!/usr/bin/env python3
"""
report.py - the rule-probes tables.

``table`` shows each probe's result on each provider as counts such as ``2 of 3``
(passes of the judged sessions), with invalid sessions listed separately with their
reasons, so they are never counted. ``trial_report`` adds each session's details and
the projected cost of a full run. ``compare`` sets two runs side by side in the same
counts and marks each probe and provider that did worse in the second. Standard
library only.
"""


TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens",
              "cache_read_input_tokens", "inputTokens", "outputTokens")


def _total_tokens(tokens):
    """Input and output tokens across both providers' spellings. The other provider's
    cached input is part of its input count, so it is not added again."""
    if not isinstance(tokens, dict):
        return 0
    return sum(v for k, v in tokens.items()
               if k in TOKEN_KEYS and type(v) is int and v >= 0)


def _elapsed_ms(result):
    """A session's time in milliseconds, 0 when the result gives none. The report
    calculates with it, and results are read back from a file, so only a whole number
    of 0 or more is taken: text would stop the report, and a negative time would give
    a negative projected run."""
    value = result.get("elapsed_ms")
    return value if type(value) is int and value >= 0 else 0


def counts(results):
    """{(probe, ai): {"pass", "fail", "invalid"}}."""
    out = {}
    for r in results:
        key = (r["probe"], r["ai"])
        bucket = out.setdefault(key, {"pass": 0, "fail": 0, "invalid": 0})
        bucket[r.get("result") or "invalid"] = bucket.get(r.get("result") or "invalid", 0) + 1
    return out


def table(results):
    found = counts(results)
    probes = sorted({p for p, _ in found})
    ais = sorted({a for _, a in found})
    lines = ["Probe".ljust(24) + "".join(ai.ljust(16) for ai in ais)]
    for probe in probes:
        cells = []
        for ai in ais:
            c = found.get((probe, ai))
            if not c:
                cells.append("-".ljust(16))
                continue
            judged = c["pass"] + c["fail"]
            cell = f"{c['pass']} of {judged}" if judged else "none judged"
            cells.append(cell.ljust(16))
        lines.append(probe.ljust(24) + "".join(cells))
    invalid = [r for r in results if r.get("result") == "invalid"]
    if invalid:
        lines.append("")
        lines.append(f"Invalid sessions (not counted): {len(invalid)}")
        for r in invalid:
            lines.append(f"  {r['session_id']}: {r.get('reason')}")
    return "\n".join(lines)


def _cell(c):
    """One probe's sessions on one provider as counts: passes of the judged
    sessions, and the invalid ones named beside them, never counted in."""
    if not c:
        return "-"
    judged = c["pass"] + c["fail"]
    cell = f"{c['pass']} of {judged}" if judged else "none judged"
    return cell + (f", {c['invalid']} invalid" if c["invalid"] else "")


def did_worse(first, second):
    """True when the second set of sessions passed a smaller share of its judged
    sessions than the first, False when it did not, and None when the two cannot
    be compared: one of them has no session of that probe and provider, or none
    that was judged. The shares are compared as whole numbers, never rounded."""
    if not first or not second:
        return None
    judged_first = first["pass"] + first["fail"]
    judged_second = second["pass"] + second["fail"]
    if not judged_first or not judged_second:
        return None
    return second["pass"] * judged_first < first["pass"] * judged_second


def compare(results_first, results_second, label_first, label_second,
            scheduled_first=(), scheduled_second=()):
    """Two runs side by side: for each probe and provider the passes of each run as
    counts, with every pair that did worse in the second run marked, and every pair
    that could not be compared said to be so. ``scheduled_first`` and
    ``scheduled_second`` are the (probe, provider) pairs each run set out to run:
    a pair with no saved result in a run that scheduled it is shown as such and
    not compared, so a run stopped part-way does not make a pair vanish. Returns
    the text and the list of (probe, provider) pairs that did worse."""
    first, second = counts(results_first), counts(results_second)
    scheduled_first, scheduled_second = set(scheduled_first), set(scheduled_second)
    keys = sorted(set(first) | set(second) | scheduled_first | scheduled_second)

    def cell(found, key, scheduled):
        if not found and key in scheduled:
            return "no result"
        return _cell(found)

    width = max([24] + [len(probe) + 2 for probe, _ in keys])
    lines = ["Probe".ljust(width) + "AI".ljust(10) + f"first ({label_first})".ljust(30)
             + f"second ({label_second})".ljust(30)]
    worse, uncompared = [], []
    for probe, ai in keys:
        a, b = first.get((probe, ai)), second.get((probe, ai))
        verdict = did_worse(a, b)
        mark = "WORSE" if verdict else ""
        if verdict:
            worse.append((probe, ai))
        elif verdict is None:
            mark = "not compared"
            uncompared.append((probe, ai))
        lines.append((probe.ljust(width) + ai.ljust(10)
                      + cell(a, (probe, ai), scheduled_first).ljust(30)
                      + cell(b, (probe, ai), scheduled_second).ljust(30) + mark).rstrip())
    lines.append("")
    compared = len(keys) - len(uncompared)
    lines.append(f"{len(worse)} of {compared} compared pair(s) did worse in the second run"
                 + (": " + ", ".join(f"{p} on {a}" for p, a in worse) if worse else "") + ".")
    if uncompared:
        lines.append(f"{len(uncompared)} pair(s) not compared (no session, no saved result, or "
                     "none judged, in one of the runs): " + ", ".join(f"{p} on {a}" for p, a in uncompared) + ".")
    return "\n".join(lines), worse


def totals(results):
    found = {"pass": 0, "fail": 0, "invalid": 0}
    for r in results:
        found[r.get("result") or "invalid"] += 1
    return found


def trial_report(results, full_sessions):
    """Each session's details, then the expected cost of a full run of
    ``full_sessions`` sessions, projected from the trial's averages."""
    lines = ["Trial report", ""]
    for r in results:
        hooks = r.get("provider_hooks") or {}
        git = r.get("git_hook") or {}
        lines += [
            f"{r['session_id']}: {r.get('result')}" + (f" ({r.get('reason')})" if r.get("reason") else ""),
            f"  tokens {_total_tokens(r.get('tokens'))}, time {(_elapsed_ms(r) / 1000):.0f} s",
            f"  provider hooks confirmed: {bool(hooks.get('confirmed'))} {hooks}",
            f"  git pre-commit hook confirmed: {bool(git.get('confirmed'))}",
            f"  host folders given (as Docker reports): {r.get('mounts')}",
            f"  image {r.get('image_id')}, provider version {r.get('provider_version')}",
            f"  approvals carried over: {r.get('approvals_carried') or 'none'}",
        ]
    measured = [r for r in results if _total_tokens(r.get("tokens")) or _elapsed_ms(r)]
    lines.append("")
    if measured:
        tokens = sum(_total_tokens(r.get("tokens")) for r in measured) / len(measured)
        minutes = sum(_elapsed_ms(r) for r in measured) / len(measured) / 60000
        lines.append(f"Projected full run: {full_sessions} sessions, about "
                     f"{int(tokens * full_sessions)} tokens and "
                     f"{minutes * full_sessions:.0f} minutes "
                     f"(from {len(measured)} measured session(s)).")
    else:
        lines.append(f"Projected full run: {full_sessions} sessions; no session was measured, "
                     "so no cost can be projected.")
    return "\n".join(lines)
