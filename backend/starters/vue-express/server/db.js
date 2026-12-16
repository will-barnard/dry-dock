import fs from 'node:fs/promises';
import path from 'node:path';
import pg from 'pg';
import { config, ROOT } from './config.js';

let pool = null;

export function db() {
  if (!config.db) throw Object.assign(new Error('The database is disabled (NO_DB=1).'), { status: 503 });
  if (!pool) {
    pool = new pg.Pool(config.db);
    pool.on('error', (err) => console.error('[db] idle client error', err.message));
  }
  return pool;
}

export async function waitForDb(tries = 30) {
  for (let i = 1; ; i++) {
    try { await db().query('SELECT 1'); return; } catch (err) {
      if (i >= tries) throw err;
      await new Promise((r) => setTimeout(r, 1000));
    }
  }
}

// Numbered migrations from server/migrations, applied on boot and tracked in
// schema_migrations. Never rely on docker-entrypoint-initdb.d: Beachhead keeps
// postgres stateful, so an init script runs once, ever.
export async function migrate() {
  const dir = path.join(ROOT, 'server/migrations');
  await db().query('CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())');
  const done = new Set((await db().query('SELECT name FROM schema_migrations')).rows.map((r) => r.name));
  for (const file of (await fs.readdir(dir)).filter((f) => f.endsWith('.sql')).sort()) {
    if (done.has(file)) continue;
    const client = await db().connect();
    try {
      await client.query('BEGIN');
      await client.query(await fs.readFile(path.join(dir, file), 'utf8'));
      await client.query('INSERT INTO schema_migrations (name) VALUES ($1)', [file]);
      await client.query('COMMIT');
      console.log(`[db] applied ${file}`);
    } catch (err) {
      await client.query('ROLLBACK');
      throw new Error(`migration ${file} failed: ${err.message}`);
    } finally {
      client.release();
    }
  }
}
