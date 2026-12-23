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

// Set on the treg this starts, as `<launchers in a row>:<time>`. A version manager's shim (Volta,
// asdf) can lead back here without naming this package; so can an agent that `treg claude` started,
// and there the treg between is real. A launcher that finds it asks each candidate which one it is.
const CHAIN = 'TREG_NPM_LAUNCHER_CHAIN';
const CHAIN_MS = 60_000;
const MAX_CHAIN = 12;
const [count, since] = (process.env[CHAIN] || '').split(':').map(Number);
const chain = Number.isInteger(count) && Date.now() - since < CHAIN_MS ? count : 0;
const PROBE = 'TREG_NPM_LAUNCHER_PROBE';
const PROBE_ANSWER = 'treg-npm-launcher';
// The installer runs `treg` itself, which can be this launcher: it must not install again.
const INSTALLING = 'TREG_NPM_LAUNCHER_INSTALLING';

function fail(...lines) {
  for (const line of lines) console.error(line);
  process.exit(1);
}

// npm links a command to the package's file; pnpm writes a shell script that runs it.
function isLauncher(file) {
  const real = fs.realpathSync(file);
  if (real === fs.realpathSync(__filename)) return true;
  if (real.endsWith('/@superdesign/treg/bin/treg.js')) return true;
  const head = Buffer.alloc(65536);
  const fd = fs.openSync(file, 'r');
  try {
    const text = head.toString('latin1', 0, fs.readSync(fd, head, 0, head.length, 0));
    return text.startsWith('#!') && /^[^#\n]*\/@superdesign\/treg\/bin\/treg\.js/m.test(text);
  } finally {
    fs.closeSync(fd);
  }
}

function leadsBack(file) {
  const { stdout } = spawnSync(file, ['--version'], {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'ignore'],
    timeout: 10_000,
    env: { ...process.env, [PROBE]: '1', TREG_NO_AUTO_UPDATE: '1', TREG_TELEMETRY: '0' },
  });
  return (stdout || '').includes(PROBE_ANSWER);
}

function usable(file) {
  try {
    if (!fs.statSync(file).isFile()) return false;
    fs.accessSync(file, fs.constants.X_OK);
  } catch {
    return false;
  }
  try {
    if (isLauncher(file)) return false;
  } catch {
    // executable but not readable: not a file npm wrote
  }
  return !chain || !leadsBack(file);
}

function findTreg() {
  // On Windows every treg is a treg.exe; npm's own shims are treg, treg.cmd and treg.ps1.
  const name = windows ? 'treg.exe' : 'treg';
  const dirs = (process.env.PATH || '').split(path.delimiter).filter(Boolean);
  // common install location not always on npm's PATH
  dirs.push(path.join(os.homedir(), '.local', 'bin'));
  return dirs.map((dir) => path.resolve(dir, name)).find(usable);
}

function hasTerminal() {
  if (windows) return true; // SIGINT exists there only as a console's Ctrl-C
  try {
    fs.closeSync(fs.openSync('/dev/tty', 'r'));
    return true;
  } catch {
    return false;
  }
}

function run(bin) {
  if (chain >= MAX_CHAIN) {
    fail(`treg: ${bin} keeps starting the npm launcher again. Install treg itself: ${BASE}`);
  }
  // A terminal sends Ctrl-C to the child as well, whatever stdin is; without one, a signal reaches
  // only this process.
  const terminal = hasTerminal();
  let child;
  for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
    process.on(signal, () => {
      if (!child) process.exit(128 + os.constants.signals[signal]);
      if (signal !== 'SIGINT' || !terminal) child.kill(signal);
    });
  }
  // One turn of the event loop first: a signal that came before the child exists ends the launcher.
  setImmediate(() => {
    child = start(bin);
  });
}

function start(bin) {
  const child = spawn(bin, args, {
    stdio: 'inherit',
    env: { ...process.env, [CHAIN]: `${chain + 1}:${Date.now()}` },
  });
  child.on('error', (err) => fail(`treg: could not start ${bin}: ${err.message}`));
  child.on('exit', (code, signal) => {
    process.exit(signal ? 128 + os.constants.signals[signal] : code);
  });
  return child;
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

if (process.env[PROBE] && args[0] === '--version') {
  console.log(PROBE_ANSWER);
  process.exit(0);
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
