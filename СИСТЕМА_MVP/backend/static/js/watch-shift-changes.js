(() => {
    const panel = document.querySelector("[data-watch-shift-list]");
    if (!panel) return;
    const list = panel.querySelector("[data-watch-shift-rows]");
    const deputy = panel.closest("[data-deputy-watch-shifts]");
    const root = deputy?.closest("[data-deputy-planning-root]");
    const conflictsPanel = deputy?.querySelector("[data-watch-shift-conflicts]");
    const conflictList = deputy?.querySelector("[data-watch-conflict-rows]");
    const conflictCount = deputy?.querySelector("[data-watch-conflict-count]");
    let loading = false;
    let previous = "";
    let currentRows = [];
    let conflicts = [];
    let refreshRequested = false;

    function seatKey(person, equipment, shift, position) {
        return [person, equipment, shift, position].join("/");
    }

    function annotateCrew() {
        if (!root) return;
        const nav = root.querySelector("[data-category-nav]");
        const selectedDate = root.querySelector("[data-work-date]")?.textContent.trim();
        const currentPlan = nav?.dataset.currentDate.split("-").reverse().join(".") === selectedDate;
        const active = new Map(currentRows.filter(change => currentPlan && !change.pending)
            .map(change => [String(change.employee_id), change]));
        const marked = new Set(conflicts.filter(conflict => currentPlan && !conflict.needs_publish)
            .map(conflict => seatKey(conflict.employee_id, conflict.equipment, conflict.shift, conflict.position)));
        root.querySelectorAll(".deputy-crew-position[data-search-employee], .deputy-employee-card[data-search-employee]").forEach(slot => {
            const employee = slot.querySelector(".deputy-employee-main");
            if (!employee) return;
            let badge = employee.querySelector("[data-watch-shift-slot]");
            const {searchEmployee, searchEquipment, searchShift, searchPosition} = slot.dataset;
            const change = active.get(searchEmployee);
            const conflict = marked.has(seatKey(searchEmployee, searchEquipment, searchShift, searchPosition));
            if (!change) {
                if (badge) badge.remove();
                return;
            }
            if (!badge) {
                badge = document.createElement("small");
                badge.dataset.watchShiftSlot = "";
                employee.appendChild(badge);
            }
            badge.classList.toggle("is-shift-conflict", conflict);
            const label = change.checkout_label || change.until_move_out ? "Временно " : "На вахте ";
            const text = (conflict ? "⚠ " : "") + label + change.shift_label.toLowerCase();
            if (badge.textContent !== text) badge.textContent = text;
        });
    }

    function renderConflicts() {
        if (!conflictsPanel) return;
        conflictCount.textContent = conflicts.length;
        conflictsPanel.hidden = !conflicts.length;
        if (!conflicts.length) conflictsPanel.open = false;
        conflictList.replaceChildren(...conflicts.map(conflict => {
            const item = document.createElement("li");
            const label = document.createElement("strong");
            label.textContent = conflict.employee;
            const detail = document.createElement("span");
            const shift = conflict.shift === "day" ? "день" : "ночь";
            const plannedShift = conflict.shift_label.toLowerCase();
            const timing = conflict.checkout_label
                ? " · Временно " + plannedShift + " до " + conflict.checkout_label
                : conflict.until_move_out
                    ? " · Временно " + plannedShift + " до фактического выселения"
                    : " · На вахте " + plannedShift;
            detail.textContent = conflict.category + " № " + conflict.number + " · На технике " + shift + timing +
                (conflict.needs_publish ? " · Черновик исправлен, нужна публикация" : "");
            const action = document.createElement("button");
            action.type = "button";
            action.className = "admin-button admin-button-secondary";
            action.textContent = conflict.needs_publish ? "Открыть черновик" : "Открыть назначение";
            action.setAttribute("aria-label", action.textContent + " · " + conflict.employee + " · " + conflict.number);
            action.addEventListener("click", () => root.dispatchEvent(new CustomEvent("deputy:open-shift-conflict", {detail: conflict})));
            item.append(label, detail, action);
            return item;
        }));
    }

    function boardBusy() {
        return root?.querySelector(".is-dragging, dialog[open]");
    }

    async function refresh() {
        if (document.hidden || boardBusy()) return;
        if (loading) {
            refreshRequested = true;
            return;
        }
        loading = true;
        const address = location.href;
        const url = new URL(address);
        url.searchParams.set("watch_shift_changes", "1");
        try {
            const response = await fetch(url, {cache: "no-store"});
            if (!response.ok || response.redirected) return;
            const data = await response.json();
            if (!Array.isArray(data.rows) || boardBusy() || location.href !== address) return;
            currentRows = data.rows;
            conflicts = data.conflicts || [];
            annotateCrew();
            const housing = data.housing_conflicts || [];
            const renderKey = JSON.stringify([currentRows, conflicts, housing]);
            if (previous === renderKey) return;
            previous = renderKey;
            const items = currentRows.map(change => {
                const item = document.createElement("li");
                const ending = change.checkout_label ? " до выезда " + change.checkout_label
                    : change.until_move_out ? " до фактического выселения" : " — " + change.ends_on;
                item.textContent = change.employee + " · " + change.shift_label + " · " +
                    change.effective_on + ending + (change.pending ? " · запланировано" : "");
                return item;
            });
            list.replaceChildren(...items);
            panel.hidden = !currentRows.length;
            if (deputy) {
                deputy.hidden = !currentRows.length && !conflicts.length && !housing.length;
                const section = deputy.querySelector("[data-housing-conflicts]");
                if (section) {
                    section.hidden = !housing.length;
                    section.querySelector("[data-housing-count]").textContent = String(housing.length);
                    section.querySelector("[data-housing-rows]").replaceChildren(...housing.map(issue => {
                        const row = document.createElement("li");
                        const names = document.createElement("span");
                        names.textContent = issue.employees.join(", ");
                        row.append(issue.location, names);
                        return row;
                    }));
                }
                renderConflicts();
            }
        } catch {
            // Keep the last confirmed state until the next successful read.
        } finally {
            loading = false;
            if (refreshRequested) {
                refreshRequested = false;
                refresh();
            }
        }
    }

    if (root) {
        root.addEventListener("deputy:placement-rendered", annotateCrew);
        root.addEventListener("deputy:placement-changed", () => {
            annotateCrew();
            requestAnimationFrame(refresh);
        });
    }
    refresh();
    window.setInterval(refresh, 10000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
})();
