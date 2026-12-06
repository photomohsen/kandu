// The Construction theme's overview picture: a building site drawn as a 2.5D isometric site plan. Each project is a
// concrete pad on the site, each task a building on it, each agent at work a crew member in a hard hat, and the foreman
// works from the site office. It shows what the Hive theme's meadow shows; nothing moves but the crews at work.
//
// A theme draws its overview through one interface, OVERVIEW, which Classic new calls (DESIGN §7, theme.py); the Hive
// theme's overview.js says what each part gives. The page loads this file before its own script and calls it only
// once its words are read, so the drawing may use the page's helpers: t, tr, esc, num, still, nameY and speech.
// The page keeps the drawing while its data is the same, so each building is drawn once and stands still.
const OVERVIEW = (() => {
  const SWATCHES = {
    "Backlog": "#a39e94", "Ready": "#5f9e3c", "In progress": "#3d7fd9", "In review": "#9b74dd", "Needs info": "#e9963f",
    "Needs split": "#d6578d", "Blocked": "#cf4f3e", "Stuck": "#b8321f", "Technical debt": "#87905a", "Done": "#4f8a8b",
    "waiting": "#a39e94", "Your approval": "#e8590c", "Approved": "#2f8a4e",
  };
  // The foreman picks a Backlog task: its sign is the foreman's hard hat. An open by-hand task is the user's: a hand.
  const PICKED = '<path class="sign solid" d="M-5 -2 a5 4.6 0 0 1 10 0z"/><path class="sign" d="M-6.5 -1.5 H6.5"/>';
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
  // A blocked or stuck building is fenced off; one parked as technical debt stands in scaffolding.
  const KINDS = {"Blocked": "blocked", "Stuck": "blocked", "Technical debt": "debt"};
  // Each one sits in a small round mark under the building.
  const MARKS = {
    door: '<rect class="sign solid" x="-3.6" y="-1" width="7.2" height="5" rx="1"/><path class="sign" d="M-2.1 -1 V-2.2 a2.1 2.1 0 0 1 4.2 0 V-1"/>',
    back: '<path class="sign" d="M3.8 3.4 V.4 a2.2 2.2 0 0 0 -2.2 -2.2 H-3.6 M-1.6 -4 L-3.8 -1.8 L-1.6 .4"/>',
    slice: '<circle class="sign" cx="-1.9" r="2.5"/><circle class="sign" cx="1.9" r="2.5"/>',
    unsized: '<path class="sign" d="M-4.8 -1.8 h9.6 v3.6 h-9.6z M-2.4 -1.8 v1.6 M0 -1.8 v1.6 M2.4 -1.8 v1.6"/>',
    yours: '<text class="mark-text" y="3.4">!</text>',
  };

  // An isometric box: its footprint a diamond of half-width w and half-depth w / 2 around (0, base), h high.
  // It returns the three faces' points, so a building, the site office and a legend's box share one drawing.
  function box(w, h, base) {
    const d = w / 2, top = base - h;
    return {
      top: `${-w},${top} 0,${top - d} ${w},${top} 0,${top + d}`,
      left: `${-w},${base} 0,${base + d} 0,${top + d} ${-w},${top}`,
      right: `0,${base + d} ${w},${base} ${w},${top} 0,${top + d}`,
    };
  }

  // A building at (0, 0): walls in its column's colour, a light roof with its sign on it.
  function building(column, sign = SIGNS[column]) {
    const color = SWATCHES[column] || SWATCHES.Backlog;
    const faces = box(18, 22, 10);
    const ring = column === "Your approval" ? '<polygon class="card-ring" points="-25,10 0,-2.5 25,10 0,22.5"/>' : "";
    const fence = KINDS[column] === "blocked" ? '<path class="fence" d="M-22 14 L0 25 L22 14"/>' : "";
    const scaffold = KINDS[column] === "debt" ? '<path class="scaffold" d="M-18 3 L0 12 L18 3 M-18 -4.5 L0 4.5 L18 -4.5 M-9 -7.5 V14.5 M9 -7.5 V14.5"/>' : "";
    return `<g class="task-card ${KINDS[column] || ""}">${ring}<polygon class="face left" points="${faces.left}" fill="${color}"/>
      <polygon class="face right" points="${faces.right}" fill="${color}"/><polygon class="shade" points="${faces.right}"/>
      <polygon class="face top" points="${faces.top}" stroke="${color}"/>${scaffold}${fence}
      <g transform="translate(0 -9) scale(.85)">${sign || ""}</g></g>`;
  }

  function markAt(x, drawing, kind = "") {
    return `<g transform="translate(${x} 34)"><circle class="mark ${kind}" r="7"/>${drawing}</g>`;
  }

  // The marks a task carries, from the local log, under its building.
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
    return `<g transform="translate(0 14) scale(${scale}) translate(0 -14)">${building(item.column, item.yours ? HAND : undefined)}</g>
      ${marks.map(({drawing, kind}, i) => markAt(start + i * 15, drawing, kind)).join("")}`;
  }

  // A crew member is a round badge in its trade's colour under a hard hat, with a small sign of its tool.
  const GLYPHS = {
    worker: '<path class="glyph" d="M-3 3 L2 -2 M0.5 -4 L4 -0.5"/>',
    reviewer: '<path class="glyph" d="M-3 0 L-1 2 L3 -2.5"/>',
    scout: '<path class="glyph" d="M0 -3 L-3 3 M0 -3 L3 3 M0 -3 V3"/>',
    splitter: '<path class="glyph" d="M-4 1.5 H4 M-2 1.5 V-0.5 M0 1.5 V-1.5 M2 1.5 V-0.5"/>',
    inspector: '<circle class="glyph" cx="-0.8" cy="-0.8" r="2.4"/><path class="glyph" d="M1 1 L3.5 3.5"/>',
    queen: '<path class="glyph" d="M-3.5 2 H3.5 M-3.5 -1 H3.5"/>',
  };

  function dot(kind, size = 1) {
    const rim = kind === "queen" ? '<circle class="rim" cy="1" r="11"/>' : "";
    return `<g class="agent ${kind}" transform="scale(${size})">${rim}<circle class="dot" cy="2" r="7.5"/>
      <path class="hat" d="M-7 -4 a7 6 0 0 1 14 0 h2 v2.2 h-18 v-2.2z"/><g transform="translate(0 3)">${GLYPHS[kind] || GLYPHS.worker}</g></g>`;
  }

  function kindOf(phase) {
    if (/^review/.test(phase)) return "reviewer";
    if (/^sizing/.test(phase)) return "splitter";
    return phase === "live check" ? "scout" : "worker";
  }

  // The same ways as the Hive theme's bees, so the cost is the same: one motion per crew, and nothing else moves.
  // A crew walks from the site office to its building and back; the others go round the building they look at.
  function agent(worker, spot, home, index) {
    const kind = kindOf(worker.phase);
    const label = `<title>${esc(worker.task)} · ${esc(tr(worker.phase))}</title>`;
    const run = worker.run_id ? ` class="clickable" data-run="${esc(worker.run_id)}"` : "";
    if (still()) return `<g${run} transform="translate(${spot.x} ${spot.y - 36})">${label}${dot(kind)}</g>`;
    if (kind !== "worker") {
      const round = `M${spot.x - 30} ${spot.y + 4} a30 15 0 1 1 60 0 a30 15 0 1 1 -60 0`;
      return `<g${run}>${label}${dot(kind)}<animateMotion dur="${5 + index}s" repeatCount="indefinite" path="${round}"/></g>`;
    }
    const midY = Math.min(home.y, spot.y) - 70;
    const midX = (home.x + spot.x) / 2;
    const path = `M${home.x} ${home.y} Q${midX} ${midY} ${spot.x} ${spot.y - 30} Q${midX} ${midY + 150} ${home.x} ${home.y}`;
    return `<g${run}>${label}${dot(kind)}<animateMotion dur="${9 + index * 2}s" repeatCount="indefinite" calcMode="linear"
      keyTimes="0;0.4;0.65;1" keyPoints="0;0.5;0.5;1" path="${path}"/></g>`;
  }

  // The inspector looks at a whole project, so it walks round the pad's name, not a building.
  function inspector(looking, projects) {
    const patch = looking && projects.find(p => p.name === looking.project);
    if (!patch) return "";
    const x = patch.x + patch.width / 2, y = nameY(patch) - 22;
    const said = t(looking.judging ? "bazras_judging" : "bazras_looking");
    const run = looking.judging ? ` class="clickable" data-run="${esc(looking.run_id)}"` : "";
    const label = `<title>${esc(looking.project)} · ${esc(said)}</title>`;
    if (still()) return `<g${run} transform="translate(${x} ${y})">${label}${dot("inspector")}</g>${speech(x, y - 22, said)}`;
    const round = `M${x - 60} ${y} a60 22 0 1 1 120 0 a60 22 0 1 1 -120 0`;
    return `<g${run}>${label}${dot("inspector")}<animateMotion dur="7s" repeatCount="indefinite" path="${round}"/></g>${speech(x, y - 30, said)}`;
  }

  // The state chip's picture: the site office, an isometric cabin with the foreman at its door, dimmed and dozing
  // while Kandu sleeps, with a halo while the foreman decides.
  function home(asleep, deciding) {
    const cabin = box(62, 64, 22);
    const windows = [6, 23, 40].map(x => `<polygon class="window" points="${x},${2 - x / 2} ${x + 12},${-4 - x / 2} ${x + 12},${10 - x / 2} ${x},${16 - x / 2}"/>`).join("");
    const naps = asleep ? '<text class="zzz" x="56" y="-102">z</text><text class="zzz" x="70" y="-118">z</text><text class="zzz" x="84" y="-134">z</text>' : "";
    const halo = deciding ? '<circle class="halo" cx="-30" cy="-6" r="34"/><circle class="halo" cx="-30" cy="-6" r="34" style="animation-delay:.9s"/>' : "";
    return `<g class="${asleep ? "asleep" : ""}"><title>${t("hive")}</title><polygon class="office left" points="${cabin.left}"/>
      <polygon class="office right" points="${cabin.right}"/><polygon class="office top" points="${cabin.top}"/>${windows}
      <path class="office-stripe" d="M-62 -5 L0 26 L62 -5"/><g transform="translate(-30 -6)">${dot("queen", 1.8)}</g>${naps}</g>${halo}`;
  }

  function legend(over) {
    const entry = (drawing, label, viewBox, height) => `<span><svg viewBox="${viewBox}" style="height:${height}px" aria-hidden="true">${drawing}</svg>${esc(label)}</span>`;
    const group = (title, entries) => `<div class="legend-group"><b>${t(title)}</b>${entries.join("")}</div>`;
    const kinds = ["Stuck", "Your approval", "Approved", "Needs info", "Needs split", "In review", "In progress", "Ready", "waiting", "Blocked", "Backlog", "Technical debt"];
    const buildings = [...kinds.map(kind => entry(building(kind), tr(kind === "waiting" ? "waiting for machine" : kind), "-27 -26 54 54", 22)),
                       entry(building("Backlog", HAND), t("by_hand_yours"), "-27 -26 54 54", 22)];
    const sizes = Object.keys(SCALES).map(size => entry(task({column: "In progress", mark: {size}}, 0), tr(size), "-30 -36 60 78", 28));
    const mark = (drawing, key, kind) => entry(markAt(0, drawing, kind), t(key), "-9 25 18 18", 13);
    const signs = [mark(MARKS.door, "mark_door"), mark(MARKS.back, "sent_back"), mark(MARKS.slice, "mark_slice"), mark(MARKS.unsized, "mark_unsized"),
                   mark(`<text class="mark-text" y="3.4">${num(3)}</text>`, "mark_questions", "ask"), mark(MARKS.yours, "waits_for_you", "yours")];
    const crews = [["queen", "bee_queen"], ["worker", "bee_worker"], ["reviewer", "bee_reviewer"], ["scout", "bee_scout"], ["splitter", "bee_splitter"], ["inspector", "bee_inspector"]]
      .map(([kind, key]) => entry(dot(kind), t(key), "-13 -13 26 26", 16));
    const red = over  // The legend explains the red only while it shows.
      ? group("legend_projects", [entry('<g class="plot over"><rect class="pad-edge" x="-20" y="-6" width="40" height="15" rx="4"/><rect class="pad" x="-20" y="-9" width="40" height="15" rx="4"/></g>', t("legend_over_limit"), "-24 -12 48 24", 12)]) : "";
    return group("legend_flowers", buildings) + group("legend_sizes", sizes) + group("legend_marks", signs) + group("legend_bees", crews) + red;
  }

  // A project's concrete pad, raised from the site by its edge. A paused one fades behind a barrier; one at its daily
  // token limit is taped off in red.
  function plot(patch, title) {
    const x = patch.x, y = patch.y + 8, w = patch.width, h = patch.height - 6;
    return `<g class="plot${patch.paused ? " off" : ""}${patch.over ? " over" : ""}">${title}<rect class="pad-edge" x="${x}" y="${y + 6}" width="${w}" height="${h}" rx="10"/>
      <rect class="pad" x="${x}" y="${y}" width="${w}" height="${h}" rx="10"/></g>`;
  }

  // The site: bare ground under an isometric grid, one pattern the browser draws once.
  function ground(width, height) {
    return `<defs><pattern id="iso-grid" width="48" height="24" patternUnits="userSpaceOnUse"><path class="grid" d="M0 12 L24 0 L48 12 L24 24z"/></pattern></defs>
      <rect class="site" width="${width}" height="${height}"/><rect class="site-grid" width="${width}" height="${height}" fill="url(#iso-grid)"/>`;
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
    icons: {wake: '<svg class="wake-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 16a8 7 0 0 1 16 0"/><path d="M2.5 16h19v2.5h-19z"/><path d="M10 9.5V7h4v2.5"/></svg>'},
  };
})();
