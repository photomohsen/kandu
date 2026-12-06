// Opens Classic new in a real headless browser on an install whose first-run setup may wait, and says what it saw.
// Usage: node drive_first_run.js <browser> <dashboard url> <empty profile folder> <plan as JSON>
// The plan: `probe`, the addresses to open first; `wrong`, a token to give that is not the right one; `token`, the
// right one; `force`, to send the finish though its button is off; `answers`, to answer and finish (`owners` to pick
// beside the recommended ones, `language`, `theme`, `session`, `week`); `after`, addresses to open once done.
// It talks to the browser over the DevTools protocol, with no library.
const {spawn} = require("child_process");
const [browserPath, base, profile, planJson] = process.argv.slice(2);
const plan = JSON.parse(planJson);
const browser = spawn(browserPath, ["--headless", "--no-sandbox", "--disable-gpu", "--no-first-run", "--password-store=basic", "--remote-debugging-port=0",
                                    `--user-data-dir=${profile}`, "about:blank"], {stdio: ["ignore", "ignore", "pipe"]});
const fail = message => { console.error(message); browser.kill(); process.exit(1); };
setTimeout(() => fail("the browser took too long"), 120000);
const endpoint = new Promise((resolve, reject) => {
  let said = "";
  browser.stderr.on("data", chunk => { said += chunk; const found = said.match(/DevTools listening on (ws:\/\/\S+)/); if (found) resolve(found[1]); });
  browser.on("exit", () => reject(new Error(`the browser stopped: ${said}`)));
});
let socket, next = 0, session = null;
const waiting = new Map(), errors = [];
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++next; waiting.set(id, {resolve, reject});
  socket.send(JSON.stringify({id, method, params, ...(session ? {sessionId: session} : {})}));
});
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function evaluate(expression) {
  const answer = await send("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true});
  if (answer.exceptionDetails) throw new Error(`${expression}: ${answer.exceptionDetails.exception?.description || answer.exceptionDetails.text}`);
  return answer.result.value;
}
async function until(expression, most = 10000) {
  for (let waited = 0; waited < most; waited += 100) { if (await evaluate(expression).catch(() => false)) return true; await sleep(100); }
  return false;
}
const SEEN = `(() => { const $ = id => document.getElementById(id);
  return {shown: !$("firstrun").hidden, header: getComputedStyle(document.querySelector("header.top")).display,
          token_asked: Boolean($("frtoken")), form: Boolean($("fraccount")), error: $("frerror").textContent,
          path: location.pathname, add_open: $("addbox").open}; })()`;
const FORM = `(() => { const $ = id => document.getElementById(id);
  return {account: $("fraccount").value, owners: [...document.querySelectorAll("[data-fr-owner]")].map(b => ({value: b.value, checked: b.checked})),
          languages: [...$("frlanguage").options].map(o => o.value), themes: [...$("frtheme").options].map(o => o.value),
          session: $("frsession").value, week: $("frweek").value,
          recommended: [...document.querySelectorAll(".fr-rec")].map(el => el.textContent),
          missing: $("frmissing").textContent, finish_disabled: $("frfinish").disabled, logins_note: Boolean($("frlogins"))}; })()`;
const READY = `!document.getElementById("firstrun").hidden || Boolean(window.lastState || document.querySelector("#scene svg, #legend span"))`;
async function open(path) {
  await send("Page.navigate", {url: base + path});
  await sleep(300);
  await until(`document.readyState === "complete"`);
  await until(`!document.getElementById("firstrun").hidden || document.querySelector("#legend span") !== null`);
  await sleep(500);
  return evaluate(SEEN);
}
async function giveToken(value) {
  await evaluate(`document.getElementById("frtoken").value = ${JSON.stringify(value)}; document.getElementById("frtokenbtn").click(); true`);
  await until(`Boolean(document.getElementById("fraccount")) || document.getElementById("frerror").textContent !== ""`);
  await sleep(200);
}
(async () => {
  socket = new WebSocket(await endpoint);
  socket.onmessage = ({data}) => {
    const message = JSON.parse(data);
    if (message.id && waiting.has(message.id)) { const {resolve, reject} = waiting.get(message.id); waiting.delete(message.id);
      message.error ? reject(new Error(message.error.message)) : resolve(message.result); }
    if (message.method === "Runtime.exceptionThrown") errors.push(message.params.exceptionDetails.exception?.description || message.params.exceptionDetails.text);
  };
  await new Promise(resolve => { socket.onopen = resolve; });
  const {targetId} = await send("Target.createTarget", {url: "about:blank"});
  session = (await send("Target.attachToTarget", {targetId, flatten: true})).sessionId;
  await send("Runtime.enable"); await send("Page.enable");
  const report = {errors, probe: []};
  for (const path of plan.probe || []) report.probe.push(await open(path));
  if (plan.wrong) { await giveToken(plan.wrong); report.wrong = await evaluate(SEEN); }
  if (plan.token) { await giveToken(plan.token); report.form = await evaluate(FORM); }
  if (plan.force) {
    await evaluate(`document.getElementById("frconfirm").checked = true; const b = document.getElementById("frfinish"); b.disabled = false; b.click(); true`);
    await until(`document.getElementById("frerror").textContent !== ""`);
    report.forced = await evaluate(SEEN);
  }
  if (plan.answers) {
    const a = plan.answers;
    await evaluate(`(() => { const $ = id => document.getElementById(id);
      $("frconfirm").checked = true;
      for (const box of document.querySelectorAll("[data-fr-owner]")) if (${JSON.stringify(a.owners || [])}.includes(box.value)) box.checked = true;
      $("frtheme").value = ${JSON.stringify(a.theme)}; $("frsession").value = ${JSON.stringify(a.session)}; $("frweek").value = ${JSON.stringify(a.week)};
      $("frlanguage").value = ${JSON.stringify(a.language)}; $("frlanguage").dispatchEvent(new Event("change"));
      return true; })()`);
    await sleep(300);
    await evaluate(`document.getElementById("frfinish").click(); true`);
    await until(`document.getElementById("firstrun").hidden`);
    await until(`document.getElementById("addbox").open`);
    report.finished = await evaluate(SEEN);
  }
  report.after = [];
  for (const path of plan.after || []) report.after.push(await open(path));
  process.stdout.write(JSON.stringify(report) + "\n", () => { browser.kill(); process.exit(0); });
})().catch(error => fail(error.stack || String(error)));
