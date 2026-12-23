(() => {
    "use strict";

    const panel = document.querySelector("[data-history]");
    if (!panel) return;
    const message = document.querySelector(".history-message");
    const action = message.querySelector("[data-action]");
    const report = () => panel.querySelector(".crew-history");
    let pending, timer;

    function clearMessage() {
        clearTimeout(timer);
        action.onclick = null;
        message.hidden = true;
    }
    function inform(text, label, callback) {
        clearMessage();
        message.querySelector("span").textContent = text;
        action.hidden = !callback;
        action.textContent = label || "";
        if (callback) action.onclick = () => { clearMessage(); callback(); };
        message.hidden = false;
        if (!callback) timer = setTimeout(clearMessage, 5200);
    }
    message.querySelector("[data-dismiss]").onclick = clearMessage;

    function pageUrl(day, edition) {
        const url = new URL(location.pathname, location.origin);
        url.searchParams.set("date", day);
        if (edition) url.searchParams.set("at", edition);
        return url;
    }

    async function show(url, focus, back = false) {
        pending?.abort();
        const controller = new AbortController();
        pending = controller;
        const old = report().dataset;
        panel.setAttribute("aria-busy", "true");
        clearMessage();
        const request = new URL(url);
        request.searchParams.set("format", "fragment");
        const timeout = setTimeout(() => controller.abort(), 20000);
        try {
            const response = await fetch(request, {cache: "no-store", signal: controller.signal});
            if (!response.ok || response.redirected) throw Error();
            const fragment = document.createElement("template");
            fragment.innerHTML = await response.text();
            if (pending !== controller) return;
            const next = fragment.content.firstElementChild;
            if (!next?.matches(".crew-history") || next.dataset.viewer !== panel.dataset.access
                    || next.dataset.date !== url.searchParams.get("date")
                    || next.dataset.edition !== (url.searchParams.get("at") || "")) throw Error();
            panel.replaceChildren(fragment.content);
            if (!back && url.href !== location.href) history.pushState(null, "", url);
            if (focus) {
                const control = panel.querySelector(focus);
                (control?.matches("[aria-disabled]") || !control ? panel.querySelector("input") : control)
                    .focus({preventScroll: true});
            }
        } catch {
            if (pending !== controller) return;
            panel.querySelector("input").value = old.date;
            const select = panel.querySelector("select");
            if (select) select.value = old.edition;
            if (back) history.replaceState(null, "", pageUrl(old.date, old.edition));
            inform("Не удалось открыть отчёт. Осталась прежняя дата.", "Повторить", () => show(url, focus));
        } finally {
            clearTimeout(timeout);
            if (pending === controller) {
                pending = null;
                panel.removeAttribute("aria-busy");
            }
        }
    }

    window.addEventListener("popstate", () => {
        const params = new URLSearchParams(location.search);
        show(pageUrl(params.get("date") || panel.querySelector("input").max, params.get("at")), null, true);
    });
    panel.addEventListener("change", ({target}) => {
        if (target.name === "date" && target.value && target.validity.valid) {
            show(pageUrl(target.value), "input");
        } else if (target.name === "at") {
            show(pageUrl(report().dataset.date, target.value), "select");
        }
    });
    panel.addEventListener("submit", event => {
        event.preventDefault();
        const day = panel.querySelector("input").value;
        show(pageUrl(day, day === report().dataset.date ? report().dataset.edition : ""), "input");
    });

    function source() {
        const button = panel.querySelector("[data-max]");
        if (pending || !button) return null;
        const {date, version} = report().dataset;
        return {id: date, version, url: button.dataset.max, access: panel.dataset.access};
    }
    function retry() {
        const {date, edition} = report().dataset;
        show(pageUrl(date, edition));
    }
    async function download(link) {
        const original = report();
        try {
            const response = await fetch(link.href, {cache: "no-store", signal: AbortSignal.timeout?.(30000)});
            if (response.status === 409) {
                if (original === report() && !pending) inform("Расстановка изменилась.", "Обновить отчёт", retry);
                return;
            }
            if (!response.ok || response.redirected ||
                    !response.headers.get("content-type")?.includes("spreadsheetml")) throw Error();
            const data = await response.blob();
            if (original !== report() || pending) return;
            const save = document.createElement("a");
            save.download = decodeURIComponent(response.headers.get("content-disposition")
                ?.split("filename*=UTF-8''")[1] || "Расстановка.xlsx");
            save.href = URL.createObjectURL(data);
            save.click();
            setTimeout(() => URL.revokeObjectURL(save.href), 30000);
        } catch {
            if (original === report() && !pending) inform("Не удалось скачать Excel.", "Обновить отчёт", retry);
        }
    }
    panel.addEventListener("click", async event => {
        const control = event.target.closest("a[href],button");
        if (!control || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (control.matches("a:not([data-excel])")) {
            show(new URL(control.href), control.hasAttribute("data-next") ? "[data-next]" : "[data-previous]");
            return;
        }
        if (pending || control.hasAttribute("aria-busy") || !panel.querySelector("input").reportValidity()) return;
        if (panel.querySelector("input").value !== report().dataset.date) {
            show(pageUrl(panel.querySelector("input").value), "input");
            return;
        }
        if (control.hasAttribute("data-print")) {
            window.print();
            return;
        }
        clearMessage();
        control.setAttribute("aria-busy", "true");
        try {
            if (control.hasAttribute("data-excel")) await download(control);
            if (control.hasAttribute("data-max")) {
                const original = source();
                await window.deputyCrewImage(original, source,
                    (text, failed) => {
                        if (control.isConnected && !pending) inform(text, "Обновить отчёт", failed ? retry : null);
                    },
                    (text, options) => {
                        if (control.isConnected && !pending) inform(text, options.actionLabel, options.action);
                    });
            }
        } catch {
            inform("Не удалось подготовить отчёт.", "Обновить отчёт", retry);
        } finally {
            control.removeAttribute("aria-busy");
        }
    });

    // Measure the real rows at A4 width, including wrapped names and repairs.
    // A larger font is possible on dense lists if short pairs share one line.
    window.addEventListener("beforeprint", () => {
        const table = panel.querySelector("table");
        if (!table) return;
        const rows = [...table.tBodies[0].rows];
        table.setAttribute("data-paper", "");
        table.querySelector("[data-split]")?.removeAttribute("data-split");
        const page = 275 * 96 / 25.4; // printable 281 mm, less rounding allowance
        for (let size = 12; size >= 6; size -= .5) {
            table.style.setProperty("--paper-font", size + "pt");
            table.style.setProperty("--paper-pad", ".5pt");
            table.toggleAttribute("data-inline", size <= 10.5);
            const available = page - table.tHead.getBoundingClientRect().height;
            const bottom = [0];
            for (const row of rows) bottom.push(bottom.at(-1) + row.getBoundingClientRect().height);
            const total = bottom.at(-1);
            let split = rows.length;
            if (total > available) {
                for (let i = 1; i < rows.length; i++) {
                    if (Math.abs(total / 2 - bottom[i]) < Math.abs(total / 2 - bottom[split])) split = i;
                }
            }
            const peak = Math.max(bottom[split], total - bottom[split]);
            if (peak > available && size > 6) continue;
            const spare = Math.max(0, available - peak);
            const pad = Math.min(4, .65 + spare / (2 * Math.max(split, rows.length - split)));
            table.style.setProperty("--paper-pad", pad + "px");
            rows[split]?.setAttribute("data-split", "");
            break;
        }
    });
    window.addEventListener("afterprint", () => {
        panel.querySelector("[data-paper]")?.removeAttribute("data-paper");
    });
})();
