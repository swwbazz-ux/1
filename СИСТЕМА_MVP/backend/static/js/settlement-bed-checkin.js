/* Оформление фактического проживания из выбранной койки. */
window.createSettlementBedCheckin = function (form, applied) {
    "use strict";
    if (!form) return null;
    const fields = form.elements;
    const name = fields.namedItem("full_name");
    const card = form.querySelector("[data-checkin-card]");
    const results = form.querySelector("[data-checkin-results]");
    const selection = form.querySelector("[data-checkin-selected]");
    const message = form.querySelector("[data-checkin-message]");
    const findButton = form.querySelector("[data-checkin-find]");
    const newButton = form.querySelector("[data-checkin-new]");
    const dates = form.querySelector("[data-checkin-dates]");
    const period = form.querySelector("[data-checkin-period]");
    const submit = form.querySelector('[type="submit"]');
    const override = form.querySelector("[data-checkin-override]");
    const projectHint = form.querySelector("[data-checkin-project-hint]");
    let project = null;
    let projectCanSave = false;
    let target = null;
    let subject = "";
    let timer;
    let request = 0;
    let saving = false;
    let categoryException = "";
    let checking = false;
    let checkVersion = 0;
    let checkTimer;

    function updateActions() {
        submit.hidden = Boolean(categoryException);
        submit.disabled = saving || checking || Boolean(categoryException) || Boolean(project && !projectCanSave);
        override.hidden = !categoryException;
        override.disabled = saving || checking || Boolean(project && !projectCanSave);
    }

    function resetCheck() {
        clearTimeout(checkTimer);
        checkVersion += 1;
        checking = false;
        categoryException = "";
        updateActions();
    }

    function sendJson(url, payload) {
        return fetch(url, {
            method: "POST", credentials: "same-origin",
            headers: {"Content-Type": "application/json", "X-CSRFToken": fields.csrfmiddlewaretoken.value},
            body: JSON.stringify(payload)
        });
    }

    function checkRoom(delay = 0) {
        resetCheck();
        if (!target || !subject.startsWith("employee:") || saving) return;
        if (project && (!fields.arrival.value || !fields.departure.value || fields.arrival.value > project.today)) return;
        const version = checkVersion;
        const payload = {
            subject, bed_stable_id: target.dataset.bedId,
            ...(project ? {arrival_project: project.token} : {}),
            arrival: fields.arrival.value, departure: fields.departure.value,
            basis: fields.basis.disabled ? "" : fields.basis.value,
            confirm_itr: !fields.confirm_itr.disabled && fields.confirm_itr.checked
        };
        checking = true;
        updateActions();
        notify("Проверяем комнату…");
        checkTimer = setTimeout(async function () {
            try {
                const response = await sendJson(form.dataset.previewUrl, payload);
                const result = await response.json();
                if (version !== checkVersion) return;
                categoryException = result.category_exception || "";
                notify(result.ok ? "" : (result.error || ""), !result.ok);
            } catch {
                if (version === checkVersion) notify("");
            } finally {
                if (version === checkVersion) {
                    checking = false;
                    updateActions();
                }
            }
        }, delay);
    }

    function notify(text, isError = false) {
        message.textContent = text;
        message.hidden = !text;
        message.classList.toggle("is-error", isError);
        if (isError) message.scrollIntoView({block: "nearest"});
    }

    function clearResults() {
        clearTimeout(timer);
        request += 1;
        results.replaceChildren();
        results.hidden = true;
    }

    function toggleCard(open) {
        card.hidden = card.disabled = !open;
        findButton.setAttribute("aria-pressed", String(!open));
        newButton.setAttribute("aria-pressed", String(open));
        name.placeholder = open ? "Фамилия Имя Отчество" : "Фамилия или табельный номер";
        subject = open ? "new" : "";
        resetCheck();
        selection.hidden = true;
        name.setCustomValidity("");
        clearResults();
        notify("");
    }

    function updatePeriod() {
        const arrival = fields.arrival.value;
        const departure = fields.departure.value;
        const today = project ? project.today : fields.arrival.max;
        const start = !arrival && project ? "Выберите дату" :
            !arrival || arrival === today ? "Сегодня" : arrival.split("-").reverse().join(".");
        period.textContent = [start, departure && "до " + departure.split("-").reverse().join(".")].filter(Boolean).join(" · ");
    }

    function selectPerson(person) {
        if (!target || project || saving || form.hidden) return;
        subject = person.id;
        name.value = person.name;
        name.setCustomValidity("");
        clearResults();
        selection.replaceChildren(window.settlementPersonnelNumber(person.personnel_number));
        if (subject.startsWith("employee:")) selection.append(window.settlementSearchProfile(person.category_label, person.position_label));
        selection.hidden = false;
        if (subject.startsWith("employee:")) checkRoom();
        else notify("");
    }

    function search() {
        clearResults();
        resetCheck();
        selection.hidden = true;
        name.setCustomValidity("");
        notify("");
        if (!card.hidden) return;
        subject = "";
        const query = name.value.trim();
        if (!target || query.length < 2) return;
        const version = request;
        timer = setTimeout(async function () {
            try {
                const url = new URL(form.dataset.searchUrl, location.href);
                url.searchParams.set("q", query);
                const response = await fetch(url, {credentials: "same-origin"});
                if (!response.ok) throw new Error();
                const data = await response.json();
                if (version !== request) return;
                for (const person of data.results) {
                    const button = document.createElement("button");
                    button.type = "button";
                    button.className = "settlement-employee-result";
                    const label = document.createElement("strong");
                    label.className = "settlement-person-identity";
                    label.textContent = person.name;
                    label.append(window.settlementPersonnelNumber(person.personnel_number));
                    button.append(label);
                    window.renderNewcomer?.(button, person.newcomer);
                    const employee = person.id.startsWith("employee:");
                    if (employee) button.append(window.settlementSearchProfile(person.category_label, person.position_label));
                    const detail = employee ? person.department_label : [person.kind, person.details].filter(Boolean).join(" · ");
                    if (detail) {
                        const meta = document.createElement("small");
                        meta.textContent = detail;
                        button.append(meta);
                    }
                    button.addEventListener("click", () => selectPerson(person));
                    results.append(button);
                }
                results.hidden = !data.results.length;
                notify(data.results.length
                    ? "Нажмите на ФИО в списке, чтобы выбрать жильца."
                    : "Совпадений нет. Проверьте ФИО или выберите «Новый жилец».");
            } catch {
                if (version === request) notify("Не удалось проверить справочник. Повторите поиск.", true);
            }
        }, 180);
    }

    name.addEventListener("input", search);
    form.addEventListener("invalid", function (event) {
        const field = event.target;
        if (field !== form.querySelector("input:invalid, select:invalid")) return;
        if (dates.contains(field)) dates.open = true;
        if (field.type === "radio") {
            notify(field.name === "sex" ? "Выберите пол жильца." : "Выберите тип жильца.", true);
        } else {
            const label = field.labels?.[0]?.querySelector("span")?.textContent;
            const prefix = label && !field.validity.customError ? label + " — " : "";
            notify(prefix + field.validationMessage, true);
        }
    }, true);
    form.addEventListener("input", function (event) {
        if (event.target === name) return;
        if (dates.contains(event.target) || event.target === fields.basis || event.target === fields.confirm_itr) {
            if (subject.startsWith("employee:")) {
                checkRoom(150);
                return;
            }
        }
        if (message.classList.contains("is-error")) notify("");
    });
    dates.addEventListener("input", updatePeriod);
    findButton.addEventListener("click", function () {
        if (!card.hidden) {
            toggleCard(false);
            search();
        }
        name.focus();
    });
    newButton.addEventListener("click", function () {
        if (card.hidden) toggleCard(true);
        const type = card.querySelector('[name="resident_type"]:checked') || fields.resident_type[0];
        (name.value.trim() ? type : name).focus();
    });
    async function save(confirmed = false) {
        if (!target || saving || checking || form.hidden || (project && !projectCanSave) || (!confirmed && categoryException)) return;
        if (!subject) {
            notify("Нажмите на ФИО в результатах поиска. Если человека нет в справочнике, выберите «Новый жилец».", true);
            name.focus();
            return;
        }
        const bed = target;
        const version = checkVersion;
        const payload = Object.fromEntries(new FormData(form));
        delete payload.csrfmiddlewaretoken;
        payload.subject = subject;
        payload.bed_stable_id = bed.dataset.bedId;
        payload.confirm_itr = fields.confirm_itr.checked && !fields.confirm_itr.disabled;
        if (confirmed) payload.category_exception = categoryException;
        if (project) payload.arrival_project = project.token;
        saving = true;
        updateActions();
        notify("Сохраняем заселение…");
        try {
            const response = await sendJson(form.action, payload);
            const result = await response.json().catch(() => null);
            if (!result) throw new Error(response.redirected || response.status === 403
                ? "Сеанс мог завершиться. Откройте карту и проверьте вход."
                : "Сервер не подтвердил заселение. Проверьте койку на карте перед повторной попыткой.");
            if (!response.ok || !result.ok) {
                if (target === bed && version === checkVersion) categoryException = result.category_exception || "";
                throw new Error(result.error || "Сервер не подтвердил заселение. Проверьте койку на карте.");
            }
            applied(result, bed);
        } catch (error) {
            if (target === bed && version === checkVersion) notify(error instanceof TypeError
                ? "Нет подтверждения от сервера. Проверьте связь и состояние койки на карте."
                : error.message, true);
        } finally {
            saving = false;
            updateActions();
        }
    }
    form.addEventListener("submit", function (event) {
        event.preventDefault();
        save();
    });
    override.addEventListener("click", function () {
        if (categoryException && form.reportValidity()) save(true);
    });
    return {
        selectPerson,
        select(bed, proposal = null, controlHeld = true) {
            const previousCanSave = projectCanSave;
            projectCanSave = Boolean(proposal && controlHeld && (!proposal.arrival || proposal.arrival <= proposal.today));
            updateActions();
            if (target === bed && project === proposal) {
                if (project && projectCanSave && !previousCanSave) checkRoom();
                return;
            }
            target = bed;
            project = proposal;
            form.reset();
            dates.open = false;
            toggleCard(false);
            form.dataset.targetBed = bed ? bed.dataset.bedId : "";
            form.toggleAttribute("data-from-arrival-project", Boolean(project));
            form.hidden = !bed;
            projectHint.hidden = !project;
            name.readOnly = Boolean(project);
            findButton.parentElement.hidden = Boolean(project);
            findButton.disabled = newButton.disabled = Boolean(project);
            fields.arrival.readOnly = Boolean(project?.arrival);
            fields.departure.readOnly = Boolean(project?.departure);
            fields.arrival.required = fields.departure.required = Boolean(project);
            fields.arrival.min = project?.min_arrival || "";
            fields.departure.max = project?.max_departure || "";
            if (!bed) return;
            form.querySelector("[data-checkin-place]").textContent = bed.dataset.bedNumber;
            const room = bed.closest("[data-room-card]");
            const reserve = Boolean(room.querySelector('[data-room-anchor="reserve"]'));
            const protectedRoom = Boolean(room.querySelector('[data-room-anchor="protected"]'));
            const capacity = Number(room.dataset.roomCapacity) || room.querySelectorAll("[data-bed]").length;
            const itr = !reserve && (capacity <= 2 || protectedRoom);
            form.querySelector("[data-checkin-room]").hidden = !reserve && !itr;
            const rule = form.querySelector("[data-checkin-room-rule]");
            rule.hidden = !itr;
            rule.textContent = protectedRoom
                ? "В закреплённую комнату можно заселить её жильца. Если закрепления нет, укажите основание и подтвердите ИТР."
                : "Для двухместной комнаты укажите основание и подтвердите ИТР.";
            fields.basis.disabled = form.querySelector("[data-checkin-basis]").hidden = !reserve && !itr;
            fields.basis.required = reserve;
            fields.confirm_itr.disabled = form.querySelector("[data-checkin-itr]").hidden = !itr;
            const today = new Intl.DateTimeFormat("sv-SE", {timeZone: "Asia/Vladivostok"}).format(new Date());
            fields.arrival.max = fields.arrival.value = fields.departure.min = today;
            if (project) {
                subject = project.subject;
                name.value = project.name;
                selection.replaceChildren(window.settlementPersonnelNumber(project.personnel_number));
                selection.hidden = false;
                dates.open = true;
                fields.arrival.max = project.arrival > project.today ? project.arrival : project.today;
                fields.arrival.value = project.arrival;
                fields.departure.value = project.departure;
                fields.departure.min = project.arrival || project.min_arrival;
                projectHint.textContent = project.arrival > project.today
                    ? "Данные из проекта заезда. Подтвердите заселение в день приезда."
                    : !project.arrival || !project.departure
                        ? "Укажите недостающие даты проживания из списка заезда."
                        : "Жилец и даты из утверждённого проекта заезда.";
                checkRoom();
            }
            updatePeriod();
        }
    };
};
