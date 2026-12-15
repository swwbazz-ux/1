(function () {
    const form = document.querySelector("[data-extension-upload]");
    if (!form || typeof form.requestSubmit !== "function") return;
    const input = form.querySelector('input[type="file"]');
    const submit = form.querySelector("[data-preview-submit]");
    const progress = form.querySelector("[data-preview-progress]");
    submit.hidden = true;
    form.querySelector("[data-preview-hint]").hidden = false;

    input.addEventListener("change", function () {
        if (input.files.length) form.requestSubmit();
    });
    form.addEventListener("submit", function () {
        progress.textContent = "Проверяем файл…";
    });
    window.addEventListener("pageshow", function (event) {
        if (event.persisted) {
            input.value = "";
            progress.textContent = "";
        }
    });
}());

(function () {
    const page = document.querySelector(".extension-page");
    if (!page?.querySelector("[data-ext-add]")) return;
    const find = selector => page.querySelector(selector);
    const all = selector => [...page.querySelectorAll(selector)];
    const normalize = s => s.trim().toLowerCase().replaceAll("ё", "е");
    let filter = location.hash === "#off-watch" ? "away" : "all";
    let row, action, saving = false, lookup, lookupTimer;

    function applyFilter() {
        if (!find("[data-ext-query]")) return;
        const words = normalize(find("[data-ext-query]").value).split(/\s+/);
        let count = 0;
        for (const button of all("[data-ext-filter]")) button.setAttribute("aria-pressed", String(button.dataset.extFilter === filter));
        for (const item of all(".ext-row")) {
            const data = item.dataset;
            const key = normalize(data.name + " " + data.number);
            item.hidden = (filter === "all" ? data.status === "removed" : !data.flags.split(" ").includes(filter)) || !words.every(word => key.includes(word));
            if (!item.hidden) count++;
        }
        find("[data-ext-empty]").hidden = count > 0;
    }

    function cancelLookup() {
        clearTimeout(lookupTimer);
        lookup?.abort();
    }

    function closeEditor() {
        cancelLookup();
        find("dialog[open]")?.close();
    }

    function syncChoice() {
        const editor = find("#ext-editor");
        const stays = editor.elements.choice.value === "stay";
        const confirm = stays && row.dataset.choice !== "stay";
        const needsBedRelease = !stays && !editor.elements.choice.disabled && row.dataset.bed &&
            row.dataset.choice !== editor.elements.choice.value;
        const leave = needsBedRelease && row.querySelector("[data-extension-leave]");
        const hint = find("[data-ext-bed-hint]");
        hint.hidden = !needsBedRelease;
        hint.textContent = leave ? "Койка уже назначена. Если человек уезжает, нажмите «На межвахту». Если решение пока неизвестно, сначала освободите койку на карте." :
            "Сначала проверьте назначение койки и решение о заезде на карте.";
        find("[data-ext-send-home]").hidden = !leave;
        find("[data-ext-submit]").hidden = Boolean(needsBedRelease) || (action === "edit_extension" && editor.elements.choice.disabled);
        find("[data-ext-end]").hidden = !stays;
        editor.elements.end.disabled = !stays;
        find("[data-ext-confirm]").hidden = !confirm;
        editor.elements.confirmed.required = confirm && !find("[data-ext-controls]").hidden;
    }

    function openEditor(item, mode) {
        row = item;
        action = mode;
        const data = item.dataset;
        const editor = find("#ext-editor");
        editor.reset();
        const edit = mode === "edit_extension";
        const cancel = mode === "cancel_extension";
        const restore = mode === "restore_extension";
        const remove = mode === "remove_extension";
        const recover = mode === "recover_extension";
        find("#ext-title").textContent = edit ? "Изменить продление" : cancel ? "Отправить на межвахту?" :
            restore ? "Вернуть с межвахты?" : remove ? "Удалить из списка?" :
            recover ? "Вернуть в список?" : "Вернуть строку?";
        find("[data-ext-person]").textContent = data.name + (data.number ? " · Таб. № " + data.number : "");
        find("[data-ext-source]").textContent = data.source && (edit || !data.employee || item.hasAttribute("data-duplicate")) ? "Excel · " + data.source : "";
        const note = find("[data-ext-reason]");
        note.textContent = remove ? [
            "Строку можно будет вернуть из «Удалённых».",
            data.status === "off_watch" && "Статус «На межвахте» сохранится.",
            data.bed && "Койка " + data.bed + " останется за сотрудником.",
            data.bed && item.querySelector("[data-extension-leave]") && "Если сотрудник уезжает, выберите «На межвахту».",
        ].filter(Boolean).join(" ") : recover ? "Строка вернётся в список. Решение о заезде и койка сохранятся." : cancel ? [
            "Продление в плане отменится.", data.bed && "В плане освободится койка " + data.bed + ".",
            find("#extension-dates").getAttribute("action").includes("active=") && "Фактический выезд оформляется отдельно на карте.",
            item.hasAttribute("data-arriving") && "Человек также есть в списке заезда. Проверьте, что он уезжает.",
            "Действующее расселение сохранится.",
        ].filter(Boolean).join(" ") : restore ? "Отметка о межвахте снимется. Койка автоматически не назначается." :
            !edit ? "Строка снова будет участвовать в проверке повторов." :
            [data.hint, data.status === "review" || !item.hasAttribute("data-editable") ? data.reason : "", data.bed].filter(Boolean).join(" ");
        note.hidden = !note.textContent;
        editor.querySelector('[role="alert"]').hidden = true;
        const controls = find("[data-ext-controls]");
        controls.hidden = !edit || !item.hasAttribute("data-editable");
        editor.elements.choice.value = data.choice;
        editor.elements.end.value = item.querySelector("input[type=date]")?.value || data.end;
        editor.elements.choice.disabled = controls.hidden;
        syncChoice();
        editor.elements.end.disabled ||= controls.hidden;
        const link = find("[data-ext-link]");
        link.hidden = !edit || !item.hasAttribute("data-linkable");
        link.open = !link.hidden && !data.employee;
        find("[data-ext-matches]").replaceChildren();
        find("[data-ext-apply-link]").disabled = true;
        find("[data-ext-ignore]").hidden = !edit || !item.hasAttribute("data-duplicate");
        const submit = find("[data-ext-submit]");
        submit.classList.toggle("extension-leave", cancel || remove);
        submit.textContent = remove ? "Удалить из списка" : recover ? "Вернуть в список" :
            cancel ? "Отправить на межвахту" : restore ? "Вернуть с межвахты" : edit ? "Сохранить" : "Вернуть строку";
        find("[data-ext-dialog]").showModal();
        (link.open ? find("[data-ext-directory]") : cancel || remove ? find(".ext-dialog-actions [data-ext-close]") : edit && !controls.hidden ? editor.elements.choice : submit).focus();
    }

    async function readResponse(response) {
        if (response.redirected) throw new Error("Сессия истекла. Войдите заново.");
        const result = await response.json().catch(() => null);
        if (!response.ok) {
            if (result?.error) throw new Error(result.error);
            if ([401, 403].includes(response.status)) throw new Error("Нет доступа к расселению. Войдите заново.");
            if ([404, 409].includes(response.status)) throw new Error("Вахта изменилась. Откройте список заново с карты.");
            throw new Error("Сервер не смог обработать запрос. Обновите список перед повтором.");
        }
        if (!result) throw new Error("Не удалось проверить ответ сервера. Обновите список.");
        return result;
    }

    function searchDirectory(input) {
        cancelLookup();
        const form = input.form;
        const adding = form.id === "ext-add-form";
        const list = form.querySelector("[data-ext-matches]");
        form.querySelector(adding ? "button[type=submit]" : "[data-ext-apply-link]").disabled = true;
        form.querySelector('[role=alert]').hidden = true;
        list.textContent = "";
        if (input.value.trim().length < 2) return;
        const url = new URL(form.dataset.search, location.origin);
        url.searchParams.set("q", input.value.trim());
        const controller = lookup = new AbortController();
        list.textContent = "Ищем…";
        lookupTimer = setTimeout(async () => {
            try {
                const result = await readResponse(await fetch(url, {signal: controller.signal, cache: "no-store"}));
                if (controller.signal.aborted || !form.closest("dialog[open]")) return;
                if (!Array.isArray(result.results)) throw new Error("Не удалось прочитать справочник. Обновите список.");
                list.textContent = result.results.length ? "" : "Совпадений нет. Проверьте фамилию или номер.";
                for (const person of result.results) {
                    const label = document.createElement("label");
                    const radio = document.createElement("input");
                    radio.type = "radio";
                    radio.name = adding ? "employee" : "linked_employee";
                    radio.value = person.id.split(":")[1];
                    const hint = person.can_pick ? "" : person.pick_reason || "Проверьте статус сотрудника на карте.";
                    radio.disabled = Boolean(hint);
                    const description = document.createElement("span");
                    description.textContent = [person.name, person.personnel_number && "№ " + person.personnel_number].filter(Boolean).join(" · ");
                    if (person.position_label) {
                        const job = document.createElement("small");
                        job.textContent = person.position_label;
                        description.append(job);
                    }
                    if (hint) {
                        const note = document.createElement("strong");
                        note.textContent = hint;
                        description.append(note);
                    }
                    label.append(radio, description);
                    list.append(label);
                }
            } catch (failure) {
                if (!controller.signal.aborted) list.textContent = failure instanceof TypeError ?
                    "Нет связи со справочником. Проверьте подключение и повторите поиск." : failure.message;
            }
        }, 220);
    }

    async function save(mode) {
        if (saving) return;
        const dates = find("#extension-dates");
        const bulk = mode === "save_extension_dates";
        const quick = mode === "full_watch_extension";
        const adding = mode === "add_extension";
        const form = bulk ? dates : find(adding ? "#ext-add-form" : "#ext-editor");
        const data = new FormData(dates);
        const pending = new Map();
        for (const input of all(".ext-row input[type=date]")) {
            if (input.value) pending.set(input.name, input.value);
            if (!bulk || !input.value) data.delete(input.name);
        }
        if (adding && !form.querySelector('input[name="employee"]:checked:enabled')) return;
        let target = bulk || adding ? "" : row.dataset.index;
        if (!bulk) {
            if (!quick) for (const [k,v] of new FormData(form)) data.set(k, v);
            if (!adding) {
                data.set("index", target);
                data.set("employee", row.dataset.employee);
            }
            data.set("action", mode);
        }
        const error = quick ? find("[data-ext-error]") : form.querySelector('[role="alert"]');
        error.hidden = true;
        saving = true;
        cancelLookup();
        const panel = find("#preparation-extensions");
        panel.inert = true;
        try {
            const response = await fetch(dates.getAttribute("action"), {
                method: "POST", body: data, headers: {"X-Requested-With": "XMLHttpRequest"},
            });
            const result = await readResponse(response);
            const next = new DOMParser().parseFromString(result.html, "text/html").querySelector("#preparation-extensions");
            if (!next) throw new Error("Обновите список, чтобы проверить результат.");
            if (adding) {
                filter = "all";
                target = next.querySelector('.ext-row[data-employee="' + data.get("employee") + '"]:not([data-status="ignored"])')?.dataset.index;
            } else {
                next.querySelector("[data-ext-query]").value = find("[data-ext-query]").value;
            }
            if (!bulk) for (const input of next.querySelectorAll(".ext-row input[type=date]")) {
                if (input.closest(".ext-row").dataset.index !== target) input.value = pending.get(input.name) || "";
            }
            closeEditor();
            panel.replaceWith(next);
            applyFilter();
            find("#extension-dates").hidden = !all(".ext-row input[type=date]").some(input => input.value);
            const notice = find("[data-extension-notice]");
            notice.textContent = quick ? row.dataset.name + " · по " + find(".ext-list").dataset.watchEnd + " включительно" : result.message;
            notice.hidden = false;
            setTimeout(() => { notice.hidden = true; }, 3500);
            const updated = target && find('.ext-row[data-index="' + target + '"]');
            if (updated?.hidden) {
                find('[data-ext-filter][aria-pressed="true"]')?.focus({preventScroll:true});
            } else if (updated) {
                updated.classList.add("ext-updated");
                updated.querySelector("button")?.focus({preventScroll:true});
                updated.scrollIntoView({block:"nearest"});
            }
        } catch (failure) {
            error.textContent = failure instanceof TypeError || failure instanceof SyntaxError ?
                "Не удалось проверить результат. Обновите список." : failure.message;
            if (quick) {
                row.after(error);
                error.scrollIntoView({block:"nearest"});
            }
            error.hidden = false;
        } finally {
            panel.inert = false;
            saving = false;
        }
    }

    page.addEventListener("cancel", event => {
        if (saving) event.preventDefault();
        else cancelLookup();
    }, true);
    page.addEventListener("input", event => {
        if (event.target.matches("[data-ext-query]")) applyFilter();
        if (event.target.matches("[data-ext-directory]")) searchDirectory(event.target);
        if (event.target.matches(".ext-row input[type=date]")) find("#extension-dates").hidden = !all(".ext-row input[type=date]").some(input => input.value);
    });
    page.addEventListener("change", event => {
        if (event.target.name === "choice") syncChoice();
        if (event.target.name === "employee") find("#ext-add-form button[type=submit]").disabled = false;
        if (event.target.name === "linked_employee") find("[data-ext-apply-link]").disabled = false;
    });
    page.addEventListener("submit", event => {
        if (!event.target.matches("#extension-dates, #ext-editor, #ext-add-form")) return;
        event.preventDefault();
        if (event.target.id === "ext-add-form") save("add_extension");
        else if (event.target.id === "extension-dates") save("save_extension_dates");
        else if (!find("[data-ext-submit]").hidden && !event.target.querySelector("[data-ext-directory]:focus")) save(action);
    });
    page.addEventListener("click", event => {
        const button = event.target.closest("button");
        if (!button || saving) return;
        if (button.matches("[data-ext-filter], [data-ext-reset]")) {
            filter = button.dataset.extFilter || "all";
            if (button.hasAttribute("data-ext-reset")) find("[data-ext-query]").value = "";
            applyFilter();
        }
        if (button.matches("[data-ext-add]")) {
            const notice = find("[data-extension-notice]");
            if (notice) notice.hidden = true;
            const form = find("#ext-add-form");
            form.reset();
            form.querySelector("[data-ext-matches]").replaceChildren();
            form.querySelector("button[type=submit]").disabled = true;
            form.querySelector("[role=alert]").hidden = true;
            find("[data-ext-add-dialog]").showModal();
            const input = form.querySelector("[data-ext-directory]");
            input.value = find("[data-ext-query]")?.value || "";
            searchDirectory(input);
        }
        if (button.matches("[data-ext-watch]")) button.form.elements.end.value = button.dataset.extWatch;
        if (button.matches("[data-ext-close]")) closeEditor();
        if (button.matches("[data-ext-send-home]")) {
            closeEditor();
            openEditor(row, "cancel_extension");
        }
        if (button.matches("[data-ext-apply-link]")) save("link_extension");
        if (button.matches("[data-ext-ignore]")) save("ignore_extension");
        const item = button.closest(".ext-row");
        if (item && button.matches("[data-ext-full]")) {
            row = item;
            save("full_watch_extension");
            return;
        }
        if (item) openEditor(item, button.matches("[data-ext-remove]") ? "remove_extension" :
            button.matches("[data-ext-recover]") ? "recover_extension" :
            button.matches("[data-extension-leave]") ? "cancel_extension" :
            button.matches("[data-ext-restore]") ? "restore_extension" : button.matches("[data-ext-unignore]") ? "unignore_extension" : "edit_extension");
    });
    applyFilter();
}());
