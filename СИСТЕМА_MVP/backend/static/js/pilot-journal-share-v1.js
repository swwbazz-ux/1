(() => {
    const button = document.querySelector("[data-pilot-copy]");
    if (!button) return;
    button.addEventListener("click", async () => {
        const input = document.getElementById("pilot-share-url");
        const status = document.querySelector("[data-pilot-copy-status]");
        try {
            await navigator.clipboard.writeText(input.value);
            status.textContent = "Ссылка скопирована.";
        } catch {
            input.focus();
            input.select();
            status.textContent = "Ссылка выделена. Скопируйте её.";
        }
    });
})();
