/* One set of clocks for the resident card and the free-bed form. Never submit on pick. */
(() => {
    "use strict";
    const source = document.getElementById("settlement-clock-presets");
    const schedule = source && JSON.parse(source.textContent);
    if (!schedule) return;
    const clock = new Intl.DateTimeFormat("sv-SE", {
        timeZone: "Asia/Vladivostok", year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    });
    const now = () => clock.format(new Date()).replace(" ", "T");
    const arrivals = schedule.dates.map(day => day + "T" + schedule.arrival);
    let lastArrival = "";

    function options(kind, date, limits) {
        const moment = now();
        if (kind === "arrival") {
            const values = [...arrivals];
            if (date && limits.customDate) values.push(date + "T" + schedule.arrival);
            if (lastArrival) values.push(lastArrival);
            return [...new Set(values)].filter(at => at <= moment);
        }
        if (kind === "handover") {
            return limits.choices.filter(at => at >= limits.min && at <= limits.max && at <= moment);
        }
        const planned = kind === "plan";
        const day = date || (planned ? schedule.planned : moment.slice(0, 10));
        if (!day) return [];
        return schedule.buses.map(time => day + "T" + time).filter(at =>
            at > (limits.bedStart || "") && (planned ? at > moment : at <= moment));
    }

    function mount(field, kind, limits = {}) {
        const split = limits.timeField;
        const row = document.createElement("div");
        row.className = "settlement-time-presets";
        row.setAttribute("role", "group");
        row.setAttribute("aria-label", {
            arrival: "Варианты заезда", plan: "Плановый выезд",
            checkout: "Фактический выезд", handover: "Время передачи койки"
        }[kind]);
        (limits.after || field).after(row);
        const value = () => split ? field.value + "T" + split.value : field.value;
        const choices = () => options(kind, field.value.slice(0, 10), limits);
        function update() {
            const values = choices();
            const key = values.join(",");
            if (row.dataset.values !== key) {
                row.dataset.values = key;
                row.replaceChildren();
                row.hidden = !values.length;
                for (const at of values) {
                    const button = document.createElement("button");
                    button.type = "button";
                    button.className = "settlement-bed-prep-secondary";
                    button.dataset.timePreset = kind;
                    button.dataset.at = at;
                    const repeat = kind === "arrival" && at === lastArrival && !arrivals.includes(at);
                    const day = at.slice(0, 10).split("-").reverse();
                    button.textContent = (repeat ? "Повторить " : "") + day.slice(0, 2).join(".") + " · " + at.slice(11);
                    button.title = (repeat ? "Последний сохранённый заезд · " : "") +
                        day.join(".") + " " + at.slice(11) + " по Владивостоку";
                    button.addEventListener("click", () => {
                        if (field.disabled || field.readOnly || limits.busy?.()) return;
                        if (!choices().includes(at)) return update();
                        if (split) {
                            field.value = at.slice(0, 10);
                            split.value = at.slice(11);
                        } else {
                            field.value = at;
                        }
                        field.dispatchEvent(new Event("input", {bubbles: true}));
                    });
                    row.append(button);
                }
            }
            for (const button of row.children) {
                button.setAttribute("aria-pressed", String(button.dataset.at === value()));
            }
        }
        function onInput(event) {
            if (event.isTrusted && kind === "arrival") limits.customDate = true;
            update();
        }
        field.addEventListener("input", onInput);
        if (split) split.addEventListener("input", update);
        update();
        return () => {
            field.removeEventListener("input", onInput);
            if (split) split.removeEventListener("input", update);
            row.remove();
        };
    }

    window.settlementTimes = {
        mount,
        remember(at) {
            // Local to the operator's open map. Store no personal details.
            lastArrival = at && at <= now() && !arrivals.includes(at) ? at : "";
        },
        clear() { lastArrival = ""; }
    };
})();
