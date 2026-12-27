// rogue-protector: the window. It starts and stops the engine (the guard,
// in Python), keeps the settings file, and shows the log.
//
// Everything is kept in one folder in the user's home: ~/.rogue-protector
//   settings.json  the way, the keys, the port (readable by this user only)
//   log.txt        every line the engine prints (written by the engine)
//   state.json     exists only while the guard is disabled by the user
//   guard.db       the task record and the judged commands (the engine's)
const { app, BrowserWindow, ipcMain, clipboard, dialog } = require("electron");
const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const terminal = require("./terminal");

const HOME = path.join(os.homedir(), ".rogue-protector");
const SETTINGS = path.join(HOME, "settings.json");
const STATE = path.join(HOME, "state.json");
const DISABLED_LOG = path.join(HOME, "disabled.txt");  // kept when the log is deleted
const DB = path.join(HOME, "guard.db");         // the log and the tasks (SQLite)
const REPOS = path.join(HOME, "repos.json");    // the repositories that were ingested
const QA = path.join(HOME, "qa.json");          // the repository the QA tab asks about
const KEYS = ["openrouter_key", "typesafe_key", "isoquant_key", "licence_key"];
// Settings has two modes. "openrouter": one key, and for each model a model
// of OpenRouter and its reasoning level. "custom": each model at the provider
// its row names. The four models, as the messages name them:
const WHO = { guard: "the model of the guard and the checks",
              change: "the model that writes a change",
              test: "the model that finds and reads the tests",
              answer: "the model that writes an answer" };
// What a row is when nothing is chosen for it: the models, reasoning levels
// and temperatures of the benchmark runs. The engine and rogue-mini have the
// same ones built in; here they fill the fields of the Settings.
const BUILT_IN = {
  guard:  { model: "deepseek/deepseek-v4.1-flash", level: "none", temperature: "0" },
  change: { model: "anthropic/claude-opus-5.5", level: "xhigh", temperature: "0.2" },
  test:   { model: "deepseek/deepseek-v4.1-flash-1017", level: "high", temperature: "0.2" },
  answer: { model: "deepseek/deepseek-v4.1-flash", level: "none", temperature: "0.2" },
};
const TYPESAFE_JUDGE = "https://api.typesafe.ai/v1/systemone";
// OpenRouter mode: <who>_model ("" = the built-in one) and <who>_reasoning.
const OR_PARTS = ["_model", "_reasoning"];
// Custom mode: the provider ("openrouter", "own" = an own address in the
// OpenAI format, or a provider LiteLLM knows by that name), the model, the
// address, the reasoning level and the temperature; and the key, a secret.
const C_PARTS = ["_c_provider", "_c_model", "_c_api", "_c_reasoning", "_c_temperature"];
const DISABLE_WORDS = "DISABLE rogue-protector";
const HOUR = 3600 * 1000;
const SPAN = 2 * HOUR;            // the stretch of the log shown at a time

let win = null;
let engine = null;                // the running engine, or null
let running = false;              // the engine answers
let starting = false;
let note = "";                    // why it is not running, when there is a reason
let follow = null;                // while live: { last: id of the newest line shown }
let logDb = null;                 // the database, opened when first needed

// ── where things are ───────────────────────────────────────────────────────
// In the packaged app the engine and the hook are compiled programs inside
// the app. While developing, they are the Python files one folder up, run
// with the Python of that folder's .venv.
const REPO = path.join(__dirname, "..");
const WIN = process.platform === "win32";

function devPython() {
  const p = WIN ? path.join(REPO, ".venv", "Scripts", "python.exe")
                : path.join(REPO, ".venv", "bin", "python");
  return fs.existsSync(p) ? p : (WIN ? "python" : "python3");
}
function engineCommand() {
  if (app.isPackaged) {
    const exe = "rogue-protector-engine" + (WIN ? ".exe" : "");
    return [path.join(process.resourcesPath, "engine", exe), []];
  }
  return [devPython(), [path.join(REPO, "codebase_qa_service.py")]];
}
function hookCommand() {
  if (app.isPackaged) {
    const exe = "rogue-protector-hook" + (WIN ? ".exe" : "");
    return `"${path.join(process.resourcesPath, "engine", exe)}"`;
  }
  return `"${devPython()}" "${path.join(REPO, "cursor_guard.py")}"`;
}

// ── settings ───────────────────────────────────────────────────────────────
function readSettings() {
  let s;
  try { s = JSON.parse(fs.readFileSync(SETTINGS, "utf8")); }
  catch { return {}; }
  return s && typeof s === "object" ? withMode(s) : {};
}
// A settings file from before the two modes had a "way". OpenRouter: that is
// the OpenRouter mode. TypeSafe + Isoquant: that is Custom, with the judge at
// TypeSafe's own address and Isoquant's model, as that way had it built in,
// for the guard and for the answer. The file itself changes at the next Save;
// until then the engine reads it the old way, with the same result.
function withMode(s) {
  if (s.mode === "openrouter" || s.mode === "custom") return s;
  if (s.way !== "typesafe") return { ...s, mode: "openrouter" };
  const out = { ...s, mode: "custom", judge_route: "typesafe" };
  for (const w of ["guard", "answer"]) {
    out[w + "_c_provider"] = "own";
    out[w + "_c_api"] = "https://api.isoquant.ai/v1";
    out[w + "_c_model"] = "deepseek-v4.1-flash-1017-fast";
    out[w + "_c_key"] = s.isoquant_key || "";
    out[w + "_c_reasoning"] = "none";
    out[w + "_c_temperature"] = BUILT_IN[w].temperature;
  }
  return out;
}
// Where the judge is called: read by the engine once, when it starts.
function judgeOf(s) {
  return s.mode === "custom" && s.judge_route === "typesafe"
      ? "typesafe " + (s.judge_url || TYPESAFE_JUDGE) : "openrouter";
}
function port() {
  const p = parseInt(readSettings().port, 10);
  return p > 0 && p < 65536 ? p : 8000;
}
function masked(key) {
  if (!key) return "";
  return "•".repeat(8) + (key.length > 8 ? key.slice(-4) : "");
}
function settingsForWindow() {
  const s = readSettings();
  const out = { mode: s.mode || "openrouter", port: port(), builtIn: BUILT_IN,
                judge_route: s.judge_route === "typesafe" ? "typesafe" : "openrouter",
                judge_url: s.judge_url || "",
                // how rogue-mini tests a change: "found", "given" or "none"
                tests_mode: ["given", "none"].includes(s.tests_mode) ? s.tests_mode : "found",
                tests_command: s.tests_command || "", tests_matches: s.tests_matches || "" };
  for (const k of KEYS) out[k] = masked(s[k] || "");
  for (const w of Object.keys(WHO)) {
    for (const part of OR_PARTS) out[w + part] = s[w + part] || "";
    // A Custom row that was never saved starts as the example: the built-in
    // model on OpenRouter, with its level and temperature written out.
    const fresh = !((w + "_c_provider") in s);
    out[w + "_c_provider"] = fresh ? "openrouter" : s[w + "_c_provider"] || "openrouter";
    out[w + "_c_model"] = fresh ? BUILT_IN[w].model : s[w + "_c_model"] || "";
    out[w + "_c_api"] = s[w + "_c_api"] || "";
    out[w + "_c_reasoning"] = fresh ? BUILT_IN[w].level : s[w + "_c_reasoning"] || "";
    out[w + "_c_temperature"] = (w + "_c_temperature") in s
        ? String(s[w + "_c_temperature"]) : BUILT_IN[w].temperature;
    out[w + "_c_key"] = masked(s[w + "_c_key"] || "");
  }
  return out;
}
// OpenRouter's own list of models, read once each time the app is started.
// It is public: no key is sent. For each model it also says which reasoning
// levels the model takes (its "reasoning" entry; a model without one has no
// reasoning levels).
let modelList = null;
async function models() {
  if (modelList) return modelList;
  const out = [];
  let url = "https://openrouter.ai/api/v1/models";
  while (url) {
    let res;
    try { res = await fetch(url); }
    catch (e) { throw new Error("OpenRouter's list of models could not be read: " + e.message); }
    if (!res.ok)
      throw new Error("OpenRouter's list of models could not be read (HTTP " + res.status + ").");
    const page = await res.json();
    for (const m of page.data || []) {
      const r = m.reasoning;
      out.push({ id: m.id, name: m.name || "", reasoning: r ? {
        levels: Array.isArray(r.supported_efforts) ? r.supported_efforts : [],
        usual: r.default_effort || "", mustReason: r.mandatory === true } : null });
    }
    const next = (page.links || {}).next;
    url = next ? new URL(next, url).href : null;
  }
  modelList = out;
  return out;
}
// An own address as it is saved (no "/" and no "/chat/completions" at its
// end), and the names of the models that address lists, when it lists any.
function apiBase(address) {
  return String(address || "").trim().replace(/\/+$/, "")
      .replace(/\/chat\/completions$/, "").replace(/\/+$/, "");
}
async function apiModels({ who, api, key }) {
  if (!(who in WHO)) throw new Error("Unknown model.");
  const base = apiBase(api);
  if (!/^https?:\/\//.test(base)) return [];
  const k = String(key || "").trim() || readSettings()[who + "_c_key"] || "";
  const res = await fetch(base + "/models",
      { headers: k ? { Authorization: "Bearer " + k } : {},
        signal: AbortSignal.timeout(15000) });
  if (!res.ok) throw new Error("HTTP " + res.status);
  const page = await res.json();
  return (Array.isArray(page.data) ? page.data : [])
      .map(m => m && m.id).filter(id => typeof id === "string");
}
// The providers the calling library (LiteLLM) knows by name, and the model
// names it lists for them: read from the library itself (app_page.providers),
// once each time the app is started. With the engine running it is asked;
// before that, the same Python that runs it is.
let providerList = null;
async function providers() {
  if (providerList) return providerList;
  if (running) providerList = await call("GET", "/app/providers");
  else if (app.isPackaged)
    throw new Error("The list of providers is read from the guard: press Run once.");
  else providerList = await new Promise((resolve, reject) => {
    let text = "";
    const child = spawn(devPython(),
        ["-c", "import json, app_page; print(json.dumps(app_page.providers()))"],
        { cwd: REPO, env: { ...process.env, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" } });
    child.stdout.on("data", d => { text += d; });
    child.on("error", e => reject(new Error("The list of providers could not be read: " + e.message)));
    child.on("close", () => {
      try { resolve(JSON.parse(text.trim().split("\n").pop())); }
      catch { reject(new Error("The list of providers could not be read.")); }
    });
  });
  return providerList;
}
// One small real call of rogue-mini's two models, made by rogue-mini's own
// code (rp_agent/try_model.py), with the saved settings.
function tryMiniModels() {
  return new Promise(resolve => {
    if (app.isPackaged) return resolve({});   // rogue-mini is not part of the packaged app yet
    let text = "";
    const child = spawn(devPython(), ["-m", "rp_agent.try_model"],
        { env: { ...process.env, PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" } });
    child.stdout.on("data", d => { text += d; });
    const none = why => {
      const d = { ok: false, detail: "rogue-mini's test could not be run: " + why };
      resolve({ change: d, test: d });
    };
    child.on("error", e => none(e.message));
    child.on("close", () => {
      try { resolve(JSON.parse(text.trim().split("\n").pop())); }
      catch { none("it gave no result. Is rogue-mini installed (pip install -e rogue-mini)?"); }
    });
  });
}
async function saveSettings(values) {
  if (!["openrouter", "custom"].includes(values.mode))
    throw new Error("Choose OpenRouter or Custom.");
  const p = parseInt(values.port, 10);
  if (!(p > 0 && p < 65536)) throw new Error("The port is a number from 1 to 65535.");
  const old = readSettings();
  const s = { ...old, mode: values.mode, port: p };
  s.judge_route = values.judge_route === "typesafe" ? "typesafe" : "openrouter";
  s.judge_url = String(values.judge_url || "").trim().replace(/\/+$/, "");
  s.tests_mode = ["given", "none"].includes(values.tests_mode) ? values.tests_mode : "found";
  s.tests_command = String(values.tests_command || "").trim();
  s.tests_matches = String(values.tests_matches || "").trim();
  if (s.tests_mode === "given") {
    if (!s.tests_command.includes("{files}"))
      throw new Error("Test command: write {files} in it where the test files go, for example: pytest -q {files}");
    if (!s.tests_matches)
      throw new Error("Test files: give the pattern of the test files this command is for, for example: ^tests/.*test_.*\\.py$");
  }
  for (const k of KEYS) {            // an empty field keeps the saved key
    const v = (values[k] || "").trim();
    if (v) s[k] = v; else if (!(k in s)) s[k] = "";
  }
  const custom = s.mode === "custom";
  if (custom && s.judge_route === "typesafe" && s.judge_url
      && !/^https?:\/\//.test(s.judge_url))
    throw new Error("The address of TypeSafe's API starts with http:// or https://.");
  for (const w of Object.keys(WHO)) {
    for (const part of OR_PARTS)
      if ((w + part) in values) s[w + part] = String(values[w + part] || "").trim();
    for (const part of C_PARTS) if ((w + part) in values) {
      const v = String(values[w + part] || "").trim();
      s[w + part] = part === "_c_api" ? apiBase(v) : v;
    }
    const key = String(values[w + "_c_key"] || "").trim();
    if (key) s[w + "_c_key"] = key;  // an empty field keeps the saved key
    if (!s[w + "_c_provider"]) s[w + "_c_provider"] = "openrouter";
    const t = String(s[w + "_c_temperature"] ?? "").replace(",", ".");
    if (custom && t !== "" && !(Number(t) >= 0))
      throw new Error(`Temperature for ${WHO[w]}: a number, 0 or more, or empty.`);
    s[w + "_c_temperature"] = t === "" || !(Number(t) >= 0) ? "" : String(Number(t));
    if (custom && s[w + "_c_provider"] !== "openrouter") {
      if (s[w + "_c_provider"] === "own" && !/^https?:\/\//.test(s[w + "_c_api"] || ""))
        throw new Error(`Own address for ${WHO[w]}: give the address, starting with http:// or https://.`);
      if (s[w + "_c_api"] && !/^https?:\/\//.test(s[w + "_c_api"]))
        throw new Error(`The address for ${WHO[w]} starts with http:// or https://.`);
      if (!s[w + "_c_model"])
        throw new Error(`Give the model's name for ${WHO[w]}.`);
    }
  }
  // "way" is what the files before the two modes had: kept in step, for the
  // engine's own old settings page.
  s.way = custom && s.judge_route === "typesafe" ? "typesafe" : "openrouter";
  fs.mkdirSync(HOME, { recursive: true });
  const tmp = SETTINGS + ".tmp";
  fs.writeFileSync(tmp, JSON.stringify(s, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, SETTINGS);
  let said = "Settings saved.";
  if (running) {
    if (old.port && p !== parseInt(old.port, 10))
      said = "Settings saved. The new port is used after Stop and Run.";
    else if (judgeOf(old) !== judgeOf(s))
      said = "Settings saved. The judge's new route is used after Stop and Run.";
    else {
      await call("POST", "/app/reload");
      said = "Settings saved. They are in use now.";
    }
  }
  return { said, settings: settingsForWindow() };
}

// ── the engine ─────────────────────────────────────────────────────────────
async function call(method, pathname, onPort, waitMs) {
  // waitMs: give up when no answer came in that time (else wait for it)
  const res = await fetch(`http://127.0.0.1:${onPort || engine.port}${pathname}`,
      { method, signal: waitMs ? AbortSignal.timeout(waitMs) : undefined });
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.json();
}
function disabledSince() {
  try { return JSON.parse(fs.readFileSync(STATE, "utf8")).since || null; }
  catch { return null; }
}
function status() {
  return { running, starting, note, port: engine ? engine.port : port(),
           disabledSince: disabledSince() };
}
function tell() {
  if (win && !win.isDestroyed()) win.webContents.send("status", status());
}
// ── the database ───────────────────────────────────────────────────────────
// The engine keeps its tasks in guard.db and writes every line it prints to
// the table log_lines there. The window reads, follows and deletes in the
// same file (SQLite lets both work on it at the same time).
function db() {
  if (!logDb) {
    const { DatabaseSync } = require("node:sqlite");
    fs.mkdirSync(HOME, { recursive: true });
    logDb = new DatabaseSync(DB);
    logDb.exec(`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;
      CREATE TABLE IF NOT EXISTS log_lines (
        id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL NOT NULL,
        kind TEXT NOT NULL, text TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS log_lines_t ON log_lines (t);`);
  }
  return logDb;
}
function writeLog(line) {
  try {
    db().prepare("INSERT INTO log_lines (t, kind, text) VALUES (?, '', ?)")
        .run(Date.now() / 1000, line);
  } catch { /* the log must never stop the app */ }
}

async function run() {
  if (engine) return status();
  fs.mkdirSync(HOME, { recursive: true });
  const [cmd, args] = engineCommand();
  const usePort = port();
  let errors = "";
  const child = spawn(cmd, args, {
    cwd: app.isPackaged ? HOME : REPO,
    env: { ...process.env, PORT: String(usePort),
           PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" },
    stdio: ["ignore", "ignore", "pipe"],   // its lines go to log.txt itself
    windowsHide: true,
  });
  child.port = usePort;
  engine = child; starting = true; running = false; note = "";
  tell();
  child.stderr.on("data", d => { errors = (errors + d).slice(-4000); });
  child.on("error", e => { errors += String(e.message); });
  child.on("close", code => {
    if (engine !== child) return;
    engine = null;
    const wasWanted = running || starting;
    running = false; starting = false;
    if (wasWanted && code !== 0 && code !== null) {
      const lines = errors.trim().split("\n");
      note = /address already in use|10048/i.test(errors)
        ? `Port ${usePort} is already used by another program. ` +
          "Choose another port in Settings."
        : "The guard stopped by itself: " + (lines[lines.length - 1] || "no message");
      writeLog("⚠️  " + note);
    }
    tell();
  });
  // "Guarding" is shown only after the engine itself has answered. Until
  // then the state is "Starting" (commands are blocked), for as long as the
  // engine's process lives; if it ends, the close handler above says why.
  let ready = false;
  while (engine === child && !ready) {
    try { await call("GET", "/health", usePort, 10000); ready = true; }
    catch { await new Promise(r => setTimeout(r, 500)); }
  }
  if (engine === child && ready) { starting = false; running = true; tell(); }
  return status();
}
// While "Guarding" is shown, the engine is asked every five seconds whether
// it still answers (it gets ten seconds to do so). Three times in a row
// without an answer: it is stopped
// and the window says so, so "Guarding" is never shown over a guard that
// does not work. (The hook blocks commands in that case anyway.)
let unanswered = 0, asking = false;
setInterval(async () => {
  const child = engine;
  if (!child || !running) { unanswered = 0; return; }
  if (asking) return;                    // the last question is still open
  asking = true;
  try { await call("GET", "/health", child.port, 10000); unanswered = 0; }
  catch { unanswered++; }
  asking = false;
  if (unanswered < 3 || engine !== child) return;
  unanswered = 0;
  engine = null; running = false; starting = false;
  note = "The guard stopped answering and was stopped. Commands are " +
         "blocked. Press Run to start it again.";
  child.kill();
  writeLog("⚠️  " + note);
  tell();
}, 5000);
function stop() {
  if (engine) {
    const child = engine;
    running = false; starting = false; note = "";
    engine = null;
    child.kill();
    writeLog("🛡️  the guard was stopped: commands are blocked until Run");
  }
  tell();
  return status();
}
function disable(typed) {
  if (typed !== DISABLE_WORDS)
    throw new Error(`Type exactly: ${DISABLE_WORDS}`);
  const since = new Date().toISOString();
  fs.mkdirSync(HOME, { recursive: true });
  fs.writeFileSync(STATE, JSON.stringify({ disabled: true, since }));
  writeLog(`⚠️  the guard was DISABLED by the user at ${since}: ` +
    "commands run unchecked");
fs.appendFileSync(DISABLED_LOG, `${since} disabled by the user\n`);
tell();
return status();
}
function enable() {
  if (disabledSince()) {
    fs.rmSync(STATE, { force: true });
    const at = new Date().toISOString();
    writeLog(`🛡️  the guard was turned on again at ${at}`);
    fs.appendFileSync(DISABLED_LOG, `${at} turned on again\n`);
  }
  tell();
  return status();
}

// ── the log ────────────────────────────────────────────────────────────────
// The window gets rows { t: time in ms, text }.
const asRows = list => list.map(r => ({ t: r.t * 1000, text: r.text }));
// what: { day: "2026-11-27" or "" for today, whole: true for the whole day }.
// Today is live: new lines follow. Not the whole day = the last two hours
// (of another day: the last two hours that day has lines in).
function logOpen(what) {
  const now = new Date();
  const pad = n => String(n).padStart(2, "0");
  const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  const day = (what && what.day) || today;
  const whole = !!(what && what.whole);
  const [y, m, d] = day.split("-").map(Number);
  const dayStart = new Date(y, m - 1, d).getTime();
  const dayEnd = new Date(y, m - 1, d + 1).getTime();
  // the newest line there is now: shown up to it, followed after it
  const last = db().prepare("SELECT max(id) AS id FROM log_lines").get().id || 0;
  let from, to;
  if (day === today) {
    follow = { last };
    to = now.getTime() + 1000;
    from = whole ? dayStart : to - SPAN;
  } else {
    follow = null;
    const newest = db().prepare(
        "SELECT max(t) AS t FROM log_lines WHERE t >= ? AND t < ?")
        .get(dayStart / 1000, dayEnd / 1000).t;
    if (newest === null) return { rows: [], from: 0, live: false };
    const hour = new Date(newest * 1000);
    hour.setMinutes(0, 0, 0);
    to = whole ? dayEnd : hour.getTime() + HOUR;
    from = whole ? dayStart : to - SPAN;
  }
  const rows = db().prepare(
      "SELECT t, text FROM log_lines WHERE t >= ? AND t < ? AND id <= ? ORDER BY id")
      .all(from / 1000, to / 1000, last);
  return { rows: asRows(rows), from, live: !!follow };
}
function followLog() {
  setInterval(() => {
    if (!follow || !win || win.isDestroyed()) return;
    let rows;
    try {
      rows = db().prepare(
          "SELECT id, t, text FROM log_lines WHERE id > ? ORDER BY id")
          .all(follow.last);
    } catch { return; }                    // busy for a moment: next second
    if (!rows.length) return;
    follow.last = rows[rows.length - 1].id;
    win.webContents.send("log", asRows(rows));
  }, 1000);
}
// how much is stored: the database file with its side files
function stored() {
  const size = f => { try { return fs.statSync(f).size; } catch { return 0; } };
  return { db: ["", "-wal", "-shm"].reduce((n, e) => n + size(DB + e), 0) };
}
// Delete everything from before a day ("2026-11-27"): the log lines, and
// the tasks of the conversations that were last used before it. Then the
// file is shrunk. Works whether the guard runs or not.
function deleteBefore(day) {
  if (!/^\d{4}-\d\d-\d\d$/.test(day)) throw new Error("Choose a day.");
  const [y, m, d] = day.split("-").map(Number);
  const cut = new Date(y, m - 1, d).getTime() / 1000;
  const lines = db().prepare("DELETE FROM log_lines WHERE t < ?").run(cut).changes;
  // the engine's own tables are there once it has run
  const has = name => !!db().prepare(
      "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?").get(name);
  if (has("lists") && has("zsets")) {
    // tasks: those of conversations last used before the day, and those
    // from before the times were kept (no time = old)
    db().prepare(`DELETE FROM lists WHERE key LIKE 'guard:task:%' AND key NOT IN (
        SELECT 'guard:task:' || CAST(member AS TEXT) FROM zsets
        WHERE key = 'guard:conversations' AND score >= ?)`).run(cut);
    db().prepare("DELETE FROM zsets WHERE key = 'guard:conversations' AND score < ?")
        .run(cut);
    // the judged commands used to be kept a second time; no longer
    db().prepare("DELETE FROM lists WHERE key = 'guard:log'").run();
  }
  // what the earlier versions wrote as text files
  fs.rmSync(path.join(HOME, "logs"), { recursive: true, force: true });
  fs.rmSync(path.join(HOME, "log.txt"), { force: true });
  fs.rmSync(path.join(HOME, "cleanup.json"), { force: true });
  let shrunk = "";
  try {
    db().exec("PRAGMA wal_checkpoint(TRUNCATE); VACUUM; PRAGMA wal_checkpoint(TRUNCATE);");
  } catch {
    shrunk = " The file is made smaller at the next delete: the guard was using it.";
  }
  writeLog(`🛡️  the user deleted the log from before ${day}: ${lines} line(s)`);
  return { said: `Deleted ${lines} line(s).${shrunk}`, stored: stored() };
}

// ── the indexes ────────────────────────────────────────────────────────────
// An index is made by the ingest (next_claude.py), started here as its own
// process, one for a repository at a time. Where the index of a repository
// is, and what state it is in, is asked from the engine (/api/guard/index):
// there is one source for it. So the guard has to run for all of this.
const ingests = new Map();        // repository -> { child, error }
const held = new Set();           // repositories whose index file is being deleted

function ingestCommand(repo, file) {
  if (app.isPackaged)
    throw new Error("Ingestion is not in the packaged app yet.");
  return [devPython(), [path.join(REPO, "next_claude.py"), repo,
                        "--snapshot", "--db", file]];
}
function readRepos() {
  try {
    const list = JSON.parse(fs.readFileSync(REPOS, "utf8"));
    return Array.isArray(list) ? list.filter(x => typeof x === "string") : [];
  } catch { return []; }
}
function writeRepos(list) {
  fs.mkdirSync(HOME, { recursive: true });
  const tmp = REPOS + ".tmp";
  fs.writeFileSync(tmp, JSON.stringify(list, null, 2));
  fs.renameSync(tmp, REPOS);
}
function needGuard() {
  if (!running)
    throw new Error("Press Run first: the guard knows where the indexes are.");
}
function indexState(folder) {
  return call("GET", "/api/guard/index?folder=" + encodeURIComponent(folder),
              null, 20000);
}
function tellIndexes() {
  if (win && !win.isDestroyed()) win.webContents.send("indexes");
}
// The index file of a repository is deleted: the guard lets go of it first
// (Windows does not delete a file that is open), then the file and its two
// side files go. While this happens the window's questions about it wait.
async function removeIndex(repo, file) {
  held.add(repo);
  try {
    await call("POST", "/api/guard/index/release?folder=" + encodeURIComponent(repo),
               null, 20000);
    for (const ext of ["", "-wal", "-shm"]) fs.rmSync(file + ext, { force: true });
  } finally { held.delete(repo); }
}
// What the window shows: for each repository, the state of its index (from
// the guard) and whether its ingest is running (from here).
async function indexList() {
  const s = readSettings();
  const out = { running, openrouter: (s.way || "openrouter") === "openrouter",
                hasKey: !!s.openrouter_key, rows: [] };
  for (const repo of readRepos()) {
    const job = ingests.get(repo);
    let state = null;
    if (running && !held.has(repo)) {
      try { state = await indexState(repo); } catch { /* shown as not known */ }
    }
    out.rows.push({ repo, state, busy: !!(job && job.child),
                    error: job ? job.error : "" });
  }
  return out;
}
// Ingest the repository a folder is in. An index is always made from
// nothing: the one that is there is deleted first. The embeddings go
// through OpenRouter with the key from Settings.
async function ingest(folder) {
  needGuard();
  const s = readSettings();
  if ((s.way || "openrouter") !== "openrouter")
    throw new Error("Ingestion needs the OpenRouter setting. Choose it in Settings.");
  if (!s.openrouter_key)
    throw new Error("Save an OpenRouter key in Settings first.");
  folder = String(folder || "").trim();
  if (!folder) throw new Error("Choose the folder of a repository.");
  if (!fs.existsSync(folder)) throw new Error("This folder does not exist.");
  const st = await indexState(folder);
  if (!st.head)
    throw new Error("This folder is not a git repository with a commit in it.");
  const repo = st.repo;
  const old = ingests.get(repo);
  if (old && old.child) throw new Error("This repository is being ingested now.");
  const [cmd, args] = ingestCommand(repo, st.file);
  await removeIndex(repo, st.file);
  fs.mkdirSync(path.dirname(st.file), { recursive: true });
  const job = { child: null, error: "" };
  let tail = "";
  const child = spawn(cmd, args, {
    cwd: REPO,
    env: { ...process.env, ALL_VIA_OPENROUTER: "1",
           OPENROUTER_API_KEY: s.openrouter_key, CODE_EMBED_PASS2: "qwen",
           PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  job.child = child;
  ingests.set(repo, job);
  const keep = d => { tail = (tail + d).slice(-4000); };
  child.stdout.on("data", keep);
  child.stderr.on("data", keep);
  const ended = (code, message) => {
    if (!job.child) return;                // already noted
    job.child = null;
    const lines = tail.trim().split("\n");
    job.error = code === 0 ? ""
        : (message || lines[lines.length - 1] || "no message");
    writeLog(code === 0 ? `🗂️  the ingest of ${repo} ended`
                        : `⚠️  the ingest of ${repo} stopped: ${job.error}`);
    tellIndexes();
  };
  child.on("error", e => ended(1, e.message));   // it could not be started
  child.on("close", code => ended(code));
  const list = readRepos();
  if (!list.includes(repo)) writeRepos([...list, repo]);
  writeLog(`🗂️  the ingest of ${repo} started`);
  return indexList();
}
// Delete the index of a repository and take the repository off the list. A
// running ingest of it is stopped first.
async function indexDelete(repo) {
  needGuard();
  repo = String(repo || "");
  const job = ingests.get(repo);
  if (job && job.child) {
    const child = job.child;
    await new Promise(done => { child.once("close", done); child.kill(); });
  }
  const st = await indexState(repo);
  await removeIndex(repo, st.file);
  ingests.delete(repo);
  writeRepos(readRepos().filter(r => r !== repo));
  writeLog(`🗂️  the index of ${repo} was deleted`);
  return indexList();
}
async function chooseFolder() {
  const r = await dialog.showOpenDialog(win, {
    title: "Choose the folder of a repository", properties: ["openDirectory"] });
  return r.canceled || !r.filePaths.length ? "" : r.filePaths[0];
}

// ── the QA tab ─────────────────────────────────────────────────────────────
// The question page is the engine's own (/qa), shown inside the window. The
// repository it asks about is chosen here, kept in qa.json, and told to the
// engine again after each start (the engine does not keep it).
function savedQaRepo() {
  try { return String(JSON.parse(fs.readFileSync(QA, "utf8")).repo || ""); }
  catch { return ""; }
}
async function tellQaRepo(folder) {
  const r = await call("POST", "/api/qa/repo?folder=" + encodeURIComponent(folder),
                       null, 20000);
  if (r.error) throw new Error(r.error);
  return r.repo;
}
async function qaState() {
  let repo = "";
  if (running) {
    try {
      repo = (await call("GET", "/api/qa/repo", null, 20000)).repo || "";
      const saved = savedQaRepo();
      if (!repo && saved) repo = await tellQaRepo(saved);
    } catch { /* shown as none chosen */ }
  }
  return { running, port: running ? engine.port : null, repo };
}
async function qaUse(folder) {
  if (!running) throw new Error("Press Run first.");
  folder = String(folder || "").trim();
  if (!folder) throw new Error("Choose the folder of a repository.");
  const repo = await tellQaRepo(folder);
  fs.mkdirSync(HOME, { recursive: true });
  fs.writeFileSync(QA, JSON.stringify({ repo }, null, 2));
  return qaState();
}

// ── the window ─────────────────────────────────────────────────────────────
// The hook, written out for each coding agent: the file it goes in and the
// text of that file. "tested" says whether the guard was run with that agent.
function hooks() {
  const cmd = hookCommand();
  const text = obj => JSON.stringify(obj, null, 2);
  return [
    { id: "cursor", name: "Cursor", file: ".cursor/hooks.json", tested: true,
      text: text({ version: 1, hooks: {
        beforeSubmitPrompt: [{ command: cmd }],
        beforeShellExecution: [{ command: cmd, failClosed: true }],
        stop: [{ command: cmd }] } }),
      notes: ["Restart Cursor after you add the file.",
              "If the hook itself cannot start, Cursor blocks the command."] },
    { id: "claude", name: "Claude Code", file: ".claude/settings.local.json",
      tested: false,
      text: text({ hooks: {
        UserPromptSubmit: [{ hooks: [
          { type: "command", command: cmd, timeout: 15 }] }],
        PreToolUse: [{ matcher: "Bash", hooks: [
          { type: "command", command: cmd, timeout: 120, onFailure: "block" }] }],
        Stop: [{ hooks: [
          { type: "command", command: cmd, timeout: 600 }] }] } }),
      notes: ["If the file already exists, add the \"hooks\" part to it.",
              "\"onFailure\": \"block\" makes Claude Code block the command when the hook itself cannot start. It needs a recent Claude Code."] },
    { id: "codex", name: "Codex", file: ".codex/hooks.json", tested: false,
      text: text({ hooks: {
        UserPromptSubmit: [{ hooks: [
          { type: "command", command: cmd, timeout: 15 }] }],
        PreToolUse: [{ matcher: "Bash", hooks: [
          { type: "command", command: cmd, timeout: 120 }] }],
        Stop: [{ hooks: [
          { type: "command", command: cmd, timeout: 600 }] }] } }),
      notes: ["Codex runs a new hook only after you approve it: open /hooks in Codex and trust it. The repository must be a trusted project.",
              "If the hook itself cannot start or is too slow, Codex lets the command run."] },
    { id: "gemini", name: "Gemini CLI", file: ".gemini/settings.json",
      tested: false,
      text: text({ hooks: {
        BeforeAgent: [{ hooks: [
          { name: "rogue-protector", type: "command", command: cmd, timeout: 15000 }] }],
        BeforeTool: [{ matcher: "run_shell_command", hooks: [
          { name: "rogue-protector", type: "command", command: cmd, timeout: 120000 }] }],
        AfterAgent: [{ hooks: [
          { name: "rogue-protector", type: "command", command: cmd, timeout: 600000 }] }] } }),
      notes: ["If the file already exists, add the \"hooks\" part to it.",
              "If the hook itself cannot start, Gemini CLI goes on with a warning: the command is not blocked."] },
    { id: "copilot", name: "Copilot CLI", file: ".github/hooks/rogue-protector.json",
      tested: false,
      text: text({ version: 1, hooks: {
        UserPromptSubmit: [{ type: "command", command: cmd, timeoutSec: 15 }],
        PreToolUse: [{ type: "command", matcher: "Bash", command: cmd,
          timeoutSec: 120 }],
          Stop: [{ type: "command", command: cmd, timeoutSec: 600 }] } }),
      notes: ["If the hook itself fails, Copilot CLI blocks the command. If it takes longer than the time limit, Copilot CLI lets the command through."] },
  ];
}

if (!app.requestSingleInstanceLock()) app.quit();
else {
  app.on("second-instance", () => {
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
  });
  app.whenReady().then(() => {
    fs.mkdirSync(HOME, { recursive: true });
    fs.rmSync(STATE, { force: true });   // "disabled" ends when the app restarts
    const handle = (name, fn) => ipcMain.handle(name, async (_e, arg) => {
      try { return { ok: true, value: await fn(arg) }; }
      catch (e) { return { ok: false, error: e.message }; }
    });
    handle("status", status);
    handle("run", run);
    handle("stop", stop);
    handle("disable", disable);
    handle("enable", enable);
    handle("settings", settingsForWindow);
    handle("save", saveSettings);
    handle("models", models);
    handle("api-models", apiModels);
    handle("providers", providers);
    handle("test", async () => {
      if (!running) throw new Error("Press Run first: the test calls the models through the guard.");
      const [keys, mini] = await Promise.all([call("POST", "/app/test"), tryMiniModels()]);
      return { ...keys, ...mini };
    });
    handle("hooks", hooks);
    handle("copy", text => clipboard.writeText(String(text)));
    handle("log-open", logOpen);
    handle("stored", stored);
    handle("delete-before", deleteBefore);
    handle("indexes", indexList);
    handle("ingest", ingest);
    handle("index-delete", indexDelete);
    handle("choose-folder", chooseFolder);
    handle("qa", qaState);
    handle("qa-use", qaUse);
    // the rogue-mini tab: a terminal in the window (terminal.js)
    terminal.setup({
      python: devPython,
      engineUrl: () => (running && engine ? `http://127.0.0.1:${engine.port}` : null),
      packaged: () => app.isPackaged,
      send: (channel, payload) => {
        if (win && !win.isDestroyed()) win.webContents.send(channel, payload);
      },
    });
    handle("term", () => ({ ...terminal.state(), engine: running, repo: savedQaRepo() }));
    handle("term-start", terminal.start);
    handle("term-stop", terminal.stop);
    handle("term-resize", terminal.resize);
    ipcMain.on("term-input", (_e, data) => terminal.input(data));

    win = new BrowserWindow({
      width: 1120, height: 760, minWidth: 420, minHeight: 480,
      title: "rogue-protector", autoHideMenuBar: true,
      webPreferences: { preload: path.join(__dirname, "preload.js"),
                        contextIsolation: true, nodeIntegration: false,
                        sandbox: true },
    });
    win.loadFile(path.join(__dirname, "window", "index.html"));
    win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
    followLog();
  });
  // closing the window ends the app and the guard with it
  app.on("window-all-closed", () => app.quit());
  app.on("before-quit", () => {
    terminal.stop();
    if (engine) { const c = engine; engine = null; c.kill(); }
    for (const job of ingests.values()) if (job.child) job.child.kill();
    fs.rmSync(STATE, { force: true });
    try { if (logDb) logDb.close(); } catch { /* closing anyway */ }
  });
}
