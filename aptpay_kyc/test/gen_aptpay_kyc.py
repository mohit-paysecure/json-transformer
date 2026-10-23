"""Generates the AptPay Apt-Verify KYC config rows. Run: python3 -I gen_aptpay_kyc.py <outdir>"""
import json
import os
import sys

BASE = "https://sec.sandbox.aptpay.com"
STORE = "aptpay"


def op(name, **params):
    return {"name": name, "params": params} if params else {"name": name}


KV = op("KEY_VALUE_LIST_TO_OBJECT")


def auth(index):
    return [op("SPLIT_STRING", delimiter="##"),
            op("GET_ELEMENT_AT_INDEX", index=index, defaultValue="")]


def headers(body_source):
    return {
        "mappings": [
            {"key": "Content-Type", "value": "application/json", "required": True},
            {"key": "AptPayApiKey", "value": "{{kycProvider.authKey}}", "operations": auth(0), "required": True},
            {"key": "body-hash", "required": True,
             "mappings": [
                 {"key": "input", "value": body_source},
                 {"key": "secretKey", "value": "{{kycProvider.authKey}}", "operations": auth(1)},
             ],
             "operations": [KV, op("COMPUTE_HMAC_SHA", algorithm="HmacSHA512", outputFormat="HEX")]},
        ],
        "operations": [KV],
    }


def url(*parts):
    return {"mappings": [p if isinstance(p, dict) else {"value": p} for p in parts],
            "operations": [op("LIST_VALUE_JOIN")]}


def hidden(key, **node):
    return {"key": key, "hidden": True, "storeIn": STORE, **node}


def s(key):
    return "{{store.%s.%s}}" % (STORE, key)


def mapper(pairs, default):
    return op("VALUE_MAPPER", mappings=[{"from": f, "to": t} for f, t in pairs], defaultValue=default)


def join(*values):
    return {"mappings": [{"value": v} for v in values], "operations": [op("LIST_VALUE_JOIN")]}


def first_non_empty(*values):
    # The trailing "" keeps the list non-empty: a non-leaf drops null children, and
    # GET_FIRST_NON_EMPTY_STRING throws on an empty list.
    return {"mappings": [{"value": v} for v in values] + [{"value": ""}],
            "operations": [op("GET_FIRST_NON_EMPTY_STRING")]}


def find_reject(list_source):
    return {"mappings": [{"key": "list", "value": list_source}, {"key": "matchValue", "value": "reject"}],
            "operations": [KV, op("FIND_OBJECT_IN_LIST_BY_FIELD_MATCH", fieldPath="decision", extractField="code")]}


# failCode -> status. Both int and string forms: AptPay documents numbers, nothing promises it stays that way.
RESUBMIT = "RESUBMISSION_REQUIRED"
REJECT = "KYC_REJECTED"
EXPIRE = "KYC_EXPIRED"
FAIL_CODES = {
    0: EXPIRE,     # session expired
    1: RESUBMIT,   # document not recognized / supported
    2: REJECT,     # authenticity check failed
    3: RESUBMIT,   # biometric verification failed
    4: RESUBMIT,   # document expired
    5: RESUBMIT,   # name verification failed
    6: RESUBMIT,   # date of birth verification failed
    7: RESUBMIT,   # address verification failed
    8: RESUBMIT,   # postcode verification failed
    9: REJECT,     # age verification failed
    10: RESUBMIT,  # key information missing
    11: RESUBMIT,  # front/back mismatch
    12: REJECT,    # country not allowed
    13: REJECT,    # region not allowed
    14: REJECT,    # document type not accepted
    15: RESUBMIT,  # phone verification failed
    16: REJECT,    # ID number verification failed
    33: EXPIRE,    # seen on the documented "session expired" sample, not in the list
    99: RESUBMIT,  # other error
}


def decision(src):
    """Shared verdict nodes. src maps logical fields to placeholders (or node builders)."""
    nodes = []
    nodes.append(hidden("endMissing", value=src["endDate"], operations=[op("CHECK_IF_EMPTY")]))

    # 1. expiry, from the top-level status (webhook only) or failReason.
    nodes.append(hidden("expiredByStatus", value=src["topStatus"],
                        operations=[mapper([("PAYEE_VERIFICATION_FAILED", EXPIRE)], "")]))
    nodes.append(hidden("expiredByReason", value=src["failReason"],
                        operations=[mapper([("Expired", EXPIRE), ("expired", EXPIRE), ("EXPIRED", EXPIRE)], "")]))

    # 2. failCode. "true|" = no code; any code we don't know is not an approval.
    nodes.append(hidden("failCodeEmpty", value=src["failCode"], operations=[op("CHECK_IF_EMPTY")]))
    fc_pairs = [("true|", "")]
    for code, status in FAIL_CODES.items():
        fc_pairs.append(("false|%d" % code, status))
    nodes.append(hidden("failCodeStatus", **join(s("failCodeEmpty"), "|", src["failCode"])))
    nodes[-1]["operations"].append(mapper(fc_pairs, RESUBMIT))

    # 3. a warning with decision=reject -- the documented "failed" sample has success=1 and no failCode.
    nodes.append(hidden("rejectCode", **first_non_empty(*src["rejectCodes"])))
    nodes.append(hidden("rejectEmpty", value=s("rejectCode"), operations=[op("CHECK_IF_EMPTY")]))
    nodes.append(hidden("rejectStatus", **join(s("rejectEmpty"), "|", s("rejectCode"))))
    nodes[-1]["operations"].append(mapper([("true|", ""),
                                           ("false|DOCUPASS_TOO_MANY_ATTEMPTS", RESUBMIT),
                                           ("false|EXPIRED", EXPIRE)], REJECT))

    # 3b. a bare decision=reject with no warning to say why. Only on the results API so far (AptPay's
    # 2026-10-16 sample), not in the docs. Ranked after 3, so a known warning code still decides.
    nodes.append(hidden("decisionStatus", value=src["decision"],
                        operations=[mapper([("reject", REJECT), ("REJECT", REJECT)], "")]))

    # 4. AML / sanctions match. Docs: aml is null when nothing matched.
    nodes.append(hidden("amlEmpty", value=src["aml"], operations=[op("CHECK_IF_EMPTY")]))
    nodes.append(hidden("amlStatus", value=s("amlEmpty"), operations=[mapper([(False, REJECT)], "")]))

    # 5. approval: completed, finished, success=1, and nothing above fired.
    nodes.append(hidden("approveStatus", **join(src["approveTag"], "|", s("endMissing"), "|", src["success"])))
    nodes[-1]["operations"].append(mapper([
        (src["approveTagValue"] + "|false|1", "KYC_APPROVED"),
        (src["approveTagValue"] + "|false|true", "KYC_APPROVED"),
    ], ""))

    nodes.append({"key": "status", **first_non_empty(
        s("expiredByStatus"), s("expiredByReason"), s("failCodeStatus"),
        s("rejectStatus"), s("decisionStatus"), s("amlStatus"), s("approveStatus"))})

    nodes.append(hidden("amlLabel", value=s("amlEmpty"), operations=[mapper([(False, "AML_MATCH")], "")]))
    nodes.append({"key": "decisionReasons", **first_non_empty(s("rejectCode"), src["failReason"], s("amlLabel"))})
    nodes.append({"key": "message", "value": src["failReason"]})

    review = [
        {"key": "verificationId", "value": src["id"]},
        {"key": "success", "value": src["success"]},
        {"key": "failCode", "value": src["failCode"]},
        {"key": "failReason", "value": src["failReason"]},
        {"key": "rejectWarning", "value": s("rejectCode")},
        {"key": "amlMatch", "value": s("amlLabel")},
        {"key": "documentType", "value": src["documentType"]},
        {"key": "documentCountry", "value": src["documentCountry"]},
        {"key": "faceMatch", "value": src["faceMatch"]},
        {"key": "ipCountry", "value": src["ipCountry"]},
        {"key": "ipProxy", "value": src["ipProxy"]},
        {"key": "startDate", "value": src["startDate"]},
        {"key": "endDate", "value": src["endDate"]},
    ]
    if src.get("topStatus") and src["topStatus"].startswith("{{"):
        review.insert(0, {"key": "event", "value": src["topStatus"]})
    nodes.append({"key": "providerReview", "mappings": review, "operations": [KV]})
    return nodes


def name_part(from_last, metadata_key):
    """First or last word of {{customer.fullName}}, else {{kycMetadata.<key>}}. A single-word name fills both."""
    return {"mappings": [
        {"value": "{{customer.fullName}}",
         "operations": [op("SPLIT_STRING", delimiter="\\s+"),
                        op("GET_ELEMENT_AT_INDEX", index=0, fromLast=from_last, defaultValue="")]},
        {"value": "{{kycMetadata.%s}}" % metadata_key},
        {"value": ""},
    ], "operations": [op("GET_FIRST_NON_EMPTY_STRING")]}


# ---------------------------------------------------------------- KYC-INITIATE
initiate = [{
    "requestMapping": {
        "method": "POST",
        "url": url(BASE, "/identity/vp/sendverificationlink"),
        "headers": headers("{{kycSign.body}}"),
        "body": {
            "mappings": [
                # No email / phone on purpose: either makes AptPay send its own link. The subject reaches
                # AptPay through our /kyc/redirect/{kycId}.
                # The customer context carries fullName only -- split it here, as the Sumsub config does.
                {"key": "firstName", **name_part(from_last=False, metadata_key="firstName")},
                {"key": "lastName", **name_part(from_last=True, metadata_key="lastName")},
                {"key": "redirectUri", "value": "{{kycRedirect.returnUrl}}"},
                # Always on: AptPay asks the subject's device for its location during verification.
                {"key": "requireGeoLocation", "value": "true", "operations": [op("STRING_TO_BOOLEAN")]},
            ],
            "operations": [KV],
        },
    },
    "responseMapping": {
        "body": {
            "mappings": [
                hidden("urlMissing", value="{{pspResponse0.url}}", operations=[op("CHECK_IF_EMPTY")]),
                hidden("urlPresent", value=s("urlMissing"), operations=[mapper([(True, False)], True)]),
                {"key": "code", "value": s("urlMissing"), "operations": [mapper([(False, "success")], "fail")]},
                # Without an explicit KYC_FAILED a failed create would be parked as KYC_IN_PROCESS and polled
                # until expiry for a session that never existed.
                {"key": "status", "value": s("urlMissing"),
                 "operations": [mapper([(False, "AWAITING_USER")], "KYC_FAILED")]},
                {"key": "terminal", "value": "true"},
                {"key": "providerReferenceId", "value": "{{pspResponse0.id}}"},
                {"key": "redirectUrl", "value": "{{pspResponse0.url}}"},
                # The webhook is the primary signal; the list API is account-wide, so poll it sparingly.
                {"key": "pollAfterSeconds", "value": "900"},
                {"key": "message", "skipIf": s("urlPresent"),
                 **join("AptPay sendverificationlink failed: HTTP ", "{{kycHttp0.statusCode}}", " ",
                        "{{pspResponse0.error_code}}")},
                {"key": "providerReview",
                 "mappings": [{"key": "session", "value": "{{pspResponse0.session}}"},
                              {"key": "errorCode", "value": "{{pspResponse0.error_code}}"}],
                 "operations": [KV]},
            ],
            "operations": [KV],
        }
    },
}]

# ---------------------------------------------------------------- KYC-INQUIRY


# The documented list is an array; the live sandbox (2026-10-16) returns an object keyed by id,
# {"6672": {...}}. Both shapes are normalised into one list of {key, value} entries, so a single
# FIND over "value.id" works either way.
ITEM_SOURCES = hidden("vItems", mappings=[
    # live shape: object keyed by id
    {"key": "byKey",
     "mappings": [{"key": "map", "value": "{{pspResponse0}}"},
                  {"key": "key", "value": "{{kyc.providerReferenceId}}"}],
     "operations": [KV, op("GET_MAP_VALUE")]},
    # documented shape: top-level array (arrives as pspResponse0.value)
    {"key": "inArray",
     "mappings": [{"key": "list", "value": "{{pspResponse0.value}}"},
                  {"key": "matchValue", "value": "{{kyc.providerReferenceId}}"}],
     "operations": [KV, op("FIND_OBJECT_IN_LIST_BY_FIELD_MATCH", fieldPath="id")]},
])


def pick(key, field):
    """One field of the verification whose id is ours. Stored scalars only: a Map in the store can't be
    navigated by a later {{store.x.y.z}}, so each field is pulled from the normalised list."""
    return hidden(key,
                  mappings=[{"key": "list", "value": s("vItems")},
                            {"key": "matchValue", "value": "{{kyc.providerReferenceId}}"}],
                  operations=[KV, op("FIND_OBJECT_IN_LIST_BY_FIELD_MATCH", fieldPath="value.id",
                                     extractField="value." + field)])


inq_fields = {
    "vId": "id", "vEndDate": "endDate", "vStartDate": "startDate", "vSuccess": "success",
    "vFailCode": "failCode", "vFailReason": "failReason", "vAml": "aml",
    "vWarnings": "data.warnings", "vInfo": "info", "vDecision": "decision",
    "vDocumentType": "data.documentType", "vDocumentCountry": "data.issuerOrg_iso2",
    "vFaceMatch": "face.isIdentical", "vIpCountry": "userIpData.countryCode", "vIpProxy": "userIpData.proxy",
}
inquiry_nodes = [{"key": "code", "value": "success"}]
inquiry_nodes.append(ITEM_SOURCES)
inquiry_nodes += [pick(k, f) for k, f in inq_fields.items()]
inquiry_nodes += decision({
    "id": s("vId"), "topStatus": "LIST", "endDate": s("vEndDate"), "startDate": s("vStartDate"),
    "success": s("vSuccess"), "failCode": s("vFailCode"), "failReason": s("vFailReason"),
    "rejectCodes": [],  # filled below
    "aml": s("vAml"), "decision": s("vDecision"), "approveTag": "LIST", "approveTagValue": "LIST",
    "documentType": s("vDocumentType"), "documentCountry": s("vDocumentCountry"),
    "faceMatch": s("vFaceMatch"), "ipCountry": s("vIpCountry"), "ipProxy": s("vIpProxy"),
})
# reject warnings: item-level info[] first, then data.warnings[].
reject_nodes = [hidden("rejectFromInfo", **find_reject(s("vInfo"))),
                hidden("rejectFromWarnings", **find_reject(s("vWarnings")))]
for n in inquiry_nodes:
    if n.get("key") == "rejectCode":
        n.update(first_non_empty(s("rejectFromInfo"), s("rejectFromWarnings")))
idx = next(i for i, n in enumerate(inquiry_nodes) if n.get("key") == "rejectCode")
inquiry_nodes[idx:idx] = reject_nodes
# "LIST" stands in for the webhook's top-level status, which the list API does not carry.
for n in inquiry_nodes:
    if n.get("key") == "expiredByStatus":
        n["value"] = ""

inquiry = [{
    "requestMapping": {
        "method": "GET",
        # The list is account-wide; dateFrom keeps it to this week's sessions. A record older than this
        # stops matching and falls to expiry.
        "url": url(BASE, "/identity/vp/verifications?dateFrom=",
                   {"value": "", "operations": [op("GENERATE_DATETIME", format="yyyy-MM-dd",
                                                   offsetUnit="DAYS", offsetAmount=-7)]}),
        # GET: AptPay hashes an empty string; {{kycSign.body}} is "" for a bodyless call.
        "headers": headers("{{kycSign.body}}"),
    },
    "responseMapping": {"body": {"mappings": inquiry_nodes, "operations": [KV]}},
}]

# ---------------------------------------------------------------- KYC-WEBHOOK
W = "{{webhookRequest.%s}}"
webhook_nodes = [
    {"key": "code", "value": "success"},
    {"key": "providerReferenceId", "required": True,
     **first_non_empty(W % "id", W % "data.id")},
    {"key": "receivedSignature", "value": "{{webhookRequestHeader.body-hash}}"},
    {"key": "generatedSignature",
     "mappings": [{"key": "input", "value": "{{webhookRequestHeader.x-raw-body}}"},
                  {"key": "secretKey", "value": "{{kycProvider.authKey}}", "operations": auth(1)}],
     "operations": [KV, op("COMPUTE_HMAC_SHA", algorithm="HmacSHA512", outputFormat="HEX")]},
    hidden("rejectFromInfo", **find_reject(W % "info")),
    hidden("rejectFromWarnings", **find_reject(W % "data.data.warnings")),
    hidden("whDecision", **first_non_empty(W % "decision", W % "data.decision")),
]
webhook_nodes += decision({
    "id": W % "id", "topStatus": W % "status", "endDate": W % "data.endDate", "startDate": W % "data.startDate",
    "success": W % "data.success", "failCode": W % "data.failCode", "failReason": W % "data.failReason",
    "rejectCodes": [s("rejectFromInfo"), s("rejectFromWarnings")], "decision": s("whDecision"),
    "aml": W % "data.aml.0", "approveTag": W % "status", "approveTagValue": "PAYEE_VERIFICATION_COMPLETED",
    "documentType": W % "data.data.documentType", "documentCountry": W % "data.data.countryIso2",
    "faceMatch": W % "data.face.isIdentical", "ipCountry": W % "data.userIpData.countryCode",
    "ipProxy": W % "data.userIpData.proxy",
})
webhook = [{
    "requestMapping": {
        "method": "POST",
        "url": {"mappings": [{"value": "about:blank"}]},
        "body": {"mappings": webhook_nodes, "operations": [KV]},
    }
}]

# ---------------------------------------------------------------- WEBHOOK_ROUTING (bank-wide!)
routing = [{
    "requestMapping": {
        "method": "POST",
        "url": {"mappings": [{"value": "about:blank"}]},
        "body": {
            "mappings": [
                # Only Apt-Verify results go to KYC. Disbursements, ACH, merchant and AVS events keep
                # going to payments exactly as before this row existed.
                {"key": "product", "value": W % "entity",
                 "operations": [mapper([("identityVerificationsVp", "KYC")], "PAYMENT")]},
                {"key": "kycProvider", "value": "aptpay-kyc"},
            ],
            "operations": [KV],
        },
    }
}]

out = sys.argv[1]
os.makedirs(out, exist_ok=True)
for name, cfg in [("KYC-INITIATE.json", initiate), ("KYC-INQUIRY.json", inquiry),
                  ("KYC-WEBHOOK.json", webhook), ("WEBHOOK_ROUTING.json", routing)]:
    with open(os.path.join(out, name), "w") as f:
        json.dump(cfg, f, indent=1)
        f.write("\n")
    print("wrote", name)
