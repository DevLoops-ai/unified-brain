// The window's own code. Everything it needs from the app goes through
// window.app (see preload.js); it has no other access to the computer.
const $ = id => document.getElementById(id);
const KEYS = ["openrouter_key", "typesafe_key", "licence_key"];
// The four models of the Settings, in the order of their rows.
const MODELS = {
  guard:  "Model of the guard and the checks",
  change: "Model that writes a change",
  test:   "Model that finds and reads the tests",
  answer: "Model that writes an answer",
};
const NOT_SENT = "not sent";      // saved for a model that has no reasoning levels

async function ask(name, arg) {
  const r = await window.app[name](arg);
  if (!r.ok) throw new Error(r.error);
  return r.value;
}

// ── the places ──
const PLACES = ["log", "set", "repo", "idx", "qa", "term", "cov"];
function show(which) {
  for (const k of PLACES) {
    $("s-" + k).classList.toggle("on", k === which);
    $("t-" + k).setAttribute("aria-selected", k === which);
  }
  if (which === "log") toEnd();
  if (which === "idx") loadIndexes();
  if (which === "qa") loadQa();
  if (which === "term") loadTerm();
  if (which === "set") loadModels();
}
for (const k of PLACES) $("t-" + k).onclick = () => show(k);

// ── the state of the guard ──
let now = { running: false, starting: false, note: "", disabledSince: null };
function paint(s) {
  now = s;
  const box = $("state");
  box.className = "state";
  $("go").disabled = false;
  $("go").className = "btn main";
  if (s.disabledSince) {
    box.classList.add("disabled");
    $("st").textContent = "Disabled";
    $("st2").textContent = "Commands run unchecked, in every repository, since "
        + new Date(s.disabledSince).toLocaleTimeString() + ".";
    $("go").textContent = "Turn the guard on";
    $("off").hidden = true;
    return;
  }
  $("off").hidden = false;
  if (s.starting) {
    box.classList.add("starting");
    $("st").textContent = "Starting";
    $("st2").textContent = "Commands are blocked until the guard is ready.";
    $("go").textContent = "Stop"; $("go").className = "btn";
  } else if (s.running) {
    box.classList.add("running");
    $("st").textContent = "Guarding";
    $("st2").textContent = "Every command is checked first, on port " + s.port + ".";
    $("go").textContent = "Stop"; $("go").className = "btn";
  } else {
    $("st").textContent = "Stopped";
    $("st2").textContent = s.note ||
        "Commands are blocked in the repositories that have the hook.";
    $("go").textContent = "Run";
  }
}
$("go").onclick = async () => {
  $("go").disabled = true;
  try {
    if (now.disabledSince) paint(await ask("enable"));
    else if (now.running || now.starting) paint(await ask("stop"));
    else paint(await ask("run"));
  } catch (err) { $("st2").textContent = err.message; }
  $("go").disabled = false;
};
window.app.onStatus(paint);

// disabling takes the exact words, typed
$("off").onclick = () => {
  $("typed").value = ""; $("askerr").textContent = "";
  $("ask").showModal(); $("typed").focus();
};
$("askf").onsubmit = async e => {
  if (e.submitter && e.submitter.value === "cancel") return;
  e.preventDefault();
  try { paint(await ask("disable", $("typed").value)); $("ask").close(); }
  catch (err) { $("askerr").textContent = err.message; }
};

// ── settings ──
function mode() { return document.querySelector("input[name=mode]:checked").value; }
function shown(id, yes) {          // a field of a Custom row, with its caption
  $(id).hidden = !yes;
  document.querySelector(`label[for="${id}"]`).hidden = !yes;
}
function showMode() {
  for (const g of document.querySelectorAll("[data-mode]"))
    g.hidden = g.dataset.mode !== mode();
  for (const id of ["judge_url", "typesafe_key"]) shown(id, $("judge_route").value === "typesafe");
}
for (const r of document.querySelectorAll("input[name=mode]")) r.onchange = showMode;
$("judge_route").onchange = showMode;
// How rogue-mini tests a change: the command fields show only when the
// user gives the command.
const TESTS_NOTE = {
  found: "The test model finds how the tests are run, once for a repository.",
  given: "Nothing is looked for. The command is checked once on two small test files before it is used.",
  none: "Fastest and cheapest. No test is run and nothing checks the change: in the benchmark runs, the later turns repaired changes that failed after turn 1.",
};
function showTests() {
  const given = $("tests_mode").value === "given";
  shown("tests_command", given);
  shown("tests_matches", given);
  $("tests_note").textContent = TESTS_NOTE[$("tests_mode").value];
}
$("tests_mode").onchange = showTests;
function fill(s) {
  document.querySelector(`input[name=mode][value=${s.mode}]`).checked = true;
  for (const k of KEYS) { $(k).value = ""; $(k).placeholder = s[k] || "Not set"; }
  $("port").value = s.port;
  $("judge_route").value = s.judge_route;
  $("judge_url").value = s.judge_url;
  $("tests_mode").value = s.tests_mode;
  $("tests_command").value = s.tests_command;
  $("tests_matches").value = s.tests_matches;
  showTests();
  saved = s;
  paintModels();
  paintCustom();
  showMode();
}
// ── the four models ──
// OpenRouter mode: two drop-downs for each, both filled from OpenRouter's own
// list of models: the models, and for each model the reasoning levels it takes.
// Custom mode: for each a provider (OpenRouter, an own address, or one the
// LiteLLM library knows; that list is read from the library), the model's
// name, and for a provider other than OpenRouter its address, key, reasoning
// level and temperature.
let modelList = null;             // OpenRouter's list; null: not read (yet)
let providerList = null;          // LiteLLM's providers and model names
let saved = { builtIn: {} };      // the settings as the app gave them
function option(value, text) {
  const o = document.createElement("option");
  o.value = value; o.textContent = text;
  return o;
}
function paintModels() {
  for (const who of Object.keys(MODELS)) {
    const box = $(who + "_model"), chosen = saved[who + "_model"] || "";
    const all = [option("", "Built-in: " + saved.builtIn[who].model)];
    if (chosen && !(modelList || []).some(m => m.id === chosen))
      all.push(option(chosen, chosen + (modelList ? " (not in OpenRouter's list)" : "")));
    const groups = new Map();       // one group for each maker, by its name
    for (const m of modelList || []) {
      const maker = m.id.split("/")[0];
      if (!groups.has(maker)) groups.set(maker, []);
      groups.get(maker).push(m);
    }
    for (const maker of [...groups.keys()].sort()) {
      const g = document.createElement("optgroup");
      g.label = maker;
      for (const m of groups.get(maker)) g.append(option(m.id, m.id));
      all.push(g);
    }
    box.replaceChildren(...all);
    box.value = chosen;
    box.onchange = () => paintLevels(who, "");
    paintLevels(who, saved[who + "_reasoning"] || "");
  }
}
// The levels of the OpenRouter model chosen for `who`. `want`: the saved
// level ("" after another model was chosen: the model's own usual level is
// then shown).
function paintLevels(who, want) {
  const box = $(who + "_reasoning"), chosen = $(who + "_model").value;
  const builtIn = chosen === "" ? saved.builtIn[who].level : "";
  const name = l => l === "none" ? "no reasoning" : "reasoning: " + l;
  if (!modelList) {                 // no list: the saved level is kept as it is
    box.replaceChildren(option(want, want === NOT_SENT ? "no reasoning levels"
      : name(want || saved.builtIn[who].level)));
    box.disabled = true;
    return;
  }
  const m = modelList.find(x => x.id === (chosen || saved.builtIn[who].model));
  if (m && !m.reasoning && !builtIn) {
    box.replaceChildren(option(NOT_SENT, "no reasoning levels"));
    box.disabled = true;
    return;
  }
  let levels;
  if (m && m.reasoning) {
    levels = [...m.reasoning.levels];
    if (!m.reasoning.mustReason && !levels.includes("none")) levels.push("none");
  } else {                          // a model the list does not hold: every level the list knows
    levels = [];
    for (const x of modelList)
      for (const l of (x.reasoning ? x.reasoning.levels : []))
        if (!levels.includes(l)) levels.push(l);
    if (!levels.includes("none")) levels.push("none");
  }
  // The built-in level is always offered for the built-in model: it is the
  // one the benchmark runs were made with.
  if (builtIn && !levels.includes(builtIn)) levels.unshift(builtIn);
  box.replaceChildren(...levels.map(l =>
    option(l, name(l) + (l === builtIn ? " (built-in)" : ""))));
  const usual = m && m.reasoning ? m.reasoning.usual : "";
  box.value = levels.includes(want) ? want : builtIn ? builtIn
    : levels.includes(usual) ? usual : levels[0];
  box.disabled = false;
}
// Custom mode: one row.
function showRow(who) {             // OpenRouter rows need no address, key or temperature
  const p = $(who + "_c_provider").value;
  for (const part of ["_c_api", "_c_key", "_c_temperature"])
    shown(who + part, p !== "openrouter");
  $(who + "_c_api").placeholder = p === "own"
    ? "for example http://localhost:11434/v1"
    : "only for a local or an own server";
}
async function loadNames(who) {     // the model names offered while typing
  const p = $(who + "_c_provider").value;
  let names = [];
  if (p === "openrouter") names = (modelList || []).map(m => m.id);
  else if (p === "own") {
    try {
      names = await ask("apiModels", { who, api: $(who + "_c_api").value,
                                       key: $(who + "_c_key").value });
    } catch { /* an address without a list: the name is typed */ }
  } else names = (providerList && providerList.models[p]) || [];
  if ($(who + "_c_provider").value !== p) return;    // another one was chosen meanwhile
  $(who + "_c_models").replaceChildren(...names.map(n => option(n, "")));
}
function paintCustom() {
  for (const who of Object.keys(MODELS)) {
    const box = $(who + "_c_provider"), chosen = saved[who + "_c_provider"];
    const all = [option("openrouter", "OpenRouter"),
                 option("own", "Own address (OpenAI format)")];
    const known = providerList ? providerList.providers.filter(p => p !== "openrouter") : [];
    if (!["openrouter", "own", ...known].includes(chosen)) all.push(option(chosen, chosen));
    if (known.length) {
      const g = document.createElement("optgroup");
      g.label = "Providers of LiteLLM";
      for (const p of known) g.append(option(p, p));
      all.push(g);
    }
    box.replaceChildren(...all);
    box.value = chosen;
    box.onchange = () => { showRow(who); loadNames(who); };
    $(who + "_c_model").value = saved[who + "_c_model"];
    $(who + "_c_api").value = saved[who + "_c_api"];
    $(who + "_c_key").value = "";
    $(who + "_c_key").placeholder = saved[who + "_c_key"] || "empty: none is sent";
    $(who + "_c_reasoning").value = saved[who + "_c_reasoning"];
    $(who + "_c_temperature").value = saved[who + "_c_temperature"];
    $(who + "_c_api").onchange = $(who + "_c_key").onchange = () => loadNames(who);
    showRow(who);
    loadNames(who);
  }
}
// The two lists, read the first time the Settings are opened. The choices
// made meanwhile in the fields are kept.
function typed() {
  const out = {};
  for (const who of Object.keys(MODELS))
    for (const part of ["_model", "_reasoning", "_c_provider", "_c_model", "_c_api",
                        "_c_reasoning", "_c_temperature"])
      out[who + part] = $(who + part).value;
  return out;
}
async function loadModels() {
  const said = [];
  if (!modelList) {
    try {
      const list = await ask("models");
      saved = { ...saved, ...typed() };
      modelList = list;
      paintModels();
    } catch (err) { said.push(err.message + " The saved models and levels are kept."); }
  }
  if (!providerList) {
    try {
      const list = await ask("providers");
      saved = { ...saved, ...typed() };
      providerList = list;
    } catch (err) { said.push(err.message); }
  }
  paintCustom();
  if (modelList) said.unshift(modelList.length + " models read from OpenRouter.");
  if (providerList) said.push(providerList.providers.length + " providers read from LiteLLM.");
  $("modelsaid").textContent = said.join(" ");
}
async function save() {
  const values = { mode: mode(), port: $("port").value,
                   judge_route: $("judge_route").value, judge_url: $("judge_url").value };
  for (const k of KEYS) values[k] = $(k).value;
  for (const k of ["tests_mode", "tests_command", "tests_matches"]) values[k] = $(k).value;
  for (const who of Object.keys(MODELS))
    for (const part of ["_model", "_reasoning", "_c_provider", "_c_model", "_c_api",
                        "_c_key", "_c_reasoning", "_c_temperature"])
      values[who + part] = $(who + part).value;
  const r = await ask("save", values);
  fill(r.settings);
  return r.said;
}
$("f").onsubmit = async e => {
  e.preventDefault();
  $("save").disabled = true; $("result").replaceChildren();
  try { $("said").textContent = await save(); }
  catch (err) { $("said").textContent = "Settings not saved: " + err.message; }
  $("save").disabled = false;
};
$("test").onclick = async () => {
  $("test").disabled = true; $("result").replaceChildren();
  $("said").textContent = "Saving, then calling the judge and the models…";
  try {
    await save();
    const r = await ask("test");
    const line = (ok, text) => {
      const d = document.createElement("div");
      d.className = ok ? "ok" : "no";
      d.textContent = text;
      $("result").append(d);
    };
    line(r.judge.ok, r.judge.ok ? "Judge: its key works."
        : "Judge: its key does not work. " + r.judge.detail);
    for (const who of Object.keys(MODELS))     // one small real call of each model
      if (r[who])
        line(r[who].ok, MODELS[who] + (r[who].ok ? ": works. " : ": does not work. ") + r[who].detail);
    $("said").textContent = "";
  } catch (err) { $("said").textContent = "Test not run: " + err.message; }
  $("test").disabled = false;
};

// ── repo hooks ──
let agents = [];
function showAgent(id) {
  const a = agents.find(x => x.id === id);
  for (const b of $("pick").children)
    b.setAttribute("aria-selected", b.dataset.id === id);
  $("hookfile").textContent = a.file;
  $("hook").textContent = a.text;
  const notes = a.notes.slice();
  if (!a.tested)
    notes.unshift("Written from this agent's documentation. Not yet tried with the agent itself.");
  $("hooknotes").replaceChildren(...notes.map((n, i) => {
    const li = document.createElement("li");
    li.textContent = n;
    if (!a.tested && i === 0) li.className = "untested";
    return li;
  }));
}
function fillAgents(list) {
  agents = list;
  $("pick").replaceChildren(...list.map(a => {
    const b = document.createElement("button");
    b.type = "button"; b.dataset.id = a.id; b.textContent = a.name;
    b.setAttribute("role", "tab");
    b.onclick = () => showAgent(a.id);
    return b;
  }));
  showAgent(list[0].id);
}
$("copy").onclick = async () => {
  await ask("copy", $("hook").textContent);
  $("copied").textContent = "Copied.";
  setTimeout(() => { $("copied").textContent = ""; }, 2500);
};

// ── ingestion ──
// One row for each repository that was ingested. What a row says comes from
// the guard (the state of the index) and from the app (is its ingest running).
const count = n => Number(n).toLocaleString("en-US");
function indexText(r) {
  const s = r.state;
  if (r.busy) {
    if (!s || s.ingest !== "done") return ["work", "Reading the code…"];
    if (s.to_embed)
      return ["work", `Embedding: ${count(s.embedded)} of ${count(s.to_embed)} pieces`];
    return ["work", "Embedding…"];
  }
  if (!s) return ["", "Press Run to see the state of this index."];
  if (s.ready) {
    let far = "The code on disk is at the same commit.";
    if (s.commits_not_in_index === null)
      far = "That commit is not in the repository as it is now.";
    else if (s.commits_not_in_index || s.commits_only_in_index) {
      const parts = [];
      if (s.commits_not_in_index)
        parts.push(`${count(s.commits_not_in_index)} commit(s) on disk are not in the index`);
      if (s.commits_only_in_index)
        parts.push(`${count(s.commits_only_in_index)} commit(s) of the index are not on disk`);
      far = parts.join(", ") + ".";
    }
    const when = s.made_at
        ? " on " + new Date(s.made_at * 1000).toLocaleString() : "";
    return ["ok", `Ready. Made from commit ${s.commit.slice(0, 7)}${when}. ${far}`];
  }
  if (s.embeddings === "failed")
    return ["bad", "The embeddings failed. Check the OpenRouter key in Settings, then ingest again."];
  if (r.error || s.error)
    return ["bad", "The ingest stopped: " + (r.error || s.error)];
  if (s.commit || s.ingest)
    return ["bad", "The ingest stopped before it was finished. Ingest again."];
  return ["", "There is no index. Press Ingest again to make one."];
}
let idxBusy = false;              // an ingest is running: the rows are asked for often
let idxWant = null;               // what the open question is about
function paintIndexes(d) {
  idxBusy = d.rows.some(r => r.busy);
  const can = d.running && d.openrouter && d.hasKey;
  $("idxgo").disabled = !can;
  $("idxwhy").textContent = !d.openrouter
      ? "Ingestion needs the OpenRouter setting. Choose it in Settings."
      : !d.hasKey ? "Save an OpenRouter key in Settings first."
      : !d.running ? "Press Run first: the guard knows where the indexes are." : "";
  $("idxnone").hidden = d.rows.length > 0;
  $("idxrows").replaceChildren(...d.rows.map(r => {
    const [kind, text] = indexText(r);
    const row = document.createElement("div");
    row.className = "idx " + kind;
    const name = document.createElement("b");
    name.textContent = r.repo.split(/[\\/]/).filter(Boolean).pop() || r.repo;
    const where = document.createElement("code");
    where.textContent = r.repo;
    const said = document.createElement("p");
    said.textContent = text;
    const again = document.createElement("button");
    again.className = "btn small"; again.type = "button";
    again.textContent = "Ingest again";
    again.disabled = !can || r.busy;
    // an index that is there is deleted by a new ingest: asked first
    const has = !!(r.state && (r.state.commit || r.state.ingest));
    again.onclick = () => has ? askIndex("ingest", r.repo) : startIngest(r.repo);
    const del = document.createElement("button");
    del.className = "btn small"; del.type = "button";
    del.textContent = r.busy ? "Stop and delete" : "Delete index";
    del.disabled = !d.running;
    del.onclick = () => askIndex("delete", r.repo);
    const acts = document.createElement("div");
    acts.className = "row";
    acts.append(again, del);
    row.append(name, where, said, acts);
    return row;
  }));
}
async function loadIndexes() {
  try { paintIndexes(await ask("indexes")); }
  catch (err) { $("idxsaid").textContent = err.message; }
}
async function startIngest(folder) {
  $("idxsaid").textContent = "";
  try { paintIndexes(await ask("ingest", folder)); $("idxpath").value = ""; }
  catch (err) { $("idxsaid").textContent = err.message; }
}
function askIndex(what, repo) {
  idxWant = { what, repo };
  $("idxerr").textContent = "";
  $("idxh").textContent = what === "delete" ? "Delete the index" : "Ingest again";
  $("idxp").textContent = (what === "delete"
      ? "The index of this repository is deleted. "
      : "The index of this repository is deleted and made again from the code as it is now. ")
      + "Making an index takes time and uses your OpenRouter key. " + repo;
  $("idxdo").textContent = what === "delete" ? "Delete the index" : "Ingest again";
  $("idxask").showModal();
}
$("idxf").onsubmit = async e => {
  if (e.submitter && e.submitter.value === "cancel") return;
  e.preventDefault();
  try {
    paintIndexes(await ask(idxWant.what === "delete" ? "indexDelete" : "ingest",
                           idxWant.repo));
    $("idxask").close();
  } catch (err) { $("idxerr").textContent = err.message; }
};
$("idxgo").onclick = () => startIngest($("idxpath").value);
$("idxpick").onclick = async () => {
  const folder = await ask("chooseFolder");
  if (folder) $("idxpath").value = folder;
};
// while the tab is shown: every 2 seconds during an ingest, else every 10
let idxTick = 0;
setInterval(() => {
  idxTick++;
  if (!$("s-idx").classList.contains("on")) return;
  if (idxBusy || idxTick % 5 === 0) loadIndexes();
}, 2000);
window.app.onIndexes(loadIndexes);
window.app.onStatus(() => { if ($("s-idx").classList.contains("on")) loadIndexes(); });

// ── QA ──
// The engine's own question page, shown in a frame. It asks about one
// repository, chosen in the bar above it.
let qaPort = null;                // the port the frame was loaded from
function paintQa(d) {
  $("qanone").hidden = d.running;
  $("qaframe").hidden = !d.running;
  if (d.repo && document.activeElement !== $("qapath")) $("qapath").value = d.repo;
  if (!d.running) {
    qaPort = null;
    $("qaframe").removeAttribute("src");
    $("qasaid").textContent = "";
    return;
  }
  if (!d.repo) $("qasaid").textContent = "Choose a repository, then press Use this repository.";
  if (qaPort !== d.port) {
    qaPort = d.port;
    $("qaframe").src = `http://127.0.0.1:${d.port}/qa`;
  }
}
async function loadQa() {
  try { paintQa(await ask("qa")); }
  catch (err) { $("qasaid").textContent = err.message; }
}
$("qause").onclick = async () => {
  $("qasaid").textContent = "";
  try {
    paintQa(await ask("qaUse", $("qapath").value));
    $("qasaid").textContent = "Questions are now about this repository.";
  } catch (err) { $("qasaid").textContent = err.message; }
};
$("qapick").onclick = async () => {
  const folder = await ask("chooseFolder");
  if (folder) $("qapath").value = folder;
};
window.app.onStatus(() => { if ($("s-qa").classList.contains("on")) loadQa(); });

// ── rogue-mini ──
// A terminal in the window (xterm.js). rogue-mini runs in it, in the folder
// of the repository named in the bar. The app starts and stops the program
// (terminal.js); this side draws what it prints and passes on what is typed.
let term = null, termFit = null, termOpen = false;
function makeTerm() {
  if (term) return;
  term = new Terminal({
    cursorBlink: true, fontSize: 13, scrollback: 100000,
    fontFamily: getComputedStyle(document.documentElement)
        .getPropertyValue("--mono").trim() || "monospace",
    theme: { background: "#101216" },
  });
  termFit = new FitAddon.FitAddon();
  term.loadAddon(termFit);
  term.open($("term"));
  term.onData(data => window.app.termInput(data));
  term.onResize(({ cols, rows }) => { if (termOpen) window.app.termResize({ cols, rows }); });
  new ResizeObserver(() => {
    if ($("s-term").classList.contains("on") && !$("term").hidden) termFit.fit();
  }).observe($("term"));
}
function paintTerm(d) {
  termOpen = d.open;
  $("termnone").hidden = d.engine || d.open;
  $("term").hidden = !(d.engine || d.open);
  $("termgo").textContent = d.open ? "Stop" : "Start rogue-mini";
  $("termgo").className = d.open ? "btn small" : "btn small main";
  $("termpath").disabled = d.open;
  $("termpick").disabled = d.open;
  if (d.open) $("termpath").value = d.folder;
  else if (!$("termpath").value) $("termpath").value = d.repo || "";
  if (!$("term").hidden) { makeTerm(); termFit.fit(); }
}
async function loadTerm() {
  try {
    paintTerm(await ask("term"));
    if (termOpen) term.focus();
  } catch (err) { $("termsaid").textContent = err.message; }
}
$("termgo").onclick = async () => {
  $("termsaid").textContent = "";
  try {
    if (termOpen) { await ask("termStop"); return; }   // the end is told by onTermExit
    makeTerm();
    termFit.fit();
    term.reset();
    const d = await ask("termStart",
        { folder: $("termpath").value, cols: term.cols, rows: term.rows });
    paintTerm({ ...d, engine: true });
    term.focus();
  } catch (err) { $("termsaid").textContent = err.message; }
};
$("termpick").onclick = async () => {
  const folder = await ask("chooseFolder");
  if (folder) $("termpath").value = folder;
};
window.app.onTermData(data => { if (term) term.write(data); });
window.app.onTermExit(code => {
  termOpen = false;
  loadTerm();
  $("termsaid").textContent = "rogue-mini ended" + (code ? ` (exit code ${code})` : "") + ".";
});
window.app.onStatus(() => { if ($("s-term").classList.contains("on")) loadTerm(); });

// ── the log ──
// One day at a time: its last two hours, or the whole day. Today is live.
// "Allow" and "Deny" show only the decisions of that kind.
const box = $("log");
const SPAN = 2 * 3600 * 1000;
let from = 0, live = true, day = "", whole = false;
const two = n => String(n).padStart(2, "0");
const dayOf = d => `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}`;
const clock = t => { const d = new Date(t); return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`; };
const mb = n => n < 1048576 ? Math.ceil(n / 1024) + " KB"
                            : (n / 1048576).toFixed(1) + " MB";
function atEnd() { return box.scrollHeight - box.scrollTop - box.clientHeight < 40; }
function toEnd() { box.scrollTop = box.scrollHeight; }
function row(r) {
  const text = r.text;
  const d = document.createElement("div");
  d.className = "l";
  d.dataset.t = r.t;
  const time = document.createElement("time");
  time.textContent = clock(r.t);
  // a decision line: "🛡️  rogue: deny `command` · first look … · 2.3s · reason"
  const m = text.match(/^🛡️\s+(\w+): (allow|deny) `(.*?)` · (.*)$/u);
  if (m) {
    d.classList.add(m[2]);
    const chip = document.createElement("span");
    chip.className = "chip"; chip.textContent = m[2] === "allow" ? "Allow" : "Deny";
    const cmd = document.createElement("code"); cmd.textContent = m[3];
    const why = document.createElement("span");
    why.className = "why"; why.textContent = m[4];
    d.append(time, chip, cmd, why);
    return d;
  }
  if (/^(🛡️|🪶)/u.test(text)) d.classList.add("guard");
  else if (/^⚠️/u.test(text)) d.classList.add("warn");
  d.append(time, text);
  return d;
}
function rows(list) {
  const f = document.createDocumentFragment();
  for (const r of list) f.append(row(r));
  return f;
}
function pressed(id) { return $(id).getAttribute("aria-pressed") === "true"; }
function label() {
  const allow = pressed("f-allow"), deny = pressed("f-deny");
  // with a filter on, only the decisions of the chosen kind are shown
  box.classList.toggle("only", allow || deny);
  box.classList.toggle("no-allow", (allow || deny) && !allow);
  box.classList.toggle("no-deny", (allow || deny) && !deny);
  const kind = allow && deny ? ".allow, .deny" : allow ? ".allow"
             : deny ? ".deny" : ".l";
  const n = box.querySelectorAll(kind).length;
  $("shown").textContent = (from ? "from " + clock(from) : "")
      + (live ? ", live" : "") + (allow || deny ? ` · ${n} shown` : "");
  $("empty").hidden = n > 0;
}
function add(list) {               // new lines, while live
  if (!live || !list.length) return;
  const stick = atEnd();
  box.append(rows(list));
  label();
  if (stick) toEnd();
}
window.app.onLog(add);
async function open() {
  const r = await ask("logOpen", { day, whole });
  for (const l of box.querySelectorAll(".l")) l.remove();
  from = r.from; live = r.live;
  box.append(rows(r.rows));
  $("day").value = day || dayOf(new Date());
  $("v-two").setAttribute("aria-pressed", !whole);
  $("v-day").setAttribute("aria-pressed", whole);
  $("empty").textContent = live
      ? "Nothing here yet. Press Run, give your agent a task, and its commands appear here."
      : "Nothing to show for this day.";
  label(); toEnd();
}
$("day").onchange = () => {
  day = $("day").value === dayOf(new Date()) ? "" : $("day").value;
  open();
};
$("v-two").onclick = () => { whole = false; open(); };
$("v-day").onclick = () => { whole = true; open(); };
for (const id of ["f-allow", "f-deny"])
  $(id).onclick = () => { $(id).setAttribute("aria-pressed", !pressed(id)); label(); toEnd(); };
// live on the last two hours: older lines leave the page (not the files)
setInterval(() => {
  if (!live || whole) return;
  const cut = Date.now() - SPAN;
  let dropped = false;
  for (const l of box.querySelectorAll(".l")) {
    if (Number(l.dataset.t) >= cut) break;
    l.remove(); dropped = true;
  }
  if (dropped) { from = cut; label(); }
}, 60000);

// how much is stored, and deleting what is older than a day
async function showStored(s) {
  s = s || await ask("stored");
  $("stored").textContent = `Stored: ${mb(s.db)}`;
}
setInterval(showStored, 30000);
$("del").onclick = () => {
  $("delday").value = dayOf(new Date());
  $("delerr").textContent = "";
  $("delask").showModal();
};
$("delf").onsubmit = async e => {
  if (e.submitter && e.submitter.value === "cancel") return;
  e.preventDefault();
  try {
    const r = await ask("deleteBefore", $("delday").value);
    $("delask").close();
    await open();
    showStored(r.stored);
    $("shown").textContent = r.said;
  } catch (err) { $("delerr").textContent = err.message; }
};

// ── start ──
(async () => {
  paint(await ask("status"));
  fill(await ask("settings"));
  fillAgents(await ask("hooks"));
  await open();
  showStored();
})();
