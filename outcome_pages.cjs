const {chromium} = require(process.env.CC_PLAYWRIGHT_MODULE);
const {readFileSync} = require("node:fs");
const {createHash} = require("node:crypto");

async function check(page, repo, surface) {
    if (surface === "downloads") {
        const link = page.getByRole("link", {name: "Download for Windows"});
        return await link.isVisible() &&
            (await link.getAttribute("href")).toLowerCase() === "https://github.com/" + repo.toLowerCase() + "/releases/latest";
    }
    if (surface === "benchmarks") {
        const generated = (await page.locator("body").innerText()).match(/Generated (\S+)/);
        const age = Date.now() - Date.parse(generated?.[1]);
        return age >= 0 && age < 3 * 86400000 &&
            await page.locator(".bars > *").first().isVisible() &&
            await page.locator("tbody .repo-bar").first().isVisible();
    }
    if (surface === "sampler") {
        const output = page.locator("#sigilCanvas");
        await page.locator('#statusPill:text-is("Ready")').waitFor();
        const before = await output.screenshot();
        await page.locator("#sampleButton").click();
        await page.waitForFunction(() => document.querySelector("#statusPill").textContent === "Ready"
            && document.querySelector("#oracleText").textContent.trim().length > 0);
        return !before.equals(await output.screenshot());
    }
    const editor = surface === "editor";
    await page.locator("canvas").first().waitFor();
    await page.waitForFunction(() => performance.getEntriesByType("resource").some(x => x.name.includes(".wasm")));
    await page.waitForTimeout(editor ? 2200 : 6500);
    const clip = editor ? {x:350,y:330,width:220,height:100} : {x:790,y:716,width:95,height:33};
    const frame = () => page.screenshot({clip});
    const before = await frame();
    if (editor) {
        await page.mouse.move(370, 355);
        await page.mouse.down();
        await page.mouse.move(545, 405, {steps:15});
        await page.mouse.up();
        await page.mouse.move(0, 0);
    } else {
        if (!before.equals(await frame())) return false;
        await page.mouse.click(842, 731);
        await page.mouse.move(0, 0);
    }
    await page.waitForTimeout(600);
    if (before.equals(await frame())) return false;
    if (!editor) return true;
    await page.mouse.click(485, 25);
    await page.waitForTimeout(400);
    return before.equals(await frame());
}

async function probe(browser, repo, {url, surface, tag}) {
    const page = await browser.newPage({viewport:{width:1100,height:760}, serviceWorkers:"block"});
    const origin = new URL(url).origin;
    const assets = [];
    let errors = false, loaded = false;
    try {
        page.setDefaultTimeout(18000);
        page.on("pageerror", () => { errors = true; });
        await page.routeWebSocket("**/*", socket => socket.close());
        await page.route("**/*", async route => {
            const request = route.request();
            const uri = new URL(request.url());
            if (request.method() !== "GET" || uri.origin !== origin) return route.abort().catch(() => {});
            if (!/\.(wasm|pck|m?js)$/.test(uri.pathname)) return route.continue().catch(() => {});
            try {
                const asset = await route.fetch({maxRedirects:0, timeout:25000});
                if (!asset.ok()) return route.abort().catch(() => {});
                const bytes = await asset.body();
                assets.push(createHash("sha256").update(bytes).digest("hex"));
                await route.fulfill({response:asset, body:bytes});
            } catch {
                errors = true;
                await route.abort().catch(() => {});
            }
        });
        const response = await page.goto(url, {waitUntil:"domcontentloaded"});
        if (!response.ok() || page.url() !== url) return null;
        loaded = true;
        const passed = await check(page, repo, surface);
        if (errors || !passed) return "fail";
        const hashes = assets.sort();
        if (!hashes.length && !["downloads","benchmarks"].includes(surface)) return null;
        return createHash("sha256").update(tag || hashes.join("") || await response.body()).digest("hex");
    } catch {
        return loaded ? "fail" : null;
    } finally {
        await page.close().catch(() => {});
    }
}

(async () => {
    const browser = await chromium.launch({args:["--enable-unsafe-swiftshader"]});
    const result = {};
    try {
        for (const [key, target] of Object.entries(JSON.parse(readFileSync(0, "utf8"))))
            result[key] = await probe(browser, key, target);
    } finally {
        await browser.close();
    }
    console.log(JSON.stringify(result));
})();
