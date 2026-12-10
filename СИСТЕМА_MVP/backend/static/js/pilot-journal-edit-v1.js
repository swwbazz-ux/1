(() => {
    const form = document.querySelector("[data-pilot-entry]");
    if (!form) return;
    const signal = window.ManagementTabs?.signal;
    let dirty = false;
    form.addEventListener("input", () => { dirty = true; });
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
