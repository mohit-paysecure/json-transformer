"""Send a signed AptPay Apt-Verify webhook to UAT, to replay failure cases the sandbox cannot produce.

The sandbox always passes, so a negative result is tested by posting AptPay's own sample payload, signed with
the sandbox secret, for a record that is still pending. Our side cannot tell it from a real AptPay webhook.

Usage:
  export APTPAY_SECRET='<sandbox secret key>'
  python3 -I send_webhook.py <case> <aptpay verification id> [--url URL] [--bad-signature] [--dry-run]

Cases (from samples/):
  too-many-attempts  -> RESUBMISSION_REQUIRED   (documented "ID Verification Failed" sample)
  authenticity       -> KYC_REJECTED            (failCode 2)
  biometric          -> RESUBMISSION_REQUIRED   (failCode 3)
  expired            -> KYC_EXPIRED             (documented "Session Expired" sample)
  aml                -> KYC_REJECTED            (AML match)
  passed             -> KYC_APPROVED
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CASES = {
    "too-many-attempts": "wh_aptpay_reply_failed.json",
    "authenticity": "wh_failcode2.json",
    "biometric": "wh_failcode3.json",
    "expired": "wh_expired.json",
    "aml": "wh_aml.json",
    "passed": "wh_passed.json",
}

ap = argparse.ArgumentParser()
ap.add_argument("case", choices=sorted(CASES))
ap.add_argument("verification_id", type=int, help="AptPay verification id = providerReferenceId on the KYC record")
ap.add_argument("--url", default="https://test4.paymentsclub.net/webhook/aptpay")
ap.add_argument("--bad-signature", action="store_true", help="send a wrong body-hash (record must not change)")
ap.add_argument("--dry-run", action="store_true", help="print what would be sent, send nothing")
a = ap.parse_args()

secret = os.environ.get("APTPAY_SECRET")
if not secret:
    sys.exit("Set APTPAY_SECRET to the AptPay sandbox secret key first.")

payload = json.load(open(os.path.join(HERE, "samples", CASES[a.case])))
payload["id"] = a.verification_id
payload.setdefault("data", {})["id"] = a.verification_id
# Keep images out of the request; they are not used for the verdict.
for key in ("documentImage", "faceImage"):
    payload["data"].pop(key, None)

raw = json.dumps(payload, separators=(",", ":"))
signature = hmac.new(secret.encode(), raw.encode(), hashlib.sha512).hexdigest()
if a.bad_signature:
    signature = "0" * 128

print(f"case={a.case} verification_id={a.verification_id} url={a.url} bad_signature={a.bad_signature}")
print(raw[:300] + ("..." if len(raw) > 300 else ""))
if a.dry_run:
    sys.exit(0)

req = urllib.request.Request(a.url, data=raw.encode(), method="POST",
                             headers={"Content-Type": "application/json", "body-hash": signature})
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        print("HTTP", r.status, r.read().decode()[:200])
except urllib.error.HTTPError as e:
    print("HTTP", e.code, e.read().decode()[:200])
print("Expect 202. Then check the record: GET /kyc/{kycId} or the KYC dashboard.")
