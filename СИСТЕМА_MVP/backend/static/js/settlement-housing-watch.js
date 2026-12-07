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

    root.querySelectorAll("[data-preparation-map]").forEach((map) => {
        const dorm = map.querySelector("[data-preparation-dorm-select]");
        const floor = map.querySelector("[data-preparation-floor-select]");
        const sections = Array.from(map.querySelectorAll("[data-preparation-floor]"));
        function showFloor() {
            sections.forEach(section => {
                section.hidden = section.dataset.preparationDorm !== dorm.value || section.dataset.preparationFloor !== floor.value;
            });
        }
        function selectDorm() {
            const previous = floor.value;
            const floors = sections.filter(section => section.dataset.preparationDorm === dorm.value);
            floor.replaceChildren(...floors.map(section => {
                const number = section.dataset.preparationFloor;
                return new Option(number + " этаж", number);
            }));
            if (floors.some(section => section.dataset.preparationFloor === previous)) floor.value = previous;
            showFloor();
        }
        dorm.addEventListener("change", selectDorm);
        floor.addEventListener("change", showFloor);
        selectDorm();

        const dialog = map.querySelector("[data-preparation-dialog]");
        if (!dialog) return;
        const form = dialog.querySelector("[data-preparation-seat-form]");
        const query = dialog.querySelector("[data-preparation-query]");
        const results = dialog.querySelector("[data-preparation-results]");
        const selection = dialog.querySelector("[data-preparation-selected]");
        const error = dialog.querySelector("[data-preparation-error]");
        const remove = dialog.querySelector("[data-preparation-remove]");
        let bed, timer, requestNumber = 0, saving = false;

        map.addEventListener("click", (event) => {
            const target = event.target.closest("[data-preparation-bed]");
            if (!target || target.disabled || saving) return;
            bed = target;
            form.elements.bed.value = bed.dataset.preparationBed;
            form.elements.employee.value = bed.dataset.preparationPerson;
            form.elements.shift.value = bed.dataset.preparationShift;
            selection.textContent = bed.dataset.preparationName;
            query.value = "";
            results.replaceChildren();
            error.textContent = "";
            remove.hidden = !form.elements.employee.value;
            dialog.querySelector("[data-preparation-place-label]").textContent = bed.dataset.preparationPlace;
            dialog.showModal();
        });
        dialog.addEventListener("close", () => {
            window.clearTimeout(timer);
            requestNumber++;
        });
        query.addEventListener("input", () => {
            window.clearTimeout(timer);
            const value = query.value.trim();
            const sequence = ++requestNumber;
            form.elements.employee.value = "";
            selection.textContent = "";
            error.textContent = "";
            results.replaceChildren();
            if (value.length < 2) return;
            timer = window.setTimeout(async () => {
                try {
                    const url = new URL(map.dataset.preparationSearch, window.location.origin);
                    url.searchParams.set("q", value);
                    const response = await fetch(url);
                    if (!response.ok) throw new Error();
                    const {results: entries} = await response.json();
                    if (sequence !== requestNumber) return;
                    const people = entries.filter(person => person.id.startsWith("employee:"));
                    if (!people.length) results.textContent = "Сотрудники не найдены.";
                    for (const person of people) {
                        const button = document.createElement("button");
                        button.type = "button";
                        button.className = "settlement-auto-preview-trigger";
                        button.textContent = person.name + (person.personnel_number ? " · таб. № " + person.personnel_number : "");
                        button.addEventListener("click", () => {
                            form.elements.employee.value = person.id.split(":")[1];
                            selection.textContent = button.textContent;
                            results.replaceChildren();
                        });
                        results.append(button);
                    }
                } catch {
                    if (sequence === requestNumber) error.textContent = "Не удалось выполнить поиск.";
                }
            }, 170);
        });

        async function saveSeat(clear) {
            if (saving) return;
            if (!clear && !form.elements.employee.value) {
                error.textContent = "Выберите сотрудника из результатов поиска.";
                return;
            }
            const input = new FormData(form);
            input.set("revision", map.dataset.preparationRevision);
            if (clear) input.set("employee", "");
            saving = true;
            error.textContent = "";
            try {
                const response = await fetch(form.action, {method: "POST", body: input});
                const payload = await response.json().catch(() => ({}));
                if (!response.ok) throw new Error(payload.error || "Не удалось сохранить койку.");
                const person = payload.seat;
                bed.dataset.preparationPerson = person?.id ?? "";
                bed.dataset.preparationName = person?.name ?? "";
                bed.dataset.preparationNumber = person?.personnel_number ?? "";
                bed.dataset.preparationShift = person?.shift ?? "";
                bed.dataset.shiftLabel = person?.shift_label ?? "";
                bed.classList.toggle("is-occupied", Boolean(person));
                bed.classList.toggle("is-free", !person);
                bed.setAttribute("aria-label", bed.dataset.preparationPlace + (person ? " · " + person.name : ""));
                bed.title = person ? person.name + (person.personnel_number ? " · таб. № " + person.personnel_number : "") : "";
                const initials = bed.querySelector("[data-preparation-initials]");
                initials.textContent = person?.initials ?? "";
                initials.hidden = !person;
                bed.querySelector("[data-preparation-empty]").hidden = Boolean(person);
                map.dataset.preparationRevision = payload.revision;
                map.querySelector("[data-preparation-assigned]").textContent = payload.assigned;
                root.querySelector("[data-preparation-confirm-revision]").value = payload.revision;
                root.querySelector("[data-preparation-confirm-count]").textContent = payload.assigned;
                map.querySelector("[data-preparation-status]").textContent = person ? "Койка сохранена в плане." : "Койка освобождена в плане.";
                dialog.close();
            } catch (failure) {
                error.textContent = failure.message || "Не удалось сохранить койку.";
            } finally {
                saving = false;
            }
        }
        form.addEventListener("submit", (event) => {
            event.preventDefault();
            saveSeat(false);
        });
        remove.addEventListener("click", () => saveSeat(true));
    });
})();
