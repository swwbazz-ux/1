const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "push-notifications.js"), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

function control() {
    const attrs = new Map();
    const listeners = new Map();
    return {
        dataset: {}, hidden: true, disabled: false, textContent: "",
        setAttribute(name, value) { attrs.set(name, String(value)); },
        getAttribute(name) { return attrs.get(name) ?? null; },
        addEventListener(type, handle) { listeners.set(type, handle); },
        async click() {
            assert.equal(this.hidden, false);
            assert.equal(this.disabled, false);
            listeners.get("click").call(this, {currentTarget: this, preventDefault() {}});
            await flush();
        }
    };
}

function device() {
    return {storage: new Map(), subscribed: true, created: 0, removed: 0};
}

// Each page gets its own JS context. Only browser state survives a reload.
function page(pc, {role = "dispatcher", controls = true, keyReady, scriptURL} = {}) {
    const origin = "https://" + role + ".driverform.ru";
    const endpoint = "https://push.example.test/" + role + "/current-device";
    const toggle = control();
    const status = control();
    const controlsBySelector = new Map(controls ? [
        ["[data-dispatcher-push-toggle]", toggle],
        ["[data-dispatcher-push-status]", status]
    ] : []);
    const document = {
        readyState: "complete", cookie: "csrftoken=test-token", hidden: false,
        body: {dataset: {appRoleCode: role}},
        querySelector(selector) { return controlsBySelector.get(selector) || null; },
        querySelectorAll(selector) { return controlsBySelector.has(selector) ? [controlsBySelector.get(selector)] : []; },
        addEventListener() {}
    };
    const subscription = {
        endpoint,
        toJSON() { return {endpoint, keys: {auth: "test-auth", p256dh: "test-key"}}; },
        async unsubscribe() { pc.removed++; pc.subscribed = false; return true; }
    };
    const registration = {
        scope: origin + "/",
        active: {scriptURL: scriptURL || origin + "/" + role + "-sw.js"},
        pushManager: {
            async getSubscription() { return pc.subscribed ? subscription : null; },
            async subscribe() { pc.created++; pc.subscribed = true; return subscription; }
        }
    };
    const calls = [];
    const window = {
        document, location: new URL(origin + "/dispatcher/control/"),
        localStorage: {
            getItem(key) { return pc.storage.get(key) ?? null; },
            setItem(key, value) { pc.storage.set(key, String(value)); },
            removeItem(key) { pc.storage.delete(key); }
        },
        navigator: {serviceWorker: {
            ready: Promise.resolve(registration),
            async getRegistration() { return registration; }
        }},
        Notification: {permission: "granted"}, PushManager: class {},
        atob, URL, addEventListener() {}, setTimeout() { return 1; }, clearTimeout() {},
        async fetch(url, init = {}) {
            calls.push({url, init});
            if (url === "/push/key/") await keyReady;
            return {ok: true, json: async () => ({ok: true, configured: true, public_key: "AQID"})};
        }
    };
    vm.runInNewContext(source, {window, document, URL, console, setTimeout, clearTimeout},
                       {filename: "push-notifications.js"});
    const requests = url => calls.filter(call => call.url === url);
    return {toggle, status, requests, endpoint, window};
}

test("dispatcher turns off Windows banners for this browser, including reports after reload", async () => {
    const pc = device();
    const board = page(pc);
    await flush();
    assert.equal(board.toggle.getAttribute("aria-pressed"), "true");
    await board.toggle.click();
    assert.equal(board.toggle.getAttribute("aria-pressed"), "false");
    assert.equal(board.status.hidden, false);
    assert.match(board.status.textContent, /выключены/i);
    assert.equal(pc.removed, 1);
    assert.equal(pc.subscribed, false);
    const requests = board.requests("/push/unsubscribe/");
    assert.equal(requests.length, 1);
    const {init} = requests[0];
    assert.equal(init.method, "POST");
    assert.equal(init.headers["X-CSRFToken"], "test-token");
    assert.equal(JSON.parse(init.body).endpoint, board.endpoint);

    const report = page(pc, {controls: false});
    const reload = page(pc);
    await flush();
    assert.equal(reload.toggle.getAttribute("aria-pressed"), "false");
    assert.equal(report.requests("/push/subscribe/").length, 0);
    assert.equal(reload.requests("/push/subscribe/").length, 0);
    assert.equal(await report.window.AppPushNotifications.enable({interactive: false}), false);
    assert.equal(pc.created, 0);

    await reload.toggle.click();
    assert.equal(reload.toggle.getAttribute("aria-pressed"), "true");
    assert.match(reload.status.textContent, /включены/i);
    assert.equal(pc.created, 1);
    assert.equal(pc.subscribed, true);
    assert.equal(reload.requests("/push/subscribe/").length, 1);
    const reopened = page(pc);
    await flush();
    assert.equal(reopened.toggle.getAttribute("aria-pressed"), "true");
    assert.equal(reopened.requests("/push/subscribe/").length, 1);
});

test("dispatcher never unsubscribes a different service worker on the current origin", async () => {
    const pc = device();
    const board = page(pc, {scriptURL: "https://dispatcher.driverform.ru/mechanic-sw.js"});
    await flush();
    await board.toggle.click();
    assert.equal(pc.removed, 0);
    assert.equal(pc.subscribed, true);
    assert.equal(board.requests("/push/unsubscribe/").length, 0);
    assert.equal(board.requests("/push/subscribe/").length, 0);
});

test("dispatcher opt-out leaves another browser and the mechanic subscription alone", async () => {
    const pc = device();
    const board = page(pc);
    await flush();
    await board.toggle.click();
    const other = page(device());
    // Deliberately share storage even though production subdomains already isolate it.
    const mechanicDevice = {...device(), storage: pc.storage};
    const mechanic = page(mechanicDevice, {role: "mechanic", controls: false});
    await flush();
    assert.equal(other.requests("/push/subscribe/").length, 1);
    assert.equal(mechanic.requests("/push/subscribe/").length, 1);
    assert.equal(mechanic.requests("/push/unsubscribe/").length, 0);
    assert.equal(mechanicDevice.removed, 0);
    assert.equal(pc.subscribed, false);
});

test("slow automatic renewal cannot undo an opt-out completed in a second tab", async () => {
    const pc = device();
    let release;
    const keyReady = new Promise(resolve => { release = resolve; });
    const slow = page(pc, {controls: false, keyReady});
    const board = page(pc);
    await flush();
    assert.equal(slow.requests("/push/key/").length, 1);
    await board.toggle.click();
    assert.equal(pc.subscribed, false);
    release();
    await flush();
    assert.equal(slow.requests("/push/subscribe/").length, 0);
    assert.equal(pc.created, 0);
    assert.equal(pc.subscribed, false);
});
