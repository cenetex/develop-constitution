const { createHash } = require("node:crypto");
const { isAbsolute } = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const modulePath = process.env.CC_PLAYWRIGHT_MODULE;
if (!modulePath || !isAbsolute(modulePath)) throw Error("Trusted Playwright required");
const { chromium } = require(modulePath);
const [host, url, marker] = process.argv.slice(2);
const hash = data => createHash("sha256").update(data).digest("hex");
const result = { passed: false, stage: "navigation" };

async function journey(page, responses, document) {
  result.stage = "client integrity";
  if (hash(document) !== marker) throw Error();
  const build = document.toString().match(/const buildId='([a-f0-9]{64})'/)[1];
  await page.waitForFunction(() => window.Module?._journey_snapshot &&
    JSON.parse(Module.UTF8ToString(Module._journey_snapshot())).ready, null, { timeout: 60000 });
  const digests = [];
  for (const ext of ["js", "wasm"]) {
    const request = responses.get(url + "crownless-journey." + ext + "?v=" + build);
    digests.push(hash(await request.body()));
  }
  if (hash(digests.join("")) !== build) throw Error();
  result.sha = marker;
  result.stage = "render and save";
  const canvas = page.locator("#canvas");
  await canvas.waitFor();
  await page.waitForFunction(() => {
    const s = JSON.parse(Module.UTF8ToString(Module._journey_snapshot()));
    return s.food_balanced && s.people_balanced && s.vertices > 0 && s.rabbits && s.wolves;
  });
  if (await page.locator("#save").isVisible()) await page.locator("#save").click();
  else await canvas.press("Control+s");
  await page.waitForFunction(() => localStorage.getItem("crownless-first-road-v1")?.length > 50);
}

async function moth(page, responses) {
  result.stage = "open game";
  if (host === "blazium") await page.locator("button#play").click();
  const end = Date.now() + 20000;
  let frame;
  while (!frame && Date.now() < end) {
    if (host === "blazium" && await page.getByText("An unexpected error occurred.", { exact: true }).isVisible()) {
      result.stage = "storefront error in read-only mode";
      throw Error();
    }
    for (const f of page.context().pages().flatMap(p => p.frames())) {
      if (await f.locator("canvas#c").isVisible().catch(() => false)) frame = f;
    }
    if (!frame) await delay(150);
  }
  if (!frame) throw Error();
  result.stage = "client integrity";
  const source = await responses.get(frame.url()).body();
  const digest = hash(source);
  if (host !== "blazium" && digest !== marker) throw Error();
  if (!source.includes('name="moth:api"')) throw Error();
  result.sha = digest;
  result.stage = "solo leap";
  const canvas = frame.locator("canvas#c");
  await frame.waitForFunction(() => w.p?.state === "ready" && w.p.taps.length === 0);
  await canvas.press("ArrowRight");
  await canvas.press("Space");
  await frame.waitForFunction(() => w.p.state === "play" && w.p.taps.length === 1 &&
    w.stepN > w.p.taps[0] + 2 && !w.p.node);
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ["--use-angle=swiftshader",
    "--enable-webgl", "--ignore-gpu-blocklist", "--mute-audio"] });
  try {
    const page = await browser.newPage({ viewport: { width: 960, height: 600 },
      deviceScaleFactor: 0.5, serviceWorkers: "block" });
    const responses = new Map();
    page.setDefaultTimeout(15000);
    const context = page.context();
    context.on("response", r => {
      if (r.ok() && (r.request().resourceType() === "document" ||
          r.url().includes("crownless-journey."))) responses.set(r.url(), r);
    });
    await context.routeWebSocket("**/*", socket => socket.close());
    await context.route("**/*", route => {
      const r = route.request();
      return ["GET", "HEAD"].includes(r.method()) && r.resourceType() !== "media" &&
        !r.url().includes("/songs/") ? route.continue() : route.abort();
    });
    const response = await page.goto(url, { waitUntil: "domcontentloaded", timeout: 25000 });
    if (host === "journey") await journey(page, responses, await response.body());
    else await moth(page, responses);
    result.passed = true;
  } catch {
    result.passed = false;
  } finally {
    await browser.close();
  }
  console.log(JSON.stringify(result));
})();
