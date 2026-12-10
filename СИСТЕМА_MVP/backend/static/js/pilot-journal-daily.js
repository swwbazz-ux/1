(() => {
    const button = document.querySelector("[data-copy-daily]");
    const report = document.querySelector("[data-daily-report]");
    if (!button || !report) return;

    button.addEventListener("click", async () => {
        const status = document.querySelector("[data-daily-copy-status]");
        try {
            const paragraphs = [...report.querySelector(".pilot-letterhead").children]
                .map(item => item.innerText.trim());
            for (const shift of report.querySelectorAll(".pilot-daypart")) {
                paragraphs.push("", shift.querySelector("h3").innerText);
                const facts = shift.querySelector("dl");
                if (facts) {
                    for (const label of facts.querySelectorAll("dt")) {
                        paragraphs.push(label.innerText + " — " + label.nextElementSibling.innerText);
                    }
                } else {
                    paragraphs.push(...[...shift.querySelectorAll("p")].map(item => item.innerText));
                }
            }
            paragraphs.push("", report.querySelector(".pilot-issued").innerText);
            await navigator.clipboard.writeText(paragraphs.join("\n"));
            status.textContent = "Доклад скопирован.";
        } catch {
            const range = document.createRange();
            range.selectNodeContents(report);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            status.textContent = "Текст доклада выделен. Выберите «Копировать».";
        }
    });
})();
