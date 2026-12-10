(() => {
    document.querySelectorAll("[data-pilot-copy-panel]").forEach((panel) => {
        const input = panel.querySelector("[data-pilot-url]");
        const status = panel.querySelector("[data-pilot-copy-status]");
        panel.querySelector("[data-pilot-copy]").addEventListener("click", async () => {
            try {
                await navigator.clipboard.writeText(input.value);
                status.textContent = "Ссылка скопирована.";
            } catch {
                input.focus();
                input.select();
                status.textContent = "Ссылка выделена. Скопируйте её.";
            }
        });
    });
})();
