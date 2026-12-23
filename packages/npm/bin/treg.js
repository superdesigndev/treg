#!/usr/bin/env node
// @superdesign/treg — npm launcher for the treg CLI.
// Finds an installed `treg`; if missing, installs it via the registry's
// installer (https://treg.to/install.sh), then runs it.
'use strict';

const { spawn, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const BASE = process.env.TREG_BASE_URL || 'https://treg.to';
const args = process.argv.slice(2);
const windows = process.platform === 'win32';

// Every treg this chain of launchers has started, in order. A version manager's shim (Volta, asdf)
// can lead back here without naming this package, and `treg claude` can start an agent that runs
// this launcher again: a path may repeat a few times, then it is passed over.
const STARTED = 'TREG_NPM_LAUNCHER_STARTED';
const MAX_SAME = 3;
const MAX_CHAIN = 12;
const started = (process.env[STARTED] || '').split(path.delimiter).filter(Boolean);
// The installer runs `treg` itself, which can be this launcher: it must not install again.
const INSTALLING = 'TREG_NPM_LAUNCHER_INSTALLING';

function fail(...lines) {
  for (const line of lines) console.error(line);
  process.exit(1);
}

// npm links a command to this file; pnpm writes a shell script that names it.
function isLauncher(file) {
  if (fs.realpathSync(file) === fs.realpathSync(__filename)) return true;
  const head = Buffer.alloc(65536);
  const fd = fs.openSync(file, 'r');
  try {
    const text = head.toString('latin1', 0, fs.readSync(fd, head, 0, head.length, 0));
    return text.startsWith('#!') && /@superdesign\/treg(?![\w-])/.test(text);
  } finally {
    fs.closeSync(fd);
  }
}

function usable(file) {
  try {
    if (!fs.statSync(file).isFile()) return false;
    fs.accessSync(file, fs.constants.X_OK);
  } catch {
    return false;
  }
  if (started.filter((p) => p === file).length >= MAX_SAME) return false;
  try {
    return !isLauncher(file);
  } catch {
    return true; // executable but not readable: not a file npm wrote
  }
}

function findTreg() {
  // On Windows every treg is a treg.exe; npm's own shims are treg, treg.cmd and treg.ps1.
  const name = windows ? 'treg.exe' : 'treg';
  const dirs = (process.env.PATH || '').split(path.delimiter).filter(Boolean);
  // common install location not always on npm's PATH
  dirs.push(path.join(os.homedir(), '.local', 'bin'));
  return dirs.map((dir) => path.resolve(dir, name)).find(usable);
}

function run(bin) {
  if (started.length >= MAX_CHAIN) {
    fail(`treg: ${bin} keeps starting the npm launcher again. Install treg itself: ${BASE}`);
  }
  const child = spawn(bin, args, {
    stdio: 'inherit',
    env: { ...process.env, [STARTED]: [...started, bin].join(path.delimiter) },
  });
  // A terminal sends Ctrl-C to the child as well; any other sender reaches only this process.
  for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
    process.on(signal, () => {
      if (signal !== 'SIGINT' || !process.stdin.isTTY) child.kill(signal);
    });
  }
  child.on('error', (err) => fail(`treg: could not start ${bin}: ${err.message}`));
  child.on('exit', (code, signal) => {
    process.exit(signal ? 128 + os.constants.signals[signal] : code);
  });
}

function install() {
  if (windows) {
    fail('treg is not installed. Install it in PowerShell, then run this command again:',
      `  irm ${BASE}/install.ps1 | iex`);
  }
  if (process.env[INSTALLING]) fail('treg is not installed yet.');

  console.error(`treg not found — installing from ${BASE} ...`);
  const result = spawnSync('sh', ['-c', `curl -fsSL ${BASE}/install.sh | sh`], {
    stdio: 'inherit',
    env: { ...process.env, [INSTALLING]: '1' },
  });
  if (result.status !== 0) {
    console.error('\nAutomatic install failed. Install manually:');
    console.error(`  curl -fsSL ${BASE}/install.sh | sh`);
    process.exit(result.status === null ? 1 : result.status);
  }
}

let bin = findTreg();
if (!bin) {
  install();
  bin = findTreg();
}
if (!bin) {
  fail('\nThe installer finished, but no treg was found on PATH or in ~/.local/bin.',
    'If it named another folder, add that folder to PATH and retry. To install by hand:',
    `  curl -fsSL ${BASE}/install.sh | sh`);
}
run(bin);
