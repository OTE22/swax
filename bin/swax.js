#!/usr/bin/env node
"use strict";

const { spawnSync } = require("child_process");
const fs = require("fs");
const path = require("path");

const pkgRoot = path.resolve(__dirname, "..");
const isWin = process.platform === "win32";
const venvSwax = isWin
  ? path.join(pkgRoot, ".venv", "Scripts", "swax.exe")
  : path.join(pkgRoot, ".venv", "bin", "swax");

const args = process.argv.slice(2);

function run(cmd, cmdArgs) {
  const res = spawnSync(cmd, cmdArgs, { stdio: "inherit", env: process.env });
  if (res.error) {
    return null;
  }
  process.exit(res.status === null ? 1 : res.status);
}

// 1. Prefer the package's own isolated .venv (created by npm postinstall)
if (fs.existsSync(venvSwax)) {
  run(venvSwax, args);
}

// 2. Fallback: run via `uv run --project <pkgRoot> swax`
run("uv", ["run", "--project", pkgRoot, "swax", ...args]);

// 3. Last resort: guide the user to run postinstall or uv tool install
console.error(
  "swax: Python runtime not initialized. Run:\n" +
  "  uv tool install git+https://github.com/OTE22/swax.git\n" +
  "or re-run:\n" +
  `  node "${path.join(pkgRoot, "scripts", "npm-postinstall.js")}"`
);
process.exit(1);
