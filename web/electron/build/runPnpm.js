"use strict";

const { execFileSync } = require("node:child_process");

function runPnpm(args, { env = process.env, stdio = "inherit" } = {}) {
  const pnpmEntrypoint = env.npm_execpath;
  if (!pnpmEntrypoint) {
    throw new Error(
      "pnpm lifecycle entrypoint is unavailable; run the backend build through a pnpm script",
    );
  }
  return execFileSync(process.execPath, [pnpmEntrypoint, ...args], { env, stdio });
}

module.exports = { runPnpm };
