// Снимок всей своей техники. Источник общий с Excel, без экранных фильтров и прокрутки.
(() => {
    "use strict";

    function sheetPng(report) {
        const canvas = document.createElement("canvas");
        const ctx = canvas.getContext("2d", {alpha: false});
        const edges = [0, 238, 370, 685, 1000];
        const width = edges[4];
        const heading = 64, header = 44, line = 25, inset = 12;
        const font = (bold, size = 20) => (bold ? "bold " : "") + size + "px Arial, sans-serif";

        // Переносим даже двойные фамилии, не обрезая инициалы.
        function wrap(text, column, bold, endColumn = column + 1) {
            ctx.font = font(bold);
            const limit = edges[endColumn] - edges[column] - inset * 2;
            const result = [];
            for (const part of text.split("\n")) {
                let rest = part;
                while (ctx.measureText(rest).width > limit) {
                    let end = 1;
                    while (end < rest.length && ctx.measureText(rest.slice(0, end + 1)).width <= limit) end++;
                    const gap = rest.lastIndexOf(" ", end);
                    if (gap > 0) end = gap;
                    result.push(rest.slice(0, end));
                    rest = rest.slice(end).trimStart();
                }
                result.push(rest);
            }
            return result;
        }

        const rows = report.rows.map(row => {
            const cells = [
                wrap(row.type + (row.repair ? "\nВ РЕМОНТЕ" : ""), 0, row.repair),
                wrap(row.number, 1, true), wrap(row.day, 2), wrap(row.night, 3)
            ];
            return {cells, type: row.type, repair: row.repair,
                height: 12 + line * Math.max(...cells.map(cell => cell.length))};
        });
        const separate = report.plan_id === "reserve";
        const reserve = (report.reserve || []).map(group => {
            const profession = wrap(group.profession, 0, true, 2);
            // Сначала переносим целые фамилии с инициалами между строками.
            const names = wrap(group.names.map(name => name.replaceAll(" ", "\u00a0")).join(", "), 2, false, 4)
                .map(text => text.replaceAll("\u00a0", " "));
            return {profession, names, height: 12 + line * Math.max(profession.length, names.length)};
        });
        const columns = rows.length ? report.columns : [];
        const fleetHeight = (columns.length ? header : 0) + rows.reduce((sum, row) => sum + row.height, 0);
        const reserveHeading = reserve.length && !separate ? header : 0;
        const height = heading + fleetHeight + reserveHeading + reserve.reduce((sum, row) => sum + row.height, 0);
        // Ограничиваем память браузера на телефоне даже для длинной расстановки.
        const scale = Math.min(1.5, 16000 / height, Math.sqrt(12000000 / (width * height)));
        canvas.width = Math.ceil(width * scale);
        canvas.height = Math.ceil(height * scale);
        ctx.scale(canvas.width / width, canvas.height / height);
        ctx.fillStyle = "#fff";
        ctx.fillRect(0, 0, width, height);
        ctx.textBaseline = "middle";
        ctx.fillStyle = "#17242b";
        ctx.font = font(true, 26);
        ctx.fillText((separate ? "Резерв на " : "Расстановка на ") + report.date, inset, heading / 2);
        ctx.font = font(true, 19);
        ctx.fillText(report.status, edges[2] + inset, heading / 2, edges[3] - edges[2] - 2 * inset);
        ctx.textAlign = "right";
        ctx.fillStyle = "#44505a";
        ctx.font = font(false, 18);
        ctx.fillText("Выгружено " + report.generated, width - inset, heading / 2);

        let top = heading;
        ctx.textAlign = "center";
        ctx.font = font(true);
        columns.forEach((title, col) => {
            ctx.fillStyle = ["#eef2f3", "#eef2f3", "#fff1ce", "#344251"][col];
            ctx.fillRect(edges[col], top, edges[col + 1] - edges[col], header);
            ctx.fillStyle = col === 3 ? "#fff" : "#182731";
            ctx.fillText(title, (edges[col] + edges[col + 1]) / 2, top + header / 2);
        });
        if (columns.length) top += header;
        let previousType;
        for (const row of rows) {
            if (row.repair) {
                ctx.fillStyle = "#ffe680";
                ctx.fillRect(0, top, width, row.height);
            }
            const boundary = row.type !== previousType;
            ctx.fillStyle = boundary ? "#42545c" : "#b3bfc5";
            ctx.fillRect(0, top, width, boundary ? 2 : 1);
            previousType = row.type;
            row.cells.forEach((lines, col) => {
                ctx.textAlign = col < 2 ? "center" : "left";
                ctx.font = font(col === 1 || (col === 0 && row.repair));
                const x = col < 2 ? (edges[col] + edges[col + 1]) / 2 : edges[col] + inset;
                const y = top + (row.height - (lines.length - 1) * line) / 2 + 1;
                lines.forEach((text, index) => {
                    ctx.fillStyle = col === 0 && row.repair ? "#583500" : "#15232b";
                    ctx.fillText(text, x, y + index * line);
                });
            });
            top += row.height;
        }
        ctx.fillStyle = "#93a4ad";
        for (const x of edges) ctx.fillRect(Math.min(x, width - 1), heading, 1, fleetHeight);
        if (reserveHeading) {
            ctx.fillStyle = "#eef2f3";
            ctx.fillRect(0, top, width, header);
            ctx.fillStyle = "#42545c";
            ctx.fillRect(0, top, width, 2);
            ctx.fillStyle = "#182731";
            ctx.textAlign = "center";
            ctx.font = font(true, 22);
            ctx.fillText("Резерв", width / 2, top + header / 2);
            top += header;
        }
        ctx.textAlign = "left";
        for (const row of reserve) {
            ctx.fillStyle = "#b3bfc5";
            ctx.fillRect(0, top, width, 1);
            ctx.fillStyle = "#15232b";
            for (const [x, lines] of [[0, row.profession], [edges[2], row.names]]) {
                ctx.font = font(x === 0);
                const y = top + (row.height - (lines.length - 1) * line) / 2 + 1;
                lines.forEach((text, index) => ctx.fillText(text, x + inset, y + index * line));
            }
            top += row.height;
        }
        ctx.fillStyle = "#93a4ad";
        ctx.fillRect(0, height - 1, width, 1);
        return new Promise((resolve, reject) => {
            canvas.toBlob(blob => {
                canvas.width = canvas.height = 0;
                if (blob) resolve(blob);
                else reject(new Error("PNG"));
            }, "image/png");
        });
    }

    async function copy(image) {
        try {
            await navigator.clipboard.write([new ClipboardItem({"image/png": image})]);
            return true;
        } catch {
            return false;
        }
    }

    function download(blob, report) {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = (report.plan_id === "reserve" ? "Резерв " : "Расстановка ") + report.date + ".png";
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 30000);
    }

    window.deputyCrewImage = async function (source, current, toast, notice) {
        const samePlan = () => {
            const now = current();
            return now && now.id === source.id && now.version === source.version && now.url === source.url;
        };
        const separate = source.id === "reserve";
        const changed = separate ? "Резерв изменился. Обновите список и скопируйте заново."
            : "Расстановка изменилась. Обновите данные и скопируйте заново.";
        let failure = separate ? "Не удалось получить резерв. Проверьте подключение и повторите."
            : "Не удалось получить расстановку. Проверьте подключение и повторите.";
        let report;
        async function prepare() {
            const url = new URL(source.url, location.origin);
            url.searchParams.set("format", "image");
            const response = await fetch(url, {credentials: "same-origin", cache: "no-store",
                headers: {Accept: "application/json"}, signal: AbortSignal.timeout?.(30000)});
            if (response.status === 409) failure = changed;
            if (!response.ok || response.redirected) throw new Error("HTTP");
            report = await response.json();
            if (String(report.access_id) !== source.access || report.plan_id !== source.id
                    || report.version !== source.version || !samePlan()) {
                failure = changed;
                throw new Error("Stale plan");
            }
            if (!report.rows.length && !report.reserve?.length) {
                failure = separate ? "В резерве нет сотрудников." : "В этой расстановке нет своей техники для копирования.";
                throw new Error("Empty report");
            }
            failure = "Не удалось собрать картинку. Повторите или скачайте Excel.";
            const blob = await sheetPng(report);
            if (!samePlan()) {
                failure = changed;
                throw new Error("Stale plan");
            }
            return blob;
        }

        // Clipboard.write должен начаться в самом нажатии, до первого await.
        const image = prepare();
        let blob, copied;
        try {
            [blob, copied] = await Promise.all([image, copy(image)]);
        } catch {
            toast(failure, true);
            return;
        }
        if (copied) {
            toast("Картинка скопирована. Вставьте её в MAX или другой чат.");
            return;
        }
        // При отказе не сохраняем список на устройстве без явного выбора.
        notice("Скачайте картинку и прикрепите её к сообщению в любом чате.", {
            title: "Не удалось скопировать в буфер",
            actionLabel: "Скачать PNG",
            action: () => samePlan() ? download(blob, report) : toast(changed, true)
        });
    };
})();
