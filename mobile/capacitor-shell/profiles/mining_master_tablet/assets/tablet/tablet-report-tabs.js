/* Prepared report tabs share the open pult's session, transport and native bridge. */
(function (win, doc) {
    "use strict";

    const root = "/mining-master/tablet/";
    if (location.pathname !== root || win.CopperTabletReportTabs) return;

    const purifier = typeof win.DOMPurify === "function" ? win.DOMPurify(win) : null;
    if (!purifier?.isSupported) return;
    const reportMarkup = {
        WHOLE_DOCUMENT: true,
        RETURN_DOM: true,
        USE_PROFILES: {html: true, svg: true},
        FORBID_TAGS: ["script", "iframe", "frame", "object", "embed", "base", "link", "meta", "template"],
        FORBID_ATTR: ["target", "srcdoc", "ping", "formaction", "autofocus"]
    };
    purifier.addHook("uponSanitizeAttribute", (node, attribute) => {
        if (node.tagName === "BUTTON" && attribute.attrName === "onclick" &&
            /^window\.print\(\);?$/.test(attribute.attrValue.trim())) {
            node.dataset.crReportPrint = "";
        }
    });

    const analytics = root + "dispatcher/management/";
    const journal = root + "dispatcher/shift-log/";
    const routes = new Map([
        [analytics, analytics],
        [root + "dispatcher/mining-volumes/", analytics],
        [root + "dispatcher/transport/", analytics],
        [root + "dispatcher/downtimes/", analytics],
        [journal, journal]
    ]);
    const label = path => path === journal ? "Журнал смены" : "Аналитика";
    const report = () => win.FieldReports;
    const surfaces = new Map();
    const warming = new Map();
    const headerSelector = ".dispatcher-topbar, .app-connection-dot[data-connection-indicator]";
    let active = null, owner = "", choice = 0, version = -1, refreshTimer, ledgerRead = 0;
    let headingFrame = 0;

    const frameSource = '<!doctype html><html lang="ru"><head><meta charset="utf-8">' +
        '<meta name="viewport" content="width=device-width,initial-scale=1">' +
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; ' +
        'style-src \'unsafe-inline\'; img-src data:; font-src data:; script-src \'none\'; ' +
        'form-action \'none\'; base-uri \'none\'"></head><body></body></html>';

    const mainBoard = () => doc.querySelector(".dispatcher-board");
    function accepts(path) {
        return routes.has(path.split("?")[0]) && doc.documentElement.classList.contains("cr-mm-panels") &&
            doc.body.dataset.appRoleCode === "mining_master" &&
            mainBoard()?.dataset.dispatcherOwnShiftOpen === "true";
    }

    function showNotice(text) {
        const place = active?.doc?.querySelector("[data-cr-report-notice]");
        if (!place) return false;
        place.hidden = false;
        place.textContent = text;
        clearTimeout(active.noticeTimer);
        active.noticeTimer = win.setTimeout(() => { place.hidden = true; }, 4500);
        return true;
    }

    function notice(text) {
        if (!showNotice(text)) win.FieldIdentity?.notice?.(text);
    }

    function hide() {
        choice++;
        clearTimeout(refreshTimer);
        refreshTimer = 0;
        if (!active) return;
        active.frame.hidden = true;
        if (active.sharedHeader) win.CopperMiningMasterTablet.setReportHeader("");
        active = null;
        win.CopperTabletDeviceStatus?.useSurface(doc);
    }

    function reset() {
        hide();
        warming.clear();
        for (const {frame} of surfaces.values()) frame.remove();
        surfaces.clear();
    }

    function returnToBoard() {
        report().cancelNavigation();
        win.CopperMiningMasterTablet?.showTop?.();
        hide();
    }

    function buildSurface(group) {
        const frame = doc.createElement("iframe");
        frame.title = label(group);
        frame.dataset.crReportFrame = group;
        frame.hidden = true;
        frame.setAttribute("sandbox", "allow-same-origin allow-scripts");
        const surface = {frame, group, update: 0, busyUntil: 0, pressed: false};
        surface.ready = new Promise(resolve => {
            frame.addEventListener("load", () => {
                const page = frame.contentDocument;
                page.documentElement.className = "cr-mm-tablet-page";
                page.body.className = "dispatcher-control-screen";
                surface.doc = page;
                bindInputs(surface);
                resolve(page);
            }, {once: true});
        });
        frame.srcdoc = frameSource;
        surfaces.set(group, surface);
        doc.body.append(frame);
        return surface;
    }

    function parseReport(entry) {
        const parsed = purifier.sanitize(entry.html, reportMarkup);
        const body = parsed?.querySelector("body");
        const shell = body?.querySelector(".dispatcher-analytics-shell");
        const board = shell?.querySelector(":scope > .dispatcher-analytics-board");
        if (!board?.querySelector(":scope > .dispatcher-topbar") ||
                body.dataset.appRoleCode !== "mining_master" ||
                body.dataset.observerMode === "true") return null;

        const base = location.origin + entry.path;
        for (const link of shell.querySelectorAll("a[href]")) {
            try {
                const u = new URL(link.getAttribute("href"), base);
                if (u.origin === location.origin) link.href = u.href;
                else link.removeAttribute("href");
            } catch (_) { link.removeAttribute("href"); }
        }
        shell.classList.add("dispatcher-night");
        for (const link of board.querySelectorAll(".dispatcher-nav a")) {
            if (/^Отч[её]ты$/i.test(link.textContent.trim())) {
                (link.querySelector("span") || link).textContent = "Расстановка";
                link.dataset.crPlanningTab = "";
                link.href = root + "#rasstanovka";
            }
        }
        win.CopperMiningMasterTablet?.prepareTabletHeader(board.querySelector(".dispatcher-topbar"));
        return {shell, board, styles: parsed.querySelectorAll("head > style"), bodyClass: body.className};
    }

    function updateCards(previous, next) {
        const oldChildren = Array.from(previous.children), newChildren = Array.from(next.children);
        // Replace a changed card in place. A filter or an unchanged table keeps its node and scroll.
        if (oldChildren.length !== newChildren.length ||
                oldChildren.some((node, index) => node.tagName !== newChildren[index].tagName ||
                    node.className !== newChildren[index].className)) {
            previous.replaceWith(previous.ownerDocument.importNode(next, true));
            return;
        }
        oldChildren.forEach((node, index) => {
            const nextNode = newChildren[index];
            if (!node.isEqualNode(nextNode)) {
                const replacement = node.ownerDocument.importNode(nextNode, true);
                const scrolls = [...node.querySelectorAll(".dispatcher-report-table-wrap")].map(el => el.scrollLeft);
                node.replaceWith(replacement);
                replacement.querySelectorAll(".dispatcher-report-table-wrap").forEach((el, i) => {
                    if (scrolls[i]) el.scrollLeft = scrolls[i];
                });
            }
        });
    }

    function fill(surface, entry) {
        const page = surface.doc;
        const content = parseReport(entry);
        if (!content) return false;
        if (surface.path !== entry.path) {
            surface.checkedVersion = undefined;
            surface.pending = null;
            const style = doc.getElementById("cr-mining-master-tablet-css");
            page.head.querySelectorAll("style").forEach(node => node.remove());
            for (const node of content.styles) page.head.append(page.importNode(node, true));
            if (style) page.head.append(page.importNode(style, true));
            page.body.className = content.bodyClass;
            const message = page.createElement("p");
            message.dataset.crReportNotice = "";
            message.setAttribute("role", "status");
            message.hidden = true;
            page.body.replaceChildren(page.importNode(content.shell, true), message);
            win.CopperTabletTv?.useSurface(page);
        } else if (surface.entry?.at !== entry.at) {
            const groups = ".dispatcher-management-layout, .dispatcher-analytics-grid";
            const current = page.querySelector(groups), next = content.board.querySelector(groups);
            if (current && next && !current.isEqualNode(next)) {
                const scroll = page.querySelector(".dispatcher-analytics-shell"), previous = scroll.scrollTop;
                updateCards(current, next);
                scroll.scrollTop = previous;
            }
        }
        surface.path = entry.path;
        surface.entry = entry;
        report().showTimestamp(page, entry.at);
        return true;
    }

    function mirrorHeading() {
        headingFrame = 0;
        if (!active) win.CopperTabletPlanning?.mirrorHeading?.();
        else if (!active.sharedHeader) win.CopperMiningMasterTablet?.mirrorTabletHeader(active.doc, doc);
    }

    function headerChanged(record) {
        const element = record.target.nodeType === 1 ? record.target : record.target.parentElement;
        return element?.closest(headerSelector) ||
            Array.prototype.some.call(record.addedNodes, node =>
                node.nodeType === 1 && (node.matches(headerSelector) || node.querySelector(headerSelector)));
    }

    function updateHeadingSoon(records) {
        const needsCopy = active ? !active.sharedHeader : win.CopperTabletPlanning?.isOpen();
        if (needsCopy && !headingFrame && records.some(headerChanged))
            headingFrame = win.requestAnimationFrame(mirrorHeading);
    }

    function present(surface) {
        if (active === surface) return;
        if (active && active !== surface) active.frame.hidden = true;
        win.CopperTabletPlanning?.suspend?.();
        active = surface;
        surface.sharedHeader = win.CopperMiningMasterTablet?.setReportHeader?.(surface.group) === true;
        surface.frame.toggleAttribute("data-cr-mm-host-header", surface.sharedHeader);
        surface.doc.documentElement.toggleAttribute("data-cr-mm-host-header", surface.sharedHeader);
        surface.frame.hidden = false;
        mirrorHeading();
        win.CopperTabletDeviceStatus?.useSurface(surface.sharedHeader ? doc : surface.doc);
        requestRefresh();
    }

    async function prepare(group, path, fetchMissing, wanted) {
        const scope = owner, surface = surfaces.get(group);
        if (surface?.path === path) return surface;
        const entry = await report().prepared(path, {fetchMissing});
        if (!entry || !scope || owner !== scope || !wanted()) return null;
        const ready = surfaces.get(group) || buildSurface(group);
        await ready.ready;
        if (scope !== owner || ready !== surfaces.get(group) || (!wanted() && ready.path !== path)) return null;
        if (ready.path !== path && !fill(ready, entry)) return null;
        return ready;
    }

    function warm(path) {
        if (surfaces.has(path) || warming.has(path)) return;
        const job = {};
        warming.set(path, job);
        const needed = () => warming.get(path) === job && !surfaces.get(path)?.path;
        job.promise = prepare(path, path, false, needed).then(found =>
            found || (needed() && navigator.onLine ? prepare(path, path, true, needed) : null)
        ).catch(() => null).finally(() => {
            if (warming.get(path) === job) warming.delete(path);
        });
    }

    async function open(path, {force = false, reuse = true} = {}) {
        const group = routes.get(path.split("?")[0]);
        if (!group || !accepts(path)) return false;
        const selected = ++choice;
        clearTimeout(refreshTimer);
        refreshTimer = 0;
        if (!owner) await readLedger();
        let surface = surfaces.get(group);
        if (reuse && path === group && surface?.path) path = surface.path;
        if (selected !== choice) return false;
        if (surface?.path !== path) {
            const job = warming.get(path);
            if (job) surface = await job.promise;
            if (selected !== choice) return false;
            if (surface?.path !== path) surface = await prepare(group, path, true, () => selected === choice);
        }
        if (selected !== choice) return false;
        if (!surface) {
            void report().missing(path).catch(() => {});
            notice(navigator.onLine ? "Отчёт пока не получен. Повторите попытку." : "Отчёт появится при восстановлении связи.");
            return false;
        }
        present(surface);
        requestRefresh();
        if (force) await refresh(surface, true);
        return true;
    }

    function editing(surface) {
        return surface.pressed || performance.now() < surface.busyUntil ||
            surface.doc.activeElement?.matches("input,select,textarea");
    }

    async function refresh(surface, explicit = false) {
        const {path, entry} = surface;
        if (surface !== active || !path || (!explicit && editing(surface))) return;
        if (!navigator.onLine && !surface.pending) {
            if (explicit) notice("Показаны сохранённые данные. Обновление доступно при восстановлении связи.");
            return;
        }
        const mark = ++surface.update;
        const scope = owner, pending = explicit ? null : surface.pending;
        const seen = pending?.version ?? version;
        const next = pending?.entry ?? await report().prepared(path, {refresh: true});
        if (scope !== owner || mark !== surface.update || surface.path !== path || !next || next.at < surface.entry.at) return;
        if (!explicit && surface === active && editing(surface)) {
            surface.pending = {entry: next, version: seen};
            requestRefresh();
            return;
        }
        surface.pending = null;
        surface.checkedVersion = seen;
        if (next.at !== surface.entry.at) fill(surface, next);
        if (explicit && next.at === entry.at) notice("Показаны сохранённые данные отчёта.");
        if (version !== seen) requestRefresh();
    }

    function requestRefresh() {
        if (!refreshTimer && active && !doc.hidden &&
                (active.pending || (navigator.onLine && active.checkedVersion !== version))) {
            refreshTimer = win.setTimeout(() => {
                refreshTimer = 0;
                if (active) void refresh(active).catch(() => {});
            }, active.pending ? 900 : 20000);
        }
    }

    async function readLedger() {
        const request = ++ledgerRead;
        const state = await win.FieldLedger.read();
        if (request !== ledgerRead) return;
        const scope = report().scopeOfState(state);
        if (owner !== scope) {
            if (owner) {
                reset();
                win.CopperTabletPlanning?.close?.();
            }
            owner = scope;
        }
        const changed = version !== (state.server_version ?? 0);
        version = state.server_version ?? 0;
        if (scope && accepts(analytics)) {
            win.CopperTabletPlanningEntry?.prepare?.();
            win.CopperTabletPlanning?.sync?.(state);
            for (const path of [analytics, journal]) warm(path);
            if (changed) requestRefresh();
        }
    }

    function submit(surface, form) {
        const path = report().filterPath(form, location.origin + surface.path);
        if (path) void open(path, {reuse: false}).catch(error => notice(error.message));
    }

    function bindInputs(surface) {
        const page = surface.doc;
        page.addEventListener("click", event => {
            const target = event.target;
            const link = target.closest?.("a[href]");
            if (target.closest?.("[data-field-report-refresh]")) {
                const button = target.closest("button");
                if (button.disabled) return;
                button.disabled = true;
                void refresh(surface, true).catch(error => notice(error.message)).finally(() => { button.disabled = false; });
            } else if (target.closest?.("[data-cr-report-print]")) {
                void report().open(surface.path, {documentOnly: true, print: true}).catch(error => notice(error.message));
            } else if (target.closest?.('.dispatcher-shift-slot button[value="end_shift"]')) {
                hide();
                mainBoard()?.querySelector('.dispatcher-shift-slot button[value="end_shift"]')?.click();
            } else if (link && !link.hasAttribute("data-cr-tv")) {
                event.preventDefault();
                const u = new URL(link.href);
                if (u.origin !== location.origin) return;
                if (u.pathname === root) {
                    if (u.hash === "#rasstanovka") win.CopperTabletPlanningEntry?.select?.();
                    else returnToBoard();
                } else if (routes.has(u.pathname)) {
                    const reuse = !!link.closest(".dispatcher-nav");
                    void open(u.pathname + u.search, {reuse}).catch(error => notice(error.message));
                } else if (report().handles(u.href)) {
                    void report().open(u.href).catch(error => notice(error.message));
                }
            }
        }, true);
        page.addEventListener("submit", event => {
            event.preventDefault();
            if (surface === active) submit(surface, event.target);
        }, true);
        page.addEventListener("change", event => {
            if (surface === active && event.target.form?.hasAttribute("data-auto-filter-form"))
                submit(surface, event.target.form);
        });
        page.addEventListener("focusout", requestRefresh);
        page.addEventListener("pointerdown", () => { surface.pressed = true; }, true);
        for (const type of ["pointerup", "pointercancel"]) page.addEventListener(type, () => {
            surface.pressed = false;
            surface.busyUntil = performance.now() + 650;
            requestRefresh();
        }, true);
        page.addEventListener("scroll", () => { surface.busyUntil = performance.now() + 650; requestRefresh(); },
            {capture: true, passive: true});
    }

    win.CopperTabletReportTabs = {accepts, open, hide, showNotice};
    // The local archive handles board links on document capture.
    win.addEventListener("click", event => {
        if (!active?.sharedHeader) return;
        if (event.target.closest?.('.dispatcher-topbar .dispatcher-shift-slot button[value="end_shift"]')) {
            hide();
            return;
        }
        const link = event.target.closest?.(".dispatcher-topbar .dispatcher-nav > a[href]");
        if (!link || link.hasAttribute("data-cr-tv")) return;
        const address = new URL(link.href);
        if (address.origin === location.origin && address.pathname === root && !address.hash) {
            event.preventDefault();
            event.stopImmediatePropagation();
            returnToBoard();
        }
    }, true);
    const check = () => { void readLedger().catch(() => {}); };
    win.addEventListener("fieldledgerchange", check);
    win.addEventListener("fieldtransportchange", event => {
        if (event.detail?.connected) requestRefresh();
    });
    win.addEventListener("online", () => { if (active) active.checkedVersion = -1; check(); requestRefresh(); });
    win.addEventListener("pagehide", reset);
    doc.addEventListener("visibilitychange", () => { if (!doc.hidden) check(); });
    new MutationObserver(updateHeadingSoon).observe(doc.body, {
        childList: true, subtree: true, characterData: true, attributes: true,
        attributeFilter: ["src", "class", "title", "disabled"]
    });
    check();
})(window, document);
