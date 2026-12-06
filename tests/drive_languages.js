// Opens Classic new in a real headless browser in each language asked for, and says how the page reads in it: its
// language and direction, its title, a tab's name, a button's label, and what the language switch names and explains;
// then presses the switch once and says which language the page went to.
// Usage: node drive_languages.js <browser> <dashboard url> <empty profile folder> <languages as JSON>
// It talks to the browser over the DevTools protocol, with no library.
const {spawn} = require("child_process");
const [browserPath, base, profile, languagesJson] = process.argv.slice(2);
const languages = JSON.parse(languagesJson);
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
const READ = `(() => { const html = document.documentElement, button = document.getElementById("lang");
  return {lang: html.lang, dir: html.dir, title: document.title, tab: document.querySelector('[data-tab="meadow"]').textContent,
          add: document.getElementById("addopen").textContent, button: button.textContent, buttonLang: button.lang,
          hint: button.title || button.dataset.tip || "", toast: document.getElementById("toast").hidden ? "" : document.getElementById("toast").textContent, drawn: document.querySelectorAll("#stats .schip").length}; })()`;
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
  const results = [];
  for (const lang of languages) {
    await send("Page.navigate", {url: base + "/"}); await sleep(600);
    await evaluate(`localStorage.setItem("kandu-language", "${lang}")`);
    await send("Page.navigate", {url: base + "/"});
    let seen = null;
    for (let i = 0; i < 40; i++) {  // until the words and the state are drawn
      await sleep(250);
      seen = await evaluate(READ).catch(() => null);
      if (seen && (seen.toast || seen.drawn && seen.tab)) break;
    }
    if (!seen?.toast) {  // a page that could not load its words has no switch to press
      await evaluate(`document.getElementById("lang").click()`);
      await sleep(300);
    }
    const after = await evaluate(`[document.documentElement.lang, localStorage.getItem("kandu-language")]`);
    results.push({asked: lang, seen, after});
  }
  console.log(JSON.stringify({errors, results}));
  browser.kill(); process.exit(0);
})().catch(error => fail(error.stack || String(error)));
