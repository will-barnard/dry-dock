import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const env = process.env;

export const config = {
  port: Number(env.PORT || 3000),
  production: env.NODE_ENV === 'production',
  // NO_DB=1 boots without Postgres (API routes that need it answer 503).
  // `npm run check` uses it so the gate runs anywhere.
  db: env.NO_DB === '1' ? null : env.DATABASE_URL
    ? { connectionString: env.DATABASE_URL }
    : {
        host: env.DB_HOST || 'localhost',
        port: Number(env.DB_PORT || 5432),
        database: env.DB_NAME || 'app',
        user: env.DB_USER || 'postgres',
        password: env.DB_PASSWORD || '',
      },
  distDir: path.join(ROOT, 'dist'),
};
