# PDF Generation Microservice — System Design (TranZact SD-II Take-Home)

A system design for a PDF generation microservice for TranZact's ERP: single + bulk (up to 100)
purchase orders and invoices from JSON, rendered with Puppeteer, serving Indian SMBs, integrated
with an existing single-EC2 Django monolith **without re-architecting it**.

## TL;DR of the design

- **Serverless render** on AWS Lambda + headless Chromium — scales 0 → ~83 concurrent → 0, so we
  pay nothing for the ~98% idle time a peak-sized fleet would waste, and never touch the monolith.
- **Async core + synchronous fast-path for singles** over **SQS lanes** (single / bulk / heavy +
  DLQ) so a 100-doc bulk job can't starve a user waiting on one invoice.
- **Data consistency** via an **immutable point-in-time snapshot** — every render is a pure function
  of frozen input, so doc #1 and doc #100 always agree. No locks, no monolith changes.
- **OOM cliff** handled by **pre-flight row-count routing + per-invocation isolation + paginated
  rendering + graceful partial success** (the batch delivers the 99 that worked).
- **Unreliable downloads** handled by a **per-file presigned manifest + HTTP Range resume**, so a
  drop retries one file, not the whole 50-file zip.
- **Tamper-evidence** via **SHA-256 + KMS asymmetric signature + S3 Object Lock (WORM)**, verifiable
  offline with the public key.
- **Deterministic output** via **versioned, content-addressed templates + pinned fonts baked into
  the worker image** — `invoice_gst@v4` renders byte-identically forever (so a template edit can't
  retroactively alter an issued GST invoice, and the signature stays meaningful). See `APPROACH.md`
  Decision 9.
- **Cost:** ~**$11/customer/month** vs the ₹12,500 (~$150) budget — the budget is *not* the binding
  constraint (see the load/budget reconciliation in `APPROACH.md` §3.6 and §8).

## Repository layout

```
.
├── APPROACH.md                  # ← primary deliverable (template-filled, heavily weighted)
├── ai-chat-transcript.md        # ← deliverable #3: full AI conversation (export via /transcript save)
├── architecture-diagram.svg     # ← architecture diagram (vector)
├── architecture-diagram.png     # ← same diagram, rendered raster
├── diagram/
│   └── gen_diagram.py           # script that generates the diagram (reproducible)
└── snippets/                    # optional, to make the design concrete
    ├── api-contract.md          # single / bulk / status / verify HTTP contracts
    ├── render-worker.js         # Lambda + Puppeteer worker pseudo-code (isolation, signing)
    ├── invoice-template.html    # GST invoice template (paged media for large tables)
    ├── resumable-download.js    # client helper: per-file Range-resume + retry
    └── verify_pdf.py            # offline tamper-evidence verification with the public key
```

---

## Submission checklist (for me, the author)

- [✅] Push this repo to a **private** GitHub repository.
- [✅] Add collaborators **`sun337`** and **`rss-holmes`**.
- [✅] Export the AI transcript (`/transcript save ai-chat-transcript.md`) and commit it to the repo root (referenced from `APPROACH.md` §5).
- [?] Reply to the assessment email with the repository link.

