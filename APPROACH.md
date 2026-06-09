# Approach Document — PDF Generation Microservice

> Context: PDF generation microservice for TranZact's ERP. Generates purchase orders and
> invoices (single + bulk up to 100) from JSON payloads using Puppeteer + HTML templates,
> serving SMB customers in India. Must integrate with an existing single-EC2 Django monolith
> without re-architecting it.

---

## 1. Initial Understanding

> Before using any AI tools or doing research, what was your initial read of this problem?
> What did you think the hard parts were?

My first read: this is **not really a "how do I make a PDF" problem** — `puppeteer.pdf()` solves
that in 10 lines. It's a **capacity, isolation, and failure-handling problem dressed up as a
rendering task**. The interesting work is everything around the render call.

What I flagged as the genuinely hard parts, in priority order:

1. **Resource isolation vs the monolith.** Each render needs ~400MB and a full Chromium process.
   The monolith runs on a single `r6i.large` (2 vCPU / 16GB) that also serves the ERP. If I put
   rendering anywhere near that box, a burst of PDFs takes down the whole ERP. The compute for
   rendering *must* live somewhere else and scale independently. This is the load-bearing decision.

2. **Bursty concurrency, not throughput.** 1000 single/min + bulk means tens of renders running at
   once. At ~400MB working set (and realistically ~1.5–2GB once you count Chromium + Node + page
   DOM), concurrency — not CPU-seconds — is the constraint that decides cost and architecture.

3. **The OOM cliff is a correctness problem, not a tuning problem.** "500+ rows crashes Puppeteer"
   means a *subset of legitimate documents will never render* on the default path. Throwing more
   RAM at it only moves the cliff; it doesn't remove it. This needs routing + graceful degradation
   + partial success, not a bigger instance.

4. **Data consistency for bulk is a snapshot problem.** If the 87th PDF reads different data than
   the 1st, the root cause is that rendering is reading *mutable* state over a 3-minute window. The
   fix is to make every render a pure function of immutable, point-in-time input.

5. **The download is as failure-prone as the render.** SMBs on flaky connections + a single 50MB
   zip = guaranteed mid-download failures. The delivery layer needs to be resumable and
   retry-at-the-file-level, which is an explicit design surface, not an afterthought.

6. **Tamper-evidence** sounded like the easiest requirement (hash it), but "prove it wasn't
   modified" implies *non-repudiation*, which nudges toward signing, not just hashing.

I also suspected the stated numbers wouldn't be internally consistent (1000/min vs a 30k/month
budget). I parked that to verify with real math in §3 rather than assume — and it turned out to be
the most important thing to call out.

---

## 2. Assumptions & Clarifying Questions

### Assumptions I made (and why)

| # | Assumption | Why / impact if wrong |
|---|------------|----------------------|
| A1 | **The monolith pushes a point-in-time data snapshot to the PDF service** (push model); the PDF service never reads the ERP DB. For **single** docs the (small) data rides in the request body; for **bulk** the monolith first writes the frozen snapshot to S3 (presigned PUT) and the request carries only a `snapshot_id` reference (see Decision 3 and §3.5 for why — request-size limits). | This is the single most important assumption. It (a) decouples the service, (b) keeps load off the RDS, and (c) makes data-consistency trivial (see §4 Decision 3). If wrong (service must pull from ERP), consistency and coupling get much harder. |
| A2 | "**1000 single requests/min**" is an **aggregate, bursty peak across all tenants**, not sustained, and not per-customer. | 1000/min sustained = ~10.5M PDFs/month, which is irreconcilable with a "30,000 PDFs/month" customer. See §3. |
| A3 | The **₹12,500 / $150 budget is the marginal cost attributable to one customer** doing 30k/month, not the platform's total fixed cost. | Drives the choice of a pay-per-use (serverless) model where per-customer cost is cleanly attributable. |
| A4 | Region is **`ap-south-1` (Mumbai)**; FX ≈ **₹83 / $1** so ₹12,500 ≈ $150. | All cost math uses Mumbai list prices. |
| A5 | "**Single download starts within 5s**" = the PDF is available to download (time-to-first-byte / link ready) within 5s of the request, not "the full file lands in 5s." | 2–3s render fits; full multi-MB download over a slow line obviously can't be guaranteed in 5s. |
| A6 | Templates (PO, invoice) are **server-managed and versioned by us** (storage/versioning/preview mechanism in **Decision 9**); the payload carries data only. | Lets us pin fonts/markup for deterministic, legally-consistent output. |
| A7 | Compliance retention ≈ **7 years** (GST records), but PDFs are "hot" only for ~30 days. | Drives the lifecycle-to-Glacier-Deep-Archive cost model. |
| A8 | Service-to-service auth (Django → PDF API) uses **IAM SigV4 / private networking**; the monolith is the only trusted caller. | End users never call the PDF API directly; they only download via short-lived presigned URLs. |
| A9 | "Tamper-evident" means **integrity + non-repudiation we can demonstrate**, not full legal digital-signature-certificate (DSC) validity. | If full GST DSC validity is required, we'd integrate an eMudhra/HSM signer — noted as future work. |

### Questions I'd ask the product team / eng lead before building

1. **Is 1000/min per-tenant or platform-wide? Sustained or a short burst?** This single answer
   swings the architecture and the cost model by 100x. (My math says it can't be per-customer
   sustained given the budget.)
2. **Does the $150 budget cover one customer's marginal cost, or the entire platform?** And how
   many tenants are we sizing for?
3. **Do the invoices need legally-valid digital signatures (DSC/eMudhra)**, or is cryptographic
   integrity + an audit trail sufficient for the compliance team?
4. **What's the bulk completion SLO?** "Reasonable time" for 100 docs — is < 60s acceptable, or do
   they expect near-instant?
5. **Who owns templates, how often do they change, and do they need localization** (regional
   languages, currency/number formats)? Font availability directly affects render correctness.
6. **What's the legal retention period and is there a legal-hold / right-to-erasure requirement?**
   (WORM 7-year retention can conflict with data-deletion requests.)
7. **Is there an existing identity system** I can use to scope downloads per tenant/user, or do I
   own access control entirely?
8. **Could bulk size grow beyond 100?** Designing for 100 vs 10,000 are different problems.
9. **DR / multi-region expectations?** (I'm assuming single-region to start.)

---

## 3. Capacity Planning & Math

> This section is where I caught the most important issue in the brief. I'll do the math honestly
> first, then reconcile it.

### 3.1 Arrival rate (peak)

| Source | Rate | PDFs/min | PDFs/sec |
|--------|------|----------|----------|
| Single | 1000 req/min × 1 PDF | 1000 | 16.7 |
| Bulk | 10 req/min × 100 PDFs | 1000 | 16.7 |
| **Peak total** | | **~2000 PDFs/min** | **~33.3 PDFs/sec** |

The bulk path is easy to under-count: 10 bulk/min *looks* small but is **as much load as all the
single traffic combined**. That's why bulk gets its own throttled lane (§4 Decision 1) — so a
couple of large bulk jobs can't starve the latency-sensitive single requests.

### 3.2 Concurrency (the real constraint) — Little's Law

```
L (concurrent renders) = λ (arrival rate) × W (service time)
L = 33.3 PDFs/sec × 2.5 s  ≈  83 concurrent renders at peak
```

So at peak we need **~83 PDFs rendering simultaneously**. This is the number that decides
everything.

Splitting it by lane: the **single** fast-path needs `16.7/s × 2.5s ≈ 42` concurrent renders at
peak, and bulk needs the other ~41. The 42 is the number that sets how much **warm** capacity the
single path needs to hold its 5s SLO (see §3.7).

### 3.2a Warm capacity is a *platform* cost, not a per-customer one

To hold the **5s single SLO** under a Chromium cold start (~1–3s), the single fast-path wants warm
workers near its peak concurrency (~40), not 1–2. This looks like it would blow the budget — but it
**doesn't**, because of the load/budget split I unpack in §3.6:

- The **1000/min peak (→ ~40 warm singles)** is a **platform-wide** figure across *all* tenants. So
  the warm pool is a **fixed platform cost amortized across every customer**, not charged to one.
- The **₹12,500/$150 budget is one customer's marginal cost** at 30k/month. A single customer's
  share of a ~40-instance warm pool is pennies (their slice of the burst), not 40 dedicated
  instances.

I therefore size the warm pool against the **platform peak** (§3.7) but attribute only a tenant's
*marginal* usage to the per-customer bill (§8). Conflating the two is exactly the trap that makes a
serverless design look unaffordable — so I keep them on separate ledgers throughout.

### 3.3 Memory

- Spec says ~400MB *temporary* per render. In practice a headless-Chromium + Node + page-DOM
  invocation needs **~1.5–2GB** to be safe (the 400MB is the transient spike on top of the
  Chromium/Node baseline). I provision **2GB standard / 4–6GB heavy**. **This 1.5–2GB is an
  engineering estimate, not a measured number** — it's the one figure I'd validate first with a real
  peak-RSS benchmark (§6) before locking the Lambda memory size, since memory directly sets both the
  OOM ceiling and the GB-s cost.
- Peak fleet memory = `83 × 2GB ≈ 166 GB` of RAM **in flight at the same time**.

**This is the punchline for the compute decision:**

| Option | What 166GB peak implies | Idle cost |
|--------|------------------------|-----------|
| On the existing EC2 | Impossible — it has 16GB and runs the ERP. Would OOM-kill the monolith. | n/a |
| Dedicated EC2 ASG | ~11 × `r6i.large` or ~3 × `r6i.4xlarge` **always on** to absorb bursts | High — you pay for 166GB even at 2am |
| **AWS Lambda** | AWS provisions per-invocation; **you pay only for the 83 × 2.5s actually used** | **~zero** |

Because the load is **bursty** (peak 33/s, but only 30k/month ≈ ~0.7/s average — see §3.6), an
always-on fleet sized for peak sits ~98% idle. Serverless (Lambda) is the natural fit: it scales
0 → 83 → 0 and bills per millisecond. 83 concurrent is comfortably inside Lambda's default 1000
account concurrency and burst limits.

### 3.4 Storage

- 30k PDFs/month × ~0.5MB avg = **~15 GB/month** of new objects.
- Hot for ~30 days in S3 Standard, then lifecycle → **Glacier Deep Archive** for the 7-year
  compliance tail. Deep Archive at ~$0.0018/GB makes even years of accumulation negligible.

### 3.5 Network / bandwidth

- Egress = downloads = 30k × 0.5MB = **~15 GB/month** per customer, served via CloudFront.
- Inbound payloads: a 100-doc bulk request with full data (500+ line items each) is easily
  **multiple–tens of MB**, which collides with hard front-door limits — **Lambda synchronous invoke
  payload 6 MB**, API Gateway 10 MB, ALB body limits. So bulk **never** inlines the data: the
  monolith writes the frozen snapshot to **S3 (presigned PUT)** and the API call carries only a
  `snapshot_id` (a few hundred bytes). Single docs are small enough to inline. This is why the
  bulk-ingress path in Decision 3 / the API contract is reference-based, not payload-based.

### 3.6 Queue depth & the load/budget reconciliation (the catch)

Average sustained rate from the **budget's own number**:

```
30,000 PDFs/month ÷ (30 days × 24 h × 3600 s) ≈ 0.0116 PDFs/sec  (≈ 0.7/min average)
Even compressed into 8 business-hours × 22 working days:
30,000 ÷ (22 × 8 × 60) ≈ 2.8 PDFs/min average
```

**This is ~700× lower than the 1000/min "peak."** The two numbers describe different things:

- **1000/min** is a *platform-wide, bursty peak* (many tenants, spiky moments like month-end GST
  filing).
- **30,000/month** is *one customer's sustained volume*, and is what the **budget** is tied to.

**Why this matters / what I did about it:**
- I designed for the **1000/min concurrency peak** (because that's the real engineering challenge),
  but I cost the system against the **per-customer 30k/month** figure (because that's what the
  budget governs).
- A pay-per-use serverless model lets me do both: I provision nothing for the peak (Lambda absorbs
  it) and the per-customer bill is just their actual usage. An always-on fleet would force me to
  divide a large fixed peak-sized cost across customers — and *that* is what would blow the $150
  budget, not the rendering itself.
- **Conclusion I'd put in front of the team:** the budget is not the hard part. As §8 shows, a
  fully serverless design lands around **$11/customer/month — ~13% of the budget** — and would
  still fit the budget at **10× the volume**. The hard parts are peak concurrency, the OOM cliff,
  consistency, and unreliable downloads. If anyone is optimizing this design for cost first, they're
  optimizing the wrong axis.

Queue depth itself: as long as worker scaling keeps pace, steady-state depth ≈ 0. During a burst
that briefly exceeds Lambda's scale-up rate, SQS buffers (effectively unbounded) and the single
fast-lane is prioritized so user-facing latency is protected while bulk drains slightly slower.

### 3.7 Warm-pool sizing for the 5s single SLO (platform)

Cold-start math for the single fast-path: a Chromium-container cold start is ~1–3s; on top of a ~3s
render that can reach ~4–6s and breach the 5s "start" SLO on a cold invoke. So singles need enough
**provisioned (warm) concurrency** to absorb the platform peak without cold starts:

```
warm singles needed ≈ peak single concurrency ≈ 42  (with headroom, ~45–50)
```

This is a **platform fixed cost** (see §3.2a), tuned from real cold-start measurements (§6), and
sits well inside Lambda's 1000 account concurrency. Bulk renders are latency-tolerant, so they run
**on-demand** (cold starts acceptable) and need no warm pool. Net: pay for ~45 warm only on the
latency-critical lane, let everything else scale 0→N→0.

---

## 4. Design Decisions

### Decision 1: Async, queue-based core with a synchronous fast-path for singles

**Alternatives considered:**
- (a) Fully synchronous: API renders inline and returns the PDF bytes. Simple, but a slow/OOM
  render blocks the connection and there's no backpressure — a bulk burst would exhaust connections.
- (b) Fully asynchronous: *everything* goes through a queue and the client always polls. Robust,
  but adds polling latency to the simple single-PDF case, which has a 5s "start" SLO.
- (c) Hybrid: synchronous fast-path for singles, async fan-out for bulk, with a fast-lane queue as
  an overflow/backpressure valve.

**Chosen approach:** (c). A single request directly invokes a warm render worker and returns a
presigned URL in ~3–4s (well inside 5s). Bulk requests are accepted instantly (`202` + `job_id`),
then **fanned out as one SQS message per document** so 100 PDFs render in parallel across many
workers. Three queues — **single (fast lane)**, **bulk (throttled)**, **heavy (≥200 rows)** — plus
a **DLQ**. When single concurrency saturates, singles shed to the fast-lane queue instead of failing.

**Why:** It meets the 5s single SLO without paying polling overhead on the common path, while bulk
gets parallelism and isolation. Separate lanes mean a 100-doc bulk job can never starve a user
waiting on one invoice. SQS gives durability, automatic retries, visibility timeouts, and a DLQ
essentially for free.

**Tradeoff accepted:** Two code paths (sync + async) instead of one, and more moving parts (3
queues). I accept the extra surface because lane isolation is exactly what protects the user-facing
latency SLO under bulk load.

---

### Decision 2: Render on AWS Lambda (Chromium container), not Fargate/EC2

**Alternatives considered:**
- (a) Render on the existing EC2 monolith — **rejected outright**: 16GB box already runs the ERP;
  ~166GB peak render memory (§3.3) would OOM-kill production. Violates "don't re-architect / don't
  add load."
- (b) Dedicated EC2 Auto Scaling Group of Puppeteer workers — cheapest *per compute-hour* at
  sustained high load, but must be sized near peak and sits ~98% idle at 30k/month (§3.6). Ops
  burden (AMIs, patching, scaling policies).
- (c) ECS Fargate pool autoscaled on queue depth — good middle ground, no servers to patch, but a
  warm baseline (even 1 task ≈ ~$90/month) eats most of the per-customer budget, and cold scale-up
  is slower than Lambda's.
- (d) **AWS Lambda** with a container image bundling headless Chromium (`@sparticuz/chromium`).

**Chosen approach:** (d). One render = one Lambda invocation. Standard workers at 2GB; a separate
**heavy** function at 4–6GB for big documents. Scales 0 → ~83 → 0, billed per millisecond.

**Why:** The load is bursty and low-volume-per-customer, which is Lambda's sweet spot: no idle cost,
instant burst absorption, per-customer cost cleanly attributable (~$3.70 of render compute for 30k
PDFs — see §8), and zero servers to manage. It's also the only option that keeps the per-customer
bill comfortably under budget *without* dividing a fixed peak-sized fleet across tenants.

**Tradeoff accepted:** (1) **Cold starts** — a Chromium container cold start is ~1–3s, which on top
of a 3s render could breach the 5s single SLO. Mitigation: provisioned (warm) concurrency sized to
the single-lane peak (~45 instances — see §3.7), which is a *platform* fixed cost amortized across
tenants (§3.2a), not a per-customer one. Bulk renders run on-demand (cold starts acceptable).
(2) **Packaging pain** — Chromium in Lambda needs a maintained binary layer.
(3) 15-min execution cap — irrelevant for 2–3s renders. I accept these because cold-start is
mitigable and bounded, whereas the idle cost of always-on compute is not recoverable.

---

### Decision 3: Data consistency via an immutable point-in-time snapshot (push model)

**Alternatives considered:**
- (a) PDF service re-reads the ERP/RDS per document — this *is* the reported bug: data mutates
  between doc #1 and doc #87. Also adds read load to the monolith's RDS. Rejected.
- (b) Lock the ERP rows for the duration of the bulk job, or add a `version` column and re-check —
  invasive to the monolith, hurts ERP write availability for 3 minutes, violates "don't
  re-architect." Rejected.
- (c) **Snapshot at trigger time**: the monolith reads everything **once, inside a single DB
  transaction / read snapshot**. For bulk it writes that frozen data **directly to S3 via a
  presigned PUT** (the snapshot object) and sends the API only a `snapshot_id`; for single docs the
  small data inlines in the request. Either way the PDF service treats the snapshot as an
  **immutable job spec persisted in S3 before any render starts**.

**Chosen approach:** (c). Every render is a **pure function of immutable input**. Whether PDF #1 or
#100 renders now or in 3 minutes, they all read the exact same snapshot. The snapshot's hash and
timestamp are stamped into each PDF's footer/metadata for auditability.

**Why bulk uses an S3 reference, not the request body:** a 100-doc snapshot with 500+ line items
each is easily tens of MB and would exceed Lambda's 6 MB / API Gateway's 10 MB invoke limits (see
§3.5). Writing the snapshot to S3 first sidesteps the limit *and* gives us the immutable artifact
for free. The `snapshot_id` is all that flows through the API.

**Why:** It fixes the consistency bug at the root (renders never touch mutable state), requires
**zero monolith re-architecture** (Django already reads inside request transactions), and keeps all
read load off the RDS. It also makes renders trivially **retryable and idempotent** — re-running a
failed render on the frozen input yields the identical PDF.

**Tradeoff accepted:** Larger request payloads / snapshot storage, and the service *cannot* "refresh
to latest data" mid-job by design. That's the correct tradeoff: for a financial/GST document,
"consistent with the moment the user clicked generate" is exactly the desired semantic, and "fresh"
would be the bug.

---

### Decision 4: Handle the OOM cliff with pre-flight routing + isolation + graceful partial success

**Alternatives considered:**
- (a) Just increase memory globally — only moves the cliff (a 2000-row doc still dies) and makes
  *every* render pay for the worst case. Rejected as the sole fix.
- (b) Keep one long-lived shared browser for performance (a common AI/forum suggestion) — **actively
  harmful here**: one OOM crash takes down every render sharing that browser process. Rejected.
- (c) Layered defense (chosen).

**Chosen approach:**
1. **Pre-flight routing:** inspect each document's line-item count (from the request body for single,
   or the S3 snapshot for bulk); route docs with ≥ ~200 rows to the **heavy** queue/worker (4–6GB)
   before rendering.
2. **Isolation:** one render per Lambda invocation, a fresh browser context per render, hard
   **timeout (~25s) and memory cap** — a crash takes down only that one document.
3. **Paginated/streamed rendering** for large tables so the DOM/layout memory doesn't grow
   unbounded (render in page chunks rather than one giant table in memory).
4. **Retry-then-degrade:** an OOM on a standard worker auto-retries on a heavy worker; persistent
   failures go to the **DLQ** and are reported as `failed` on the job — **the bulk job still
   delivers the 99 that succeeded** (partial success), with the failed IDs surfaced for targeted
   retry.

**Why:** It removes the cliff as a *correctness* problem (large docs get a path that works), keeps
the common small-doc case cheap (no over-provisioning), and converts "one doc kills the batch" into
"one doc is reported and retried."

**Tradeoff accepted:** Two worker tiers and routing logic add complexity, and heavy docs cost/take
more. Acceptable — the alternative is silently failing a class of legitimate documents.

---

### Decision 5: Resilient delivery — per-file presigned manifest + Range-resumable, zip optional

**Alternatives considered:**
- (a) Server builds one big zip; client downloads it — the reported failure mode: 50+ files, one
  blip mid-stream, the *entire* download restarts from zero. Rejected as the primary path.
- (b) WebSocket-pushed progress + streamed download — overkill for SMBs on flaky links/proxies, and
  a dropped socket loses progress. Rejected (polling is more robust and cheaper).
- (c) **Manifest of per-file presigned URLs + HTTP Range, optional streamed zip** (chosen).

**Chosen approach:** Bulk completion produces a `manifest.json` listing every file with its
presigned URL, size, and SHA-256. Objects are served via **CloudFront over S3 with HTTP Range
support**, so any download manager / our client can **resume from the last byte** after a drop and
**retry only the files that failed** — never the whole batch. A streamed zip is offered as a
convenience for good connections. Progress is exposed via a simple **`GET /v1/jobs/{id}` poll**
(works through any proxy, survives reconnects).

**Why:** It directly targets the stated failure ("50+ PDFs fail midway"): failure is now per-file
and resumable instead of all-or-nothing. Polling is dead-simple for SMB clients and resilient to
connection churn.

**Tradeoff accepted:** The client must implement (or use) retry/Range download logic (we ship a
small JS helper — see `snippets/`), and many small objects are slightly more to manage than one zip.
Worth it for connections that genuinely drop.

---

### Decision 6: Tamper-evidence = SHA-256 + KMS signature embedded + WORM archive (no full PKI)

**Alternatives considered:**
- (a) Store a SHA-256 hash in a DB — proves integrity *only if you trust our DB*; an insider could
  update both PDF and hash. Weak on non-repudiation.
- (b) Full digital-signature certificate (DSC/eMudhra) per the IT Act — strongest legally, but heavy
  to integrate and likely overkill unless compliance explicitly requires legally-valid e-signatures.
- (c) **KMS asymmetric signature + WORM archive** (chosen, middle path).

**Chosen approach:** At generation, the worker computes the PDF's SHA-256 and **signs it with a KMS
asymmetric private key**; the signature + signer key ID + timestamp are embedded in the PDF metadata
(PAdES-style) and recorded alongside the object. The compliance copy is written to an **S3 bucket
with Object Lock (WORM)** under a 7-year retention. A lightweight **`/verify` endpoint** (and an
offline script using the **public** key) lets anyone confirm a PDF is byte-for-byte unmodified.

**Why:** Anyone with the public key can verify a PDF independently of us (non-repudiation — we can't
silently re-sign), the private key never leaves KMS, and Object Lock makes the archived copy
physically immutable. It satisfies "prove it wasn't modified" without standing up a CA/PKI.

**Tradeoff accepted:** Not a legally-recognized DSC (called out in §6 as future work), small per-PDF
signing latency/cost, and KMS key lifecycle to manage. Right-sized for "prove integrity" rather than
"legally sign."

---

### Decision 7 (supporting): Decoupled status store (DynamoDB), not the monolith's Postgres/Redis

I track job/progress state in **DynamoDB on-demand**, not the existing RDS/Redis. Alternatives were
reusing the monolith's Postgres (adds write load + couples schemas) or its Redis (ephemeral, no
durable audit). DynamoDB on-demand is ~$0.40/month at this volume, scales with the bursty write
pattern, and keeps the PDF service from adding *any* load to the monolith — directly honoring the
"integrate without re-architecting" constraint. Tradeoff: one more managed service to own.

---

### Decision 8 (supporting): Front door is a Lambda Function URL + IAM, not an ALB/API Gateway

The PDF API is fronted by a **Lambda Function URL with IAM (SigV4) auth**, since the monolith is the
only trusted caller (A8). Alternatives: an **ALB** (~$16–22/month *fixed*, plus LCUs) or **API
Gateway** (per-request, plus a 10 MB body cap). I rejected the ALB because a fixed ~$20/month
front-door is **3–6× the entire per-customer render compute** (§8) and would dominate the bill for
no benefit at this scale; I rejected API Gateway's REST/HTTP tier as unnecessary middleware given a
single internal caller. A Function URL has **no hourly/fixed cost**, supports IAM auth natively, and
keeps the cost model's "no fixed infra" story honest (it's also why bulk uploads its snapshot to S3
directly rather than through the API — Decision 3). Tradeoff: Function URLs lack ALB/APIGW features
(WAF integration, request transformation, usage plans); if we later expose this beyond the monolith
we'd revisit. At 10× we'd likely front it with CloudFront + WAF regardless.

---

### Decision 9: Templates as versioned, content-addressed assets (baked + S3 of record), with a preview path

**Why this is a decision at all:** the brief treats "HTML templates" as a given, but *where the
template lives and how it changes* silently controls three of the hard requirements — **deterministic
rendering** (a template/font change must not retroactively alter an already-issued GST invoice),
**tamper-evidence** (the signature is only meaningful if the markup that produced the bytes is
pinned), and **safe rollout** (a bad template edit must not corrupt 30k legal documents). My first
draft hand-waved "templates are server-managed and versioned" (A6) without saying *how*; this makes
it concrete.

**Alternatives considered:**
- (a) **Templates as plain files inside the service, edited and redeployed ad-hoc.** This is exactly
  where the reference implementation I studied started (MoJ `pdf-generator` stores templates as
  `*.html` resources in the jar). Simple, but there's **no version pinning** — re-rendering an old
  invoice after a template edit silently produces different bytes, breaking reproducibility and any
  prior signature's meaning. Rejected as the system of record.
- (b) **Templates in a database queried at render time** (the reference's stated future direction:
  "obtain templates from MongoDB"). Good for live editing, but it (i) puts a **runtime dependency**
  on the render hot-path (a DB outage stops all rendering), (ii) reintroduces a stateful service to
  own, and (iii) still needs a versioning discipline bolted on top. Over-built for a handful of
  templates that change rarely.
- (c) **Versioned templates in S3, content-addressed, baked into the worker image at build time, S3
  as the system of record + fallback** (chosen).

**Chosen approach:**
- Each template is an **immutable, versioned object**: `template_id = invoice_gst@v4` maps to
  `s3://templates/invoice_gst/v4/{template.html, partials/, fonts/}`. A new version is a **new key**,
  never an in-place edit — so `@v4` renders byte-identically forever.
- The **current set of template versions + their content hashes is baked into the render-worker
  container image** at build time. The hot path therefore reads the template from the **local image
  layer (zero network, deterministic)**; S3 is the **system of record** and the cold/fallback source
  for a version not present in the running image. This keeps the render path's "no runtime
  dependencies" property (consistent with Decision 8's no-fixed-infra story).
- **Fonts are pinned the same way** (bundled, content-hashed) so layout is reproducible across
  Chromium versions — closing the "missing-font ⇒ different invoice" risk already flagged in §7.
- **Rollout is a deploy, not a data mutation:** publishing `@v5` ships a new image; the monolith only
  starts sending `template_id=...@v5` once it's live, and `@v4` documents keep rendering from `@v4`.
  Rollback = point back to the prior version. Blast radius of a bad template is one *new* version,
  never the existing corpus.
- **Authoring/preview path:** template authors publish a candidate version to S3 and hit an
  **authenticated `GET /v1/templates/{id}/preview`** that renders it against sample data and returns
  the PDF — the safe, audited equivalent of the reference's `/debug` browser endpoint, so a template
  is validated *before* it can sign real documents.

**Why:** it makes every render a pure function of *(immutable snapshot × immutable template ×
pinned fonts)* — which is what actually makes Decision 3 (consistency) and Decision 6
(tamper-evidence) true rather than aspirational. It keeps the render hot-path dependency-free, gives
clean rollback, and bounds the blast radius of template changes.

**Tradeoff accepted:** publishing a template requires a worker-image build + deploy (minutes), not a
live DB write — i.e. templates change at *deploy* cadence, not instantly. For legal/tax documents
that's the *correct* friction (every change is reviewed, versioned, and auditable); if a future
use-case needs true self-service live editing, option (b) with a strict version-pin layer on top is
the upgrade path.

---

## 5. AI Usage Log

> Public links of conversations I had with AI.

- **Primary design + drafting session (Claude / Kiro CLI):** full transcript included in this repo
  at [`./ai-chat-transcript.md`](./ai-chat-transcript.md). Reviewers added as collaborators
  (`sun337`, `rss-holmes`) can read it directly in the repository.
  Public link: https://gist.github.com/wildrider09/a689adfd2e9a585ecf09eeb4e92c52bf


**How I actually used AI (and where I overrode it):**

- **Used for exploration, not blind generation.** I used AI to enumerate compute options
  (Lambda vs Fargate vs EC2) and to sanity-check the Little's-Law concurrency and Lambda GB-s cost
  math, then re-derived the numbers myself (§3, §8) rather than trusting them.
- **Caught: generic OOM advice.** Asked "how do I stop Puppeteer OOM-ing on big tables," the first
  answer was the generic "add `--no-sandbox`, bump `--max-old-space-size`, restart the browser." All
  true but they only *move the cliff*. I overrode this with pre-flight row-count routing +
  per-invocation isolation + paginated rendering + graceful partial success (§4 Decision 4).
- **Caught: shared-browser suggestion.** AI suggested keeping a single long-lived browser instance
  for throughput. In a crash-prone OOM context that's the opposite of what you want — one crash
  kills all co-located renders. I chose one isolated render per invocation.
- **Caught: WebSockets for progress + one big zip for download.** Both are common defaults; both are
  wrong for SMBs on unreliable links. I overrode with polling + per-file resumable manifest
  (§4 Decision 5).
- **Caught: the load/budget inconsistency.** AI tended to accept "1000/min" and "30k/month" at face
  value. Doing the division myself (§3.6) surfaced the ~700× gap, which reframed the whole problem
  (cost is easy; concurrency is the real challenge).

**Second pass — critical review of my own draft (caught real gaps):**

- **Bulk ingress vs payload limits.** My first draft had the monolith push full bulk data in the
  request body. A review pass flagged that 100 docs × 500+ rows easily exceeds Lambda's 6 MB / API
  Gateway's 10 MB invoke limit. Fixed by making bulk write the snapshot to S3 (presigned PUT) and
  pass only a `snapshot_id` (§3.5, Decision 3, API contract).
- **Warm-pool sizing didn't match the peak.** I'd hand-waved "~2 keep-warm," but the single lane
  needs ~42 concurrent at peak to hold the 5s SLO. Resolved by separating the *platform* warm-pool
  fixed cost from the *per-customer* marginal bill (§3.2a, §3.7) instead of papering over it.
- **Front-door cost.** The diagram said "Function URL / ALB"; an ALB is a hidden ~$20/mo fixed cost
  that would dominate the per-customer bill. Pinned it to a Lambda Function URL + IAM and made the
  rejection explicit (Decision 8).

**Prior art I examined (real production service, not just AI):**

- I looked at the **Ministry of Justice `pdf-generator`**
  ([github.com/ministryofjustice/pdf-generator](https://github.com/ministryofjustice/pdf-generator)),
  a real deployed PDF microservice, as a sanity check against a production design — explicitly to
  avoid grading my own homework with only AI output.
- **What it confirmed / what I took:** it validated **templates-as-named-versioned-assets** with a
  **`/debug` preview endpoint** for authoring. That directly informed **Decision 9** (versioned
  template store + an authenticated `/preview` path) — the part my own first draft had hand-waved.
  Its `.trivyignore` (image CVE scanning) also prompted the supply-chain hardening I added to §6.
- **What I deliberately rejected (it's a different paradigm):** it's **synchronous Java/Spark +
  Flying Saucer (XHTML→PDF)** and **returns the PDF as a JSON byte array** in the HTTP response.
  Both are anti-patterns for *this* brief: synchronous rendering can't absorb the 1000/min bursty
  concurrency without an always-on fleet (§3.2), and a JSON byte-array body bloats payloads ~33% and
  can't be range-resumed on the flaky SMB connections in constraint #3. My presigned-URL + async-lane
  design (Decisions 1, 5) is the right call for the stated load and clients — the comparison made me
  *more* confident in the divergence, not less.

---

## 6. Weaknesses & Future Improvements

> What is the weakest part of your design? If you had 2 more days, what would you improve? What
> would you change at 10× load?

**Weakest part — cold starts vs the 5s single SLO.** A Chromium-container Lambda cold start
(~1–3s) plus a 3s render can breach the 5s single SLO whenever a request hits an unwarmed instance.
I mitigate with provisioned concurrency sized to the single-lane peak (~45, §3.7), but that's a real
tuning knob: under-provision and you breach the SLO during bursts; over-provision and you pay for
idle warm capacity. The sizing rests on my ~1.5–2GB memory and ~1–3s cold-start *estimates* (§3.3),
so this is the part I'd validate first with real p50/p95/p99 cold-start + render measurements before
committing the warm-pool size.

**Other honest weaknesses:**
- **Puppeteer/Chromium is heavy and fragile** as a rendering engine. It's the right pragmatic choice
  (matches the brief, great HTML/CSS fidelity), but it's memory-hungry and version-sensitive.
- **Not a legally-valid signature.** KMS signing proves integrity but isn't a DSC under the IT Act;
  if GST e-signature validity is required, this gap matters.
- **Polling is chatty.** Fine at this scale, but wasteful at very high job counts.
- **Single-region, no DR** in the current design.
- **Client-side download complexity** is pushed onto consumers (Range/retry logic).
- **Snapshot payloads can be large** for 100-doc bulk jobs (mitigated by storing the snapshot in S3
  and passing a reference).
- **Supply-chain surface of the Chromium image.** The render worker bundles a third-party headless
  Chromium binary (`@sparticuz/chromium`) plus Node deps — a real attack/CVE surface that nothing in
  the current design scans or attests. (The MoJ reference service ships a `.trivyignore`, i.e. it
  scans its image; I have no equivalent yet.)

**With 2 more days I would:**
1. Build and benchmark the actual Chromium-Lambda layer (real p50/p95/p99 render + cold-start
   numbers) and tune provisioned concurrency from data, not estimates.
2. Implement the `/verify` endpoint + an offline verification script end-to-end.
3. Add idempotency keys throughout to prevent duplicate invoices on retries (see §7).
4. Load-test the bulk fan-out at 1000/min to confirm fast-lane isolation holds and find the real
   Lambda burst ceiling for the account.
5. Pin fonts + Chromium version into the image and add a golden-file render regression test so
   templates render byte-stably over time.
6. **Harden the supply chain:** scan the worker image on every build (Trivy / ECR enhanced scanning),
   **pin the Chromium layer by digest** (not tag), generate an SBOM, and fail the pipeline on
   critical CVEs — so the binary that signs legal documents is itself attested.

**At 10× load (300k/customer/month, peaks ~10k/min):**
- Raise Lambda reserved/account concurrency; shard the bulk queue per tenant to preserve fairness.
- Re-evaluate a **warm Fargate baseline + Lambda burst overflow** — at sustained high volume a
  steady fleet becomes cheaper per render than pure Lambda, so the crossover is worth recomputing.
- Add a template-render cache and consider a lighter renderer for high-volume simple documents.
- Notably, **cost still fits**: §8 shows ~$11/customer at 1×; 10× lands around ~$100 — still under
  the ₹12,500 budget — so the 10× problem is about concurrency limits and fairness, not money.

---

## 7. One Thing the Problem Statement Didn't Mention

> What's something important for a production deployment that wasn't called out? Why does it matter?

**Authorization and tenant isolation on the download path.** The brief specifies *what* to generate
and *how fast*, but never *who is allowed to download a given PDF*. For a multi-tenant ERP producing
**financial GST invoices**, that's a serious gap:

- A presigned S3 URL is a **bearer token** — anyone who gets the link can fetch the document. If a
  link leaks (logs, browser history, a forwarded email, a referer header), **another company's
  invoice is exposed.**
- So the design must: scope every URL to a single object, keep TTLs **short** (minutes, not days),
  re-issue on demand via an authenticated `GET /v1/jobs/{id}` that checks the caller's tenant, log
  every download for the compliance audit trail, and never put long-lived URLs in the manifest.

This matters because it's a **confidentiality + compliance** issue, not a feature: leaking
cross-tenant financial documents is exactly the kind of incident that's unacceptable for an ERP, and
it's invisible until it happens.

**Two runners-up I'd also raise:**
- **Deterministic / reproducible rendering.** If a font is missing or Chromium updates, the *same*
  invoice can render *differently* later — a problem when a PDF is a legal/tax record. Pin fonts and
  the Chromium version into the image and regression-test against golden files.
- **Idempotency.** Network retries between Django and the PDF service can generate **duplicate
  invoices** (and duplicate invoice numbers). An idempotency key per document de-duplicates retries.

---

## 8. Cost Estimation

> Line-by-line monthly cost for **one customer generating 30,000 PDFs/month**, Mumbai
> (`ap-south-1`) list prices, FX ≈ ₹83/$. Reasoning matters more than the exact rupee.

**Assumptions for the math:** 30,000 renders/month; 90% standard (2GB, 3s), 10% heavy (4GB, 5s);
avg PDF 0.5MB; ~15GB egress; light control-plane + polling traffic.

| Line item | Calculation | USD/mo |
|-----------|-------------|-------:|
| **Lambda render — standard** | 27,000 × (2GB × 3s = 6 GB-s) = 162,000 GB-s × $0.00001667 | **$2.70** |
| **Lambda render — heavy** | 3,000 × (4GB × 5s = 20 GB-s) = 60,000 GB-s × $0.00001667 | **$1.00** |
| Lambda requests | 30,000 × $0.20/1M | $0.01 |
| **Lambda control plane** (API + status) | ~100k invocations × 128MB × 200ms ≈ 2,560 GB-s | $0.04 |
| **Front door** (Lambda Function URL + IAM) | no hourly/fixed cost (vs ALB ~$20/mo — Decision 8) | $0.00 |
| **Warm pool** (provisioned concurrency, single fast-path) | platform-wide ~45 instances is a *fixed* cost amortized across all tenants (§3.2a/§3.7); one 30k-customer's marginal slice of the burst | $1–3 |
| **S3 storage** | ~15GB hot @ $0.025/GB; older tiers → Glacier Deep Archive (~$0.0018/GB) | $0.40 |
| S3 requests | 30k PUT @ $0.005/1k + GETs | $0.20 |
| **DynamoDB** (on-demand) | ~200k writes + ~500k reads (progress + polling) | $0.40 |
| **SQS** | ~60k–100k msgs (incl. fan-out); first 1M free | $0.00 |
| **CloudFront** egress | 15GB × ~$0.109/GB (India) + requests | $1.70 |
| **KMS** | 1 asymmetric key ($1) + 30k signs (~$0.45) | $1.45 |
| **CloudWatch** logs/metrics/alarms | ~30k invocation logs + dashboards | $1.50 |
| **NAT Gateway** | **$0 — deliberately avoided** (render Lambdas run outside VPC; reach S3/SQS/DDB/KMS via IAM + public AWS endpoints, S3/DDB via free gateway endpoints) | $0.00 |
| **Total (per customer, marginal)** | | **≈ $9–12 / mo** |

**Conclusion:** Against a **$150 (₹12,500)** budget, one customer's marginal cost lands at
**~$9–12/month (≈ 6–8% of budget)**. The warm pool that guarantees the 5s SLO is a *platform* fixed
cost amortized across all tenants (§3.2a) — a single customer's slice is the ~$1–3 line above, not
40 dedicated instances. Either way there's enormous headroom — the model would still fit the budget
at roughly **10× the volume**.

**Key cost reasoning, restated:** the cost-defining choices were (1) **serverless render** so I pay
$0 for the ~98% idle time a peak-sized fleet would waste, and (2) **no NAT Gateway** (a single NAT
at ~$32/month + data would, by itself, be 3× the entire render cost). The render compute — the thing
the brief is nominally about — is the *smallest* line on the bill (~$3.70). That's the signal that
**budget is not the binding constraint here; peak concurrency, the OOM cliff, consistency, and
unreliable downloads are.**

---

### Appendix: end-to-end flows (matches `architecture-diagram`)

**Single (synchronous fast-path):**
`User → Django (reads data in one txn) → POST /v1/documents (data in payload) → PDF API invokes a
warm render Lambda → Chromium renders → SHA-256 + KMS sign → write to S3 (+ WORM archive copy) →
API returns a short-TTL presigned CloudFront URL → user downloads (Range-resumable).` Target:
link ready < 5s.

**Bulk (async fan-out, snapshot-isolated):**
`User → Django (reads ALL data in one txn) → writes the frozen snapshot to S3 (presigned PUT) →
POST /v1/bulk {snapshot_id} → API creates the job in DynamoDB → fans out 1 SQS message/doc
(≥200 rows → heavy queue) → workers render in parallel from the frozen snapshot, updating progress
→ zip assembler streams successes into a zip + writes manifest.json (per-file URLs + hashes) →
Django polls GET /v1/jobs/{id} for progress → user downloads via manifest (retry/resume per file)
or the zip.` Failed docs land in the DLQ, are reported on the job, and the rest are still delivered
(partial success).

**Estimated bulk completion time** (no published SLO — I'd confirm with the team, see §2 Q4): with
N-way Lambda parallelism a 100-doc job is dominated by the **first cold-start wave** (~1–3s) plus
one render (~3–5s), so ~**8–15s** when concurrency is available, degrading gracefully to
queue-drain time if the account is concurrency-limited. Progress is visible throughout via polling,
so "complete within reasonable time" holds even under throttling.
