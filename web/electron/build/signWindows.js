"use strict";
const path = require("node:path");
const { execFileSync } = require("node:child_process");

function signingInvocation(file, env = process.env) {
  if (env.FAMILIAR_UNSIGNED_ENGINEERING === "1") return null;
  if (!/^[a-f0-9]{40}$/i.test(env.FAMILIAR_SIGN_CERT_SHA1 || "") || !env.FAMILIAR_SIGN_PUBLISHER) {
    throw new Error("Release signing requires a trusted Windows certificate and expected publisher.");
  }
  return ["-NoProfile", "-NonInteractive", "-File",
    path.resolve(__dirname, "../../../scripts/verify_windows_signatures.ps1"),
    "-Paths", file, "-Sign"];
}

async function signWindows(configuration) {
  const args = signingInvocation(configuration.path);
  if (!args) {
    process.stdout.write("UNSIGNED ENGINEERING ARTIFACT: release acceptance is blocked.\n");
    return;
  }
  execFileSync("powershell.exe", args, { stdio: "inherit", windowsHide: true });
}

module.exports = signWindows;
module.exports.signingInvocation = signingInvocation;
