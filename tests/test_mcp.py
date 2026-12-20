"""`kandu mcp`: the `kandu` command's tools for an outside system, over MCP's stdio transport, one caller a key."""
import io
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

from kandu import command
from kandu.config import load_config
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore

from tests.test_command import REPO
from tests.test_command_writes import BODY, CRITERIA, WriteBase

ROOT = Path(__file__).resolve().parent.parent
CALLER = "assistant"
PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGVxYW1wbGVrZXlleGFtcGxla2V5ZXhhbXBsZWtleQ== someone@laptop\n"
SECRET_WORDS = "Add a dark mode, the words only this call sent"

# Every tool, each with one input: as the command takes it, and as an MCP call gives the same.
ONE = f"{REPO}#1"
CALLS = {
    "projects": ([], {}),
    "tasks": (["--project", "website"], {"project": "website"}),
    "task": ([ONE], {"id": ONE}),
    "changes": ([], {}),
    "health": ([], {}),
    "brief": (["website"], {"project": "website"}),
    "requests": ([], {}),
    "splits": ([], {}),
    "held": ([], {}),
    "debt": ([], {}),
    "questions": ([], {}),
    "order": (["r-none"], {"id": "r-none"}),
    "orders": ([], {}),
    "decisions": (["--project", "website"], {"project": "website"}),
    "order_add": (["--key", "k1"], {"key": "k1", "stdin": SECRET_WORDS}, SECRET_WORDS),
    "order_map": (["--key", "k1", "r-none"], {"key": "k1", "id": "r-none", "stdin": "- [x] dark mode"},
                  "- [x] dark mode"),
    "order_close": (["--key", "k1", "r-none"], {"key": "k1", "id": "r-none"}),
    "create_task": (["--key", "k1", "--project", "website", "--title", "Export notes", "--criterion", CRITERIA[0],
                     "--criterion", CRITERIA[1], "--priority", "Medium", "--kind", "Feature"],
                    {"key": "k1", "project": "website", "title": "Export notes", "criterion": CRITERIA,
                     "priority": "Medium", "kind": "Feature", "stdin": BODY}, BODY),
    "answer": (["--key", "k1", ONE, "q1"], {"key": "k1", "task": ONE, "question": "q1", "stdin": "Yes."}, "Yes."),
    "raise_priority": (["--key", "k1", f"{REPO}#2"], {"key": "k1", "task": f"{REPO}#2"}),
    "promote_debt": (["--key", "k1", f"{REPO}#3", "--title", "Clean old styles", "--priority", "Low", "--kind",
                      "Chore", "--size", "Small"],
                     {"key": "k1", "task": f"{REPO}#3", "title": "Clean old styles", "priority": "Low",
                      "kind": "Chore", "size": "Small", "stdin": BODY}, BODY),
    "brief_add": (["--key", "k1", "website", "rules"],
                  {"key": "k1", "project": "website", "section": "rules", "stdin": "Deploys on Fridays wait."},
                  "Deploys on Fridays wait."),
    "split_approve": (["--key", "k1", ONE], {"key": "k1", "task": ONE}),
    "split_change": (["--key", "k1", ONE], {"key": "k1", "task": ONE, "stdin": "[]"}, "[]"),
    "split_decline": (["--key", "k1", ONE], {"key": "k1", "task": ONE}),
    "release_held": (["--key", "k1", ONE], {"key": "k1", "task": ONE}),
    "send_back": (["--key", "k1", ONE], {"key": "k1", "task": ONE}),
    "drop_blocker": (["--key", "k1", ONE, "--blocker", f"{REPO}#2"],
                     {"key": "k1", "task": ONE, "blocker": f"{REPO}#2"}),
    "defer_criterion": (["--key", "k1", ONE, "--criterion", "2", "--on", ONE, "--question", "q1"],
                        {"key": "k1", "task": ONE, "criterion": 2, "on": ONE, "question": "q1"}),
    "approve_merge": (["--key", "k1", ONE], {"key": "k1", "task": ONE}),
    "release": (["--key", "k1"], {"key": "k1"}),
    "remove_project": (["--key", "k1", "nowhere"], {"key": "k1", "project": "nowhere"}),
    "bug_report": (["--key", "k1", "--title", "The board does not load"],
                   {"key": "k1", "title": "The board does not load", "stdin": "It stays empty."},
                   "It stays empty."),
    "close_upstream_issue": (["--key", "k1", "5"], {"key": "k1", "number": 5}),
    "handoff": (["--key", "k1"], {"key": "k1", "stdin": "Look at the footer: it overlaps on phones."},
                "Look at the footer: it overlaps on phones."),
}


class Unreachable:
    """GitHub itself, never reached in these tests."""

    def __getattr__(self, name):
        def refuse(*args, **kwargs):
            raise command.GitHubError("GitHub is not reached in this test")
        return refuse


def message(ident, method, params=None):
    return {"jsonrpc": "2.0", "id": ident, "method": method, **({"params": params} if params is not None else {})}


class McpBase(WriteBase):
    def setUp(self):
        super().setUp()
        self.reviews_started = []  # the orders whose review run `order_add` started; none runs here
        self.turn_on([CALLER])

    def turn_on(self, callers, enabled=True):
        path = self.local / "kandu.yaml"
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"(?m)^mcp:.*\n(  .*\n)*", "", text)
        path.write_text(text + f"\nmcp:\n  enabled: {'true' if enabled else 'false'}\n  callers: {json.dumps(callers)}\n",
                        encoding="utf-8")

    def install(self, local, store=None):
        return command.Install(local, store=store or self.store, mirror_dir=self.mirror_dir,
                               timers=lambda: self.timers, dashboard_answers=lambda: True, writer=self.writer,
                               remote=Unreachable, install_dir=self.root,
                               flights=lambda **how: Unreachable(), start_cycle=lambda: None,
                               start_review=self.reviews_started.append)

    def serve(self, *messages, caller=CALLER):
        """Pipes the messages into `kandu mcp --caller NAME`, one a line. Gives its exit code, its answers and stderr."""
        stdin = io.StringIO("".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages))
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["mcp", "--local", str(self.local), "--caller", caller], install_for=self.install,
                           out=out, err=err, stdin=stdin)
        return code, [json.loads(line) for line in out.getvalue().splitlines()], err.getvalue()

    def tool(self, name, arguments):
        code, answers, err = self.serve(message(1, "tools/call", {"name": name, "arguments": arguments}))
        self.assertEqual(code, 0, err)
        return answers[0]["result"]

    def command(self, name, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["--local", str(self.local), "--caller", CALLER, name, *argv, "--json"],
                           install_for=self.install, out=out, err=err, stdin=io.StringIO(stdin))
        return code, out.getvalue(), err.getvalue()

    def events(self, kind="mcp_called"):
        return [e for day in self.store.days() for e in self.store.events(day) if e["type"] == kind]


class ProtocolTest(McpBase):
    def test_it_answers_initialize_and_lists_every_tool_with_its_input_schema(self):
        code, answers, err = self.serve(
            message(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "any", "version": "1"}}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            message(2, "tools/list"))
        self.assertEqual(code, 0, err)
        self.assertEqual([a["id"] for a in answers], [1, 2])  # a notification is not answered
        start = answers[0]["result"]
        self.assertEqual(start["protocolVersion"], "2025-06-18")
        self.assertIn("tools", start["capabilities"])
        self.assertEqual(start["serverInfo"]["name"], "kandu")
        tools = {t["name"]: t for t in answers[1]["result"]["tools"]}
        self.assertEqual(set(tools), (set(command.TOOLS) | set(command.WRITE_TOOLS)) - set(command.REVIEW_TOOLS)
                         - set(command.RUN_TOOLS))
        self.assertEqual(set(tools), set(CALLS))
        for name, each in tools.items():
            self.assertEqual(each["inputSchema"]["type"], "object", name)
            self.assertTrue(each["description"], name)
        create = tools["create_task"]["inputSchema"]
        self.assertEqual(create["properties"]["criterion"]["type"], "array")
        self.assertEqual(create["properties"]["priority"]["enum"], ["High", "Medium", "Low"])
        self.assertTrue({"key", "project", "title", "criterion", "priority", "kind", "stdin"} <= set(create["required"]))
        self.assertNotIn("fingerprint", create["required"])
        self.assertEqual(tools["close_upstream_issue"]["inputSchema"]["properties"]["number"]["type"], "integer")
        self.assertEqual(tools["task"]["inputSchema"]["required"], ["id"])
        for hidden in ("caller", "local", "json"):
            self.assertFalse(any(hidden in t["inputSchema"]["properties"] for t in tools.values()), hidden)

    def test_an_older_client_gets_its_own_protocol_version(self):
        _, answers, _ = self.serve(message(1, "initialize", {"protocolVersion": "2024-11-05"}))
        self.assertEqual(answers[0]["result"]["protocolVersion"], "2024-11-05")

    def test_each_tool_answers_as_its_command_does_for_the_same_input(self):
        for name, (argv, arguments, *stdin) in CALLS.items():
            with self.subTest(tool=name):
                self.setUp()  # a fresh install for the command
                code, out, err = self.command(name, argv, *stdin)
                self.setUp()  # and the same fresh install for the MCP
                result = self.tool(name, arguments)
                if code == 0:
                    self.assertFalse(result["isError"], result["content"])
                    self.assertEqual(result["content"][0]["text"], out.strip())
                    self.assertEqual(result["structuredContent"], json.loads(out))
                else:
                    self.assertTrue(result["isError"])
                    self.assertEqual(result["content"][0]["text"], err.strip().removeprefix("kandu: "))

    def test_some_of_those_calls_succeed_so_the_comparison_reads_real_answers(self):
        for name in ("projects", "tasks", "task", "health", "order_add", "create_task", "raise_priority"):
            with self.subTest(tool=name):
                self.setUp()
                argv, arguments, *stdin = CALLS[name]
                self.assertEqual(self.command(name, argv, *stdin)[0], 0)

    def test_a_proposal_comes_back_with_its_fingerprint_and_its_confirmation_creates_the_task(self):
        proposed = self.tool("create_task", CALLS["create_task"][1])["structuredContent"]
        self.assertEqual(proposed["proposal"]["title"], "Export notes")
        created = self.tool("create_task", {**CALLS["create_task"][1], "key": "k2",
                                            "fingerprint": proposed["fingerprint"]})
        self.assertFalse(created["isError"], created["content"])
        self.assertTrue(created["structuredContent"]["url"].startswith(f"https://github.com/{REPO}/issues/"))
        self.assertEqual([(e["tool"], e["caller"]) for e in self.events("tool_called")], [("create_task", CALLER)])

    def test_a_failing_tool_is_an_mcp_error_with_kandus_one_line_reason_and_the_server_goes_on(self):
        code, answers, err = self.serve(
            message(1, "tools/call", {"name": "tasks", "arguments": {"project": "nowhere"}}),
            message(2, "tools/call", {"name": "tasks", "arguments": {}}),
            message(3, "tools/call", {"name": "tasks", "arguments": {"project": "website", "colour": "red"}}),
            message(4, "tools/call", {"name": "no_such_tool", "arguments": {}}),
            "this is not JSON",
            message(5, "tools/call", {"name": "projects", "arguments": {}}))
        self.assertEqual(code, 0, err)
        by_id = {a["id"]: a for a in answers}
        self.assertEqual(by_id[1]["result"]["content"][0]["text"], "no project 'nowhere' in the registry")
        self.assertTrue(by_id[1]["result"]["isError"])
        self.assertTrue(by_id[2]["result"]["isError"])
        self.assertIn("--project", by_id[2]["result"]["content"][0]["text"])
        self.assertEqual(by_id[3]["result"]["content"][0]["text"], "tasks takes no argument colour")
        self.assertEqual(by_id[4]["error"]["code"], -32602)
        self.assertEqual(by_id[None]["error"]["code"], -32700)
        self.assertFalse(by_id[5]["result"]["isError"])
        for answer in answers:
            text = json.dumps(answer)
            self.assertNotIn("\n", answer.get("result", {}).get("content", [{"text": ""}])[0]["text"])
            self.assertNotIn(str(self.local), text)

    def test_each_call_is_logged_with_the_caller_and_the_tool_never_with_what_it_sent(self):
        self.serve(message(1, "tools/call", {"name": "order_add", "arguments": CALLS["order_add"][1]}),
                   message(2, "tools/call", {"name": "tasks", "arguments": {"project": "nowhere"}}),
                   message(3, "tools/call", {"name": SECRET_WORDS, "arguments": {}}),
                   message(4, "tools/list"))
        self.assertEqual([(e["tool"], e["caller"], e["outcome"]) for e in self.events()],
                         [("order_add", CALLER, "ok"), ("tasks", CALLER, "refused"), ("unknown", CALLER, "refused")])
        log = "".join(path.read_text(encoding="utf-8") for path in (self.store.root / "events").iterdir())
        self.assertNotIn(SECRET_WORDS, log)
        self.assertNotIn("nowhere", log)


class StartTest(McpBase):
    def test_it_refuses_to_start_while_the_mcp_is_off_and_says_why(self):
        self.turn_on([CALLER], enabled=False)
        code, answers, err = self.serve(message(1, "initialize", {}))
        self.assertEqual((code, answers), (1, []))
        self.assertIn("mcp.enabled", err)
        self.assertEqual(self.events(), [])

    def test_it_refuses_a_caller_not_in_the_config_and_says_why(self):
        code, answers, err = self.serve(message(1, "initialize", {}), caller="stranger")
        self.assertEqual((code, answers), (1, []))
        self.assertIn("stranger is not a caller", err)
        self.assertIn("mcp.callers", err)

    def test_it_refuses_without_a_caller(self):
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["mcp", "--local", str(self.local)], install_for=self.install, out=out, err=err,
                           stdin=io.StringIO(""))
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertIn("--caller", err.getvalue())

    def test_the_command_from_a_shell_refuses_while_off(self):
        self.turn_on([], enabled=False)
        done = subprocess.run([sys.executable, "-m", "kandu.command", "mcp", "--local", str(self.local), "--caller",
                               CALLER], cwd=ROOT, input="", capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("mcp.enabled", done.stderr)

    def test_the_command_from_a_shell_answers_a_refused_call_with_kandus_reason(self):
        call = message(4, "tools/call", {"name": "tasks", "arguments": {"project": "nope"}})
        done = subprocess.run([sys.executable, "-m", "kandu.command", "mcp", "--local", str(self.local), "--caller",
                               CALLER], cwd=ROOT, input=json.dumps(call) + "\n", capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout.splitlines()[0])
        self.assertTrue(answer["result"]["isError"])
        self.assertEqual(answer["result"]["content"][0]["text"], "no project 'nope' in the registry")


class KeyLineTest(McpBase):
    def key_line(self, name, content):
        path = self.root / "caller.pub"
        path.write_text(content, encoding="utf-8")
        self.before = sorted(p.relative_to(self.root) for p in self.root.rglob("*"))
        out, err = io.StringIO(), io.StringIO()
        code = command.run(["mcp", "--local", str(self.local), "key-line", name, "--key", str(path)], out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def test_it_prints_the_line_that_forces_the_key_to_run_only_the_mcp_for_that_caller(self):
        code, out, err = self.key_line(CALLER, PUBLIC_KEY)
        self.assertEqual(code, 0, err)
        line = out.strip()
        self.assertNotIn("\n", line)
        options, key = re.fullmatch(r'(\S*command="[^"]+"\S*) (.+)', line).groups()
        self.assertIn("restrict", re.sub(r'command="[^"]+"', "", options).split(","))
        forced = re.search(r'command="([^"]+)"', options).group(1)
        self.assertTrue(forced.endswith(f"/bin/kandu mcp --caller {CALLER}"), forced)
        self.assertTrue(key.startswith(" ".join(PUBLIC_KEY.split()[:2])))
        self.assertEqual(sorted(p.relative_to(self.root) for p in self.root.rglob("*")), self.before)  # wrote nothing

    def test_it_refuses_a_private_key_a_bad_name_and_what_is_no_key(self):
        refused = [self.key_line(CALLER, "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----\n"),
                   self.key_line("two words", PUBLIC_KEY),
                   self.key_line(CALLER, "hello there\n")]
        for code, out, err in refused:
            self.assertEqual((code, out), (1, ""))
            self.assertTrue(err.startswith("kandu mcp: "), err)
        self.assertIn("private key", refused[0][2])


class ConfigTest(unittest.TestCase):
    def test_the_example_holds_the_mcp_block_off_with_no_callers(self):
        example = yaml.safe_load((ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8"))
        self.assertEqual(example["mcp"], {"enabled": False, "callers": []})

    def test_a_config_without_the_block_has_the_mcp_off(self):
        import shutil
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder)
            text = (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
            (local / "kandu.yaml").write_text(re.sub(r"(?m)^mcp:.*\n(  .*\n)*", "", text), encoding="utf-8")
            shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
            config = load_config(local)
            self.assertEqual((config.settings.mcp.enabled, config.settings.mcp.callers), (False, []))
            api = Api(config, StateStore(local / "state"), None, local / "logs", "t", local_dir=local)
            install = dispatch(api, "GET", "/api/v1/state")[1]["install_settings"]
            self.assertEqual(install["fields"]["mcp.enabled"]["kind"], "bool")
            self.assertIs(install["values"]["mcp.enabled"], False)

    def test_a_caller_with_a_wrong_name_is_a_config_problem(self):
        import shutil
        import tempfile
        from kandu.config import ConfigError
        with tempfile.TemporaryDirectory() as folder:
            local = Path(folder)
            text = (ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
            (local / "kandu.yaml").write_text(text.replace("  callers: []", '  callers: ["two words", ok, ok]'),
                                              encoding="utf-8")
            shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
            with self.assertRaises(ConfigError) as caught:
                load_config(local)
            self.assertEqual(len([p for p in caught.exception.problems if p.startswith("mcp.callers")]), 2)

    def test_the_setup_conversation_asks_about_the_mcp(self):
        setup = (ROOT / ".claude" / "commands" / "kandu-setup.md").read_text(encoding="utf-8")
        self.assertIn("mcp.enabled", setup)
        self.assertIn("mcp.callers", setup)

    def test_the_guide_names_every_tool_with_its_command(self):
        guide = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
        for name in (*command.TOOLS, *command.WRITE_TOOLS):
            self.assertIn(f"`kandu {name}", guide, name)
        for word in ("fingerprint", "--key", "## User path", "key-line", "restrict"):
            self.assertIn(word, guide)


if __name__ == "__main__":
    unittest.main()
