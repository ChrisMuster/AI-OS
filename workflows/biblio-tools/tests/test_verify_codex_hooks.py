#!/usr/bin/env python3
"""Unit tests for verify.py's Codex hook trust check.

Codex runs a project hook only while its stored approval fingerprint matches the
hook as written; editing a hook silently switches it off. From 2026-07-31 to
2026-09-23 every project hook was switched off that way and nothing reported it.
The check asks Codex itself (its app-server's hooks/list request) and fails when
any project hook would not run.

Covered here:
- the judgement, including the positive control: the statuses Codex actually
  returned on 2026-09-23 must produce a FAIL;
- how the check reacts to a missing Codex, an unanswered question and a
  project with no hooks;
- the search order for the Codex executable and the two path spellings;
- the stdio protocol, against a fake app-server run as a real subprocess;
- three live checks against the installed Codex, skipped visibly when none is
  installed: the protocol works end to end, a disabled hook is reported, and
  a folder whose hook nobody approved can never pass.

Standard library only.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import verify  # noqa: E402

UPPER = "C:/project"
LOWER = "c:/project"


def _hook(event, status, matcher=None, source="project", enabled=True):
    return {"eventName": event, "matcher": matcher, "source": source,
            "trustStatus": status, "enabled": enabled,
            "key": f"{event}:{matcher}", "currentHash": "sha256:0"}


def _entry(cwd, hooks, errors=()):
    return {"cwd": cwd, "hooks": list(hooks), "errors": list(errors), "warnings": []}


def _project_hooks(status):
    return [_hook("preToolUse", status, "Bash"), _hook("preToolUse", status, "apply_patch"),
            _hook("sessionStart", status), _hook("stop", status)]


# What this project's .codex/config.toml defines, in the config's own spelling.
DEFINED = [("PreToolUse", "Bash"), ("PreToolUse", "apply_patch"),
           ("SessionStart", None), ("Stop", None)]


def _judge(entries, defined=DEFINED, cwds=None):
    if cwds is None:
        cwds = [entry["cwd"] for entry in entries] or [UPPER]
    return verify.judge_codex_hooks(entries, defined, cwds)


# The statuses Codex returned for this project on 2026-09-23, before the user
# re-approved the hooks: all four project hooks "modified", plus the bundled
# browser plugin's never-approved Stop hook.
OBSERVED_2026_09_23 = [_entry(UPPER, _project_hooks("modified")
                              + [_hook("stop", "untrusted", source="plugin")])]


class TestJudgement(unittest.TestCase):
    def test_positive_control_the_observed_outage_fails(self):
        result = _judge(OBSERVED_2026_09_23)
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(result["surface"])
        self.assertIn("4 project hook(s)", result["detail"])

    def test_positive_control_a_partial_list_fails(self):
        # Review finding R1-1: four hooks defined, Codex lists one, trusted.
        # The check before the repair passed this.
        result = _judge([_entry(UPPER, [_hook("stop", "trusted")])])
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(result["surface"])
        self.assertIn("does not list 3 project hook(s)", result["detail"])
        self.assertIn("PreToolUse Bash", result["detail"])

    def test_a_second_command_on_one_event_is_counted(self):
        defined = DEFINED + [("Stop", None)]
        result = _judge([_entry(UPPER, _project_hooks("trusted"))], defined=defined)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("Stop under", result["detail"])

    def test_config_and_codex_event_spellings_match(self):
        self.assertEqual(verify._hook_identity("PreToolUse", "Bash"),
                         verify._hook_identity("preToolUse", "Bash"))
        self.assertEqual(verify._hook_identity("SessionStart", None),
                         verify._hook_identity("sessionStart", ""))

    def test_plugin_hooks_are_not_judged(self):
        entries = [_entry(UPPER, _project_hooks("trusted")
                          + [_hook("stop", "untrusted", source="plugin")])]
        self.assertEqual(_judge(entries)["status"], "PASS")

    def test_a_plugin_hook_does_not_stand_in_for_a_missing_project_hook(self):
        hooks = _project_hooks("trusted")[:3] + [_hook("stop", "trusted", source="plugin")]
        self.assertEqual(_judge([_entry(UPPER, hooks)])["status"], "FAIL")

    def test_all_trusted_under_both_spellings_passes(self):
        entries = [_entry(UPPER, _project_hooks("trusted")), _entry(LOWER, _project_hooks("trusted"))]
        result = _judge(entries)
        self.assertEqual(result["status"], "PASS")
        self.assertIn("all 4 project hooks", result["detail"])
        self.assertIn("2 path spelling(s)", result["detail"])

    def test_one_spelling_unapproved_fails_and_names_it(self):
        entries = [_entry(UPPER, _project_hooks("trusted")), _entry(LOWER, _project_hooks("modified"))]
        result = _judge(entries)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn(LOWER, result["detail"])
        self.assertNotIn(f"under {UPPER}", result["detail"])

    def test_never_approved_fails(self):
        result = _judge([_entry(UPPER, _project_hooks("untrusted"))])
        self.assertEqual(result["status"], "FAIL")

    def test_managed_counts_as_approved(self):
        result = _judge([_entry(UPPER, _project_hooks("managed"))])
        self.assertEqual(result["status"], "PASS")

    def test_disabled_hook_fails(self):
        hooks = _project_hooks("trusted")
        hooks[0]["enabled"] = False
        result = _judge([_entry(UPPER, hooks)])
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("disabled", result["detail"])

    def test_fail_message_warns_against_trust_all(self):
        detail = _judge(OBSERVED_2026_09_23)["detail"]
        self.assertIn("/hooks", detail)
        self.assertIn("trust all", detail)

    def test_no_project_hooks_listed_fails(self):
        # Chosen 2026-09-23: none listed is the whole of "some missing", so it
        # fails rather than warns.
        result = _judge([_entry(UPPER, [_hook("stop", "untrusted", source="plugin")])])
        self.assertEqual(result["status"], "FAIL")
        self.assertTrue(result["surface"])
        self.assertIn("does not list 4 project hook(s)", result["detail"])

    def test_one_spelling_with_no_project_hooks_fails(self):
        entries = [_entry(UPPER, _project_hooks("trusted")), _entry(LOWER, [])]
        result = _judge(entries)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn(f"under {LOWER}", result["detail"])

    def test_a_spelling_codex_did_not_answer_for_is_not_a_pass(self):
        result = _judge([_entry(UPPER, _project_hooks("trusted"))], cwds=[UPPER, LOWER])
        self.assertEqual(result["status"], "WARN")
        self.assertTrue(result["surface"])
        self.assertIn(LOWER, result["detail"])

    def test_no_answer_at_all_is_not_a_pass(self):
        self.assertNotEqual(_judge([], cwds=[UPPER])["status"], "PASS")

    def test_codex_errors_are_a_surfaced_warning(self):
        entries = [_entry(UPPER, _project_hooks("trusted"), errors=[{"message": "bad toml", "path": "x"}])]
        result = _judge(entries)
        self.assertEqual(result["status"], "WARN")
        self.assertTrue(result["surface"])
        self.assertIn("bad toml", result["detail"])


class TestCheckOutcomes(unittest.TestCase):
    def test_no_hooks_defined_passes_without_asking_codex(self):
        with mock.patch.object(verify, "_project_codex_hooks", return_value=[]), \
                mock.patch.object(verify, "_codex_binary") as finder:
            result = verify.check_codex_hooks()
        self.assertEqual(result["status"], "PASS")
        finder.assert_not_called()

    def test_codex_not_installed_is_a_quiet_warning(self):
        with mock.patch.object(verify, "_project_codex_hooks", return_value=DEFINED), \
                mock.patch.object(verify, "_codex_binary", return_value=None):
            result = verify.check_codex_hooks()
        self.assertEqual(result["status"], "WARN")
        self.assertFalse(result.get("surface"))

    def test_unanswered_question_is_a_surfaced_warning(self):
        with mock.patch.object(verify, "_project_codex_hooks", return_value=DEFINED), \
                mock.patch.object(verify, "_codex_binary", return_value=Path("codex")), \
                mock.patch.object(verify, "_query_codex_hooks", side_effect=TimeoutError("no answer")):
            result = verify.check_codex_hooks()
        self.assertEqual(result["status"], "WARN")
        self.assertTrue(result["surface"])

    def test_observed_outage_fails_through_the_whole_check(self):
        with mock.patch.object(verify, "_project_codex_hooks", return_value=DEFINED), \
                mock.patch.object(verify, "_codex_binary", return_value=Path("codex")), \
                mock.patch.object(verify, "_query_codex_hooks", return_value=OBSERVED_2026_09_23):
            result = verify.check_codex_hooks()
        self.assertEqual(result["status"], "FAIL")

    def test_partial_list_fails_through_the_whole_check(self):
        # R1-1 end to end: the real config is read, only Codex's answer is faked.
        answer = [_entry(cwd, [_hook("stop", "trusted")]) for cwd in verify._project_root_spellings()]
        with mock.patch.object(verify, "_codex_binary", return_value=Path("codex")), \
                mock.patch.object(verify, "_query_codex_hooks", return_value=answer):
            result = verify.check_codex_hooks()
        self.assertEqual(result["status"], "FAIL")

    def test_missing_tomllib_is_a_surfaced_warning_not_a_crash(self):
        # Review finding R1-2: on a Python without tomllib the check raised
        # ModuleNotFoundError. A None entry in sys.modules makes the import fail.
        with mock.patch.dict(sys.modules, {"tomllib": None}), \
                mock.patch.object(verify, "_codex_binary") as finder:
            result = verify.check_codex_hooks()
        self.assertEqual(result["status"], "WARN")
        self.assertTrue(result["surface"])
        self.assertIn("3.11", result["detail"])
        finder.assert_not_called()

    def test_old_python_still_gets_its_floor_report(self):
        # R1-2 through the runner: an old Python without tomllib must still get
        # a full report carrying the floor FAIL. Antigravity CLI is used because
        # it has no MCP handshake to wait on.
        # The label is derived from the floor, so the next floor move does not
        # have to find and edit a literal here.
        label = f"Python {verify.PYTHON_FLOOR[0]}.{verify.PYTHON_FLOOR[1]}+"
        old = verify.floor_result(label, (3, 10, 0))
        with mock.patch.dict(sys.modules, {"tomllib": None}), \
                mock.patch.object(verify, "check_python_version", return_value=old):
            results = verify.run_checks("Antigravity CLI")
        by_name = {row["check"]: row for row in results}
        self.assertEqual(by_name[label]["status"], "FAIL")
        self.assertEqual(by_name[verify.CODEX_HOOK_CHECK]["status"], "WARN")

    def test_runs_for_an_ai_that_is_not_codex(self):
        names = [row["check"] for row in verify.run_checks("Claude Code", dry_run=True)]
        self.assertIn(verify.CODEX_HOOK_CHECK, names)


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.exe = "codex.exe" if os.name == "nt" else "codex"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make(self, relative, mtime):
        path = self.tmp / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8", newline="\n")
        os.utime(path, (mtime, mtime))
        return path

    def _find(self, which=None):
        with mock.patch.object(verify.shutil, "which", return_value=which), \
                mock.patch.dict(verify.os.environ, {"LOCALAPPDATA": str(self.tmp / "local")}), \
                mock.patch.object(verify.Path, "home", return_value=self.tmp / "home"):
            return verify._codex_binary()

    def test_path_wins(self):
        self._make(f"local/OpenAI/Codex/bin/a/{self.exe}", 100)
        self.assertEqual(self._find(which="/usr/bin/codex"), Path("/usr/bin/codex"))

    def test_newest_desktop_build(self):
        self._make(f"local/OpenAI/Codex/bin/old/{self.exe}", 100)
        newest = self._make(f"local/OpenAI/Codex/bin/new/{self.exe}", 200)
        self.assertEqual(self._find(), newest)

    def test_desktop_before_vscode(self):
        desktop = self._make(f"local/OpenAI/Codex/bin/a/{self.exe}", 100)
        self._make(f"home/.vscode/extensions/openai.chatgpt-1/bin/x/{self.exe}", 999)
        self.assertEqual(self._find(), desktop)

    def test_vscode_fallback(self):
        extension = self._make(f"home/.vscode/extensions/openai.chatgpt-1/bin/x/{self.exe}", 100)
        self.assertEqual(self._find(), extension)

    def test_nothing_installed(self):
        self.assertIsNone(self._find())

    def test_both_drive_spellings_on_windows(self):
        with mock.patch.object(verify.os, "name", "nt"), \
                mock.patch.object(verify, "PROJECT_ROOT", "c:\\proj"):
            self.assertEqual(verify._project_root_spellings(), ["C:\\proj", "c:\\proj"])

    def test_hooks_defined_reads_the_config(self):
        (self.tmp / ".codex").mkdir()
        config = self.tmp / ".codex" / "config.toml"
        with mock.patch.object(verify, "PROJECT_ROOT", self.tmp):
            self.assertEqual(verify._project_codex_hooks(), [])
            config.write_text('[hooks.state."k"]\ntrusted_hash = "x"\n', encoding="utf-8", newline="\n")
            self.assertEqual(verify._project_codex_hooks(), [])
            config.write_text('[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\n'
                              'command = "x"\n', encoding="utf-8", newline="\n")
            self.assertEqual(verify._project_codex_hooks(), [("Stop", None)])
            # One pair per command: a group with two commands counts twice.
            config.write_text('[[hooks.PreToolUse]]\nmatcher = "Bash"\n'
                              '[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "a"\n'
                              '[[hooks.PreToolUse.hooks]]\ntype = "command"\ncommand = "b"\n',
                              encoding="utf-8", newline="\n")
            self.assertEqual(verify._project_codex_hooks(),
                             [("PreToolUse", "Bash"), ("PreToolUse", "Bash")])

    def test_this_project_defines_its_four_hooks(self):
        self.assertEqual(sorted(verify._project_codex_hooks(), key=str), sorted(DEFINED, key=str))


FAKE_SERVER = textwrap.dedent('''
    import json, os, sys, time
    mode = os.environ.get("FAKE_MODE", "ok")
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if mode == "exit":
            sys.exit(0)
        if mode == "silent":
            time.sleep(30)
        if msg["method"] == "initialize":
            print(json.dumps({"method": "some/notification", "params": {}}), flush=True)
            print("not json", flush=True)
            print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
        elif mode == "error":
            print(json.dumps({"id": msg["id"], "error": {"code": -1, "message": "boom"}}), flush=True)
        elif mode == "nodata":
            print(json.dumps({"id": msg["id"], "result": {}}), flush=True)
        else:
            data = [{"cwd": c, "hooks": [], "errors": [], "warnings": []} for c in msg["params"]["cwds"]]
            print(json.dumps({"id": msg["id"], "result": {"data": data}}), flush=True)
''')


class TestIsolatedCodexHome(unittest.TestCase):
    def test_copies_only_project_trust_and_hook_state(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as scratch_dir:
            source = Path(source_dir)
            scratch = Path(scratch_dir)
            (source / "config.toml").write_text(
                '[projects."C:\\\\project"]\ntrust_level = "trusted"\n'
                '[hooks.state."C:\\\\project\\\\.codex\\\\config.toml:stop:0:0"]\n'
                'trusted_hash = "sha256:abc"\nenabled = false\n'
                '[hooks.state."disabled-without-approval"]\nenabled = false\n'
                '[projects."emoji-🔒"]\ntrust_level = "trusted"\n'
                '[projects."unrelated-project"]\nmodel = "some-model"\n'
                '[mcp_servers.private]\napi_key = "must-not-copy"\n',
                encoding="utf-8", newline="\n")
            with mock.patch.object(verify, "_codex_cli_env", return_value=({}, str(source))):
                env = verify._isolated_codex_hook_env(scratch)
            copied_text = (scratch / "config.toml").read_text(encoding="utf-8")
            copied = tomllib.loads(copied_text)
            self.assertEqual(env["CODEX_HOME"], str(scratch))
            self.assertEqual(copied["projects"], {"C:\\project": {"trust_level": "trusted"},
                                                   "emoji-🔒": {"trust_level": "trusted"}})
            self.assertEqual(copied["hooks"]["state"],
                             {"C:\\project\\.codex\\config.toml:stop:0:0":
                              {"trusted_hash": "sha256:abc", "enabled": False},
                              "disabled-without-approval": {"enabled": False}})
            self.assertNotIn("must-not-copy", copied_text)


class TestProtocol(unittest.TestCase):
    """_query_codex_hooks against a fake app-server run as a real subprocess."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.server = cls.tmp / "fake_app_server.py"
        cls.server.write_text(FAKE_SERVER, encoding="utf-8", newline="\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _query(self, mode, timeout=10):
        with mock.patch.dict(verify.os.environ, {"FAKE_MODE": mode}):
            return verify._query_codex_hooks([sys.executable, str(self.server)], [UPPER, LOWER],
                                             timeout=timeout)

    def test_answer_is_returned_past_notifications_and_noise(self):
        data = self._query("ok")
        self.assertEqual([entry["cwd"] for entry in data], [UPPER, LOWER])

    def test_error_reply_raises(self):
        with self.assertRaisesRegex(RuntimeError, "boom"):
            self._query("error")

    def test_silence_times_out(self):
        with self.assertRaises(TimeoutError):
            self._query("silent", timeout=1)

    def test_early_exit_raises(self):
        with self.assertRaisesRegex(RuntimeError, "closed"):
            self._query("exit")

    def test_answer_without_data_raises(self):
        with self.assertRaises(ValueError):
            self._query("nodata")


class TestLiveCodex(unittest.TestCase):
    """Against the installed Codex. Skipped, visibly, where Codex is absent."""

    def setUp(self):
        self.codex = verify._codex_binary()
        if self.codex is None:
            self.skipTest("Codex is not installed on this machine")
        self.command = [str(self.codex), "app-server", "--listen", "stdio://"]

    def test_codex_answers_for_this_project(self):
        cwds = verify._project_root_spellings()
        entries = verify._query_codex_hooks(self.command, cwds)
        self.assertEqual(len(entries), len(cwds))
        result = verify.judge_codex_hooks(entries, verify._project_codex_hooks(), cwds)
        self.assertIn(result["status"], ("PASS", "FAIL"))
        # Whatever the approvals, Codex must list every hook the config defines;
        # this is what proves the config and Codex count hooks the same way.
        self.assertNotIn("does not list", result["detail"])

    def test_disabled_hook_is_reported_from_isolated_home(self):
        cwd = verify._project_root_spellings()[0]
        listed = verify._query_codex_hooks(self.command, [cwd])
        hook = next(row for row in listed[0]["hooks"] if row.get("source") == "project")
        with tempfile.TemporaryDirectory() as source_dir:
            source = Path(source_dir)
            (source / "config.toml").write_text(
                f'[projects.{json.dumps(cwd.lower())}]\ntrust_level = "trusted"\n'
                f'[hooks.state.{json.dumps(hook["key"])}]\nenabled = false\n',
                encoding="utf-8", newline="\n")
            env, _ = verify._codex_cli_env()
            with mock.patch.object(verify, "_codex_cli_env", return_value=(env, str(source))):
                disabled = verify._query_codex_hooks(self.command, [cwd])
        match = next(row for row in disabled[0]["hooks"] if row.get("key") == hook["key"])
        self.assertFalse(match["enabled"])
        self.assertEqual(verify.judge_codex_hooks(disabled, verify._project_codex_hooks(),
                                                  [cwd])["status"], "FAIL")

    def test_a_folder_nobody_approved_cannot_pass(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / ".codex").mkdir()
            (tmp / ".codex" / "config.toml").write_text(
                '[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = "python -c 0"\n',
                encoding="utf-8", newline="\n")
            subprocess.run(["git", "init", "-q"], cwd=tmp, capture_output=True)
            entries = verify._query_codex_hooks(self.command, [str(tmp)])
            result = verify.judge_codex_hooks(entries, [("Stop", None)], [str(tmp)])
            self.assertNotEqual(result["status"], "PASS")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class CodexHookOutputTests(unittest.TestCase):
    """The Codex hook output check: a trusted SessionStart or Stop hook still fails
    every run unless its stdout is the JSON Codex documents, which both of this
    project's did until 2026-10-05 while the trust check passed."""

    LAUNCH = ("python -c \"import os,subprocess,sys; root=...; os.execv(sys.executable, "
              "[sys.executable, os.path.join(root, 'workflows', {path}){args}])\"")
    GOOD = {
        "SessionStart": [LAUNCH.format(path="'rule-hooks', 'scripts', 'run.py'",
                                       args=", '--reinject', '--ai', 'codex'")],
        "Stop": [LAUNCH.format(path="'session-search', 'scripts', 'index.py'",
                               args=", '--codex-stop-hook'")],
    }
    REMINDER_JSON = ('{"hookSpecificOutput": {"hookEventName": "SessionStart", '
                     '"additionalContext": "reminder"}}')
    OUTPUTS = {"SessionStart": REMINDER_JSON, "Stop": "{}\n"}

    def judge(self, commands=None, outputs=None):
        return verify.judge_codex_hook_output(commands or self.GOOD,
                                              outputs or self.OUTPUTS)

    def test_positive_both_modes_print_what_codex_accepts(self):
        self.assertEqual(self.judge()["status"], "PASS")

    def test_positive_the_project_config_passes_live(self):
        # The real .codex/config.toml and the real scripts (Stop with --dry-run).
        result = verify.check_codex_hook_output()
        self.assertEqual(result["status"], "PASS", result["detail"])

    def test_rejection_a_command_without_its_codex_mode(self):
        # The commands as they stood before 2026-10-05: plain text for Codex.
        old = {"SessionStart": [self.GOOD["SessionStart"][0].replace(", '--ai', 'codex'", "")],
               "Stop": [self.GOOD["Stop"][0].replace(", '--codex-stop-hook'", "")]}
        result = self.judge(commands=old)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("SessionStart hook does not run", result["detail"])
        self.assertIn("Stop hook does not run", result["detail"])

    def test_rejection_output_codex_would_not_accept(self):
        cases = {
            "plain text": {"SessionStart": "[Book Dragon - reminder]", "Stop": "{}"},
            "stop text": {"SessionStart": self.REMINDER_JSON, "Stop": "Indexing 3 files"},
            "wrong event": {"SessionStart": self.REMINDER_JSON.replace("SessionStart", "Stop"),
                            "Stop": "{}"},
            "not an object": {"SessionStart": self.REMINDER_JSON, "Stop": "[]"},
            "could not run": {"SessionStart": RuntimeError("exit 1"), "Stop": "{}"},
        }
        for label, outputs in cases.items():
            with self.subTest(label):
                self.assertEqual(self.judge(outputs=outputs)["status"], "FAIL")

    def test_rejection_a_missing_hook(self):
        # From a config that exists, both hooks must be defined (Codex review R2).
        for missing in ("SessionStart", "Stop"):
            with self.subTest(missing=missing):
                commands = {k: v for k, v in self.GOOD.items() if k != missing}
                result = self.judge(commands=commands)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn(f"defines no {missing} hook", result["detail"])
        self.assertEqual(verify.judge_codex_hook_output({}, {})["status"], "FAIL")

    def test_rejection_fields_codex_schemas_do_not_allow(self):
        # Codex's output schemas set additionalProperties false (Codex review R2).
        cases = {
            "stop with a SessionStart field": {
                "SessionStart": self.REMINDER_JSON,
                "Stop": '{"hookSpecificOutput": {"hookEventName": "Stop"}}'},
            "session start with an unknown field": {
                "SessionStart": self.REMINDER_JSON[:-1] + ', "extra": 1}', "Stop": "{}"},
            "an unknown inner field": {
                "SessionStart": self.REMINDER_JSON.replace(
                    '"additionalContext"', '"other": 1, "additionalContext"'),
                "Stop": "{}"},
        }
        for label, outputs in cases.items():
            with self.subTest(label):
                self.assertEqual(self.judge(outputs=outputs)["status"], "FAIL")

    def test_rejection_a_stop_answer_that_blocks_or_ends_differently(self):
        for stop in ('{"decision": "block", "reason": "again"}', '{"continue": false}'):
            with self.subTest(stop=stop):
                result = self.judge(outputs={"SessionStart": self.REMINDER_JSON,
                                             "Stop": stop})
                self.assertEqual(result["status"], "FAIL")

    def test_rejection_values_of_the_wrong_type(self):
        # Codex review R3: a string "false" for continue is rejected by Codex.
        cases = {
            "string continue": {"SessionStart": self.REMINDER_JSON,
                                "Stop": '{"continue": "false"}'},
            "number systemMessage": {"SessionStart": self.REMINDER_JSON,
                                     "Stop": '{"systemMessage": 3}'},
            "string suppressOutput": {
                "SessionStart": self.REMINDER_JSON[:-1] + ', "suppressOutput": "no"}',
                "Stop": "{}"},
        }
        for label, outputs in cases.items():
            with self.subTest(label):
                self.assertEqual(self.judge(outputs=outputs)["status"], "FAIL")
        null_message = {"SessionStart": self.REMINDER_JSON,
                        "Stop": '{"systemMessage": null}'}
        self.assertEqual(self.judge(outputs=null_message)["status"], "PASS")

    def test_positive_allowed_optional_fields_pass(self):
        outputs = {"SessionStart": self.REMINDER_JSON[:-1] + ', "suppressOutput": false}',
                   "Stop": '{"systemMessage": "indexed", "continue": true}'}
        self.assertEqual(self.judge(outputs=outputs)["status"], "PASS")


if __name__ == "__main__":
    unittest.main(verbosity=2)
