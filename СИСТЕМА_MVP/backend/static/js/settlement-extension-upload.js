(function () {
    const form = document.querySelector("[data-extension-upload]");
    if (!form || typeof form.requestSubmit !== "function") return;
    const input = form.querySelector('input[type="file"]');
    const submit = form.querySelector("[data-preview-submit]");
    const progress = form.querySelector("[data-preview-progress]");
    submit.hidden = true;
    form.querySelector("[data-preview-hint]").hidden = false;

    input.addEventListener("change", function () {
        if (input.files.length) form.requestSubmit();
    });
    form.addEventListener("submit", function () {
        progress.textContent = "Проверяем файл…";
    });
    window.addEventListener("pageshow", function (event) {
        if (event.persisted) {
            input.value = "";
            progress.textContent = "";
        }
    });
}());
