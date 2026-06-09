#!/usr/bin/env python3
"""
verify_pdf.py — offline tamper-evidence verification (illustrative).

Lets a customer or auditor prove a PDF was not modified after generation, WITHOUT trusting or
contacting us: they verify the embedded signature against our PUBLIC key.

Trust model (see APPROACH.md §4 Decision 6):
  - The render worker hashed the PDF (SHA-256) and signed that hash with a KMS *private* key
    that never leaves AWS KMS.
  - The signature + signer key id are stored alongside / embedded in the PDF.
  - Anyone with the *public* key can verify. We cannot silently re-sign (non-repudiation).

Usage:
  python3 verify_pdf.py invoice.pdf invoice.sig public_key.pem
"""
import sys
import hashlib
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.exceptions import InvalidSignature


def verify(pdf_path: str, sig_path: str, pubkey_path: str) -> bool:
    pdf_bytes = open(pdf_path, "rb").read()
    signature = open(sig_path, "rb").read()
    public_key = serialization.load_pem_public_key(open(pubkey_path, "rb").read())

    # 1) Recompute the digest of the bytes we actually hold.
    digest = hashlib.sha256(pdf_bytes).hexdigest().encode()

    # 2) Verify the signature over that digest (RSASSA-PKCS1v1.5 / SHA-256 to match the signer).
    try:
        public_key.verify(signature, digest, padding.PKCS1v15(), hashes.SHA256())
        return True
    except InvalidSignature:
        return False


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(2)
    ok = verify(sys.argv[1], sys.argv[2], sys.argv[3])
    print("VERIFIED — PDF is unmodified" if ok else "FAILED — PDF was altered or signature mismatch")
    sys.exit(0 if ok else 1)
