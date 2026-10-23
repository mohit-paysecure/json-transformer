# Approvely (Coinflow) Venmo payout — Sumsub share token

Approvely (Coinflow) Venmo payout. KYC is **not** part of the payout. The customer is verified beforehand
by our own KYC flow (`/kyc/verify`, `sumsub/`), and the payout only checks that result in `kyc_record`.
It then hands Coinflow a Sumsub share token so Coinflow can reuse the same verification.

The share token is single-use and short-lived (`ttlInSecs=600`), so it is minted inside the payout, right
before Coinflow consumes it. It is never stored.

## Files

| file | `payment_flow` |
| --- | --- |
| `PAYOUT-VENMO.json` | `PAYOUT-VENMO` |
| `PAYOUT-VENMO-POSTREDIRECT2.json` | `PAYOUT-VENMO-POSTREDIRECT2`: return from Coinflow's 451 `verificationLink` |
| `PAYOUT-VENMO-TRANSACTIONINQUERY.json` | `PAYOUT-VENMO-TRANSACTIONINQUERY` |
| `REDIRECT.json` | `REDIRECT` |

**Inquiry:** when Coinflow returns no withdrawal (a payout still on the 451 `verificationLink`, never
submitted), `status` is skipped, so the payout's status is left untouched.
- Rendered offline: no withdrawal → `{code: fail}` with no `status`; settled → `paid`; failed → `payment_failed`.

**REDIRECT:** only the stages this setup needs:
- `stage=sumsub_venmo_verification` → `PAYOUT-VENMO-POSTREDIRECT2`
- plus the existing `bank_link`, `bank_link_redirect`, `rtp_bank_link`, `ach_payin` and `applepay_payin`.

It has no KYC stages. Pushing it over the Approvely `REDIRECT` row that the other Approvely methods (cards,
PayPal, the current ACH) share would remove the stages those methods still use. Deploy it only where that row
serves this setup.

**Webhook:** `approvely/approvely_common_webhook.json`, shared across every Approvely method. It is not copied here.

## PAYOUT-VENMO

| step | call | next |
| --- | --- | --- |
| 0 | `GET /api/withdraw` + `GET_KYC_RECORD` | our KYC not `KYC_APPROVED` → **fail** · Coinflow approved and phone already linked → 5 · Coinflow approved → 3 · otherwise → 1 |
| 1 | Sumsub `POST /resources/accessTokens/shareToken` | no token → fail |
| 2 | Coinflow `POST /api/withdraw/kyc/share-token` (`vendor=sumsub`) | declined → fail · 451 `verificationLink` → redirect the customer, stop · withdrawer returned → 3 · neither (400) → fail |
| 3 | `POST /api/withdraw/venmo` | unchanged |
| 4 | `GET /api/withdraw` | unchanged |
| 5 | `POST /api/merchant/withdraws/payout/delegated` | unchanged |

Steps 1 and 2 are the `approvely_sumsub_ach` steps, with the store renamed to `approvelyVenmo`. One change
in step 2: a response with neither a withdrawer nor a `verificationLink` now fails the payout. The ACH copy
counts that as success and fails later at the payout call.

Steps 3–5 are the old Venmo steps 2–4, byte-for-byte, with `pspResponseN` shifted by one.

## 451 → PAYOUT-VENMO-POSTREDIRECT2

When Coinflow wants more from the customer, step 2 redirects them to `verificationLink`. The customer comes
back on `stage=sumsub_venmo_verification`:

0. `GET /api/withdraw` after a 3s wait. Approved and phone linked → 3 · approved → 1 · anything else → fail,
   with Coinflow's status in the message.
1. Link Venmo. 2. `GET /api/withdraw`. 3. Payout. These are the same steps as above.

It is a single check: a verification still `pending` after 3s fails the payout rather than waiting.

## Sumsub credentials: MID extra parameter

The Coinflow auth key (`##` fields 0–9) is unchanged. The Venmo config reads nothing past index 9.

The Sumsub creds go on the **Approvely MID's extra parameter** (`payment_bank_mid.extraparam`) as JSON:

```json
{"sumsub": {"appToken": "<Sumsub App Token>", "secretKey": "<Sumsub Secret Key>", "forClientId": "<Coinflow's client id in Sumsub>"}}
```

Step 1 parses `{{bankTransaction.extraParameter}}` with `OBJECT_TO_JSON` (the Rapyd/Paysafe pattern) into
the hidden `midExtraParam` node. It sends `appToken` as `X-App-Token`, signs with `secretKey`, and sends
`forClientId` in the body. The creds are hidden store values, so they never appear in the request body.

The URL is typed in the config: `https://api.sumsub.com/resources/accessTokens/shareToken`.

If the extra parameter is empty or missing a field, step 1 fails and so does the payout. Nothing falls back
to the auth key.

### Temporary: `staticShareToken`

Sumsub currently answers `403 User not authorized.`. Until that is fixed, add a static token to the same block:

```json
{"sumsub": {"appToken": "...", "secretKey": "...", "forClientId": "...", "staticShareToken": "any-string"}}
```

While it is set, step 2 sends it to Coinflow in place of Sumsub's token. Coinflow sandbox accepts any string.
Step 1 still calls Sumsub, so the 403 stays in the logs and in the step message. Rendered offline:

| Sumsub | `staticShareToken` | step 1 result |
| --- | --- | --- |
| 403 | set | `success`, sends the static token |
| 403 | absent | `fail` / `payment_failed`, message "User not authorized." |
| 200 | absent | `success`, sends Sumsub's real token |

**To go live, delete `staticShareToken` from the MID.** No JSON change is needed. While the key is present,
a real Sumsub failure is masked.

## Our KYC gate: `GET_KYC_RECORD`

Step 0 runs `{merchantId, customerId, merchantCustomerId}` through `GET_KYC_RECORD`
(`commongateway/operations/db/GetKycRecordOperation.java`). It reads the customer's `kyc_record`,
matching on customerId first and merchantCustomerId second. It returns
`{kycId, status, isKycApproved, providerReferenceId, product, test}`, or `""` when there is no record.

The newest `KYC_APPROVED` record wins, so a later failed re-verify does not hide an approval. Step 0 gates on
`status == KYC_APPROVED` and passes `providerReferenceId` (the Sumsub applicantId) to the share-token step.
No record, or a failed lookup, fails the payout.

The `test` flag is returned but not checked, so a sandbox KYC approval currently passes a live payout.
