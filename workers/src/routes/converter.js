/**
 * Converter routes — used by the PDF -> MusicXML converter that runs on a PC
 * (tools/musicxml-converter), not by the browser.
 *
 *   GET  /converter/pending?limit=N&retryFailed=1  PDFs still needing MusicXML
 *   GET  /converter/pdf/:id                        stream the PDF from R2
 *   PUT  /converter/pdf/:id/musicxml               store a .mxl, mark done
 *   POST /converter/pdf/:id/failed                 record a failed attempt
 *
 * Authenticated with a single shared token (the CONVERTER_TOKEN secret) rather
 * than a user login: the converter runs unattended, a 14-day user session would
 * expire under it, and storing an admin password on the PC would be worse. The
 * token grants only these four operations and is revoked by rotating the secret.
 * If the secret is not set, every route here answers 503.
 */

import { jsonResponse, errorResponse } from '../lib/utils.js';

const MAX_MXL_BYTES = 20 * 1024 * 1024;   // compressed MusicXML is typically < 1 MB
const MAX_PENDING   = 5000;               // the converter fetches its whole worklist at once

export async function handleConverter(request, env, path) {
  if (!env.CONVERTER_TOKEN) {
    return errorResponse('Converter is not configured on this server', 503);
  }

  if (!(await hasValidToken(request, env.CONVERTER_TOKEN))) {
    return errorResponse('Unauthorized', 401);
  }

  const method = request.method;

  // ── GET /converter/pending ────────────────────────────────────────────────
  if (path === '/converter/pending' && method === 'GET') {
    const url = new URL(request.url);
    const limit = Math.min(Math.max(parseInt(url.searchParams.get('limit') || '100', 10) || 100, 1), MAX_PENDING);
    const retryFailed = url.searchParams.get('retryFailed') === '1';

    // Untried rows only, unless asked to retry failures too. Oldest first, so a
    // run that is stopped part-way resumes where it left off.
    const where = retryFailed
      ? 'p.musicxml_r2_key IS NULL'
      : 'p.musicxml_r2_key IS NULL AND p.musicxml_status IS NULL';

    const { results } = await env.DB.prepare(`
      SELECT p.id, p.description, p.file_name, p.file_size, p.musicxml_status,
             m.title
      FROM pdf_detail p
      JOIN music_master m ON m.id = p.master_id
      WHERE ${where}
      ORDER BY p.created_at, p.id
      LIMIT ?
    `).bind(limit).all();

    const { total } = await env.DB.prepare(
      `SELECT COUNT(*) AS total FROM pdf_detail p WHERE ${where}`
    ).first();

    return jsonResponse({ items: results, total });
  }

  // ── /converter/pdf/:id[/musicxml|/failed] ─────────────────────────────────
  const match = path.match(/^\/converter\/pdf\/([^/]+)(?:\/(musicxml|failed))?$/);
  if (!match) return errorResponse('Not found', 404);

  const [, pdfId, action] = match;

  const row = await env.DB.prepare(
    'SELECT id, master_id, r2_key, musicxml_r2_key FROM pdf_detail WHERE id = ?'
  ).bind(pdfId).first();

  if (!row) return errorResponse('PDF not found', 404);

  // GET /converter/pdf/:id — the source PDF
  if (!action && method === 'GET') {
    const obj = await env.PDF_BUCKET.get(row.r2_key);
    if (!obj) return errorResponse('PDF file missing from storage', 404);

    return new Response(obj.body, {
      headers: {
        'Content-Type': 'application/pdf',
        'Content-Length': String(obj.size),
      },
    });
  }

  // PUT /converter/pdf/:id/musicxml — store the result
  if (action === 'musicxml' && method === 'PUT') {
    const body = new Uint8Array(await request.arrayBuffer());

    if (body.byteLength === 0)            return errorResponse('Empty body');
    if (body.byteLength > MAX_MXL_BYTES)  return errorResponse('MusicXML file too large', 413);

    // .mxl is a zip archive. Checking the signature stops an error page or a
    // truncated upload from being stored and marked as a successful conversion.
    if (!(body[0] === 0x50 && body[1] === 0x4b && body[2] === 0x03 && body[3] === 0x04)) {
      return errorResponse('Body is not a compressed MusicXML (.mxl) file');
    }

    const key = `musicxml/${row.master_id}/${row.id}.mxl`;

    await env.PDF_BUCKET.put(key, body, {
      httpMetadata: { contentType: 'application/vnd.recordare.musicxml' },
    });

    await env.DB.prepare(`
      UPDATE pdf_detail
      SET musicxml_r2_key = ?, musicxml_status = 'done',
          musicxml_error = NULL, musicxml_updated_at = unixepoch()
      WHERE id = ?
    `).bind(key, row.id).run();

    // Only once the database points at the new object.
    if (row.musicxml_r2_key && row.musicxml_r2_key !== key) {
      await env.PDF_BUCKET.delete(row.musicxml_r2_key);
    }

    return jsonResponse({ id: row.id, musicxml_r2_key: key, bytes: body.byteLength });
  }

  // POST /converter/pdf/:id/failed — record why this one could not be converted
  if (action === 'failed' && method === 'POST') {
    const { error } = await request.json().catch(() => ({}));
    const reason = String(error || 'Unknown error').slice(0, 2000);

    // A failure never overwrites an existing good conversion.
    if (row.musicxml_r2_key) {
      return errorResponse('PDF already has MusicXML; not marking it failed', 409);
    }

    await env.DB.prepare(`
      UPDATE pdf_detail
      SET musicxml_status = 'failed', musicxml_error = ?, musicxml_updated_at = unixepoch()
      WHERE id = ?
    `).bind(reason, row.id).run();

    return jsonResponse({ id: row.id, status: 'failed' });
  }

  return errorResponse('Not found', 404);
}

// Constant-time comparison. Hashing both sides first makes them equal length,
// which timingSafeEqual requires, without leaking the token's length.
async function hasValidToken(request, expected) {
  const header = request.headers.get('Authorization') || '';
  const given = header.startsWith('Bearer ') ? header.slice(7) : '';
  if (!given) return false;

  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest('SHA-256', enc.encode(given)),
    crypto.subtle.digest('SHA-256', enc.encode(expected)),
  ]);

  return crypto.subtle.timingSafeEqual(a, b);
}
