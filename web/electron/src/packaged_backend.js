"use strict";

const { execFileSync, spawn: spawnChild } = require("node:child_process");
const { createHmac, randomBytes, timingSafeEqual } = require("node:crypto");
const fs = require("node:fs");
const net = require("node:net");
const path = require("node:path");

const DEFAULT_PORT = 16767;
const PORT_ATTEMPTS = 100;
const START_TIMEOUT_MS = 60000;
const HEALTH_RETRY_MS = 200;
const STOP_TIMEOUT_MS = 5000;

function pathApi(platform) {
  return platform === "win32" ? path.win32 : path.posix;
}

function sqliteUri(filePath, platform) {
  if (platform === "win32") return `sqlite:///${filePath.replaceAll("\\", "/")}`;
  return `sqlite:///${filePath}`;
}

function backendExecutable(resourcesPath, platform) {
  const paths = pathApi(platform);
  const name = platform === "win32" ? "FamiliarStudioBackend.exe" : "FamiliarStudioBackend";
  return paths.join(resourcesPath, "backend", "FamiliarStudioBackend", name);
}

function buildLaunchSpec({
  platform = process.platform,
  resourcesPath = process.resourcesPath,
  userDataPath,
  port,
  inheritedEnv = process.env,
  tokenFilePath,
}) {
  const paths = pathApi(platform);
  const dataDir = paths.join(userDataPath, "backend");
  const databasePath = paths.join(dataDir, "chat.db");
  const artifactPath = paths.join(dataDir, "artifacts");
  const configHome = paths.join(dataDir, "config");

  return {
    command: backendExecutable(resourcesPath, platform),
    args: [
      "server",
      "--host",
      "127.0.0.1",
      "--port",
      String(port),
      "--database-uri",
      sqliteUri(databasePath, platform),
      "--artifact-location",
      artifactPath,
      "--no-open",
      // This spec is built ONLY for the isolated, self-contained per-install
      // desktop backend (never for the shared production daemon on port
      // 6767, which this module has no code path to at all) — so opting
      // into the self-host bootstrap is always correct here. Passed
      // explicitly on the real argv, rather than relying solely on
      // scripts/desktop_backend_entry.py's own sys.argv injection inside
      // the frozen process: that injection happens after the OS-level
      // command line is already fixed, so it never shows up in the actual
      // spawned invocation (e.g. `Get-CimInstance Win32_Process` on
      // Windows) and can't be asserted on from this side. Harmless if the
      // entry point also injects it — omnigent/cli.py's flag is a plain
      // boolean, so seeing it twice on the command line is a no-op.
      "--desktop-self-host",
      ...(tokenFilePath ? ["--familiar-launch-token-file", tokenFilePath] : []),
    ],
    env: {
      ...inheritedEnv,
      OMNIGENT_DATA_DIR: dataDir,
      OMNIGENT_CONFIG_HOME: configHome,
      OMNIGENT_LOCAL_SINGLE_USER: "1",
      OMNIGENT_SHARING_MODE: "off",
      OMNIGENT_PUBLIC_SHARING: "off",
      OMNIGENT_ACCOUNTS_AUTO_OPEN: "0",
    },
    cwd: dataDir,
    databasePath,
  };
}

function hardenTokenFile(tokenFilePath) {
  fs.chmodSync(tokenFilePath, 0o600);
  if (process.platform !== "win32") return;
  const username = process.env.USERNAME;
  if (!username) throw new Error("USERNAME is required to protect the launch token file");
  execFileSync("icacls.exe", [tokenFilePath, "/inheritance:r", "/grant:r", `${username}:F`], {
    stdio: "ignore",
    windowsHide: true,
  });
}

function launchProof(launchToken, role, challenge) {
  return createHmac("sha256", Buffer.from(launchToken, "hex"))
    .update(`${role}:${challenge}`)
    .digest("hex");
}

function sameProof(actual, expected) {
  if (!/^[a-f0-9]{64}$/.test(actual || "")) return false;
  return timingSafeEqual(Buffer.from(actual, "hex"), Buffer.from(expected, "hex"));
}

function canBind(port) {
  return new Promise((resolve) => {
    const probe = net.createServer();
    probe.unref();
    probe.once("error", () => resolve(false));
    probe.listen(port, "127.0.0.1", () => {
      probe.close((error) => resolve(!error));
    });
  });
}

async function findAvailablePort(preferredPort = DEFAULT_PORT, { attempts = PORT_ATTEMPTS } = {}) {
  for (let offset = 0; offset < attempts; offset += 1) {
    const port = preferredPort + offset;
    if (port > 65535) break;
    // Probe in preference order; parallel binds could choose the wrong port.
    // eslint-disable-next-line no-await-in-loop
    if (await canBind(port)) return port;
  }
  throw new Error(`No available Familiar Studio backend port near ${preferredPort}`);
}

function delay(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

async function waitForHealth(
  url,
  child,
  { timeoutMs = START_TIMEOUT_MS, launchToken, getSpawnError = () => null } = {},
) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const spawnError = getSpawnError();
    if (spawnError) throw spawnError;
    if (child.exitCode !== null) {
      throw new Error(
        `Familiar Studio backend exited before becoming ready (code ${child.exitCode})`,
      );
    }
    try {
      const challenge = randomBytes(32).toString("hex");
      // Startup probes use a fresh challenge and a bounded retry interval.
      // eslint-disable-next-line no-await-in-loop
      const response = await fetch(`${url}/__familiar_studio/identity`, {
        headers: {
          "x-familiar-studio-challenge": challenge,
          "x-familiar-studio-proof": launchProof(launchToken, "client", challenge),
        },
        signal: AbortSignal.timeout(1000),
      });
      if (response.ok) {
        const expected = launchProof(launchToken, "server", challenge);
        if (sameProof(response.headers.get("x-familiar-studio-proof"), expected)) return;
      }
    } catch {
      // Startup commonly needs several probes while Python imports and migrates.
    }
    // eslint-disable-next-line no-await-in-loop
    await delay(HEALTH_RETRY_MS);
  }
  throw new Error(`Familiar Studio backend did not become ready at ${url}`);
}

async function verifyNavigation(url) {
  const checks = [
    { path: "/", status: 200, contentType: "text/html" },
    { path: "/c/familiar-studio-navigation-check", status: 200, contentType: "text/html" },
    { path: "/__familiar_studio_missing__.js", status: 404, contentType: "application/json" },
    { path: "/v1/__familiar_studio_missing__", status: 404, contentType: "application/json" },
  ];
  const responses = await Promise.all(
    checks.map(async (check) => {
      const response = await fetch(`${url}${check.path}`, {
        signal: AbortSignal.timeout(1000),
      });
      return { check, response };
    }),
  );
  for (const { check, response } of responses) {
    const contentType = response.headers.get("content-type") || "<missing>";
    if (response.status !== check.status || !contentType.startsWith(check.contentType)) {
      throw new Error(
        `Familiar Studio navigation check failed for ${check.path}: ` +
          `expected ${check.status} ${check.contentType}, got ${response.status} ${contentType}`,
      );
    }
  }
}

function waitForExit(child, timeoutMs = STOP_TIMEOUT_MS) {
  if (!child || child.exitCode !== null) return Promise.resolve();
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve();
    };
    child.once("exit", finish);
    const timer = setTimeout(finish, timeoutMs);
    if (typeof timer.unref === "function") timer.unref();
  });
}

function createPackagedBackend({
  platform = process.platform,
  resourcesPath = process.resourcesPath,
  userDataPath,
  preferredPort = DEFAULT_PORT,
  findAvailablePort: selectPort = findAvailablePort,
  spawn = spawnChild,
  waitForHealth: awaitHealth = waitForHealth,
  verifyNavigation: awaitNavigation = verifyNavigation,
  onUnexpectedExit = () => {},
} = {}) {
  let ownedChild = null;
  let started = null;

  async function start() {
    if (started && ownedChild?.exitCode === null) return started;

    const port = await selectPort(preferredPort);
    const launchToken = randomBytes(32).toString("hex");
    const paths = pathApi(platform);
    const tokenFilePath = paths.join(
      userDataPath,
      "backend",
      "config",
      `launch-${randomBytes(16).toString("hex")}.token`,
    );
    const spec = buildLaunchSpec({
      platform,
      resourcesPath,
      userDataPath,
      port,
      tokenFilePath,
    });
    fs.mkdirSync(spec.cwd, { recursive: true });
    fs.mkdirSync(pathApi(platform).join(spec.cwd, "artifacts"), { recursive: true });
    fs.mkdirSync(pathApi(platform).join(spec.cwd, "config"), { recursive: true });
    fs.writeFileSync(tokenFilePath, launchToken, { encoding: "ascii", flag: "wx", mode: 0o600 });
    try {
      hardenTokenFile(tokenFilePath);
    } catch (error) {
      fs.rmSync(tokenFilePath, { force: true });
      throw new Error(`Familiar Studio could not protect its launch token: ${error.message}`, {
        cause: error,
      });
    }
    const url = `http://127.0.0.1:${port}`;
    let child;
    try {
      child = spawn(spec.command, spec.args, {
        cwd: spec.cwd,
        env: spec.env,
        stdio: ["ignore", "ignore", "pipe"],
        windowsHide: true,
      });
    } catch (error) {
      fs.rmSync(tokenFilePath, { force: true });
      throw new Error(`Familiar Studio backend could not start: ${error.message}`, {
        cause: error,
      });
    }
    ownedChild = child;
    let spawnError = null;
    child.once("error", (error) => {
      spawnError = error;
    });

    let stderr = "";
    child.stderr?.on("data", (chunk) => {
      stderr = (stderr + chunk.toString()).slice(-8000);
    });
    child.once("exit", (code, signal) => {
      if (ownedChild !== child) return;
      ownedChild = null;
      const wasStarted = started !== null;
      started = null;
      if (wasStarted) {
        const reason = code === null ? `signal ${signal}` : `code ${code}`;
        onUnexpectedExit(new Error(`Familiar Studio backend exited unexpectedly (${reason})`));
      }
    });

    try {
      await awaitHealth(url, child, { launchToken, getSpawnError: () => spawnError });
      await awaitNavigation(url);
    } catch (error) {
      if (child.exitCode === null) child.kill();
      await waitForExit(child);
      ownedChild = null;
      const detail = stderr.trim();
      throw new Error(detail ? `${error.message}\n${detail}` : error.message, { cause: error });
    } finally {
      // The Python entry point consumes this immediately; this is a fail-safe
      // for spawn/import failures before it can unlink the file itself.
      fs.rmSync(tokenFilePath, { force: true });
    }

    if (child.exitCode !== null) {
      throw new Error(
        `Familiar Studio backend exited before startup completed (code ${child.exitCode})`,
      );
    }

    started = { url, port, pid: child.pid, databasePath: spec.databasePath };
    return started;
  }

  async function stop() {
    const child = ownedChild;
    ownedChild = null;
    started = null;
    if (!child || child.exitCode !== null) return;
    child.kill();
    await waitForExit(child);
  }

  return { start, stop };
}

module.exports = {
  DEFAULT_PORT,
  buildLaunchSpec,
  createPackagedBackend,
  findAvailablePort,
  verifyNavigation,
  waitForHealth,
};
