(() => {
    window.prepareArrivalDecision = (dialog, url, employee, revision, declined, saved) => {
        const panel = dialog.querySelector("[data-arrival-actions]");
        if (!panel) return;
        panel.hidden = !url;
        if (!url) return;
        const error = panel.querySelector("[data-arrival-error]");
        error.hidden = true;
        panel.querySelector("[data-arrival-title]").textContent = declined ? "Не заезжает" : "Нет в списке заезда";
        panel.querySelector("[data-arrival-description]").textContent = declined
            ? "Сотрудник снова появится в подборе. Заезд нужно будет подтвердить отдельно."
            : "Подтвердите приезд для этой вахты или выберите «Не заезжает», чтобы убрать сотрудника из подбора. Вернуть его можно поиском в разделе «Без техники».";
        const buttons = panel.querySelectorAll("[data-decision]");
        buttons.forEach(button => {
            button.hidden = (button.dataset.decision === "restore") !== declined;
            button.disabled = false;
            button.onclick = async () => {
                const data = new FormData();
                data.set("csrfmiddlewaretoken", panel.querySelector("[name=csrfmiddlewaretoken]").value);
                data.set("employee", employee);
                data.set("revision", revision);
                data.set("decision", button.dataset.decision);
                buttons.forEach(item => item.disabled = true);
                try {
                    const response = await fetch(url, {method: "POST", body: data});
                    const result = await response.json();
                    if (!response.ok || !result.ok) {
                        error.textContent = result.error || "Проверьте доступ к заезду.";
                        error.hidden = false;
                        return;
                    }
                    saved(button.dataset.decision);
                } catch {
                    error.textContent = "Не удалось проверить результат. Обновите список.";
                    error.hidden = false;
                } finally {
                    buttons.forEach(item => item.disabled = false);
                }
            };
        });
    };
})();
