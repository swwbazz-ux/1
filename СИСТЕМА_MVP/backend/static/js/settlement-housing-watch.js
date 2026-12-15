(() => {
    const root = document.querySelector("[data-settlement-root]");
    if (!root) return;

    const source = root.querySelector("[data-watch-drag]");
    const slot = root.querySelector("[data-watch-drop-slot]");
    const confirm = root.querySelector("[data-watch-confirm]");
    const dragType = "application/x-settlement-watch";

    if (source && slot && confirm) {
        source.addEventListener("dragstart", (event) => {
            event.dataTransfer.setData(dragType, "next");
            event.dataTransfer.effectAllowed = "move";
            slot.classList.add("is-watch-drop-target");
        });
        source.addEventListener("dragend", () => slot.classList.remove("is-watch-drop-target"));
        slot.addEventListener("dragover", (event) => {
            if (!event.dataTransfer.types.includes(dragType)) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = "move";
        });
        slot.addEventListener("drop", (event) => {
            if (event.dataTransfer.getData(dragType) !== "next") return;
            event.preventDefault();
            slot.classList.remove("is-watch-drop-target");
            if (!confirm.open) confirm.showModal();
        });
        root.querySelector("[data-watch-activate]")?.addEventListener("click", () => confirm.showModal());
    }

    root.addEventListener("click", (event) => {
        const close = event.target.closest("[data-watch-dialog-close]");
        if (close) close.closest("dialog").close();
        const edit = event.target.closest("[data-watch-edit]");
        if (!edit) return;
        const dialog = edit.closest("[data-housing-watch-plan]").querySelector("[data-watch-bed-dialog]");
        const form = dialog.querySelector("form");
        form.elements.employee.value = edit.dataset.employee;
        form.elements.bed.value = edit.dataset.housingBed || edit.dataset.housingSuggestion || "";
        dialog.querySelector("[data-watch-bed-person]").textContent = edit.dataset.person;
        dialog.showModal();
    });

    function updateLayoutCounts(sections) {
        // Считаем только места этого плана. Фактическая карта и другой заезд независимы.
        let totalFree = 0;
        for (const section of sections) {
            const count = selector => section.querySelectorAll(selector).length;
            const free = count(".is-transferred .settlement-bed.is-free");
            totalFree += free;
            section.querySelector("[data-selected-room-count]").textContent = count("[data-layout-room]");
            section.querySelector("[data-selected-transferred-room-count]").textContent = count("[data-layout-room].is-transferred");
            section.querySelector("[data-free-bed-count]").textContent = free;
            section.querySelector("[data-occupied-bed-count]").textContent = count(".is-transferred .settlement-bed.is-occupied");
            section.querySelector("[data-selected-unavailable-bed-count]").textContent = count(".is-not-transferred .settlement-bed");
        }
        return totalFree;
    }

    function bindLayout(map) {
        const sections = Array.from(map.querySelectorAll("[data-preparation-floor]"));
        if (!sections.length) return;
        const dorms = map.querySelectorAll("[data-layout-dorm]");
        const floors = map.querySelectorAll("[data-layout-floor]");
        const vacancies = map.querySelector("[data-layout-vacancies]");
        const search = map.querySelector("[data-layout-search]");
        const roomSearch = map.querySelector("[data-layout-room-search]");
        const result = map.querySelector("[data-layout-match]");
        const rooms = Array.from(map.querySelectorAll("[data-layout-room]"));
        const readPeople = () => Array.from(map.querySelectorAll("[data-layout-bed][data-preparation-name]"))
            .filter(bed => bed.dataset.preparationName);
        let people = readPeople();
        map.addEventListener("settlement:layout-updated", () => {
            clearSearch();
            people = readPeople();
            vacancies.querySelector("b").textContent = updateLayoutCounts(sections);
        });
        let selected = sections.find(section => !section.hidden) || sections[0];
        let matches = [], index = 0;

        vacancies.querySelector("b").textContent = updateLayoutCounts(sections);
        vacancies.addEventListener("click", () => {
            const active = map.classList.toggle("is-showing-layout-vacancies");
            vacancies.setAttribute("aria-pressed", String(active));
        });

        function setActive(button, active) {
            button.classList.toggle("is-active", active);
            button.setAttribute("aria-pressed", String(active));
        }
        function showFloor(section) {
            if (!section) return;
            selected = section;
            const {preparationDorm, preparationFloor} = section.dataset;
            sections.forEach(item => { item.hidden = item !== section; });
            dorms.forEach(button => setActive(button, button.dataset.layoutDorm === preparationDorm));
            floors.forEach(button => {
                button.hidden = !sections.some(item => item.dataset.preparationDorm === preparationDorm
                    && item.dataset.preparationFloor === button.dataset.layoutFloor);
                setActive(button, button.dataset.layoutFloor === preparationFloor);
            });
        }
        function clearSearch() {
            search.value = roomSearch.value = result.textContent = "";
            matches.forEach(item => item.classList.remove("is-layout-match"));
            matches = [];
        }
        dorms.forEach(button => button.addEventListener("click", () => {
            const choices = sections.filter(item => item.dataset.preparationDorm === button.dataset.layoutDorm);
            clearSearch();
            showFloor(choices.find(item => item.dataset.preparationFloor === selected.dataset.preparationFloor) || choices[0]);
        }));
        floors.forEach(button => button.addEventListener("click", () => {
            clearSearch();
            showFloor(sections.find(item => item.dataset.preparationDorm === selected.dataset.preparationDorm
                && item.dataset.preparationFloor === button.dataset.layoutFloor));
        }));
        showFloor(selected);

        const normalize = value => value.trim().toLowerCase().replaceAll("ё", "е");
        function showMatch() {
            const item = matches[index];
            if (!item) {
                result.textContent = roomSearch.value.trim() ? "Комната не найдена" : search.value.trim() ? "Никого не нашли" : "";
                return;
            }
            showFloor(item.closest("[data-preparation-floor]"));
            item.scrollIntoView({block: "nearest", inline: "nearest"});
            const more = matches.length > 1 ? " · " + (index + 1) + "/" + matches.length + " · далее Enter" : "";
            result.textContent = (item.dataset.layoutRoom
                ? selected.querySelector("h2").textContent + " · комната " + item.dataset.layoutRoom
                : item.dataset.preparationName + " · " + item.dataset.preparationPlace) + more;
        }
        map.addEventListener("settlement:show-layout-bed", ({detail: bed}) => {
            if (!people.includes(bed)) return;
            clearSearch();
            search.value = bed.dataset.preparationName;
            matches = [bed];
            index = 0;
            bed.classList.add("is-layout-match");
            showMatch();
        });
        const params = new URLSearchParams(location.search);
        if (params.get("mode") === "saved" && !map.closest("[data-map-mode-panel]").hidden && params.has("bed")) {
            const bed = people.find(item => item.dataset.layoutBed === params.get("bed")
                && item.dataset.preparationPerson === params.get("resident"));
            if (bed) map.dispatchEvent(new CustomEvent("settlement:show-layout-bed", {detail: bed}));
        }
        for (const input of [roomSearch, search]) {
            input.addEventListener("input", () => {
                const query = normalize(input.value);
                (input === roomSearch ? search : roomSearch).value = "";
                matches.forEach(item => item.classList.remove("is-layout-match"));
                matches = input === roomSearch
                    ? rooms.filter(room => room.dataset.layoutRoom === query)
                    : people.filter(bed => query && (normalize(bed.dataset.preparationName).includes(query)
                        || normalize(bed.dataset.preparationNumber).includes(query)));
                matches.forEach(item => item.classList.add("is-layout-match"));
                const sameDorm = matches.findIndex(item =>
                    item.closest("[data-preparation-floor]").dataset.preparationDorm === selected.dataset.preparationDorm);
                index = Math.max(0, sameDorm);
                showMatch();
            });
            input.addEventListener("keydown", event => {
                if (!event.defaultPrevented && event.key === "Enter" && matches.length > 1) {
                    event.preventDefault();
                    index = (index + 1) % matches.length;
                    showMatch();
                }
            });
        }
    }
    root.querySelectorAll("[data-preparation-map]").forEach(bindLayout);
    root.addEventListener("settlement:bind-layout", event => bindLayout(event.detail));

    const dialog = root.querySelector("[data-preparation-dialog]");
    if (dialog) {
        const form = dialog.querySelector("[data-preparation-seat-form]");
        const query = dialog.querySelector("[data-preparation-query]");
        const results = dialog.querySelector("[data-preparation-results]");
        const selection = dialog.querySelector("[data-preparation-selected]");
        const error = dialog.querySelector("[data-preparation-error]");
        const fitWarning = dialog.querySelector("[data-preparation-fit-warning]");
        const submitButton = dialog.querySelector("[data-preparation-submit]");
        const remove = dialog.querySelector("[data-preparation-remove]");
        const relocate = dialog.querySelector("[data-preparation-relocate]");
        let bed, moveSource, timer, queueSelection, requestNumber = 0, saving = false;
        const queue = root.querySelector("[data-preparation-queue]");
        const watchList = root.querySelector("[data-preparation-watch-list]");
        const watchOpen = root.querySelector("[data-preparation-watch-open]");
        const groupButtons = root.querySelectorAll("[data-watch-group-open]");
        let activeGroup = "";
        function syncWatchGroups() {
            watchList.querySelectorAll("[data-watch-group]").forEach(group => {
                group.hidden = group.dataset.watchGroup !== activeGroup;
            });
            groupButtons.forEach(button => {
                const group = watchList.querySelector('[data-watch-group="' + button.dataset.watchGroupOpen + '"]');
                button.querySelector("b").textContent = group.querySelectorAll("[data-preparation-watch-row]").length;
            });
        }
        const watchFeedback = watchList?.querySelector("[data-watch-feedback]");
        const queueOpen = root.querySelector("[data-preparation-queue-open]");
        let returnList = queue || watchList;
        const queueCounter = root.querySelector("[data-preparation-queue-count]");
        const queueRows = queue?.querySelector("[data-preparation-queue-rows]");
        const queueFeedback = queue?.querySelector("[data-queue-feedback]");
        const queuePicker = root.querySelector("[data-preparation-queue-pick]");
        const queueTitle = queuePicker?.querySelector("[data-preparation-queue-pick-title]");
        const queueProfile = queuePicker?.querySelector("[data-preparation-pick-profile]");
        const queueCaption = queuePicker?.querySelector("[data-preparation-queue-caption]");
        const queueNext = queuePicker?.querySelector("[data-preparation-queue-next]");
        const queueShift = queuePicker?.querySelector("[data-preparation-fit-shift]");
        const queueShiftLabel = queuePicker?.querySelector("[data-preparation-fit-shift-label]");
        const fitSummary = queuePicker?.querySelector("[data-preparation-fit-summary]");
        const fitCounters = root.querySelectorAll("[data-preparation-fit-count]");
        const map = root.querySelector("#settlement-map-list");

        function fitForBed(target, shift) {
            if (!shift) return {kind: "vacant"};
            const block = target.closest("[data-bed-block-size]");
            const occupants = Array.from(block.querySelectorAll('[data-occupied="true"]')).filter(item => item !== target);
            const sameShift = occupants.filter(item => item.dataset.preparationShift === shift).length;
            if (sameShift >= 2) {
                const shiftLabel = shift === "day" ? "дневную" : "ночную";
                return {kind: "warning", message: `В блоке ${target.dataset.blockLabel} уже ${sameShift} чел. в ${shiftLabel} смену. После назначения будет ${sameShift + 1}.`};
            }
            if (sameShift + occupants.filter(item => !item.dataset.preparationShift).length >= 2) {
                return {kind: "unknown", message: "У части жильцов блока не указана смена. Проверьте, сколько человек будут работать в одну смену."};
            }
            return {kind: "ready"};
        }

        function renderQueueFit() {
            const choosing = Boolean(queueSelection && root.hasAttribute("data-showing-preparation"));
            const counting = choosing && !queueSelection.queueAssigned;
            root.toggleAttribute("data-preparation-picking", choosing);
            const counts = new Map();
            const warnings = new Map();
            const add = (table, key) => table.set(key, (table.get(key) || 0) + 1);
            for (const target of map.querySelectorAll(choosing ? "[data-preparation-bed]" : "[data-preparation-fit]")) {
                if (!choosing) {
                    delete target.dataset.preparationFit;
                    target.removeAttribute("aria-description");
                    target.inert = false;
                    continue;
                }
                const room = target.closest("[data-room-card]");
                const eligible = room.dataset.transferStatus === "transferred" && canChooseQueuedBed(target);
                const fit = eligible ? fitForBed(target, queueShift.value) : {kind: "blocked"};
                target.dataset.preparationFit = fit.kind;
                target.inert = !eligible;
                if (fit.message) target.setAttribute("aria-description", fit.message);
                else target.removeAttribute("aria-description");
                if (!counting || !eligible) continue;
                const table = fit.message ? warnings : counts;
                add(table, room.dataset.dormitory);
                add(table, room.dataset.dormitory + ":" + room.dataset.floor);
            }
            const dormitory = root.querySelector('[data-dorm-filter][aria-pressed="true"]')?.dataset.dormFilter;
            const floor = root.querySelector('[data-floor-filter][aria-pressed="true"]')?.dataset.floorFilter;
            for (const counter of fitCounters) {
                const button = counter.closest("button");
                const key = button.dataset.dormFilter || dormitory + ":" + button.dataset.floorFilter;
                counter.hidden = !counting;
                if (counting) counter.textContent = " · " + (counts.get(key) || 0);
            }
            if (!fitSummary) return;
            if (!counting) {
                fitSummary.textContent = choosing ? "Выберите уже назначенную койку." : "";
                return;
            }
            const key = dormitory + ":" + floor;
            const count = counts.get(key) || 0;
            const warned = warnings.get(key) || 0;
            fitSummary.textContent = queueShift.value
                ? `Койки на этаже · ${count} подходят по смене · ${warned} с предупреждением`
                : queueSelection.extension
                    ? `Свободных коек на этаже: ${count}`
                    : `На этаже ${count} свободных · выберите смену для проверки`;
        }

        function clearQueuePick() {
            queueSelection = null;
            if (!queuePicker) return;
            showQueueProfile(null);
            queuePicker.hidden = true;
            renderQueueFit();
        }

        function showQueueProfile(source) {
            queueProfile.replaceChildren();
            if (source) {
                for (const node of source.childNodes) queueProfile.append(node.cloneNode(true));
            }
            queueProfile.hidden = !source;
        }

        let selectedCategory = "";
        function updateBedFitWarning() {
            const fit = queueSelection ? fitForBed(bed, form.elements.shift.value) : null;
            const room = bed.closest("[data-room-card]");
            const others = Array.from(room.querySelectorAll('[data-bed][data-occupied="true"]')).filter(item => item !== bed);
            const mismatch = selectedCategory === "Рабочий" && room.dataset.roomType === "itr" ||
                others.some(item => ["Рабочий", "ИТР"].includes(item.dataset.categoryLabel) &&
                    ["Рабочий", "ИТР"].includes(selectedCategory) && item.dataset.categoryLabel !== selectedCategory);
            const messages = [mismatch ? "Проверьте категорию: рабочие и ИТР размещаются отдельно." : "", fit?.message];
            fitWarning.textContent = messages.filter(Boolean).join(" ");
            fitWarning.hidden = !fitWarning.textContent;
            submitButton.textContent = fit?.kind === "warning" ? "Сохранить с исключением" : "Сохранить в плане";
        }

        function updateQueue(payload) {
            const expanded = queueRows.querySelector("[data-queue-excluded]")?.open;
            queueRows.innerHTML = payload.queue_rows;
            const excluded = queueRows.querySelector("[data-queue-excluded]");
            if (excluded && expanded) excluded.open = true;
            queueCounter.textContent = payload.remaining;
        }

        function updateWatchPeople(payload) {
            if (watchList && typeof payload.watch_people_rows === "string") {
                watchList.querySelector("[data-preparation-watch-rows]").innerHTML = payload.watch_people_rows;
                watchOpen.querySelector("[data-preparation-watch-count]").textContent = watchList.querySelectorAll("[data-watch-person]").length;
                syncWatchGroups();
            }
            root.dispatchEvent(new Event("settlement:preparation-people-updated"));
        }

        async function decideArrival(button) {
            if (saving) return;
            const {queueDecision, decisionKey, decisionRevision} = button.dataset;
            const body = new URLSearchParams({
                csrfmiddlewaretoken: form.elements.csrfmiddlewaretoken.value,
                action: queueDecision,
                key: decisionKey,
                revision: decisionRevision,
            });
            saving = true;
            button.disabled = true;
            queueFeedback.textContent = "";
            try {
                const response = await fetch(queue.dataset.decisionUrl, {
                    method: "POST", body, headers: {"X-Requested-With": "XMLHttpRequest"},
                });
                const payload = await response.json().catch(() => ({}));
                if (!response.ok) throw new Error(payload.error || "Не удалось сохранить решение.");
                updateQueue(payload);
                updateWatchPeople(payload);
                queueFeedback.textContent = queueDecision === "exclude"
                    ? "Сотрудник отмечен в разделе «Не заезжают»."
                    : "Сотрудник возвращён в список нерасселённых.";
                if (queue.open) queueFeedback.focus({preventScroll: true});
            } catch (failure) {
                queueFeedback.textContent = failure.message || "Не удалось сохранить решение.";
            } finally {
                saving = false;
                button.disabled = false;
            }
        }

        if (queuePicker) {
            const extensionsLink = root.querySelector("[data-preparation-extensions]");
            const guestTrigger = root.querySelector("[data-external-residents-toggle]");
            const openList = (list) => {
                returnList = list;
                if (!list.open) list.showModal();
            };
            const pickResident = (data, profile, list) => {
                if (!root.hasAttribute("data-showing-preparation") || saving) return;
                clearMove();
                returnList = list;
                queueSelection = data;
                queueTitle.textContent = queueSelection.queueName;
                if (queueSelection.queuePerson) {
                    queueTitle.append(" ", window.settlementPersonnelNumber(queueSelection.queueNumber));
                }
                showQueueProfile(profile);
                if (!profile && (data.queuePerson || data.externalId)) {
                    queueProfile.append(window.settlementSearchProfile(data.queueCategory, data.queuePosition));
                    queueProfile.hidden = false;
                }
                if (data.queuePerson && !data.queueAssigned) {
                    const hint = document.createElement("span");
                    hint.className = "settlement-queue-meta";
                    hint.textContent = data.queueCategory === "ИТР" ? "Выберите комнату с ИТР или пустую" :
                        data.queueCategory === "Рабочий" ? "Выберите комнату с рабочими или пустую без отметки ИТР" : "Уточните категорию в ОУП";
                    queueProfile.append(hint);
                }
                queueCaption.textContent = queueSelection.queueAssigned ? "Подтвердите койку жильца" :
                    data.queueKey ? "Подбор койки · Список заезда" : data.caption;
                queueShift.value = profile?.dataset.planShift || "";
                queueShiftLabel.hidden = Boolean(queueSelection.queueAssigned);
                queueNext.hidden = true;
                queuePicker.hidden = false;
                if (list?.open) list.close();
                renderQueueFit();
                if (!queueShiftLabel.hidden) queueShift.focus({preventScroll: true});
            };
            const pickChoice = (choice, list) => {
                const profile = choice.querySelector("[data-queue-profile]") ||
                    choice.closest("[data-preparation-queue-row], [data-preparation-watch-row]")?.querySelector("[data-queue-profile]");
                pickResident({...choice.dataset, caption: "Подбор койки · Вне списка заезда"}, profile, list);
            };
            const connectList = (list, trigger) => {
                if (!list) return;
                trigger.addEventListener("click", () => {
                    clearMove();
                    clearQueuePick();
                    openList(list);
                });
                list.addEventListener("click", event => {
                    const choice = event.target.closest("[data-queue-key], [data-watch-person]");
                    if (choice) pickChoice(choice, list);
                });
            };
            connectList(queue, queueOpen);
            function showWatchGroup(trigger) {
                activeGroup = trigger.dataset.watchGroupOpen || "";
                syncWatchGroups();
                watchList.querySelector("#preparation-watch-title").textContent =
                    trigger.dataset.listTitle || "Вне списка заезда";
                watchFeedback.textContent = "";
                watchList.querySelector("[data-preparation-watch-rows]").scrollTop = 0;
            }
            watchOpen?.addEventListener("click", () => showWatchGroup(watchOpen));
            groupButtons.forEach(trigger => trigger.addEventListener("click", () => {
                clearMove();
                clearQueuePick();
                showWatchGroup(trigger);
                openList(watchList);
            }));
            connectList(watchList, watchOpen);
            async function changeWatchStatus(event) {
                const toggle = event.target.closest("[data-watch-switch]");
                if (toggle) {
                    const options = toggle.nextElementSibling;
                    options.hidden = !options.hidden;
                    toggle.setAttribute("aria-expanded", String(!options.hidden));
                    return;
                }
                const button = event.target.closest("[data-watch-status]");
                if (!button || saving) return;
                const {watchStatus: action, employee} = button.dataset;
                const row = button.closest("[data-preparation-watch-row], [data-preparation-queue-row]");
                const name = row.querySelector("h3").textContent;
                const arrival = row.querySelector("[data-queue-key]");
                const feedback = arrival ? queueFeedback : watchFeedback;
                const targetName = button.textContent.trim();
                const body = new URLSearchParams({
                    csrfmiddlewaretoken: form.elements.csrfmiddlewaretoken.value,
                    revision: dialog.dataset.preparationRevision, action, employee,
                });
                if (arrival) {
                    body.set("arrival_key", arrival.dataset.queueKey);
                    body.set("arrival_revision", arrival.dataset.queueRevision);
                }
                saving = true;
                button.disabled = true;
                feedback.removeAttribute("data-error");
                feedback.textContent = "Сохраняем…";
                try {
                    const response = await fetch(watchList.dataset.statusUrl, {
                        method: "POST", body, headers: {"X-Requested-With": "XMLHttpRequest"},
                    });
                    const data = await response.json().catch(() => ({}));
                    if (!response.ok || !data.watch_people_rows) {
                        throw new Error(data.error || "Не удалось сохранить статус. Откройте список заново.");
                    }
                    dialog.dataset.preparationRevision = data.revision;
                    root.querySelector("[data-preparation-confirm-revision]").value = data.revision;
                    if (queueRows && data.queue_rows !== undefined) updateQueue(data);
                    updateWatchPeople(data);
                    if (action !== "return") {
                        feedback.textContent = name + " в списке «" + targetName + "».";
                        return;
                    }
                    if (!watchList.open) return;
                    const imported = queueRows?.querySelector('[data-queue-key][data-queue-person="' + employee + '"]:not([data-queue-verify])');
                    const choice = imported || watchList.querySelector('[data-watch-person][data-queue-person="' + employee + '"]');
                    if (!choice) {
                        feedback.textContent = "Сотрудник возвращён. Проверьте список заезда.";
                        return;
                    }
                    if (imported) watchList.close();
                    else showWatchGroup(watchOpen);
                    saving = false;
                    pickChoice(choice, imported ? queue : watchList);
                } catch (failure) {
                    feedback.toggleAttribute("data-error", true);
                    feedback.textContent = failure instanceof TypeError
                        ? "Нет связи. Проверьте статус после восстановления связи." : failure.message;
                } finally {
                    saving = false;
                    button.disabled = false;
                }
            }
            watchList?.addEventListener("click", changeWatchStatus);
            queue?.addEventListener("click", changeWatchStatus);
            root.addEventListener("settlement:pick-preparation-guest", event => {
                if (saving || !root.hasAttribute("data-showing-preparation")) return;
                const guest = event.detail.resident;
                event.detail.close();
                pickResident({
                    externalId: String(guest.id), queueName: guest.full_name,
                    queueCategory: "Гость", queuePosition: [guest.position_title, guest.organization].filter(Boolean).join(" · "),
                    caption: "Внешний жилец · Выберите свободную койку",
                }, null, guestTrigger);
            });
            root.addEventListener("settlement:pick-preparation-person", event => {
                const person = event.detail;
                pickResident({
                    queuePerson: person.id, queueName: person.name, queueNumber: person.number,
                    queueCategory: person.category, queuePosition: person.position,
                    caption: person.context,
                }, null, watchList);
            });
            queuePicker.querySelector("[data-preparation-queue-cancel]").addEventListener("click", () => {
                clearQueuePick();
                if (guestTrigger && returnList === guestTrigger) guestTrigger.click();
                else if (returnList) openList(returnList);
                else window.location.assign(extensionsLink.href);
            });
            queuePicker.querySelector("[data-preparation-queue-done]").addEventListener("click", () => {
                clearQueuePick();
                (returnList === guestTrigger ? guestTrigger : returnList === watchList ? watchOpen : returnList ? queueOpen : extensionsLink).focus();
            });
            queueNext.addEventListener("click", () => {
                const next = queue?.querySelector("[data-preparation-queue-row]")?.querySelector("[data-queue-next]");
                if (next) pickChoice(next, queue);
                else {
                    clearQueuePick();
                    openList(returnList);
                }
            });
            queueShift.addEventListener("change", renderQueueFit);
            root.addEventListener("settlement:map-floor-updated", () => {
                if (queueSelection) renderQueueFit();
            });
            root.addEventListener("settlement:map-mode-changed", () => {
                clearQueuePick();
                if (queue?.open) queue.close();
                if (watchList?.open) watchList.close();
            });
            queue?.addEventListener("click", event => {
                const decision = event.target.closest("[data-queue-decision]");
                if (decision) decideArrival(decision);
            });
            if (queue && window.location.hash === "#preparation-queue" && root.hasAttribute("data-showing-preparation")) openList(queue);
            const extensionPick = root.querySelector("#settlement-extension-pick");
            if (extensionPick) {
                const person = JSON.parse(extensionPick.textContent);
                // Open after the editor and its event handlers have been initialized.
                queueMicrotask(() => pickResident({
                    queuePerson: String(person.id), queueName: person.full_name,
                    queueNumber: person.personnel_number, queueCategory: person.category_label,
                    queuePosition: person.position_label,
                    caption: "Продлёнщик · Нажмите свободную койку", extension: true,
                }, null, null));
            }
        }

        const roomPanel = dialog.querySelector("[data-preparation-room]");
        const roomBeds = dialog.querySelector("[data-preparation-room-beds]");
        const roomConflict = dialog.querySelector("[data-preparation-room-conflict]");
        const title = dialog.querySelector("[data-preparation-title]");
        const address = dialog.querySelector("[data-preparation-place-label]");

        function canChooseQueuedBed(target) {
            if (!queueSelection) return true;
            return queueSelection.queueAssigned
                ? target.dataset.occupantId === queueSelection.queuePerson
                : target.dataset.occupied !== "true";
        }

        function selectBed(target) {
            bed = target;
            form.hidden = false;
            roomPanel.hidden = true;
            window.settlementRoomIssues(roomConflict, bed.closest("[data-room-card]"), bed, true);
            form.elements.bed.value = bed.dataset.preparationBed;
            form.elements.employee.value = bed.dataset.occupantId;
            form.elements.external_resident.value = queueSelection?.externalId || bed.dataset.preparationExternal || "";
            form.elements.shift.value = queueSelection && !queueSelection.queueAssigned ? queueShift.value : bed.dataset.preparationShift;
            form.elements.arrival_key.value = queueSelection?.queueKey || "";
            form.elements.arrival_revision.value = queueSelection?.queueRevision || "";
            selectedCategory = queueSelection?.queueCategory || bed.dataset.categoryLabel || "";
            window.settlementRoomResidentSummary(bed.closest("[data-room-card]"), dialog.querySelector("[data-room-resident-summary]"));
            selection.textContent = [bed.dataset.occupantName, bed.dataset.categoryLabel, bed.dataset.jobLabel, bed.dataset.tooltipWorkLabel].filter(Boolean).join(" · ");
            if (queueSelection?.externalId) {
                selection.textContent = [queueSelection.queueName, "Гость", queueSelection.queuePosition].filter(Boolean).join(" · ");
            } else if (queueSelection?.queuePerson) {
                form.elements.employee.value = queueSelection.queuePerson;
                selection.textContent = queueSelection.queueName;
                selection.append(" ", window.settlementPersonnelNumber(queueSelection.queueNumber));
                selection.append(window.settlementSearchProfile(queueSelection.queueCategory, queueSelection.queuePosition));
            }
            if (bed.dataset.occupantId && !queueSelection?.queuePerson) selection.append(" ", window.settlementPersonnelNumber(bed.dataset.personnelNumber));
            query.closest("[data-preparation-query-label]").hidden = Boolean(queueSelection?.queuePerson || form.elements.external_resident.value);
            query.value = "";
            results.replaceChildren();
            error.textContent = "";
            remove.hidden = relocate.hidden = Boolean(queueSelection) || bed.dataset.occupied !== "true";
            title.textContent = (bed.dataset.occupied === "true" ? "Изменить назначение на койку " : "Назначить койку ") + bed.dataset.bedNumber;
            address.textContent = [bed.dataset.dormitoryLabel, bed.dataset.floorLabel, bed.dataset.roomLabel].join(" · ");
            updateBedFitWarning();
            if (!dialog.open) dialog.showModal();
        }

        root.addEventListener("click", (event) => {
            if (!root.hasAttribute("data-showing-preparation") || saving) return;
            const target = event.target.closest("[data-preparation-bed]");
            if (target && target.closest('[data-transfer-status="transferred"]')) {
                if (!canChooseQueuedBed(target)) return;
                if (moveSource && moveSource !== target) confirmMove(moveSource, target);
                else selectBed(target);
                return;
            }
            const roomButton = event.target.closest("[data-room-open]");
            const room = roomButton?.closest("[data-room-card]");
            if (!room) return;
            form.hidden = true;
            roomPanel.hidden = false;
            window.settlementRoomResidentSummary(room, dialog.querySelector("[data-room-resident-summary]"));
            title.textContent = "Комната " + room.dataset.roomNumber;
            address.textContent = ["КИС-" + room.dataset.dormitory, room.dataset.floor + " этаж"].join(" · ");
            window.settlementRoomIssues(roomConflict, room, null, true);
            roomBeds.replaceChildren(...Array.from(room.querySelectorAll("[data-preparation-bed]"), (item) => {
                const button = document.createElement("button");
                button.type = "button";
                button.className = "settlement-room-bed-card";
                button.disabled = room.dataset.transferStatus !== "transferred";
                button.textContent = item.dataset.bedNumber + " · " + (item.dataset.occupantName || (button.disabled ? "Недоступно" : "Свободно"));
                if (item.dataset.occupied === "true") {
                    button.textContent = [button.textContent, item.dataset.categoryLabel, item.dataset.jobLabel, item.dataset.tooltipWorkLabel].filter(Boolean).join(" · ");
                }
                if (!canChooseQueuedBed(item)) button.disabled = true;
                button.addEventListener("click", () => selectBed(item));
                return button;
            }));
            dialog.showModal();
            room.removeAttribute("data-room-conflict-unseen");
        });

        dialog.addEventListener("close", () => {
            window.clearTimeout(timer);
            requestNumber++;
        });
        form.elements.shift.addEventListener("change", () => {
            if (queueSelection && !queueSelection.queueAssigned) queueShift.value = form.elements.shift.value;
            updateBedFitWarning();
            if (queueSelection) renderQueueFit();
        });
        query.addEventListener("input", () => {
            window.clearTimeout(timer);
            const value = query.value.trim();
            const sequence = ++requestNumber;
            form.elements.employee.value = "";
            selection.textContent = "";
            selectedCategory = "";
            updateBedFitWarning();
            error.textContent = "";
            results.replaceChildren();
            if (value.length < 2) return;
            timer = window.setTimeout(async () => {
                try {
                    const url = new URL(dialog.dataset.preparationSearch, window.location.origin);
                    url.searchParams.set("q", value);
                    url.searchParams.set("preparation", dialog.dataset.preparationBoard);
                    const response = await fetch(url.href, {
                        credentials: "same-origin", cache: "no-store", headers: {Accept: "application/json"},
                    });
                    if (sequence !== requestNumber) return;
                    if (response.status === 401 || response.status === 403 || response.redirected) {
                        error.textContent = "Нет доступа к поиску. Войдите заново в приложение «Делопроизводитель».";
                        return;
                    }
                    if (!response.ok) {
                        error.textContent = "Сервер не выполнил поиск (HTTP " + response.status + "). Повторите поиск.";
                        return;
                    }
                    const {results: entries} = await response.json();
                    if (sequence !== requestNumber) return;
                    const people = entries.filter(person => person.id.startsWith("employee:"));
                    if (!people.length) results.textContent = "Сотрудники не найдены.";
                    for (const person of people) {
                        const button = document.createElement("button");
                        button.type = "button";
                        button.className = "settlement-employee-result";
                        const heading = document.createElement("strong");
                        heading.className = "settlement-person-identity";
                        heading.append(person.name, window.settlementPersonnelNumber(person.personnel_number));
                        button.append(heading, window.settlementSearchProfile(person.category_label, person.position_label));
                        window.renderNewcomer?.(button, person.newcomer);
                        if (person.can_pick === false) {
                            button.disabled = true;
                            button.append(person.pick_reason || "Подбор койки недоступен");
                        } else if (person.watch_matches === false) {
                            button.append("Другая вахта по карточке: " + window.settlementSearchWatchLabel(person.watch_label));
                        }
                        button.addEventListener("click", () => {
                            form.elements.employee.value = person.id.split(":")[1];
                            selection.replaceChildren(...button.childNodes);
                            selectedCategory = person.category_label;
                            updateBedFitWarning();
                            results.replaceChildren();
                        });
                        results.append(button);
                    }
                } catch {
                    if (sequence === requestNumber) error.textContent = "Не получен ответ со списком сотрудников. Проверьте соединение и повторите поиск.";
                }
            }, 170);
        });

        let loadingWork = false;
        function mayRefreshWork() {
            return root.hasAttribute("data-showing-preparation") && !document.hidden &&
                !saving && !moveSource && !queueSelection && !root.querySelector("[data-external-residents-modal]:not([hidden])") &&
                !document.querySelector("dialog[open], .app-confirm-modal:not([hidden]), .is-dragging") &&
                !root.querySelector("input:focus, select:focus, textarea:focus");
        }
        async function refreshWork() {
            if (loadingWork || !root.dataset.assignmentsUrl || !mayRefreshWork()) return;
            loadingWork = true;
            const revision = dialog.dataset.preparationRevision;
            const url = new URL(root.dataset.assignmentsUrl, location.href);
            url.searchParams.set("preparation", dialog.dataset.preparationBoard);
            url.searchParams.set("revision", revision);
            try {
                const response = await fetch(url, {cache: "no-store"});
                if (!response.ok || response.redirected) return;
                const data = await response.json();
                if (!mayRefreshWork() || revision !== dialog.dataset.preparationRevision || !data.work) return;
                const beds = [...root.querySelectorAll("[data-preparation-bed][data-bed]")];
                if (data.beds_fingerprint) {
                    if (dialog.dataset.bedsFingerprint !== data.beds_fingerprint) {
                        notifyMap("Состав комнаты изменился. Обновите карту.", true);
                        return;
                    }
                    if (queue && data.queue_rows) updateQueue(data);
                    updateWatchPeople(data);
                    dialog.dataset.preparationRevision = data.revision;
                    root.querySelector("[data-preparation-confirm-revision]").value = data.revision;
                }
                root.querySelectorAll("[data-plan-person]").forEach(profile => {
                    const work = data.work[profile.dataset.planPerson];
                    profile.dataset.planShift = work?.shift || "";
                    profile.querySelector("[data-plan-label]").textContent = work?.assignment_label || "Смена не указана";
                });
                const changed = [];
                beds.forEach(item => {
                    const work = data.work[item.dataset.occupantId];
                    if (!work || (work.shift === item.dataset.preparationShift &&
                        work.assignment_label === item.dataset.tooltipWorkLabel)) return;
                    Object.assign(item.dataset, {preparationShift: work.shift, shiftLabel: work.shift_label,
                        tooltipShiftLabel: work.shift_label, tooltipWorkLabel: work.assignment_label});
                    changed.push(item);
                });
                if (changed.length) root.dispatchEvent(new CustomEvent("settlement:crew-updated", {detail: changed}));
            } catch {
                // Keep the last complete map until the next successful snapshot.
            } finally {
                loadingWork = false;
            }
        }
        root.addEventListener("settlement:map-mode-changed", refreshWork);
        window.setInterval(refreshWork, 15000);
        window.addEventListener("focus", refreshWork);
        document.addEventListener("visibilitychange", refreshWork);

        function syncBed(target, person) {
            window.renderNewcomer?.(target, person?.newcomer, true);
            Object.assign(target.dataset, {
                occupantId: person?.id ?? "", preparationExternal: person?.external_id ?? "",
                residentId: person?.external_id ? "plan:external:" + person.external_id : person ? "plan:" + person.id : "",
                occupantName: person?.name ?? "", personnelNumber: person?.personnel_number ?? "",
                preparationShift: person?.shift ?? "", shiftLabel: person?.shift_label ?? "",
                tooltipShiftLabel: person?.shift_label ?? "", occupantPhotoUrl: person?.photo_url ?? "",
                categoryLabel: person?.category_label ?? "", jobLabel: person?.position_label ?? "",
                tooltipWorkLabel: person?.assignment_label ?? "",
                occupied: String(Boolean(person)),
            });
            root.dispatchEvent(new CustomEvent("settlement:preparation-updated", {detail: {bed: target}}));
        }

        const movePicker = root.querySelector("[data-move-picker]");
        function notifyMap(message, isError = false) {
            root.dispatchEvent(new CustomEvent("settlement:map-notice", {detail: {message, isError}}));
        }
        const clearMove = () => {
            if (!moveSource) return;
            moveSource = null;
            movePicker.hidden = true;
        };
        root.addEventListener("settlement:map-mode-changed", clearMove);
        movePicker.querySelector("[data-move-cancel]").addEventListener("click", clearMove);
        relocate.addEventListener("click", () => {
            moveSource = bed;
            dialog.close();
            movePicker.querySelector("[data-move-person]").textContent = bed.dataset.occupantName;
            movePicker.querySelector("[data-move-hint]").textContent = "Выберите новую койку в подготовительной карте.";
            movePicker.hidden = false;
        });
        root.addEventListener("settlement:preparation-move", event => confirmMove(event.detail.source, event.detail.target));

        function confirmMove(source, target) {
            if (saving) return;
            clearMove();
            const location = ({dataset: d}) => [d.dormitoryLabel, d.floorLabel, d.roomLabel, d.bedNumber].join(" · ");
            const swap = target.dataset.occupied === "true";
            const heading = swap ? "Поменять койки в плане?" : "Изменить койку в плане?";
            const message = source.dataset.occupantName + " · " + location(source) + "\n" +
                (swap ? target.dataset.occupantName + " · " : "") + location(target);
            const submit = () => saveSeat(false, source, target);
            if (typeof window.openAppConfirmDialog === "function") {
                window.openAppConfirmDialog(message, submit, 0, swap ? "Поменять места в плане" : "Изменить в плане", {title: heading});
            } else if (window.confirm(heading + "\n" + message)) submit();
        }

        async function saveSeat(clear, source = null, target = bed) {
            if (saving) return;
            if (!source && !clear && !form.elements.employee.value && !form.elements.external_resident.value) {
                error.textContent = "Выберите сотрудника из результатов поиска.";
                return;
            }
            const input = new FormData(form);
            input.set("revision", dialog.dataset.preparationRevision);
            if (clear || source) {
                input.set("employee", "");
                input.delete("external_resident");
                input.delete("arrival_key");
                input.delete("arrival_revision");
            }
            input.set("bed", target.dataset.preparationBed);
            if (source) input.set("source_bed", source.dataset.preparationBed);
            saving = true;
            error.textContent = "";
            try {
                const response = await fetch(form.action, {method: "POST", body: input});
                const payload = await response.json().catch(() => ({}));
                if (!response.ok) throw new Error(payload.error || "Не удалось сохранить койку.");
                const person = payload.seat;
                if (source) syncBed(source, payload.source_seat);
                syncBed(target, person);
                dialog.dataset.preparationRevision = payload.revision;
                dialog.dataset.bedsFingerprint = payload.beds_fingerprint;
                root.querySelector("[data-preparation-confirm-revision]").value = payload.revision;
                root.querySelector("[data-preparation-confirm-count]").textContent = payload.assigned;
                const planCount = root.querySelector("[data-next-plan] span");
                if (planCount) planCount.textContent = payload.assigned;
                dialog.close();
                if (!queueSelection) notifyMap(person ? "Койка сохранена в плане." : "Койка освобождена в плане.");
                if (queue && payload.remaining !== null && payload.queue_rows) {
                    updateQueue(payload);
                }
                updateWatchPeople(payload);
                if (queueSelection) {
                    queueSelection = null;
                    showQueueProfile(null);
                    renderQueueFit();
                    queueCaption.textContent = "Койка сохранена в плане";
                    queueTitle.textContent = person.name + " · " + [target.dataset.dormitoryLabel, target.dataset.roomLabel, target.dataset.bedNumber].join(" · ");
                    queueShiftLabel.hidden = true;
                    queueNext.hidden = returnList !== queue || !payload.remaining;
                    (queueNext.hidden ? queuePicker.querySelector("[data-preparation-queue-done]") : queueNext).focus({preventScroll: true});
                }
            } catch (failure) {
                const message = failure.message || "Не удалось сохранить койку.";
                if (dialog.open) error.textContent = message;
                else notifyMap(message, true);
            } finally {
                saving = false;
            }
        }
        form.addEventListener("submit", (event) => {
            event.preventDefault();
            saveSeat(false);
        });
        remove.addEventListener("click", () => saveSeat(true));
    }
})();
