// «Без техники» → «Резерв». Состав вахты, версии и допуски определяет сервер.
(() => {
    "use strict";

    const normalize = value => value.trim().toLocaleLowerCase("ru").replaceAll("ё", "е");
    const byName = (a, b) => a.name.localeCompare(b.name, "ru");

    function shortName(name) {
        const [surname, ...names] = name.trim().split(/\s+/);
        return [surname, names.slice(0, 2).map(part => part[0].toUpperCase() + ".").join("")].join(" ").trim();
    }

    function groups(people, reserved, query = "") {
        const terms = normalize(query).split(/\s+/);
        const result = new Map();
        for (const person of people) {
            if (person.reserved !== reserved) continue;
            const text = normalize(person.name + " " + person.profession);
            if (!terms.every(term => text.includes(term))) continue;
            if (!result.has(person.profession)) result.set(person.profession, []);
            result.get(person.profession).push(person);
        }
        for (const group of result.values()) group.sort(byName);
        return [...result].sort(([a], [b]) => a.localeCompare(b, "ru"));
    }

    function candidates(people, replacement) {
        const ids = new Set(replacement.candidates.map(String));
        return people.filter(person => person.reserved && !person.pending && ids.has(String(person.id))).sort(byName);
    }

    function requestBody(date, board, person, replacement) {
        const fields = new URLSearchParams({
            work_date: date, employee_id: person.id, expected_version: person.version,
            reserve_token: board.token, status: person.reserved ? "cleared" : "reserve"
        });
        if (replacement) {
            fields.set("status", "other_work");
            fields.set("replacement_id", replacement.id);
        }
        return fields;
    }

    function element(tag, text, className) {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    }

    function button(label, action, className) {
        const node = element("button", label, className);
        node.type = "button";
        node.addEventListener("click", action);
        return node;
    }

    function bind(root, refresh, previous) {
        const get = selector => root.querySelector(selector);
        const tabs = root.querySelectorAll("[data-reserve-tab]");
        const search = get("[data-reserve-search]");
        const list = get("[data-reserve-list]");
        const sheet = get("[data-reserve-sheet]");
        const note = get("[data-reserve-note]");
        const undo = get("[data-reserve-undo]");
        const reload = get("[data-reserve-refresh]");
        const preview = get("[data-reserve-preview]");
        const replace = get("[data-reserve-replace]");
        const max = get("[data-reserve-max]");
        const dialog = get("dialog");
        const rowTemplate = get("[data-reserve-person]");
        const date = root.dataset.date;
        const dateLabel = date.split("-").reverse().join(".");
        let board = JSON.parse(get("#deputy-reserve-data").textContent);
        let reserved = previous?.reserved ?? true;
        let lastMove = null;
        let dragging = null;

        function canEdit() {
            return board.editable && root.isConnected && !root.inert && !root.classList.contains("is-pending")
                && window.AppPwaContractGuard?.getState?.()?.locked === false && !window.isAppRoleReadonly?.();
        }

        function message(text, failed = false, reversible = null) {
            lastMove = reversible;
            note.hidden = !text;
            note.classList.toggle("is-error", failed);
            note.querySelector("span").textContent = text;
            undo.hidden = !lastMove;
            reload.hidden = !failed;
        }

        function showList(highlight) {
            const fragment = document.createDocumentFragment();
            for (const [profession, people] of groups(board.people, reserved, search.value)) {
                const section = element("section", "", "reserve-group");
                const heading = element("h4", profession);
                heading.append(element("span", people.length + " чел."));
                const rows = element("div");
                for (const person of people) {
                    const row = rowTemplate.content.firstElementChild.cloneNode(true);
                    row.dataset.employeeId = person.id;
                    row.classList.toggle("is-marked", person.id === highlight);
                    row.querySelector("[data-reserve-name]").textContent = person.name;
                    if (person.extension) {
                        const extension = row.querySelector(".reserve-extension");
                        extension.hidden = false;
                        extension.textContent = "Продление по " + person.extension;
                    }
                    const move = row.querySelector("[data-reserve-move]");
                    if (person.pending) {
                        move?.remove();
                        row.append(element("small", "В черновике", "reserve-pending"));
                    } else if (move && board.editable) {
                        row.draggable = true;
                        move.textContent = reserved ? "Убрать" : "В резерв";
                        if (reserved) {
                            move.className = "reserve-remove";
                            move.append(element("span", " из резерва"));
                        }
                        move.setAttribute("aria-label", move.textContent + " · " + person.name);
                        move.addEventListener("click", () => save(person));
                    } else {
                        move?.remove();
                    }
                    rows.append(row);
                }
                section.append(heading, rows);
                fragment.append(section);
            }
            if (!fragment.childElementCount) {
                const empty = element("div", "", "duty-empty");
                if (search.value.trim()) {
                    empty.append("Совпадений нет", button("Очистить поиск", () => {
                        search.value = "";
                        showList();
                        search.focus();
                    }));
                } else if (reserved) {
                    empty.append("В резерве никого нет", button("К свободным сотрудникам", () => switchTab(tabs[1])));
                } else {
                    empty.textContent = "Свободных сотрудников нет";
                }
                fragment.append(empty);
            }
            list.replaceChildren(fragment);
        }

        function showBoard(highlight) {
            get("[data-reserve-watch]").textContent = board.watch_name;
            const count = board.people.filter(person => person.reserved).length;
            tabs[0].querySelector("span").textContent = count;
            tabs[1].querySelector("span").textContent = board.people.length - count;
            if (replace) replace.hidden = !board.editable;
            // «Свободные» включает все профессии, их число не равно числу «Требует уточнения».
            const overview = root.closest("[data-duty-overview]");
            const total = board.status_cards.find(card => card.key === "all").count;
            for (const card of board.status_cards) {
                const metric = overview.querySelector('[data-duty-status="' + card.key + '"]');
                metric.querySelector(".duty-number").textContent = card.count;
                const track = metric.querySelector(".duty-track i");
                if (track) track.style.width = (total ? Math.round(card.count / total * 100) : 0) + "%";
            }
            showList(highlight);
        }

        function switchTab(tab) {
            reserved = tab.dataset.reserveTab === "reserve";
            for (const item of tabs) item.setAttribute("aria-pressed", String(item === tab));
            search.value = "";
            message("");
            showList();
            list.scrollTop = 0;
            tab.focus({preventScroll: true});
        }

        async function save(person, {reverting = false, replacement = null} = {}) {
            if (!canEdit() || !board.people.includes(person) || person.pending) return;
            if (replacement && (replacement.url || !candidates(board.people, replacement).includes(person))) return;
            const url = new URL(location.href);
            if (url.searchParams.get("status") !== "reserve" || url.searchParams.has("housing")) return;
            dialog.close();
            const returnFocus = replacement || list.contains(document.activeElement) || document.activeElement === undo;
            root.classList.add("is-pending");
            root.setAttribute("aria-busy", "true");
            root.inert = true;
            message("Сохраняем…");
            try {
                const response = await fetch(url, {
                    method: "POST", credentials: "same-origin", redirect: "error",
                    signal: AbortSignal.timeout?.(30000),
                    headers: {
                        "X-Reserve-Action": "1", "Accept": "application/json",
                        "X-CSRFToken": get('[name="csrfmiddlewaretoken"]').value
                    },
                    body: requestBody(date, board, person, replacement)
                });
                const data = await response.json();
                if (!root.isConnected) return;
                if (!response.ok || !data.ok) {
                    message(data.error || "Не удалось изменить резерв. Обновите список.", true);
                    return;
                }
                board = data.board;
                showBoard(reverting ? person.id : null);
                const name = shortName(person.name);
                if (replacement) {
                    message(name + " на подмене вместо " + shortName(replacement.name));
                } else if (reverting) {
                    message("Изменение отменено");
                } else {
                    const updated = board.people.find(item => item.id === person.id);
                    message(name + (person.reserved ? " возвращён в свободные" : " добавлен в резерв"),
                        false, board.editable && !updated?.pending && updated?.reserved === !person.reserved ? updated : null);
                }
            } catch {
                message("Не удалось подтвердить изменение. Обновите список перед повтором.", true);
            } finally {
                root.classList.remove("is-pending");
                root.setAttribute("aria-busy", "false");
                root.inert = false;
                if (returnFocus && root.isConnected) {
                    const next = lastMove ? undo : !reload.hidden ? reload :
                        replacement ? replace : get(".is-marked button") || search;
                    next.focus({preventScroll: true});
                }
            }
        }

        function setPreview(open) {
            get("[data-reserve-actions]").hidden = open;
            get("[data-reserve-exports]").hidden = !open;
            get("[data-reserve-toolbar]").hidden = open;
            sheet.hidden = !open;
            list.hidden = open;
            message("");
            const title = get("[data-reserve-title]");
            if (!open) {
                title.textContent = "Резерв вахты";
                preview.focus({preventScroll: true});
                return;
            }
            const body = sheet.querySelector("tbody");
            body.replaceChildren();
            let count = 0;
            for (const [profession, people] of groups(board.people, true)) {
                for (const person of people) {
                    const row = body.insertRow();
                    row.insertCell().textContent = ++count;
                    row.insertCell().textContent = shortName(person.name);
                    row.insertCell().textContent = profession;
                }
            }
            if (!count) {
                const empty = body.insertRow().insertCell();
                empty.colSpan = 3;
                empty.textContent = "В резерве никого нет";
            }
            title.textContent = "Резерв вахты · " + count;
            const excel = get("[data-reserve-excel]");
            excel.hidden = !count || !board.excel_url;
            if (!excel.hidden) excel.href = board.excel_url;
            max.hidden = !count || !board.max_url;
            get("[data-reserve-print]").disabled = !count;
            get("[data-reserve-back]").focus({preventScroll: true});
        }

        function imageSource() {
            if (sheet.hidden || root.inert || !root.isConnected) return null;
            return {id: "reserve", version: board.version, access: String(board.access_id), url: board.max_url};
        }

        max.addEventListener("click", async () => {
            max.disabled = true;
            message("Готовим список…");
            try {
                await window.deputyCrewImage(imageSource(), imageSource, (text, failed) => {
                    if (imageSource()) message(text, failed);
                }, (text, options) => {
                    if (!imageSource()) return;
                    message("");
                    const download = button(options.actionLabel, () => {
                        dialog.close();
                        options.action();
                    }, "reserve-primary");
                    ask(options.title, text, [], null, download);
                });
            } catch {
                message("Не удалось подготовить картинку. Повторите или скачайте Excel.", true);
            } finally {
                max.disabled = false;
            }
        });

        function ask(title, detail, choices, back, apply) {
            get("#reserve-question").textContent = title;
            get("[data-reserve-detail]").textContent = detail;
            get("[data-reserve-choices]").replaceChildren(...choices);
            const actions = get("[data-reserve-dialog-actions]");
            actions.replaceChildren();
            if (back) actions.append(button("Назад", back));
            actions.append(button("Отмена", () => dialog.close()));
            if (apply) actions.append(apply);
            if (!dialog.open) dialog.showModal();
            dialog.querySelector("button").focus();
            dialog.scrollTop = 0;
        }

        function choice(name, detail, action) {
            const item = button(name, action, "reserve-choice");
            if (detail) item.append(element("small", detail));
            return item;
        }

        const shiftLabel = shift => shift === "day" ? "День" : "Ночь";
        function chooseShift() {
            if (!canEdit()) return;
            if (!board.people.some(person => person.reserved && !person.pending)) {
                ask("Найти замену", "В резерве нет доступных сотрудников", [], null,
                    button("К свободным сотрудникам", () => {
                        dialog.close();
                        switchTab(tabs[1]);
                    }, "reserve-primary"));
                return;
            }
            const shifts = element("div", "", "reserve-shifts");
            for (const shift of ["day", "night"]) {
                shifts.append(button(shiftLabel(shift), () => chooseAbsent(shift)));
            }
            ask("В какую смену нужна замена?", dateLabel, [shifts]);
        }

        function chooseAbsent(shift) {
            const choices = board.replacements.filter(item => item.shift === shift).sort(byName).map(item =>
                choice(item.name, [item.profession, item.label].filter(Boolean).join(" · "), () => chooseWorker(item)));
            if (!choices.length) choices.push(element("p", "На эту смену нет назначений"));
            ask("Кого заменить?", shiftLabel(shift) + " · " + dateLabel, choices, chooseShift);
        }

        function chooseWorker(item) {
            const choices = candidates(board.people, item).map(person =>
                choice(person.name, person.profession, () => review(item, person)));
            if (!choices.length) choices.push(element("p", "В резерве нет подходящих сотрудников"));
            ask("Кто выйдет на замену?", [item.name, shiftLabel(item.shift), item.profession, item.label]
                .filter(Boolean).join(" · "), choices, () => chooseAbsent(item.shift));
        }

        function review(item, person) {
            const summary = element("dl");
            for (const [label, value] of [["Вместо", item.name], ["Выходит", person.name],
                ["Профессия", item.profession], ["Работа", item.label]]) {
                if (value) summary.append(element("dt", label), element("dd", value));
            }
            const details = [summary];
            let apply;
            if (item.url) {
                apply = element("a", "К замене", "reserve-primary");
                apply.href = item.url + "#reserve-" + person.id;
                details.push(element("p", "Сотрудник останется в резерве до вступления назначения в силу."));
            } else {
                apply = button("Подтвердить", () => save(person, {replacement: item}), "reserve-primary");
                details.push(element("p", "После подтверждения " + shortName(person.name) + " выйдет из резерва."));
            }
            ask(item.url ? "Замена в расстановке" : "Подтвердить подмену?",
                dateLabel + " · " + shiftLabel(item.shift), details, () => chooseWorker(item), apply);
        }

        function stopDrag() {
            dragging = null;
            get(".is-dragging")?.classList.remove("is-dragging");
            for (const tab of tabs) tab.classList.remove("is-target");
        }

        list.addEventListener("dragstart", event => {
            const row = event.target.closest(".reserve-person");
            if (!row?.draggable || !canEdit()) return event.preventDefault();
            dragging = board.people.find(person => String(person.id) === row.dataset.employeeId);
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("application/x-deputy-reserve", row.dataset.employeeId);
            row.classList.add("is-dragging");
        });
        list.addEventListener("dragend", stopDrag);
        for (const tab of tabs) {
            tab.addEventListener("click", () => switchTab(tab));
            tab.addEventListener("dragover", event => {
                if (!dragging || !canEdit() || dragging.reserved === (tab.dataset.reserveTab === "reserve")) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = "move";
                tab.classList.add("is-target");
            });
            tab.addEventListener("dragleave", () => tab.classList.remove("is-target"));
            tab.addEventListener("drop", event => {
                event.preventDefault();
                const person = dragging;
                stopDrag();
                if (person && person.reserved !== (tab.dataset.reserveTab === "reserve")) save(person);
            });
        }
        search.addEventListener("input", () => {
            showList();
            list.scrollTop = 0;
        });
        undo.addEventListener("click", () => lastMove && save(lastMove, {reverting: true}));
        reload.addEventListener("click", () => refresh({reserved, query: search.value, scrollTop: list.scrollTop}));
        preview.addEventListener("click", () => setPreview(true));
        get("[data-reserve-back]").addEventListener("click", () => setPreview(false));
        get("[data-reserve-print]").addEventListener("click", () => window.print());
        replace?.addEventListener("click", chooseShift);
        if (previous) {
            search.value = previous.query;
            for (const tab of tabs) tab.setAttribute("aria-pressed", String((tab.dataset.reserveTab === "reserve") === reserved));
        }
        showBoard();
        if (previous) {
            list.scrollTop = previous.scrollTop;
            search.focus({preventScroll: true});
        }
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = {shortName, groups, candidates, requestBody};
    } else {
        window.AppPwaContractGuard?.registerUnsafeCheck?.(() => !!document.querySelector(".reserve-dialog[open]"));
        window.bindDeputyReserve = bind;
    }
})();
