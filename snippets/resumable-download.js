/**
 * resumable-download.js — client helper for unreliable SMB connections (illustrative).
 *
 * Targets the stated failure: "bulk downloads of 50+ PDFs frequently fail midway."
 * Strategy (APPROACH.md §4 Decision 5):
 *   - Download each file INDIVIDUALLY from the manifest (not one giant zip).
 *   - Resume a dropped file from the last byte using an HTTP Range request.
 *   - Retry only the files that actually failed, with exponential backoff.
 *   - Verify each file's SHA-256 against the manifest (integrity end-to-end).
 */

async function downloadBulk(manifestUrl, { maxRetries = 5, onProgress } = {}) {
  const manifest = await (await fetch(manifestUrl)).json();
  const results = [];
  let done = 0;

  for (const file of manifest.files) {
    // file = { client_ref, url, size, sha256 }
    let attempt = 0;
    while (true) {
      try {
        const bytes = await downloadWithResume(file.url, file.size);
        if (await sha256Hex(bytes) !== file.sha256) throw new Error('checksum mismatch');
        results.push({ ref: file.client_ref, ok: true, bytes });
        break;
      } catch (err) {
        if (++attempt > maxRetries) {
          results.push({ ref: file.client_ref, ok: false, error: String(err) });
          break;                       // skip this file; the rest still download
        }
        await sleep(Math.min(1000 * 2 ** attempt, 15000));   // exponential backoff
      }
    }
    onProgress?.(++done, manifest.files.length);
  }
  return results;                      // caller can re-request presigned URLs for the failed refs
}

/** Resume a single object using Range; assembles chunks until `size` bytes are received. */
async function downloadWithResume(url, size) {
  const chunks = [];
  let received = 0;
  while (received < size) {
    const resp = await fetch(url, { headers: { Range: `bytes=${received}-` } });
    if (!resp.ok && resp.status !== 206) throw new Error(`HTTP ${resp.status}`);
    const buf = new Uint8Array(await resp.arrayBuffer());
    chunks.push(buf);
    received += buf.byteLength;
    if (buf.byteLength === 0) throw new Error('stalled');  // connection died → outer retry/resume
  }
  return concat(chunks);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
