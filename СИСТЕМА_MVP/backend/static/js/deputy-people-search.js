/* One compact directory per search session. Only the selected equipment tab is loaded. */
window.deputyPeopleSearch = function (ui) {
    const input = ui.input;
    const panel = document.getElementById("deputy-search-results");
    const status = panel.querySelector("[data-search-status]");
    const announcement = input.parentElement.querySelector("[data-search-announcement]");
    const choices = panel.querySelector("[data-search-choices]");
    let request = null;
    let fetchedAt = 0;
    let generation = 0;
    let timer;
    let target = null;
    let choosing = false;
    let revealed = null;
    let alternatives = [];
    let quickSearchOrigin = null;

    // The directory highlights a match at the start of a name or a hyphenated part.
    function nameMatch(name, query) {
        if (!query) return null;
        const words = Array.from(name.matchAll(/[^\s-]+/gu));
        const parts = query.split(/[\s-]+/u).filter(Boolean).sort((a, b) => b.length - a.length);
        const ranges = [];
        for (const part of parts) {
            const word = words.find(item => !ranges.some(range => range.start === item.index)
                && ui.normalize(item[0]).startsWith(part));
            if (!word) return null;
            ranges.push({start: word.index, length: Math.min(part.length, word[0].length)});
        }
        return ranges.length ? ranges.sort((a, b) => a.start - b.start) : null;
    }

    function highlight(node, query) {
        const name = node.textContent;
        const ranges = nameMatch(name, query);
        if (!ranges) return;
        const content = document.createDocumentFragment();
        let offset = 0;
        for (const range of ranges) {
            content.append(name.slice(offset, range.start));
            const mark = document.createElement("mark");
            mark.className = "employee-search-highlight";
            offset = range.start + range.length;
            mark.textContent = name.slice(range.start, offset);
            content.append(mark);
        }
        content.append(name.slice(offset));
        node.replaceChildren(content);
    }

    function hidePanel() {
        choices.replaceChildren();
        panel.hidden = true;
    }

    function clear(clearInput) {
        generation++;
        clearTimeout(timer);
        if (choosing) ui.cancelNavigation();
        choosing = false;
        target = revealed = request = null;
        alternatives = [];
        quickSearchOrigin = null;
        hidePanel();
        if (announcement) announcement.textContent = "";
        if (clearInput) input.value = "";
    }

    function description(hit) {
        const place = hit.place;
        const parts = place.offEquipment ? ["Без техники", place.offEquipment] : [ui.categoryLabel(place.role)];
        if (place.equipment) {
            const shift = ui.phone?.active ? (place.shift === "day" ? "День" : "Ночь")
                : (place.shift === "day" ? "1-я смена" : "2-я смена");
            parts.push("№ " + place.number, shift);
            if (place.position === "secondary") parts.push(place.role === "excavator_operator" ? "Помощник машиниста" : "Стажёр");
        } else if (place.chooseCategory) return ["Выберите технику", ...hit.person.choice_roles.map(ui.categoryLabel),
            hit.person.personnel_number && "Таб. " + hit.person.personnel_number].filter(Boolean).join(" · ");
        else if (!place.offEquipment) parts.push("Свободен");
        if (hit.person.personnel_number) parts.push("Таб. " + hit.person.personnel_number);
        return parts.join(" · ");
    }

    function message(text) {
        status.textContent = text;
        choices.replaceChildren();
        panel.hidden = false;
    }

    async function select(hit, ticket) {
        if (ticket !== generation) return;
        if (ui.busy()) {
            message("Дождитесь сохранения расстановки и повторите поиск.");
            return;
        }
        if (hit.place.offEquipment) {
            hidePanel();
            window.location.assign(ui.offEquipmentUrl(hit.person));
            return;
        }
        target = hit;
        choosing = true;
        hidePanel();
        if (hit.place.role !== ui.role()) {
            const ok = await ui.navigate(hit.place.role);
            if (ticket !== generation) return;
            if (!ok) {
                choosing = false;
                target = null;
                message("Не удалось открыть вкладку. Повторите поиск.");
                return;
            }
        }
        ui.render();
        let node = ui.findBadge(hit);
        if (!node && !ui.isSnapshot()) {
            await ui.navigate(hit.place.role);
            if (ticket !== generation) return;
            node = ui.findBadge(hit);
        }
        choosing = false;
        if (!node) {
            target = request = null;
            ui.render();
            message("Состав изменился. Повторите поиск по фамилии.");
            return;
        }
        if (node !== revealed) node.scrollIntoView({block: "nearest", inline: "nearest"});
        revealed = node;
        if (announcement) announcement.textContent = hit.person.full_name + ". " + description(hit);
    }

    function show(hits, ticket) {
        alternatives = hits;
        if (hits.length === 1) return select(hits[0], ticket);
        ui.render();
        if (!hits.length && ui.hasLocalMatches()) return hidePanel();
        message(hits.length ? new Set(hits.map(hit => hit.person.id)).size + " найдено" : "Совпадений нет");
        const query = ui.query();
        for (const hit of hits) {
            const button = document.createElement("a");
            button.href = hit.place.offEquipment ? ui.offEquipmentUrl(hit.person) : ui.categoryUrl(hit.place.role);
            button.setAttribute("data-role-readonly-safe", "");
            const name = document.createElement("strong");
            name.textContent = hit.person.full_name;
            highlight(name, query);
            const location = document.createElement("small");
            location.textContent = description(hit);
            button.append(name, location);
            window.renderNewcomer?.(button, hit.person.newcomer);
            button.addEventListener("click", event => {
                if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                select(hit, ticket);
                if (!hit.place.offEquipment && !ui.phone?.active) input.focus({preventScroll: true});
            });
            choices.appendChild(button);
        }
    }

    function freePlace(person) {
        if (person.off_equipment) return {offEquipment: person.off_equipment};
        const roles = person.choice_roles?.length ? person.choice_roles : person.roles;
        if (person.choice_roles?.length > 1 && !roles.includes(ui.role())) {
            return {role: ui.role(), chooseCategory: true};
        }
        return {role: roles.includes(ui.role()) ? ui.role() : roles[0]};
    }

    async function search(ticket, query) {
        try {
            if (!request || Date.now() - fetchedAt > 30000) {
                fetchedAt = Date.now();
                request = ui.load();
            }
            const people = await request;
            if (ticket !== generation) return;
            const hits = [];
            for (const person of people) {
                if (!nameMatch(person.full_name, query)) continue;
                const places = person.places.length ? person.places :
                    [freePlace(person)];
                for (const place of places) hits.push({person, place});
            }
            hits.sort((a, b) => a.person.full_name.localeCompare(b.person.full_name, "ru") ||
                a.person.id - b.person.id || description(a).localeCompare(description(b), "ru", {numeric: true}));
            await show(hits, ticket);
        } catch (error) {
            if (ticket !== generation) return;
            request = target = null;
            ui.render();
            message("Поиск по всем вкладкам недоступен. Повторите поиск.");
        }
    }

    function update() {
        const query = ui.query();
        const ticket = ++generation;
        const hadTarget = Boolean(target);
        clearTimeout(timer);
        if (choosing) ui.cancelNavigation();
        choosing = false;
        target = revealed = null;
        alternatives = [];
        if (announcement) announcement.textContent = "";
        if (!query || !/\p{L}/u.test(query)) {
            hidePanel();
            request = null;
            ui.render();
            return;
        }
        if (hadTarget) ui.render();
        if (request) search(ticket, query);
        else {
            message("Ищу сотрудников…");
            timer = setTimeout(() => search(ticket, query), 150);
        }
    }

    input.addEventListener("input", update);
    function reopen() {
        if (panel.hidden && alternatives.length > 1 && !choosing) {
            target = revealed = null;
            show(alternatives, generation);
        }
    }
    input.addEventListener("click", () => {
        quickSearchOrigin = null;
        reopen();
    });
    document.addEventListener("focusin", event => {
        if (event.target !== input && !choices.contains(event.target)) quickSearchOrigin = null;
    });

    document.addEventListener("keydown", event => {
        const source = event.target;
        if (event.defaultPrevented || event.ctrlKey || event.altKey || event.metaKey || event.isComposing
            || !/^[0-9\p{L}]$/u.test(event.key) || ui.quickSearchBlocked()
            || !(source instanceof HTMLElement) || source.isContentEditable
            || source.closest('input, textarea, select, [role="textbox"], [role="combobox"], [role="listbox"], [role="menu"]')
            || (!ui.root.contains(source) && source !== document.body && source !== document.documentElement)
            || document.querySelector("dialog[open]")) return;

        event.preventDefault();
        quickSearchOrigin = source;
        input.focus();
        input.value = event.key;
        input.setSelectionRange(input.value.length, input.value.length);
        input.dispatchEvent(new Event("input", {bubbles: true}));
    });

    function handleKeys(event) {
        if (event.isComposing) return;
        if (event.key === "Escape" && (input.value || quickSearchOrigin)) {
            const origin = quickSearchOrigin;
            event.preventDefault();
            clear(true);
            ui.render();
            if (origin) {
                input.blur();
                if (origin.isConnected) origin.focus({preventScroll: true});
            } else input.focus({preventScroll: true});
            return;
        }
        if (event.key === "ArrowDown" && event.target === input) reopen();
        if (!choices.childElementCount) return;
        const buttons = Array.from(choices.children);
        const index = buttons.indexOf(document.activeElement);
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            const next = event.key === "ArrowDown" ? index + 1 : index <= 0 ? buttons.length - 1 : index - 1;
            buttons[next % buttons.length].focus();
        } else if (event.key === "Enter" && index === -1) {
            event.preventDefault();
            buttons[0].focus();
        }
    }
    input.addEventListener("keydown", handleKeys);
    choices.addEventListener("keydown", handleKeys);
    function reveal(person, place, showName = false, previousQuery = "") {
        clear(true);
        if (showName || !place?.equipment) input.value = previousQuery || person.full_name;
        return select({person, place: place || freePlace(person)}, generation);
    }

    window.deputySecondaryCrew?.(ui, reveal, () => choosing || ui.quickSearchBlocked());

    const opener = ui.root.querySelector("[data-open-newcomers]");
    const dialog = document.getElementById("deputy-newcomers");
    if (opener && dialog) {
        const filters = dialog.querySelector(".deputy-newcomer-filters");
        const stages = filters.querySelectorAll("[data-stage]");
        const groups = filters.querySelectorAll("[data-group]");
        const notice = dialog.querySelector("[role=status]");
        const retry = dialog.querySelector("[data-newcomer-retry]");
        const list = dialog.querySelector(".deputy-newcomer-list");
        const rows = dialog.querySelector("[data-newcomer-rows]");
        let byStage;
        let loadId = 0;

        function rowFor(person, place) {
            const row = document.createElement("button");
            row.type = "button";
            row.className = "deputy-newcomer-line";
            row.dataset.assignment = person.newcomer_group;
            row.setAttribute("data-role-readonly-safe", "");
            const name = document.createElement("strong");
            name.textContent = person.full_name;
            if (person.personnel_number) {
                const number = document.createElement("small");
                number.textContent = "Таб. " + person.personnel_number;
                name.append(number);
            }
            if (person.extension_until) {
                const extension = document.createElement("small");
                extension.className = "deputy-extension-badge";
                extension.textContent = "На продлении до " + person.extension_until;
                name.append(extension);
            }
            const badge = document.createElement("span");
            window.renderNewcomer(badge, person.newcomer);
            const machine = document.createElement("span");
            machine.className = "deputy-newcomer-duty";
            let detail;
            if (place) {
                machine.textContent = ui.categoryLabel(place.role) + (place.number ? " · № " + place.number : "");
                if (place.position === "secondary") detail = place.role === "excavator_operator" ? "Помощник машиниста" : "Стажёр";
            } else if (person.is_reserve) {
                machine.textContent = person.off_equipment;
                detail = person.position_label;
            } else if (person.needs_specialization) {
                machine.textContent = "Уточнить специализацию";
                detail = person.position_label;
            } else if (person.newcomer_group === "waiting") {
                machine.textContent = person.off_equipment || "Ожидает назначения";
                detail = person.roles.map(ui.categoryLabel).join(" · ");
            } else {
                machine.textContent = person.assignment_blocked ? person.off_equipment : "Вне категорий техники";
                detail = person.position_label || "Должность не указана";
            }
            if (detail) {
                const note = document.createElement("small");
                note.textContent = detail;
                machine.append(note);
            }
            const shift = document.createElement("span");
            const code = place ? place.shift : person.off_equipment_shift;
            shift.dataset.shift = code || "";
            shift.textContent = person.is_reserve && !place ? "" :
                code === "day" ? "День" : code === "night" ? "Ночь" : "Не указана";
            row.append(name, badge, machine, shift);
            row.addEventListener("click", () => {
                dialog.close();
                if (!ui.phone?.active) input.focus({preventScroll: true});
                reveal(person, place, true);
            });
            return row;
        }

        function renderGroup(stage, selected = "") {
            stages.forEach(button => {
                button.setAttribute("aria-pressed", String(stage === button.dataset.stage));
                button.querySelector("strong").textContent = byStage[button.dataset.stage].length;
            });
            rows.replaceChildren();
            for (const button of groups) {
                const group = button.dataset.group;
                const people = byStage[stage].filter(person => person.newcomer_group === group);
                button.setAttribute("aria-pressed", String(selected === group));
                button.querySelector("strong").textContent = people.length;
                if (group === "other") {
                    // A suspended driver is unavailable, not a different profession.
                    const blocked = people.filter(person => person.assignment_blocked).length;
                    const label = button.querySelector("span");
                    label.textContent = blocked ? "Вне подбора" : "Другие профессии";
                    if (blocked) {
                        const split = document.createElement("small");
                        const status = document.createElement("span");
                        status.textContent = "По статусу " + blocked;
                        split.append("По профессии " + (people.length - blocked), status);
                        label.append(split);
                    }
                }
                if (selected && selected !== group) continue;
                for (const person of people) {
                    // Count each employee once, even when both shifts are shown.
                    for (const place of person.places.length ? person.places : [null]) rows.append(rowFor(person, place));
                }
            }
            list.scrollTop = 0;
            list.hidden = !rows.childElementCount;
            notice.hidden = !list.hidden;
            notice.textContent = list.hidden ? (byStage.all.length ? "В этой группе нет сотрудников." :
                "В этой вахте нет новеньких и сотрудников на первой вахте.") : "";
        }

        async function loadNewcomers() {
            const id = ++loadId;
            rows.replaceChildren();
            retry.hidden = filters.hidden = list.hidden = true;
            notice.hidden = false;
            notice.textContent = "Проверяем все виды техники…";
            try {
                // Read the selected watch afresh, including edits made since the last search.
                const people = await ui.load();
                if (!dialog.open || id !== loadId) return;
                const all = people.filter(person => person.newcomer)
                    .sort((a, b) => a.full_name.localeCompare(b.full_name, "ru") || a.id - b.id);
                byStage = {all, new: [], first: []};
                for (const person of all) {
                    byStage[person.newcomer === "Первая вахта" ? "first" : "new"].push(person);
                }
                renderGroup("all");
                filters.hidden = false;
                // Keep the filters under the pointer when the result shrinks to one row.
                dialog.style.height = dialog.offsetHeight + "px";
            } catch {
                if (!dialog.open || id !== loadId) return;
                notice.textContent = "Не удалось загрузить расстановку. Проверьте связь и повторите.";
                retry.hidden = false;
            }
        }

        stages.forEach(button => button.addEventListener("click", () => renderGroup(button.dataset.stage)));
        groups.forEach(button => button.addEventListener("click", () => {
            const stage = filters.querySelector('[data-stage][aria-pressed="true"]').dataset.stage;
            renderGroup(stage, button.getAttribute("aria-pressed") === "true" ? "" : button.dataset.group);
        }));
        dialog.querySelector("[data-newcomer-close]").addEventListener("click", () => dialog.close());
        retry.addEventListener("click", loadNewcomers);
        opener.addEventListener("click", () => {
            dialog.style.height = "";
            dialog.showModal();
            if (choosing || ui.quickSearchBlocked()) {
                notice.hidden = false;
                filters.hidden = list.hidden = retry.hidden = true;
                notice.textContent = "Завершите выбор места или дождитесь сохранения расстановки.";
                return;
            }
            loadNewcomers();
        });
    }

    return {target: () => target, matches: nameMatch, highlight, clear, reveal};
};
