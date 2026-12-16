"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const BACKEND = path.resolve(__dirname, "..", "..", "..");
const SCRIPT = fs.readFileSync(
    path.join(BACKEND, "static", "js", "dispatcher-canvas-v1.js"),
    "utf8"
);
const CSS = fs.readFileSync(
    path.join(BACKEND, "static", "css", "dispatcher-canvas-v1.css"),
    "utf8"
);
const TEMPLATE = fs.readFileSync(
    path.join(BACKEND, "templates", "trips", "dispatcher_control.html"),
    "utf8"
);

function makeStyle() {
    const values = new Map();
    return {
        width: "",
        transform: "",
        setProperty(name, value) {
            values.set(name, value);
        },
        removeProperty(name) {
            values.delete(name);
        },
        getPropertyValue(name) {
            return values.get(name) || "";
        },
    };
}

function runCanvas({width, height, clientWidth, clientHeight, phone = false, coarse = false, phoneFit = true, deputy = false}) {
    const listeners = {};
    const viewportListeners = {};
    const shell = {style: makeStyle()};
    const attributes = new Map([["data-dispatcher-canvas", "off"]]);
    if (phoneFit) attributes.set("data-dispatcher-phone-fit", "");
    if (deputy) attributes.set("data-deputy-dispatcher-canvas", "");
    const canvas = {
        style: makeStyle(),
        hasAttribute(name) {
            return attributes.has(name);
        },
        setAttribute(name, value) {
            attributes.set(name, value);
        },
        getAttribute(name) {
            return attributes.get(name);
        },
        querySelector(selector) {
            return selector === ".dispatcher-shell" ? shell : null;
        },
    };
    const state = {phone, coarse};
    const rootAttributes = new Set();
    const overlay = {style: makeStyle()};
    const frames = [];
    const window = {
        innerWidth: width,
        innerHeight: height,
        matchMedia(query) {
            if (query.includes("pointer: coarse")) {
                return {matches: state.coarse && (this.innerWidth <= 600 ||
                    (this.innerWidth <= 1180 && this.innerHeight <= 600))};
            }
            if (query.includes("max-width: 720px")) {
                return {matches: this.innerWidth <= 720 || (this.innerWidth <= 1000 && this.innerHeight <= 600)};
            }
            return {matches: state.phone};
        },
        addEventListener(name, handler) {
            (listeners[name] ||= []).push(handler);
        },
        requestAnimationFrame(handler) {
            frames.push(handler);
        },
        visualViewport: {
            width,
            height,
            offsetLeft: 0,
            offsetTop: 0,
            scale: 1,
            addEventListener(name, handler) {
                (viewportListeners[name] ||= []).push(handler);
            },
        },
    };
    const document = {
        documentElement: {
            clientWidth,
            clientHeight,
            toggleAttribute(name, enabled) {
                if (enabled) rootAttributes.add(name);
                else rootAttributes.delete(name);
            },
        },
        body: {classList: {contains: () => false}},
        querySelector(selector) {
            if (selector === "[data-dispatcher-phone-fit]" && phoneFit) return canvas;
            return selector === "[data-dispatcher-canvas]" ? canvas : null;
        },
        querySelectorAll() {
            return [overlay];
        },
    };
    vm.runInNewContext(SCRIPT, {
        document,
        window,
        MutationObserver: class {
            constructor(callback) { this.callback = callback; }
            observe(node, options) {
                if (options.attributeFilter.includes("hidden")) node.notifyHidden = this.callback;
            }
        },
        setTimeout: (handler) => handler(),
    });
    return {attributes, canvas, frames, listeners, overlay, rootAttributes, shell, state, viewportListeners, window};
}

test("desktop canvas fills the viewport with one proportional transform", () => {
    const runtime = runCanvas({width: 1536, height: 886});
    assert.equal(runtime.attributes.get("data-dispatcher-canvas"), "on");
    assert.equal(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-h"), "1108px");
    assert.equal(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-w"), "1921px");
    assert.ok(
        Math.abs(Number(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-scale")) - 886 / 1108) < 0.001
    );
    assert.equal(runtime.shell.style.width, "");
    assert.equal(runtime.shell.style.transform, "");
});

test("узкое окно с мышью сохраняет боковые гаражи на том же холсте, что и телефон", () => {
    const runtime = runCanvas({width: 1024, height: 768, phone: true});
    assert.equal(runtime.attributes.get("data-dispatcher-canvas"), "on");
    assert(runtime.rootAttributes.has("data-dispatcher-phone-layout"));
    assert.equal(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-w"), "1970px");

    runtime.state.phone = false;
    runtime.window.innerWidth = 1536;
    runtime.window.innerHeight = 886;
    runtime.listeners.resize[0]();
    assert.equal(runtime.rootAttributes.has("data-dispatcher-phone-layout"), false);
    assert.equal(runtime.shell.style.width, "");
    assert.equal(runtime.shell.style.transform, "");
    assert.equal(runtime.attributes.get("data-dispatcher-canvas"), "on");
});

test("report canvas does not inherit the control phone transform", () => {
    const runtime = runCanvas({width: 784, height: 336, phone: true, coarse: true, phoneFit: false});
    assert.equal(runtime.attributes.get("data-dispatcher-canvas"), "off");
    assert.equal(runtime.shell.style.width, "");
    assert.equal(runtime.shell.style.transform, "");
    assert.equal(runtime.rootAttributes.has("data-dispatcher-phone-layout"), false);
});

test("touch phone uses the proportional workstation canvas in both orientations", () => {
    const runtime = runCanvas({width: 390, height: 844, coarse: true});
    assert.equal(runtime.attributes.get("data-dispatcher-canvas"), "on");
    assert(runtime.rootAttributes.has("data-dispatcher-phone-layout"));
    assert.equal(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-w"), "1970px");
    assert.equal(Number(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-scale")), 390 / 1970);

    runtime.state.phone = true;
    runtime.window.innerWidth = 844;
    runtime.window.innerHeight = 390;
    runtime.listeners.resize[0]();
    assert.equal(runtime.attributes.get("data-dispatcher-canvas"), "on");
    assert(runtime.rootAttributes.has("data-dispatcher-phone-layout"));
    assert.equal(runtime.shell.style.transform, "");

    runtime.window.innerWidth = 1440;
    runtime.window.innerHeight = 900;
    runtime.state.phone = false;
    runtime.listeners.resize[0]();
    assert.equal(runtime.rootAttributes.has("data-dispatcher-phone-layout"), false);
});

test("phone reload keeps both garages in view before the first resize", () => {
    const runtime = runCanvas({width: 701, height: 395, clientWidth: 568, clientHeight: 320, phone: true, coarse: true});
    const style = runtime.canvas.style;
    const width = parseFloat(style.getPropertyValue("--dispatcher-canvas-w"));
    const scale = Number(style.getPropertyValue("--dispatcher-canvas-scale"));
    assert.ok(Math.abs(width * scale - 568) < 1);
    assert.ok(Math.abs(1108 * scale - 320) < 1);
});

test("phone pinch leaves the canvas unchanged and fits overlays to the visible area once per frame", () => {
    const runtime = runCanvas({width: 844, height: 390, phone: true, coarse: true});
    runtime.frames.shift()();
    const canvasScale = runtime.canvas.style.getPropertyValue("--dispatcher-canvas-scale");
    const layoutWidth = runtime.canvas.style.getPropertyValue("--dispatcher-canvas-w");

    Object.assign(runtime.window.visualViewport, {
        scale: 2, width: 422, height: 195, offsetLeft: 80, offsetTop: 24,
    });
    runtime.viewportListeners.resize[0]();
    runtime.viewportListeners.scroll[0]();
    assert.equal(runtime.frames.length, 1);
    runtime.frames.shift()();
    assert.equal(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-scale"), canvasScale);
    assert.equal(runtime.canvas.style.getPropertyValue("--dispatcher-canvas-w"), layoutWidth);
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-left"), "80px");
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-top"), "24px");
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-width"), "844px");
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-height"), "390px");
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-scale"), "0.5");
});

test("zoom skips closed cards and opening uses the latest visible viewport", () => {
    const runtime = runCanvas({width: 844, height: 390, phone: true, coarse: true});
    runtime.overlay.hidden = true;
    runtime.frames.shift()();
    Object.assign(runtime.window.visualViewport, {
        scale: 2, width: 422, height: 195, offsetLeft: 122, offsetTop: 16,
    });
    runtime.viewportListeners.scroll[0]();
    runtime.frames.shift()();
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-left"), "");
    runtime.overlay.hidden = false;
    runtime.overlay.notifyHidden();
    runtime.frames.shift()();
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-left"), "122px");
    assert.equal(runtime.overlay.style.getPropertyValue("--gd-visible-scale"), "0.5");
});

test("deputy viewer uses readable flow on narrow displays and keeps desktop canvas at 1152px", () => {
    const portrait = runCanvas({width: 390, height: 900, deputy: true, phoneFit: false});
    assert.equal(portrait.attributes.get("data-dispatcher-canvas"), "off");
    assert.equal(portrait.shell.style.transform, "");

    const landscape = runCanvas({width: 900, height: 430, deputy: true, phone: true, phoneFit: false});
    assert.equal(landscape.attributes.get("data-dispatcher-canvas"), "off");
    assert.equal(landscape.shell.style.transform, "");

    const desktop = runCanvas({width: 1152, height: 900, deputy: true, phone: true, phoneFit: false});
    assert.equal(desktop.attributes.get("data-dispatcher-canvas"), "on");
});

test("control template delegates desktop and phone fitting to the canvas module", () => {
    assert.match(TEMPLATE, /data-dispatcher-phone-fit/);
    assert.match(
        TEMPLATE,
        /dispatcher-canvas-v1\.js[^\n]+dispatcher-desktop-shell-v171/
    );
    assert.equal(
        (TEMPLATE.match(/function fitDispatcherShellToScreen/g) || []).length,
        1,
        "в шаблоне должен остаться только отдельный масштабатор Горного мастера"
    );
});

test("canvas stylesheet has no malformed dot-prefixed calc functions", () => {
    assert.doesNotMatch(CSS, /\.calc\(/);
    for (const factor of [".82", ".78", ".8", ".95", ".9"]) {
        assert.match(CSS, new RegExp(`calc\\(${factor.replace(".", "\\.")} \\* var\\(--gd-vw\\)\\)`));
    }
});

/* Планшетная часть файла: принудительное обновление service worker.
   Песочница даёт то, чего у холста нет, — navigator.serviceWorker,
   location и sessionStorage. Промисы заглушек синхронные, чтобы
   проверки оставались без ожиданий. */

function makeStorage(initial = {}, options = {}) {
    const data = new Map(Object.entries(initial));
    return {
        data,
        getItem(name) {
            if (options.unavailable) throw new Error("storage unavailable");
            return data.has(name) ? data.get(name) : null;
        },
        setItem(name, value) {
            if (options.unavailable) throw new Error("storage unavailable");
            data.set(name, String(value));
        },
    };
}

const TABLET_PATH = "/mining-master/tablet/";
const SHELL_V165 = "mining-master-mobile-shell-v165";
const SHELL_V166 = "mining-master-mobile-shell-v167";

function runSwBlock({
    pathname,
    shellVersion = SHELL_V165,
    storage,
    dialog = null,
    guard = null,
}) {
    const reloads = [];
    const updates = [];
    const messages = [];
    const swListeners = {};
    const store = storage || makeStorage();
    const registration = {
        waiting: {
            postMessage(message) {
                messages.push(message);
            },
        },
        update() {
            updates.push(1);
            return {catch() {}};
        },
    };
    const serviceWorker = {
        getRegistration() {
            return {
                then(handler) {
                    handler(registration);
                    return {catch() {}};
                },
            };
        },
        addEventListener(name, handler) {
            (swListeners[name] ||= []).push(handler);
        },
    };
    const body = {
        classList: {contains: () => false},
        dataset: {appShellVersion: shellVersion},
    };
    const document = {
        body,
        querySelector(selector) {
            return selector === "dialog[open]" ? dialog : null;
        },
    };
    const window = {
        innerWidth: 1536,
        innerHeight: 886,
        addEventListener() {},
        matchMedia() {
            return {matches: false};
        },
    };
    if (guard) window.AppPwaContractGuard = guard;
    vm.runInNewContext(SCRIPT, {
        document,
        window,
        navigator: {serviceWorker},
        location: {
            pathname,
            reload() {
                reloads.push(1);
            },
        },
        sessionStorage: store,
        setTimeout: (handler) => handler(),
    });
    return {
        messages,
        reloads,
        storage: store,
        updates,
        controllerListenerCount() {
            return (swListeners.controllerchange || []).length;
        },
        fireControllerChange() {
            for (const handler of swListeners.controllerchange || []) handler();
        },
    };
}

test("service worker force update runs only on the mining-master tablet route", () => {
    for (const pathname of ["/dispatcher/control/", "/mining-master/tablet/dispatcher/", "/mining-master/assignments/"]) {
        const other = runSwBlock({pathname});
        assert.equal(other.controllerListenerCount(), 0, `не должно быть слушателя на ${pathname}`);
        assert.equal(other.updates.length, 0, `не должно быть update() на ${pathname}`);
    }
    const tablet = runSwBlock({pathname: TABLET_PATH});
    assert.equal(tablet.controllerListenerCount(), 1);
    assert.equal(tablet.updates.length, 1);
    assert.equal(tablet.messages.length, 1);
    assert.equal(tablet.messages[0].type, "SKIP_WAITING");
});

test("tablet reload happens once per shell version", () => {
    const storage = makeStorage();
    const first = runSwBlock({pathname: TABLET_PATH, storage});
    first.fireControllerChange();
    assert.equal(first.reloads.length, 1);
    assert.equal(storage.getItem(`mm-sw-forced-reload:${SHELL_V165}`), "1");

    first.fireControllerChange();
    assert.equal(first.reloads.length, 1, "повторный controllerchange той же версии не перезагружает");

    const sameShell = runSwBlock({pathname: TABLET_PATH, storage});
    sameShell.fireControllerChange();
    assert.equal(sameShell.reloads.length, 0, "та же версия оболочки уже перезагружалась");

    const nextShell = runSwBlock({pathname: TABLET_PATH, shellVersion: SHELL_V166, storage});
    nextShell.fireControllerChange();
    assert.equal(nextShell.reloads.length, 1, "новая версия оболочки снова разрешает одну перезагрузку");
    assert.equal(storage.getItem(`mm-sw-forced-reload:${SHELL_V166}`), "1");
});

test("tablet reload waits while the operator has unfinished input", () => {
    const guard = {
        unsafe: true,
        hasUnsafeWorkInProgress() {
            return this.unsafe;
        },
    };
    const storage = makeStorage();
    const runtime = runSwBlock({pathname: TABLET_PATH, storage, guard});
    runtime.fireControllerChange();
    assert.equal(runtime.reloads.length, 0, "незавершённая работа блокирует перезагрузку");
    assert.equal(
        storage.getItem(`mm-sw-forced-reload:${SHELL_V165}`),
        null,
        "заблокированная перезагрузка не расходует ключ"
    );

    guard.unsafe = false;
    runtime.fireControllerChange();
    assert.equal(runtime.reloads.length, 1, "после завершения ввода перезагрузка срабатывает");

    const dialogStorage = makeStorage();
    const withDialog = runSwBlock({pathname: TABLET_PATH, storage: dialogStorage, dialog: {}});
    withDialog.fireControllerChange();
    assert.equal(withDialog.reloads.length, 0, "открытый <dialog open> блокирует перезагрузку");
    assert.equal(dialogStorage.getItem(`mm-sw-forced-reload:${SHELL_V165}`), null);
});

test("tablet reload survives an unavailable sessionStorage and keeps the versioned key", () => {
    const runtime = runSwBlock({
        pathname: TABLET_PATH,
        storage: makeStorage({}, {unavailable: true}),
    });
    runtime.fireControllerChange();
    assert.equal(runtime.reloads.length, 1, "без sessionStorage перезагрузка всё равно выполняется");

    assert.match(SCRIPT, /"mm-sw-forced-reload:" \+ shellVersion/);
    assert.doesNotMatch(SCRIPT, /"mm-sw-forced-reload"(?!\s*\+)/, "ключ не должен остаться без версии");
    assert.match(SCRIPT, /dataset\.appShellVersion/);
    assert.match(SCRIPT, /dialog\[open\]/);
});
