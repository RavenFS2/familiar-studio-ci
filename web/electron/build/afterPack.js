// electron-builder afterPack hook.
//
// macOS: copies a precompiled Assets.car when present (built from
// ../../platform-assets/AppIcon.icon via `actool`, see icons/README.md)
// so macOS 26+ renders the native liquid-glass app icon. Older macOS
// falls back to icons/icon.icns. The hook runs before code signing, so
// the added file gets sealed into the signature.
//
// Assets.car is optional: it must be regenerated with Xcode 26+ after
// AppIcon.icon changes. Until then the dock uses the rebranded icon.icns.
const fs = require("fs");
const path = require("path");

module.exports = async function afterPack(context) {
  if (context.electronPlatformName === "win32") {
    await require("./signWindows")({ path: path.join(context.appOutDir,
      "resources", "backend", "FamiliarStudioBackend", "FamiliarStudioBackend.exe") });
    return;
  }
  if (context.electronPlatformName !== "darwin") return;
  const assetsCar = path.join(__dirname, "..", "icons", "Assets.car");
  if (!fs.existsSync(assetsCar)) return;
  const appName = context.packager.appInfo.productFilename;
  const resourcesDir = path.join(context.appOutDir, `${appName}.app`, "Contents", "Resources");
  fs.copyFileSync(assetsCar, path.join(resourcesDir, "Assets.car"));
};
