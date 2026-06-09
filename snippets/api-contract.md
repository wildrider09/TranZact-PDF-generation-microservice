# API Contract (illustrative)

> These are illustrative contracts to make the design concrete — not a full implementation.
> Auth between the Django monolith and the PDF service is IAM SigV4 / private networking
> (the monolith is the only trusted caller). End users only ever touch short-TTL presigned URLs.

## 1. Single document — synchronous fast-path

```http
POST /v1/documents
Content-Type: application/json
Idempotency-Key: 8f3c...      # de-dupes retries → never a duplicate invoice

{
  "template_id": "invoice_gst@v4",     # server-managed, versioned template
  "tenant_id": "acme-industries",
  "data": { "...": "full document data, point-in-time" },
  "options": { "page_size": "A4" }
}
```

```http
200 OK            # render finished within the 5s budget
{
  "document_id": "doc_01H...",
  "status": "READY",
  "download_url": "https://cdn.../doc_01H...pdf?X-Amz-Expires=300&...",  # short TTL
  "sha256": "9b2c...",
  "signature": { "alg": "RSASSA_PKCS1_V1_5_SHA_256", "kms_key_id": "arn:aws:kms:...", "value": "..." },
  "expires_at": "2026-06-08T12:05:00Z"
}
```

Under saturation the API returns `202 Accepted` with a `job_id` instead (shed to the fast-lane
queue) and the client polls `GET /v1/jobs/{id}` — same shape as bulk below.

## 2. Bulk — asynchronous, snapshot-isolated

Bulk data is **not** sent inline (100 docs × 500+ line items easily exceeds Lambda's 6 MB / API
Gateway's 10 MB invoke limit). Instead it's a two-step, reference-based flow:

**Step 2a — get a presigned slot for the frozen snapshot:**

```http
POST /v1/bulk/snapshot          # returns where to PUT the snapshot
{ "tenant_id": "acme-industries", "template_id": "purchase_order@v7", "count": 100 }
```

```http
200 OK
{ "snapshot_id": "snap_01HZ...", "upload_url": "https://s3...snap_01HZ...?X-Amz-...PUT...", "expires_at": "..." }
```

**Step 2b — Django reads ALL rows in one DB txn, PUTs the snapshot to S3, then triggers the job
with only the reference (a few hundred bytes):**

```http
PUT  <upload_url>               # body = { "documents": [ {client_ref, data{...}}, ...up to 100 ] }

POST /v1/bulk
Idempotency-Key: 2a90...
{
  "snapshot_id": "snap_01HZ...",        # immutable; all 100 render from THIS snapshot
  "tenant_id": "acme-industries",
  "template_id": "purchase_order@v7"
}
```

```http
202 Accepted
{
  "job_id": "job_01HZ...",
  "total": 100,
  "snapshot_id": "snap_01HZ...",
  "status_url": "/v1/jobs/job_01HZ..."
}
```

## 3. Progress + results (polled — robust on flaky connections)

```http
GET /v1/jobs/job_01HZ...
```

```http
200 OK
{
  "job_id": "job_01HZ...",
  "status": "IN_PROGRESS",        # QUEUED | IN_PROGRESS | COMPLETED | COMPLETED_WITH_FAILURES
  "total": 100,
  "completed": 87,
  "failed": [
    { "client_ref": "PO-1042", "reason": "RENDER_OOM_AFTER_RETRY" }   # the rest still delivered
  ],
  "manifest_url": "https://cdn.../job_01HZ.../manifest.json?...",      # per-file URLs + hashes
  "zip_url": "https://cdn.../job_01HZ.../bundle.zip?..."               # convenience, Range-resumable
}
```

## 4. Template management + preview (admin — see APPROACH.md Decision 9)

Templates are immutable, versioned assets (`invoice_gst@v4` → `s3://templates/invoice_gst/v4/...`).
Publishing a new version never mutates an existing one, so already-issued documents render
byte-identically forever. These endpoints are admin-scoped (template authors), not the render
hot-path.

**Publish a candidate version** (uploads markup + partials + fonts; returns a content hash):

```http
POST /v1/templates/invoice_gst/versions
{ "from_version": "v4", "notes": "add e-invoice IRN field" }
```

```http
201 Created
{ "template_id": "invoice_gst@v5", "content_sha256": "c41a...", "status": "DRAFT",
  "upload_url": "https://s3...templates/invoice_gst/v5/?X-Amz-...PUT..." }
```

**Preview a version against sample data before it can sign real documents** (the audited equivalent
of the reference service's `/debug` endpoint — validates a template *before* rollout):

```http
GET /v1/templates/invoice_gst@v5/preview        # renders sample data → PDF
Accept: application/pdf
```

```http
200 OK
Content-Type: application/pdf
%PDF-1.7 ...        # rendered with the SAME worker/fonts that production will use
```

A version only becomes renderable for real traffic once it's **baked into a deployed worker image**
(rollout = deploy, not a live data mutation); the monolith starts sending `@v5` after it goes live,
and `@v4` documents keep rendering from `@v4`.

## 5. Tamper-evidence verification

```http
POST /v1/verify
{ "document_id": "doc_01H...", "sha256": "9b2c..." }
```

```http
200 OK
{ "verified": true, "signed_at": "2026-06-08T12:00:01Z", "kms_key_id": "arn:aws:kms:..." }
```

The same check can be done fully offline with the **public** key (see `verify_pdf.py`), so a
customer or auditor can verify a PDF without trusting (or even contacting) us.
