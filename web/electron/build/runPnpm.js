"use strict";

const { execFileSync } = require("node:child_process");

function runPnpm(args, { env = process.env, stdio = "inherit" } = {}) {
  const pnpmEntrypoint = env.npm_execpath;
  if (!pnpmEntrypoint) {
    throw new Error(
      "pnpm lifecycle entrypoint is unavailable; run the backend build through a pnpm script",
    );
  }
  const isScript = /\.(?:cjs|mjs|js)$/i.test(pnpmEntrypoint);
  return execFileSync(
    isScript ? process.execPath : pnpmEntrypoint,
    isScript ? [pnpmEntrypoint, ...args] : args,
    { env, stdio, windowsHide: true },
  );
}

module.exports = { runPnpm };
