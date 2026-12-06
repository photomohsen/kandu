// The Hive theme's overview picture: the meadow, a flower for each task, a bee for each agent at work, and the hive.
//
// A theme draws its overview through one interface, OVERVIEW, which Classic new calls (DESIGN §7, theme.py). The page
// loads this file before its own script and calls it only once its words are read, so the drawing may use the page's
// helpers: t, tr, esc, num, still, nameY and speech. Every theme gives:
//   swatch(column)                  the colour of a column, on its badges
//   task(item, index)               a task at (0, 0): item.column, item.mark (size, door, sent_back, slice, questions, yours), item.yours
//   ground(width, height)           what lies under the patches
//   plot(patch, title)              a project's ground: patch.x, y, width, height, paused, over
//   agent(worker, spot, home, index) an agent at work on the task at spot, from home; worker.phase says which
//   inspector(looking, projects)    Bazras at its look on a project, or ""
//   home(asleep, deciding)          the picture of Kandu's state, in the box homeBox
//   homeBox                         that picture's SVG viewBox
//   legend(over)                    what each drawing means; over: some project is at its daily token limit
//   icons.wake                      the icon of Wake the queen
const OVERVIEW = (() => {
  const FLOWERS = {
    "Backlog": {swatch: "#a8a297"},
    "Ready": {swatch: "#8fc46a"},
    "In progress": {swatch: "#5b9bf0", petal: "#5b9bf0"},
    "In review": {swatch: "#b394ea", petal: "#b394ea"},
    "Needs info": {swatch: "#f2a65a", petal: "#f2a65a"},
    "Needs split": {swatch: "#e0689a", petal: "#e0689a"},
    "Blocked": {swatch: "#d9604f"},
    "Stuck": {swatch: "#c43d2f"},
    "Technical debt": {swatch: "#7a8a45"},
    "Done": {swatch: "#c98f00"},
    "waiting": {swatch: "#a8a297"},
    "Your approval": {swatch: "#e8590c", petal: "#f5c518", heart: "#5b3a16"},
    "Approved": {swatch: "#2f8a4e", petal: "#8fd19e", heart: "#2f8a4e"},
  };
  const PETALS = [0, 60, 120, 180, 240, 300];
  const RAYS = [0, 30, 60, 90, 120, 150, 180, 210, 240, 270, 300, 330];
  const CROWN = "M-7 -5 l3.5 4 3.5 -5 3.5 5 3.5 -4 v8 h-14z";
  // An open by-hand task is the user's: a hand in place of the queen's crown, as she never picks it.
  const HAND = '<path class="sign" style="fill:#f08c4a;stroke-width:1.2" transform="translate(0 -6)" d="M-4 4 V-2 a1 1 0 0 1 2 0 V-5 a1 1 0 0 1 2 0 V-6 a1 1 0 0 1 2 0 V-5 a1 1 0 0 1 2 0 V0 l1.6 -1.6 a1 1 0 0 1 1.4 1.4 L2 4.5 Q1 6 -1 6 H-2 Q-4 6 -4 4z"/>';
  const SCALES = {Small: .72, Medium: 1, Large: 1.4};
  const CHECK = '<path class="sign light" d="M-4.5 0 L-1 3.5 L5 -3.5"/>';
  const SIGNS = {
    "Backlog": `<path class="sign" fill="#f5b301" transform="translate(0 -7) scale(.8)" d="${CROWN}"/>`,
    "Ready": '<path class="sign solid" d="M-3 -10 L4 -5.5 L-3 -1z"/>',
    "waiting": '<path class="sign" d="M-3.5 -10 h7 l-7 8 h7z"/>',
    "In progress": '<circle class="sign solid" cx="-3.6" r="1.5"/><circle class="sign solid" r="1.5"/><circle class="sign solid" cx="3.6" r="1.5"/>',
    "In review": '<circle class="sign" cx="-1" cy="-1" r="3.4"/><path class="sign" d="M1.6 1.6 L4.6 4.6"/>',
    "Needs info": '<text class="sign-text" y="5">?</text>',
    "Needs split": '<path class="sign" stroke-dasharray="2 2" d="M0 -6 V6"/><path class="sign" d="M-2.2 -2 L-5 0 L-2.2 2 M2.2 -2 L5 0 L2.2 2"/>',
    "Technical debt": '<path class="sign" style="stroke:#c9ae5a;stroke-width:1.8" d="M-21 -7 L-25 -13 M-7 -16 L-9 -24 M6 -19 L9 -27 M20 -9 L25 -14"/>',
    "Your approval": CHECK,
    "Approved": CHECK,
    "Stuck": '<text class="sign-text" x="-15" y="13.5" style="fill:#c43d2f;font-size:12px">!</text>',
  };
  // Each one sits in a small round mark under the flower.
  const MARKS = {
    door: '<rect class="sign solid" x="-3.6" y="-1" width="7.2" height="5" rx="1"/><path class="sign" d="M-2.1 -1 V-2.2 a2.1 2.1 0 0 1 4.2 0 V-1"/>',
    back: '<path class="sign" d="M3.8 3.4 V.4 a2.2 2.2 0 0 0 -2.2 -2.2 H-3.6 M-1.6 -4 L-3.8 -1.8 L-1.6 .4"/>',
    slice: '<circle class="sign" cx="-1.9" r="2.5"/><circle class="sign" cx="1.9" r="2.5"/>',
    unsized: '<path class="sign" d="M-4.8 -1.8 h9.6 v3.6 h-9.6z M-2.4 -1.8 v1.6 M0 -1.8 v1.6 M2.4 -1.8 v1.6"/>',
    yours: '<text class="mark-text" y="3.4">!</text>',
  };

  function bloom(column, index, sign = SIGNS[column]) {
    const sway = `sway${index % 2 ? " alt" : ""}`;
    if (column === "Blocked" || column === "Stuck") {  // Stuck droops as Blocked does: neither moves on by itself.
      const mark = column === "Stuck" ? sign : '<path class="sign" style="stroke:#c43d2f;stroke-width:2.2" d="M-18 6 l6 6 M-12 6 l-6 6"/>';
      return `<g><path d="M0 34 Q2 10 -13 6" fill="none" stroke="#8a7f66" stroke-width="3"/>
        <circle cx="-15" cy="9" r="6" fill="#9a8f80"/>${mark}<circle cx="-5" cy="33" r="3" fill="#9a8f80"/><circle cx="7" cy="34" r="3" fill="#9a8f80"/></g>`;
    }
    if (column === "Technical debt") {  // Wild grass with dry tips: no flower, and nobody planted it.
      const blade = (x, tip, top, fill) => `<path d="M${x - 4} 34 Q${x + (tip - x) * .3} 12 ${tip} ${top} Q${x + (tip - x) * .75} 14 ${x + 4} 34z" fill="${fill}"/>`;
      return `<g class="${sway}">${blade(-8, -21, -7, "#5d6b34")}${blade(8, 20, -9, "#5d6b34")}${blade(-3, -7, -16, "#6f7f3d")}${blade(3, 6, -19, "#6f7f3d")}
        ${blade(-11, -24, 12, "#7f8c45")}${blade(11, 25, 11, "#7f8c45")}${blade(0, 1, 2, "#8b9650")}${sign}</g>`;
    }
    if (column === "Ready" || column === "waiting" || column === "Backlog") {
      const tip = column === "Ready" ? "#8fc46a" : "#c9c4b6";
      return `<g class="${sway}"><path d="M0 34 V2" stroke="#4f8a3a" stroke-width="3"/><ellipse cx="7" cy="20" rx="7" ry="3" fill="#6da84f"/>
        <ellipse cy="-5" rx="8" ry="12" fill="#6da84f"/><ellipse cy="-6" rx="6" ry="8" fill="${tip}"/>${sign}</g>`;
    }
    const {petal, heart} = FLOWERS[column];
    const stem = '<path d="M0 34 V4" stroke="#4f8a3a" stroke-width="3"/><ellipse cx="7" cy="22" rx="7" ry="3" fill="#6da84f"/>';
    if (heart) {
      const rays = RAYS.map(a => `<ellipse cy="-15" rx="4.2" ry="8" fill="${petal}" stroke="#3a260844" transform="rotate(${a})"/>`).join("");
      const ring = column === "Your approval" ? '<circle class="wait-ring" r="24"/>' : "";
      return `<g class="${sway}">${stem}${ring}${rays}<circle r="10" fill="${heart}"/>${sign}</g>`;
    }
    const petals = PETALS.map(a => `<ellipse cy="-11" rx="6" ry="9" fill="${petal}" transform="rotate(${a})"/>`).join("");
    return `<g class="${sway}">${stem}${petals}<circle r="8.5" fill="#f5b301"/>${sign}</g>`;
  }

  function markAt(x, drawing, kind = "") {
    return `<g transform="translate(${x} 34)"><circle class="mark ${kind}" r="7"/>${drawing}</g>`;
  }

  // The marks a task carries, from the local log, under its flower.
  function marksOf(item) {
    const {size, door, sent_back: back, slice, questions, yours} = item.mark || {};
    return [door && door !== "two-way" ? {key: "door", drawing: MARKS.door} : null, back ? {key: "back", drawing: MARKS.back} : null,
            slice ? {key: "slice", drawing: MARKS.slice} : null,
            size || item.column === "Technical debt" || item.by_hand ? null : {key: "unsized", drawing: MARKS.unsized},
            questions ? {key: "questions", drawing: `<text class="mark-text" y="3.4">${num(questions)}</text>`, kind: "ask"} : null,
            yours ? {key: "yours", drawing: MARKS.yours, kind: "yours"} : null].filter(Boolean);
  }

  function flower(item, index) {
    const scale = SCALES[item.mark?.size] || 1;
    const marks = marksOf(item);
    const start = -(marks.length - 1) * 7.5;
    return `<g class="bloom" transform="translate(0 34) scale(${scale}) translate(0 -34)">${bloom(item.column, index, item.yours ? HAND : undefined)}</g>
      ${marks.map(({drawing, kind}, i) => markAt(start + i * 15, drawing, kind)).join("")}`;
  }


  const BEE_TOOLS = {
    reviewer: '<path class="lens" d="M21 5 l6 7"/><circle class="lens" cx="18" cy="1" r="6"/>',
    scout: '<path class="lens" d="M-12 0 H-24"/><path class="tool" d="M-24 0 v-11 l10 3.5 -10 3.5z"/>',
    splitter: '<rect class="tool" x="-13" y="-15" width="26" height="6" rx="1"/><path class="lens" style="stroke-width:1" d="M-8 -15 v3 M-3 -15 v3 M2 -15 v3 M7 -15 v3"/>',
    inspector: '<rect class="tool" x="15" y="-9" width="10" height="13" rx="1.5"/><path class="lens" style="stroke-width:1" d="M17.5 -5 h5 M17.5 -2 h5 M17.5 1 h3"/>',
  };

  function bee(kind, size = 1) {
    return `<g class="${kind}" transform="scale(${size})">
      <ellipse class="wing" cx="-2" cy="-8" rx="6" ry="8"/><ellipse class="wing low" cx="-2" cy="8" rx="6" ry="8"/>
      <ellipse class="body" rx="12" ry="7"/><rect class="stripe" x="-6" y="-6.6" width="3.4" height="13.2"/><rect class="stripe" x="0" y="-7" width="3.4" height="14"/>
      <circle class="head" cx="11" r="4.5"/>${BEE_TOOLS[kind] || ""}</g>`;
  }



  function beeKind(phase) {
    if (/^review/.test(phase)) return "reviewer";
    if (/^sizing/.test(phase)) return "splitter";
    return phase === "live check" ? "scout" : "worker";
  }

  function flight(worker, kind, spot, hive, index) {
    const label = `<title>${esc(worker.task)} · ${esc(tr(worker.phase))}</title>`;
    const run = worker.run_id ? ` class="clickable" data-run="${esc(worker.run_id)}"` : "";
    if (still()) return `<g${run} transform="translate(${spot.x} ${spot.y - 26})">${label}${bee(kind)}</g>`;
    if (kind !== "worker") {
      const circle = `M${spot.x - 26} ${spot.y} a26 26 0 1 1 52 0 a26 26 0 1 1 -52 0`;
      return `<g${run}>${label}<g class="flying">${bee(kind)}</g><animateMotion dur="${5 + index}s" repeatCount="indefinite" rotate="auto" path="${circle}"/></g>`;
    }
    const midY = Math.min(hive.y, spot.y) - 70;
    const midX = (hive.x + spot.x) / 2;
    const path = `M${hive.x} ${hive.y} Q${midX} ${midY} ${spot.x} ${spot.y - 18} Q${midX} ${midY + 150} ${hive.x} ${hive.y}`;
    return `<g${run}>${label}<g class="flying">${bee(kind)}</g><animateMotion dur="${9 + index * 2}s" repeatCount="indefinite" rotate="auto" calcMode="linear"
      keyTimes="0;0.4;0.65;1" keyPoints="0;0.5;0.5;1" path="${path}"/></g>`;
  }

  // Bazras looks at a whole project, so it circles the patch's name, not a flower.
  function inspectorBee(looking, projects) {
    const patch = looking && projects.find(p => p.name === looking.project);
    if (!patch) return "";
    const x = patch.x + patch.width / 2, y = nameY(patch) - 22;
    const said = t(looking.judging ? "bazras_judging" : "bazras_looking");
    const run = looking.judging ? ` class="clickable" data-run="${esc(looking.run_id)}"` : "";
    const label = `<title>${esc(looking.project)} · ${esc(said)}</title>`;
    if (still()) return `<g${run} transform="translate(${x} ${y})">${label}${bee("inspector")}</g>${speech(x, y - 22, said)}`;
    const circle = `M${x - 60} ${y} a60 22 0 1 1 120 0 a60 22 0 1 1 -120 0`;
    return `<g${run}>${label}<g class="flying">${bee("inspector")}</g><animateMotion dur="7s" repeatCount="indefinite" rotate="auto" path="${circle}"/></g>${speech(x, y - 30, said)}`;
  }

  function hive(x, y, asleep, queenRun) {
    const widths = [52, 88, 112, 124, 124];
    const bands = widths.map((w, i) => `<rect class="band" x="${-w / 2}" y="${-96 + i * 25}" width="${w}" height="27" rx="13"/>`).join("");
    const naps = asleep ? `<text class="zzz" x="56" y="-92">z</text><text class="zzz two" x="70" y="-108">z</text><text class="zzz three" x="84" y="-124">z</text>` : "";
    return `<g class="${asleep ? "asleep" : ""}" transform="translate(${x} ${y})"><title>${t("hive")}</title>${bands}<path class="door" d="M-16 29 a16 16 0 0 1 32 0z"/>
      <g${queenRun ? ` class="clickable" data-run="${esc(queenRun)}"` : ""} transform="translate(0 -44) rotate(-90)">${queenRun ? '<circle class="halo" r="38"/><circle class="halo" r="38" style="animation-delay:.9s"/>' : ""}${queenRun ? `<g class="flying">${bee("queen", 1.5)}</g>` : bee("queen", 1.5)}</g>
      <path d="M-10 -80 l5 8 5 -8 5 8 5 -8 v12 h-20z" fill="#f5b301" stroke="#3a2608"/>${naps}${queenRun ? speech(0, -112, t("queen_deciding")) : ""}</g>`;
  }

  function legend(over) {
    const entry = (drawing, label, box, height) => `<span><svg viewBox="${box}" style="height:${height}px" aria-hidden="true">${drawing}</svg>${esc(label)}</span>`;
    const group = (title, entries) => `<div class="legend-group"><b>${t(title)}</b>${entries.join("")}</div>`;
    const kinds = ["Stuck", "Your approval", "Approved", "Needs info", "Needs split", "In review", "In progress", "Ready", "waiting", "Blocked", "Backlog", "Technical debt"];
    const flowers = [...kinds.map(kind => entry(bloom(kind, 0), tr(kind === "waiting" ? "waiting for machine" : kind), "-28 -28 56 66", 24)),
                     entry(bloom("Backlog", 0, HAND), t("by_hand_yours"), "-28 -28 56 66", 24)];
    const sizes = Object.keys(SCALES).map(size => entry(flower({column: "In progress", mark: {size}}, 0), tr(size), "-34 -46 68 84", 28));
    const mark = (drawing, key, kind) => entry(markAt(0, drawing, kind), t(key), "-9 25 18 18", 13);
    const signs = [mark(MARKS.door, "mark_door"), mark(MARKS.back, "sent_back"), mark(MARKS.slice, "mark_slice"), mark(MARKS.unsized, "mark_unsized"),
                   mark(`<text class="mark-text" y="3.4">${num(3)}</text>`, "mark_questions", "ask"), mark(MARKS.yours, "waits_for_you", "yours")];
    const queen = `${bee("queen")}<path transform="translate(11 -9)" fill="#f5b301" stroke="#3a2608" d="${CROWN}"/>`;
    const bees = [[queen, "bee_queen"], [bee("worker"), "bee_worker"], [bee("reviewer"), "bee_reviewer"], [bee("scout"), "bee_scout"], [bee("splitter"), "bee_splitter"], [bee("inspector"), "bee_inspector"]]
      .map(([drawing, key]) => entry(drawing, t(key), "-28 -20 58 40", 16));
    const red = over  // The legend explains the red only while it shows.
      ? group("legend_projects", [entry('<ellipse class="soil over" rx="21" ry="9"/>', t("legend_over_limit"), "-24 -12 48 24", 12)]) : "";
    return group("legend_flowers", flowers) + group("legend_sizes", sizes) + group("legend_marks", signs) + group("legend_bees", bees) + red;
  }

  // The state chip's picture: the hive, asleep or awake, with a halo while the queen decides.
  function home(asleep, deciding) {
    const queen = deciding ? '<circle class="halo" cy="-44" r="38"/><circle class="halo" cy="-44" r="38" style="animation-delay:.9s"/>' : "";
    return `${hive(0, 0, asleep, null)}${queen}`;
  }

  // A project's patch of soil.
  function plot(patch, title) {
    return `<ellipse class="soil${patch.paused ? " off" : ""}${patch.over ? " over" : ""}" cx="${patch.x + patch.width / 2}" cy="${patch.y + patch.height / 2 + 8}" rx="${patch.width / 2}" ry="${patch.height / 2}">${title}</ellipse>`;
  }

  // The sky and two hills.
  function ground(width, height) {
    return `<defs><linearGradient id="sky" x2="0" y2="1"><stop class="sky-top" offset="0"/><stop class="sky-low" offset="1"/></linearGradient></defs>
    <rect width="${width}" height="${height}" fill="url(#sky)"/>
    <path class="hill far" d="M0 26 Q${width * .3} 6 ${width * .6} 24 T${width} 18 V${height} H0z"/>
    <path class="hill" d="M0 40 Q${width * .4} 18 ${width} 38 V${height} H0z"/>`;
  }

  return {
    swatch: column => FLOWERS[column]?.swatch || "#a8a297",
    task: flower,
    ground,
    plot,
    agent: (worker, spot, home, index) => flight(worker, beeKind(worker.phase), spot, home, index),
    inspector: inspectorBee,
    home,
    homeBox: "-100 -150 200 205",
    legend,
    icons: {wake: '<svg class="crown" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8.5l4.6 3.9L12 5l4.4 7.4L21 8.5 19.2 19H4.8z"/></svg>'},
  };
})();
