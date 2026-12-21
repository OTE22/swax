#!/usr/bin/env node
"use strict";

const { spawnSync } = require("child_process");
const path = require("path");

const pkgRoot = path.resolve(__dirname, "..");
const isWin = process.platform === "win32";

function tryRun(cmd, args) {
  const res = spawnSync(cmd, args, { cwd: pkgRoot, stdio: "inherit", env: process.env });
  return !res.error && res.status === 0;
}

// Prefer `uv sync --no-dev` (fast, downloads a suitable Python automatically)
if (tryRun("uv", ["sync", "--no-dev"])) {
  process.exit(0);
}

// Fallback to system python3 / python venv + pip install
const py = isWin ? "python" : "python3";
const venvPip = isWin
  ? path.join(pkgRoot, ".venv", "Scripts", "pip.exe")
  : path.join(pkgRoot, ".venv", "bin", "pip");

if (tryRun(py, ["-m", "venv", ".venv"]) && tryRun(venvPip, ["install", "-e", "."])) {
  process.exit(0);
}

console.warn(
  "swax postinstall: could not auto-create Python .venv (install `uv` from https://docs.astral.sh/uv/ " +
  "or Python 3.11+, then run `uv tool install git+https://github.com/OTE22/swax.git`)."
);
process.exit(0);
