"use strict";

/**
 * Keep a WSL distribution alive for exactly as long as the desktop app runs.
 *
 * The native terminal harnesses (kiro, opencode, agy, ...) need tmux, which
 * Windows does not have, so they run on a second host inside WSL that
 * connects to this app's server (`omnigent host`, a lingering systemd user
 * unit inside the guest). WSL, however, tears the guest's services down a few
 * seconds after the last `wsl.exe` client detaches -- measured: the host
 * connected, then disconnected 3 s after the launching command exited, and
 * `loginctl enable-linger` did not change that. Something on the Windows side
 * therefore has to hold one session open, and the natural owner is the app
 * itself: boot the guest when the app starts, release it when the app quits.
 *
 * Opt-in. Without a `desktop_wsl_host` block in the app's own config the
 * module is inert, so installs that never set up a WSL host see no change.
 * Failures here are logged and swallowed: a missing wsl.exe or distribution
 * must never keep the app from starting or quitting.
 */

const fs = require("node:fs");
const path = require("node:path");
const childProcess = require("node:child_process");

const yaml = require("js-yaml");

const CONFIG_KEY = "desktop_wsl_host";
const TERMINATE_TIMEOUT_MS = 8000;

/**
 * Read the opt-in block from the packaged backend's config.yaml.
 *
 * @param {string} configHome The directory holding `config.yaml` -- the same
 *   `<userData>/backend/config` the backend reads (see packaged_backend.js).
 * @param {{ readFile?: Function }} [deps]
 * @returns {{ distro: string, user: string } | null} The validated block, or
 *   `null` when absent or unusable (malformed YAML, missing/blank fields).
 */
function readWslHarnessHostConfig(configHome, deps = {}) {
  const readFile = deps.readFile || ((p) => fs.readFileSync(p, "utf8"));
  let parsed;
  try {
    parsed = yaml.load(readFile(path.join(configHome, "config.yaml")));
  } catch {
    return null;
  }
  const block = parsed && typeof parsed === "object" ? parsed[CONFIG_KEY] : null;
  if (!block || typeof block !== "object") return null;
  const distro = typeof block.distro === "string" ? block.distro.trim() : "";
  const user = typeof block.user === "string" ? block.user.trim() : "";
  if (!distro || !user) return null;
  return { distro, user };
}

/**
 * Build the argv that holds a session open inside the guest.
 *
 * `sleep infinity` as `user` (not root): the lingering user manager is what
 * runs omnigent-host.service, and a session for that user is what WSL counts.
 *
 * @param {{ distro: string, user: string }} cfg
 * @returns {string[]}
 */
function anchorArgs({ distro, user }) {
  return ["-d", distro, "-u", user, "--", "sleep", "infinity"];
}

/**
 * @param {{
 *   distro: string,
 *   user: string,
 *   platform?: string,
 *   spawn?: Function,
 *   execFile?: Function,
 *   log?: (msg: string) => void,
 * }} options
 * @returns {{ start: () => Promise<void>, stop: () => Promise<void> }}
 */
function createWslHarnessHost({
  distro,
  user,
  platform = process.platform,
  spawn = childProcess.spawn,
  execFile = childProcess.execFile,
  log: logSink = (msg) => console.warn(msg),
  logFile = null,
}) {
  let anchor = null;
  let stopping = false;

  // A packaged Electron app's console.warn goes nowhere a user can read, so
  // the lifecycle is also appended to a plain file next to the backend's logs.
  // Best effort: a log that cannot be written must not become a failure.
  function log(msg) {
    try {
      logSink(msg);
    } catch {
      // the sink is a convenience
    }
    if (!logFile) return;
    try {
      fs.mkdirSync(path.dirname(logFile), { recursive: true });
      fs.appendFileSync(logFile, `${new Date().toISOString()} ${msg}
`);
    } catch {
      // never let logging break start/stop
    }
  }

  async function start() {
    if (platform !== "win32") return;
    if (anchor && anchor.exitCode === null) return;
    stopping = false;
    try {
      anchor = spawn("wsl.exe", anchorArgs({ distro, user }), {
        stdio: "ignore",
        windowsHide: true,
      });
      log(`WSL harness host: anchor for ${distro} started (pid ${anchor.pid})`);
    } catch (error) {
      log(`WSL harness host: could not start the ${distro} anchor: ${error.message}`);
      anchor = null;
      return;
    }
    anchor.on("error", (error) => {
      log(`WSL harness host: anchor for ${distro} failed: ${error.message}`);
    });
    anchor.on("exit", (code, signal) => {
      // An anchor that dies on its own means the guest went away under us
      // (VM crash, `wsl --shutdown` from elsewhere). Say so; the harnesses on
      // that host are gone until the app is restarted.
      if (!stopping) {
        log(
          `WSL harness host: the ${distro} anchor exited unexpectedly ` +
            `(code=${code} signal=${signal}); harnesses on that host are unavailable`,
        );
      }
    });
  }

  function terminateGuest() {
    return new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (!settled) {
          settled = true;
          resolve();
        }
      };
      const timer = setTimeout(done, TERMINATE_TIMEOUT_MS);
      if (typeof timer.unref === "function") timer.unref();
      try {
        execFile("wsl.exe", ["--terminate", distro], { windowsHide: true }, (error) => {
          if (error) log(`WSL harness host: could not terminate ${distro}: ${error.message}`);
          else log(`WSL harness host: ${distro} terminated`);
          clearTimeout(timer);
          done();
        });
      } catch (error) {
        log(`WSL harness host: could not terminate ${distro}: ${error.message}`);
        clearTimeout(timer);
        done();
      }
    });
  }

  async function stop() {
    if (platform !== "win32") return;
    stopping = true;
    const child = anchor;
    anchor = null;
    // Terminate FIRST, kill the anchor second. The `wsl.exe` we spawned is
    // only System32's stub; the real Store client is its child, and killing
    // the stub alone orphans that client -- which then re-launches the
    // distribution to keep its command alive (observed: a guest coming back
    // to Running seconds after a successful --terminate). Terminating the
    // guest ends every session, the real client included, and the stub then
    // exits on its own; the kill below is just belt-and-braces.
    await terminateGuest();
    if (child && child.exitCode === null) {
      try {
        child.kill();
      } catch {
        // already gone
      }
    }
  }

  return { start, stop };
}

module.exports = {
  CONFIG_KEY,
  anchorArgs,
  createWslHarnessHost,
  readWslHarnessHostConfig,
};
