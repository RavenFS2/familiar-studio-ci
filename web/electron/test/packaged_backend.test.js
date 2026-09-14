"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const { EventEmitter } = require("node:events");
const { createHmac } = require("node:crypto");
const { runPnpm } = require("../build/runPnpm");

it("pnpm lifecycle accepts a standalone native executable", () => {
  const result = runPnpm(["-e", "process.stdout.write('native-entrypoint')"], {
    env: { ...process.env, npm_execpath: process.execPath },
    stdio: "pipe",
  });
  assert.equal(result.toString(), "native-entrypoint");
});

let backend;
try {
  backend = require("../src/packaged_backend");
} catch {
  backend = null;
}

function listen(server, port = 0) {
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, "127.0.0.1", () => resolve(server.address().port));
  });
}

function close(server) {
  return new Promise((resolve, reject) => {
    server.close((error) => (error ? reject(error) : resolve()));
  });
}

// `createPackagedBackend.start()` really creates its data directories and
// really writes the launch token -- the only injected collaborators are spawn,
// port selection and the health probe. So every test that calls start() must
// hand it a userDataPath it may write to: a fake `C:\...` root is a RELATIVE
// path off Windows, and mkdirSync then litters the process cwd with
// directories named after the whole fake path. Windows-specific path shapes
// are covered by the pure buildLaunchSpec test above, which touches no
// filesystem.
function withDataRoot(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "familiar-backend-"));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return root;
}

describe("packaged Familiar Studio backend", () => {
  it("sets private defaults despite inherited upstream sharing settings", () => {
    const spec = backend.buildLaunchSpec({
      platform: "win32", resourcesPath: "C:\\App\\resources", userDataPath: "C:\\User\\data",
      inheritedEnv: { OMNIGENT_SHARING_MODE: "on", OMNIGENT_PUBLIC_SHARING: "on" },
    });
    assert.equal(spec.env.OMNIGENT_SHARING_MODE, "off");
    assert.equal(spec.env.OMNIGENT_PUBLIC_SHARING, "off");
    assert.equal(spec.args[spec.args.indexOf("--host") + 1], "127.0.0.1");
  });
  it("builds a Windows launch spec for the bundled executable and isolated database", () => {
    assert.ok(backend, "src/packaged_backend.js must provide the packaged backend lifecycle");

    const spec = backend.buildLaunchSpec({
      platform: "win32",
      resourcesPath: String.raw`C:\Program Files\Familiar Studio\resources`,
      userDataPath: String.raw`C:\Users\me\AppData\Roaming\Familiar Studio`,
      port: 16767,
    });

    assert.equal(
      spec.command,
      String.raw`C:\Program Files\Familiar Studio\resources\backend\FamiliarStudioBackend\FamiliarStudioBackend.exe`,
    );
    assert.deepEqual(spec.args.slice(0, 5), ["server", "--host", "127.0.0.1", "--port", "16767"]);
    const databaseArg = spec.args[spec.args.indexOf("--database-uri") + 1];
    assert.equal(
      databaseArg,
      "sqlite:///C:/Users/me/AppData/Roaming/Familiar Studio/backend/chat.db",
    );
    assert.equal(
      spec.env.OMNIGENT_DATA_DIR,
      String.raw`C:\Users\me\AppData\Roaming\Familiar Studio\backend`,
    );
    assert.doesNotMatch(databaseArg, /\.omnigent|home\/user/i);
    assert.ok(spec.args.includes("--no-open"));
    assert.ok(
      spec.args.includes("--desktop-self-host"),
      "the packaged, self-contained desktop backend must always self-host " +
        "(this launch spec has no code path to the shared production daemon " +
        "on port 6767, so the flag is never inappropriate here)",
    );
  });

  it("skips an occupied preferred port instead of adopting its listener", async () => {
    assert.ok(backend, "src/packaged_backend.js must provide collision-safe port selection");

    const occupied = net.createServer();
    const preferredPort = await listen(occupied);
    try {
      const selected = await backend.findAvailablePort(preferredPort, {
        attempts: 20,
      });
      assert.notEqual(selected, preferredPort);
      assert.ok(selected > 0 && selected <= 65535);
    } finally {
      await close(occupied);
    }
  });

  it("rejects a foreign listener even when it answers health successfully", async () => {
    assert.ok(backend);
    const foreign = require("node:http").createServer((_request, response) => {
      response.writeHead(204);
      response.end();
    });
    const port = await listen(foreign);
    const child = new EventEmitter();
    child.exitCode = null;

    try {
      await assert.rejects(
        backend.waitForHealth(`http://127.0.0.1:${port}`, child, {
          launchToken: "ours",
          timeoutMs: 250,
        }),
        /did not become ready/,
      );
    } finally {
      await close(foreign);
    }
  });

  it("accepts only a server proof without sending the launch token", async () => {
    assert.ok(backend);
    const launchToken = "ab".repeat(32);
    let receivedHeaders;
    const own = require("node:http").createServer((request, response) => {
      receivedHeaders = request.headers;
      const challenge = request.headers["x-familiar-studio-challenge"];
      const proof = createHmac("sha256", Buffer.from(launchToken, "hex"))
        .update(`server:${challenge}`)
        .digest("hex");
      response.writeHead(204, { "x-familiar-studio-proof": proof });
      response.end();
    });
    const port = await listen(own);
    const child = new EventEmitter();
    child.exitCode = null;

    try {
      await backend.waitForHealth(`http://127.0.0.1:${port}`, child, {
        launchToken,
        timeoutMs: 1000,
      });
      assert.equal(receivedHeaders["x-familiar-studio-launch-token"], undefined);
      assert.match(receivedHeaders["x-familiar-studio-challenge"], /^[a-f0-9]{64}$/);
      assert.match(receivedHeaders["x-familiar-studio-proof"], /^[a-f0-9]{64}$/);
    } finally {
      await close(own);
    }
  });

  it("requires the packaged backend to serve SPA navigation without swallowing misses", async () => {
    assert.ok(backend);
    const server = require("node:http").createServer((request, response) => {
      const pages = new Set(["/", "/c/familiar-studio-navigation-check"]);
      if (pages.has(request.url)) {
        response.writeHead(200, { "content-type": "text/html; charset=utf-8" });
        response.end("<!doctype html><title>Familiar Studio</title>");
        return;
      }
      response.writeHead(404, { "content-type": "application/json" });
      response.end('{"error":{"code":"not_found"}}');
    });
    const port = await listen(server);
    try {
      await backend.verifyNavigation(`http://127.0.0.1:${port}`);
    } finally {
      await close(server);
    }
  });

  it("rejects a packaged backend whose site root is not the SPA", async () => {
    assert.ok(backend);
    const server = require("node:http").createServer((_request, response) => {
      response.writeHead(404, { "content-type": "application/json" });
      response.end('{"error":{"code":"not_found"}}');
    });
    const port = await listen(server);
    try {
      await assert.rejects(
        backend.verifyNavigation(`http://127.0.0.1:${port}`),
        /navigation check failed for \/: expected 200 text\/html, got 404 application\/json/,
      );
    } finally {
      await close(server);
    }
  });

  it("ships the backend executable as an Electron extraResource", () => {
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../package.json"), "utf8"));
    assert.ok(
      manifest.build.extraResources.some(
        (entry) => entry.from === "backend-dist" && entry.to === "backend",
      ),
      "electron-builder must copy backend-dist into resources/backend",
    );
    assert.match(manifest.scripts["prebuild:win"], /build:backend/);
    assert.doesNotMatch(
      manifest.scripts.prebuild,
      /build:backend/,
      "non-Windows packages preserve their existing thin-client build",
    );

    const buildScript = fs.readFileSync(path.join(__dirname, "../build/buildBackend.js"), "utf8");
    assert.match(buildScript, /"--onedir"/);
    assert.doesNotMatch(
      buildScript,
      /"--onefile"/,
      "onefile's bootstrap process can be killed while leaving its listener child orphaned",
    );
  });

  it("passes package-manager arguments without cmd expansion", (t) => {
    const root = withDataRoot(t);
    const probe = path.join(root, "pnpm-probe.cjs");
    const shim = path.join(root, "pnpm.cmd");
    const receipt = path.join(root, "argv.json");
    fs.writeFileSync(
      probe,
      'require("node:fs").writeFileSync(process.env.PNPM_ARGV_RECEIPT, JSON.stringify(process.argv.slice(2)));',
    );
    fs.writeFileSync(shim, `@echo off\r\n"${process.execPath}" "${probe}" %*\r\n`);

    const args = ["--dir", path.join(root, "repo&carets^percent%PATH%"), "run", "build"];
    runPnpm(args, {
      env: {
        ...process.env,
        npm_execpath: probe,
        PATH: `${root}${path.delimiter}${process.env.PATH ?? ""}`,
        PNPM_ARGV_RECEIPT: receipt,
      },
      stdio: "pipe",
    });

    assert.deepEqual(JSON.parse(fs.readFileSync(receipt, "utf8")), args);
  });

  it("owns and stops exactly the child it started", async (t) => {
    assert.ok(backend, "src/packaged_backend.js must provide the packaged backend lifecycle");

    const root = withDataRoot(t);

    class Child extends EventEmitter {
      constructor() {
        super();
        this.exitCode = null;
        this.stderr = new EventEmitter();
      }

      kill() {
        this.exitCode = 0;
        queueMicrotask(() => this.emit("exit", 0, null));
        return true;
      }
    }

    const child = new Child();
    const calls = [];
    const manager = backend.createPackagedBackend({
      resourcesPath: path.join(root, "resources"),
      userDataPath: path.join(root, "user-data"),
      findAvailablePort: async () => 16769,
      spawn: (command, args, options) => {
        calls.push({ command, args, options });
        return child;
      },
      waitForHealth: async (url, runningChild) => {
        assert.equal(url, "http://127.0.0.1:16769");
        assert.equal(runningChild, child);
      },
      verifyNavigation: async (url) => {
        assert.equal(url, "http://127.0.0.1:16769");
      },
    });

    const started = await manager.start();
    assert.deepEqual(started, {
      url: "http://127.0.0.1:16769",
      port: 16769,
      pid: undefined,
      databasePath: path.join(root, "user-data", "backend", "chat.db"),
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].options.windowsHide, true);
    assert.equal(calls[0].options.env.FAMILIAR_STUDIO_LAUNCH_TOKEN, undefined);
    const tokenArg = calls[0].args.indexOf("--familiar-launch-token-file");
    assert.notEqual(tokenArg, -1);
    assert.match(calls[0].args[tokenArg + 1], /launch-[a-f0-9]{32}\.token$/);
    // Regression coverage for the real packaged spawn path (not just the flag
    // parser in isolation, and not just buildLaunchSpec's own output): the
    // exact argv createPackagedBackend hands to child_process.spawn — what a
    // live `Get-CimInstance Win32_Process` would see on the running app —
    // must include the self-host flag.
    assert.ok(
      calls[0].args.includes("--desktop-self-host"),
      "createPackagedBackend must spawn the backend with --desktop-self-host",
    );

    await manager.stop();
    assert.equal(child.exitCode, 0);
  });

  it("reports an executable spawn error instead of emitting it unhandled", async (t) => {
    assert.ok(backend);

    const root = withDataRoot(t);
    const child = new EventEmitter();
    child.exitCode = null;
    child.stderr = new EventEmitter();
    child.kill = () => {
      child.exitCode = 1;
      queueMicrotask(() => child.emit("exit", 1, null));
    };
    const manager = backend.createPackagedBackend({
      resourcesPath: path.join(root, "missing", "resources"),
      userDataPath: path.join(root, "user-data"),
      findAvailablePort: async () => 16771,
      spawn: () => {
        queueMicrotask(() => child.emit("error", new Error("spawn ENOENT")));
        return child;
      },
    });

    await assert.rejects(manager.start(), /spawn ENOENT/);
  });

  it("stops only its owned child when the navigation gate fails", async (t) => {
    assert.ok(backend);
    const root = withDataRoot(t);
    const child = new EventEmitter();
    child.exitCode = null;
    child.stderr = new EventEmitter();
    let kills = 0;
    child.kill = () => {
      kills += 1;
      child.exitCode = 1;
      queueMicrotask(() => child.emit("exit", 1, null));
      return true;
    };
    const manager = backend.createPackagedBackend({
      resourcesPath: path.join(root, "resources"),
      userDataPath: path.join(root, "user-data"),
      findAvailablePort: async () => 16773,
      spawn: () => child,
      waitForHealth: async () => {},
      verifyNavigation: async () => {
        throw new Error("site root is unavailable");
      },
    });

    await assert.rejects(manager.start(), /site root is unavailable/);
    assert.equal(kills, 1);
    assert.equal(child.exitCode, 1);
  });

  it("reports an unexpected exit after readiness", async (t) => {
    assert.ok(backend);

    const root = withDataRoot(t);
    const child = new EventEmitter();
    child.exitCode = null;
    child.stderr = new EventEmitter();
    const exits = [];
    const manager = backend.createPackagedBackend({
      resourcesPath: path.join(root, "resources"),
      userDataPath: path.join(root, "user-data"),
      findAvailablePort: async () => 16772,
      spawn: () => child,
      waitForHealth: async () => {},
      verifyNavigation: async () => {},
      onUnexpectedExit: (error) => exits.push(error),
    });

    await manager.start();
    child.exitCode = 7;
    child.emit("exit", 7, null);
    assert.equal(exits.length, 1);
    assert.match(exits[0].message, /code 7/);
  });

  it("creates its isolated data directories before spawning", async () => {
    assert.ok(backend);
    const root = fs.mkdtempSync(path.join(os.tmpdir(), "familiar-backend-"));
    const child = new EventEmitter();
    child.exitCode = null;
    child.stderr = new EventEmitter();
    child.kill = () => {
      child.exitCode = 0;
      queueMicrotask(() => child.emit("exit", 0, null));
    };

    try {
      const manager = backend.createPackagedBackend({
        platform: "linux",
        resourcesPath: path.join(root, "resources"),
        userDataPath: path.join(root, "user-data"),
        findAvailablePort: async () => 16770,
        spawn: (_command, _args, options) => {
          assert.equal(fs.statSync(options.cwd).isDirectory(), true);
          return child;
        },
        waitForHealth: async () => {},
        verifyNavigation: async () => {},
      });
      await manager.start();
      assert.equal(
        fs.statSync(path.join(root, "user-data", "backend", "artifacts")).isDirectory(),
        true,
      );
      assert.equal(
        fs.statSync(path.join(root, "user-data", "backend", "config")).isDirectory(),
        true,
      );
      await manager.stop();
    } finally {
      fs.rmSync(root, { recursive: true, force: true });
    }
  });
});
