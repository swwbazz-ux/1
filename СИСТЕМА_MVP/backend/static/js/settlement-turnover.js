(() => {
    const root = document.querySelector("[data-settlement-root]");
    if (!root) return;
    const next = root.querySelector('[data-map-mode="next"]');
    for (const button of root.querySelectorAll("[data-turnover-open]")) {
        const dialog = document.getElementById(button.getAttribute("aria-controls"));
        const active = button.dataset.turnoverOpen === "active";
        const form = dialog.querySelector("form");
        const submit = form.querySelector('[type="submit"]');
        const host = form.querySelector("[data-turnover-url]");
        const count = button.querySelector("b");
        let request, timer;

        function update() {
            const review = host.querySelector(".turnover");
            const held = root.classList.contains("is-control-held");
            submit.disabled = true;
            if (!review) return;
            const group = form.elements.departure_board?.checked ? Number(review.dataset.group) : 0;
            const left = group + review.querySelectorAll("[name=left_stay]:checked").length;
            const arrived = review.querySelectorAll("[name=arrived_bed]:checked").length;
            let released = 0, incoming = 0;
            if (!held && form.elements.reviewed) form.elements.reviewed.checked = false;
            for (const box of form.querySelectorAll('input[type="checkbox"]')) box.disabled = !held;
            for (const wave of review.querySelectorAll("[data-wave]")) {
                const enabled = held && wave.dataset.ready === "yes";
                const boxes = wave.querySelectorAll("[name=wave_bed]");
                const selected = wave.querySelectorAll("[name=wave_bed]:checked").length;
                const only = wave.querySelector("[data-wave-only]")?.checked;
                const all = wave.querySelector("[data-select-wave]");
                all.indeterminate = selected > 0 && selected < boxes.length;
                all.checked = selected > 0 && selected === boxes.length;
                wave.querySelector("[data-wave-count]").textContent = selected + " из " + boxes.length;
                for (const field of wave.querySelectorAll("input")) {
                    field.disabled = !enabled || Boolean(only && field.hasAttribute("data-wave-arrival"));
                    if (field.type === "time") field.required = selected > 0 && !field.disabled;
                }
                if (!enabled) continue;
                released += selected;
                if (!only) incoming += selected;
            }
            const summary = review.querySelector("[data-turnover-summary]");
            if (summary) {
                summary.textContent = released ? "Подтверждаю освобождение мест — " + released +
                    ", заезд — " + (incoming + arrived) + (left ? ", выезд — " + left : "") +
                    ". Фактическое время сверено." : "Сверил места. Подтверждаю выезд — " + left +
                    (active ? ", заезд — " + arrived : "") + ". Без отметки проживание сохранится.";
            }
            review.querySelector("[data-turnover-hint]").hidden = held;
            submit.disabled = !held || (active && !left && !arrived && !released) ||
                Boolean(form.elements.reviewed && !form.elements.reviewed.checked);
        }

        async function refresh() {
            request?.abort();
            const controller = new AbortController();
            request = controller;
            const opened = dialog.open;
            if (opened) {
                host.textContent = "Проверяем проживание, план и продления…";
                submit.disabled = true;
            }
            try {
                const response = await fetch(host.dataset.turnoverUrl, {
                    credentials: "same-origin", cache: "no-store", signal: controller.signal,
                });
                if (!response.ok || response.redirected) throw Error();
                const template = document.createElement("template");
                template.innerHTML = await response.text();
                if (controller.signal.aborted) return;
                const review = template.content.querySelector(".turnover");
                if (!review || !review.querySelector("[name=turnover_signature]")) throw Error();
                count.textContent = review.dataset.count;
                button.classList.toggle("has-turnover", Number(review.dataset.count) > 0);
                if (!opened || !dialog.open) return;
                if (review.dataset.revision !== form.elements.revision.value) {
                    host.textContent = "План изменился. Обновите карту и откройте сверку снова.";
                    return;
                }
                host.replaceChildren(review);
                update();
            } catch {
                if (controller.signal.aborted) return;
                count.textContent = "?";
                if (opened) host.textContent = "Не удалось сверить места. Обновите карту и повторите сверку.";
            }
        }

        function showSelectedBoard() {
            button.hidden = (next?.getAttribute("aria-pressed") === "true") === active;
            if (!button.hidden && !dialog.open) refresh();
        }
        if (next) new MutationObserver(showSelectedBoard).observe(next, {
            attributes: true, attributeFilter: ["aria-pressed"],
        });
        showSelectedBoard();
        button.addEventListener("click", () => dialog.showModal());
        // The standard activation button and drag-and-drop open the same dialog.
        new MutationObserver(() => {
            if (dialog.open) refresh();
            else {
                request?.abort();
                host.replaceChildren();
                submit.disabled = true;
            }
        }).observe(dialog, {attributes: true, attributeFilter: ["open"]});
        new MutationObserver(() => {
            if (dialog.open) update();
        }).observe(root, {attributes: true, attributeFilter: ["class"]});
        form.addEventListener("change", event => {
            if (event.target.matches("[data-select-wave]")) {
                const wave = event.target.closest("[data-wave]");
                for (const box of wave.querySelectorAll("[name=wave_bed]:enabled")) box.checked = event.target.checked;
            }
            if (event.target.name !== "reviewed" && form.elements.reviewed) form.elements.reviewed.checked = false;
            update();
        });
        host.addEventListener("input", event => {
            if (event.target.matches('[data-wave] input[type="time"]')) {
                form.elements.reviewed.checked = false;
                update();
                return;
            }
            if (!event.target.matches("[data-turnover-filter]")) return;
            const key = text => text.toLowerCase().replaceAll("ё", "е").replace(/[\s\-·№]/g, "");
            const term = key(event.target.value);
            let visible = 0;
            for (const row of host.querySelectorAll("[data-turnover-row]")) {
                row.hidden = !key(row.textContent).includes(term);
                if (!row.hidden) visible++;
            }
            host.querySelector("[data-turnover-empty]").hidden = visible > 0;
        });
        host.addEventListener("keydown", event => {
            if (event.key === "Enter" && event.target.matches("[data-turnover-filter]")) event.preventDefault();
        });
        for (const name of ["settlement:preparation-updated", "settlement:checked-in", "settlement:layout-updated"]) {
            root.addEventListener(name, () => {
                clearTimeout(timer);
                timer = setTimeout(() => {
                    if (!button.hidden && !dialog.open) refresh();
                }, 400);
            }, true);
        }
    }
})();
