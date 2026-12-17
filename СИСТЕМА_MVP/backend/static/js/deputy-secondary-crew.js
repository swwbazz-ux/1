// The list covers the selected watch, independently of the visible machine tab.
window.deputySecondaryCrew = function (ui, reveal, blocked) {
    const opener = ui.root.querySelector("[data-open-secondary]");
    const dialog = document.getElementById("deputy-secondary");
    if (!opener || !dialog) return;
    const filters = dialog.querySelector(".deputy-newcomer-filters");
    const groups = filters.querySelectorAll("[data-kind]");
    const shift = filters.querySelector("[data-secondary-shift]");
    const download = filters.querySelector("[data-secondary-download]");
    const copy = filters.querySelector("[data-secondary-copy]");
    const copied = copy.querySelector("[data-secondary-copied]");
    const columns = Array.from(dialog.querySelectorAll("[data-secondary-column]"));
    const manual = dialog.querySelector(".deputy-secondary-manual");
    const field = manual.querySelector("textarea");
    const notice = dialog.querySelector('[role="status"]');
    const retry = dialog.querySelector("[data-secondary-retry]");
    const list = dialog.querySelector(".deputy-newcomer-list");
    const rows = dialog.querySelector("[data-secondary-rows]");
    let request, source, seats, kind, copyTimer;
    let visible = [];
    let copyVersion = 0;

    function resetCopy() {
        copyVersion++;
        clearTimeout(copyTimer);
        copy.disabled = !columns.some(column => column.checked);
        copy.classList.remove("is-copied");
        copied.textContent = "";
        manual.hidden = true;
        field.value = "";
    }

    for (const column of columns) column.addEventListener("change", resetCopy);
    copy.addEventListener("click", async () => {
        if (!dialog.open || !visible.length || copy.disabled) return;
        resetCopy();
        const version = copyVersion;
        const keys = columns.filter(column => column.checked).map(column => column.value);
        const lines = visible.map(row => keys
            .map(key => (row[key] || "").trim().replace(/\s+/g, " "))
            .filter(Boolean).join(" · ")
        ).filter(Boolean);
        if (!lines.length) return;
        const text = lines.join("\n");
        try {
            await navigator.clipboard.writeText(text);
        } catch {
            if (version !== copyVersion || !dialog.open) return;
            manual.hidden = false;
            field.rows = Math.min(lines.length, 5);
            field.value = text;
            field.focus();
            field.select();
            field.scrollTop = 0;
            return;
        }
        if (version !== copyVersion || !dialog.open) return;
        copied.textContent = "Скопировано · " + lines.length;
        copy.classList.add("is-copied");
        copyTimer = setTimeout(resetCopy, 2200);
    });

    function render() {
        const selected = seats.filter(row => shift.value === "all" || row.shift === shift.value);
        const inGroup = key => selected.filter(row => key === "all" || row.kind === key);
        for (const button of groups) {
            button.setAttribute("aria-pressed", String(button.dataset.kind === kind));
            button.querySelector("strong").textContent = inGroup(button.dataset.kind).length;
        }
        resetCopy();
        visible = inGroup(kind);
        rows.replaceChildren();
        for (const row of visible) {
            const button = document.createElement("button");
            button.type = "button";
            button.className = "deputy-newcomer-line";
            button.dataset.roleReadonlySafe = "";
            button.dataset.crewKind = row.kind;
            button.title = "Показать в расстановке";
            const name = document.createElement("strong");
            name.textContent = row.full_name;
            const label = document.createElement("span");
            label.className = "deputy-crew-label";
            label.textContent = row.label;
            const machine = document.createElement("span");
            machine.textContent = row.machine;
            const duty = document.createElement("span");
            duty.dataset.shift = row.shift;
            duty.textContent = row.shift_label;
            button.append(name, label, machine, duty);
            button.addEventListener("click", () => {
                dialog.close();
                reveal(row, row, true);
            });
            rows.append(button);
        }
        list.scrollTop = 0;
        list.hidden = download.hidden = copy.hidden = !rows.childElementCount;
        notice.hidden = !list.hidden;
        notice.textContent = !list.hidden ? "" : seats.length
            ? "По этому фильтру назначений нет."
            : "В этой вахте пока нет назначенных стажёров и помощников.";
        const url = new URL(source, location.origin);
        url.searchParams.set("format", "xlsx");
        url.searchParams.set("kind", kind);
        url.searchParams.set("shift", shift.value);
        download.href = url.href;
    }

    async function load() {
        rows.replaceChildren();
        filters.hidden = list.hidden = retry.hidden = true;
        notice.hidden = false;
        if (blocked()) {
            notice.textContent = "Завершите выбор места или дождитесь сохранения расстановки.";
            return;
        }
        source = ui.secondaryUrl();
        if (!source) {
            notice.textContent = "На выбранную дату нет расстановки.";
            return;
        }
        notice.textContent = "Проверяем все виды техники…";
        const controller = new AbortController();
        request = controller;
        try {
            const response = await fetch(source, {signal: controller.signal, credentials: "same-origin", cache: "no-store"});
            if (!response.ok) throw Error();
            const result = await response.json();
            if (controller.signal.aborted || !dialog.open) return;
            if (String(result.access_id) !== ui.accessId || source !== ui.secondaryUrl()) throw Error();
            seats = result.rows;
            shift.value = kind = "all";
            render();
            filters.hidden = false;
            // Keep the filters under the pointer when the result shrinks.
            dialog.style.height = dialog.offsetHeight + "px";
        } catch {
            if (controller.signal.aborted || !dialog.open) return;
            notice.textContent = "Не удалось получить список. Проверьте связь и выбранную вахту.";
            retry.hidden = false;
        }
    }

    for (const button of groups) button.addEventListener("click", () => {
        kind = button.dataset.kind;
        render();
    });
    shift.addEventListener("change", render);
    dialog.querySelector("[data-secondary-close]").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => {
        request?.abort();
        visible = [];
        resetCopy();
    });
    retry.addEventListener("click", load);
    opener.addEventListener("click", () => {
        dialog.style.height = "";
        dialog.showModal();
        load();
    });
};
