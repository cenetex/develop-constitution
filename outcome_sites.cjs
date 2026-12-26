const path = require("node:path");
const {chromium} = require(process.env.CC_PLAYWRIGHT_MODULE ||
    path.resolve(process.argv[2], "../output/delivery-metrics/runtime/node_modules/playwright"));

async function probe(browser, url) {
    const context = await browser.newContext({serviceWorkers: "block"});
    const assets = new Set();
    const errors = [];
    try {
        const page = await context.newPage();
        page.setDefaultTimeout(15000);
        page.on("pageerror", () => errors.push("page"));
        await context.route("**/*", route => {
            const req = route.request();
            const same = new URL(req.url()).origin === new URL(url).origin;
            return same && req.method() === "GET" ? route.continue() : route.abort();
        });
        page.on("response", response => {
            const name = new URL(response.url()).pathname;
            if (response.ok() && /^\/assets\/index-[\w-]+\.(js|css)$/.test(name)) assets.add(name);
        });
        const response = await page.goto(url, {waitUntil: "domcontentloaded"});
        if (!response.ok()) throw Error();
        await page.locator("#email").focus();
        await page.locator("#password[type=password]").waitFor();
        await page.locator("button.toggle-password").click();
        await page.locator("#password[type=text]").waitFor();
        await page.locator(".forgot-password button").click();
        await page.locator(".forgot-password-form button").waitFor();
        return {assets: [...assets], ok: !errors.length && page.url() === url};
    } catch {
        return {assets: [...assets], ok: false};
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({headless: true});
    try {
        for (const url of process.argv.slice(3)) console.log(JSON.stringify(await probe(browser, url)));
    } finally {
        await browser.close();
    }
})().catch(() => {process.exitCode = 1;});
