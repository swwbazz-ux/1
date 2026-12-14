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

(function () {
    const page = document.querySelector(".arrival-import");
    if (!page || !page.querySelector("[data-extension-decision]")) return;
    let saving = false;

    function showOffWatch() {
        const group = page.querySelector("#off-watch");
        if (group && location.hash === "#off-watch") {
            group.open = true;
            group.scrollIntoView({block: "nearest"});
        }
    }
    showOffWatch();

    page.addEventListener("click", event => {
        const button = event.target.closest("[data-extension-leave], [data-extension-close]");
        if (!button || saving) return;
        const dialog = button.form.querySelector("dialog");
        if (button.hasAttribute("data-extension-leave")) dialog.showModal();
        else dialog.close();
    });

    page.addEventListener("submit", async event => {
        const form = event.target;
        if (!form.matches("[data-extension-decision]")) return;
        event.preventDefault();
        if (saving) return;
        const dialog = form.querySelector("dialog");
        if (dialog && !dialog.open) return;
        const panel = form.closest("#preparation-extensions");
        const error = form.querySelector('[role="alert"]');
        error.hidden = true;
        const data = new FormData(form);
        saving = true;
        panel.querySelectorAll("button").forEach(button => { button.disabled = true; });
        try {
            const response = await fetch(window.location.href, {
                method: "POST", body: data, headers: {"X-Requested-With": "XMLHttpRequest"},
            });
            if (response.redirected) throw new Error("Сессия истекла. Войдите заново.");
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || "Проверьте статус сотрудника.");
            const next = new DOMParser().parseFromString(result.html, "text/html").querySelector("#preparation-extensions");
            if (!next) throw new Error("Обновите страницу, чтобы проверить статус.");
            // Preserve unsaved dates and expanded groups for the other residents.
            panel.querySelectorAll('input[type="date"]').forEach(input => {
                const replacement = next.querySelector('input[type="date"][name="' + input.name + '"]');
                if (replacement) replacement.value = input.value;
            });
            panel.querySelectorAll("[data-extension-group]").forEach(group => {
                const replacement = next.querySelector('[data-extension-group="' + group.dataset.extensionGroup + '"]');
                if (replacement) replacement.open = group.open;
            });
            const target = next.querySelector('[data-extension-employee="' + data.get("employee") + '"]');
            if (target) target.closest("[data-extension-group]").open = true;
            dialog?.close();
            panel.replaceWith(next);
            const notice = next.querySelector("[data-extension-notice]");
            notice.textContent = result.message;
            notice.hidden = false;
            setTimeout(() => { notice.hidden = true; }, 4000);
            const focus = target?.querySelector("a, button, input[type=date]") || next.querySelector("summary");
            focus?.focus({preventScroll: true});
            focus?.scrollIntoView({block: "nearest"});
        } catch (failure) {
            dialog?.close();
            error.textContent = failure instanceof TypeError || failure instanceof SyntaxError
                ? "Не удалось проверить результат. Обновите список перед повтором." : failure.message;
            error.hidden = false;
        } finally {
            saving = false;
            panel.querySelectorAll("button").forEach(button => { button.disabled = false; });
        }
    });
}());
