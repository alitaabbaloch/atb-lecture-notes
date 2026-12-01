// Sends a saved audio or video file to the local server in pieces, over the same routes a recording uses.
// No chrome.* calls here, so the test page can load it too.
export const PIECE_BYTES = 4 * 1024 * 1024;

const RETRY_WAITS = [1000, 2000, 4000];   // ms before each retry of one piece
const JSON_HEADERS = { 'Content-Type': 'application/json' };

export class UploadError extends Error {
  constructor(code, message) {
    super(message || code);
    this.name = 'UploadError';
    this.code = code;   // 'empty' | 'no-audio' | 'server' | 'expired'
  }
}

export function lessonNameFromFile(name) {
  const text = String(name || '').trim();
  const dot = text.lastIndexOf('.');
  return dot > 0 ? text.slice(0, dot).trim() : text;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function readJson(res) {
  try { return await res.json(); } catch { return null; }
}

async function request(server, path, init, timeoutMs) {
  return fetch(server + path, { ...init, signal: AbortSignal.timeout(timeoutMs) });
}

// One piece. Returns the offset to go on from; throws UploadError('server') when it cannot go on.
async function sendPiece(server, sid, file, offset, pieceBytes) {
  const path = `/sessions/${encodeURIComponent(sid)}/chunks/${Math.floor(offset / pieceBytes)}`;
  const body = file.slice(offset, offset + pieceBytes);
  for (let attempt = 0; ; attempt++) {
    try {
      const res = await request(server, path, { method: 'PUT', headers: { 'X-Offset': String(offset) }, body }, 60000);
      const answer = await readJson(res);
      const have = answer && typeof answer.received_bytes === 'number' ? answer.received_bytes : null;
      if (res.status === 200 && have !== null) return have;
      if (res.status === 409) {
        if (have === null) throw new UploadError('server', 'session is not open');
        return have;   // the server holds less than we thought: send again from there
      }
      if (res.status === 404) throw new UploadError('server', 'unknown session');
    } catch (e) {
      if (e instanceof UploadError) throw e;
    }
    if (attempt >= RETRY_WAITS.length) throw new UploadError('server', 'piece did not go through');
    await sleep(RETRY_WAITS[attempt]);
  }
}

export async function uploadFile({ server, file, meta, clientId, onProgress = () => {}, pieceBytes = PIECE_BYTES }) {
  if (file.size === 0) throw new UploadError('empty');

  let opened = null;
  try {
    const res = await request(server, '/sessions', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({
        client_session_id: clientId,
        course: meta.course,
        section: meta.section,
        lesson: meta.lesson,
        teacher: meta.teacher,
        url: 'file: ' + file.name,
        speed: meta.speed,
        started_at: file.lastModified,
        filename: file.name,
      }),
    }, 15000);
    if (res.ok) opened = await readJson(res);
  } catch { /* handled below */ }
  if (!opened || typeof opened.sid !== 'string' || typeof opened.received_bytes !== 'number') {
    throw new UploadError('server', 'could not open the session');
  }
  const sid = opened.sid;
  // A closed session that does not hold the whole file was given up on by the server: the caller starts a new one.
  if (opened.state && opened.state !== 'recording' && opened.received_bytes !== file.size) throw new UploadError('expired');

  let offset = opened.received_bytes;   // a second call with the same clientId continues here
  while (offset < file.size) {
    offset = await sendPiece(server, sid, file, offset, pieceBytes);
    onProgress(Math.min(1, offset / file.size));
  }

  onProgress(1, 'preparing');
  let answer = null;
  try {
    const res = await request(server, `/sessions/${encodeURIComponent(sid)}/finish`, {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify({ total_bytes: file.size, reason: 'file' }),
    }, 30 * 60 * 1000);
    if (res.status === 200) answer = await readJson(res);
  } catch { /* handled below */ }
  if (!answer) throw new UploadError('server', 'could not finish the session');
  if (answer.empty && answer.no_audio) throw new UploadError('no-audio');
  if (answer.empty) throw new UploadError('empty');
  return { sid, job_id: answer.job_id, lesson_id: answer.lesson_id };
}
