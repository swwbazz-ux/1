(() => {
    const form = document.querySelector("[data-daily-date]");
    if (!form) return;

    const date = form.elements.day;
    const button = document.querySelector("[data-copy-daily]");
    const report = document.querySelector("[data-daily-report]");
    const apply = form.querySelector("[data-date-apply]");
    let typingDate = false;
    date.addEventListener("keydown", event => {
        if (event.altKey && event.key === "ArrowDown") typingDate = false;
        else if (/^\d$/.test(event.key) || ["ArrowUp", "ArrowDown", "Backspace", "Delete"].includes(event.key)) typingDate = true;
        else if (event.key === "Enter" && typingDate) {
            event.preventDefault();
            form.requestSubmit();
        }
    });
    date.addEventListener("pointerdown", () => { typingDate = false; });
    date.addEventListener("input", () => {
        apply.hidden = !typingDate || date.value === date.defaultValue;
        if (button) button.disabled = date.value !== date.defaultValue;
    });
    date.addEventListener("change", () => {
        if (!typingDate && date.checkValidity() && date.value !== date.defaultValue) form.requestSubmit();
    });
    // History navigation can restore an input's last edit over the original report.
    window.addEventListener("pageshow", () => {
        if (!form.isConnected) return;
        date.value = date.defaultValue;
        typingDate = false;
        apply.hidden = true;
        if (button) button.disabled = false;
    }, {signal: window.ManagementTabs?.signal});
    if (!button || !report) return;

    function reportText() {
        const paragraphs = [...report.querySelectorAll(".pilot-letterhead > p, .pilot-letterhead > h2")]
            .map(item => item.textContent.trim());
        for (const shift of report.querySelectorAll(".pilot-daypart")) {
            paragraphs.push("", shift.querySelector("h3").textContent.trim());
            const facts = shift.querySelector("dl");
            if (facts) {
                const phase = shift.querySelector(".pilot-live-phase");
                if (phase) paragraphs.push(phase.textContent);
                for (const label of facts.querySelectorAll("dt")) {
                    paragraphs.push(label.innerText + " — " + label.nextElementSibling.innerText);
                }
            } else {
                paragraphs.push(...[...shift.querySelectorAll(":scope > p")].map(item => item.innerText));
            }
            const interventions = shift.querySelectorAll("[data-pilot-intervention]");
            if (interventions.length) {
                paragraphs.push("Вмешательства ответственного");
                paragraphs.push(...Array.from(interventions, item => item.textContent.trim()));
            }
        }
        paragraphs.push("", report.querySelector(".pilot-issued").innerText);
        return paragraphs.join("\n");
    }

    button.addEventListener("click", async () => {
        const status = document.querySelector("[data-daily-copy-status]");
        const fallback = document.querySelector("[data-copy-fallback]");
        const text = reportText();
        try {
            await navigator.clipboard.writeText(text);
            fallback.hidden = true;
            const day = report.querySelector(".pilot-report-date time").textContent;
            status.textContent = "Скопирован текст доклада за " + day;
        } catch {
            fallback.value = text;
            fallback.hidden = false;
            fallback.focus();
            fallback.select();
            status.textContent = "Текст доклада выделен. Выберите «Копировать».";
        }
    });
})();
