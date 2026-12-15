(() => {
    if (!("hidePopover" in HTMLElement.prototype)) return;

    // В печатной версии операции идут после таблицы. Открытое окно перекрыло бы её.
    window.addEventListener("beforeprint", () => {
        document.querySelectorAll(".pilot-work-detail:popover-open").forEach(panel => panel.hidePopover());
    }, {signal: window.ManagementTabs?.signal});

    document.querySelectorAll(".pilot-work-detail").forEach(panel => {
        panel.addEventListener("beforetoggle", event => {
            if (event.newState === "closed") panel.scrollTop = 0;
        });
    });
})();
