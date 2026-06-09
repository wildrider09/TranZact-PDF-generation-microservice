#!/usr/bin/env python3
"""
Generates architecture-diagram.svg for the TranZact PDF Generation Microservice.
Monochrome, pure-Python SVG (no external deps). Renders a PNG too if PyMuPDF
(fitz) is installed.

Layout philosophy: 4 logical columns (clients / control plane / queues / workers)
plus a storage-delivery-security band along the bottom. Boxes are registered by
name; arrows anchor to box edges and are routed in dedicated gutters / horizontal
channels so no connector crosses a box. Generous whitespace, compact boxes.

Run:  python3 gen_diagram.py
Out:  ../architecture-diagram.svg  (+ ../architecture-diagram.png if fitz present)
"""
import os
import html

W, H = 1640, 1000

INK  = "#1f2933"
LINE = "#334155"
MUTE = "#6b7686"
BG   = "#ffffff"

parts = []
boxes = {}   # name -> (x, y, w, h)

def esc(s):
    return html.escape(s, quote=True)

def box(name, x, y, w, h, title, lines=None, title_size=12.5, line_size=9.5):
    boxes[name] = (x, y, w, h)
    parts.append(
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" ry="8" '
        f'fill="{BG}" stroke="{LINE}" stroke-width="1.4"/>'
    )
    ty = y + 19
    parts.append(
        f'<text x="{x+w/2}" y="{ty}" text-anchor="middle" '
        f'font-family="Helvetica,Arial,sans-serif" font-size="{title_size}" '
        f'font-weight="700" fill="{INK}">{esc(title)}</text>'
    )
    if lines:
        ly = ty + 16
        for ln in lines:
            parts.append(
                f'<text x="{x+w/2}" y="{ly}" text-anchor="middle" '
                f'font-family="Helvetica,Arial,sans-serif" font-size="{line_size}" '
                f'fill="{MUTE}">{esc(ln)}</text>'
            )
            ly += line_size + 4

# --- anchor helpers: return a point on a box edge, optional fractional offset ---
def _b(name):
    return boxes[name]

def L(name, f=0.5):          # left edge, f down from top
    x, y, w, h = _b(name); return (x, y + h * f)
def R(name, f=0.5):          # right edge
    x, y, w, h = _b(name); return (x + w, y + h * f)
def T(name, f=0.5):          # top edge, f across from left
    x, y, w, h = _b(name); return (x + w * f, y)
def Bt(name, f=0.5):         # bottom edge
    x, y, w, h = _b(name); return (x + w * f, y + h)

def header(x, y, text):
    parts.append(
        f'<text x="{x}" y="{y}" font-family="Helvetica,Arial,sans-serif" '
        f'font-size="11" font-weight="700" letter-spacing="0.8" '
        f'fill="{MUTE}">{esc(text.upper())}</text>'
    )

def poly(points, label=None, dashed=False, lx=None, ly=None, lsize=10,
         lanchor="middle"):
    dash = ' stroke-dasharray="5 4"' if dashed else ""
    d = "M " + " L ".join(f"{x} {y}" for x, y in points)
    parts.append(
        f'<path d="{d}" fill="none" stroke="{LINE}" stroke-width="1.4" '
        f'stroke-linejoin="round" marker-end="url(#arrow)"{dash}/>'
    )
    if label:
        if lx is None:
            lx = (points[0][0] + points[-1][0]) / 2
        if ly is None:
            ly = (points[0][1] + points[-1][1]) / 2 - 5
        common = (
            f'x="{lx}" y="{ly}" text-anchor="{lanchor}" '
            f'font-family="Helvetica,Arial,sans-serif" font-size="{lsize}" '
            f'font-weight="700"'
        )
        # white underlay first, dark text on top (paint-order-independent).
        parts.append(
            f'<text {common} fill="{BG}" stroke="{BG}" stroke-width="4" '
            f'stroke-linejoin="round">{esc(label)}</text>'
        )
        parts.append(f'<text {common} fill="{INK}">{esc(label)}</text>')

# ---- canvas + title ------------------------------------------------------
parts.append(f'<rect x="0" y="0" width="{W}" height="{H}" fill="{BG}"/>')
parts.append(
    f'<text x="44" y="46" font-family="Helvetica,Arial,sans-serif" '
    f'font-size="23" font-weight="800" fill="{INK}">'
    f'PDF Generation Microservice \u2014 Architecture</text>'
)
parts.append(
    f'<text x="44" y="70" font-family="Helvetica,Arial,sans-serif" '
    f'font-size="12" fill="{MUTE}">'
    f'Serverless, async, queue-based. Single (fast lane) + Bulk (\u2264100, '
    f'snapshot-isolated). Decoupled from the Django monolith.</text>'
)

# ---- column x-origins (wide gutters between them) ------------------------
AX, AW = 52,  226     # clients
BX, BW = 372, 238     # control plane
CX, CW = 722, 198     # queues
DX, DW = 1026, 280    # workers

# ---- column headers ------------------------------------------------------
header(AX,  124, "Existing infra (do not re-architect)")
header(BX,  124, "PDF service \u00b7 control plane")
header(CX,  124, "Decoupling queues (SQS)")
header(DX,  124, "Render workers (Lambda + Chromium)")
header(AX,  702, "Storage \u00b7 delivery \u00b7 security")

# ---- Column A: clients ---------------------------------------------------
box("client", AX, 150, AW, 90, "End User (SMB browser)",
    ["Triggers single / bulk from ERP UI",
     "Downloads via presigned URLs",
     "Often on unreliable internet"])
box("django", AX, 300, AW, 102, "Django Monolith (caller)",
    ["EC2 r6i.large \u00b7 2 vCPU \u00b7 16GB",
     "PostgreSQL RDS + Redis",
     "Reads in ONE txn:",
     "single inline \u00b7 bulk \u2192 S3 (ref)"])

# ---- Column B: control plane --------------------------------------------
box("api", BX, 150, BW, 90, "PDF API (Lambda Function URL + IAM)",
    ["POST /v1/documents  (single)",
     "POST /v1/bulk  (\u2264100, by ref)",
     "GET /v1/jobs/{id}  (progress)"])
box("snap", BX, 300, BW, 86, "Snapshot Store (S3)",
    ["Immutable job spec, written",
     "before any render \u2192 all N",
     "PDFs share one snapshot"])
box("ddb", BX, 452, BW, 86, "Job Status (DynamoDB)",
    ["job_id \u00b7 total \u00b7 done \u00b7 failed[]",
     "idempotency \u00b7 snapshot hash",
     "polled via GET /v1/jobs/{id}"])

# ---- Column C: queues ----------------------------------------------------
box("q_single", CX, 150, CW, 58, "Single queue (fast lane)",
    ["overflow when sync saturates"])
box("q_bulk", CX, 244, CW, 58, "Bulk queue (fan-out)",
    ["1 msg / doc \u00b7 throttled"])
box("q_heavy", CX, 338, CW, 58, "Heavy queue (\u2265200 rows)",
    ["routed by pre-flight"])
box("dlq", CX, 432, CW, 54, "DLQ (after N retries)",
    ["poison / persistent OOM"])
box("zip", CX, 522, CW, 70, "Zip assembler",
    ["on complete: stream S3",
     "\u2192 zip + manifest.json"])

# ---- Column D: workers ---------------------------------------------------
box("w_std", DX, 150, DW, 102, "Standard worker (2 GB)",
    ["Lambda + Puppeteer / Chromium",
     "1 page / invocation \u00b7 isolated",
     "kill > 25s \u00b7 SHA-256 + KMS sign",
     "scales 0 \u2192 1000 concurrent"])
box("w_heavy", DX, 302, DW, 92, "Heavy worker (4\u20136 GB)",
    ["for 200\u2013500+ line-item docs",
     "paginated / streamed render",
     "avoids OOM \u00b7 retry target"])
box("kms", DX, 420, DW, 84, "KMS (asymmetric signing)",
    ["workers sign SHA-256 of each PDF",
     "PAdES-style \u00b7 public key verifies",
     "non-repudiation"])
box("tmpl", DX, 536, DW, 84, "Template Store (S3, versioned)",
    ["invoice_gst@v4 \u00b7 PO@v7 \u00b7 fonts",
     "baked into image (no runtime dep)",
     "immutable versions \u00b7 preview"])

# ---- Bottom band: storage / delivery / security -------------------------
box("cf", AX, 726, AW, 110, "CloudFront (download edge)",
    ["edge cache \u00b7 HTTP Range",
     "resumable \u00b7 lower egress",
     "single download starts < 5s"])
box("s3", BX, 726, BW, 110, "S3 (generated PDFs + zips)",
    ["~0.5 MB avg \u00b7 presigned GET",
     "per-file manifest for retry",
     "HTTP Range byte-serving",
     "lifecycle \u2192 Glacier Deep Archive"])
box("worm", CX, 726, CW, 110, "S3 Object Lock (WORM)",
    ["compliance copy \u00b7 immutable",
     "retention = GST 7 yrs",
     "tamper-evident at rest"])
box("cw", DX, 726, DW, 110, "CloudWatch + Alarms",
    ["queues / workers / DLQ",
     "queue depth \u00b7 OOM rate \u00b7 p95",
     "DLQ size \u00b7 cost \u2192 SNS"])

# =========================================================================
# Arrows  (orthogonal; routed in gutters / channels, never through a box)
# =========================================================================
# --- client + control-plane flow ---
poly([Bt("client"), T("django")], "1 trigger", lx=200, ly=276, lanchor="start")
# 2 POST: django right -> up gutter -> api left
poly([R("django", 0.30), (340, 330), (340, 180), L("api", 0.33)],
     "2 POST", lx=344, ly=250, lanchor="start")
# 2b bulk snapshot PUT: django right -> snap left
poly([R("django", 0.82), (326, 394), (326, 344), L("snap", 0.50)],
     "2b snapshot PUT", lx=300, ly=420, lanchor="start")
# 3 api -> snap (reference)
poly([Bt("api", 0.50), T("snap", 0.50)], "3 snapshot ref", lx=528, ly=274,
     lanchor="start")
# 4 api -> ddb (create job) via right channel
poly([R("api", 0.85), (672, 226), (672, 496), R("ddb")],
     "4 create job", lx=676, ly=470, lanchor="start")
# 19 poll: ddb -> django (dashed)
poly([L("ddb", 0.55), (352, 500), (352, 360), R("django", 0.58)],
     "19 poll", dashed=True, lx=348, ly=430, lanchor="end")

# --- API -> queues ---
poly([R("api", 0.20), (708, 168), (708, 179), L("q_single")],
     "5 overflow", lx=662, ly=160)
poly([R("api", 0.42), (688, 196), (688, 273), L("q_bulk")],
     "6", lx=692, ly=250, lanchor="start")
poly([R("api", 0.64), (700, 215), (700, 367), L("q_heavy")],
     "6b \u2265200 rows", lx=704, ly=330, lanchor="start")

# --- single: primary synchronous direct invoke (top channel, just below headers) ---
poly([T("api", 0.50), (492, 143), (1110, 143), T("w_std", 0.30)],
     "5* single: sync invoke", lx=800, ly=139)

# --- queues -> workers ---
poly([R("q_single"), L("w_std", 0.37)], "7", lx=970, ly=172)
poly([R("q_bulk"), (974, 273), (974, 214), L("w_std", 0.63)],
     "8", lx=978, ly=250, lanchor="start")
poly([R("q_heavy"), (992, 367), (992, 348), L("w_heavy", 0.50)],
     "9", lx=996, ly=372, lanchor="start")

# --- worker failure handling (dashed) ---
poly([L("w_std", 0.92), (1002, 244), (1002, 388), R("q_heavy", 0.85)],
     "OOM retry", dashed=True, lx=998, ly=312, lanchor="end")
poly([L("w_heavy", 0.95), (960, 390), (960, 459), R("dlq")],
     "give up", dashed=True, lx=956, ly=438, lanchor="end")

# --- worker -> KMS (short, adjacent) ---
poly([Bt("w_heavy", 0.50), T("kms", 0.50)], "sign", dashed=True, lx=1210,
     ly=410, lanchor="start", lsize=9)

# --- template store -> workers (load versioned template; left gutter, dashed) ---
poly([L("tmpl", 0.5), (1012, 578), (1012, 340), L("w_heavy", 0.41)],
     "load template @ver", dashed=True, lx=1010, ly=470, lanchor="middle",
     lsize=9)

# --- storage return paths (right margin + low channels, all clear of boxes) ---
# 12 workers -> S3 (write, signed): right margin down, then left along y=636
poly([R("w_std", 0.50), (1356, 201), (1356, 636), (492, 636), T("s3", 0.50)],
     "12 write PDF (KMS-signed)", lx=820, ly=630)
# 14 worker -> Job Status (progress): right margin, channel y=662
poly([R("w_std", 0.84), (1384, 236), (1384, 662), (470, 662), Bt("ddb", 0.41)],
     "14 progress", dashed=True, lx=905, ly=656)
# 15 zip -> S3
poly([Bt("zip", 0.50), (821, 672), (560, 672), T("s3", 0.78)],
     "15 zip + manifest", lx=690, ly=666, lanchor="end")

# --- delivery + archive (bottom band) ---
poly([L("s3", 0.38), R("cf", 0.38)], "17 presigned", lx=326, ly=760)
poly([R("s3", 0.52), L("worm", 0.52)], "archive", lx=666, ly=774)
poly([L("cf", 0.38), (26, 768), (26, 195), L("client", 0.50)],
     "18 download (resumable)", dashed=True, lx=22, ly=486, lanchor="start")

# ---- footer --------------------------------------------------------------
parts.append(
    f'<text x="44" y="958" font-family="Helvetica,Arial,sans-serif" '
    f'font-size="10.5" fill="{MUTE}">'
    f'Solid = request / data path \u00b7 dashed = async status, retry, signing, '
    f'download. Numbers indicate flow order; 5* is the primary single path (sync), '
    f'5 its overflow.</text>'
)

svg = (
    f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
    f'viewBox="0 0 {W} {H}">\n'
    f'<defs><marker id="arrow" viewBox="0 0 10 10" refX="8.5" refY="5" '
    f'markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">'
    f'<path d="M 0 0 L 10 5 L 0 10 z" fill="{LINE}"/></marker></defs>\n'
    + "\n".join(parts) + "\n</svg>\n"
)

here = os.path.dirname(os.path.abspath(__file__))
out_svg = os.path.join(here, "..", "architecture-diagram.svg")
with open(out_svg, "w") as f:
    f.write(svg)
print("wrote", os.path.normpath(out_svg))

try:
    import fitz  # PyMuPDF
    out_png = os.path.join(here, "..", "architecture-diagram.png")
    doc = fitz.open(out_svg)
    pix = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2))
    pix.save(out_png)
    print("wrote", os.path.normpath(out_png))
except Exception as e:
    print("PNG render skipped:", e)
