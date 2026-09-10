"use strict";

const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { runPnpm } = require("./runPnpm");

const electronDir = path.resolve(__dirname, "..");
const repoRoot = path.resolve(electronDir, "..", "..");
const targetArg = process.argv.indexOf("--target");
const target = targetArg >= 0 ? process.argv[targetArg + 1] : process.platform;
const executableName = target === "win32" ? "FamiliarStudioBackend.exe" : "FamiliarStudioBackend";
const outputDir = path.join(electronDir, "backend-dist");
const workDir = path.join(electronDir, "backend-build");
const entryPoint = path.join(repoRoot, "scripts", "desktop_backend_entry.py");

function run(command, args, options = {}) {
  execFileSync(command, args, { stdio: "inherit", ...options });
}

function wslPath(mode, value) {
  return execFileSync("wslpath", [mode, value], { encoding: "utf8" }).trim();
}

function windowsUvPath() {
  const where = "/mnt/c/Windows/System32/where.exe";
  const result = execFileSync(where, ["uv.exe"], { encoding: "utf8" })
    .split(/\r?\n/)
    .map((line) => line.trim())
    .find(Boolean);
  if (!result) throw new Error("Windows uv.exe was not found");
  return wslPath("-u", result);
}

fs.rmSync(outputDir, { recursive: true, force: true });
fs.rmSync(workDir, { recursive: true, force: true });
fs.mkdirSync(outputDir, { recursive: true });
fs.mkdirSync(workDir, { recursive: true });

// The server serves this exact SPA directory. Build it before PyInstaller
// collects package data so the executable cannot fall back to an API-only page.
runPnpm(["--dir", path.join(repoRoot, "web"), "run", "build"]);

let uv = "uv";
let rootArg = repoRoot;
let entryArg = entryPoint;
let outputArg = outputDir;
let workArg = workDir;
const env = { ...process.env };

if (target === "win32" && process.platform !== "win32") {
  uv = windowsUvPath();
  rootArg = wslPath("-w", repoRoot);
  entryArg = wslPath("-w", entryPoint);
  outputArg = wslPath("-w", outputDir);
  workArg = wslPath("-w", workDir);
  env.UV_PROJECT_ENVIRONMENT = wslPath("-w", path.join(repoRoot, ".venv-win-electron"));
  env.UV_NO_PROGRESS = "1";
  env.WSLENV = [env.WSLENV, "UV_PROJECT_ENVIRONMENT", "UV_NO_PROGRESS"].filter(Boolean).join(":");
} else {
  env.UV_PROJECT_ENVIRONMENT = path.join(repoRoot, `.venv-${target}-electron`);
}

run(
  uv,
  [
    "run",
    "--project",
    rootArg,
    "--with",
    "pyinstaller",
    "python",
    "-m",
    "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onedir",
    "--name",
    "FamiliarStudioBackend",
    "--distpath",
    outputArg,
    "--workpath",
    workArg,
    "--specpath",
    workArg,
    "--collect-all",
    "omnigent",
    entryArg,
  ],
  { cwd: repoRoot, env },
);

const artifact = path.join(outputDir, "FamiliarStudioBackend", executableName);
if (!fs.existsSync(artifact)) {
  throw new Error(`Packaged backend was not produced at ${artifact}`);
}
