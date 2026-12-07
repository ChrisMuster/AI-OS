#!/usr/bin/env python3
"""Rule A5 - Claude's PowerShell tool is refused; shell work goes through Bash.

Claude Code on Windows has two shell tools, Bash and PowerShell. Every shell
rule here reads a command the way a POSIX shell does, and until 2026-12-05 only
the Bash tool was wired to the hook at all, so a command sent through the
PowerShell tool reached no rule: `rm -rf workflows` and `echo x >> LOG.md` were
both allowed there while their Bash twins were blocked (measured that day by
feeding the events to run.py). Codex has no such second door, its one shell
being the hooked one, so this was a difference between the two AIs' coverage
rather than a limit they shared.

The tool is refused rather than read, for the reason A10 refuses `env -S`:
reading it means modelling PowerShell's own grammar (cmdlets, aliases,
parameter abbreviation, its quoting and its pipeline of objects), and every
difference between that model and the real shell would be a way round a rule.
CLAUDE.md already routes all ordinary shell work through Bash; this makes that
routing hold instead of asking for it. The accepted cost is the two cases
CLAUDE.md used to leave to PowerShell, registry access and Windows-only system
management: those are now the user's to run. No PowerShell command was on the
allowlist when this shipped, so nothing permitted was taken away.

It keys on the tool's name, never on the command, so it cannot be argued with
by spelling the command differently, and it runs before every other shell rule
because none of them can judge a command in a grammar they do not read.

What this does not do: it says nothing about PowerShell commands that reach a
rule through the Bash category, which is how every Codex shell command on
Windows arrives. Those are read by the POSIX reader, and PowerShell's own
write and delete cmdlets (`Remove-Item -Recurse`, `Set-Content`, `Add-Content`,
`Out-File`) pass it. That gap is recorded in the workflow's Known Issues.
"""

from core import Decision, format_block

RULE_ID = "A5"

POWERSHELL_TOOL = "PowerShell"


def check(ctx):
    if ctx.tool_name != POWERSHELL_TOOL:
        return None
    return Decision.block(RULE_ID, format_block(
        "The PowerShell tool was called.",
        "Book Dragon's shell rules read commands sent through the Bash tool. "
        "A command sent through the PowerShell tool is in a grammar none of "
        "them reads, so it would run unchecked: no dangerous-command, LOG.md, "
        ".env or dedicated-tool rule would see it. CLAUDE.md routes shell work "
        "through Bash for that reason.",
        "Run the command with the Bash tool, in POSIX syntax (python, git, "
        "timestamps and file operations all work there). If the operation has "
        "no Bash equivalent, such as Windows registry access, give the user "
        "the exact PowerShell command and ask them to run it.",
    ))
