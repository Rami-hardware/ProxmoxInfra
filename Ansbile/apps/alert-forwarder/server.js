const express = require('express');
const axios = require('axios');
const crypto = require('crypto');

const app = express();
app.use(express.json({ limit: '10mb' }));

const DISCORD_WEBHOOK_URL = process.env.DISCORD_WEBHOOK_URL;
if (!DISCORD_WEBHOOK_URL) {
  console.error('DISCORD_WEBHOOK_URL is not set');
  process.exit(1);
}
// discordapp.com is Discord's deprecated legacy domain — webhooks created or copied
// from old docs/tools sometimes still use it, and posts to it can silently no-op
// instead of failing loudly, making misconfiguration hard to notice.
if (!/^https:\/\/discord\.com\/api\/webhooks\//.test(DISCORD_WEBHOOK_URL)) {
  console.error('DISCORD_WEBHOOK_URL does not look like a valid Discord webhook URL (expected https://discord.com/api/webhooks/...)');
  process.exit(1);
}

// Shared token for every route that writes (Alertmanager's webhook, the
// alert-fixer's /notes and /report) and for reading /notes. Unset = open, as
// before; set it (GitHub secret ALERT_FORWARDER_TOKEN) to require
// `Authorization: Bearer <token>`. /healthz stays open for the probes.
const API_TOKEN = process.env.API_TOKEN || '';
if (!API_TOKEN) {
  console.warn('API_TOKEN is not set: /alertmanager, /notes and /report accept any caller');
}

function requireToken(req, res, next) {
  if (!API_TOKEN) return next();
  const given = Buffer.from(req.get('authorization') || '');
  const want = Buffer.from(`Bearer ${API_TOKEN}`);
  if (given.length === want.length && crypto.timingSafeEqual(given, want)) return next();
  return res.status(401).send('Unauthorized');
}

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

// Fix notes let the alert-fixer agent attach a root-cause/fix report to an alert
// (keyed by its Alertmanager fingerprint). When that alert resolves, the resolved
// Discord message carries the report instead of the static alert description.
const fixNotes = new Map(); // fingerprint -> { notes, createdAt }
const FIX_NOTES_TTL_MS = 24 * 60 * 60 * 1000;

function sweepFixNotes() {
  const now = Date.now();
  for (const [fingerprint, entry] of fixNotes) {
    if (now - entry.createdAt > FIX_NOTES_TTL_MS) fixNotes.delete(fingerprint);
  }
}

// Send one chunk to Discord, respecting Discord's rate limit (429 + retry_after).
// Mentions are off unless asked for, so alert text can never ping anyone.
async function sendToDiscord(chunk, attempt = 1, mention = false) {
  try {
    const allowed_mentions = { parse: mention ? ['everyone'] : [] };
    await axios.post(DISCORD_WEBHOOK_URL, { content: chunk, allowed_mentions }, {
      headers: { 'Content-Type': 'application/json' },
      timeout: 5000
    });
  } catch (error) {
    const status = error.response?.status;

    if (status === 429 && attempt <= 3) {
      const retryAfterMs = Math.min((error.response.data?.retry_after || 1) * 1000, 10_000);
      console.warn(`Discord rate limited (attempt ${attempt}), retrying in ${retryAfterMs}ms`);
      await sleep(retryAfterMs);
      return sendToDiscord(chunk, attempt + 1, mention);
    }

    console.error('Failed to send chunk to Discord:', error.response?.data || error.message);
    throw error;
  }
}

// Pack pieces (alert messages, report paragraphs) into Discord messages of at
// most CHUNK_LIMIT chars (Discord rejects content over 2000 — or empty — with a
// 400). A piece longer than the limit is cut, at a line break where one is
// near, so one long fix report can't make the whole message bounce.
const CHUNK_LIMIT = 1900;

function splitLong(piece) {
  const parts = [];
  let rest = piece;
  while (rest.length > CHUNK_LIMIT) {
    let cut = rest.lastIndexOf('\n', CHUNK_LIMIT);
    if (cut < CHUNK_LIMIT / 2) cut = CHUNK_LIMIT;
    parts.push(rest.slice(0, cut));
    rest = rest.slice(cut).replace(/^\n+/, '');
  }
  if (rest) parts.push(rest);
  return parts;
}

function toChunks(pieces) {
  const chunks = [];
  let current = '';
  for (const part of pieces.flatMap(splitLong)) {
    if (current && current.length + 2 + part.length > CHUNK_LIMIT) {
      chunks.push(current);
      current = part;
    } else {
      current = current ? current + '\n\n' + part : part;
    }
  }
  if (current) chunks.push(current);
  return chunks.filter(c => c.trim());
}

app.post('/alertmanager', requireToken, async (req, res) => {
  const alerts = req.body?.alerts; // Express 5: no JSON body = undefined body

  if (!Array.isArray(alerts) || !alerts.length) {
    console.warn('Received alert with empty or invalid alerts array');
    return res.status(400).send('No alerts to process');
  }

  // Severity sets how loud a message is (see roles/alertmanager): firing
  // criticals get @here; warnings and resolutions are plain. Anything without a
  // warning/critical severity (e.g. the Watchdog heartbeat) is not posted.
  const posted = alerts.filter(a => ['critical', 'warning'].includes(a.labels?.severity));
  if (!posted.length) {
    return res.status(200).send('Nothing to post');
  }
  const mention = posted.some(a => a.status === 'firing' && a.labels?.severity === 'critical');

  const messages = posted.map(alert => {
    const summary = alert.annotations?.summary || alert.labels?.alertname || 'No summary';
    const status = alert.status || 'unknown';
    const icon = status === 'resolved' ? '✅' : alert.labels.severity === 'critical' ? '🔴' : '🟡';
    const description = alert.annotations?.description || '';
    const note = status === 'resolved' ? fixNotes.get(alert.fingerprint) : undefined;
    const body = note ? note.notes : description;
    const runbook = alert.annotations?.runbook_url ? `\nRunbook: <${alert.annotations.runbook_url}>` : '';
    return `${icon} **${summary}** (${alert.labels.severity}, ${status})\n${body}${runbook}`;
  });
  if (mention) messages[0] = `@here ${messages[0]}`;

  const chunks = toChunks(messages);

  // Respond to Alertmanager immediately — don't make it wait on Discord's rate limit.
  // Alertmanager's own retry-on-failure logic isn't useful here anyway (it gives up
  // after 1 attempt), so we ack receipt and handle delivery async.
  res.status(200).send(`Accepted ${posted.length} alert(s), forwarding ${chunks.length} chunk(s)`);

  let sent = 0;
  let failed = 0;
  for (const [i, chunk] of chunks.entries()) {
    try {
      await sendToDiscord(chunk, 1, mention && i === 0);
      sent++;
    } catch (error) {
      failed++;
    }
    await sleep(1200); // stay safely under Discord's ~5 requests/2s webhook limit
  }

  console.log(`Discord forwarding complete: ${sent} sent, ${failed} failed, ${chunks.length} total`);
});

app.get('/alertmanager', (req, res) => {
  res.send('Alertmanager webhook server is running');
});

app.post('/notes', requireToken, (req, res) => {
  const { fingerprint, notes } = req.body || {};
  if (!fingerprint || typeof fingerprint !== 'string' || typeof notes !== 'string' || !notes.trim()) {
    return res.status(400).send('Expected JSON body: {"fingerprint": "<alert fingerprint>", "notes": "<markdown report>"}');
  }
  sweepFixNotes();
  fixNotes.set(fingerprint, { notes: notes.trim(), createdAt: Date.now() });
  console.log(`Stored fix notes for fingerprint ${fingerprint} (map size: ${fixNotes.size})`);
  res.status(200).send('ok');
});

app.get('/notes', requireToken, (req, res) => {
  sweepFixNotes();
  res.json(Object.fromEntries([...fixNotes].map(([fingerprint, entry]) => [fingerprint, entry.notes])));
});

// /report posts a standalone investigation message to Discord. Used by the alert-fixer
// for alerts that already resolved (their resolve webhook carried no fix notes).
app.post('/report', requireToken, async (req, res) => {
  const text = typeof req.body?.text === 'string' ? req.body.text.trim() : '';
  if (!text) {
    return res.status(400).send('Expected JSON body: {"text": "<markdown report>"}');
  }

  const chunks = toChunks(text.split(/\n\n+/));

  res.status(200).send(`Accepted report, forwarding ${chunks.length} chunk(s)`);

  let sent = 0;
  for (const chunk of chunks) {
    try {
      await sendToDiscord(chunk);
      sent++;
    } catch (error) { /* logged in sendToDiscord */ }
    await sleep(1200);
  }
  console.log(`Report forwarding complete: ${sent}/${chunks.length} sent`);
});

app.get('/healthz', (req, res) => {
  res.status(200).send('ok');
});

const PORT = process.env.PORT || 3002;
app.listen(PORT, () => {
  console.log(`Alertmanager webhook server listening on port ${PORT}`);
});
