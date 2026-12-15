"use strict";
// Local disposable fixture: two excavators and two rocks with known volumes in the selected period.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

const session = process.env.MANAGEMENT_QA_SESSION;
assert.ok(session, "Set MANAGEMENT_QA_SESSION from the disposable manager fixture");
const baseURL = "http://management.localhost:" + Number(process.env.MVP_SERVER_PORT || 8024);
const from = process.env.LOADING_FROM || "2026-12-01";
const to = process.env.LOADING_TO || "2026-12-14";
const root = "/reports/management/";
const tab = root + "loading/";
const amount = text => Number(text.replace(/[\sм³]/g, "").replace(",", "."));

async function checkViewport(page) {
    await page.evaluate(async () => {
        await document.fonts.ready;
        await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)));
    });
    const overflow = await page.evaluate(() => {
        const panels = ["html", "main", ".loading-board", ".loads-fleet", ".loads-report",
            ".loads-totals", ".loads-composition", ".loads-timeline", "[data-chart]"];
        return panels.filter(selector => {
            const panel = document.querySelector(selector);
            return panel.scrollHeight > panel.clientHeight + 1 || panel.scrollWidth > panel.clientWidth + 1;
        });
    });
    assert.deepEqual(overflow, [], "Only the excavator list should scroll");
    const list = page.locator("[data-fleet]");
    const timeline = page.locator(".loads-timeline");
    if (await list.isVisible() && await timeline.isVisible()) {
        const before = await timeline.boundingBox();
        await list.evaluate(node => { node.scrollTop = node.scrollHeight; });
        assert.deepEqual(await timeline.boundingBox(), before);
        await list.evaluate(node => { node.scrollTop = 0; });
    }
}

async function check(browser, touch) {
    const context = await browser.newContext({baseURL, locale: "ru-RU", hasTouch: touch,
        viewport: touch ? {width: 360, height: 800} : {width: 1366, height: 768}});
    await context.addCookies([{name: "sessionid", value: session, url: baseURL}]);
    await context.addInitScript(day => {
        localStorage.setItem("dispatcher-theme", day ? "day" : "night");
        localStorage.setItem("push-setup-postponed-until", Date.now() + 86400000);
    }, touch);
    await context.route("**/*", route => new URL(route.request().url()).origin === baseURL ?
        route.continue() : route.abort());
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    const errors = [];
    let documents = 0;
    let requests = 0;
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", r => {
        if (r.isNavigationRequest() && r.frame() === page.mainFrame()) documents++;
        if (new URL(r.url()).pathname === tab) requests++;
    });
    const ready = () => page.waitForFunction(() => document.body.dataset.appContractLocked === "false"
        && !document.querySelector("main[aria-busy=true]"));
    const action = locator => touch ? locator.tap() : locator.click();
    const text = sel => page.locator(sel).innerText();
    await page.goto(root);
    await ready();
    await action(page.locator('[data-management-tab="loading"]'));
    await page.waitForSelector(".loads-workspace");
    await ready();
    await page.fill("[name=date_from]", from);
    await page.fill("[name=date_to]", to);
    await Promise.all([page.waitForResponse(r => r.url().includes(tab) && r.ok()), action(page.locator(".loads-apply"))]);
    await ready();
    assert.equal(await page.inputValue("[name=date_to]"), to);
    const original = page.viewportSize();
    await page.setViewportSize(touch ? {width: 844, height: 390} : {width: 1280, height: 720});
    await checkViewport(page);
    if (touch) {
        await action(page.locator('[data-view="timeline"]'));
        assert.ok(await page.locator(".loads-timeline").isVisible());
        await checkViewport(page);
    }
    await page.setViewportSize(original);
    await checkViewport(page);
    const {rows, machines, rocks} = JSON.parse(await page.locator("#loads-data").textContent());
    const machineIds = [...new Set(rows.map(r => r.machine_id))];
    const machine = machineIds.find(id => new Set(rows.filter(r => r.machine_id === id).map(r => r.rock_id)).size > 1);
    const second = machineIds.find(id => id !== machine);
    assert.ok(machine && second, "Provide two machines and several rocks");
    const choose = id => touch ? page.selectOption("[data-machine-select]", String(id)) :
        page.locator('[data-machine="' + id + '"]').click();
    const total = async () => Math.round(amount(await text("[data-total]")) * 100);
    const sum = items => items.reduce((v, r) => v + r.volume_hundredths, 0);
    const selected = rows.filter(r => r.machine_id === machine);
    const previous = requests;
    assert.equal(await total(), sum(rows));
    await choose(machine);
    assert.ok((await text("#loads-object")).includes(machines[machine]));
    assert.equal(await total(), sum(selected));
    assert.equal(await page.locator("button[data-rock]").count(), new Set(selected.map(r => r.rock_id)).size);
    const choice = page.locator("button[data-rock]").first();
    const rock = Number(await choice.getAttribute("data-rock"));
    if (touch) await choice.tap();
    else await choice.press("Enter");
    assert.equal(await text("[data-caption]"), rocks[rock]);
    assert.equal(await total(), sum(selected.filter(r => r.rock_id === rock)));
    const link = new URL(await page.locator("a[data-management-tab-export]").getAttribute("href"), baseURL);
    assert.equal(link.searchParams.get("machine"), String(machine));
    assert.equal(link.searchParams.get("rock"), String(rock));
    const deepLink = page.url();
    await action(page.locator("[data-chart] button").first());
    assert.match(await text("[data-chart-detail]"), /День|Нет погрузок/);
    await action(page.locator("[data-all-rocks]"));
    assert.equal(await total(), sum(selected));
    await choose(second);
    assert.equal(await total(), sum(rows.filter(r => r.machine_id === second)));
    assert.equal(await text("[data-caption]"), "Все породы");
    assert.equal(requests, previous);
    assert.equal(documents, 1);
    if (!touch) {
        // A fast local selection must survive an in-flight period change.
        await choose(machine);
        await choice.click();
        const shared = machineIds.find(id => id !== machine &&
            rows.some(row => row.machine_id === id && row.rock_id === rock));
        if (shared) {
            await choose(shared);
            assert.equal(await text("[data-caption]"), rocks[rock]);
        }
        let resume;
        const slow = new Promise(resolve => { resume = resolve; });
        await page.route("**/management/loading/?*", async route => {
            await slow;
            await route.continue();
        }, {times: 1});
        await page.fill("[name=date_to]", from);
        await page.click(".loads-apply");
        const nextId = shared ? machine : second;
        await choose(nextId);
        resume();
        await ready();
        assert.equal(new URL(page.url()).searchParams.get("date_to"), from);
        assert.equal(new URL(page.url()).searchParams.get("machine"), String(nextId));
        assert.equal(JSON.parse(await page.locator("#loads-data").textContent()).end, from);
        const afterPeriod = requests;
        await page.locator('[data-machine=""]').focus();
        await page.keyboard.press("a");
        assert.equal(await page.inputValue("[data-search]"), "a");
        await page.keyboard.press("Escape");
        assert.equal(await page.inputValue("[data-search]"), "a");
        await page.keyboard.press("Escape");
        assert.equal(await page.inputValue("[data-search]"), "");
        await page.fill("[name=date_to]", "2001-01-01");
        await page.click(".loads-apply");
        assert.match(await text("[data-notice]"), /раньше/);
        assert.equal(requests, afterPeriod);
    }
    await page.goto(deepLink);
    await ready();
    assert.equal(await text("[data-caption]"), rocks[rock]);
    assert.equal(await total(), sum(selected.filter(r => r.rock_id === rock)));
    await page.fill("[name=date_from]", "2001-01-01");
    await page.fill("[name=date_to]", "2001-01-10");
    await action(page.locator(".loads-apply"));
    await page.waitForSelector("[data-empty]");
    assert.equal(await page.locator(".loads-figures").isVisible(), false);
    await page.goBack();
    await page.waitForSelector(".loads-figures");
    assert.equal(await text("[data-caption]"), rocks[rock]);
    assert.deepEqual(errors, []);
    console.log("OK", touch ? "touch" : "desktop");
    await context.close();
}

(async () => {
    const browser = await chromium.launch({channel: "chrome", headless: true});
    try {
        await check(browser, false);
        await check(browser, true);
    } finally { await browser.close(); }
})();
