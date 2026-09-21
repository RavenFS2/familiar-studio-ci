// Run against web/qa/results-preview.html served by the isolated Vite checkout.
const { chromium } = require(process.env.FS_PLAYWRIGHT_MODULE || "playwright");
const fs = require("node:fs");
const path = require("node:path");

(async () => {
  const output = process.argv[2];
  if (!output) throw new Error("Pass an output directory for screenshots");
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1365, height: 900 } });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.hostname !== "127.0.0.1" || url.port !== "18793") return route.abort();
      return route.continue();
    });
    await page.goto("http://127.0.0.1:18793/qa/results-preview.html");
    await page.getByRole("button", { name: /Экспорт отчёта/ }).click();
    await page.getByText("Подтверждено платформой", { exact: true }).waitFor();
    await page.getByRole("link", { name: "Открыть разговор" }).waitFor();
    await page.screenshot({ path: path.join(output, "results-desktop.png"), fullPage: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({ path: path.join(output, "results-mobile.png"), fullPage: true });
    const fits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);
    if (!fits || errors.length) throw new Error(JSON.stringify({ fits, errors }));
    console.log(JSON.stringify({ desktop: "PASS", mobile: "PASS", consoleErrors: errors }));
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
