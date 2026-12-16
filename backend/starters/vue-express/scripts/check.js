#!/usr/bin/env node
// npm run check               build, boot without a database, request the app
// npm run check -- --no-build reuse dist/
// npm run check -- --json     machine-readable result
//
// The gate dry-dock's validator runs after every change, and the smoke test
// to run before calling a change done. Exit 1 on any failure.
import fs from 'node:fs/promises';
import net from 'node:net';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const args = new Set(process.argv.slice(2));
const items = [];
const add = (status, label, detail) => items.push({ status, label, ...(detail ? { detail } : {}) });
const tail = (s, n = 40) => String(s).trim().split('\n').slice(-n).join('\n');

function run(cmd, cmdArgs) {
  return new Promise((resolve) => {
    const child = spawn(cmd, cmdArgs, { cwd: ROOT, stdio: ['ignore', 'pipe', 'pipe'] });
    let out = '';
    child.stdout.on('data', (d) => { out += d; });
    child.stderr.on('data', (d) => { out += d; });
    child.on('error', (err) => resolve({ code: 1, out: String(err) }));
    child.on('close', (code) => resolve({ code, out }));
  });
}

const freePort = () => new Promise((resolve, reject) => {
  const srv = net.createServer();
  srv.on('error', reject);
  srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
});

let child = null;
try {
  if (args.has('--no-build')) {
    try { await fs.access(path.join(ROOT, 'dist/index.html')); } catch { add('fail', '--no-build given but there is no dist/'); }
  } else {
    const { code, out } = await run(process.platform === 'win32' ? 'npm.cmd' : 'npm', ['run', 'build', '--silent']);
    if (code === 0) add('pass', 'Build succeeded'); else add('fail', 'npm run build failed', tail(out));
  }

  if (!items.some((i) => i.status === 'fail')) {
    const port = await freePort();
    const env = { PATH: process.env.PATH, HOME: process.env.HOME, NODE_ENV: 'production', PORT: String(port), NO_DB: '1' };
    child = spawn(process.execPath, ['server/index.js'], { cwd: ROOT, env, stdio: ['ignore', 'pipe', 'pipe'] });
    let out = '';
    let stderr = '';
    let exited = null;
    child.stdout.on('data', (d) => { out += d; });
    child.stderr.on('data', (d) => { out += d; stderr += d; });
    child.on('exit', (c) => { exited = c; });
    const base = `http://127.0.0.1:${port}`;
    let up = false;
    for (const deadline = Date.now() + 20e3; Date.now() < deadline && exited === null;) {
      try { if ((await fetch(`${base}/healthz`)).ok) { up = true; break; } } catch { /* not yet */ }
      await new Promise((r) => setTimeout(r, 200));
    }
    if (!up) add('fail', exited !== null ? `The server exited on boot (code ${exited})` : 'The server never answered /healthz', tail(out));
    else {
      add('pass', 'Server boots');
      const home = await fetch(`${base}/`);
      const html = await home.text();
      if (home.status !== 200 || !html.includes('id="app"')) add('fail', `GET / returned ${home.status} without the app shell`);
      else add('pass', 'GET / serves the app');
      // Every script and stylesheet the shell references must exist.
      const refs = [...html.matchAll(/(?:src|href)="(\/[^"]+)"/g)].map((m) => m[1]);
      const broken = [];
      for (const r of refs) { const res = await fetch(base + r); await res.arrayBuffer(); if (!res.ok) broken.push(`${r} → ${res.status}`); }
      if (broken.length) add('fail', `${broken.length} broken asset(s)`, broken.join('\n')); else add('pass', `Assets OK (${refs.length})`);
      const deep = await fetch(`${base}/some/deep/link`); await deep.arrayBuffer();
      if (deep.status !== 200) add('fail', `History-mode fallback returned ${deep.status}`);
      const missing = await fetch(`${base}/api/does-not-exist`); await missing.arrayBuffer();
      if (missing.status !== 404) add('fail', `Unknown API routes return ${missing.status}, not 404`);
      await new Promise((r) => setTimeout(r, 150));
      if (stderr.trim()) add('fail', 'The server logged errors', tail(stderr, 30));
    }
  }
} catch (err) {
  add('fail', 'The check itself crashed', err.stack || String(err));
} finally {
  child?.kill('SIGTERM');
}

const failures = items.filter((i) => i.status === 'fail').length;
if (args.has('--json')) console.log(JSON.stringify({ ok: !failures, items }, null, 2));
else {
  for (const i of items) {
    console.log(`${i.status.toUpperCase().padEnd(4)}  ${i.label}`);
    if (i.detail && i.status !== 'pass') console.log(i.detail.split('\n').map((l) => `      ${l}`).join('\n'));
  }
  console.log(failures ? `\n${failures} check(s) failed.` : '\nAll checks passed.');
}
process.exitCode = failures ? 1 : 0;
