// B11 diagnostic: which launch-env rewrites make Chrome 158 refuse
// --remote-debugging-pipe with
// "DevTools remote debugging requires a non-default data directory".
//
// Chrome is launched directly (never the user profile) with an explicit,
// throwaway --user-data-dir. This script is evidence tooling, not product code.
//
// Usage: node b11-userprofile-probe.mjs "<chrome.exe>" <output.json>

import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const chrome = process.argv[2];
const outPath = process.argv[3];
if (!chrome) throw new Error('missing chrome path');

const realProfile = process.env.USERPROFILE;
const sandbox = mkdtempSync(join(tmpdir(), 'b11-up-probe-'));
const sandboxHome = join(sandbox, 'home');
mkdirSync(sandboxHome, { recursive: true });
const junction = join(sandbox, 'junction-home');
let junctionOk = true;
try {
  symlinkSync(realProfile, junction, 'junction');
} catch (error) {
  junctionOk = false;
  console.error(`junction unavailable: ${error.message}`);
}

function run(label, { userProfile, home, profile, envOverrides = {} }) {
  return new Promise((resolve) => {
    if (!profile) profile = mkdtempSync(join(sandbox, 'profile-'));
    const args = [
      '--headless=new',
      '--disable-gpu',
      '--no-first-run',
      '--no-default-browser-check',
      '--disable-background-networking',
      '--disable-breakpad',
      '--disable-extensions',
      '--no-proxy-server',
      '--remote-debugging-pipe',
      `--user-data-dir=${profile}`,
    ];
    const env = { ...process.env, ...envOverrides };
    if (userProfile === null) delete env.USERPROFILE;
    else env.USERPROFILE = userProfile;
    if (home === null) delete env.HOME;
    else env.HOME = home;
    let stderr = '';
    const child = spawn(chrome, args, {
      stdio: ['ignore', 'ignore', 'pipe', 'pipe', 'pipe'],
      env,
      windowsHide: true,
    });
    child.stderr.on('data', (chunk) => {
      stderr += chunk.toString();
    });
    const timer = setTimeout(() => {
      try {
        child.kill();
      } catch {}
    }, 4000);
    child.on('exit', (code, signal) => {
      clearTimeout(timer);
      resolve({
        label,
        refusal: stderr.includes(
          'DevTools remote debugging requires a non-default data directory'
        ),
        exit: `${code}/${signal}`,
        stderrTail: stderr.trim().slice(-220),
      });
    });
    child.on('error', (error) => {
      clearTimeout(timer);
      resolve({ label, spawnError: error.message });
    });
  });
}

const freshProfile = () => mkdtempSync(join(sandbox, 'profile-'));
const cases = [
  ['USERPROFILE=OS', { userProfile: realProfile, home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=OS+trailing', { userProfile: `${realProfile}\\`, home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=OS+dotdot', { userProfile: `${realProfile}\\AppData\\..`, home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=OS+lowercase', { userProfile: realProfile.toLowerCase(), home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=OS+forward-slash', { userProfile: realProfile.replace(/\\/g, '/'), home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=junction-to-OS', { userProfile: junction, home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=sandbox-home', { userProfile: sandboxHome, home: sandboxHome, profile: freshProfile() }],
  ['USERPROFILE=sandbox+LOCALAPPDATA=real', { userProfile: sandboxHome, home: sandboxHome, profile: freshProfile(), envOverrides: { LOCALAPPDATA: process.env.LOCALAPPDATA } }],
  ['USERPROFILE=unset', { userProfile: null, home: sandboxHome, profile: freshProfile() }],
];
const casesToRun = cases.filter(
  ([label]) => junctionOk || label !== 'USERPROFILE=junction-to-OS'
);
const results = [];
for (const [label, options] of casesToRun) {
  results.push(await run(label, options));
}
const summary = {
  chrome,
  osProfile: realProfile,
  sandbox,
  junctionCreated: junctionOk,
  results,
};
const text = JSON.stringify(summary, null, 2);
if (outPath) writeFileSync(outPath, text, 'utf8');
console.log(text);
rmSync(sandbox, { recursive: true, force: true });
