// The rogue-mini tab: a terminal inside the window.
//
// rogue-mini (the folder rogue-mini/ of this repository) is a terminal
// program: mini-swe-agent's interface in front of rogue-protector's frame.
// node-pty starts it the way a terminal would, in the folder of the chosen
// repository, and xterm.js draws it in the window (window/window.js). What
// the user types goes to the program; what the program prints goes to the
// window. Nothing else passes through here.
//
// rogue-mini works with the engine the app runs: it gets the engine's
// address when it is started, so it starts no engine of its own.
const fs = require("fs");
const path = require("path");

let pty = null;                   // node-pty, loaded when first needed
let job = null;                   // the running program: { proc, folder }
let opts = null;                  // what the app gives: see setup()

// { python(): the Python to run rogue-mini with,
//   engineUrl(): the running engine's address, or null,
//   packaged(): true in the packaged app,
//   send(channel, payload): to the window }
function setup(given) { opts = given; }

function loadPty() {
  if (pty) return pty;
  // node-pty comes with ready-made builds for macOS and Windows. In its
  // version 1.1.0 the helper program for macOS arrives without the mark
  // that lets it run; the mark is set here.
  try {
    const base = path.dirname(require.resolve("node-pty/package.json"));
    for (const p of [
      path.join(base, "prebuilds", `${process.platform}-${process.arch}`, "spawn-helper"),
      path.join(base, "build", "Release", "spawn-helper")]) {
      if (fs.existsSync(p)) fs.chmodSync(p, 0o755);
    }
  } catch { /* if it matters, the start below says so */ }
  pty = require("node-pty");
  return pty;
}

function state() {
  return { open: !!job, folder: job ? job.folder : "" };
}

function start(asked) {
  const { cols, rows } = asked || {};
  const folder = String((asked || {}).folder || "").trim();
  if (job) throw new Error("rogue-mini runs already. Stop it first.");
  if (opts.packaged()) throw new Error("rogue-mini is not part of the packaged app yet.");
  if (!folder || !fs.existsSync(folder) || !fs.statSync(folder).isDirectory()) {
    throw new Error("Choose the folder of a repository.");
  }
  const url = opts.engineUrl();
  if (!url) throw new Error("Press Run first: rogue-mini works with the engine.");
  const proc = loadPty().spawn(opts.python(), ["-m", "rp_agent.run"], {
    name: "xterm-256color",
    cols: cols > 0 ? cols : 100, rows: rows > 0 ? rows : 30,
    cwd: folder,
    env: { ...process.env, ROGUE_PROTECTOR_URL: url,
           PYTHONUTF8: "1", PYTHONIOENCODING: "utf-8" },
  });
  const mine = { proc, folder };
  job = mine;
  proc.onData(data => opts.send("term-data", data));
  proc.onExit(({ exitCode }) => {
    if (job === mine) job = null;
    opts.send("term-exit", exitCode);
  });
  return state();
}

function input(data) {
  if (job) job.proc.write(String(data));
}

function resize(size) {
  const { cols, rows } = size || {};
  if (!job || !(cols > 0) || !(rows > 0)) return;
  try { job.proc.resize(cols, rows); } catch { /* it ended meanwhile */ }
}

// The terminal is taken away from the program. rogue-mini then stops the
// way Ctrl-C stops it: a test run is ended and the user's files are left in
// order (rogue-mini/src/rp_agent/run.py).
function stop() {
  if (job) {
    const ending = job;
    job = null;
    try { ending.proc.kill(); } catch { /* it ended meanwhile */ }
  }
  return state();
}

module.exports = { setup, state, start, input, resize, stop };
