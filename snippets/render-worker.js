/**
 * Render worker (illustrative pseudo-code) — AWS Lambda + headless Chromium (Puppeteer).
 *
 * Design points this encodes (see APPROACH.md §4):
 *  - ONE render per invocation, fresh browser context → an OOM/crash is isolated to one doc.
 *  - Pre-flight row-count routing happens BEFORE this (≥200 rows → heavy function/queue).
 *  - Hard timeout + memory awareness; failures are retryable via SQS, then DLQ.
 *  - Renders are a pure function of an IMMUTABLE snapshot → consistent + idempotent.
 *  - SHA-256 + KMS asymmetric signature embedded → tamper-evidence.
 */

const chromium = require('@sparticuz/chromium');   // maintained Chromium layer for Lambda
const puppeteer = require('puppeteer-core');
const crypto = require('crypto');

const RENDER_TIMEOUT_MS = 25_000;
const HEAVY_ROW_THRESHOLD = 200;

exports.handler = async (event) => {
  // SQS batch (usually 1); each record = one document task referencing an immutable snapshot.
  for (const record of event.Records) {
    const task = JSON.parse(record.body);
    // task = { jobId, documentId, tenantId, templateId, snapshotId, clientRef, isHeavy }

    // 1) Load the FROZEN snapshot (never re-read the ERP) → consistency + idempotency.
    const data = await loadSnapshotItem(task.snapshotId, task.documentId);

    // 2) Defensive routing: if a doc slipped onto the standard lane but is large,
    //    fail fast so SQS re-drives it to the heavy lane instead of OOM-crashing here.
    if (!task.isHeavy && rowCount(data) >= HEAVY_ROW_THRESHOLD) {
      throw new RouteToHeavyError(task);   // visible on standard fn → redrive to heavy queue
    }

    const html = await renderTemplate(task.templateId, data);  // pinned fonts + template version

    let browser;
    try {
      browser = await puppeteer.launch({
        args: [...chromium.args, '--no-sandbox', '--disable-dev-shm-usage'],
        executablePath: await chromium.executablePath(),
        headless: chromium.headless,
      });

      // Fresh, isolated context per render — nothing is shared across documents.
      const context = await browser.createBrowserContext();
      const page = await context.newPage();

      // For very large tables, render paginated chunks so layout memory stays bounded
      // (set inside the template via CSS paged media; chunking helper omitted for brevity).
      await page.setContent(html, { waitUntil: 'networkidle0', timeout: RENDER_TIMEOUT_MS });

      const pdf = await page.pdf({
        format: task.options?.pageSize ?? 'A4',
        printBackground: true,
        timeout: RENDER_TIMEOUT_MS,
        footerTemplate: snapshotStampFooter(task.snapshotId), // stamp snapshot id/time for audit
        displayHeaderFooter: true,
      });

      // 3) Tamper-evidence: hash, then sign the hash with a KMS asymmetric private key.
      const sha256 = crypto.createHash('sha256').update(pdf).digest('hex');
      const signature = await kmsSign(sha256);                // private key never leaves KMS
      const signedPdf = embedSignatureMetadata(pdf, sha256, signature);

      // 4) Persist: hot copy (presignable) + immutable WORM compliance copy.
      const key = `${task.tenantId}/${task.jobId}/${task.documentId}.pdf`;
      await s3PutObject(HOT_BUCKET, key, signedPdf, { sha256 });
      await s3PutObject(WORM_BUCKET, key, signedPdf, { objectLock: '7y' });

      // 5) Progress: atomic increment; if last one, trigger zip + manifest assembly.
      await markDocumentDone(task.jobId, task.documentId, { sha256, key });

    } catch (err) {
      // Standard worker OOM/timeout → throw so SQS retries; after maxReceiveCount → DLQ,
      // where it's recorded as a `failed` entry on the job (partial success preserved).
      await recordAttempt(task, err);
      throw err;
    } finally {
      if (browser) await browser.close();   // always reclaim the process
    }
  }
};
