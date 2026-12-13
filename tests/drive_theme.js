// Opens Classic new in a real headless browser in each language asked for, and says what the active theme put on the
// page: the overview's drawing, its legend, the Wake button's icon, a colour and the page's icon; then, tab by tab,
// every word the page shows, in its text and in its hints and labels, and how much of the overview moves.
// Usage: node drive_theme.js <browser> <dashboard url> <empty profile folder> <languages as JSON>
// A language may name its colour scheme, "fa/dark"; without one the page is light. It may then name a screen width in
// CSS pixels, "fa/light/390", read as a phone below 600; without one the browser's own window is used. A fourth part
// names the overview's field to open, "en/light//all"; without one the page opens its own.
// It talks to the browser over the DevTools protocol, with no library.
const {spawn} = require("child_process");
const [browserPath, base, profile, languagesJson] = process.argv.slice(2);
const languages = JSON.parse(languagesJson);
const browser = spawn(browserPath, ["--headless", "--no-sandbox", "--disable-gpu", "--no-first-run", "--password-store=basic", "--remote-debugging-port=0",
                                    `--user-data-dir=${profile}`, "about:blank"], {stdio: ["ignore", "ignore", "pipe"]});
const {stop, fail} = require("./browser_stop")(browser);
setTimeout(() => fail("the browser took too long"), 120000);
const endpoint = new Promise((resolve, reject) => {
  let said = "";
  browser.stderr.on("data", chunk => { said += chunk; const found = said.match(/DevTools listening on (ws:\/\/\S+)/); if (found) resolve(found[1]); });
  browser.on("exit", () => reject(new Error(`the browser stopped: ${said}`)));
});
let socket, next = 0, session = null;
const waiting = new Map(), errors = [], boardRead = new Set();
let boardDrawn = false;
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++next; waiting.set(id, {resolve, reject});
  socket.send(JSON.stringify({id, method, params, ...(session ? {sessionId: session} : {})}));
});
const DRAWN_WITHIN = 20000;  // how long the overview may take to draw with the board
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function evaluate(expression) {
  const answer = await send("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true});
  if (answer.exceptionDetails) throw new Error(`${expression}: ${answer.exceptionDetails.exception?.description || answer.exceptionDetails.text}`);
  return answer.result.value;
}
const READ = `(() => { const html = document.documentElement, scene = document.getElementById("scene");
  return {lang: html.lang, dir: html.dir, scene: scene ? scene.innerHTML : "", legend: document.getElementById("legend").innerHTML,
          wake: document.getElementById("wake").innerHTML, bg: getComputedStyle(html).getPropertyValue("--bg").trim(),
          icon: document.querySelector('link[rel="icon"]').getAttribute("href"), tab: document.querySelector('[data-tab="meadow"]').textContent,
          ink: getComputedStyle(html).getPropertyValue("--ink").trim(),
          cell: getComputedStyle(document.querySelector(".cell") || html).clipPath,
          brand: getComputedStyle(document.querySelector(".brand") || html, "::before").clipPath,
          tasks: scene ? scene.querySelectorAll("[data-review]").length : 0,
          legendEntries: document.querySelectorAll("#legend span").length,
          sideways: html.scrollWidth - html.clientWidth,
          sceneWidth: scene && scene.firstElementChild ? Math.round(scene.firstElementChild.getBoundingClientRect().width) : 0,
          sceneOut: scene && scene.firstElementChild ? Math.round(Math.max(0, scene.firstElementChild.getBoundingClientRect().right - html.clientWidth,
                                                                          -scene.firstElementChild.getBoundingClientRect().left)) : 0,
          moving: (scene ? scene.querySelectorAll("animate, animateMotion, animateTransform").length : 0)
                  + document.getAnimations().filter(a => a.playState === "running").length}; })()`;
// Every word a user can see on the open tab: its text, and the hints, labels and SVG titles shown on hover.
// The theme picker names every other theme the install has, by its own name: those are choices, not this theme's words.
// The upgrade notice's entries are the changelog as written, which may name any theme: release notes, not this theme's
// words. They are left out here and read on their own, as "notice"; the notice's title and button are still read.
const WORDS = `(() => { const picker = document.querySelector('select[data-install="dashboard.theme"]');
  const all = picker ? [...picker.options] : [];
  all.filter(o => !o.selected).forEach(o => o.remove());
  const entries = document.getElementById("upgradeentries"), notes = entries ? [...entries.childNodes] : [];
  if (entries) entries.replaceChildren();
  const read = [document.body.innerText,
  ...[...document.querySelectorAll("[title], [aria-label], [placeholder], [alt]")].filter(el => el.getClientRects().length)
     .flatMap(el => ["title", "aria-label", "placeholder", "alt"].map(name => el.getAttribute(name) || "")),
  ...[...document.querySelectorAll("svg title")].filter(el => el.parentElement.getClientRects().length).map(el => el.textContent),
  document.title].join("\\n");
  if (picker) picker.replaceChildren(...all);
  if (entries) entries.replaceChildren(...notes);
  return read; })()`;
const NOTICE = `(() => { const box = document.getElementById("upgrade"); return box && !box.hidden ? document.getElementById("upgradeentries").innerText : ""; })()`;
const TABS = `[...document.querySelectorAll("button.tab[data-tab]")].map(el => el.dataset.tab)`;
(async () => {
  socket = new WebSocket(await endpoint);
  socket.onmessage = ({data}) => {
    const message = JSON.parse(data);
    if (message.id && waiting.has(message.id)) { const {resolve, reject} = waiting.get(message.id); waiting.delete(message.id);
      message.error ? reject(new Error(message.error.message)) : resolve(message.result); }
    // The overview is first drawn from the state alone, then again with the board: count its tasks only once the
    // board's answer has come since the last navigation.
    if (message.method === "Network.responseReceived" && new URL(message.params.response.url).pathname === "/api/v1/queue") boardRead.add(message.params.requestId);
    if (message.method === "Network.loadingFinished" && boardRead.has(message.params.requestId)) boardDrawn = true;
    if (message.method === "Runtime.exceptionThrown") errors.push(message.params.exceptionDetails.exception?.description || message.params.exceptionDetails.text);
  };
  await new Promise(resolve => { socket.onopen = resolve; });
  const {targetId} = await send("Target.createTarget", {url: "about:blank"});
  session = (await send("Target.attachToTarget", {targetId, flatten: true})).sessionId;
  await send("Runtime.enable"); await send("Page.enable"); await send("Network.enable");
  const results = [];
  for (const asked of languages) {
    const [lang, scheme = "light", wide, field] = asked.split("/");
    if (wide) await send("Emulation.setDeviceMetricsOverride", {width: +wide, height: 900, deviceScaleFactor: 1, mobile: +wide < 600});
    else await send("Emulation.clearDeviceMetricsOverride");
    await send("Emulation.setEmulatedMedia", {features: [{name: "prefers-color-scheme", value: scheme}]});
    await send("Page.navigate", {url: base + "/"}); await sleep(600);
    await evaluate(`localStorage.setItem("kandu-language", "${lang}")`);
    if (field) await evaluate(`localStorage.setItem("kandu-field", "${field}")`);
    boardDrawn = false;
    await send("Page.navigate", {url: base + "/"});
    // Until the overview is drawn with the board, and two readings in a row show the same drawing.
    let seen = null, before = null;
    for (let waited = 0; ; waited += 250) {
      if (waited >= DRAWN_WITHIN) fail(`${asked}: the overview was not drawn with the board within ${DRAWN_WITHIN / 1000} s`
                                       + ` (board read: ${boardDrawn}, last reading: ${seen ? `${seen.tasks} tasks, ${seen.scene.length} characters of drawing` : "none"})`);
      await sleep(250);
      seen = await evaluate(READ).catch(() => null);
      const drawn = boardDrawn && seen && seen.scene.includes("<svg") && seen.legend;
      if (drawn && before && before.scene === seen.scene && before.legend === seen.legend) break;
      before = drawn ? seen : null;
    }
    if (seen) {
      seen.words = [];
      seen.notice = await evaluate(NOTICE);
      for (const tab of await evaluate(TABS)) {
        await evaluate(`document.querySelector('button.tab[data-tab="${tab}"]').click()`); await sleep(700);
        seen.words.push(await evaluate(WORDS));
      }
      // The page keeps the open tab for the next visit: leave it on the overview.
      await evaluate(`document.querySelector('button.tab[data-tab="meadow"]').click()`); await sleep(300);
    }
    results.push({asked, seen});
  }
  // Exit only once the whole report is written: a pipe takes 64 KB at a time.
  process.stdout.write(JSON.stringify({errors, results}) + "\n", () => { stop(0); });
})().catch(error => fail(error.stack || String(error)));
