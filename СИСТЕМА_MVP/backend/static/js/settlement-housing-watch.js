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
})();
