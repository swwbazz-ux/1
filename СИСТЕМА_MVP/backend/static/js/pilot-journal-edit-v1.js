(() => {
    const form = document.querySelector("[data-pilot-entry]");
    if (!form) return;
    const signal = window.ManagementTabs?.signal;
    const state = form.querySelector("[data-pilot-save-state]");
    const values = () => new URLSearchParams(new FormData(form)).toString();
    const initialValues = values();
    let dirty = form.hasAttribute("data-pilot-unsaved");
    form.addEventListener("input", () => {
        dirty = form.hasAttribute("data-pilot-unsaved") || values() !== initialValues;
        state.textContent = dirty ? "Изменения не сохранены" : "";
    });
    form.addEventListener("submit", () => { dirty = false; });
    window.addEventListener("beforeunload", (event) => {
        if (!dirty) return;
        event.preventDefault();
        event.returnValue = "";
    }, {signal});
    document.addEventListener("click", (event) => {
        const tab = event.target.closest("[data-management-tab]");
        if (dirty && tab) event.stopPropagation();
    }, {capture: true, signal});
})();
