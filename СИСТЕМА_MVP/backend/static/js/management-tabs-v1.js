(function () {
    "use strict";

    const headerSelector = "[data-management-workplace-header]";
    const tabSelector = "[data-management-tab]";
    const activeSelector = tabSelector + '[aria-current="page"]';
    const styleSelector = "link[data-management-tab-style]";
    const scriptSelector = "script[data-management-tab-script]";
    const exportSelector = "[data-management-tab-export]";
    const queryFormSelector = "form[data-management-query]";
    const queryLinkSelector = "a[data-management-query-link]";
    let tabLifetime = new AbortController();

    function updateHeader(header, fresh) {
        const links = new Map(Array.from(fresh.querySelectorAll(tabSelector), link =>
            [link.dataset.managementTab, link]));
        for (const link of header.querySelectorAll(tabSelector)) {
            const next = links.get(link.dataset.managementTab);
            const active = next.hasAttribute("aria-current");
            link.href = next.href;
            link.classList.toggle("is-active", active);
            if (active) link.setAttribute("aria-current", "page");
            else link.removeAttribute("aria-current");
        }
        const excel = header.querySelector(exportSelector);
        const nextExcel = fresh.querySelector(exportSelector);
        if (excel.tagName === nextExcel.tagName) copyAttributes(excel, nextExcel);
        else excel.replaceWith(nextExcel);
        header.querySelector("[data-management-overview-date]").textContent =
            fresh.querySelector("[data-management-overview-date]").textContent;
    }

    function copyAttributes(element, fresh) {
        for (const name of element.getAttributeNames()) {
            if (!fresh.hasAttribute(name)) element.removeAttribute(name);
        }
        for (const {name, value} of fresh.attributes) element.setAttribute(name, value);
    }

    function prepareStyles(page, signal) {
        const current = new Map(Array.from(document.querySelectorAll(styleSelector), link => [link.href, link]));
        const added = [];
        const ready = [];
        for (const source of page.querySelectorAll(styleSelector)) {
            if (current.delete(source.href)) continue;
            const link = document.importNode(source, false);
            link.media = "not all";
            ready.push(new Promise((resolve, reject) => {
                link.onload = resolve;
                link.onerror = reject;
                signal.addEventListener("abort", reject, {once: true});
            }));
            document.head.append(link);
            added.push({link, media: source.media});
        }
        return {
            ready: Promise.all(ready),
            commit() {
                for (const link of current.values()) link.remove();
                for (const {link, media} of added) link.media = media;
            },
            discard() {
                for (const {link} of added) link.remove();
            },
        };
    }

    async function runTabScripts(page) {
        for (const source of page.querySelectorAll(scriptSelector)) {
            const script = document.createElement("script");
            if (source.src) {
                try {
                    await new Promise((resolve, reject) => {
                        script.onload = resolve;
                        script.onerror = reject;
                        script.src = source.src;
                        document.head.append(script);
                    });
                } finally {
                    script.remove();
                }
            } else {
                script.textContent = source.textContent;
                document.body.append(script);
                script.remove();
            }
        }
    }

    function init() {
        const header = document.querySelector(headerSelector);
        if (!header) return;
        const board = header.parentElement;
        const main = header.closest("main");
        const status = header.querySelector("[data-management-tab-status]");
        const pageClasses = body => [...body.classList].filter(name => name.endsWith("-screen"));
        const nav = header.querySelector(".dispatcher-subnav");
        const [previous, next] = header.querySelectorAll("[data-tab-step]");
        function updateSteps() {
            previous.disabled = nav.scrollLeft <= 1;
            next.disabled = nav.scrollLeft + nav.clientWidth >= nav.scrollWidth - 1;
        }
        function revealActive() {
            const active = nav.querySelector(activeSelector);
            if (!active) return;
            const bounds = nav.getBoundingClientRect();
            const link = active.getBoundingClientRect();
            if (link.left < bounds.left || link.right > bounds.right) {
                nav.scrollLeft += link.left - bounds.left - (bounds.width - link.width) / 2;
            }
            updateSteps();
        }
        function sizeNavigation() {
            previous.hidden = next.hidden = true;
            previous.hidden = next.hidden = nav.scrollWidth <= nav.clientWidth + 1;
            revealActive();
        }
        for (const step of [previous, next]) {
            step.addEventListener("click", () => {
                nav.scrollBy({left: Number(step.dataset.tabStep) * Math.max(100, nav.clientWidth - 100)});
            });
        }
        nav.addEventListener("scroll", updateSteps, {passive: true});
        window.addEventListener("resize", sizeNavigation);
        document.fonts.ready.then(sizeNavigation);
        sizeNavigation();

        let screenClasses = pageClasses(document.body);
        let renderedUrl = location.href;
        let pending;
        let activation = Promise.resolve();

        let submitting = false;
        let confirmed = null;
        function draftExists(except) {
            return [...board.querySelectorAll("[data-track-draft]")].some(form =>
                form !== except && (form.hasAttribute("data-draft-error") || [...form.elements].some(field => {
                    if (field.matches("input[type=checkbox],input[type=radio]")) return field.checked !== field.defaultChecked;
                    if (field.matches("select")) return [...field.options].some(option =>
                        option.defaultSelected && !option.selected);
                    return field.matches("textarea,input:not([type=hidden])") && field.value !== field.defaultValue;
                })));
        }
        window.addEventListener("beforeunload", event => {
            if (submitting || !draftExists()) return;
            event.preventDefault();
            event.returnValue = "";
        });
        window.addEventListener("pageshow", () => { submitting = false; });
        board.addEventListener("submit", event => {
            const form = event.target;
            if (form.method !== "post" || event.defaultPrevented) return;
            if (submitting || !navigator.onLine) {
                event.preventDefault();
                event.stopPropagation();
                if (!navigator.onLine) {
                    clearNotice();
                    status.textContent = "Нет связи. Данные не отправлены. Проверьте подключение и повторите.";
                    status.scrollIntoView({block: "nearest"});
                }
                return;
            }
            const button = event.submitter;
            let review = button?.dataset.review || form.dataset.review;
            if (form.elements.publish_summary?.checked) review = form.dataset.publishReview;
            if (draftExists(form)) {
                review = (review || "Продолжить?") + " Несохранённые изменения в другой форме будут потеряны.";
            }
            if (review && confirmed !== form) {
                event.preventDefault();
                event.stopPropagation();
                const data = new FormData(form);
                const message = review.replace(/\{(history_from|approved_end|duration)\}/g, (_, key) => {
                    const value = data.get(key);
                    if (!value) return _;
                    return key === "duration" ? value : value.split("-").reverse().join(".");
                });
                window.openAppConfirmDialog(message, () => {
                    if (!form.isConnected) return;
                    confirmed = form;
                    try { form.requestSubmit(button || undefined); }
                    finally { confirmed = null; }
                }, 0, button?.textContent.trim() || "Подтвердить");
                return;
            }
            submitting = true;
            pending?.abort();
            pending = null;
            clearNotice();
            main.removeAttribute("aria-busy");
            status.textContent = "Сохраняем…";
        }, true);

        function getTab(url) {
            const links = [...header.querySelectorAll(tabSelector)];
            return links.find(link => link.pathname === url.pathname) ||
                links.find(link => ["shift_history", "dispatcher_duty"].includes(link.dataset.managementTab)
                    && url.pathname.startsWith(link.pathname));
        }

        function replaceContent(page, freshHeader, destination, push) {
            const freshMain = freshHeader.closest("main");
            const freshBoard = freshHeader.parentElement;
            const isDay = main.classList.contains("dispatcher-day");
            const queryForm = board.querySelector(queryFormSelector);
            const keepPosition = queryForm && new URL(renderedUrl).pathname === destination.pathname &&
                freshBoard.querySelector(queryFormSelector);
            const focused = keepPosition && queryForm.contains(document.activeElement) ? document.activeElement : null;
            const focusLink = focused?.dataset.managementQueryLink;
            const scroll = {top: window.scrollY, left: window.scrollX};
            const mainScrollTop = main.scrollTop;
            for (const name of screenClasses) {
                if (!page.body.classList.contains(name)) document.body.classList.remove(name);
            }
            screenClasses = pageClasses(page.body);
            document.body.classList.add(...screenClasses);

            copyAttributes(main, freshMain);
            main.setAttribute("aria-busy", "true");
            copyAttributes(board, freshBoard);
            main.classList.toggle("dispatcher-day", isDay);
            main.classList.toggle("dispatcher-night", !isDay);

            // Keep the header, tab strip, theme control and connection indicator mounted.
            for (const node of [...board.childNodes]) {
                if (node !== header) node.remove();
            }
            header.after(...[...freshBoard.childNodes].filter(node => node !== freshHeader));
            for (const child of [...main.children]) {
                if (child !== board) child.remove();
            }
            board.after(...[...freshMain.children].filter(child => child !== freshBoard && child.tagName !== "SCRIPT"));
            updateHeader(header, freshHeader);
            sizeNavigation();
            document.title = page.title;
            if (push) {
                history.pushState({managementTab: true}, "", destination);
            } else if (location.href !== destination.href) {
                history.replaceState(history.state, "", destination);
            }
            renderedUrl = destination.href;
            if (keepPosition) {
                main.scrollTop = mainScrollTop;
                window.scrollTo({...scroll, behavior: "instant"});
                if (focused) {
                    const form = board.querySelector(queryFormSelector);
                    const link = focusLink && Array.from(form.querySelectorAll(queryLinkSelector))
                        .find(item => item.dataset.managementQueryLink === focusLink);
                    const field = form.elements.namedItem(focused.name);
                    (link || (field instanceof HTMLElement && field) || form.querySelector("input:not([type=hidden])"))?.focus({preventScroll: true});
                }
            } else {
                main.scrollTop = 0;
                window.scrollTo(0, 0);
            }
        }

        let dismissNotice;
        function clearNotice() {
            if (status.hasAttribute("popover") && status.matches(":popover-open")) status.hidePopover();
            status.removeAttribute("popover");
            status.removeAttribute("data-phase");
            status.replaceChildren();
            dismissNotice = null;
        }

        function showNotice(title, message, phase, dismiss, retry) {
            const heading = document.createElement("strong");
            heading.textContent = title;
            const detail = document.createElement("span");
            detail.textContent = message;
            const cancel = document.createElement("button");
            cancel.type = "button";
            cancel.textContent = phase === "loading" ? "Отменить" : "Закрыть";
            dismissNotice = dismiss;
            cancel.onclick = dismiss;
            const actions = document.createElement("span");
            if (retry) actions.append(retry);
            actions.append(cancel);
            status.dataset.phase = phase;
            status.replaceChildren(heading, detail, actions);
            if (status.showPopover) {
                status.setAttribute("popover", "manual");
                status.showPopover();
            }
            return detail;
        }

        document.addEventListener("keydown", event => {
            if (!dismissNotice || event.key !== "Escape" || event.defaultPrevented || event.isComposing ||
                event.repeat || [...document.querySelectorAll("dialog[open], [role=dialog], [aria-modal=true]")]
                    .some(dialog => dialog.getClientRects().length) ||
                event.target.closest("input,textarea,select,[contenteditable=true]")) return;
            event.preventDefault();
            dismissNotice();
        });

        async function navigate(url, push, sourceForm) {
            if (pending?.destination === url.href) return;
            pending?.abort();
            clearNotice();
            const request = new AbortController();
            request.destination = url.href;
            pending = request;
            const tab = getTab(url);
            const title = tab?.textContent.trim() || "Отчёт";
            const historyForm = sourceForm?.matches(".shift-history-filters") ? sourceForm : null;
            const localFilters = sourceForm?.querySelectorAll("[data-local-filter]");
            const queryChanged = () => {
                if (!historyForm && !localFilters?.length) return false;
                const current = new URLSearchParams(new FormData(sourceForm));
                // Local filters only change the presentation of the requested data.
                for (const field of localFilters) current.set(field.name, url.searchParams.get(field.name));
                return current.toString() !== url.search.slice(1);
            };
            const started = performance.now();
            const origin = document.activeElement;
            let timer;
            let styles;
            let committed = false;
            const timeout = window.setTimeout(() => request.abort(), 12000);
            main.setAttribute("aria-busy", "true");
            function dismiss() {
                if (pending && request !== pending) return;
                if (!committed && !push && location.href !== renderedUrl) {
                    history.pushState({managementTab: true}, "", renderedUrl);
                }
                if (!committed && pending === request) {
                    pending = null;
                    request.abort();
                    main.removeAttribute("aria-busy");
                }
                clearNotice();
                if (!committed && historyForm && !queryChanged()) historyForm.reset();
                if (origin?.isConnected) origin.focus({preventScroll: true});
            }
            const progress = window.setTimeout(() => {
                if (pending !== request || committed) return;
                const detail = showNotice(title, "Загружаем данные…", "loading", dismiss);
                const seconds = document.createElement("span");
                seconds.setAttribute("aria-hidden", "true");
                detail.append(seconds);
                timer = window.setInterval(() => {
                    seconds.textContent = " · " + Math.floor((performance.now() - started) / 1000) + " с";
                }, 1000);
            }, 200);
            try {
                const response = await fetch(url, {
                    credentials: "same-origin", cache: "no-store", signal: request.signal,
                    headers: {"Accept": "text/html"},
                });
                if (!response.ok) throw new Error("Management tab returned " + response.status);
                const page = new DOMParser().parseFromString(await response.text(), "text/html");
                request.signal.throwIfAborted();
                const destination = new URL(response.url || url.href);
                destination.hash = url.hash;

                const fresh = page.querySelector(headerSelector);
                const sameWorkspace = destination.origin === location.origin && fresh?.closest("main") &&
                    fresh.dataset.managementRole === header.dataset.managementRole &&
                    page.body.dataset.observerMode === document.body.dataset.observerMode &&
                    page.body.dataset.observerToken === document.body.dataset.observerToken &&
                    page.body.dataset.roleAccessActive === document.body.dataset.roleAccessActive &&
                    [...header.querySelectorAll(tabSelector)].map(link => link.dataset.managementTab).join() ===
                    [...fresh.querySelectorAll(tabSelector)].map(link => link.dataset.managementTab).join();
                if (!sameWorkspace) {
                    if (push) location.assign(url);
                    else location.replace(url);
                    return;
                }
                // Wait for the previous activation before attaching its successor's scripts.
                await activation;
                request.signal.throwIfAborted();
                styles = prepareStyles(page, request.signal);
                await styles.ready;
                request.signal.throwIfAborted();

                clearNotice();
                if (queryChanged()) return;
                if (localFilters?.length) {
                    const form = page.querySelector(queryFormSelector);
                    for (const field of localFilters) {
                        const next = form?.elements.namedItem(field.name);
                        if (next) next.value = field.value;
                    }
                }
                if (draftExists() && !window.confirm("Перейти в другой раздел и потерять несохранённые изменения?")) {
                    if (!push) history.pushState({managementTab: true}, "", renderedUrl);
                    return;
                }
                tabLifetime.abort();
                tabLifetime = new AbortController();
                // Non-live reports only need the persistent connection indicator.
                window.applyOperationalStateRefresh = () => ({applied: true});
                replaceContent(page, fresh, destination, push);
                styles.commit();
                committed = true;
                window.initAppConfirmForms?.();
                const scripts = runTabScripts(page).then(() => window.initAppAutoFilters?.());
                activation = scripts.catch(() => {});
                await scripts;
                if (destination.hash) {
                    document.getElementById(destination.hash.slice(1))?.scrollIntoView();
                }
            } catch (error) {
                if (request === pending) {
                    const retry = document.createElement("a");
                    retry.href = url.href;
                    retry.textContent = committed ? "Перезагрузить вкладку" : "Повторить";
                    if (!committed) {
                        retry.addEventListener("click", event => {
                            event.preventDefault();
                            if (queryChanged()) sourceForm.requestSubmit();
                            else navigate(url, push, sourceForm);
                        });
                    }
                    const reason = request.signal.aborted ? "Сервер долго отвечает." :
                        !navigator.onLine ? "Нет связи с сервером." : "Не удалось загрузить данные.";
                    showNotice(title, reason, "error", dismiss, retry);
                }
            } finally {
                window.clearTimeout(progress);
                window.clearInterval(timer);
                window.clearTimeout(timeout);
                if (!committed) styles?.discard();
                if (pending === request) {
                    pending = null;
                    main.removeAttribute("aria-busy");
                }
            }
        }

        history.replaceState({...history.state, managementTab: true}, "", location.href);
        header.addEventListener("click", event => {
            const link = event.target.closest(tabSelector);
            if (!link || link.origin !== location.origin || event.defaultPrevented || event.button !== 0 ||
                event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || link.target || link.download) return;
            if (draftExists()) return;
            event.preventDefault();
            if (link.href !== location.href || pending) navigate(new URL(link.href), true);
        });
        board.addEventListener("click", event => {
            const link = event.target.closest(queryLinkSelector);
            if (!link || link.origin !== location.origin || link.pathname !== location.pathname ||
                event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
                event.shiftKey || event.altKey || link.target || link.download) return;
            event.preventDefault();
            navigate(new URL(link.href), true);
        });
        board.addEventListener("submit", event => {
            const form = event.target;
            if (event.defaultPrevented || form.closest("dialog") || !form.matches(queryFormSelector) || form.method !== "get" || form.target) return;
            const url = new URL(form.action);
            if (url.origin !== location.origin || url.pathname !== location.pathname) return;
            url.search = new URLSearchParams(new FormData(form)).toString();
            event.preventDefault();
            navigate(url, true, form);
        });
        window.addEventListener("popstate", event => {
            const url = new URL(location.href);
            const tab = getTab(url);
            if (!tab || (tab === header.querySelector(activeSelector) &&
                (tab.dataset.managementTab === "registrations" || !event.state?.managementTab))) return;
            if (url.href !== renderedUrl || pending || !event.state?.managementTab) navigate(url, false);
        });
    }

    window.ManagementTabs = {
        get signal() { return tabLifetime.signal; },
        updateHeader,
    };
    document.addEventListener("DOMContentLoaded", init, {once: true});
})();
