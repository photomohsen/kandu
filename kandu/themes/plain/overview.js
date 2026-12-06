// The Plain theme's overview picture: a flat plane, a panel for each project, a card for each task, a dot for each agent
// at work, and the hub. It shows what the Hive theme's meadow shows, with no metaphor and nothing moving but the agents.
//
// A theme draws its overview through one interface, OVERVIEW, which Classic new calls (DESIGN §7, theme.py); the Hive
// theme's overview.js says what each part gives. The page loads this file before its own script and calls it only
// once its words are read, so the drawing may use the page's helpers: t, tr, esc, num, still, nameY and speech.
const OVERVIEW = (() => {
  const SWATCHES = {
    "Backlog": "#a8a297", "Ready": "#6fae4a", "In progress": "#5b9bf0", "In review": "#b394ea", "Needs info": "#f2a65a",
    "Needs split": "#e0689a", "Blocked": "#d9604f", "Stuck": "#c43d2f", "Technical debt": "#8a9460", "Done": "#4f8a8b",
    "waiting": "#a8a297", "Your approval": "#e8590c", "Approved": "#2f8a4e",
  };
  // The orchestrator picks a Backlog task: its sign is the orchestrator's dot. An open by-hand task is the user's: a hand.
  const PICKED = '<circle class="sign" cy="-4" r="5"/><circle class="sign solid" cy="-4" r="2"/>';
  const HAND = '<path class="sign" style="fill:#f08c4a;stroke-width:1.2" transform="translate(0 -10)" d="M-4 4 V-2 a1 1 0 0 1 2 0 V-5 a1 1 0 0 1 2 0 V-6 a1 1 0 0 1 2 0 V-5 a1 1 0 0 1 2 0 V0 l1.6 -1.6 a1 1 0 0 1 1.4 1.4 L2 4.5 Q1 6 -1 6 H-2 Q-4 6 -4 4z"/>';
  const SCALES = {Small: .72, Medium: 1, Large: 1.4};
  const CHECK = '<path class="sign" style="stroke-width:2.4" d="M-5 -4 L-1.5 -0.5 L5 -8"/>';
  const SIGNS = {
    "Backlog": PICKED,
    "Ready": '<path class="sign solid" d="M-3 -9 L4 -4.5 L-3 0z"/>',
    "waiting": '<path class="sign" d="M-4 -10 h8 l-8 11 h8z"/>',
    "In progress": '<circle class="sign solid" cx="-4" cy="-4" r="1.6"/><circle class="sign solid" cy="-4" r="1.6"/><circle class="sign solid" cx="4" cy="-4" r="1.6"/>',
    "In review": '<circle class="sign" cx="-1" cy="-5" r="3.6"/><path class="sign" d="M1.8 -2.2 L5 1"/>',
    "Needs info": '<text class="sign-text" y="1">?</text>',
    "Needs split": '<path class="sign" stroke-dasharray="2 2" d="M0 -10 V2"/><path class="sign" d="M-2.2 -6 L-5 -4 L-2.2 -2 M2.2 -6 L5 -4 L2.2 -2"/>',
    "Blocked": '<path class="sign bad" d="M-4 -8 L4 0 M4 -8 L-4 0"/>',
    "Stuck": '<text class="sign-text bad" y="1">!</text>',
    "Technical debt": '<path class="sign" d="M-6 -6 q3 -3 6 0 t6 0 M-6 -1 q3 -3 6 0 t6 0"/>',
    "Your approval": CHECK,
    "Approved": CHECK,
  };
  const KINDS = {"Blocked": "blocked", "Stuck": "blocked", "Technical debt": "debt"};
  // Each one sits in a small round mark under the card.
  const MARKS = {
    door: '<rect class="sign solid" x="-3.6" y="-1" width="7.2" height="5" rx="1"/><path class="sign" d="M-2.1 -1 V-2.2 a2.1 2.1 0 0 1 4.2 0 V-1"/>',
    back: '<path class="sign" d="M3.8 3.4 V.4 a2.2 2.2 0 0 0 -2.2 -2.2 H-3.6 M-1.6 -4 L-3.8 -1.8 L-1.6 .4"/>',
    slice: '<circle class="sign" cx="-1.9" r="2.5"/><circle class="sign" cx="1.9" r="2.5"/>',
    unsized: '<path class="sign" d="M-4.8 -1.8 h9.6 v3.6 h-9.6z M-2.4 -1.8 v1.6 M0 -1.8 v1.6 M2.4 -1.8 v1.6"/>',
    yours: '<text class="mark-text" y="3.4">!</text>',
  };

  // A card at (0, 0): a box edged in its column's colour, a band of it on top, and its sign inside.
  function card(column, sign = SIGNS[column]) {
    const color = SWATCHES[column] || SWATCHES.Backlog;
    const ring = column === "Your approval" ? '<rect class="card-ring" x="-22" y="-25" width="44" height="44" rx="8"/>' : "";
    return `<g class="task-card ${KINDS[column] || ""}">${ring}<rect class="card-box" x="-17" y="-20" width="34" height="34" rx="5" stroke="${color}"/>
      <rect class="card-band" x="-17" y="-20" width="34" height="6" rx="3" fill="${color}"/>${sign || ""}</g>`;
  }

  function markAt(x, drawing, kind = "") {
    return `<g transform="translate(${x} 34)"><circle class="mark ${kind}" r="7"/>${drawing}</g>`;
  }

  // The marks a task carries, from the local log, under its card.
  function marksOf(item) {
    const {size, door, sent_back: back, slice, questions, yours} = item.mark || {};
    return [door && door !== "two-way" ? {drawing: MARKS.door} : null, back ? {drawing: MARKS.back} : null,
            slice ? {drawing: MARKS.slice} : null,
            size || item.column === "Technical debt" || item.by_hand ? null : {drawing: MARKS.unsized},
            questions ? {drawing: `<text class="mark-text" y="3.4">${num(questions)}</text>`, kind: "ask"} : null,
            yours ? {drawing: MARKS.yours, kind: "yours"} : null].filter(Boolean);
  }

  function task(item, index) {
    const scale = SCALES[item.mark?.size] || 1;
    const marks = marksOf(item);
    const start = -(marks.length - 1) * 7.5;
    return `<g transform="translate(0 14) scale(${scale}) translate(0 -14)">${card(item.column, item.yours ? HAND : undefined)}</g>
      ${marks.map(({drawing, kind}, i) => markAt(start + i * 15, drawing, kind)).join("")}`;
  }

  // An agent is a dot in its kind's colour with a small sign of what it does.
  const GLYPHS = {
    worker: '<circle class="glyph solid" r="2.4"/>',
    reviewer: '<circle class="glyph" r="3.4"/>',
    scout: '<path class="glyph solid" d="M0 -4 L4 0 L0 4 L-4 0z"/>',
    splitter: '<path class="glyph" d="M0 -4.5 V4.5"/>',
    inspector: '<path class="glyph" d="M-4 0 H4 M0 -4 V4"/>',
    queen: '<circle class="glyph" r="3.6"/><circle class="glyph solid" r="1.6"/>',
  };

  function dot(kind, size = 1) {
    const rim = kind === "queen" ? '<circle class="rim" r="11"/>' : "";
    return `<g class="agent ${kind}" transform="scale(${size})">${rim}<circle class="dot" r="8"/>${GLYPHS[kind] || GLYPHS.worker}</g>`;
  }

  function kindOf(phase) {
    if (/^review/.test(phase)) return "reviewer";
    if (/^sizing/.test(phase)) return "splitter";
    return phase === "live check" ? "scout" : "worker";
  }

  // The same ways as the Hive theme's bees, so the cost is the same: one motion per agent, and nothing else moves.
  function agent(worker, spot, home, index) {
    const kind = kindOf(worker.phase);
    const label = `<title>${esc(worker.task)} · ${esc(tr(worker.phase))}</title>`;
    const run = worker.run_id ? ` class="clickable" data-run="${esc(worker.run_id)}"` : "";
    if (still()) return `<g${run} transform="translate(${spot.x} ${spot.y - 30})">${label}${dot(kind)}</g>`;
    if (kind !== "worker") {
      const circle = `M${spot.x - 26} ${spot.y} a26 26 0 1 1 52 0 a26 26 0 1 1 -52 0`;
      return `<g${run}>${label}${dot(kind)}<animateMotion dur="${5 + index}s" repeatCount="indefinite" path="${circle}"/></g>`;
    }
    const midY = Math.min(home.y, spot.y) - 70;
    const midX = (home.x + spot.x) / 2;
    const path = `M${home.x} ${home.y} Q${midX} ${midY} ${spot.x} ${spot.y - 22} Q${midX} ${midY + 150} ${home.x} ${home.y}`;
    return `<g${run}>${label}${dot(kind)}<animateMotion dur="${9 + index * 2}s" repeatCount="indefinite" calcMode="linear"
      keyTimes="0;0.4;0.65;1" keyPoints="0;0.5;0.5;1" path="${path}"/></g>`;
  }

  // The health check looks at a whole project, so its dot circles the panel's name, not a card.
  function inspector(looking, projects) {
    const patch = looking && projects.find(p => p.name === looking.project);
    if (!patch) return "";
    const x = patch.x + patch.width / 2, y = nameY(patch) - 22;
    const said = t(looking.judging ? "bazras_judging" : "bazras_looking");
    const run = looking.judging ? ` class="clickable" data-run="${esc(looking.run_id)}"` : "";
    const label = `<title>${esc(looking.project)} · ${esc(said)}</title>`;
    if (still()) return `<g${run} transform="translate(${x} ${y})">${label}${dot("inspector")}</g>${speech(x, y - 22, said)}`;
    const circle = `M${x - 60} ${y} a60 22 0 1 1 120 0 a60 22 0 1 1 -120 0`;
    return `<g${run}>${label}${dot("inspector")}<animateMotion dur="7s" repeatCount="indefinite" path="${circle}"/></g>${speech(x, y - 30, said)}`;
  }

  // The state chip's picture: the hub, a plain box with the orchestrator in it, dimmed and dozing while Kandu sleeps,
  // with a halo while the orchestrator decides.
  function home(asleep, deciding) {
    const rows = [-84, -14, 2].map(y => `<rect class="hub-row" x="-44" y="${y}" width="88" height="7" rx="3.5"/>`).join("");
    const naps = asleep ? '<text class="zzz" x="56" y="-92">z</text><text class="zzz" x="70" y="-108">z</text><text class="zzz" x="84" y="-124">z</text>' : "";
    const halo = deciding ? '<circle class="halo" cy="-44" r="38"/><circle class="halo" cy="-44" r="38" style="animation-delay:.9s"/>' : "";
    return `<g class="${asleep ? "asleep" : ""}"><title>${t("hive")}</title><rect class="hub-box" x="-62" y="-96" width="124" height="125" rx="16"/>${rows}
      <g transform="translate(0 -44)">${dot("queen", 1.8)}</g>${naps}</g>${halo}`;
  }

  function legend(over) {
    const entry = (drawing, label, box, height) => `<span><svg viewBox="${box}" style="height:${height}px" aria-hidden="true">${drawing}</svg>${esc(label)}</span>`;
    const group = (title, entries) => `<div class="legend-group"><b>${t(title)}</b>${entries.join("")}</div>`;
    const kinds = ["Stuck", "Your approval", "Approved", "Needs info", "Needs split", "In review", "In progress", "Ready", "waiting", "Blocked", "Backlog", "Technical debt"];
    const cards = [...kinds.map(kind => entry(card(kind), tr(kind === "waiting" ? "waiting for machine" : kind), "-26 -27 52 50", 22)),
                   entry(card("Backlog", HAND), t("by_hand_yours"), "-26 -27 52 50", 22)];
    const sizes = Object.keys(SCALES).map(size => entry(task({column: "In progress", mark: {size}}, 0), tr(size), "-30 -36 60 78", 28));
    const mark = (drawing, key, kind) => entry(markAt(0, drawing, kind), t(key), "-9 25 18 18", 13);
    const signs = [mark(MARKS.door, "mark_door"), mark(MARKS.back, "sent_back"), mark(MARKS.slice, "mark_slice"), mark(MARKS.unsized, "mark_unsized"),
                   mark(`<text class="mark-text" y="3.4">${num(3)}</text>`, "mark_questions", "ask"), mark(MARKS.yours, "waits_for_you", "yours")];
    const agents = [["queen", "bee_queen"], ["worker", "bee_worker"], ["reviewer", "bee_reviewer"], ["scout", "bee_scout"], ["splitter", "bee_splitter"], ["inspector", "bee_inspector"]]
      .map(([kind, key]) => entry(dot(kind), t(key), "-13 -13 26 26", 16));
    const red = over  // The legend explains the red only while it shows.
      ? group("legend_projects", [entry('<rect class="panel over" x="-20" y="-9" width="40" height="18" rx="5"/>', t("legend_over_limit"), "-24 -12 48 24", 12)]) : "";
    return group("legend_flowers", cards) + group("legend_sizes", sizes) + group("legend_marks", signs) + group("legend_bees", agents) + red;
  }

  // A project's panel.
  function plot(patch, title) {
    return `<rect class="panel${patch.paused ? " off" : ""}${patch.over ? " over" : ""}" x="${patch.x}" y="${patch.y + 8}" width="${patch.width}" height="${patch.height}" rx="14">${title}</rect>`;
  }

  // A flat plane.
  function ground(width, height) {
    return `<rect class="plane" width="${width}" height="${height}"/>`;
  }

  return {
    swatch: column => SWATCHES[column] || SWATCHES.Backlog,
    task,
    ground,
    plot,
    agent,
    inspector,
    home,
    homeBox: "-100 -150 200 205",
    legend,
    icons: {wake: '<svg class="wake-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v8"/><path d="M6.3 6.8a8 8 0 1 0 11.4 0"/></svg>'},
  };
})();
