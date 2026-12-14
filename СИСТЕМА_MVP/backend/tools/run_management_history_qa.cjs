"use strict";
// Run only against the synthetic SQLite fixture, with a local manager session.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const port = Number(process.env.MVP_SERVER_PORT || 8024);
const baseURL = "http://management.localhost:" + port;
const session = process.env.MANAGEMENT_QA_SESSION;
assert.ok(session, "Set MANAGEMENT_QA_SESSION to the synthetic manager session.");
const historyTab = "[data-management-tab=shift_history]";
const loading = "[data-management-tab-status][data-phase=loading]";
const error = "[data-management-tab-status][data-phase=error]";

async function check(browser, width, height, theme) {
    const context = await browser.newContext({baseURL, viewport: {width, height}, locale: "ru-RU",
        hasTouch: width < 600, reducedMotion: width < 600 ? "reduce" : "no-preference"});
    await context.addCookies([{name: "sessionid", value: session, url: baseURL}]);
    await context.addInitScript(theme => {
        localStorage.setItem("dispatcher-theme", theme);
        localStorage.setItem("push-setup-postponed-until", Date.now() + 86400000);
    }, theme);
    await context.route("**/*", route => new URL(route.request().url()).origin === baseURL ?
        route.continue() : route.abort());
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    const ready = () => page.waitForFunction(() => document.body.dataset.appContractLocked === "false"
        && !document.querySelector("main[aria-busy=true]"));
    await page.goto("/reports/management/");
    await ready();
    await page.evaluate(() => {
        const original = window.fetch;
        window.historyRequests = 0;
        window.historyDelay = 2300;
        window.fetch = async (...args) => {
            if (!String(args[0]).includes("/shift-history/")) return original(...args);
            window.historyRequests++;
            if (window.failOnce) {
                window.failOnce = false;
                throw new Error("Synthetic connection loss");
            }
            const result = await original(...args);
            // Late completion even after cancellation must not replace the current page.
            await new Promise(resolve => setTimeout(resolve, window.historyDelay));
            return result;
        };
    });
    await page.click(historyTab);
    await page.click(historyTab);
    await page.waitForSelector(loading);
    await page.waitForFunction(sel => /\d+ с/.test(document.querySelector(sel)?.textContent), loading);
    assert.match(await page.innerText(loading), /История смен/);
    const box = await page.locator(loading).boundingBox();
    assert.ok(Math.abs(box.x + box.width / 2 - width / 2) < 15);
    assert.ok(Math.abs(box.y + box.height / 2 - height / 2) < 15);
    assert.equal(await page.evaluate(() => window.historyRequests), 1);
    await page.click(loading + " button");
    await ready();
    await page.click(historyTab);
    await page.waitForSelector(loading);
    await page.keyboard.press("Escape");
    await page.waitForSelector(loading, {state: "detached"});
    await page.evaluate(() => { window.failOnce = true; window.historyDelay = 550; });
    await page.click(historyTab);
    await page.waitForSelector(error);
    await page.click(error + " a");
    await page.waitForSelector(".shift-history-machine");
    await ready();
    const shift = page.locator(".shift-history-filters select");
    const initial = await shift.inputValue();
    const alternative = initial === "day" ? "night" : "day";
    await shift.selectOption(alternative);
    await page.click(".shift-history-filters button");
    await page.click(loading + " button");
    assert.equal(await shift.inputValue(), initial);
    await shift.selectOption(alternative);
    await page.click(".shift-history-filters button");
    await page.waitForURL(url => url.searchParams.get("shift_type") === alternative);
    await ready();
    assert.ok(await page.evaluate(() => window.historyRequests >= 5));
    await page.click("[data-management-tab=summary]");
    await page.waitForSelector(".overview-period");
    await ready();
    await page.click(historyTab);
    await page.waitForSelector(loading);
    await page.click("[data-management-tab=volume]");
    await page.waitForURL(/reports\/volume/);
    await ready();
    await page.waitForTimeout(800);
    assert.match(page.url(), /reports\/volume/);
    assert.equal(await page.locator("[data-management-tab-status]").innerText(), "");
    assert.deepEqual(errors, []);
    await context.close();
    console.log("OK", width, height, theme);
}

(async () => {
    const browser = await chromium.launch({channel: "chrome", headless: true});
    try {
        await check(browser, 1366, 768, "night");
        await check(browser, 360, 800, "day");
    } finally { await browser.close(); }
})();
