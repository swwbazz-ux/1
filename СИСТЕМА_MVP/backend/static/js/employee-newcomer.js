// Dynamic lists, swaps and the shared equipment dialog reuse their DOM nodes.
window.renderNewcomer = function (container, label, compact = false) {
    if (!container) return;
    let badge = container.querySelector(":scope > .newcomer-badge");
    if (!label) {
        badge?.remove();
        return;
    }
    if (!badge) {
        badge = document.createElement("span");
        badge.className = "newcomer-badge";
        container.appendChild(badge);
    }
    const first = label === "Первая вахта";
    badge.dataset.newcomer = first ? "first" : "new";
    badge.title = label;
    badge.textContent = compact && first ? "1-я вахта" : label;
};
