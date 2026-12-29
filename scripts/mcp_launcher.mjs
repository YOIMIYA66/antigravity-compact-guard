#!/usr/bin/env node
import { spawn, spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptPath = path.join(path.dirname(fileURLToPath(import.meta.url)), "settings_mcp.py");

function works(cmd, prefix) {
  try {
    const res = spawnSync(
      cmd,
      [...prefix, "-c", "import sys; print(1 if sys.version_info >= (3, 9) else 0)"],
      {
        encoding: "utf8",
        timeout: 4000,
        windowsHide: true,
      }
    );
    return !res.error && res.status === 0 && String(res.stdout || "").trim() === "1";
  } catch {
    return false;
  }
}

function candidates() {
  const list = [];
  const override = process.env.COMPACT_GUARD_PYTHON;
  if (override && override.trim()) {
    list.push({ cmd: override.trim(), prefix: [] });
  }
  if (process.platform === "win32") {
    list.push({ cmd: "python", prefix: [] });
    list.push({ cmd: "py", prefix: ["-3"] });
    list.push({ cmd: "python3", prefix: [] });
  } else {
    list.push({ cmd: "python3", prefix: [] });
    list.push({ cmd: "python", prefix: [] });
  }
  return list;
}

let chosen = null;
const tried = [];
for (const candidate of candidates()) {
  tried.push([candidate.cmd, ...candidate.prefix].join(" "));
  if (works(candidate.cmd, candidate.prefix)) {
    chosen = candidate;
    break;
  }
}

if (!chosen) {
  console.error(
    "Compact Guard: Python >= 3.9 was not found. Install Python 3.9+ or set COMPACT_GUARD_PYTHON to a Python 3.9+ executable.\n" +
      `Tried: ${tried.join(", ")}`
  );
  process.exit(1);
}

const child = spawn(chosen.cmd, [...chosen.prefix, "-u", scriptPath], {
  stdio: "inherit",
  windowsHide: true,
  env: {
    ...process.env,
    PYTHONUTF8: "1",
    PYTHONIOENCODING: "utf-8",
  },
});

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => {
    if (!child.killed) {
      child.kill(signal);
    }
  });
}

child.on("error", (err) => {
  console.error(`Compact Guard: failed to launch ${chosen.cmd}: ${err.message}`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  process.exit(code ?? (signal ? 0 : 1));
});
