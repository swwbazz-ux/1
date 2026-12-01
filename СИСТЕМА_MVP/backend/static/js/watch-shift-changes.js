(() => {
    const panel = document.querySelector("[data-watch-shift-list]");
    if (!panel) return;
    const list = panel.querySelector("[data-watch-shift-rows]");
    const url = new URL(location.href);
    url.searchParams.set("watch_shift_changes", "1");
    let pending = false;
    let previous = "";
    function annotateCrew(rows) {
        const toolbarDate = document.querySelector("[data-category-nav]")?.dataset.currentDate;
        const selectedDate = document.querySelector("[data-work-date]")?.textContent.trim();
        const currentPlan = toolbarDate && toolbarDate.split("-").reverse().join(".") === selectedDate;
        const active = new Map(rows.filter(change => currentPlan && !change.pending)
            .map(change => [String(change.employee_id), change]));
        document.querySelectorAll(".deputy-crew-position[data-search-employee]").forEach(slot => {
            const employee = slot.querySelector(".deputy-employee-main");
            if (!employee) return;
            let badge = employee.querySelector("[data-watch-shift-slot]");
            const change = active.get(slot.dataset.searchEmployee);
            if (!change) {
                if (badge) badge.remove();
                return;
            }
            if (!badge) {
                badge = document.createElement("small");
                badge.dataset.watchShiftSlot = "";
                employee.appendChild(badge);
            }
            const differs = slot.dataset.searchShift !== change.shift_type;
            const label = "На вахте " + change.shift_label.toLowerCase() +
                (differs ? " · сверить технику" : "");
            if (badge.textContent !== label) badge.textContent = label;
        });
    }

    async function refresh() {
        if (document.hidden || pending) return;
        pending = true;
        try {
            const response = await fetch(url, {cache: "no-store"});
            if (!response.ok || response.redirected) return;
            const {rows} = await response.json();
            if (!Array.isArray(rows)) return;
            annotateCrew(rows);
            const renderKey = JSON.stringify(rows);
            if (previous === renderKey) return;
            const items = rows.map(change => {
                const item = document.createElement("li");
                item.textContent = change.employee + " · " + change.shift_label + " · " +
                    change.effective_on + " — " + change.ends_on + (change.pending ? " · запланировано" : "");
                return item;
            });
            previous = renderKey;
            list.replaceChildren(...items);
            panel.hidden = !rows.length;
        } catch {
            // Keep the last confirmed list until the next successful read.
        } finally {
            pending = false;
        }
    }
    window.setInterval(refresh, 10000);
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
})();
