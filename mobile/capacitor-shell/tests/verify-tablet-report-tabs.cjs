/* Original report HTML and its prepared cache, with a local transport fixture. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.COPPER_PLAYWRIGHT_MODULE || "playwright");

const origin = "https://mining-master.driverform.ru";
const root = "/mining-master/tablet/";
const analytics = root + "dispatcher/management/";
const journal = root + "dispatcher/shift-log/";
const allReports = root + "dispatcher/reports/";
const assets = path.join(__dirname, "../profiles/mining_master_tablet/assets/tablet");
const nav = '<nav class="dispatcher-nav"><a href="' + root + '">Пульт</a><a href="' + analytics +
    '">Аналитика</a><a href="' + journal + '">Журнал</a><a href="' + root + 'dispatcher/reports/">Отчёты</a></nav>';
const control = '<!doctype html><html class="cr-mm-panels"><body data-app-role-code="mining_master">' +
    '<div class="dispatcher-board" data-dispatcher-own-shift-open="true"><header class="dispatcher-topbar">' +
    nav + "</header></div></body></html>";
const css = fs.readFileSync(path.join(assets, "mining-master-tablet.css"), "utf8");
const makeReport = (title, value) => '<!doctype html><html data-cr-field-local="true"><head>' +
    '<style>.dispatcher-topbar{height:126px}.dispatcher-report-card{min-height:500px}</style></head>' +
    '<body class="dispatcher-control-screen" data-app-role-code="mining_master">' +
    '<main class="dispatcher-shell dispatcher-analytics-shell"><section class="dispatcher-analytics-board">' +
    '<header class="dispatcher-topbar"><div class="dispatcher-header-row"><section></section>' +
    '<section class="dispatcher-command-main"><div class="dispatcher-command-context"><strong>' + title +
    "</strong></div>" + nav + "</section><section></section><section></section></div></header>" +
    '<div class="dispatcher-analytics-toolbar"><div class="dispatcher-report-actions">' +
    '<button type="button" onclick="window.print()">Печать</button><a href="' + allReports +
    '">Все отчёты</a></div></div>' +
    '<form data-auto-filter-form><select name="shift"><option value="">Все смены</option><option value="night">Ночь</option></select></form>' +
    '<div class="dispatcher-analytics-grid"><article class="dispatcher-report-card" id="volume">' + value +
    '</article><article class="dispatcher-report-card" id="unchanged">Постоянные данные</article>' +
    '<article class="dispatcher-report-card">Длинный отчёт</article></div></section></main></body></html>';

(async () => {
    const output = path.resolve(process.argv[2] || path.join(__dirname, "../../../qa_artifacts/tablet-report-tabs"));
    fs.mkdirSync(output, {recursive: true});
    const browser = await chromium.launch({headless: true, channel: process.env.COPPER_CHROMIUM_CHANNEL || "chrome"});
    try {
        for (const width of [1280, 390]) {
            const context = await browser.newContext({viewport: {width, height: 760}});
            const page = await context.newPage();
            page.setDefaultTimeout(5000);
            await page.clock.install();
            const errors = [];
            page.on("pageerror", error => errors.push(error.message));
            await context.route("**/*", route => {
                if (route.request().url() === origin + root)
                    return route.fulfill({status: 200, contentType: "text/html; charset=utf-8", body: control});
                return route.abort();
            });
            assert.equal((await page.goto(origin + root)).status(), 200);
            let mainNavigations = 0;
            page.on("framenavigated", frame => { if (frame === page.mainFrame()) mainNavigations++; });
            await page.addStyleTag({content: css});
            await page.evaluate(() => { document.head.querySelector("style").id = "cr-mining-master-tablet-css"; });
            await page.evaluate(({analytics, journal, old, next, log}) => {
                const actor = {key:"A", id:1, access_id:1, generation:"A1", role:"mining_master", verified:true};
                window.state = {actor, shift: {is_open:true, local_shift_id:"S1"}, server_version:1};
                window.FieldLedger = {read: async () => structuredClone(state)};
                window.FieldIdentity = {notice(){}, confirmScope: async () => true};
                window.archiveBoardClicks = 0;
                document.addEventListener("click", event => {
                    if (event.target.closest(".dispatcher-topbar .dispatcher-nav > a")?.pathname !== location.pathname) return;
                    event.preventDefault();
                    event.stopImmediatePropagation();
                    window.archiveBoardClicks++;
                }, true);
                window.printRequests = [];
                window.CopperFieldPage = {postMessage(value) { printRequests.push(JSON.parse(value)); }};
                window.fetchLog = [];
                window.nextReport = next;
                const record = async (route, html) => ({route, html, at: Date.now(), scope: FieldArchive.scope(actor),
                    report_scope: await FieldReports.scopeId(actor)});
                window.FieldArchive = {
                    scope: a => a.key, withoutPortraits: text => text,
                    async capture(route) {
                        fetchLog.push(route);
                        return record(route, window.nextReport);
                    }
                };
                window.seedReports = async () => {
                    await FieldReports.remember(await record(analytics, old), actor);
                    await FieldReports.remember(await record(journal, log), actor);
                };
            }, {analytics, journal, old:makeReport("Витрина", "114 м³"), next:makeReport("Витрина", "171 м³"),
                log:makeReport("Журнал смены", "События смены")});
            await page.addScriptTag({path: path.join(assets, "field-reports.js")});
            await page.evaluate(async () => {
                await seedReports();
                const prepared = FieldReports.prepared;
                const gate = new Promise(resolve => { window.completePreparation = resolve; });
                window.preparedLookups = [];
                FieldReports.prepared = async (path, options) => {
                    preparedLookups.push(path);
                    await gate;
                    return prepared(path, options);
                };
            });
            await page.addScriptTag({path: path.join(assets, "vendor/dompurify.min.js")});
            await page.addScriptTag({path: path.join(assets, "tablet-report-tabs.js")});
            await page.waitForFunction(() => preparedLookups.length >= 2);
            await page.evaluate(async () => {
                for (let i=0;i<8;i++) {
                    dispatchEvent(new Event("fieldledgerchange"));
                    await Promise.resolve();
                }
            });
            await page.getByRole("link", {name:"Аналитика", exact:true}).click();
            await page.evaluate(() => completePreparation());

            const reportFrame = key => page.frameLocator('iframe[data-cr-report-frame="' + key + '"]');
            const summary = reportFrame(analytics);
            const activity = reportFrame(journal);
            await summary.locator("#volume").waitFor({state: "attached"});
            await activity.locator("#volume").waitFor({state: "attached"});
            const printButton = summary.getByRole("button", {name: "Печать", exact: true});
            assert.equal(await printButton.getAttribute("onclick"), null);
            assert.equal(await printButton.getAttribute("data-cr-report-print"), "");
            assert.equal(await page.evaluate(() => fetchLog.length), 0, "cached neighbor preparation issues no GET");
            await summary.getByText("114 м³").waitFor();
            assert.deepEqual(await page.evaluate(() => preparedLookups.slice().sort()), [analytics, journal].sort());
            await summary.locator(".dispatcher-analytics-shell").evaluate(el => { el.scrollTop = 350; });
            await summary.locator("#unchanged").evaluate(el => { window.firstCard = el; });
            await summary.getByRole("link", {name:"Журнал", exact:true}).click();
            await activity.getByText("События смены").waitFor();
            await activity.getByRole("link", {name:"Аналитика", exact:true}).click();
            await summary.getByText("114 м³").waitFor();
            assert.equal(await summary.locator(".dispatcher-analytics-shell").evaluate(el => el.scrollTop), 350);
            assert.equal(await page.evaluate(() => fetchLog.length), 0, "warm switch makes no GET");
            assert.equal(mainNavigations, 0);
            await summary.getByRole("button", {name:"Обновить", exact:true}).click();
            await summary.getByText("171 м³").waitFor();
            assert.equal(await summary.locator("#unchanged").evaluate(el => el === window.firstCard), true);
            assert.equal(await summary.locator(".dispatcher-analytics-shell").evaluate(el => el.scrollTop), 350);
            assert.equal(await page.evaluate(() => fetchLog.length), 1);
            await page.evaluate(html => {
                nextReport = html;
                state.server_version++;
                dispatchEvent(new Event("fieldledgerchange"));
            }, makeReport("Витрина", "228 м³"));
            await page.clock.fastForward(21_000);
            await summary.getByText("228 м³").waitFor();
            assert.equal(await summary.locator("#unchanged").evaluate(el => el === window.firstCard), true);
            assert.equal(await summary.locator(".dispatcher-analytics-shell").evaluate(el => el.scrollTop), 350);
            assert.equal(await page.evaluate(() => fetchLog.length), 2, "new version refreshes the visible report once");
            const dimensions = await summary.locator("html").evaluate(el => [el.scrollWidth, innerWidth]);
            assert.equal(dimensions[0], dimensions[1], "no horizontal page overflow");
            if (width === 1280) await page.screenshot({path:path.join(output, "analytics-warm.png")});
            await page.evaluate(html => { nextReport = html; }, makeReport("Витрина", "Ночная смена"));
            await summary.locator("select").selectOption("night");
            await page.waitForFunction(p => fetchLog.includes(p + "?shift=night"), analytics);
            await summary.getByText("Ночная смена").waitFor();
            await summary.getByRole("button", {name:"Печать", exact:true}).click();
            await page.waitForFunction(() => printRequests.length === 1);
            const print = await page.evaluate(() => printRequests[0]);
            assert.equal(print.route, analytics + "?shift=night");
            assert.match(print.html, /data-cr-print-report-once="true"/);
            await page.evaluate(() => {
                window.CopperTabletReportTabs.hide();
                window.CopperMiningMasterTablet = {
                    setReportHeader(tab) {
                        document.body.dataset.reportTab = tab;
                        return true;
                    }
                };
            });
            const hostNav = page.locator(".dispatcher-topbar .dispatcher-nav");
            for (const [label, route] of [["Журнал", journal], ["Аналитика", analytics]]) {
                await hostNav.getByRole("link", {name: label, exact: true}).click();
                await page.waitForFunction(route => document.body.dataset.reportTab === route, route);
                await hostNav.getByRole("link", {name:"Пульт", exact:true}).click();
                await page.waitForFunction(() => document.body.dataset.reportTab === "");
            }
            assert.equal(await page.evaluate(() => archiveBoardClicks), 0, "warm return does not reload the saved board");
            await page.evaluate(path => {
                const capture = FieldArchive.capture, open = FieldReports.open;
                FieldArchive.capture = (address, ...args) => address !== path ? capture(address, ...args) :
                    new Promise(resolve => {
                        window.releaseReport = async () => resolve(await capture(address, ...args));
                    });
                FieldReports.open = (address, ...args) => {
                    const request = open(address, ...args);
                    if (new URL(address, location.href).pathname === path) window.documentReport = request;
                    return request;
                };
            }, allReports);
            await hostNav.getByRole("link", {name:"Журнал", exact:true}).click();
            await activity.getByRole("link", {name:"Все отчёты", exact:true}).click();
            await page.waitForFunction(() => typeof window.releaseReport === "function");
            await hostNav.getByRole("link", {name:"Пульт", exact:true}).click();
            await page.evaluate(async () => { await releaseReport(); await documentReport; });
            assert.equal(await page.evaluate(() => printRequests.length), 1, "late report must not replace the board");
            await context.setOffline(true);
            await page.evaluate(() => { state.server_shift_closed = true; dispatchEvent(new Event("fieldledgerchange")); });
            await page.locator("iframe[data-cr-report-frame]").first().waitFor({state:"detached"});
            assert.equal(mainNavigations, 0);
            assert.deepEqual(errors, []);
            await context.close();
            console.log(width + ": warm tabs, within-view updates, scroll, exact filter, print and shift cleanup passed");
        }
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
