import fs from 'node:fs';
import path from 'node:path';
import express from 'express';
import { config } from './config.js';
import { migrate, waitForDb } from './db.js';
import { api } from './api.js';

const app = express();
app.disable('x-powered-by');
app.set('trust proxy', 1); // behind Beachhead's nginx-proxy

// Process-only: Beachhead polls this during a deploy. Never touch the DB here.
app.get('/healthz', (req, res) => res.type('text/plain').send('ok'));

app.use('/api', api);

// The built Vue app, with history-mode fallback to index.html.
const index = path.join(config.distDir, 'index.html');
app.use(express.static(config.distDir, { index: false, maxAge: config.production ? '1h' : 0 }));
app.get('*', (req, res) => {
  if (!fs.existsSync(index)) return res.status(503).type('text/plain').send('No build in dist/ — run `npm run build`.');
  res.sendFile(index);
});

app.use((err, req, res, _next) => {
  const status = err.status || 500;
  if (status >= 500) console.error(`[error] ${req.method} ${req.originalUrl}`, err);
  res.status(status).json({ error: status >= 500 && status !== 503 ? 'Something went wrong on the server.' : err.message });
});

async function boot() {
  if (config.db) {
    await waitForDb();
    await migrate();
  }
  app.listen(config.port, () => console.log(`[app] listening on :${config.port}${config.db ? '' : ' (no database)'}`));
}

boot().catch((err) => { console.error('[app] failed to start:', err); process.exit(1); });
