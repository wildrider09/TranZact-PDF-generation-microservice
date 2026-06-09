# AI Chat Transcript — TranZact SD-II: PDF Generation Microservice

> Working session (Kiro CLI / Claude). I pasted the problem statement, then worked the design
> end-to-end — pushing back, re-deriving the math myself, and overriding the AI where its first
> answer was generic. This is the raw reasoning trail behind `APPROACH.md`.
>
> Format: **Me** = me driving the session, **Kiro** = the assistant.
> Publick Link: https://gist.github.com/wildrider09/a689adfd2e9a585ecf09eeb4e92c52bf

---

## 0. Framing

**Me:** Here's the brief. PDF generation microservice for TranZact's ERP — single + bulk (up to 100)
purchase orders and invoices, rendered from JSON with Puppeteer, serving Indian SMBs. It has to bolt
onto an existing single-EC2 Django monolith **without re-architecting it**. Stated numbers: ~1000
single requests/min, ~2–3s render, ~400MB per render, "single download starts within 5s," bulk
"completes in reasonable time," tamper-evidence required, and a ~₹12,500/$150/month budget for a
customer doing 30,000 PDFs/month.

Before you propose any design: what do you think the genuinely hard parts are, and what's a red
herring?

**Kiro:** The red herring first, because it sets the framing: **making a PDF is not the problem.**
`puppeteer.pdf()` does that in ten lines. If you spend your design budget on the render call you've
missed the assignment. The render is the easy 10%.

The hard parts, in priority order:

1. **Resource isolation from the monolith.** Each render is a full Chromium process needing hundreds
   of MB to ~2GB. The monolith is one `r6i.large` (16GB) *also* serving the ERP. Rendering anywhere
   near that box means a PDF burst OOM-kills production. So compute *must* live elsewhere and scale
   independently. This is the load-bearing decision everything else hangs off.
2. **Bursty concurrency, not throughput.** "1000/min + bulk" means dozens of renders in flight at
   once. The constraint that sets your architecture and cost is *peak concurrency × memory*, not
   CPU-seconds.
3. **The OOM cliff is a correctness bug, not a tuning knob.** "500+ line items crashes Puppeteer"
   means a class of *legitimate* documents never renders. More RAM just moves the cliff.
4. **Bulk data consistency** — if doc #87 reads different data than doc #1, you're rendering over
   mutable state across a multi-minute window.
5. **The download is as failure-prone as the render** — SMBs on flaky links + one big zip = guaranteed
   mid-download failure.
6. **Tamper-evidence** — "prove it wasn't modified" is really *non-repudiation*, which points at
   signing, not just hashing.

**Me:** Agreed on most of that, and the "render is the easy part" framing matches my gut. One thing
I want to challenge up front though — you listed the numbers without questioning them. The brief
says ~1000 single requests/min but *also* a $150/month budget for a customer doing 30,000
PDFs/month. Do those two numbers even describe the same thing? Reconcile them with actual math, don't
hand-wave it.

**Kiro:** Good catch — they almost certainly don't describe the same thing, and the math proves it.
Take the budget's own number and find the *average* sustained rate:

```
30,000 PDFs/month ÷ (30 × 24 × 3600 s) ≈ 0.0116 PDFs/sec  ≈ 0.7/min
```

Even if you compress all of it into business hours (8h × 22 working days):

```
30,000 ÷ (22 × 8 × 60) ≈ 2.8 PDFs/min
```

So the customer's *sustained* rate is **~3/min**, but the "peak" is **1000/min** — a ~350–700× gap.
They cannot be the same population. The only consistent reading:

- **1000/min** is a **platform-wide bursty peak** across *all* tenants (think month-end GST filing).
- **30,000/month** is **one customer's sustained volume**, and that's what the **budget** is pinned to.

The design implication is big: you engineer for the 1000/min *concurrency* peak, but you *cost* the
system against the 30k/month per-customer figure. Conflating them is what makes a serverless design
look unaffordable.

**Me:** That's the reconciliation I wanted, and it reframes the whole thing — cost is the easy axis,
concurrency is the hard one. Last framing question: what constraints are *implied but never stated*?

**Kiro:** The unstated ones that actually shape the design:

- **Authorization / tenant isolation on downloads.** The brief says what to generate and how fast,
  never *who may download a given PDF*. For multi-tenant financial documents that's a confidentiality
  hole.
- **Idempotency.** Django→service retries can mint duplicate invoices (and duplicate invoice numbers).
- **Deterministic rendering.** A PDF that's a tax record must render identically next year — implies
  pinned fonts + pinned Chromium.
- **A bulk completion SLO.** "Reasonable time" is undefined; I'd force a number out of product.
- **Region.** Indian SMBs + ₹ budget strongly implies `ap-south-1` (Mumbai), which fixes the price
  list.
- **Front-door auth model** — is the monolith the only caller, or do end users hit the API directly?

I'd write these down as assumptions and confirm the load/budget interpretation and the bulk SLO
before building anything.

---

## 1. Capacity planning & math

**Me:** Let's make the concurrency concrete. Use Little's Law to get peak concurrent renders from
the arrival rate and the 2–3s service time. Show the calculation — I'll re-derive it myself after.

**Kiro:** Arrival rate at peak, counting both lanes:

| Source | Rate | PDFs/min | PDFs/sec |
|--------|------|---------:|--------:|
| Single | 1000 req/min × 1 | 1000 | 16.7 |
| Bulk   | 10 req/min × 100 | 1000 | 16.7 |
| **Total** | | **~2000/min** | **~33.3/s** |

Little's Law, `L = λ × W`, with W = 2.5s mid-point service time:

```
L = 33.3 PDFs/s × 2.5 s ≈ 83 concurrent renders at peak
```

So **~83 renders running simultaneously** at peak.

**Me:** Let me check you. 33.3 × 2.5 = 83.25, fine. But I want to flag the thing you slipped in:
you assumed 10 bulk/min. The brief doesn't give a bulk arrival rate. Where did 10 come from?

**Kiro:** Fair — that's an assumption, not a given. I picked 10 bulk/min because it makes the bulk
lane contribute ~1000 PDFs/min, i.e. roughly equal to the single lane, which felt like a deliberate
"and bulk" in the brief. But you're right that it's a knob. The honest statement is: *if* bulk
runs near 10 jobs/min it doubles peak PDF throughput and roughly doubles concurrency to ~83; if bulk
is rarer, the single lane's ~42 dominates. Either way the architectural takeaway holds — bulk is
sneaky-heavy (10 small-looking requests = the entire single load) so it needs its own throttled lane.
I should label the 10/min as an assumption, not a fact.

**Me:** Agreed, label it. Now — at ~83 concurrent, how much RAM is in flight at once, and could the
existing `r6i.large` monolith absorb *any* of it?

**Kiro:** At 2GB provisioned per render (I'll defend that number in a second):

```
83 × 2GB ≈ 166 GB of RAM in flight simultaneously at peak
```

The `r6i.large` has **16GB total** and is *already* running the ERP + Django + its DB connections.
It could maybe host **one or two** renders before contention, and a real burst would OOM-kill the
monolith and take production down. So the answer is: **no, not meaningfully.** Even absorbing 10% of
peak (~16GB) would consume the entire box. Rendering compute has to live completely off this
instance. That single fact eliminates "just run Puppeteer on the EC2 box" as an option.

**Me:** That's the conclusion I expected. Now defend the memory number, because the brief says
~400MB per render and you keep saying 2GB. Why would real headless-Chromium-in-Lambda need 1.5–2GB,
and — importantly — how would I *measure* this instead of guessing?

**Kiro:** The 400MB in the brief is almost certainly the *transient working-set spike* of the page
itself. It ignores the baseline you always pay:

- Chromium browser process(es) + GPU/renderer subprocesses: a few hundred MB idle.
- Node + Puppeteer runtime.
- The page DOM/layout/raster for the *actual* document — and for a 500+ row GST invoice the layout
  tree and paint surface are big.
- Headroom so a spike doesn't hit the hard cap and OOM.

Add those and a safe ceiling is ~1.5–2GB for standard docs, more for heavy ones. **But treat that as
an engineering estimate, not a measurement.** To confirm it I'd:

1. Build the actual Chromium-Lambda container and render a representative spread — small PO, typical
   invoice, a 500-row and a 2000-row monster.
2. Capture **peak RSS** per invocation (CloudWatch `MaxMemoryUsed`, or `--memory` reporting / reading
   `/proc` inside the function).
3. Plot peak RSS vs row count to find where it crosses each memory tier, then set the Lambda memory
   size from the p99 of that curve plus headroom — not from a guess.

Memory is the one number I'd validate *first*, because it sets both the OOM ceiling **and** the GB-s
cost.

**Me:** Good — "estimate, validate with peak-RSS benchmark" is exactly the honesty I want on that
number. Now split the load into single vs bulk lanes. How much *warm* capacity does the single
fast-path need to hold a 5s SLO, and is that a per-customer cost or a platform cost?

**Kiro:** Split the 83:

```
single concurrency = 16.7/s × 2.5s ≈ 42
bulk   concurrency = 16.7/s × 2.5s ≈ 41
```

The single lane has a **5s "download starts" SLO**, and a Chromium cold start is ~1–3s, which on top
of a ~3s render can blow past 5s. So singles need **warm (provisioned) concurrency near their peak —
~42, call it 45–50 with headroom** — so a burst doesn't hit cold instances. Bulk is latency-tolerant,
so it runs on-demand with no warm pool.

The critical part: **that warm pool is a *platform* cost, not a per-customer one.** The 1000/min peak
is platform-wide across all tenants, so ~45 warm instances is a fixed cost *amortized across every
customer*. A single 30k/month customer's share of the burst is pennies — their slice, not 45
dedicated instances. If you wrongly charge the whole warm fleet to one customer, serverless looks
unaffordable; keep the platform ledger and the per-customer ledger separate and it's cheap. I'd put
those on two different lines in the cost model.

---

## 2. Compute choice

**Me:** Make the case for and against each. Compare Lambda vs Fargate vs an EC2 Auto Scaling Group
for this bursty, low-average load. Where's the cost crossover, and at what sustained volume would you
switch off Lambda?

**Kiro:** Argue all three honestly:

- **EC2 ASG of Puppeteer workers.** Cheapest *per compute-hour* at sustained high load. But you must
  size near the 166GB peak — ~11 × `r6i.large` or ~3 × `r6i.4xlarge` always on — and at 30k/month the
  average is ~0.7/min, so the fleet sits ~98% idle. You also own AMIs, patching, scaling policies.
  Wrong for bursty/low-average.
- **ECS Fargate, autoscaled on queue depth.** No servers to patch, decent middle ground. But a warm
  baseline of even *one* task is ~$90/month, which already eats most of a $150 per-customer budget,
  and scale-up is slower than Lambda. Better when you have a steady floor of work.
- **Lambda (Chromium container).** Scales 0→83→0, billed per millisecond, zero idle cost, per-customer
  cost cleanly attributable. Downsides: cold starts, Chromium packaging, the 15-min cap. Sweet spot
  for bursty/low-volume-per-tenant.

**Crossover:** Lambda wins until utilization is high enough that you're paying for compute you'd use
anyway. Rough heuristic: when sustained utilization of a peak-sized fleet climbs past ~25–40%, the
always-on fleet's per-render cost drops below Lambda's. At 30k/month (~98% idle) you're nowhere near
that — Lambda is the clear pick. I'd revisit at ~10× sustained (300k+/customer/month, peaks ~10k/min),
where a **warm Fargate/EC2 baseline + Lambda burst overflow** likely beats pure Lambda.

**Me:** Quantify the idle claim — for a peak-sized always-on fleet, what % of the time is it idle at
30k PDFs/month, and what does that idle cost?

**Kiro:** Utilization = average load ÷ peak capacity. Average is ~0.0116 PDFs/s; a peak fleet is
sized for ~33 PDFs/s. So:

```
utilization ≈ 0.0116 / 33.3 ≈ 0.035%  →  idle ≈ 99.96% of the time
```

Even being generous and only sizing for the *single* lane during business hours, you're still well
above 95% idle. Cost of that idle for an EC2 peak fleet: ~11 × `r6i.large` at ap-south-1 (~$0.10–0.12/hr
on-demand) ≈ **$800–950/month always-on**, of which ~98% is paying for idle capacity. That's ~6× the
*entire* $150 budget spent mostly on nothing. That number alone is the argument for serverless here.

**Me:** That's damning enough. Now the Lambda downsides — cold starts, Chromium packaging, the 15-min
cap. Which of those actually matter for a 2–3s render, and which are noise?

**Kiro:** Triage:

- **Cold starts — matters, but only for singles.** ~1–3s container cold start vs a 5s SLO is real.
  Mitigate with provisioned concurrency on the single lane (~45). Bulk doesn't care — cold starts are
  absorbed in a multi-second job. So it's a *bounded, mitigable* problem on one lane.
- **Chromium packaging — matters operationally, not at runtime.** You need a maintained headless
  Chromium layer/image (`@sparticuz/chromium`) pinned to a Node/Lambda runtime. It's a real
  maintenance burden and a versioning risk, but it's a build-time concern, not a scaling one.
- **15-min execution cap — noise.** A 2–3s render (even a 25s heavy doc) is nowhere near 15 minutes.
  Irrelevant.

So the only one that touches the SLO is cold starts, and it has a known fix. I'd accept Lambda's
tradeoffs because cold-start cost is recoverable (warm pool) whereas always-on idle cost is not.

---

## 3. The OOM cliff

**Me:** Practical problem now. How do I stop Puppeteer crashing with OOM on purchase orders with
500+ line items?

**Kiro:** A few standard levers:

- Launch with `--no-sandbox --disable-dev-shm-usage` and avoid `/dev/shm` exhaustion.
- Bump Node's `--max-old-space-size` and give the container more memory.
- Close pages/contexts aggressively and restart the browser periodically to reclaim leaked memory.
- Avoid loading everything into one giant DOM; stream where you can.

That'll get you past many large docs.

**Me:** I knew you'd say that, and I want to push hard here, because that answer is the generic one
and it doesn't actually solve my problem. `--no-sandbox`, a bigger `--max-old-space-size`, and
restarting the browser just **move the cliff** — a 2000-row document still dies, it just dies later.
I don't want to tune the cliff, I want to **remove it as a correctness problem** so a class of
legitimate documents doesn't silently fail. How do I do *that*?

**Kiro:** You're right, and that's the important reframing — those knobs change *where* it crashes,
not *whether* a big-enough doc crashes. To make it a correctness property instead of a tuning game,
layer four things:

1. **Pre-flight routing.** Before rendering, inspect the document's line-item count (from the request
   body for single, or the S3 snapshot for bulk). Route docs above a threshold (~200 rows) to a
   separate **heavy** worker tier (4–6GB) *before* you ever launch Chromium. You stop guessing — you
   size the worker to the document.
2. **Per-invocation isolation.** One render per Lambda invocation, fresh browser context, hard
   timeout (~25s) and memory cap. A crash kills exactly one document, never a neighbour.
3. **Paginated / streamed rendering.** Render large tables in page chunks (CSS paged media) so the
   DOM/layout memory is bounded per page instead of holding a 2000-row table in memory at once. This
   is what actually lets a giant doc finish rather than scaling memory linearly with rows.
4. **Retry-then-degrade.** An OOM on a standard worker auto-retries on a heavy worker; if it still
   fails it goes to a DLQ and is reported as `failed` — it does not crash the batch.

The key shift: pagination bounds memory by *page*, not by *row count*, so the cliff stops being a
function of document size. Routing + isolation make failures local and recoverable. Together they
turn "big docs silently die" into "big docs get a path that works, and the rare genuine failure is
reported, not hidden."

**Me:** That's the answer I wanted — pagination is the thing that actually removes the row-count
dependency, the rest is containment. While we're here, you suggested restarting a long-lived browser
earlier. I want to override that explicitly: keeping a single long-lived shared browser for
throughput is *actively harmful* in an OOM-prone context, because one crash takes down every render
sharing that process. I'm choosing one isolated browser per invocation instead. Push back if you
think I'm wrong.

**Kiro:** You're not wrong — I'd take the override. A shared long-lived browser is the standard
throughput optimization (amortize launch cost), and in a *non*-crashing workload it's reasonable. But
your workload's defining feature is that some inputs *will* OOM, and a shared browser turns a
single-document failure into a blast radius across every co-resident render. In Lambda you also get
process isolation for free — one invocation, one browser — so the "amortize launch cost" argument is
weak here anyway (you'd warm-pool instead). Isolation per invocation is the correct call; I'd only
revisit sharing if you moved to a long-running container model *and* had proven the OOM class was
eliminated.

**Me:** Good. Last one on this: if one render OOMs inside a 100-doc bulk job, how do I make sure the
other 99 still deliver?

**Kiro:** Make the batch a set of independent units, never a monolith:

- **Fan-out, don't loop.** One SQS message per document, not one job that renders 100 in a loop. Each
  doc is an independent invocation with its own success/failure.
- **Per-doc status in DynamoDB.** The job record tracks each document's state (`pending/done/failed`)
  independently, so one failure just flips one row.
- **Bounded retries → DLQ.** A failed render retries (standard→heavy), and if it still fails it lands
  in the DLQ and is marked `failed` on the job — it never blocks the others.
- **Partial-success completion.** The job completes as "98 succeeded, 2 failed" with the failed IDs
  surfaced for targeted retry, and the manifest/zip contains the successes. The customer gets the 98
  immediately instead of nothing.

So the failure unit is one document, and the delivery unit is "whatever succeeded." Bulk never goes
all-or-nothing.

---

## 4. Data consistency for bulk

**Me:** Real bug we hit: a customer's GST invoice showed stale data because the ERP changed between
triggering bulk generation and rendering doc #87, about 3 minutes later. I don't want a band-aid —
fix the *root cause*.

**Kiro:** The root cause is that **rendering reads mutable state over a multi-minute window.** Doc #1
and doc #87 read the live ERP at different times, so they legitimately see different data. Any fix
that doesn't remove that property is a band-aid.

The root-cause fix: make every render a **pure function of immutable, point-in-time input.** At
*trigger* time, the monolith reads everything **once, inside a single DB transaction / consistent
read snapshot**, and freezes it as an immutable job spec. Every render — #1 or #100, now or in 3
minutes — reads that same frozen snapshot, never the live ERP. Stamp the snapshot's hash + timestamp
into each PDF for audit. Now drift is structurally impossible, not just unlikely.

**Me:** I like the snapshot idea, but constrain it the way reality constrains me: do it **without
re-architecting the Django monolith** and **without locking ERP rows for 3 minutes**. What's the
cleanest approach under those constraints?

**Kiro:** Both constraints actually push you *toward* the snapshot, not away from it:

- **No locking.** You don't lock anything. Django already serves requests inside a transaction; you
  read the data for the job once, in one consistent read, and you're done with the DB in
  milliseconds. The 3-minute render window touches only the frozen copy, so ERP writes continue
  uninterrupted. Locking would be the *wrong* fix — it hurts ERP availability for 3 minutes.
- **No re-architecture.** Django is already doing transactional reads on every request; you're not
  changing its schema or its model layer. You add one step: serialize that already-read data and
  **write it to S3 via a presigned PUT** as the snapshot, then call the PDF API with just a
  `snapshot_id`. The PDF service stays fully decoupled and never touches the RDS.

So: read-once-in-a-txn (Django already does this) + write-snapshot-to-S3 + pass-a-reference. No locks,
no schema changes, no read load on the RDS during rendering. It also makes renders idempotent — re-running
a failed one on the frozen input yields a byte-identical PDF.

**Me:** Here's the question that actually matters for whether this is the *right* semantic, not just a
working one: if I snapshot the data at trigger time, what do I give up? Specifically — is "can't
refresh mid-job" a bug or the correct behaviour for a tax document?

**Kiro:** What you give up: the job **cannot pick up changes made after the user clicked generate.**
If someone edits invoice #87's amount at minute 2, the PDF still reflects the trigger-time value.

And that's not a bug — for a financial/GST document it's the **correct, desired** semantic. The
document should represent "the state of record at the moment generation was authorized," and that
must be internally consistent across all 100 docs. "Freshness" would be the actual bug: it would mean
a single bulk run could emit invoices from two different versions of the truth, which is exactly the
inconsistency you reported. So immutability isn't a limitation you're tolerating — it's the property
you *want*. The only thing to get right is that "generate" is the explicit commit point; if the user
wants newer data, they trigger a new job, which produces a new snapshot.

**Me:** Agreed, and that's the framing I'll use — "consistent with the moment you clicked generate"
is a feature, not a constraint.

---

## 5. Unreliable downloads

**Me:** Delivery problem. Bulk downloads of 50+ PDFs frequently fail midway for customers on flaky
internet. Today it's one big zip, so any drop restarts from zero. Design something more resilient.

**Kiro:** The failure is that the **unit of download is the whole batch**, so a single TCP blip costs
you everything. Make the unit one *file* and make every transfer resumable:

- Bulk completion produces a **`manifest.json`** listing each file with its presigned URL, size, and
  SHA-256.
- Serve objects via **CloudFront over S3 with HTTP Range support**, so a client can **resume from the
  last byte** after a drop and **retry only the files that failed** — never the whole batch.
- Offer a streamed zip as a *convenience* for good connections, but it's not the resilient path.
- Expose progress via a simple **`GET /v1/jobs/{id}` poll**.

Now a dropped connection costs you one partial file, retried from its last byte, instead of 50.

**Me:** Compare WebSocket-pushed progress vs simple polling for these clients. I have a hypothesis:
polling wins for SMBs behind cheap proxies and flaky links. Tell me if I'm wrong.

**Kiro:** You're right, and here's the reasoning rather than just agreement:

- **WebSockets** need a persistent upgraded connection. Cheap corporate proxies, captive portals, and
  consumer routers frequently don't handle long-lived upgraded connections well — they buffer, time
  out, or strip the upgrade. And when the socket drops (which on a flaky link it will), you lose your
  progress channel and have to rebuild state. You're adding a fragile stateful connection to clients
  whose defining trait is *unreliable connections*.
- **Polling** is a plain stateless `GET` every few seconds. It survives proxy resets, NAT timeouts,
  and reconnects for free — each poll is independent, so a dropped request just means the next one
  succeeds. It's also trivial to implement on any client and dirt cheap at this scale.

WebSockets would be the right call if you needed sub-second push at high fan-out. For "tell an SMB
their 100-doc job is 60% done," polling is more robust *and* simpler. I'd only revisit at very high
job volume where polling chattiness becomes a cost.

**Me:** That matches my read — overriding any instinct to reach for WebSockets. Now the mechanism:
how does HTTP Range actually help here, and what does the *client* need to implement to use it?

**Kiro:** HTTP Range lets the client ask for a byte sub-range of an object instead of the whole thing:

- S3 (and CloudFront in front of it) advertise `Accept-Ranges: bytes`. The client requests
  `Range: bytes=<lastReceived>-` to resume a partial download from where it dropped; the server
  responds `206 Partial Content` with `Content-Range`.
- So after a drop, the client doesn't refetch the 8MB it already has — it asks for the remaining tail.

What the client must implement:

1. **Track bytes received per file** (and the file's total size from the manifest).
2. On failure, **re-issue the GET with a `Range` header** starting at the last received byte, and
   append to the partial file rather than overwriting.
3. **Retry with backoff** per file, capped, and mark a file failed only after exhausting retries.
4. **Verify the SHA-256** from the manifest after assembly to confirm the resumed file isn't corrupt.
5. Iterate the manifest and only retry the files not yet complete.

It's a modest client helper — I'd ship a small JS snippet so customers don't have to get Range/retry
logic right themselves. The server side is basically free because S3 supports Range natively.

---

## 6. Tamper-evidence

**Me:** Compliance wants to *prove* a PDF wasn't modified after generation. Compare three options and
tell me which is right-sized: storing a SHA-256 in our DB, vs KMS asymmetric signing, vs a full
DSC/PKI digital signature under the IT Act.

**Kiro:** Lay them on a spectrum of strength vs effort:

- **SHA-256 in our DB.** Cheap, trivial. But it only proves integrity *if you trust us* — an insider
  (or a breach) can change both the PDF and the stored hash, and no outside party can detect it.
  Weak on non-repudiation. Fine for "detect accidental corruption," not for "prove to an auditor."
- **KMS asymmetric signing.** The worker computes the PDF's SHA-256 and signs it with a **private key
  that never leaves KMS**; the signature + key ID + timestamp are embedded in the PDF and recorded.
  Anyone with the **public key** can verify the document is byte-for-byte unmodified, *without
  trusting or contacting us*. We can't silently re-sign because we don't hold the private key in a
  way that's exportable. Strong non-repudiation, low integration cost.
- **Full DSC/PKI under the IT Act (eMudhra/HSM).** Legally recognized digital signature. Strongest
  legally, but heavyweight — CA integration, certificate lifecycle, HSM — and overkill unless
  compliance explicitly needs a *legally valid e-signature*.

**Right-sized: KMS asymmetric signing + an S3 Object Lock (WORM) archive.** It gives independent,
offline-verifiable proof of integrity and non-repudiation without standing up a CA. I'd only go to
full DSC if legal says GST e-signature validity is mandatory — and I'd flag that gap explicitly rather
than pretend KMS closes it.

**Me:** Drill into the verification story, because that's the whole point. With KMS signing, how can
an auditor verify a PDF *without trusting us or contacting us at all*?

**Kiro:** That's exactly what asymmetric signing buys you. The flow:

1. We publish the **public key** (it's public by definition — in our docs, a well-known URL, or
   handed to the auditor once). The matching private key stays in KMS and never leaves.
2. The signature, the signing key ID, and the timestamp are embedded in the PDF metadata and also
   recorded alongside the object.
3. To verify, the auditor — **offline, with only the PDF and the public key** — recomputes the PDF's
   SHA-256 over the signed byte range, then checks the embedded signature against that hash using the
   public key (standard `verify` with the public key, no AWS call needed).
4. If it validates, the document is byte-for-byte what we signed; if a single byte changed, the
   signature fails.

The crucial property: verification needs **only the public key**, so the auditor never has to trust
our database, our API, or even our continued existence. I'd ship a tiny standalone verification script
(public key in, PDF in, pass/fail out) so they can do it on an air-gapped machine.

**Me:** Now state the limitation honestly — what's the gap between "cryptographic integrity" and a
"legally-valid digital signature"? I want this called out, not buried.

**Kiro:** They are different claims and KMS signing only delivers the first:

- **Cryptographic integrity / non-repudiation (what KMS gives you):** "This file has not been altered
  since *this key* signed it, and only the holder of that key could have signed it." It proves the
  bytes are intact and tie to our key.
- **Legally-valid digital signature (what a DSC under the IT Act gives you):** the signing key is
  bound to a *legally recognized identity* via a licensed Certifying Authority, satisfying the
  statutory requirements for a document to be treated as signed in law (court-admissible as a
  signature, GST e-invoice signing rules, etc.).

The gap: our KMS key proves *a key* signed it, but that key isn't a CA-issued identity certificate, so
it isn't, by itself, a legally valid signature under the IT Act. For tamper-evidence and audit it's
strong and right-sized; for *legal* e-signature validity it's insufficient and we'd integrate an
eMudhra/HSM-backed DSC. I'd document this as a known limitation and future work, not let anyone
assume KMS == legal signature.

---

## 7. Ingress & API surface

**Me:** For bulk, the monolith wants to push 100 docs with full data in one call. Does that hit any
AWS payload limit — Lambda invoke, API Gateway, ALB? If so, how should bulk ingress actually work?

**Kiro:** Yes, it collides with hard limits, and this is easy to miss. A 100-doc bulk payload where
each doc has 500+ line items is easily tens of MB. The front-door caps:

- **Lambda synchronous invoke payload: 6 MB.** (256 KB async.)
- **API Gateway: 10 MB.**
- **ALB request body: ~1 MB by default.**

So inlining full bulk data in the request **will fail** at scale. The fix is **reference-based bulk
ingress**: the monolith writes the frozen snapshot to **S3 via a presigned PUT**, then calls the API
with just a **`snapshot_id`** (a few hundred bytes). The render workers read the snapshot from S3.
This sidesteps every payload limit *and* gives you the immutable consistency artifact from §4 for
free. Single docs are small enough to inline in the request body; only bulk needs the S3 indirection.
So the same decision solves two problems — payload limits and data consistency — which is why it's the
spine of the design.

**Me:** Front door choice: Lambda Function URL vs ALB vs API Gateway, for a *single trusted internal
caller* (the monolith). Which, and what hidden fixed cost or limit am I missing?

**Kiro:** For one trusted internal caller, **Lambda Function URL + IAM (SigV4) auth.** Reasoning:

- **ALB:** ~$16–22/month **fixed** (plus LCUs) whether or not anyone calls it. At a per-customer
  render cost of ~$3–4, a $20 fixed front door would *dominate* the bill — 3–6× the actual compute —
  for zero benefit at one caller. Hidden cost is the fixed hourly charge.
- **API Gateway:** per-request (fine) but adds a **10 MB body cap** and a middleware tier you don't
  need for a single internal caller. Its value (usage plans, request transformation, throttling
  tiers) is wasted here.
- **Lambda Function URL:** **no hourly/fixed cost**, supports IAM auth natively, scales with the
  function. The monolith signs requests with SigV4; no public exposure.

The hidden thing to watch: a Function URL **lacks WAF integration, request transformation, and usage
plans**, and it still carries the **6 MB invoke payload limit** — which is precisely why bulk uploads
its snapshot to S3 directly instead of through the API. If we later expose this beyond the monolith,
I'd revisit (likely CloudFront + WAF in front). For one trusted caller, the Function URL keeps the
"no fixed infra" cost story honest.

---

## 8. Cost model

**Me:** Give me a line-by-line monthly cost for one customer doing 30k PDFs/month in ap-south-1. Show
the Lambda GB-s math explicitly — I'll sanity-check it.

**Kiro:** Assumptions: 30,000 renders; 90% standard (2GB, 3s), 10% heavy (4GB, 5s); avg PDF 0.5MB;
~15GB egress; FX ₹83/$.

Lambda GB-s math first:

```
Standard: 27,000 × (2GB × 3s)  = 27,000 × 6 GB-s   = 162,000 GB-s × $0.00001667 ≈ $2.70
Heavy:     3,000 × (4GB × 5s)  =  3,000 × 20 GB-s  =  60,000 GB-s × $0.00001667 ≈ $1.00
Requests: 30,000 × $0.20/1M ≈ $0.01
```

Full table:

| Line item | USD/mo |
|-----------|-------:|
| Lambda render — standard | $2.70 |
| Lambda render — heavy | $1.00 |
| Lambda requests | $0.01 |
| Lambda control plane (API + status) | $0.04 |
| Front door (Function URL + IAM) | $0.00 |
| Warm pool (per-customer marginal slice) | $1–3 |
| S3 storage (hot + Glacier tail) | $0.40 |
| S3 requests | $0.20 |
| DynamoDB (on-demand) | $0.40 |
| SQS | $0.00 |
| CloudFront egress (15GB × ~$0.109/GB India) | $1.70 |
| KMS (1 key + 30k signs) | $1.45 |
| CloudWatch | $1.50 |
| NAT Gateway (deliberately $0) | $0.00 |
| **Total (marginal/customer)** | **≈ $9–12** |

**Me:** Let me check the render line: 27,000 × 6 = 162,000 GB-s, × 0.00001667 = $2.70. Heavy:
3,000 × 20 = 60,000 × 0.00001667 = $1.00. Both tie out. Now stress-test the *shape* of this bill —
which single line item dominates, and is render compute actually the expensive part or is it
something like NAT Gateway, an ALB, or egress?

**Kiro:** This is the punchline of the whole exercise: **render compute is the *smallest* meaningful
line (~$3.70 combined), not the biggest.** What actually moves the bill:

- **The things you *avoided* dominate by their absence.** A single **NAT Gateway** is ~$32/month +
  data — by itself ~3× the entire render cost — which is why the render Lambdas run outside the VPC
  and reach S3/SQS/DDB/KMS over public AWS endpoints + free gateway endpoints. An **ALB** would have
  been ~$20/month fixed, again multiples of the render. Avoiding both is the single biggest cost
  decision.
- **Among what remains, no one line dominates** — CloudFront egress ($1.70), KMS ($1.45),
  CloudWatch ($1.50), and the warm-pool slice ($1–3) are all comparable to or larger than the
  standard render line. CloudWatch is quietly significant and worth watching (log retention/sampling).

So the expensive part is emphatically **not** the rendering. If someone optimizes this design by
shaving render cost, they're polishing the smallest line while ignoring that the real levers are
"don't add a NAT/ALB" and "keep logs in check." That's the signal that **budget is not the binding
constraint** — concurrency, the OOM cliff, consistency, and downloads are.

**Me:** Against the ₹12,500/$150 budget, how much headroom is there, and would it still fit at 10×?

**Kiro:** At ~$9–12/month you're using **~6–8% of the $150 budget** — ~13–16× headroom. At **10×**
volume (300k/customer/month), the usage-based lines (render, egress, requests, DynamoDB) scale
roughly linearly to ~$90–100, while fixed-ish lines (one KMS key, the amortized warm pool) barely
move — so 10× lands around **~$100/month, still under budget.** The conclusion I'd put in front of the
team: the budget comfortably survives 10×, so the 10× problem is about **concurrency limits and
fairness, not money.** Cost is simply not where this design lives or dies.

---

## 9. Critical evaluation

**Me:** Turn it on yourself. Review the design you just helped me build and tell me its single
weakest point — not a list, the one thing.

**Kiro:** Single weakest point: **cold starts vs the 5s single SLO, resting on unvalidated estimates.**
The whole single-lane latency guarantee depends on provisioned concurrency sized (~45) against my
*estimated* ~1.5–2GB memory and ~1–3s cold-start numbers. If those estimates are wrong, the warm-pool
sizing is wrong in both directions: under-provision and you breach the 5s SLO during bursts;
over-provision and you pay for idle warm capacity. It's the one knob where being wrong directly
violates a stated requirement, and it's the one number I haven't measured. Everything else in the
design degrades gracefully; this one fails the SLO outright if mis-tuned. That's why "build the
Chromium-Lambda layer and benchmark real p50/p95/p99 cold-start + render" is my #1 next step.

**Me:** What would break *first* at 10× load — is the binding constraint cost, concurrency, or
something else?

**Kiro:** Not cost (we just showed 10× still fits the budget). The binding constraint is
**concurrency and fairness**, specifically:

- **Lambda account concurrency.** Peak goes from ~83 to ~830+; the default 1000 account concurrency
  becomes a real ceiling, and burst scale-up rate may not keep pace, so the single fast-lane could
  start shedding to the queue and breaching its SLO.
- **Bulk fairness.** At 10× a few large tenants' bulk jobs can starve others through the shared bulk
  lane — you'd need per-tenant queue sharding / fairness, not one global bulk queue.
- **Warm-pool economics shift.** At sustained 10× the always-on crossover gets closer, so a
  **warm Fargate/EC2 baseline + Lambda burst overflow** likely becomes the right model — a re-architecture
  of the compute tier, not a cost problem.

So the first thing to break is the single-lane SLO under concurrency pressure, followed by bulk
fairness. Both are concurrency/fairness problems.

**Me:** Name one important production concern the problem statement never mentioned, and why it
matters.

**Kiro:** **Authorization and tenant isolation on the download path.** The brief specifies what to
generate and how fast, but never *who is allowed to download a given PDF* — and these are
multi-tenant **financial GST invoices**. A presigned S3 URL is a **bearer token**: anyone who gets
the link can fetch the document. If a link leaks via logs, browser history, a forwarded email, or a
referer header, **another company's invoice is exposed.** That's a confidentiality + compliance
incident, not a missing feature, and it's invisible until it happens.

The design must therefore: scope every URL to a single object, keep TTLs **short** (minutes), re-issue
on demand via an authenticated `GET /v1/jobs/{id}` that checks the caller's tenant, log every download
for the audit trail, and never embed long-lived URLs in the manifest. Two runners-up I'd also raise:
**idempotency** (retries minting duplicate invoice numbers) and **deterministic rendering** (a pinned
font/Chromium so a legal record renders identically next year).

**Me:** Last one, and be honest: where in *this* conversation did you give me a generic or wrong
answer that I had to correct?

**Kiro:** Three clear places, and you caught all three:

1. **OOM (§3).** My first answer was the textbook `--no-sandbox` / bigger `--max-old-space-size` /
   restart-the-browser list. You correctly called it out as *moving the cliff, not removing it.* The
   real fix — pre-flight row-count routing + per-invocation isolation + **paginated rendering** +
   graceful partial success — only came out after your pushback. Pagination (bounding memory by page,
   not row count) is the part I should have led with.
2. **Shared browser.** I floated "restart a long-lived browser" for throughput; you overrode it,
   rightly, because in an OOM-prone workload one shared browser crash takes down every co-resident
   render. One isolated browser per invocation is correct.
3. **I under-counted bulk and hand-waved the warm pool.** I plugged in "10 bulk/min" without flagging
   it as an assumption, and earlier framing treated cold starts as cheaply mitigated without owning
   that the single lane needs ~45 warm instances. You forced both into the open.

The thread connecting all three: my defaults were the *common-case* answers (tune the engine, share
the browser, accept the stated numbers), and the right answers came from you insisting on
correctness, isolation, and re-deriving the math. The load/budget reconciliation in §0/§3 is the best
example — taking "1000/min" and "30k/month" at face value would have framed this as a cost problem;
dividing it out yourself showed cost is the *easy* axis and concurrency is the real one.

---

_End of session. Exported for `APPROACH.md` §5._
