(() => {
    const preview = document.querySelector("[data-downtime-preview]");
    if (!preview) return;

    const editor = document.querySelector("[data-downtime-preview-editor]");
    const draft = preview.querySelector("[data-downtime-draft]");
    const edited = preview.querySelector("[data-downtime-editing]");
    const sample = draft || edited;
    const list = preview.querySelector("[data-downtime-order-list]");
    const switcher = preview.querySelector("[data-downtime-preview-switch]");
    if (editor && sample) {
        if (switcher) {
            const draftKey = `dispatcher-downtime-preview-draft:${location.pathname}`;
            const fields = ["name", "short_label"];
            try {
                const pending = JSON.parse(sessionStorage.getItem(draftKey));
                if (pending) {
                    fields.forEach(name => {
                        const field = editor.elements[name];
                        if (field && !field.disabled && name in pending.values) field.value = pending.values[name];
                    });
                    const state = Array.from(editor.querySelectorAll('input[name="equipment_state"]'))
                        .find(input => input.value === pending.state);
                    if (state && !state.matches(":disabled")) state.checked = true;
                }
            } catch {
                // The editor remains usable when browser storage is unavailable.
            }
            editor.addEventListener("input", () => {
                const values = {};
                fields.forEach(name => {
                    const field = editor.elements[name];
                    if (field && !field.disabled) values[name] = field.value;
                });
                try {
                    sessionStorage.setItem(draftKey, JSON.stringify({
                        values,
                        state: editor.querySelector('input[name="equipment_state"]:checked')?.value,
                    }));
                } catch {
                    // The form still holds the entered values.
                }
            });
            editor.addEventListener("submit", () => {
                try {
                    sessionStorage.removeItem(draftKey);
                } catch {
                    // The server can still process the submitted form.
                }
            });
        }
        const label = sample.querySelector("[data-downtime-label]");
        const savedLabel = label.textContent;
        const savedTone = sample.dataset.tone || "gray";
        const updateSample = () => {
            const wasHidden = draft?.hidden;
            const text = editor.elements.short_label?.value.trim() || editor.elements.name.value.trim();
            const color = editor.querySelector(".downtime-state-choice input:checked + span i")?.dataset.tone;
            label.textContent = text || savedLabel;
            sample.dataset.tone = color || savedTone;
            if (draft) {
                draft.hidden = !text;
                if (wasHidden && !draft.hidden) list.scrollTop = list.scrollHeight;
            }
        };
        editor.addEventListener("input", updateSample);
        updateSample();
    }

    const form = preview.querySelector("[data-downtime-order-form]");
    if (!form) return;
    const notice = preview.querySelector("[data-downtime-order-status]");
    const items = () => Array.from(list.querySelectorAll("[data-downtime-id]"));
    let dragged = null;
    let saving = false;

    function showStatus(message, failed = false) {
        notice.hidden = false;
        notice.textContent = message;
        notice.classList.toggle("is-error", failed);
    }

    function clearDropTarget() {
        list.querySelector(".is-drop-target")?.classList.remove("is-drop-target");
    }

    async function move(source, target) {
        if (saving || !source || !target || source === target) return;
        const previous = items();
        const next = previous.filter(item => item !== source);
        next.splice(previous.indexOf(target), 0, source);
        const data = new FormData(form);
        data.set("action", "reorder");
        data.set("moved", source.dataset.downtimeId);
        previous.forEach(item => data.append("previous", item.dataset.downtimeId));
        next.forEach(item => data.append("ordered", item.dataset.downtimeId));

        saving = true;
        list.setAttribute("aria-busy", "true");
        showStatus("Сохраняем порядок…");
        try {
            const response = await fetch(form.action, {method: "POST", body: data, redirect: "error"});
            const result = await response.json();
            if (!response.ok || !result.ok) {
                showStatus(result.error || "Порядок не сохранён. Повторите попытку.", true);
                return;
            }
            const restoreFocus = document.activeElement === source;
            next.forEach(item => list.insertBefore(item, draft));
            if (restoreFocus) source.focus({preventScroll: true});
            showStatus("Порядок кнопок сохранён.");
        } catch {
            showStatus("Не удалось подтвердить сохранение. Проверьте связь и откройте раздел заново.", true);
        } finally {
            saving = false;
            list.removeAttribute("aria-busy");
        }
    }

    list.addEventListener("dragstart", event => {
        dragged = event.target.closest("[data-downtime-id]");
        if (!dragged || saving) {
            event.preventDefault();
            dragged = null;
            return;
        }
        dragged.classList.add("is-dragging-reason");
        event.dataTransfer.effectAllowed = "move";
        event.dataTransfer.setData("text/plain", dragged.dataset.downtimeId);
    });
    list.addEventListener("dragover", event => {
        const target = event.target.closest("[data-downtime-id]");
        if (!dragged || !target || target === dragged) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        clearDropTarget();
        target.classList.add("is-drop-target");
    });
    list.addEventListener("dragleave", event => {
        if (!list.contains(event.relatedTarget)) clearDropTarget();
    });
    list.addEventListener("drop", event => {
        if (!dragged) return;
        event.preventDefault();
        clearDropTarget();
        move(dragged, event.target.closest("[data-downtime-id]"));
    });
    list.addEventListener("dragend", () => {
        dragged?.classList.remove("is-dragging-reason");
        dragged = null;
        clearDropTarget();
    });
    list.addEventListener("keydown", event => {
        if (!event.altKey || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
        const current = event.target.closest("[data-downtime-id]");
        if (!current) return;
        const shift = event.key === "ArrowUp" ? -1 : 1;
        const buttons = items();
        event.preventDefault();
        move(current, buttons[buttons.indexOf(current) + shift]);
    });
})();
