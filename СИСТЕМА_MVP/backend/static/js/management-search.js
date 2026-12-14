// Both the list and the board replace their input when fresh data arrives.
window.bindManagementSearch = function (getInput, signal) {
    "use strict";
    let lastEscape = null;
    function clear(input) {
        lastEscape = null;
        input.value = "";
        input.dispatchEvent(new Event("input", {bubbles: true}));
        input.focus({preventScroll: true});
    }
    document.addEventListener("click", event => {
        if (!event.target.closest("[data-management-search-clear]")) return;
        const input = getInput();
        if (input?.isConnected) clear(input);
    }, {signal});
    document.addEventListener("keydown", event => {
        const input = getInput();
        const active = document.activeElement;
        if (!input?.isConnected || event.defaultPrevented || event.isComposing || event.keyCode === 229 ||
            event.ctrlKey || event.altKey || event.metaKey ||
            (active !== input && (active.isContentEditable ||
                active.closest("input,textarea,select,[role=textbox],[role=combobox],[role=listbox],[role=slider]"))) ||
            Array.from(document.querySelectorAll("dialog[open], [role=dialog], [aria-modal=true]"))
                .some(dialog => dialog.getClientRects().length)) {
            lastEscape = null;
            return;
        }
        if (event.key === "Escape" && input.value) {
            event.preventDefault();
            if (event.repeat) return;
            if (lastEscape !== null && event.timeStamp - lastEscape <= 500) clear(input);
            else lastEscape = event.timeStamp;
            return;
        }
        lastEscape = null;
        if (active === input || event.key.length !== 1 || !event.key.trim() ||
            (input.maxLength > 0 && input.value.length >= input.maxLength)) return;
        event.preventDefault();
        input.value += event.key;
        input.focus({preventScroll: true});
        input.setSelectionRange(input.value.length, input.value.length);
        input.dispatchEvent(new Event("input", {bubbles: true}));
        input.scrollIntoView({block: "center", inline: "nearest"});
    }, {signal});
};
