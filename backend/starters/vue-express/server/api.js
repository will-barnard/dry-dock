import express from 'express';
import { db } from './db.js';

export const api = express.Router();
api.use(express.json({ limit: '1mb' }));

// Example resource. Replace it; keep the shape: validate input, parameterised
// SQL, errors passed to next().
api.get('/notes', async (req, res, next) => {
  try { res.json((await db().query('SELECT id, text, created_at FROM notes ORDER BY id DESC LIMIT 200')).rows); } catch (err) { next(err); }
});

api.post('/notes', async (req, res, next) => {
  try {
    const text = String(req.body?.text || '').trim();
    if (!text) return res.status(422).json({ error: 'text is required' });
    if (text.length > 2000) return res.status(422).json({ error: 'text is too long' });
    const { rows } = await db().query('INSERT INTO notes (text) VALUES ($1) RETURNING id, text, created_at', [text]);
    res.status(201).json(rows[0]);
  } catch (err) { next(err); }
});

api.use((req, res) => res.status(404).json({ error: 'Not found' }));
