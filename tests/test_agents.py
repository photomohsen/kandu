import tempfile
import unittest
from pathlib import Path

from kandu import agents, review
from kandu.config import Deploy, Project, Rules, Setup

GH_READS = ("gh issue view", "gh pr view", "gh pr diff")
REPO_ROOT = Path(__file__).resolve().parent.parent


def project(**changes):
    values = dict(name="site", family="f", repos=["o/r"], run="clone", machine="m", path="~/w/site", test="npm test",
                  priority=1, max_parallel_workers=1, paused=False, daily_token_limit=1000)
    return Project(**(values | changes))


RULES = Rules(allow=["Read", "Bash(git push origin {branch})"], deny=["Read(**/.env)"])


class ToolsTest(unittest.TestCase):
    def test_with_no_rules_a_role_may_do_everything(self):
        for allowed, denied in (agents.live_check_tools(project(allowed_tools=["Bash(npm install)"])),
                                agents.role_tools()):
            self.assertIsNone(allowed)
            self.assertEqual(denied, agents.KANDU_FILES)
        allowed, denied = agents.worker_tools(project(secrets_from="~/s/keys.txt"), "kandu/1-a")
        self.assertIsNone(allowed)
        self.assertEqual(denied, agents.KANDU_ONLY + agents.KANDU_FILES)

    def test_no_role_reads_kandus_config_or_changes_its_log_whatever_the_config_says(self):
        local, state = agents.INSTALL / "local", agents.INSTALL / "state"
        for _, denied in (agents.role_tools(), agents.role_tools(RULES), agents.worker_tools(project(), "kandu/1-a"),
                          agents.worker_tools(project(), "kandu/1-a", RULES), agents.reviewer_tools(project(), RULES)):
            self.assertIn(f"Read(/{local}/**)", denied)
            self.assertIn(f"Edit(/{state}/**)", denied)
        self.assertTrue(f"Read(/{local}/**)".startswith("Read(//"))  # Claude Code's spelling of an absolute path

    def test_no_worker_merges_or_opens_or_edits_a_pr_whatever_the_config_says(self):
        rules = Rules(allow=["Bash(git *)", "Bash(gh *)"], deny=[])
        for given in (None, rules):
            for remote in (False, True):
                _, denied = agents.worker_tools(project(), "kandu/1-a", given, remote)
                for tool in ("Bash(git merge *)", "Bash(git pull *)", "Bash(git rebase *)", "Bash(gh pr create *)",
                             "Bash(gh pr edit *)", "Bash(gh pr merge *)"):
                    self.assertIn(tool, denied)

    def test_forbidden_areas_hold_even_with_no_rules(self):
        for rules in (None, RULES):
            _, denied = agents.worker_tools(project(forbidden=["migrations/", "src/pay.py"]), "kandu/1-a", rules)
            self.assertIn("Edit(./migrations/**)", denied)
            self.assertIn("Edit(./src/pay.py)", denied)

    def test_rules_come_from_the_config_with_the_branch_filled_in(self):
        allowed, denied = agents.worker_tools(project(), "kandu/1-a", RULES)
        self.assertIn("Bash(git push origin kandu/1-a)", allowed)
        self.assertIn("Read(**/.env)", denied)
        self.assertEqual(agents.role_tools(RULES),
                         (["Read", "Bash(git push origin )", agents.SHOW_RULE], ["Read(**/.env)", *agents.KANDU_FILES]))

    def test_a_limited_worker_runs_the_projects_tests_and_tools(self):
        allowed, _ = agents.worker_tools(project(allowed_tools=["Bash(npm install)"]), "kandu/1-a", RULES)
        for tool in ("Bash(npm test)", "Bash(npm test *)", "Bash(npm install)"):
            self.assertIn(tool, allowed)
        allowed, _ = agents.live_check_tools(project(allowed_tools=["Bash(npm install)"]), RULES)
        self.assertIn("Bash(npm install)", allowed)

    def test_a_limited_worker_and_reviewer_may_run_the_setup_and_are_told_of_it(self):
        site = project(setup=Setup("npm ci", ["package-lock.json"]))
        for allowed, _ in (agents.worker_tools(site, "kandu/1-a", RULES), agents.reviewer_tools(site, RULES)):
            self.assertIn("Bash(npm ci)", allowed)
        self.assertTrue(any("Setup command: `npm ci`" in fact for fact in agents._project_facts(site)))
        self.assertFalse(any("Setup" in fact for fact in agents._project_facts(project())))

    def test_a_reviewer_runs_the_projects_tests_and_commands(self):
        self.assertEqual(agents.reviewer_tools(project(allowed_tools=["Bash(npm run check)"])), (None, agents.KANDU_FILES))
        allowed, _ = agents.reviewer_tools(project(allowed_tools=["Bash(npm run check)"]), RULES)
        for tool in ("Read", "Bash(npm test)", "Bash(npm test *)", "Bash(npm run check)"):
            self.assertIn(tool, allowed)

    def test_every_role_is_told_the_projects_own_commands(self):
        site = project(allowed_tools=["Bash(npx tsx scripts/*)", "Read(docs/**)"])
        text = agents.reviewer_prompt(site, "o/r", 12, 7, "abc123", "en", [], ["It works"], 1, "main")
        self.assertIn("The project's own commands: `npx tsx scripts/*`", text)
        self.assertNotIn("docs/**", text)
        self.assertIn("## Run it", text)

    def test_a_first_review_is_told_to_leave_earlier_empty(self):
        text = agents.reviewer_prompt(project(), "o/r", 12, 7, "abc123", "en", [], ["It works"], 4, "main")
        self.assertIn("No finding is open in this review, so `earlier` stays empty", text)

    def test_every_limited_role_may_read_an_issue_or_pr_from_the_copy(self):
        for allowed, _ in (agents.worker_tools(project(), "kandu/1-a", RULES), agents.reviewer_tools(project(), RULES),
                           agents.live_check_tools(project(), RULES), agents.role_tools(RULES)):
            self.assertIn(f"Bash({REPO_ROOT / 'bin' / 'kandu-show'} *)", allowed)

    def test_a_limited_reviewer_may_read_the_diff_with_git(self):
        allowed, _ = agents.reviewer_tools(project(), RULES)
        self.assertIn("Bash(git diff *)", allowed)

    def test_a_limited_worker_still_writes_with_what_the_config_allows(self):
        rules = Rules(allow=["Bash(gh pr create *)", "Bash(gh pr comment *)", "Bash(git push origin {branch})"],
                      deny=[])
        allowed, _ = agents.worker_tools(project(), "kandu/1-a", rules)
        for tool in ("Bash(gh pr create *)", "Bash(gh pr comment *)", "Bash(git push origin kandu/1-a)"):
            self.assertIn(tool, allowed)

    def test_a_limited_worker_cannot_read_the_project_secrets(self):
        _, denied = agents.worker_tools(project(secrets_from="~/s/keys.txt"), "kandu/1-a", RULES)
        self.assertIn("Read(~/s/keys.txt)", denied)
        _, denied = agents.worker_tools(project(secrets_from="/s/keys.txt"), "kandu/1-a", RULES)
        self.assertIn("Read(//s/keys.txt)", denied)

    def test_rules_are_not_changed_by_a_run(self):
        rules = Rules(allow=["Read"], deny=[])
        agents.worker_tools(project(allowed_tools=["Bash(x)"]), "kandu/1-a", rules)
        self.assertEqual(rules.allow, ["Read"])


class PromptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)

    def worker(self, **kwargs):
        return agents.worker_prompt(project(forbidden=["migrations/"]), "o/r", 12, "kandu/12-a", "r-1",
                                    local_dir=self.local, **kwargs)

    def test_first_run_has_the_facts_and_the_pr_template(self):
        text = self.worker()
        for part in ("`o/r`", "#12", "`kandu/12-a`", "`r-1`", "`npm test`", "migrations/", "## Blast radius",
                     "`CLAUDE.md`"):
            self.assertIn(part, text)

    def test_a_fix_round_has_the_findings_and_no_template(self):
        text = self.worker(findings=[{"n": 4, "body": "This breaks."}], pr=7)
        self.assertIn("This breaks.", text)
        self.assertIn("PR #7", text)
        self.assertNotIn("## Blast radius", text)

    def test_the_spec_binds_the_worker_and_the_reviewers_and_reaches_the_splitter(self):
        spec = "### Decisions\n- DECISION-TEXT"
        worker = self.worker(spec=spec)
        self.assertIn("DECISION-TEXT", worker)
        self.assertIn("contradicts one is out of bounds", worker)
        reviews = (agents.reviewer_prompt(project(), "o/r", 12, 7, "abc", "en", [], [], 1, "main", self.local,
                                          spec=spec),
                   agents.second_review_prompt("o/r", 12, 7, "abc", "en", [], "main", spec=spec))
        for text in reviews:
            self.assertIn("DECISION-TEXT", text)
            self.assertIn("is a blocker: name the decision", text)
        self.assertIn("DECISION-TEXT", agents.splitter_prompt(project(), "o/r", 12, "en", self.local, spec=spec))

    def test_a_task_with_no_spec_gets_the_same_prompts(self):
        self.assertNotIn("## The task's spec", self.worker())
        self.assertEqual(self.worker(), self.worker(spec=None))

    def test_project_memory_is_included_only_if_it_exists(self):
        self.assertNotIn("## Project memory", self.worker())
        (self.local / "memory").mkdir()
        (self.local / "memory" / "site.md").write_text("a lesson", encoding="utf-8")
        self.assertIn("a lesson", self.worker())

    def test_reviewer_gets_the_head_criteria_and_companions(self):
        text = agents.reviewer_prompt(project(), "o/r", 12, 7, "abc123", "fa", [("o/b", 9)],
                                      ["It stops"], 2, "main", local_dir=self.local)
        for part in ("`abc123`", "fa", "o/b#9", "1. It stops", "from 2"):
            self.assertIn(part, text)

    def test_a_second_review_gets_the_items_and_nothing_to_widen_them(self):
        (self.local / "memory").mkdir()
        (self.local / "memory" / "site.md").write_text("a lesson", encoding="utf-8")
        text = agents.second_review_prompt("o/r", 12, 7, "abc123", "fa", [{"n": 1, "body": "item one"}], "main")
        self.assertIn("item one", text)
        self.assertNotIn("a lesson", text)
        self.assertNotIn("## Blockers", text)


class ReadingTest(unittest.TestCase):
    """Agents read the issue and the PR from Kandu's copy, and the diff from their checkout, never from GitHub."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)
        self.site = project(deploy=Deploy(mode="pull", command="x", live_url="https://example.com"))

    def show(self, item):
        return f"`{REPO_ROOT / 'bin' / 'kandu-show'} {item}`"

    def prompts(self):
        site, local = self.site, self.local
        return {
            "worker": agents.worker_prompt(site, "o/r", 12, "kandu/12-a", "r-1", local_dir=local),
            "worker fix": agents.worker_prompt(site, "o/r", 12, "kandu/12-a", "r-1", findings=[], pr=7,
                                               local_dir=local),
            "worker order": agents.worker_prompt(site, "o/r", 12, "kandu/12-a", "r-1", pr=7, order="do it",
                                                 local_dir=local),
            "reviewer": agents.reviewer_prompt(site, "o/r", 12, 7, "abc123", "en", [("o/b", 9)], [], 1, "dev",
                                               local_dir=local),
            "second review": agents.second_review_prompt("o/r", 12, 7, "abc123", "en", [], "dev"),
            "splitter": agents.splitter_prompt(site, "o/r", 12, "en", local),
            "splitter notes": agents.notes_prompt(site, "o/r", 12, 7, [], local),
            "check": agents.check_prompt(site, "o/r", 12, 7, "abc123", "why?", "dev", local),
            "check without PR": agents.check_prompt(site, "o/r", 12, None, None, "why?", "dev", local),
            "live check": agents.live_check_prompt(site, "o/r", 12, local),
            "queen": agents.queen_prompt([], [], [], 3, "en", "2026-01-01"),
        }

    def test_no_instruction_reads_github_with_gh(self):
        texts = dict(self.prompts())
        texts |= {path.name: path.read_text(encoding="utf-8") for path in (REPO_ROOT / "prompts").rglob("*.md")}
        texts["example config"] = (REPO_ROOT / "config.example" / "kandu.example.yaml").read_text(encoding="utf-8")
        for name, text in texts.items():
            for command in GH_READS:
                self.assertNotIn(command, text, name)

    def test_every_role_is_told_to_read_the_issue_with_the_local_command(self):
        for name, text in self.prompts().items():
            if name != "queen":
                self.assertIn(self.show("o/r#12"), text, name)

    def test_the_queen_is_told_to_run_no_command_and_read_no_file(self):
        prompt = self.prompts()["queen"]
        for words in ("kandu-show", "Logs folder", "logs folder", "Read an issue", "read its run log", ".jsonl",
                      "## Turns", "Each tool call"):
            self.assertNotIn(words, prompt)

    def test_roles_with_a_pr_are_told_to_read_it_with_the_local_command(self):
        prompts = self.prompts()
        for name in ("worker fix", "worker order", "reviewer", "second review", "splitter notes", "check"):
            self.assertIn(self.show("o/r#7"), prompts[name], name)
        self.assertIn(self.show("o/b#9"), prompts["reviewer"])

    def test_reviews_and_checks_read_the_diff_against_the_base_in_their_checkout(self):
        prompts = self.prompts()
        for name in ("reviewer", "second review", "check"):
            self.assertIn("`git diff origin/dev...abc123`", prompts[name], name)
        self.assertNotIn("git diff", prompts["check without PR"])

    def test_the_local_command_runs_from_any_folder(self):
        script = REPO_ROOT / "bin" / "kandu-show"
        self.assertTrue(script.stat().st_mode & 0o111)
        self.assertIn("-m kandu.show", script.read_text(encoding="utf-8"))


class RemoteReadingTest(unittest.TestCase):
    """A project on another machine cannot run bin/kandu-show, which lives on the brain: Kandu puts the issue and the
    PR from its copy into the prompt, and no agent reads GitHub with gh."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)
        self.site = project(machine="laptop", deploy=Deploy(mode="pull", command="x", live_url="https://example.com"))

    @staticmethod
    def copy(repo, number):
        return f"text of {repo}#{number}\n"

    def prompts(self):
        site, local, copy = self.site, self.local, self.copy
        return {
            "worker": agents.worker_prompt(site, "o/r", 12, "kandu/12-a", "r-1", local_dir=local, copy=copy),
            "worker fix": agents.worker_prompt(site, "o/r", 12, "kandu/12-a", "r-1", findings=[], pr=7,
                                               local_dir=local, copy=copy),
            "worker order": agents.worker_prompt(site, "o/r", 12, "kandu/12-a", "r-1", pr=7, order="do it",
                                                 local_dir=local, copy=copy),
            "reviewer": agents.reviewer_prompt(site, "o/r", 12, 7, "abc123", "en", [("o/b", 9)], [], 1, "dev",
                                               local_dir=local, copy=copy),
            "second review": agents.second_review_prompt("o/r", 12, 7, "abc123", "en", [], "dev", copy=copy),
            "splitter": agents.splitter_prompt(site, "o/r", 12, "en", local, copy=copy),
            "splitter notes": agents.notes_prompt(site, "o/r", 12, 7, [], local, copy=copy),
            "check": agents.check_prompt(site, "o/r", 12, 7, "abc123", "why?", "dev", local, copy=copy),
            "check without PR": agents.check_prompt(site, "o/r", 12, None, None, "why?", "dev", local, copy=copy),
            "live check": agents.live_check_prompt(site, "o/r", 12, local, copy=copy),
        }

    def test_no_prompt_points_at_kandu_show_or_reads_with_gh(self):
        for name, text in self.prompts().items():
            self.assertNotIn("kandu-show", text, name)
            for command in GH_READS:
                self.assertNotIn(command, text, name)

    def test_every_role_gets_the_issue_from_the_copy(self):
        for name, text in self.prompts().items():
            self.assertIn("## Kandu's copy of o/r#12\ntext of o/r#12", text, name)

    def test_roles_with_a_pr_get_it_from_the_copy(self):
        prompts = self.prompts()
        for name in ("worker fix", "worker order", "reviewer", "second review", "splitter notes", "check"):
            self.assertIn("## Kandu's copy of o/r#7\ntext of o/r#7", prompts[name], name)
        self.assertIn("## Kandu's copy of o/b#9\ntext of o/b#9", prompts["reviewer"])
        for name in ("worker", "splitter", "check without PR", "live check"):
            self.assertNotIn("o/r#7", prompts[name], name)

    def test_reviews_and_checks_still_read_the_diff_with_git_in_their_checkout(self):
        prompts = self.prompts()
        for name in ("reviewer", "second review", "check"):
            self.assertIn("`git diff origin/dev...abc123`", prompts[name], name)

    def test_limited_roles_get_neither_kandu_show_nor_gh_reads(self):
        site = self.site
        for allowed, _ in (agents.worker_tools(site, "kandu/1-a", RULES, remote=True),
                           agents.reviewer_tools(site, RULES, remote=True),
                           agents.live_check_tools(site, RULES, remote=True), agents.role_tools(RULES, remote=True)):
            self.assertNotIn(agents.SHOW_RULE, allowed)
            self.assertFalse([rule for rule in allowed if any(command in rule for command in GH_READS)], allowed)
        self.assertIn("Bash(git diff *)", agents.reviewer_tools(site, RULES, remote=True)[0])

    def test_unlimited_roles_stay_unlimited(self):
        self.assertIsNone(agents.worker_tools(self.site, "kandu/1-a", None, remote=True)[0])
        self.assertIsNone(agents.role_tools(None, remote=True)[0])


class QueenReportTest(unittest.TestCase):
    def test_a_good_report_is_taken(self):
        text = '{"brief": "b", "decisions": [{"task": "o/r#1", "action": "retry", "note": "n"}]}'
        self.assertEqual(agents.parse_queen_report(text)["brief"], "b")

    def test_a_park_decision_names_its_note(self):
        text = '{"brief": "b", "decisions": [{"task": "o/r#1", "action": "park", "finding": 2, "note": "n"}]}'
        self.assertEqual(agents.parse_queen_report(text)["decisions"][0]["finding"], 2)
        with self.assertRaises(agents.ReplyError):
            agents.parse_queen_report(text.replace('"finding": 2, ', ""))

    def test_an_approve_decision_names_its_head(self):
        text = '{"brief": "b", "decisions": [{"task": "o/r#1", "action": "approve", "head_sha": "abc", "note": "n"}]}'
        self.assertEqual(agents.parse_queen_report(text)["decisions"][0]["head_sha"], "abc")
        with self.assertRaises(agents.ReplyError):
            agents.parse_queen_report(text.replace('"head_sha": "abc", ', ""))

    def test_a_drop_blocker_decision_names_its_blocker(self):
        text = '{"brief": "b", "decisions": [{"task": "o/r#1", "action": "drop_blocker", "on": "o/r#2", "note": "n"}]}'
        self.assertEqual(agents.parse_queen_report(text)["decisions"][0]["on"], "o/r#2")
        with self.assertRaises(agents.ReplyError):
            agents.parse_queen_report(text.replace('"on": "o/r#2", ', ""))

    def test_a_defer_criterion_decision_names_its_criterion_and_the_task_it_moves_to(self):
        text = ('{"brief": "b", "decisions": [{"task": "o/r#1", "action": "defer_criterion", "criterion": 3, '
                '"on": "o/r#4", "note": "n"}]}')
        decision = agents.parse_queen_report(text)["decisions"][0]
        self.assertEqual((decision["criterion"], decision["on"]), (3, "o/r#4"))
        self.assertIn("criterion", agents.QUEEN_SCHEMA["properties"]["decisions"]["items"]["properties"])
        for broken in (text.replace('"criterion": 3, ', ""), text.replace('"on": "o/r#4", ', ""),
                       text.replace('"criterion": 3', '"criterion": "3"')):
            with self.assertRaises(agents.ReplyError):
                agents.parse_queen_report(broken)

    def test_she_is_told_each_limited_step_and_its_limit(self):
        prompt = agents.queen_prompt([], [], {}, 3, "en", "2026-01-01")
        self.assertIn("`defer_criterion`", prompt[prompt.index("## This look"):prompt.index("## Projects")])

    def test_she_is_told_whether_she_may_ask_to_drop_a_blocker(self):
        self.assertIn("`drop_blocker` is off", agents.queen_prompt([], [], {}, 3, "en", "2026-01-01"))
        self.assertIn("`drop_blocker` is on", agents.queen_prompt([], [], {}, 3, "en", "2026-01-01",
                                                                 drop_blockers=True))

    def test_her_texts_are_cut_to_their_caps(self):
        long_issue, long_result = "i" * (agents.QUEEN_ITEM_CHARS + 50), "r" * (agents.QUEEN_RESULT_CHARS + 50)
        prompt = agents.queen_prompt([], [], {}, 3, "en", "2026-01-01",
                                     candidates=[("o/r#1", long_issue)],
                                     stopped=[{"task": "o/r#2", "issue": long_issue, "pr": long_issue,
                                               "last_run": long_result}])
        self.assertIn("i" * agents.QUEEN_ITEM_CHARS, prompt)
        self.assertNotIn("i" * (agents.QUEEN_ITEM_CHARS + 1), prompt)
        self.assertIn("r" * agents.QUEEN_RESULT_CHARS, prompt)
        self.assertNotIn("r" * (agents.QUEEN_RESULT_CHARS + 1), prompt)

    def test_a_bad_report_is_refused(self):
        for text in ('no', '{}', '{"brief": "", "decisions": []}', '{"brief": "b"}',
                     '{"brief": "b", "decisions": [{"task": "o/r#1", "action": "merge", "note": "n"}]}',
                     '{"brief": "b", "decisions": [{"task": "o/r#1", "action": "retry", "note": " "}]}'):
            with self.assertRaises(agents.ReplyError):
                agents.parse_queen_report(text)


class WorkerReplyTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(agents.parse_worker_reply('{"status": "pushed"}\n')["status"], "pushed")
        self.assertEqual(agents.parse_worker_reply('{"status": "needs_info", "question": "q"}')["question"], "q")
        self.assertEqual(agents.parse_worker_reply('{"status": "blocked", "reason": "r"}')["reason"], "r")

    def test_invalid(self):
        for text in ("Done!", "[]", '{"status": "done"}', '{"status": "needs_info"}', '{"status": "blocked"}',
                     '{"status": "pr_opened", "pr": 3}', '{"status": "pushed", "pr_body": " "}'):
            with self.assertRaises(agents.ReplyError):
                agents.parse_worker_reply(text)

    def test_a_first_push_needs_the_prs_title_and_description(self):
        reply = agents.parse_first_reply('{"status": "pushed", "pr_title": "Add `x`", "pr_body": "Uses `y`."}')
        self.assertEqual(reply["pr_body"], "Uses `y`.")
        self.assertEqual(agents.parse_first_reply('{"status": "blocked", "reason": "r"}')["reason"], "r")
        for text in ('{"status": "pushed"}', '{"status": "pushed", "pr_title": "t"}',
                     '{"status": "pushed", "pr_body": "b"}'):
            with self.assertRaises(agents.ReplyError):
                agents.parse_first_reply(text)

    def test_the_description_always_closes_the_issue(self):
        self.assertEqual(agents.closing_body("Adds `x`.", 4), "Adds `x`.\n\nCloses #4\n")
        self.assertEqual(agents.closing_body("Fixes #4 by adding `x`.", 4), "Fixes #4 by adding `x`.")
        self.assertEqual(agents.closing_body("Closes #41", 4), "Closes #41\n\nCloses #4\n")



class WorkerReplyAfterSummaryTest(unittest.TestCase):
    def test_a_summary_above_the_json_line_is_read(self):
        reply = agents.parse_worker_reply('Opened the PR.\n\n- one change\n\n{"status": "pushed"}\n')
        self.assertEqual(reply, {"status": "pushed"})

    def test_a_code_block_that_ends_the_summary_is_read(self):
        text = 'Opened the PR.\n\nThings to know:\n- one change\n\n```json\n{"status": "pushed"}\n```'
        self.assertEqual(agents.parse_worker_reply(text), {"status": "pushed"})
        live = 'Checked the page.\n```json\n{"result": "pass", "summary": "It plays."}\n```'
        self.assertEqual(agents.parse_live_check(live)["result"], "pass")

    def test_a_check_reply_needs_a_known_result_and_a_summary(self):
        self.assertEqual(agents.parse_check('{"result": "unclear", "summary": "Refused."}')["result"], "unclear")
        for bad in ('{"result": "maybe", "summary": "s"}', '{"result": "pass", "summary": " "}', "nope"):
            with self.assertRaises(agents.ReplyError):
                agents.parse_check(bad)

    def test_a_code_block_in_the_middle_is_not_the_reply(self):
        with self.assertRaises(agents.ReplyError):
            agents.parse_worker_reply('```json\n{"status": "pushed"}\n```\nThen I stopped.')

    def test_the_reask_names_what_could_not_be_read(self):
        prompt = agents.reask_prompt(agents.ReplyError("worker reply is not JSON"))
        self.assertIn("worker reply is not JSON", prompt)
        self.assertIn("Do not redo", prompt)

    def test_the_reask_of_a_contradicting_review_leaves_the_verdict_to_the_reviewer(self):
        prompt = agents.reask_prompt(review.Contradiction("a criterion is not met, but no blocker says so"))
        for part in ("a criterion is not met, but no blocker says so", "Do not redo", "The verdict is yours",
                     "name the blocker", "correct the criterion's result"):
            self.assertIn(part, prompt)

    def test_text_with_no_json_line_is_still_refused(self):
        with self.assertRaises(agents.ReplyError):
            agents.parse_worker_reply('Opened the PR.\nAll done.')


if __name__ == "__main__":
    unittest.main()


class OpenBlockersTest(unittest.TestCase):
    def test_a_worker_hears_of_blockers_not_merged_yet(self):
        from kandu.config import load_config
        import shutil, tempfile
        from pathlib import Path
        root = Path(tempfile.mkdtemp())
        for name in ("kandu", "projects"):
            shutil.copy(Path(__file__).resolve().parent.parent / "config.example" / f"{name}.example.yaml",
                        root / f"{name}.yaml")
        project = load_config(root).projects[0]
        text = agents.worker_prompt(project, "o/r", 3, "b", "r-1", local_dir=root, open_blockers=["o/r#2"])
        self.assertIn("blocked by o/r#2", text)
        self.assertIn("Do not merge their branches", text)
        self.assertNotIn("merge their PR's branch", text)
        for step in ("gh pr create", "gh pr edit", "gh pr merge", "git pull", "git rebase", "open a PR"):
            self.assertNotIn(step, text)
        self.assertNotIn("Blockers not merged", agents.worker_prompt(project, "o/r", 3, "b", "r-1", local_dir=root))
