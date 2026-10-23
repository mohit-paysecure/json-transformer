# AptPay Apt-Verify — KYC provider (sandbox)

Hosted IDV (government ID + selfie/liveness + AML). We create a session with
`POST /identity/vp/sendverificationlink`, the subject reaches AptPay's page through our
`/kyc/redirect/{kycId}`, and the result arrives as a signed webhook. The list API is the fallback poll.

Docs: https://api-doc.sandbox.aptpay.com/ (login required). Facts below were verified against the docs
and the sandbox on 2026-10-14.

## Config rows

KYC runs on its own bank, `aptpay-kyc` (id 967 on UAT, MID `aptpay-kyc-sbx-mid`). AptPay still
delivers every webhook to `/webhook/aptpay`, i.e. the payments bank `aptpay` (id 761), so the routing
row lives there and hands KYC events to provider `aptpay-kyc`.

| file | bank | `payment_flow` | note |
| --- | --- | --- | --- |
| `KYC-INITIATE.json` | aptpay-kyc (967) | `KYC-INITIATE` | 1 step |
| `KYC-INQUIRY.json` | aptpay-kyc (967) | `KYC-INQUIRY` | 1 step, list API |
| `KYC-WEBHOOK.json` | aptpay-kyc (967) | `KYC-WEBHOOK` | verifies `body-hash`, carries the verdict |
| `WEBHOOK_ROUTING.json` | **aptpay (761)** | `WEBHOOK_ROUTING` | **bank-wide** — see below |

Base URL is hard-coded to `https://sec.sandbox.aptpay.com`, like the existing AptPay payment configs on
bank 761. Production rows must use `https://sec.aptpay.com`.

## Auth key

Same layout as the existing AptPay MIDs (`aptpay-ach-payout-mid`): `apiKey##secretKey##aptoken`.
KYC uses index 0 (`AptPayApiKey` header) and index 1 (HMAC secret). Set the merchant's KYC MID
explicitly — `KycProviderResolver` falls back to the bank's first MID when none is named.

## Signing

- Outbound: `body-hash` = HMAC-SHA512(exact wire body, secretKey), lowercase hex, over `{{kycSign.body}}`.
  GET hashes an empty string — `{{kycSign.body}}` is `""` for a bodyless call.
- Webhook: AptPay signs the raw body the same way, header `body-hash`, same secret key.

## Webhook routing — why it is needed

AptPay has ONE webhook URL per account (or per `partnerGateway`); the sandbox account already points it at
`https://test4.paymentsclub.net/webhook/aptpay`. Apt-Verify results therefore land on the payments
endpoint. `WEBHOOK_ROUTING` sends `entity = identityVerificationsVp` to KYC; every other entity
(disbursement, ACH, merchant, AVS) maps to `PAYMENT`, i.e. exactly where it went before this row existed.

Known gap: `WEBHookController` logs the raw body and calls `insertLog` **before** routing, so an
Apt-Verify webhook (base64 ID/selfie images, document number, DOB, address) lands in app logs and the log
table. Needs a Java change (route before logging) before production.

## Flow

**KYC-INITIATE** — sends `firstName`/`lastName` (customer, then kycMetadata) and
`redirectUri = {{kycRedirect.returnUrl}}`. **No email/phone on purpose**: either makes AptPay send its
own link. Always sends `requireGeoLocation: true` (fixed in the mapping, not taken from the
request). Names come from `customer.fullName` (first / last word), falling back to `kycMetadata`.
Emits `providerReferenceId = id`, `redirectUrl = url`, `AWAITING_USER`, `terminal`,
`pollAfterSeconds = 900`. If no `url` comes back (e.g. 429 R001) it emits `KYC_FAILED` with the HTTP
status and AptPay error code — otherwise the record would be parked and polled for a session that
does not exist.

**KYC-WEBHOOK** — `providerReferenceId = id` (fallback `data.id`), signature check, and the verdict
applied directly (signed). A result with no verdict yet (endDate null) emits no status, so the record is
woken and KYC-INQUIRY decides.

**KYC-INQUIRY** — `GET /identity/vp/verifications?dateFrom=<today-7d>`, then each field is pulled from the
item whose `id` matches. The list is account-wide (other customers' names/addresses come back too), so
the webhook is the primary signal and polling is every 15 min. A record older than 7 days stops matching
and falls to expiry. The list API returns no images (`has_images` flag only).

## Verdict mapping (same logic in webhook and inquiry, first match wins)

| # | condition | status |
| --- | --- | --- |
| 1 | `status = PAYEE_VERIFICATION_FAILED` (webhook) or `failReason = Expired` | `KYC_EXPIRED` |
| 2 | `failCode` 0 / 33 | `KYC_EXPIRED` |
| 2 | `failCode` 2, 9, 12, 13, 14, 16 (authenticity, age, country/region/doc type, ID number) | `KYC_REJECTED` |
| 2 | `failCode` 1, 3–8, 10, 11, 15, 99, or any unknown code | `RESUBMISSION_REQUIRED` |
| 3 | an `info[]` / `data.warnings[]` entry with `decision = reject` | `RESUBMISSION_REQUIRED` for `DOCUPASS_TOO_MANY_ATTEMPTS`, `KYC_EXPIRED` for `EXPIRED`, else `KYC_REJECTED` |
| 3b | item-level `decision = reject` with no warning code (results API; seen in AptPay's 2026-10-16 email, not in the docs) | `KYC_REJECTED` |
| 4 | `aml` non-null (sanctions/PEP match) | `KYC_REJECTED` |
| 5 | completed, `endDate` set, `success = 1` | `KYC_APPROVED` |
| — | otherwise (not started / not found) | no status — keep waiting |

Why not trust `success`: AptPay's own "failed" sample has `success: 1, failCode: null`; the rejection
only shows in `info[].decision = reject`. Their "expired" sample uses `failCode: 33`, which is not in
their documented list.

**Compliance sign-off needed** on rows 2–4: which fail codes block re-verification (`KYC_REJECTED`) versus
allow a retry (`RESUBMISSION_REQUIRED`), and AML → `KYC_REJECTED`. AML is not mapped to `MANUAL_REVIEW`
on purpose: that state is not polled, the dashboard cannot decide it, and AptPay sends no follow-up, so
the customer would be stuck. In the list API an empty `aml: []` would count as a match (docs say it is
`null` when nothing matched).

`providerReview` holds only non-PII fields: verificationId, event, success, failCode, failReason,
rejectWarning, amlMatch, documentType, documentCountry, faceMatch, ipCountry, ipProxy, start/end dates.

## Testing

`test/AptKycHarness.java` runs all four configs through the real `JsonTransformer` against AptPay's
documented samples plus variants in `test/samples/` (create OK / 429, the 3 documented webhooks,
fail codes, AML, pending, a 7-item list, a disbursement for routing) and the failure samples AptPay
emailed on 2026-10-16 (`wh_aptpay_reply_failed.json`, `list_aptpay_reply.json`). All passing on
`integration-uat` code. Configs are generated by `test/gen_aptpay_kyc.py` — edit that, not the JSON.

## Sandbox probe results (2026-10-14)

- Auth works; GET with `body-hash` of `""` → 200; wrong hash → 401 `H001`.
- `GET /identity/vp/verifications` → `[]` (no sessions ever created on this account).
- `POST /identity/vp/sendverificationlink` → **429 `R001` "Too many requests"** on every attempt, with any
  body, after waiting, no `Retry-After`. Not burst throttling — likely Apt-Verify not enabled or
  capped on the sandbox account. **Ask AptPay to enable it**; until then only the harness can test this.
- `GET /identity/vp/images?id=1` hung past 40 s.

## AptPay reply (2026-10-16, Andrew Sas)

- Rate limit was applied by mistake and "rectified" — but our create still returned 429 R001 ~6h later.
- Sandbox has **no way to simulate failures**: every simulated attempt passes. Failure handling can only
  be tested with their sample payloads (now in `test/samples/`).
- Their results-API failure sample carries a top-level `decision: "reject"` and `face` / `verification` /
  `authentication` as booleans, and no `aml` key — none of which the docs show.

## Live sandbox findings (2026-10-16, after AptPay lifted the rate limit)

- Create works: `{"id": 6672, "url": "https://verify-demo.aptpaydev.com/?reference=sim…&redirectUri=…&e=s", "session": "sim…"}`.
  Sandbox links go to a **simulator**, not verifypro.aptpay.com.
- **The list API returns an object keyed by id** (`{"6672": {...}}`), not the documented array. KYC-INQUIRY
  reads both shapes (`GET_MAP_VALUE` for the object, list match for the array).
- **QR vs. direct flow is screen width only** — the page CSS shows the QR at `min-width: 1400px` and the
  capture flow below that ("mirrors the real VerifyPro behaviour"). No request parameter controls it;
  desktop and mobile user agents get identical HTML.
- The simulator is 7 click-through screens; the last one POSTs `docupass=<reference>` to
  `https://sec.sandbox.aptpay.com/verifypro/demo` (marks it passed) and then redirects to `redirectUri` —
  so redirectUri *does* work in the sandbox simulator.

## Open (not blockers)

1. AptPay: enable Apt-Verify on sandbox (R001); can Apt-Verify use its own `partnerGateway` webhook URL;
   exact session TTL (expired sample spans ~31 days); how to simulate pass/fail/expire; meaning of
   failCode 33.
2. Session TTL vs our expiry: a customer can finish on AptPay after our record expired; that webhook is
   ignored (record terminal). Decide kycExpiryInMinutes for AptPay merchants.
3. Java: route before raw-body logging in `WEBHookController`; add `AptPayApiKey`, `address1`,
   `address2`, `postcode`, `nationalIdentityNumber` to the KYC mask list.
4. Pushing verified name/address/DOB into `/identities/add` for ACH (SOW) is not covered —
   `GET_KYC_RECORD` exposes no extracted ID data.
