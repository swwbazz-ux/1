/* Снимок самой таблицы. Геометрия, переносы, шрифт и цвет берутся из бланка.
 * В буфер не попадают панели пульта, масштаб просмотра и границы прокрутки. */
(() => {
    "use strict";
    const page = document.querySelector(".dispatcher-shift-report-page.gd-max");
    if (!page) return;

    const copy = page.querySelector("[data-max-copy]");
    const download = page.querySelector("[data-max-download]");
    const note = page.querySelector("#max-note");
    const zoom = page.querySelector("[data-max-zoom]");
    const status = page.querySelector("[data-max-status]");
    const cut = page.querySelector("[name=cut]");
    const sheet = () => page.querySelector(".gd-max-sheet");
    const view = () => page.querySelector(".gd-max-view");
    const key = "dispatcher-hourly-max:" + note.dataset.noteKey;
    let busy = false;
    let scroll = {left: 0, top: 0};
    let timer;

    function announce(message, error = false) {
        clearTimeout(timer);
        status.textContent = message;
        status.toggleAttribute("data-error", error);
        if (!error) timer = setTimeout(() => { status.textContent = ""; }, 4500);
    }

    function syncActions() {
        const disabled = busy || !sheet().hasAttribute("data-ready");
        copy.disabled = disabled;
        download.disabled = disabled;
    }

    function layout() {
        const form = sheet();
        const viewport = view();
        const width = form.offsetWidth;
        if (!width || !viewport.clientWidth) return;
        const expanded = zoom.getAttribute("aria-pressed") === "true";
        const screenScale = page.getBoundingClientRect().width / page.offsetWidth;
        const scale = expanded
            ? Math.max(1.35, 1 / screenScale)
            : Math.min(1.1, viewport.clientWidth / width, Math.max(.85, viewport.clientHeight / form.offsetHeight));
        form.style.transform = "scale(" + scale + ")";
        const box = form.parentElement;
        box.style.width = Math.ceil(width * scale) + "px";
        box.style.height = Math.ceil(form.offsetHeight * scale) + "px";
        zoom.textContent = expanded ? "Уместить" : "Увеличить";
    }

    function refresh() {
        sheet().querySelector(".common").textContent = note.value;
        cut.value = sheet().dataset.cut;
        syncActions();
        layout();
        view().scrollTo(scroll);
    }

    // Без явной даты и смены фоновый запрос после пересменки мог подставить
    // новую смену под оставшееся в редакторе примечание от предыдущей.
    const url = new URL(location.href);
    for (const [name, value] of new FormData(cut.form)) url.searchParams.set(name, value);
    if (url.href !== location.href) history.replaceState(history.state, "", url);
    try { note.value = sessionStorage.getItem(key) || ""; } catch (_) { /* Частный режим */ }
    note.addEventListener("input", () => {
        sheet().querySelector(".common").textContent = note.value;
        layout();
        try { sessionStorage.setItem(key, note.value); } catch (_) { /* Текст остаётся в поле */ }
    });
    zoom.addEventListener("click", () => {
        zoom.setAttribute("aria-pressed", String(zoom.getAttribute("aria-pressed") !== "true"));
        layout();
    });
    page.addEventListener("scroll", event => {
        if (event.target.matches(".gd-max-view")) {
            scroll = {left: event.target.scrollLeft, top: event.target.scrollTop};
        }
    }, true);
    page.addEventListener("hourly-max:updated", refresh);
    new ResizeObserver(layout).observe(page.querySelector(".dispatcher-analytics-board"));
    document.fonts.ready.then(layout);
    refresh();

    // Вне масштабированного пульта метрики шрифтов одинаковы на всех экранах.
    function image(form) {
        const originalSize = form.cloneNode(true);
        originalSize.setAttribute("aria-hidden", "true");
        originalSize.style.cssText = "position:fixed;left:0;top:0;visibility:hidden;transform:none";
        document.body.append(originalSize);
        try {
            return renderPng(originalSize);
        } finally {
            originalSize.remove();
        }
    }

    function renderPng(form) {
        const bounds = form.getBoundingClientRect();
        const width = form.offsetWidth;
        const height = form.offsetHeight;
        if (!bounds.width || !height) throw new Error("Пустой бланк");
        // До двойной плотности. Для длинного парка оставляем запас памяти под PNG.
        const density = Math.min(2, 16000 / height, Math.sqrt(16000000 / (width * height)));
        const canvas = document.createElement("canvas");
        canvas.width = Math.ceil(width * density);
        canvas.height = Math.ceil(height * density);
        const ctx = canvas.getContext("2d", {alpha: false});
        ctx.fillStyle = "#fff";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.scale(canvas.width / width, canvas.height / height);

        // Сначала заливаем строки, затем рисуем границы отдельных ячеек.
        for (const element of form.querySelectorAll(".first-line, .ticks, .first-line > *, .ticks > *, tr, th, td")) {
            const rect = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            const x = rect.left - bounds.left, y = rect.top - bounds.top;
            const w = rect.width, h = rect.height;
            if (element.tagName === "TR") {
                ctx.fillStyle = style.backgroundColor;
                ctx.fillRect(x, y, w, h);
                continue;
            }
            const top = parseFloat(style.borderTopWidth);
            const bottom = parseFloat(style.borderBottomWidth);
            const left = parseFloat(style.borderLeftWidth);
            const right = parseFloat(style.borderRightWidth);
            ctx.fillStyle = style.borderTopColor;
            if (top) ctx.fillRect(x, y, w, top);
            ctx.fillStyle = style.borderBottomColor;
            if (bottom) ctx.fillRect(x, y + h - bottom, w, bottom);
            ctx.fillStyle = style.borderLeftColor;
            if (left) ctx.fillRect(x, y, left, h);
            ctx.fillStyle = style.borderRightColor;
            if (right) ctx.fillRect(x + w - right, y, right, h);
        }

        // Range возвращает координаты текста даже в невидимой части прокрутки.
        // Многострочные причины делим по реальным переносам в браузере.
        const walker = document.createTreeWalker(form, NodeFilter.SHOW_TEXT);
        const range = document.createRange();
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            if (!node.data.trim()) continue;
            const css = getComputedStyle(node.parentElement);
            ctx.font = [css.fontStyle, css.fontWeight, css.fontSize, css.fontFamily].join(" ");
            ctx.fillStyle = css.color;
            const metrics = ctx.measureText("Ау");
            const baseline = (metrics.fontBoundingBoxAscent - metrics.fontBoundingBoxDescent) / 2
                || parseFloat(css.fontSize) * .34;
            let start = 0;
            while (start < node.length) {
                range.setStart(node, start);
                let end = node.length;
                range.setEnd(node, end);
                if (range.getClientRects().length > 1) {
                    let lo = start + 1, hi = end;
                    while (lo < hi) {
                        const mid = Math.ceil((lo + hi) / 2);
                        range.setEnd(node, mid);
                        if (range.getClientRects().length > 1) hi = mid - 1;
                        else lo = mid;
                    }
                    end = lo;
                }
                const part = node.data.slice(start, end);
                if (part.trim()) {
                    range.setStart(node, start + part.length - part.trimStart().length);
                    range.setEnd(node, start + part.trimEnd().length);
                    const rect = range.getBoundingClientRect();
                    const text = part.trim().replace(/\s+/g, " ");
                    ctx.fillText(text, rect.left - bounds.left,
                        rect.top - bounds.top + rect.height / 2 + baseline, rect.width + 1);
                }
                start = end;
            }
        }
        return new Promise((resolve, reject) => {
            canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error("PNG")), "image/png");
        });
    }

    async function exportSheet(toClipboard) {
        if (busy || !sheet().hasAttribute("data-ready")) return;
        busy = true;
        syncActions();
        try {
            const form = sheet();
            if (toClipboard) {
                if (!navigator.clipboard?.write || !window.ClipboardItem) {
                    announce("Копирование недоступно. Скачайте PNG и прикрепите в MAX.", true);
                    return;
                }
                // Clipboard.write нужен в самом клике, до первого await в Safari.
                await navigator.clipboard.write([new ClipboardItem({"image/png": image(form)})]);
                announce("Таблица скопирована. Вставьте в MAX.");
            } else {
                const url = URL.createObjectURL(await image(form));
                const link = document.createElement("a");
                link.href = url;
                link.download = form.dataset.file + ".png";
                link.click();
                setTimeout(() => URL.revokeObjectURL(url), 30000);
                announce("PNG подготовлен");
            }
        } catch (_) {
            announce(toClipboard
                ? "Не удалось скопировать. Разрешите доступ к буферу или скачайте PNG."
                : "Не удалось создать PNG. Повторите попытку.", true);
        } finally {
            busy = false;
            syncActions();
        }
    }

    copy.addEventListener("click", () => exportSheet(true));
    download.addEventListener("click", () => exportSheet(false));
})();
