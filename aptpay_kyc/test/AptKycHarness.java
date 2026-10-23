import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

import org.json.JSONArray;
import org.json.JSONObject;
import org.pgs.service.payment.commongateway.JsonTransformer;
import org.pgs.service.payment.commongateway.JsonTransformerUtility;
import org.pgs.service.payment.commongateway.context.ContextKey;
import org.pgs.service.payment.commongateway.model.ConfigJson;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;

/** Runs the AptPay KYC configs offline, mirroring KycFlowImpl's context order. args: configDir sampleDir */
public class AptKycHarness {

    static final String SECRET = "test-secret-%!";
    static final String AUTH = "test-api-key##" + SECRET + "##tok_test";
    static Path cfgDir, sampleDir;
    static int failures = 0;

    public static void main(String[] args) throws Exception {
        cfgDir = Path.of(args[0]);
        sampleDir = Path.of(args[1]);

        System.out.println("=== KYC-INITIATE ===");
        // The KYC service passes fullName only; the config must split it.
        JSONObject john = new JSONObject().put("fullName", "John Smith");
        initiate("create_ok.json", 200, "AWAITING_USER", john, new JSONObject(), "John", "Smith");
        initiate("create_429.json", 429, "KYC_FAILED", john, new JSONObject(), "John", "Smith");
        initiate("create_ok.json", 200, "AWAITING_USER", new JSONObject().put("fullName", "Mary Ann Lee"),
                new JSONObject(), "Mary", "Lee");
        initiate("create_ok.json", 200, "AWAITING_USER", new JSONObject(),
                new JSONObject().put("firstName", "Meta").put("lastName", "Data"), "Meta", "Data");
        initiate("create_ok.json", 200, "AWAITING_USER", new JSONObject(), new JSONObject(), null, null);

        System.out.println("=== KYC-INQUIRY (list_doc.json) ===");
        inquiry("list_doc.json", "8", "KYC_REJECTED");     // doc sample: passed but AML match
        inquiry("list_doc.json", "9", "KYC_APPROVED");
        inquiry("list_doc.json", "10", null);              // endDate null -> still waiting
        inquiry("list_doc.json", "11", "RESUBMISSION_REQUIRED");
        inquiry("list_doc.json", "12", "RESUBMISSION_REQUIRED");
        inquiry("list_doc.json", "13", "KYC_EXPIRED");
        inquiry("list_doc.json", "14", "RESUBMISSION_REQUIRED"); // unknown failCode is never an approval
        inquiry("list_doc.json", "404", null);             // not in the list

        System.out.println("=== KYC-INQUIRY (AptPay's 2026-10-16 email samples) ===");
        inquiry("list_aptpay_reply.json", "2724", "RESUBMISSION_REQUIRED"); // warning + decision=reject
        inquiry("list_aptpay_reply.json", "2725", "KYC_REJECTED");          // bare decision=reject
        inquiry("list_aptpay_reply.json", "2726", "KYC_APPROVED");          // decision=accept

        System.out.println("=== KYC-INQUIRY (live sandbox shape: object keyed by id) ===");
        inquiry("list_live_object.json", "6672", null);                     // live session, not started
        inquiry("list_live_object.json", "6673", "KYC_APPROVED");
        inquiry("list_live_object.json", "6674", "RESUBMISSION_REQUIRED");
        inquiry("list_live_object.json", "999", null);                      // not ours / not present

        System.out.println("=== KYC-WEBHOOK ===");
        webhook("wh_passed.json", "KYC_APPROVED");
        webhook("wh_failed.json", "RESUBMISSION_REQUIRED");
        webhook("wh_expired.json", "KYC_EXPIRED");
        webhook("wh_failcode3.json", "RESUBMISSION_REQUIRED");
        webhook("wh_failcode2.json", "KYC_REJECTED");
        webhook("wh_aml.json", "KYC_REJECTED");
        webhook("wh_pending.json", null);
        webhook("wh_aptpay_reply_failed.json", "RESUBMISSION_REQUIRED");

        System.out.println("=== WEBHOOK_ROUTING ===");
        routing("wh_passed.json", "KYC");
        routing("wh_disbursement.json", "PAYMENT");

        System.out.println(failures == 0 ? "ALL PASSED" : failures + " FAILURE(S)");
        System.exit(failures == 0 ? 0 : 1);
    }

    static ConfigJson step(String file, int i) throws Exception {
        List<ConfigJson> steps = new ObjectMapper().readValue(Files.readString(cfgDir.resolve(file)),
                new TypeReference<List<ConfigJson>>() {
                });
        return steps.get(i);
    }

    static String sample(String f) throws Exception {
        return Files.readString(sampleDir.resolve(f)).trim();
    }

    static String hmac(String body) throws Exception {
        Mac mac = Mac.getInstance("HmacSHA512");
        mac.init(new SecretKeySpec(SECRET.getBytes(StandardCharsets.UTF_8), "HmacSHA512"));
        StringBuilder sb = new StringBuilder();
        for (byte b : mac.doFinal(body.getBytes(StandardCharsets.UTF_8))) sb.append(String.format("%02x", b));
        return sb.toString();
    }

    static JsonTransformer base(String file) throws Exception {
        JsonTransformer t = new JsonTransformer();
        t.setConfig(step(file, 0));
        t.setContextPayload("kycProvider", new JSONObject().put("name", "aptpay").put("baseUrl", "")
                .put("authKey", AUTH).put("isTest", "true"));
        return t;
    }

    static void check(String label, Object actual, Object expected) {
        boolean ok = expected == null ? actual == null : expected.equals(actual);
        if (!ok) failures++;
        System.out.printf("  [%s] %s: got=%s expected=%s%n", ok ? "ok" : "FAIL", label, actual, expected);
    }

    static void initiate(String resp, int http, String expectedStatus, JSONObject customer, JSONObject metadata,
                         String wantFirst, String wantLast) throws Exception {
        System.out.println("- " + resp + " customer=" + customer + " metadata=" + metadata);
        JsonTransformer t = base("KYC-INITIATE.json");
        t.setContextPayload("customer", customer);
        t.setContextPayload("kycMetadata", metadata);
        t.setContextPayload("kyc", new JSONObject().put("kycId", "k1").put("providerReferenceId", ""));
        t.setContextPayload("kycRedirect", new JSONObject().put("returnUrl", "https://test4.paymentsclub.net/kyc/return/k1"));
        JSONObject body = t.transformRequestBody();
        String wire = body == null ? "" : body.toString();
        String url = t.transformRequestUrl();
        t.setContextPayload("kycSign", new JSONObject().put("body", wire).put("method", "POST").put("url", url));
        JSONObject headers = t.transformRequestHeaders();
        System.out.println("  url=" + url + " body=" + wire);
        check("url", url, "https://sec.sandbox.aptpay.com/identity/vp/sendverificationlink");
        check("AptPayApiKey", headers.optString("AptPayApiKey"), "test-api-key");
        check("body-hash", headers.optString("body-hash"), hmac(wire));
        check("no email/phone", body.has("email") || body.has("phone"), false);
        check("firstName", body.optString("firstName", null), wantFirst);
        check("lastName", body.optString("lastName", null), wantLast);
        check("requireGeoLocation is boolean true", body.opt("requireGeoLocation"), Boolean.TRUE);

        t.setContextPayload(ContextKey.PSP_RESPONSE, JsonTransformerUtility.processResponseBody(sample(resp)), 0);
        t.setContextPayload("kycHttp", new JSONObject().put("statusCode", String.valueOf(http)), 0);
        JSONObject out = t.transformResponseBody();
        System.out.println("  mapped=" + out);
        check("status", out.optString("status", null), expectedStatus);
    }

    static void inquiry(String list, String ref, String expectedStatus) throws Exception {
        System.out.println("- " + list + " providerReferenceId=" + ref);
        JsonTransformer t = base("KYC-INQUIRY.json");
        t.setContextPayload("kyc", new JSONObject().put("kycId", "k1").put("providerReferenceId", ref));
        String url = t.transformRequestUrl();
        t.setContextPayload("kycSign", new JSONObject().put("body", "").put("method", "GET").put("url", url));
        JSONObject headers = t.transformRequestHeaders();
        if ("8".equals(ref) && "list_doc.json".equals(list)) {
            System.out.println("  url=" + url);
            check("GET body-hash = hmac(\"\")", headers.optString("body-hash"), hmac(""));
        }
        t.setContextPayload(ContextKey.PSP_RESPONSE, JsonTransformerUtility.processResponseBody(sample(list)), 0);
        t.setContextPayload("kycHttp", new JSONObject().put("statusCode", "200"), 0);
        JSONObject out = t.transformResponseBody();
        System.out.println("  mapped=" + out);
        check("status", out.optString("status", null), expectedStatus);
    }

    static void webhook(String file, String expectedStatus) throws Exception {
        System.out.println("- " + file);
        String raw = sample(file);
        JsonTransformer t = base("KYC-WEBHOOK.json");
        t.setContextPayload("kyc", new JSONObject());
        JSONObject hdr = new JSONObject().put("body-hash", hmac(raw)).put("x-raw-body", raw);
        JSONObject out = t.transformWebhook(JsonTransformerUtility.processResponseBody(raw), hdr,
                new JSONObject().put("requestUri", "/webhook/aptpay"));
        System.out.println("  mapped=" + out);
        check("signature", out.optString("generatedSignature"), out.optString("receivedSignature"));
        check("providerReferenceId", out.optString("providerReferenceId"),
                String.valueOf(new JSONObject(raw).get("id")));
        check("status", out.optString("status", null), expectedStatus);
    }

    static void routing(String file, String expected) throws Exception {
        String raw = sample(file);
        JsonTransformer t = new JsonTransformer();
        t.setConfig(step("WEBHOOK_ROUTING.json", 0));
        JSONObject out = t.transformWebhook(JsonTransformerUtility.processResponseBody(raw), new JSONObject(),
                new JSONObject().put("requestUri", "/webhook/aptpay"));
        System.out.println("- " + file + " mapped=" + out);
        check("product", out.optString("product"), expected);
    }
}
