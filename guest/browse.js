// One fresh Chromium profile per invocation. The VM gateway owns network grants.
const { chromium } = require("playwright");
const options = process.argv[1] ? {
  url: process.argv[2], actions: JSON.parse(process.argv[3] || "[]"),
  png: process.argv[4] === "--png",
} : JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const target = new URL(options.url);
const local = target.protocol === "http:";
if (target.username || target.password || !Array.isArray(options.actions) ||
    options.actions.length > 32 || (local
      ? !["localhost", "127.0.0.1"].includes(target.hostname) ||
        Number(target.port) < 1024 || ["8765", "8766"].includes(target.port)
      : target.protocol !== "https:" || target.port)) {
  throw Error("Expected an allowed HTTPS site or a guest web server");
}
const permitted = raw => {
  const url = new URL(raw);
  return url.origin === target.origin && url.protocol === target.protocol &&
         !url.username && !url.password;
};

async function browse() {
  const browser = await chromium.launch({
    chromiumSandbox: true,
    args: ["--proxy-server=http://127.0.0.1:8766",
           "--proxy-bypass-list=<-loopback>" + (local ? ";" + target.host : "")],
  });
  try {
    const context = await browser.newContext({
      acceptDownloads: false,
      serviceWorkers: "block",
      permissions: [],
    });
    context.setDefaultTimeout(10000);
    await context.route("**/*", route =>
      permitted(route.request().url()) ? route.continue() : route.abort());
    await context.routeWebSocket("**/*", socket => socket.close());
    const page = await context.newPage();
    context.on("page", popup => { if (popup !== page) popup.close().catch(() => {}); });
    const response = await page.goto(target.href, {waitUntil: "domcontentloaded", timeout: 30000});
    if (!response || !response.ok()) throw Error("Page load failed: " + response?.status());
    for (const [action, selector, value] of options.actions) {
      if (!permitted(page.url())) throw Error("Navigation outside target");
      const element = page.locator(selector);
      if (action === "click") await element.click();
      else if (action === "fill") await element.fill(value);
      else if (action === "press") await element.press(value);
      else if (action === "wait") await element.waitFor({state:"visible"});
      else throw Error("Unknown action");
    }
    if (!permitted(page.url())) throw Error("Navigation outside target");
    if (options.png) {
      process.stdout.write(await page.screenshot({fullPage: true}));
    } else {
      const snapshot = await page.locator("body").ariaSnapshot();
      if (!permitted(page.url())) throw Error("Navigation outside target");
      console.log(JSON.stringify({url: page.url(), title: await page.title(),
                                  snapshot: snapshot.slice(0, 65536)}));
    }
  } finally {
    await browser.close();
  }
}
browse().catch(error => { console.error(error.message); process.exitCode = 1; });
