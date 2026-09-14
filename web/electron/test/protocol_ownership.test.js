const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

test("installer and manifest only acquire Familiar Studio's protocol", () => {
  const root = path.join(__dirname, "..");
  const manifest = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  assert.deepEqual(
    manifest.build.protocols.flatMap((entry) => entry.schemes),
    ["familiarstudio"],
  );
  const installer = fs.readFileSync(path.join(root, "build/installer.nsh"), "utf8");
  assert.doesNotMatch(installer, /insertmacro RegisterFamiliarProtocol "omnigent"/);
});

test("runtime registration excludes upstream even when legacy links are parsed", () => {
  const { DESKTOP_PROTOCOL_REGISTRATION_SCHEMES, isDesktopDeepLink } = require("../src/deepLink");
  assert.deepEqual(DESKTOP_PROTOCOL_REGISTRATION_SCHEMES, ["familiarstudio"]);
  assert.equal(isDesktopDeepLink("omnigent://session/abc"), true);
  const main = fs.readFileSync(path.join(__dirname, "../src/main.js"), "utf8");
  assert.match(main, /for \(const scheme of DESKTOP_PROTOCOL_REGISTRATION_SCHEMES\)/);
});
