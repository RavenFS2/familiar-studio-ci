const { it } = require("node:test");
const assert = require("node:assert/strict");
const { signingInvocation } = require("../build/signWindows");

it("release signing refuses missing store identity", () => {
  assert.throws(() => signingInvocation("C:\\build\\app.exe", {}), /certificate/i);
});
it("engineering build is explicit and cannot pretend to be signed", () => {
  assert.equal(signingInvocation("C:\\build\\app.exe", { FAMILIAR_UNSIGNED_ENGINEERING: "1" }), null);
});
it("signs through a protected Windows store and verifies before returning", () => {
  const args = signingInvocation("C:\\build\\app.exe", {
    FAMILIAR_SIGN_CERT_SHA1: "a".repeat(40), FAMILIAR_SIGN_PUBLISHER: "CN=Example Publisher",
  });
  assert.ok(args.includes("-Sign"));
  assert.ok(args.includes("C:\\build\\app.exe"));
  assert.ok(args.every((value) => !value.includes("password")));
});
