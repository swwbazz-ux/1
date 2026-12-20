(() => {
    "use strict";
    const slot = document.querySelector("[data-asu-drop]");
    if (!slot) return;
    const input = slot.elements.workbook;
    const pick = slot.querySelector("[data-asu-pick]");
    const result = slot.querySelector("[data-asu-result]");
    const open = slot.querySelector("[data-asu-open]");
    const status = slot.querySelector("[data-asu-status]");
    const dialog = document.querySelector("[data-asu-dialog]");
    const select = dialog.querySelector("[data-asu-sheets]");
    const table = dialog.querySelector("table");
    let sheets = [];

    function showSheet() {
        const sheet = sheets[select.selectedIndex];
        const header = document.createElement("tr");
        for (const name of ["№", ...sheet.columns]) {
            const cell = document.createElement("th");
            cell.scope = "col";
            cell.textContent = name;
            header.append(cell);
        }
        table.tHead.replaceChildren(header);
        const body = table.tBodies[0];
        body.replaceChildren();
        for (const row of sheet.rows) {
            const line = body.insertRow();
            const number = document.createElement("th");
            number.scope = "row";
            number.textContent = row.number;
            line.append(number);
            for (const value of row.values) line.insertCell().textContent = value;
        }
        table.parentElement.scrollTo(0, 0);
        dialog.querySelector("[data-asu-summary]").textContent =
            "Показано строк: " + sheet.rows.length + " из " + sheet.row_count +
            "  ·  Столбцов: " + sheet.columns.length + " из " + sheet.column_count;
    }

    function showPreview() {
        showSheet();
        dialog.showModal();
    }

    function clearResult() {
        sheets = [];
        select.replaceChildren();
        table.tHead.replaceChildren();
        table.tBodies[0].replaceChildren();
        slot.querySelector("[data-asu-name]").textContent = "";
        dialog.querySelector("[data-asu-name]").textContent = "";
        status.textContent = "";
        result.hidden = true;
        pick.hidden = false;
        pick.focus();
    }

    async function readFiles(files) {
        if (slot.getAttribute("aria-busy") === "true" || dialog.open || !files.length) return;
        const file = files[0];
        if (files.length !== 1) {
            status.textContent = "Выберите один файл Excel.";
            return;
        }
        if (!/\.xlsx$/i.test(file.name)) {
            status.textContent = "Сохраните выгрузку в Excel как .xlsx и выберите её снова.";
            return;
        }
        if (!file.size || file.size > Number(slot.dataset.maxBytes)) {
            status.textContent = "Выберите непустой файл .xlsx размером до 10 МБ.";
            return;
        }
        const data = new FormData(slot);
        data.set("workbook", file);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 30000);
        slot.setAttribute("aria-busy", "true");
        slot.querySelectorAll("button").forEach(button => { button.disabled = true; });
        status.textContent = "Проверяем файл…";
        try {
            const response = await fetch(slot.action, {
                method: "POST", body: data, cache: "no-store", credentials: "same-origin",
                redirect: "error", signal: controller.signal,
            });
            if (response.status === 413) {
                status.textContent = "Файл слишком большой для загрузки. Выгрузите более короткий период.";
                return;
            }
            if (response.status === 403) {
                status.textContent = "Проверьте вход в приложение диспетчера.";
                return;
            }
            const payload = await response.json();
            if (!response.ok || !payload.sheets?.length) {
                status.textContent = payload.error || "Не удалось прочитать выгрузку.";
                return;
            }
            sheets = payload.sheets;
            select.replaceChildren(...sheets.map((sheet, i) => new Option(sheet.name, i)));
            slot.querySelector("[data-asu-name]").textContent = file.name;
            dialog.querySelector("[data-asu-name]").textContent = file.name;
            slot.querySelector("[data-asu-count]").textContent =
                "Листов с данными: " + sheets.length + "  ·  Заполненных строк: " +
                sheets.reduce((sum, sheet) => sum + sheet.row_count, 0);
            status.textContent = "";
            pick.hidden = true;
            result.hidden = false;
            showPreview();
        } catch (error) {
            status.textContent = error.name === "AbortError"
                ? "Проверка заняла больше 30 секунд. Уменьшите период выгрузки."
                : "Не удалось проверить файл. Проверьте соединение и повторите.";
        } finally {
            clearTimeout(timer);
            slot.removeAttribute("aria-busy");
            slot.querySelectorAll("button").forEach(button => { button.disabled = false; });
        }
    }

    pick.addEventListener("click", () => input.click());
    slot.querySelector("[data-asu-replace]").addEventListener("click", () => input.click());
    input.addEventListener("change", () => {
        readFiles(input.files);
        input.value = "";
    });
    open.addEventListener("click", showPreview);
    slot.querySelector("[data-asu-clear]").addEventListener("click", clearResult);
    dialog.querySelector("[data-asu-close]").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", () => open.focus());
    select.addEventListener("change", showSheet);

    // Даже при промахе мимо ячейки браузер не должен открыть Excel поверх пульта.
    document.addEventListener("dragover", event => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        const over = slot.contains(event.target) && !slot.hasAttribute("aria-busy") && !dialog.open;
        slot.classList.toggle("is-over", over);
        event.dataTransfer.dropEffect = over ? "copy" : "none";
    });
    slot.addEventListener("dragleave", event => {
        if (!slot.contains(event.relatedTarget)) slot.classList.remove("is-over");
    });
    document.addEventListener("drop", event => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        slot.classList.remove("is-over");
        if (slot.contains(event.target)) readFiles(event.dataTransfer.files);
    });
})();
