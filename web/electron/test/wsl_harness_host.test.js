"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");

const host = require("../src/wsl_harness_host");

function fakeChild() {
  const child = new EventEmitter();
  child.exitCode = null;
  child.killed = false;
  child.kill = () => {
    child.killed = true;
    child.exitCode = 0;
  };
  return child;
}

describe("desktop_wsl_host config", () => {
  it("is inert without the block", () => {
    const read = () => "providers:\n  claude:\n    kind: subscription\n";
    assert.equal(host.readWslHarnessHostConfig("C:\\cfg", { readFile: read }), null);
  });

  it("reads distro and user", () => {
    const read = () => "desktop_wsl_host:\n  distro: Ubuntu-24.04\n  user: user\n";
    assert.deepEqual(host.readWslHarnessHostConfig("C:\\cfg", { readFile: read }), {
      distro: "Ubuntu-24.04",
      user: "user",
    });
  });

  it("rejects a half-filled block rather than guessing", () => {
    const read = () => "desktop_wsl_host:\n  distro: Ubuntu-24.04\n";
    assert.equal(host.readWslHarnessHostConfig("C:\\cfg", { readFile: read }), null);
  });

  it("treats unreadable or malformed config as absent", () => {
    const missing = () => {
      throw new Error("ENOENT");
    };
    assert.equal(host.readWslHarnessHostConfig("C:\\cfg", { readFile: missing }), null);
    const broken = () => "desktop_wsl_host: [not: a: mapping";
    assert.equal(host.readWslHarnessHostConfig("C:\\cfg", { readFile: broken }), null);
  });
});

describe("WSL harness host lifecycle", () => {
  const cfg = { distro: "Ubuntu-24.04", user: "user" };

  it("holds a session as the harness user, not root", () => {
    assert.deepEqual(host.anchorArgs(cfg), [
      "-d",
      "Ubuntu-24.04",
      "-u",
      "user",
      "--",
      "sleep",
      "infinity",
    ]);
  });

  it("start spawns exactly one anchor and stop kills it and terminates the guest", async () => {
    const spawned = [];
    const execs = [];
    const child = fakeChild();
    const h = host.createWslHarnessHost({
      ...cfg,
      platform: "win32",
      spawn: (cmd, args, opts) => {
        spawned.push({ cmd, args, opts });
        return child;
      },
      execFile: (cmd, args, _opts, cb) => {
        execs.push({ cmd, args });
        cb(null);
      },
      log: () => {},
    });
    await h.start();
    await h.start(); // idempotent while the anchor lives
    assert.equal(spawned.length, 1);
    assert.equal(spawned[0].cmd, "wsl.exe");
    assert.deepEqual(spawned[0].args, host.anchorArgs(cfg));
    assert.equal(spawned[0].opts.windowsHide, true);

    await h.stop();
    assert.equal(child.killed, true);
    assert.deepEqual(execs, [{ cmd: "wsl.exe", args: ["--terminate", "Ubuntu-24.04"] }]);
  });

  it("terminates the guest BEFORE killing the anchor stub", async () => {
    // The spawned wsl.exe is System32's stub; the real Store client is its
    // child. Killing the stub first orphans that client, which re-launches
    // the distribution -- so the order is the fix, and this pins it.
    const order = [];
    const child = fakeChild();
    child.kill = () => {
      order.push("kill");
      child.exitCode = 0;
    };
    const h = host.createWslHarnessHost({
      ...cfg,
      platform: "win32",
      spawn: () => child,
      execFile: (_c, args, _o, cb) => {
        order.push(args[0]);
        cb(null);
      },
      log: () => {},
    });
    await h.start();
    await h.stop();
    assert.deepEqual(order, ["--terminate", "kill"]);
  });

  it("appends the lifecycle to a log file and survives an unwritable one", async () => {
    const fs = require("node:fs");
    const os = require("node:os");
    const path = require("node:path");
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wsl-anchor-log-"));
    const logFile = path.join(dir, "nested", "desktop-wsl-host.log");
    try {
      const h = host.createWslHarnessHost({
        ...cfg,
        platform: "win32",
        spawn: () => Object.assign(fakeChild(), { pid: 4242 }),
        execFile: (_c, _a, _o, cb) => cb(null),
        log: () => {},
        logFile,
      });
      await h.start();
      await h.stop();
      const text = fs.readFileSync(logFile, "utf8");
      assert.match(text, /anchor for Ubuntu-24.04 started \(pid 4242\)/);
      assert.match(text, /Ubuntu-24.04 terminated/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
    const unwritable = host.createWslHarnessHost({
      ...cfg,
      platform: "win32",
      spawn: () => fakeChild(),
      execFile: (_c, _a, _o, cb) => cb(null),
      log: () => {},
      logFile: path.join(os.devNull, "impossible", "x.log"),
    });
    await unwritable.start();
    await unwritable.stop(); // must not throw
  });

  it("does nothing off Windows", async () => {
    let spawned = 0;
    const h = host.createWslHarnessHost({
      ...cfg,
      platform: "linux",
      spawn: () => {
        spawned += 1;
        return fakeChild();
      },
      execFile: () => assert.fail("must not terminate anything off Windows"),
    });
    await h.start();
    await h.stop();
    assert.equal(spawned, 0);
  });

  it("never lets a missing wsl.exe block startup or quit", async () => {
    const logged = [];
    const h = host.createWslHarnessHost({
      ...cfg,
      platform: "win32",
      spawn: () => {
        throw new Error("spawn wsl.exe ENOENT");
      },
      execFile: (_cmd, _args, _opts, cb) => cb(new Error("wsl.exe not found")),
      log: (m) => logged.push(m),
    });
    await h.start();
    await h.stop();
    assert.equal(logged.length, 2);
    assert.match(logged[0], /could not start/);
    assert.match(logged[1], /could not terminate/);
  });

  it("reports an anchor that dies on its own, but not one it stopped", async () => {
    const logged = [];
    let child = fakeChild();
    const h = host.createWslHarnessHost({
      ...cfg,
      platform: "win32",
      spawn: () => child,
      execFile: (_c, _a, _o, cb) => cb(null),
      log: (m) => logged.push(m),
    });
    // Informational lines (started / terminated) are expected; the assertion
    // is about incidents, so count only those.
    const incidents = () => logged.filter((m) => /exited unexpectedly/.test(m));
    await h.start();
    child.exitCode = 1;
    child.emit("exit", 1, null);
    assert.equal(incidents().length, 1);

    child = fakeChild();
    await h.start();
    await h.stop();
    child.emit("exit", null, "SIGTERM");
    assert.equal(incidents().length, 1, "a stop we asked for is not an incident");
  });
});
