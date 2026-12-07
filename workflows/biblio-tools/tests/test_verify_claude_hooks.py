#!/usr/bin/env python3
"""Unit tests for verify.py's Claude hook wiring check.

Until 2026-12-05 Claude's PowerShell tool was named by no hook matcher, so a
command sent through it reached no rule, and nothing reported it. The check
reads `.claude/settings.json` and fails when a tool the rule-hooks Claude
adapter judges is not named by a PreToolUse matcher that runs the rule hook, or
when no SessionStart hook runs the reminder.

It reads what is written. Claude Code has no request that reports the hooks a
session loaded, so nothing here shows that a running session has them.

Covered here:
- the judgement, with the positive control: the wiring as shipped before
  2026-12-05 must FAIL and name PowerShell;
- a missing reminder, a hook for another AI, and a catch-all matcher;
- the reverse direction: a tool the hook fires for that the adapter does not
  judge;
- a reminder whose matcher misses a SessionStart event;
- hook values of the wrong type, which must fail and never raise;
- reading the tool names out of the adapter's source, and refusing a source
  that no longer holds them;
- how the check reacts to unreadable files;
- the project's own settings and adapter, live.

Standard library only.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import verify  # noqa: E402

SCRIPT = '"$CLAUDE_PROJECT_DIR/workflows/rule-hooks/scripts/run.py"'
RUN = f"python {SCRIPT}"
TOOLS = {"Bash", "PowerShell", "Edit", "Write", "MultiEdit", "NotebookEdit"}

ADAPTER_SOURCE = (
    '_SHELL_TOOLS = {"Bash", "PowerShell"}\n'
    '_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}\n'
)


def _entry(matcher, command):
    return {"matcher": matcher,
            "hooks": [{"type": "command", "command": command, "shell": "bash"}]}


def _settings(shell="Bash|PowerShell", edit="Edit|Write|MultiEdit|NotebookEdit",
              reminder=True, ai="claude"):
    hooks = {"PreToolUse": [_entry(shell, f"{RUN} --ai {ai}"),
                            _entry(edit, f"{RUN} --ai {ai}")]}
    if reminder:
        hooks["SessionStart"] = [_entry("startup|resume|clear|compact|fork",
                                        f"{RUN} --reinject")]
    return {"hooks": hooks}


_REAL_PROGRAM_FOUND = verify._program_found


def _every_program_found(case):
    """The judgement is tested apart from what this machine has installed;
    the tests that are about a missing interpreter patch it again."""
    patch = mock.patch.object(verify, "_program_found", return_value=True)
    patch.start()
    case.addCleanup(patch.stop)


class JudgementTests(unittest.TestCase):
    def setUp(self):
        _every_program_found(self)

    def test_the_full_wiring_passes_and_says_what_it_did_not_check(self):
        result = verify.judge_claude_hooks(_settings(), TOOLS)
        self.assertEqual(result["status"], "PASS")
        self.assertIn("cannot show that a running Claude session loaded it",
                      result["detail"])

    def test_a_failure_does_not_say_a_new_session_is_needed(self):
        # Claude Code reloads hooks when the settings file changes, so the
        # fix is to restore the file and confirm with a live call.
        result = verify.judge_claude_hooks(_settings(reminder=False), TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("confirm the block with a live tool call", result["detail"])
        self.assertNotIn("at startup", result["detail"])
        self.assertNotIn("new Claude session", result["detail"])

    def test_a_comma_or_spaced_tool_list_is_read_as_claude_reads_it(self):
        # Claude Code reads `,` and `|` alike, with optional spaces around.
        for shell in ("Bash,PowerShell", "Bash, PowerShell", "Bash | PowerShell",
                      " Bash , PowerShell "):
            with self.subTest(shell=shell):
                result = verify.judge_claude_hooks(_settings(shell=shell), TOOLS)
                self.assertEqual(result["status"], "PASS", result["detail"])

    def test_a_comma_list_that_misses_a_tool_still_fails(self):
        result = verify.judge_claude_hooks(
            _settings(edit="Edit, Write, MultiEdit"), TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("NotebookEdit", result["detail"])

    def test_a_comma_or_spaced_start_event_list_is_read_as_claude_reads_it(self):
        for matcher in ("startup,resume,clear,compact,fork",
                        "startup, resume, clear, compact, fork",
                        "startup | resume | clear | compact | fork"):
            with self.subTest(matcher=matcher):
                settings = _settings()
                settings["hooks"]["SessionStart"][0]["matcher"] = matcher
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "PASS", result["detail"])
        settings = _settings()
        settings["hooks"]["SessionStart"][0]["matcher"] = "startup, resume, clear, fork"
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("SessionStart events: compact", result["detail"])

    def test_a_pattern_matcher_is_named_as_a_pattern_and_covers_nothing(self):
        # Told apart from a tool that no hook covers at all.
        for shell in ("Bash|Power.*", "^(Bash|PowerShell)$", "Bash|PowerShell.*"):
            with self.subTest(shell=shell):
                result = verify.judge_claude_hooks(_settings(shell=shell), TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("reads as a regular expression", result["detail"])
                self.assertIn(repr(shell), result["detail"])
        settings = _settings()
        settings["hooks"]["SessionStart"][0]["matcher"] = "startup|resume|c.*"
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("reads as a regular expression", result["detail"])

    def test_hooks_switched_off_in_the_file_fail(self):
        for value in (True, "true", 1, None):
            with self.subTest(value=value):
                settings = _settings()
                settings["disableAllHooks"] = value
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertTrue(result["surface"])
                self.assertIn("disableAllHooks", result["detail"])

    def test_hooks_explicitly_left_on_pass(self):
        settings = _settings()
        settings["disableAllHooks"] = False
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "PASS", result["detail"])

    def test_positive_control_the_wiring_before_the_fix_fails(self):
        # The shell matcher as shipped until 2026-12-05.
        result = verify.judge_claude_hooks(_settings(shell="Bash"), TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(result["surface"])
        self.assertIn("PowerShell", result["detail"])
        self.assertNotIn("Bash,", result["detail"])

    def test_a_dropped_edit_tool_fails_and_is_named(self):
        result = verify.judge_claude_hooks(_settings(edit="Edit|Write"), TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("MultiEdit, NotebookEdit", result["detail"])

    def test_a_missing_reminder_fails(self):
        result = verify.judge_claude_hooks(_settings(reminder=False), TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("--reinject", result["detail"])

    def test_a_hook_run_as_another_ai_covers_nothing(self):
        result = verify.judge_claude_hooks(_settings(ai="codex"), TOOLS)
        self.assertEqual(result["status"], "FAIL")
        for tool in TOOLS:
            self.assertIn(tool, result["detail"])

    def test_a_matcher_running_some_other_script_covers_nothing(self):
        settings = _settings()
        settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = (
            'python "$CLAUDE_PROJECT_DIR/workflows/session-search/scripts/archive.py" '
            "--ai claude")
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("Bash, PowerShell", result["detail"])

    def test_a_catch_all_tool_matcher_is_refused_and_covers_nothing(self):
        # R6-1: a matcher that names no tool cannot be compared with the
        # tools the adapter judges, so it is not coverage.
        for matcher in ("", "*", None):
            with self.subTest(matcher=matcher):
                settings = _settings()
                settings["hooks"]["PreToolUse"] = [_entry(matcher, f"{RUN} --ai claude")]
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("a matcher that names no tool", result["detail"])
                self.assertIn("Bash, Edit, MultiEdit, NotebookEdit, PowerShell, Write",
                              result["detail"])

    def test_a_catch_all_tool_matcher_fails_whatever_the_adapter_judges(self):
        # R6-1's probe: a catch-all, and an adapter that no longer judges
        # PowerShell. It also fails beside the shipped entries.
        without_powershell = TOOLS - {"PowerShell"}
        for others in ([], _settings()["hooks"]["PreToolUse"]):
            for matcher in ("", "*"):
                with self.subTest(matcher=matcher, beside=len(others)):
                    settings = _settings()
                    settings["hooks"]["PreToolUse"] = others + [
                        _entry(matcher, f"{RUN} --ai claude")]
                    for tools in (TOOLS, without_powershell):
                        result = verify.judge_claude_hooks(settings, tools)
                        self.assertEqual(result["status"], "FAIL")
                        self.assertIn("a matcher that names no tool", result["detail"])

    def test_no_hooks_section_fails(self):
        for settings in ({}, {"hooks": None}, {"hooks": []}, None):
            with self.subTest(settings=settings):
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("--reinject", result["detail"])

    def test_a_hooked_tool_the_adapter_does_not_judge_fails(self):
        # R1-1: the reverse direction. PowerShell dropped from the adapter's
        # set while the shipped matcher still names it: the hook fires, the
        # adapter does not know the tool, and the call is allowed.
        result = verify.judge_claude_hooks(_settings(), TOOLS - {"PowerShell"})
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(result["surface"])
        self.assertIn("PowerShell, which the Claude adapter does not judge",
                      result["detail"])

    def test_a_tool_hooked_for_some_other_script_is_not_called_unjudged(self):
        settings = _settings()
        settings["hooks"]["PreToolUse"].append(
            _entry("Read", 'python "$CLAUDE_PROJECT_DIR/other.py"'))
        self.assertEqual(verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_a_reminder_whose_matcher_misses_a_start_event_fails(self):
        # R1-2: the matcher decides when the reminder fires.
        for matcher, missing in (("not-an-event", "clear, compact, fork, resume, startup"),
                                 ("startup|resume|clear|fork", "compact"),
                                 # The reminder as shipped until 2026-12-06.
                                 ("startup|resume|clear|compact", "fork"),
                                 ("startup", "clear, compact, fork, resume")):
            with self.subTest(matcher=matcher):
                settings = _settings()
                settings["hooks"]["SessionStart"][0]["matcher"] = matcher
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn(f"SessionStart events: {missing}", result["detail"])

    def test_a_reminder_with_a_catch_all_matcher_covers_every_start_event(self):
        for matcher in ("", "*", None):
            with self.subTest(matcher=matcher):
                settings = _settings()
                settings["hooks"]["SessionStart"][0]["matcher"] = matcher
                self.assertEqual(
                    verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_start_events_may_be_split_across_reminder_entries(self):
        settings = _settings()
        settings["hooks"]["SessionStart"] = [
            _entry("startup|resume", f"{RUN} --reinject"),
            _entry("clear|compact|fork", f"{RUN} --reinject")]
        self.assertEqual(verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_a_start_event_covered_only_by_another_script_is_missing(self):
        settings = _settings()
        settings["hooks"]["SessionStart"] = [
            _entry("startup|resume|clear|fork", f"{RUN} --reinject"),
            _entry("compact", 'python "$CLAUDE_PROJECT_DIR/other.py" --reinject')]
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("SessionStart events: compact", result["detail"])

    def test_hook_values_of_the_wrong_type_fail_and_do_not_raise(self):
        # R1-3: valid JSON, wrong shape.
        for event in ("PreToolUse", "SessionStart"):
            for value in (42, "Bash", {"matcher": "Bash"}, True):
                with self.subTest(event=event, value=value):
                    settings = _settings()
                    settings["hooks"][event] = value
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertTrue(result["surface"])
                    self.assertIn(f"hooks.{event} is not a list", result["detail"])

    def test_entries_of_the_wrong_type_fail_and_do_not_raise(self):
        for event in ("PreToolUse", "SessionStart"):
            for entry in (42, "Bash", None, [], {"matcher": "Bash", "hooks": 42},
                          {"matcher": "Bash", "hooks": "run"}):
                with self.subTest(event=event, entry=entry):
                    settings = _settings()
                    settings["hooks"][event].append(entry)
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(f"hooks.{event} holds an entry that is not",
                                  result["detail"])

    def test_an_entry_with_no_hooks_list_fails_beside_full_coverage(self):
        # R2-3: a null or absent `hooks` is not an empty list. Beside the
        # shipped entries, which cover everything, it must still fail.
        for event in ("PreToolUse", "SessionStart"):
            for entry in ({"matcher": "Bash", "hooks": None}, {"matcher": "Bash"}):
                with self.subTest(event=event, entry=entry):
                    settings = _settings()
                    settings["hooks"][event].append(entry)
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(f"hooks.{event} holds an entry that is not",
                                  result["detail"])

    def test_a_matcher_that_is_not_text_fails_beside_full_coverage(self):
        # R4-2: the shipped entries cover everything, and a further entry
        # whose matcher is not text must still fail, on either event.
        for event, command in (("PreToolUse", f"{RUN} --ai claude"),
                               ("SessionStart", f"{RUN} --reinject")):
            for matcher in (42, 0, True, False, ["Bash"], {"tool": "Bash"}, 1.5):
                with self.subTest(event=event, matcher=matcher):
                    settings = _settings()
                    settings["hooks"][event].append(_entry(matcher, command))
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(
                        f"hooks.{event} holds an entry whose matcher is not text",
                        result["detail"])

    def test_an_entry_whose_matcher_is_not_text_covers_nothing(self):
        settings = _settings()
        for entry in settings["hooks"]["PreToolUse"]:
            entry["matcher"] = 42
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("Bash, Edit, MultiEdit, NotebookEdit, PowerShell, Write",
                      result["detail"])
        # The reminder's own matcher as a number: the entry is refused, so
        # no reminder is counted (this case sat in the R1-2 test until R4-2).
        settings = _settings()
        settings["hooks"]["SessionStart"][0]["matcher"] = 42
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("matcher is not text", result["detail"])
        self.assertIn("no SessionStart hook runs the rule reminder", result["detail"])

    def test_an_absent_or_null_matcher_is_read_as_a_catch_all(self):
        # Not a matcher of the wrong type (R4-2): it is the catch-all, which
        # R6-1 refuses on PreToolUse and SessionStart still accepts.
        for change in ("absent", "null"):
            with self.subTest(change=change):
                settings = _settings()
                entry = _entry(None, f"{RUN} --ai claude")
                reminder = _entry(None, f"{RUN} --reinject")
                if change == "absent":
                    del entry["matcher"]
                    del reminder["matcher"]
                settings["hooks"]["SessionStart"] = [reminder]
                self.assertEqual(
                    verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")
                settings["hooks"]["PreToolUse"] = [entry]
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("a matcher that names no tool", result["detail"])
                self.assertNotIn("matcher is not text", result["detail"])

    def test_a_script_path_that_is_not_the_projects_own_is_not_counted(self):
        # R4-1: only "$CLAUDE_PROJECT_DIR/<script>" is the script. A path
        # that merely ends in the script's name is a hook that cannot run.
        tail = "workflows/rule-hooks/scripts/run.py"
        for path, reason in (
                (f'"/not-the-project/{tail}"', "the script path is not exactly"),
                (f'"{tail}"', "the script path is not exactly"),
                (f'"./{tail}"', "the script path is not exactly"),
                (f'"$CLAUDE_PROJECT_DIR/../other/{tail}"',
                 "the script path is not exactly"),
                (f'"$CLAUDE_PROJECT_DIR//{tail}"', "the script path is not exactly"),
                (f'"${{CLAUDE_PROJECT_DIR}}/{tail}"', "the script path is not exactly"),
                (f'"$OTHER_DIR/{tail}"', "the script path is not exactly"),
                (f'"x$CLAUDE_PROJECT_DIR/{tail}"', "the script path is not exactly"),
                (f"'$CLAUDE_PROJECT_DIR/{tail}'", "single quotes"),
                (f'"\\$CLAUDE_PROJECT_DIR/{tail}"', "it uses a backslash")):
            for event, options in (("PreToolUse", "--ai claude"),
                                   ("SessionStart", "--reinject")):
                with self.subTest(path=path, event=event):
                    settings = _settings()
                    for entry in settings["hooks"][event]:
                        entry["hooks"][0]["command"] = f"python {path} {options}"
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(reason, result["detail"])
                    self.assertIn(
                        "Bash, Edit" if event == "PreToolUse"
                        else "no SessionStart hook runs the rule reminder",
                        result["detail"])

    def test_a_hook_with_any_other_setting_is_not_counted(self):
        # R5-1: `if` skips calls, `async` cannot block, another shell or
        # `args` changes how the command runs. Only the shipped settings count.
        for change, reason in (
                ({"if": "Bash(git *)"}, "it carries if"),
                ({"async": True}, "it carries async"),
                ({"async": False}, "it carries async"),
                ({"args": ["--precommit"]}, "it carries args"),
                ({"once": True}, "it carries once"),
                ({"some_later_setting": 1}, "it carries some_later_setting"),
                ({"shell": "powershell"}, "its shell is not set to bash"),
                ({"shell": "Bash"}, "its shell is not set to bash"),
                ({"shell": None}, "its shell is not set to bash"),
                ({"timeout": 0}, "its timeout is not a number of at least 5"),
                ({"timeout": 4.9}, "its timeout is not a number of at least 5"),
                ({"timeout": True}, "its timeout is not a number of at least 5"),
                ({"timeout": "5"}, "its timeout is not a number of at least 5"),
                ({"timeout": None}, "its timeout is not a number of at least 5"),
                ({"timeout": float("nan")}, "its timeout is not a number of at least 5")):
            for event in ("PreToolUse", "SessionStart"):
                with self.subTest(change=change, event=event):
                    settings = _settings()
                    for entry in settings["hooks"][event]:
                        entry["hooks"][0].update(change)
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(reason, result["detail"])
                    self.assertIn(
                        "Bash, Edit" if event == "PreToolUse"
                        else "no SessionStart hook runs the rule reminder",
                        result["detail"])

    def test_a_hook_with_no_shell_setting_is_not_counted(self):
        for event in ("PreToolUse", "SessionStart"):
            with self.subTest(event=event):
                settings = _settings()
                for entry in settings["hooks"][event]:
                    del entry["hooks"][0]["shell"]
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("its shell is not set to bash", result["detail"])

    def test_an_entry_with_any_other_setting_is_not_counted(self):
        for event in ("PreToolUse", "SessionStart"):
            with self.subTest(event=event):
                settings = _settings()
                for entry in settings["hooks"][event]:
                    entry["if"] = "Bash(git *)"
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("its entry carries if", result["detail"])

    def test_an_altered_hook_fails_beside_full_coverage(self):
        settings = _settings()
        extra = _entry("Bash", f"{RUN} --ai claude")
        extra["hooks"][0]["async"] = True
        settings["hooks"]["PreToolUse"].append(extra)
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("it carries async", result["detail"])

    def test_the_shipped_timeout_and_a_longer_one_are_accepted(self):
        for timeout in (5, 5.0, 60):
            with self.subTest(timeout=timeout):
                settings = _settings()
                for event in ("PreToolUse", "SessionStart"):
                    for entry in settings["hooks"][event]:
                        entry["hooks"][0]["timeout"] = timeout
                self.assertEqual(
                    verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_another_scripts_hook_may_carry_any_setting(self):
        settings = _settings()
        other = _entry("Bash", 'python "$CLAUDE_PROJECT_DIR/other.py"')
        other["hooks"][0].update({"async": True, "shell": "powershell"})
        settings["hooks"]["PreToolUse"].append(other)
        self.assertEqual(verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_a_hook_of_the_wrong_type_fails_and_does_not_raise(self):
        for event in ("PreToolUse", "SessionStart"):
            for hook in (42, None, "run", [], {"type": "command"},
                         {"type": "command", "command": 7}):
                with self.subTest(event=event, hook=hook):
                    settings = _settings()
                    settings["hooks"][event][0]["hooks"].append(hook)
                    result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(f"hooks.{event} holds a hook that is not",
                                  result["detail"])

    def test_a_hook_of_another_type_is_left_alone(self):
        settings = _settings()
        for event in ("PreToolUse", "SessionStart"):
            settings["hooks"][event][0]["hooks"].append({"type": "prompt", "prompt": "x"})
        self.assertEqual(verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_a_mistyped_flag_is_not_the_flag_it_starts_with(self):
        # R2-1: the probe. Words are compared whole.
        settings = _settings(ai="claude-bad")
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("Bash", result["detail"])
        settings = _settings()
        settings["hooks"]["SessionStart"][0]["hooks"][0]["command"] = (
            f"{RUN} --reinject-bad")
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("unrecognised word '--reinject-bad'", result["detail"])
        self.assertIn("no SessionStart hook runs the rule reminder", result["detail"])

    def test_a_command_that_does_not_plainly_run_the_script_is_not_counted(self):
        for command, reason in (
                (f"{RUN} --ai claude --verbose", "unrecognised word '--verbose'"),
                (f"{RUN} --ai claude || true", "unrecognised word '||'"),
                (f"{RUN} --ai claude --ai codex", "unrecognised word '--ai'"),
                (f"{RUN} --ai", "unrecognised word '--ai'"),
                (f"{RUN} --precommit --ai claude", "unrecognised word '--precommit'"),
                (f"echo {RUN} --ai claude", "not run directly by a Python"),
                ('"$CLAUDE_PROJECT_DIR/workflows/rule-hooks/scripts/run.py" --ai claude',
                 "not run directly by a Python"),
                (f"python -V {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"python -c pass {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"python -m pdb {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"python -u {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"python3 -3 {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"py -3 -V {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"py -0 {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"pythonw {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"pytest {SCRIPT} --ai claude", "not run directly by a Python"),
                (f"/definitely-absent/python {SCRIPT} --ai claude",
                 "not run directly by a Python interpreter named plainly"),
                (f'"$CLAUDE_PROJECT_DIR/.venv/Scripts/python.exe" {SCRIPT} --ai claude',
                 "not run directly by a Python interpreter named plainly"),
                (f"./python {SCRIPT} --ai claude", "named plainly"),
                (f"python.exe {SCRIPT} --ai claude", "named plainly"),
                (f"Python {SCRIPT} --ai claude", "named plainly"),
                (f"/usr/bin/py -3 {SCRIPT} --ai claude", "named plainly"),
                (f'{RUN}x --ai claude', "not a word of its own"),
                (f'{RUN} --ai "claude', "quoting cannot be read")):
            with self.subTest(command=command):
                settings = _settings()
                settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = command
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn(reason, result["detail"])
                self.assertIn("Bash, PowerShell", result["detail"])

    def test_the_accepted_spellings_of_a_hook_command(self):
        for command in (f"{RUN} --ai claude", f"{RUN} --ai=claude",
                        f"python3 {SCRIPT} --ai claude",
                        f"py {SCRIPT} --ai claude",
                        f"py -3 {SCRIPT} --ai claude"):
            with self.subTest(command=command):
                settings = _settings()
                for entry in settings["hooks"]["PreToolUse"]:
                    entry["hooks"][0]["command"] = command
                self.assertEqual(
                    verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")
        for command in (f"{RUN} --reinject", f"{RUN} --reinject --ai claude",
                        f"{RUN} --ai claude --reinject"):
            with self.subTest(command=command):
                settings = _settings()
                settings["hooks"]["SessionStart"][0]["hooks"][0]["command"] = command
                self.assertEqual(
                    verify.judge_claude_hooks(settings, TOOLS)["status"], "PASS")

    def test_an_interpreter_not_found_on_this_machine_is_not_counted(self):
        # R6-2: a plain name is only a working hook if the program is there.
        for program in ("python", "python3", "py"):
            for event, options in (("PreToolUse", "--ai claude"),
                                   ("SessionStart", "--reinject")):
                with self.subTest(program=program, event=event):
                    settings = _settings()
                    for entry in settings["hooks"][event]:
                        entry["hooks"][0]["command"] = f"{program} {SCRIPT} {options}"
                    with mock.patch.object(
                            verify, "_program_found",
                            side_effect=lambda name, absent=program: name != absent):
                        result = verify.judge_claude_hooks(settings, TOOLS)
                    self.assertEqual(result["status"], "FAIL")
                    self.assertIn(f"its interpreter, {program}, is not found",
                                  result["detail"])
                    self.assertIn(
                        "Bash, Edit" if event == "PreToolUse"
                        else "no SessionStart hook runs the rule reminder",
                        result["detail"])

    def test_the_interpreter_is_looked_up_on_this_machines_path(self):
        with mock.patch.object(verify.shutil, "which", return_value=None) as which:
            self.assertFalse(_REAL_PROGRAM_FOUND("python"))
            which.assert_called_once_with("python")
        with mock.patch.object(verify.shutil, "which", return_value="C:/x/python.exe"):
            self.assertTrue(_REAL_PROGRAM_FOUND("python"))

    def test_a_reminder_for_another_ai_or_a_judging_run_is_not_the_reminder(self):
        for command in (f"{RUN} --reinject --ai codex", f"{RUN} --ai claude"):
            with self.subTest(command=command):
                settings = _settings()
                settings["hooks"]["SessionStart"][0]["hooks"][0]["command"] = command
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("no SessionStart hook runs the rule reminder",
                              result["detail"])

    def test_a_reminder_run_under_pretooluse_judges_nothing(self):
        settings = _settings()
        settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = (
            f"{RUN} --reinject --ai claude")
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("Bash, PowerShell", result["detail"])

    def test_a_backslashed_script_path_is_refused(self):
        # R10-1: the hooks run in bash, where a backslash is not a separator.
        # This test accepted the form until then.
        settings = _settings()
        for entry in settings["hooks"]["PreToolUse"]:
            entry["hooks"][0]["command"] = entry["hooks"][0]["command"].replace("/", "\\")
        settings["hooks"]["SessionStart"][0]["hooks"][0]["command"] = (
            settings["hooks"]["SessionStart"][0]["hooks"][0]["command"].replace("/", "\\"))
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("it uses a backslash", result["detail"])
        for tool in TOOLS:
            self.assertIn(tool, result["detail"])

    def test_one_backslash_anywhere_in_the_command_is_refused(self):
        for command in (f'python "$CLAUDE_PROJECT_DIR/workflows\\rule-hooks/scripts/run.py" --ai claude',
                        f'python "$CLAUDE_PROJECT_DIR/workflows/rule-hooks/scripts/run.py" --ai\\ claude',
                        f'python \\"$CLAUDE_PROJECT_DIR/workflows/rule-hooks/scripts/run.py\\" --ai claude'):
            with self.subTest(command=command):
                self.assertEqual(verify._rule_hook_options(command),
                                 "it uses a backslash, which the shell does not "
                                 "read as a path separator")

    def test_an_unquoted_script_path_is_refused(self):
        # R10-1: unquoted, the shell splits the path where the project
        # directory holds a space, and the hook does not run.
        unquoted = "python $CLAUDE_PROJECT_DIR/workflows/rule-hooks/scripts/run.py"
        for event, command in (("PreToolUse", f"{unquoted} --ai claude"),
                               ("SessionStart", f"{unquoted} --reinject")):
            with self.subTest(event=event):
                settings = _settings()
                for entry in settings["hooks"][event]:
                    entry["hooks"][0]["command"] = command
                result = verify.judge_claude_hooks(settings, TOOLS)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("not written in double quotes", result["detail"])

    def test_quotes_that_do_not_enclose_the_whole_path_are_refused(self):
        for command in ('python "$CLAUDE_PROJECT_DIR"/workflows/rule-hooks/scripts/run.py --ai claude',
                        'python $CLAUDE_PROJECT_DIR/"workflows/rule-hooks/scripts/run.py" --ai claude'):
            with self.subTest(command=command):
                found = verify._rule_hook_options(command)
                self.assertIsInstance(found, str)
                self.assertIn("not written in double quotes", found)

    def test_a_quote_inside_the_script_path_covers_nothing(self):
        # The path is then not spelled out in the command at all, so the hook
        # is read as running some other script and covers no tool.
        command = ('python "$CLAUDE_PROJECT_DIR/workflows"/rule-hooks/scripts/run.py '
                   "--ai claude")
        self.assertIsNone(verify._rule_hook_options(command))
        settings = _settings()
        for entry in settings["hooks"]["PreToolUse"]:
            entry["hooks"][0]["command"] = command
        result = verify.judge_claude_hooks(settings, TOOLS)
        self.assertEqual(result["status"], "FAIL")
        for tool in TOOLS:
            self.assertIn(tool, result["detail"])


class AdapterToolTests(unittest.TestCase):
    def test_reads_both_sets(self):
        self.assertEqual(verify._claude_adapter_tools(ADAPTER_SOURCE), TOOLS)

    def test_a_missing_set_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            verify._claude_adapter_tools('_SHELL_TOOLS = {"Bash"}\n')
        self.assertIn("_WRITE_TOOLS", str(caught.exception))

    def test_a_set_that_is_not_plain_tool_names_is_refused(self):
        for source in ('_SHELL_TOOLS = make()\n_WRITE_TOOLS = {"Edit"}\n',
                       '_SHELL_TOOLS = ["Bash"]\n_WRITE_TOOLS = {"Edit"}\n',
                       '_SHELL_TOOLS = {1}\n_WRITE_TOOLS = {"Edit"}\n'):
            with self.subTest(source=source):
                with self.assertRaises(ValueError):
                    verify._claude_adapter_tools(source)


    def test_a_set_changed_after_its_literal_is_refused(self):
        # R2-2: the literal is the whole set only while nothing else touches it.
        for extra in ('_SHELL_TOOLS.add("NewShell")\n',
                      '_SHELL_TOOLS.update({"NewShell"})\n',
                      '_WRITE_TOOLS |= {"NewEdit"}\n',
                      '_SHELL_TOOLS = _SHELL_TOOLS | {"NewShell"}\n',
                      '_SHELL_TOOLS = {"Bash"}\n',
                      'del _WRITE_TOOLS\n',
                      'def grow():\n    global _SHELL_TOOLS\n',
                      'def grow():\n    _SHELL_TOOLS.add("NewShell")\n',
                      'for _SHELL_TOOLS in ():\n    pass\n',
                      'from other import _WRITE_TOOLS\n',
                      'import other as _SHELL_TOOLS\n',
                      'add = _SHELL_TOOLS.add\n'):
            with self.subTest(extra=extra):
                with self.assertRaises(ValueError):
                    verify._claude_adapter_tools(ADAPTER_SOURCE + extra)

    def test_reading_the_sets_by_membership_is_allowed(self):
        source = ADAPTER_SOURCE + (
            "def parse_event(tool):\n"
            "    if tool in _SHELL_TOOLS:\n"
            "        return 'shell'\n"
            "    return 'write' if tool in _WRITE_TOOLS else None\n")
        self.assertEqual(verify._claude_adapter_tools(source), TOOLS)


class CheckTests(unittest.TestCase):
    def _project(self, settings_text=None, adapter_text=ADAPTER_SOURCE):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        if adapter_text is not None:
            adapter = root / verify.CLAUDE_ADAPTER
            adapter.parent.mkdir(parents=True)
            adapter.write_text(adapter_text, encoding="utf-8", newline="\n")
        if settings_text is not None:
            settings = root / verify.CLAUDE_SETTINGS
            settings.parent.mkdir(parents=True)
            settings.write_text(settings_text, encoding="utf-8", newline="\n")
        return root

    def setUp(self):
        _every_program_found(self)

    def _check(self, root):
        with mock.patch.object(verify, "PROJECT_ROOT", root):
            return verify.check_claude_hooks()

    def test_sound_files_pass(self):
        result = self._check(self._project(json.dumps(_settings())))
        self.assertEqual(result["status"], "PASS", result["detail"])

    def test_the_old_wiring_fails_through_the_whole_check(self):
        result = self._check(self._project(json.dumps(_settings(shell="Bash"))))
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("PowerShell", result["detail"])

    def test_hooks_switched_off_fail_through_the_whole_check(self):
        settings = _settings()
        settings["disableAllHooks"] = True
        result = self._check(self._project(json.dumps(settings)))
        self.assertEqual((result["status"], result.get("surface")), ("FAIL", True))
        self.assertIn("disableAllHooks", result["detail"])

    def test_missing_settings_is_a_surfaced_warn(self):
        result = self._check(self._project(None))
        self.assertEqual((result["status"], result.get("surface")), ("WARN", True))
        self.assertIn(verify.CLAUDE_SETTINGS, result["detail"])

    def test_unparseable_settings_is_a_surfaced_warn(self):
        result = self._check(self._project("{not json"))
        self.assertEqual((result["status"], result.get("surface")), ("WARN", True))

    def test_valid_json_of_the_wrong_shape_fails_through_the_whole_check(self):
        for text in ('{"hooks": {"PreToolUse": 42}}', '{"hooks": 42}', "42", "[]"):
            with self.subTest(text=text):
                result = self._check(self._project(text))
                self.assertEqual((result["status"], result.get("surface")),
                                 ("FAIL", True))

    def test_an_adapter_that_dropped_a_hooked_tool_fails_through_the_whole_check(self):
        adapter = ('_SHELL_TOOLS = {"Bash"}\n'
                   '_WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}\n')
        result = self._check(self._project(json.dumps(_settings()), adapter))
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("PowerShell, which the Claude adapter does not judge",
                      result["detail"])

    def test_a_missing_or_rewritten_adapter_is_a_surfaced_warn(self):
        for adapter_text in (None, "def parse_event(): pass\n", "def broken(:\n",
                             ADAPTER_SOURCE + '_SHELL_TOOLS.add("NewShell")\n'):
            with self.subTest(adapter_text=adapter_text):
                result = self._check(self._project(json.dumps(_settings()), adapter_text))
                self.assertEqual((result["status"], result.get("surface")),
                                 ("WARN", True))
                self.assertIn(verify.CLAUDE_ADAPTER, result["detail"])


class LiveTests(unittest.TestCase):
    def test_this_projects_wiring_passes(self):
        result = verify.check_claude_hooks()
        self.assertEqual(result["status"], "PASS", result["detail"])

    def test_the_real_adapter_judges_the_powershell_tool(self):
        source = (verify.PROJECT_ROOT / verify.CLAUDE_ADAPTER).read_text(encoding="utf-8")
        self.assertIn("PowerShell", verify._claude_adapter_tools(source))

    def test_the_check_runs_for_every_ai_and_is_in_the_dry_run_list(self):
        for ai in verify.AI_REQUIREMENTS:
            with self.subTest(ai=ai):
                names = [r["check"] for r in verify.run_checks(ai, dry_run=True)]
                self.assertIn(verify.CLAUDE_HOOK_CHECK, names)


if __name__ == "__main__":
    unittest.main()
