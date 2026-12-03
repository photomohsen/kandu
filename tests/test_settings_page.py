"""A project's settings pop-up (#46), which changes only on Save. The page's own functions run in node
on the state the API gives; the calls a Save makes go to the real API, as the page sends them."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from tests.words import languages_js
from kandu import rename
from kandu.config import load_config
from kandu.dashboard import Api, dispatch
from kandu.state import StateStore
from tests import test_tasks_page as tasks
from tests import test_today as today
from tests.example_config import copy_kandu_yaml
from tests.test_today import NODE, QUEUE, ROOT, Page, state

FIELD_LINES = ("const RULE_KEYS = ", "const BAZRAS_KEYS = ", "const RUN_KEYS = ", "const COMMAND_KEYS = ", "const PLACE_KEYS = ",
               "const LINE_KEYS = ", "const FIELD_KEYS = ",
               "const LIST_KEYS = ")
LINES = ("const MODEL_KEYS = ",) + FIELD_LINES + ("const SETTING_GROUPS = ", "const SETTING_LABELS = ", "const SETTING_HINTS = ")
FUNCTIONS = ("fieldDraft", "fieldValue", "settingsDraft", "settingsCalls", "mergeOnAsked", "saveStep", "applySettings", "settingsBody",
             "settingsFoot", "settingControl", "stepper", "kandubanOf", "flightControls",
             "kandubanControls")
TOKEN = "secret-token"


def row(name, **fields):
    return {"name": name, "paused": False, "paused_in_config": False, "max_parallel_workers": 1,
            "split_approval": "user", "queen_answers_one_way": False, "priority": 1, "daily_token_limit": 2000000,
            "auto_merge": False, "frozen": False, "model_worker": "", "model_reviewer": "", "model_splitter": "",
            "model_live_check": "", "model_bazras": "",
            "secrets_from": "~/projects/website/.env", "task_tokens": {"IMAGE_API_KEY": "generating images"},
            "forbidden": ["migrations/"], "repo_rules": "CI must be green", "queen_rules": "", "reports": [],
            "inspect_tests": True, "inspect_units": ["website.service"], "inspect_cron": [], "inspect_logs": [],
            "inspect_checks": [], "inspect_ignore": [], "test": "npm test", "setup_command": "npm ci",
            "setup_inputs": ["package-lock.json"], "run_local": "", "deploy_command": "", "deploy_mode": "",
            "deploy_live_url": "", "allowed_tools": [], "machine": "hive-box", "path": "~/kandu-work/website",
            "run": "clone", "repos": ["acme-org/website"], "board": {"owner": "acme-org", "number": 1}, "family": "acme",
            "description": "Public website", "multi_user": False,
            "global_models": {"worker": "", "reviewer": "", "splitter": "claude-sonnet-5-5", "live_check": "", "bazras": ""}} | fields


ROWS = [row("website", max_parallel_workers=2, auto_merge=True, model_worker="claude-opus-5-5"), row("blog", paused=True),
        row("shop", split_approval="queen", frozen=True)]
MACHINES = [{"name": "hive-box", "always_on": True, "down_since": None, "run_tmp": True, "run_tmp_dir": "~/kandu-tmp"},
            {"name": "studio", "always_on": False, "down_since": "2026-11-15T12:00:00+00:00", "run_tmp": False,
             "run_tmp_dir": None}]
BACKUP = {"enabled": True, "at": "03:00", "destination": "~/backups", "keep": 7, "copies": [], "last": None}


def settings_state(**fields):
    return state(project_settings=ROWS, machines=MACHINES, clean_merged=True, drop_blockers=False,
                 show_requests=False, backup=BACKUP, pace={"wake_every_minutes": 60, "max_cycle_minutes": 50}) | fields


@unittest.skipUnless(NODE, "needs node to run the page's script")
class SettingsPageTest(unittest.TestCase, Page):
    def run_js(self, script, lang="en"):
        """Runs the page's own functions in node, with its texts, in `lang`."""
        prelude = (languages_js() + f"const TEXT = {json.dumps(self.text)};\nlet lang = {json.dumps(lang)};\n"
                   "let confirming = false, sendingBack = false, flights = {open: [], flown: []};\n"
                   + "".join(self.line(start) for start in today.LINES + tasks.LINES + LINES)
                   + "".join(self.function(name) for name in dict.fromkeys(today.FUNCTIONS + tasks.FUNCTIONS + FUNCTIONS)))
        done = subprocess.run([NODE, "-"], input=prelude + f"\n(async () => {{ console.log(JSON.stringify(await (async () => {{ {script} }})())); }})();",
                              capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": "UTC"})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def given(self, s=None):
        return f"const s = {json.dumps(s or settings_state())}; const queue = {json.dumps(QUEUE)};"

    # The pop-up.

    def body(self, r, lang="en", edit="{}"):
        return self.run_js(f"const r = {json.dumps(r)}; const edit = {{was: settingsDraft(r), now: settingsDraft(r), refused: [], asking: false, ...{edit}}};"
                           "return settingsBody(r, edit);", lang)

    def test_the_pop_up_shows_every_setting_in_its_groups_work_merge_and_queen(self):
        html = self.body(ROWS[0])
        heads = [self.text["en"][k] for k in ("set_group_work", "set_group_merge", "set_group_queen")]
        self.assertEqual(heads, ["Work", "Merge", "The queen"])
        at = [html.index(f">{h}<") for h in heads]
        self.assertEqual(at, sorted(at))
        work, merge, queen = html[at[0]:at[1]], html[at[1]:at[2]], html[at[2]:]
        for setting in ("paused", "max_parallel_workers", "priority", "daily_token_limit"):
            self.assertIn(f'data-draft="{setting}"', work, setting)
        for setting in ("auto_merge", "frozen"):
            self.assertIn(f'data-draft="{setting}"', merge, setting)
        for setting in ("split_approval", "queen_answers_one_way"):
            self.assertIn(f'data-draft="{setting}"', queen, setting)
        self.assertIn('value="2000000"', work)  # its daily tokens
        self.assertIn('<b class="number">2</b>', work)  # two workers at most

    def test_the_models_group_shows_each_role_its_own_model_or_the_global_one_marked_as_global(self):
        html = self.body(ROWS[0])
        self.assertEqual(self.text["en"]["set_group_models"], "Models")
        models = html[html.index(">Models<"):html.index('class="set-group"><h3>' + self.text["en"]["kanduban"])]
        for role in ("worker", "reviewer", "splitter", "live_check", "bazras"):
            self.assertIn(f'data-draft="model_{role}"', models, role)
        self.assertNotIn("model_queen", html)  # the queen's model is global only
        field = lambda key: re.search(rf'<input[^>]*data-draft="{key}"[^>]*>', models).group(0)
        self.assertIn('value="claude-opus-5-5"', field("model_worker"))  # its own
        self.assertIn('value=""', field("model_splitter"))
        self.assertIn('placeholder="claude-sonnet-5-5"', field("model_splitter"))  # the global one shows through
        self.assertIn("Same as global: claude-sonnet-5-5", models)
        self.assertIn("Same as global: Claude&#39;s default", models)  # neither names one
        self.assertIn("Its own model · global: Claude&#39;s default", models)
        self.assertEqual(models.count('class="model-global"'), 4)  # all but the worker come from the global setting
        same = re.search(r'<button[^>]*data-draft="model_worker" data-value=""[^>]*>', models).group(0)
        self.assertNotIn("disabled", same)
        self.assertIn("disabled", re.search(r'<button[^>]*data-draft="model_reviewer" data-value=""[^>]*>', models).group(0))

    def test_the_models_group_reads_in_persian(self):
        html = self.body(ROWS[0], "fa")
        for key in ("set_group_models", "set_model_worker", "set_model_bazras", "set_model_from_global", "set_model_same"):
            self.assertIn(self.text["fa"][key], html, key)

    def test_typing_a_model_or_same_as_global_changes_the_draft_and_save_sets_or_clears_it(self):
        result = self.popup("""
const field = key => controls().find(c => c.dataset.draft === key && c.dataset.value === undefined);
const reviewer = field("model_reviewer"); reviewer.value = " claude-haiku-5-5 "; changeDraft(reviewer);
press("model_worker", "");
return {now: {...setEdit.now}, calls: settingsCalls("website", setEdit.was, setEdit.now), sent: [...sent]};""")
        self.assertEqual((result["now"]["model_reviewer"], result["now"]["model_worker"]), ("claude-haiku-5-5", ""))
        self.assertEqual(result["sent"], [])  # nothing is sent before Save
        self.assertEqual(result["calls"], [
            {"setting": "model_worker", "path": "/projects/website/settings?model_worker=global"},
            {"setting": "model_reviewer", "path": "/projects/website/settings?model_reviewer=claude-haiku-5-5"}])

    def test_the_pop_up_draws_the_draft_not_the_saved_values(self):
        html = self.body(ROWS[0], edit='{now: {...settingsDraft(r), priority: 3, auto_merge: false}}')
        self.assertIn('<b class="number">3</b>', html)
        self.assertRegex(html, r'role="switch" aria-checked="false" data-draft="auto_merge"')

    def test_a_pause_set_in_the_config_shows_and_can_be_resumed(self):
        html = self.body(row("blog", paused=True, paused_in_config=True))
        pause = re.findall(r'<button[^>]*data-draft="paused"[^>]*>', html)
        self.assertEqual(len(pause), 2)
        self.assertFalse(any("disabled" in button for button in pause))
        self.assertIn(self.text["en"]["paused_in_config_hint"], html)
        self.assertIn(self.text["fa"]["paused_in_config_hint"], self.body(row("blog", paused=True, paused_in_config=True), "fa"))
        result = self.run_js(f"const r = {json.dumps(row('blog', paused=True, paused_in_config=True))};"
                             "return settingsCalls('blog', settingsDraft(r), {...settingsDraft(r), paused: false});")
        self.assertEqual(result, [{"setting": "paused", "path": "/projects/blog/resume"}])

    def test_the_where_it_runs_group_shows_each_field_after_work(self):
        html = self.body(ROWS[0])
        at = [html.index(f">{self.text['en'][k]}<") for k in ("set_group_work", "set_group_place", "set_group_merge")]
        self.assertEqual(at, sorted(at))
        group = html[at[1]:at[2]]
        for key in ("machine", "path", "run", "repos", "board", "family", "description"):
            self.assertIn(f'data-draft="{key}"', group, key)
            self.assertIn(self.text["en"][f"set_{key}"], group, key)
        self.assertIn('value="hive-box"', group)
        self.assertIn('value="acme-org #1"', group)
        self.assertIn(">acme-org/website</textarea>", group)
        self.assertIn('data-draft="run" data-value="clone" aria-pressed="true"', group)
        self.assertIn('data-draft="multi_user"', html[at[0]:at[1]])
        fa = self.body(ROWS[0], "fa")
        for key in ("set_group_place", "set_machine", "set_path", "set_run", "set_run_in_place", "set_repos", "set_board",
                    "set_family", "set_description"):
            self.assertIn(self.text["fa"][key], fa, key)

    def test_where_it_runs_is_sent_in_one_call_so_a_machine_and_its_path_are_saved_together(self):
        result = self.popup("""
typeIn("machine", " studio ");
typeIn("path", "~/code/website");
typeIn("board", "acme-org #4");
press("run", "in-place");
typeIn("forbidden", "infra/");
await saveSettings({});
return {sent};""")
        fields = {"machine": "studio", "path": "~/code/website", "run": "in-place", "board": {"owner": "acme-org", "number": 4}}
        self.assertEqual(result["sent"], [
            {"path": "/projects/website/fields", "form": {"fields": json.dumps(fields, separators=(",", ":"))}},
            {"path": "/projects/website/fields", "form": {"field": "forbidden", "value": '["infra/"]'}}])

    def test_a_refused_place_keeps_the_pop_up_open_with_what_failed(self):
        result = self.popup("""
server = path => path.endsWith("/fields") ? {error: "machine studio did not answer: no route to host"} : true;
typeIn("machine", "studio");
typeIn("path", "~/code/website");
await saveSettings({});
return sheet();""")
        self.assertTrue(result["open"])
        self.assertIn("machine studio did not answer", result["body"])
        self.assertIn(self.text["en"]["set_machine"], result["body"])

    def test_removing_the_project_sits_at_the_bottom_apart_and_marked_as_dangerous(self):
        html = self.body(ROWS[0])
        danger = html.split('class="set-danger"')[1]
        self.assertIn('data-remove="website"', danger)
        self.assertIn('class="btn danger"', danger)
        self.assertGreater(html.index('class="set-danger"'), html.index('data-draft="queen_answers_one_way"'))
        self.assertEqual(html.count("data-remove="), 1)
        self.assertIn('if (hit("remove")) { removeProject(hit("remove")); return; }', self.page)

    def test_the_pop_up_reads_in_persian(self):
        html = self.body(ROWS[0], "fa")
        for key in ("set_group_work", "set_group_merge", "set_group_queen", "setting_auto_merge", "set_split_by"):
            self.assertIn(self.text["fa"][key], html, key)
        self.assertIn('<b class="number">۲</b>', html)
        self.assertIn('dir="ltr"', html.split('data-draft="daily_token_limit"')[0].rsplit("<input", 1)[1])


    def test_the_rules_and_bazras_groups_show_each_field_after_the_models(self):
        html = self.body(ROWS[0])
        heads = [self.text["en"][k] for k in ("set_group_models", "set_group_rules", "set_group_bazras")]
        at = [html.index(f">{h}<") for h in heads]
        self.assertEqual(at, sorted(at))
        rules, checks = html[at[1]:at[2]], html[at[2]:]
        for key in ("secrets_from", "task_tokens", "forbidden", "repo_rules", "queen_rules", "reports"):
            self.assertIn(f'data-draft="{key}"', rules, key)
            self.assertIn(self.text["en"][f"set_{key}"], rules, key)
        for key in ("inspect_tests", "inspect_units", "inspect_cron", "inspect_logs", "inspect_checks", "inspect_ignore"):
            self.assertIn(f'data-draft="{key}"', checks, key)
        self.assertIn('value="~/projects/website/.env"', rules)  # the location only
        self.assertIn(">IMAGE_API_KEY: generating images</textarea>", rules)  # names and what each is for
        self.assertIn(">migrations/</textarea>", rules)
        self.assertRegex(checks, r'role="switch" aria-checked="true" data-draft="inspect_tests"')
        self.assertIn(">website.service</textarea>", checks)

    def test_the_rules_and_bazras_groups_read_in_persian(self):
        html = self.body(ROWS[0], "fa")
        for key in ("set_group_rules", "set_group_bazras", "set_secrets_from", "set_task_tokens", "set_inspect_checks"):
            self.assertIn(self.text["fa"][key], html, key)

    def test_the_tests_deploy_and_tools_group_shows_each_field_after_bazras(self):
        html = self.body(ROWS[0] | {"deploy_command": "make deploy", "deploy_mode": "preview",
                                    "allowed_tools": ["Bash(npm install)"]})
        at = [html.index(f">{self.text['en'][k]}<") for k in ("set_group_bazras", "set_group_run")]
        self.assertEqual(at, sorted(at))
        group = html[at[1]:]
        for key in ("test", "setup_command", "setup_inputs", "run_local", "deploy_command", "deploy_mode",
                    "deploy_live_url", "allowed_tools"):
            self.assertIn(f'data-draft="{key}"', group, key)
            self.assertIn(self.text["en"][f"set_{key}"], group, key)
        self.assertIn('value="npm test"', group)
        self.assertIn(">package-lock.json</textarea>", group)
        self.assertIn('data-draft="deploy_mode" data-value="preview" aria-pressed="true"', group)
        self.assertLess(group.index('data-draft="deploy_command"'), group.index('data-draft="deploy_mode"'))
        fa = self.body(ROWS[0], "fa")
        for key in ("set_group_run", "set_test", "set_deploy_mode", "set_allowed_tools"):
            self.assertIn(self.text["fa"][key], fa, key)

    def test_a_typed_command_is_sent_trimmed_and_an_empty_one_takes_it_out(self):
        result = self.popup("""
typeIn("test", " make check ");
typeIn("setup_command", "");
typeIn("allowed_tools", "Bash(make *)\\n");
await saveSettings({});
return {sent};""")
        form = lambda key, value: {"path": "/projects/website/fields", "form": {"field": key, "value": json.dumps(value, separators=(",", ":"))}}
        self.assertEqual(result["sent"], [form("test", "make check"), form("setup_command", ""),
                                          form("allowed_tools", ["Bash(make *)"])])

    def test_typed_fields_change_the_draft_and_save_sends_each_alone_in_the_body(self):
        result = self.popup("""
typeIn("forbidden", "migrations/\\n infra/ \\n");
typeIn("task_tokens", "IMAGE_API_KEY: generating images\\nMAPS_KEY: the map");
typeIn("repo_rules", "CI must be green");  // as it was: nothing to send
typeIn("inspect_units", "website.service");
press("inspect_tests");
const before = [...sent];
await saveSettings({});
return {before, sent, open: els.setsheet.open};""")
        self.assertEqual(result["before"], [])  # nothing is sent before Save
        form = lambda key, value: {"path": "/projects/website/fields", "form": {"field": key, "value": json.dumps(value, separators=(",", ":"))}}
        self.assertEqual(result["sent"], [form("task_tokens", {"IMAGE_API_KEY": "generating images", "MAPS_KEY": "the map"}),
                                          form("forbidden", ["migrations/", "infra/"]), form("inspect_tests", False)])
        self.assertFalse(result["open"])

    def test_a_refused_field_keeps_the_pop_up_open_with_the_checks_message(self):
        result = self.popup("""
server = path => path.endsWith("/fields") ? {error: "website.task_tokens: needs secrets_from, the file they are read from"} : true;
typeIn("secrets_from", "");
typeIn("task_tokens", "API_KEY: deploys");
await saveSettings({});
return sheet();""")
        self.assertTrue(result["open"])
        self.assertIn("needs secrets_from", result["body"])
        self.assertEqual(self.text["en"]["set_secrets_from"] in result["body"], True)

    # Save, Cancel and the calls.

    def calls(self, was, now):
        return self.run_js(f"return settingsCalls({json.dumps(was['name'])}, settingsDraft({json.dumps(was)}), {json.dumps(now)});")

    def draft(self, r):
        return {k: v for k, v in r.items() if k != "paused_in_config"}

    def test_nothing_changed_sends_nothing(self):
        self.assertEqual(self.calls(ROWS[0], self.draft(ROWS[0])), [])

    def test_each_change_goes_through_todays_call(self):
        now = self.draft(ROWS[0]) | {"paused": True, "max_parallel_workers": 3, "priority": 2,
                                     "daily_token_limit": 300000, "auto_merge": False, "frozen": True,
                                     "split_approval": "queen", "queen_answers_one_way": True}
        self.assertEqual(self.calls(ROWS[0], now), [
            {"setting": "paused", "path": "/projects/website/pause"},
            {"setting": "max_parallel_workers", "path": "/parallel?project=website%3A3"},
            {"setting": "priority", "path": "/projects/website/settings?priority=2"},
            {"setting": "daily_token_limit", "path": "/projects/website/settings?daily_token_limit=300000"},
            {"setting": "auto_merge", "path": "/projects/website/settings?auto_merge=false"},
            {"setting": "frozen", "path": "/projects/website/settings?frozen=true"},
            {"setting": "split_approval", "path": "/projects/website/settings?split_approval=queen"},
            {"setting": "queen_answers_one_way", "path": "/projects/website/settings?queen_answers_one_way=true"}])
        resume = self.calls(ROWS[1], self.draft(ROWS[1]) | {"paused": False})
        self.assertEqual(resume, [{"setting": "paused", "path": "/projects/blog/resume"}])

    def test_a_save_applies_each_change_and_a_refused_one_keeps_the_pop_up_open_and_says_which(self):
        result = self.run_js(f"""
const r = {json.dumps(ROWS[0])}, sent = [];
const edit = {{was: settingsDraft(r), now: {{...settingsDraft(r), priority: 4, daily_token_limit: 5}}, refused: [], asking: false}};
const send = async path => {{ sent.push(path); return path.includes("daily_token_limit") ? {{ok: false, why: "daily_token_limit is too low"}} : {{ok: true}}; }};
const refused = await applySettings("website", edit, send);
return {{sent, refused, was: edit.was, html: settingsBody(r, edit)}};""")
        self.assertEqual(result["sent"], ["/projects/website/settings?priority=4",
                                          "/projects/website/settings?daily_token_limit=5"])
        self.assertEqual(result["refused"], [{"setting": "daily_token_limit", "why": "daily_token_limit is too low"}])
        self.assertEqual(result["was"]["priority"], 4)  # kept, so it is not sent again
        self.assertEqual(result["was"]["daily_token_limit"], 2000000)
        alert = result["html"].split('role="alert">')[1].split("</div>")[0]
        self.assertEqual(" ".join(re.sub(r"<[^>]+>", " ", alert).split()), "Not saved: Daily tokens: daily_token_limit is too low")
        everything = self.run_js(f"""
const r = {json.dumps(ROWS[0])};
const edit = {{was: settingsDraft(r), now: {{...settingsDraft(r), priority: 4}}, refused: [], asking: false}};
return await applySettings("website", edit, async () => ({{ok: true}}));""")
        self.assertEqual(everything, [])

    def test_turning_merges_by_itself_on_asks_first_and_turning_it_off_asks_nothing(self):
        steps = self.run_js(f"""
const off = settingsDraft({json.dumps(ROWS[1])}), on = settingsDraft({json.dumps(ROWS[0])});
const edit = (was, now, asking = false) => ({{was, now, refused: [], asking}});
return [saveStep(edit(off, off)), saveStep(edit(off, {{...off, auto_merge: true}})),
        saveStep(edit(off, {{...off, auto_merge: true}}, true)), saveStep(edit(on, {{...on, auto_merge: false}})),
        saveStep(edit(off, {{...off, priority: 2}}))];""")
        self.assertEqual(steps, ["close", "ask", "save", "save", "save"])
        foot = self.run_js(f"""const r = {json.dumps(ROWS[1])};
return settingsFoot({{was: settingsDraft(r), now: {{...settingsDraft(r), auto_merge: true}}, refused: [], asking: true}});""")
        self.assertIn(self.text["en"]["set_merge_ask"], foot)
        self.assertIn("data-set-yes", foot)
        self.assertIn("data-set-no", foot)
        plain = self.run_js(f"const r = {json.dumps(ROWS[1])}; return settingsFoot({{was: settingsDraft(r), now: settingsDraft(r), refused: [], asking: false}});")
        self.assertIn("data-set-save", plain)
        self.assertIn("data-set-cancel", plain)
        self.assertNotIn("data-set-yes", plain)

    def test_declining_saves_nothing_and_cancel_or_closing_discards_the_draft(self):
        handler = self.page.split('document.addEventListener("click", e => {')[1].split("\n});\n")[0]
        self.assertIn('if (hit("set-no")) { setEdit.asking = false; drawSettings(); return; }', handler)
        self.assertIn('if (hit("set-cancel")) { $("setsheet").close(); return; }', handler)
        self.assertIn('$("setsheet").addEventListener("close", () => { setEdit = null; markView(); });', self.page)
        self.assertIn("now: settingsDraft(row)", self.function("openSettings"))

    # The pop-up at work: its own functions on stand-ins for the page, the server and the controls.

    def popup(self, script, lang="en"):
        """Opens the website's pop-up and runs `script` in it. `server(path)` answers each call: true, {error} for a
        refusal, or "lost" when the token is no longer taken. `press(key, value)` finds a drawn control of the draft
        and clicks it; `type(value)` types in the daily tokens."""
        page = "".join(self.function(name) for name in ("openSettings", "drawSettings", "changeDraft", "saveSettings"))
        return self.run_js(self.line("let setEdit = ") + page + f"""
const markView = () => {{}};  // the page's address, which this pop-up alone has no part in (#94)
let token ={json.dumps(TOKEN)}, lastState = {{project_settings: {json.dumps(ROWS)}}}, server = () => true;
const sent = [], toasts = [], els = {{setbody: {{innerHTML: "", scrollTop: 0}}, setfoot: {{innerHTML: ""}}, setsheet: {{open: false}}}};
els.setsheet.showModal = () => {{ els.setsheet.open = true; }};
els.setsheet.close = () => {{ els.setsheet.open = false; setEdit = null; }};  // as the page's close listener does
const $ = id => els[id];
function toast(text) {{ toasts.push(text); }}
function renderSettings() {{}}
async function askToken() {{ return false; }}
async function post() {{ return false; }}
async function act(button, path, text, form) {{
  if (!token) return false;
  sent.push(form ? {{path, form}} : path);
  const answer = server(path);
  if (answer === true) {{ post.failed = null; return {{}}; }}
  if (answer === "lost") {{ token = ""; post.failed = {{error: "a valid token is required"}}; return false; }}
  post.failed = answer;
  return false;
}}
const controls = () => [...(els.setbody.innerHTML + els.setfoot.innerHTML).matchAll(/<(?:button|input|textarea)\\b[^>]*>/g)].map(([tag]) => {{
  const attrs = Object.fromEntries([...tag.matchAll(/([\\w-]+)="([^"]*)"/g)].map(([, k, v]) => [k, v]));
  const dataset = Object.fromEntries(Object.entries(attrs).filter(([k]) => k.startsWith("data-"))
    .map(([k, v]) => [k.slice(5).replace(/-(\\w)/g, (_, c) => c.toUpperCase()), v]));
  return {{dataset, value: attrs.value, disabled: /\\sdisabled[\\s>]/.test(tag), getAttribute: k => attrs[k] ?? null}};
}});
const press = (key, value) => {{
  const hit = controls().find(c => c.dataset.draft === key && (value === undefined || c.dataset.value === value || c.dataset.by === value));
  if (!hit || hit.disabled) throw new Error(`no ${{key}} ${{value}} to press`);
  changeDraft(hit);
}};
const type = value => {{ const field = controls().find(c => c.dataset.draft === "daily_token_limit"); field.value = value; changeDraft(field); }};
const typeIn = (key, value) => {{ const field = controls().find(c => c.dataset.draft === key && c.dataset.value === undefined); field.value = value; changeDraft(field); }};
const typeName = value => {{ const field = controls().find(c => c.dataset.draft === "name"); field.value = value; changeDraft(field); }};
const sheet = () => ({{open: els.setsheet.open, editing: setEdit !== null, sent: [...sent], toasts: [...toasts], body: els.setbody.innerHTML, foot: els.setfoot.innerHTML}});
openSettings("website");
{script}""", lang)

    def test_the_minus_and_plus_change_the_draft_one_at_a_time_and_never_below_one(self):
        result = self.popup("""
press("priority", "1"); press("priority", "1"); const up = setEdit.now.priority;
press("max_parallel_workers", "-1"); const down = setEdit.now.max_parallel_workers;
let stuck = false; try { press("max_parallel_workers", "-1"); } catch { stuck = true; }
changeDraft({dataset: {draft: "max_parallel_workers", by: "-1"}, getAttribute: () => null});
return {up, down, stuck, after: setEdit.now.max_parallel_workers, sent, body: els.setbody.innerHTML};""")
        self.assertEqual(result["up"], 3)  # the website's priority was 1
        self.assertEqual(result["down"], 1)  # it had two workers at most
        self.assertTrue(result["stuck"])  # the minus is off at one
        self.assertEqual(result["after"], 1)
        self.assertEqual(result["sent"], [])  # nothing is sent before Save
        self.assertIn('<b class="number">3</b>', result["body"])

    def test_the_choices_set_true_and_false_as_yes_and_no_and_the_queen_by_name(self):
        result = self.popup("""
press("paused", "true"); press("queen_answers_one_way", "true"); press("split_approval", "queen");
const changed = {...setEdit.now};
press("paused", "false"); press("queen_answers_one_way", "false"); press("split_approval", "user");
return {changed, back: settingsCalls("website", setEdit.was, setEdit.now)};""")
        self.assertIs(result["changed"]["paused"], True)
        self.assertIs(result["changed"]["queen_answers_one_way"], True)
        self.assertEqual(result["changed"]["split_approval"], "queen")
        self.assertEqual(result["back"], [])  # set back as they were, Save has nothing to send

    def test_a_switch_flips_and_flips_back(self):
        result = self.popup("""
press("frozen"); const once = setEdit.now.frozen, drawn = els.setbody.innerHTML;
press("frozen"); return {once, twice: setEdit.now.frozen, drawn};""")
        self.assertIs(result["once"], True)
        self.assertIs(result["twice"], False)
        self.assertRegex(result["drawn"], r'role="switch" aria-checked="true" data-draft="frozen"')

    def test_typed_daily_tokens_become_a_number_and_an_empty_field_stays_empty(self):
        result = self.popup("""
const body = els.setbody.innerHTML;
type(" 300000 "); const typed = setEdit.now.daily_token_limit, calls = settingsCalls("website", setEdit.was, setEdit.now);
type(""); return {typed, calls, empty: setEdit.now.daily_token_limit, same: els.setbody.innerHTML === body};""")
        self.assertEqual(result["typed"], 300000)
        self.assertEqual(result["calls"], [{"setting": "daily_token_limit", "path": "/projects/website/settings?daily_token_limit=300000"}])
        self.assertEqual(result["empty"], "")
        self.assertTrue(result["same"])  # the field is not drawn again under the cursor

    def test_a_change_after_the_merge_question_takes_the_question_away(self):
        result = self.popup("""
lastState.project_settings[0].auto_merge = false; openSettings("website");
press("auto_merge"); await saveSettings({}); const asked = sheet();
type("5"); return {asked, after: sheet()};""")
        self.assertIn("data-set-yes", result["asked"]["foot"])
        self.assertEqual(result["asked"]["sent"], [])
        self.assertTrue(result["asked"]["open"])
        self.assertIn("data-set-save", result["after"]["foot"])

    def test_save_with_nothing_changed_closes_and_sends_nothing(self):
        result = self.popup("await saveSettings({}); return sheet();")
        self.assertEqual(result["sent"], [])
        self.assertFalse(result["open"])
        self.assertEqual(result["toasts"], [])

    def test_save_sends_each_change_closes_and_says_it_is_saved(self):
        result = self.popup("""
press("priority", "1"); press("frozen"); type("300000");
await saveSettings({}); return sheet();""")
        self.assertEqual(result["sent"], ["/projects/website/settings?priority=2",
                                          "/projects/website/settings?daily_token_limit=300000",
                                          "/projects/website/settings?frozen=true"])
        self.assertFalse(result["open"])
        self.assertFalse(result["editing"])
        self.assertEqual(result["toasts"], ["website: saved"])

    def test_a_refused_change_keeps_the_pop_up_open_with_the_servers_reason_and_the_rest_saved(self):
        result = self.popup("""
server = path => path.includes("daily_token_limit") ? {error: "daily_token_limit must be at least 100000"} : true;
press("priority", "1"); type("5"); press("frozen");
await saveSettings({}); const first = {...sheet(), was: {...setEdit.was}};
sent.length = 0; server = () => true; await saveSettings({});
return {first, again: sheet()};""")
        first = result["first"]
        self.assertEqual(len(first["sent"]), 3)  # a refusal does not stop the others
        self.assertTrue(first["open"])
        self.assertEqual(first["toasts"], [])
        alert = first["body"].split('role="alert">')[1].split("</div>")[0]
        self.assertEqual(" ".join(re.sub(r"<[^>]+>", " ", alert).split()),
                         "Not saved: Daily tokens: daily_token_limit must be at least 100000")
        self.assertEqual((first["was"]["priority"], first["was"]["frozen"]), (2, True))
        self.assertEqual(result["again"]["sent"], ["/projects/website/settings?daily_token_limit=5"])  # only what was refused
        self.assertFalse(result["again"]["open"])
        self.assertEqual(result["again"]["toasts"], ["website: saved"])

    def test_a_refusal_without_a_reason_says_the_request_failed(self):
        result = self.popup('server = () => ({}); press("frozen"); await saveSettings({}); return sheet();', "fa")
        alert = result["body"].split('role="alert">')[1]
        self.assertIn(self.text["fa"]["request_failed"], alert)
        self.assertTrue(result["open"])

    def test_a_lost_token_stops_the_save_at_that_change(self):
        result = self.popup("""
server = () => "lost"; press("priority", "1"); press("frozen");
await saveSettings({}); return sheet();""")
        self.assertEqual(result["sent"], ["/projects/website/settings?priority=2"])
        self.assertTrue(result["open"])
        alert = result["body"].split('role="alert">')[1].split("</div>")[0]
        self.assertEqual(" ".join(re.sub(r"<[^>]+>", " ", alert).split()), "Not saved: Priority: a valid token is required")

    def test_without_a_token_and_none_given_nothing_is_sent(self):
        result = self.popup('token = ""; press("frozen"); await saveSettings({}); return sheet();')
        self.assertEqual(result["sent"], [])
        self.assertTrue(result["open"])
        self.assertNotIn('role="alert"', result["body"])

    def test_a_pop_up_closed_while_saving_is_not_drawn_again(self):
        result = self.popup("""
server = () => { els.setsheet.close(); return {error: "no"}; }; press("frozen");
const body = els.setbody.innerHTML; await saveSettings({});
return {...sheet(), same: els.setbody.innerHTML === body};""")
        self.assertFalse(result["open"])
        self.assertTrue(result["same"])
        self.assertEqual(result["toasts"], [])

    # The project's name.

    def test_the_pop_up_shows_the_projects_name_in_an_editable_field_above_its_settings(self):
        html = self.body(ROWS[0])
        field = re.search(r'<input type="text"[^>]*data-draft="name"[^>]*>', html)
        self.assertIsNotNone(field)
        self.assertIn('value="website"', field.group(0))
        self.assertIn('dir="ltr"', field.group(0))
        self.assertIn(f'aria-label="{self.text["en"]["set_name"]}"', field.group(0))
        self.assertLess(html.index('data-draft="name"'), html.index(f'>{self.text["en"]["set_group_work"]}<'))
        self.assertIn(self.text["en"]["set_name_hint"], html)

    def test_the_name_field_draws_the_draft(self):
        html = self.body(ROWS[0], edit='{now: {...settingsDraft(r), name: "site"}}')
        self.assertRegex(html, r'data-draft="name" value="site"')

    def test_a_changed_name_is_sent_last_through_the_settings_call(self):
        now = self.draft(ROWS[0]) | {"name": "my-site", "priority": 2, "frozen": True}
        self.assertEqual(self.calls(ROWS[0], now), [
            {"setting": "priority", "path": "/projects/website/settings?priority=2"},
            {"setting": "frozen", "path": "/projects/website/settings?frozen=true"},
            {"setting": "name", "path": "/projects/website/settings?name=my-site"}])

    def test_typing_a_name_changes_only_the_draft_and_save_renames_with_the_other_settings(self):
        result = self.popup("""
const body = els.setbody.innerHTML;
typeName(" site "); const typed = setEdit.now.name, same = els.setbody.innerHTML === body, before = [...sent];
press("frozen"); await saveSettings({}); return {typed, same, before, ...sheet()};""")
        self.assertEqual(result["typed"], "site")
        self.assertTrue(result["same"])  # the field is not drawn again under the cursor
        self.assertEqual(result["before"], [])  # nothing is sent before Save
        self.assertEqual(result["sent"], ["/projects/website/settings?frozen=true", "/projects/website/settings?name=site"])
        self.assertFalse(result["open"])
        self.assertEqual(result["toasts"], ["site: saved"])

    def test_a_name_set_back_as_it_was_sends_nothing(self):
        result = self.popup('typeName("site"); typeName("website"); await saveSettings({}); return sheet();')
        self.assertEqual(result["sent"], [])
        self.assertFalse(result["open"])

    def test_an_empty_name_is_refused_in_the_pop_up_and_sends_nothing(self):
        result = self.popup('typeName("  "); await saveSettings({}); return sheet();')
        self.assertEqual(result["sent"], [])
        self.assertTrue(result["open"])
        alert = result["body"].split('role="alert">')[1].split("</div>")[0]
        self.assertEqual(" ".join(re.sub(r"<[^>]+>", " ", alert).split()), "Not saved: Name: give the project a name")

    def test_a_refused_name_keeps_the_pop_up_open_with_the_servers_reason_in_both_languages(self):
        script = """
server = path => path.includes("name=") ? {error: "stop or wait for the running work first"} : true;
typeName("site"); press("frozen"); await saveSettings({}); return {...sheet(), name: setEdit.name, was: setEdit.was};"""
        for lang, words in (("en", "Name: stop or wait for the running work first"),
                            ("fa", f'{self.text["fa"]["set_name"]}: {self.text["values_fa"]["stop or wait for the running work first"]}')):
            result = self.popup(script, lang)
            self.assertTrue(result["open"])
            self.assertEqual(result["name"], "website")  # it keeps its name
            self.assertIs(result["was"]["frozen"], True)  # the other setting was saved
            alert = result["body"].split('role="alert">')[1].split("</div>")[0]
            self.assertIn(words, " ".join(re.sub(r"<[^>]+>", " ", alert).split()))

    def test_after_a_rename_the_pop_up_goes_on_under_the_new_name(self):
        result = self.popup("""
server = path => path.includes("priority") ? {error: "no"} : true;
typeName("site"); press("priority", "1"); await saveSettings({}); const first = {...sheet(), name: setEdit.name};
sent.length = 0; server = () => true; await saveSettings({}); return {first, again: sheet()};""")
        self.assertEqual(result["first"]["name"], "site")
        self.assertTrue(result["first"]["open"])
        self.assertEqual(result["again"]["sent"], ["/projects/site/settings?priority=2"])
        self.assertEqual(result["again"]["toasts"], ["site: saved"])

    def test_the_name_field_reads_in_persian_and_fits_a_phone(self):
        html = self.body(ROWS[0], "fa")
        for key in ("set_name", "set_name_hint"):
            self.assertIn(self.text["fa"][key], html, key)
        self.assertRegex(html, r'<input type="text" class="name-field"[^>]*dir="ltr"')
        self.assertRegex(self.style, r"\.name-field \{[^}]*width:100%")
        for message in ("give the project a name", "another project already has this name",
                        "stop or wait for the running work first", rename.NOT_A_NAME, rename.KEPT,
                        "change the name in a call of its own", "project_renamed"):
            self.assertIn(message, self.text["values_fa"], message)

class SaveThroughTheApiTest(unittest.TestCase):
    """The calls a Save makes are today's calls: the API takes each, and logs it as today."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        local = root / "local"
        local.mkdir()
        copy_kandu_yaml(local, root / "backups")
        shutil.copy(ROOT / "config.example" / "projects.example.yaml", local / "projects.yaml")
        self.store = StateStore(root / "state")
        self.api = Api(load_config(local), self.store, None, root / "logs", TOKEN, timer_on=lambda: True, local_dir=local)

    def row(self, name="website"):
        return next(r for r in dispatch(self.api, "GET", "/api/v1/state")[1]["project_settings"] if r["name"] == name)

    @unittest.skipUnless(NODE, "needs node to run the page's script")
    def test_every_call_a_save_makes_is_taken_and_logged(self):
        was = self.row()
        now = {k: v for k, v in was.items() if k != "paused_in_config"} | {
            "paused": True, "max_parallel_workers": was["max_parallel_workers"] + 1, "priority": was["priority"] + 1,
            "daily_token_limit": 300000, "auto_merge": not was["auto_merge"], "frozen": not was["frozen"],
            "split_approval": "queen", "queen_answers_one_way": not was["queen_answers_one_way"],
            "model_worker": "claude-haiku-5-5", "deploy_mode": "preview", "run": "in-place",
            "description": "The shop's public site"}
        typed = {"forbidden": "infra/\n\nmigrations/ ", "repo_rules": "Ask first\nalways",
                 "task_tokens": "IMAGE_API_KEY: images\nMAPS_KEY: the map: and more", "inspect_tests": False,
                 "inspect_checks": "make check", "test": " make test ", "setup_inputs": "package-lock.json\n.nvmrc",
                 "run_local": "", "allowed_tools": "Bash(npm install)\nBash(make *)"}  # as the pop-up's fields hold them
        page = Page()
        script = ("".join(page.line(start) for start in ("const MODEL_KEYS = ",) + FIELD_LINES + ("const SETTING_GROUPS = ",))
                  + "".join(page.function(name) for name in ("fieldDraft", "fieldValue", "settingsDraft", "settingsCalls")))
        done = subprocess.run([NODE, "-"], input=script + f"console.log(JSON.stringify(settingsCalls('website', settingsDraft({json.dumps(was)}), {{...settingsDraft({json.dumps(was)}), ...{json.dumps(now)}, ...{json.dumps(typed)}}})));",
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        for call in json.loads(done.stdout):
            body = urlencode(call["form"]) if "form" in call else ""
            self.assertEqual(dispatch(self.api, "POST", "/api/v1" + call["path"], TOKEN, body)[0], 200, call)
        after = self.row()
        self.assertEqual({k: after[k] for k in now if k not in typed}, {k: v for k, v in now.items() if k not in typed})
        self.assertEqual({k: after[k] for k in typed},
                         {"forbidden": ["infra/", "migrations/"], "repo_rules": "Ask first\nalways",
                          "task_tokens": {"IMAGE_API_KEY": "images", "MAPS_KEY": "the map: and more"},
                          "inspect_tests": False, "inspect_checks": ["make check"], "test": "make test",
                          "setup_inputs": ["package-lock.json", ".nvmrc"], "run_local": "",
                          "allowed_tools": ["Bash(npm install)", "Bash(make *)"]})
        fields = [e["field"] for e in self.store.events(self.store.today())
                  if e["type"] in ("project_field_changed", "project_rules_changed", "project_command_changed")]
        self.assertEqual(fields, ["run", "description", "task_tokens", "forbidden", "repo_rules", "inspect_tests", "inspect_checks", "test",
                                  "setup_inputs", "run_local", "deploy_mode", "allowed_tools"])
        changed = {e["setting"]: (e["old"], e["new"]) for e in self.store.events(self.store.today())
                   if e["type"] == "project_setting_changed"}
        self.assertEqual(set(changed), {"priority", "daily_token_limit", "auto_merge", "frozen", "split_approval",
                                        "queen_answers_one_way", "model_worker"})
        self.assertEqual(changed["model_worker"], (None, "claude-haiku-5-5"))
        self.assertEqual(changed["priority"], (was["priority"], was["priority"] + 1))
        self.assertEqual(self.store.last_event("parallel_changed")["projects"], {"website": was["max_parallel_workers"] + 1})
        self.assertEqual(self.store.last_event("project_paused")["project"], "website")


if __name__ == "__main__":
    unittest.main()
