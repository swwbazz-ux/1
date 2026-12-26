(function () {
    "use strict";

    function copyText(value) {
        if (navigator.clipboard && window.isSecureContext) {
            return navigator.clipboard.writeText(value);
        }
        var textarea = document.createElement("textarea");
        textarea.value = value;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        try {
            if (document.execCommand("copy")) return Promise.resolve();
        } catch (error) {
            return Promise.reject(error);
        } finally {
            textarea.remove();
        }
        return Promise.reject(new Error("copy_failed"));
    }

    function showNotice(message, kind) {
        var stack = document.querySelector("[data-card-notices]");
        if (!stack) return;
        var notice = document.createElement("div");
        notice.className = "employee-card-notice " + (kind || "success");
        notice.textContent = message;
        stack.appendChild(notice);
        window.setTimeout(function () {
            notice.classList.add("is-hiding");
            window.setTimeout(function () { notice.remove(); }, 200);
        }, 1800);
    }

    function initNotices() {
        document.querySelectorAll("[data-card-notice]").forEach(function (notice, index) {
            window.setTimeout(function () {
                notice.classList.add("is-hiding");
                window.setTimeout(function () { notice.remove(); }, 200);
            }, 2600 + (index * 250));
        });
    }

    function initTheme() {
        var shell = document.querySelector("[data-admin-theme]");
        var toggle = document.querySelector("[data-admin-theme-toggle]");
        if (!shell || !toggle) return;
        var isOup = document.body.classList.contains("employee-card-context-oup");
        var storageKey = isOup ? "oup-theme" : "admin-theme";

        function applyTheme(theme) {
            var isNight = theme === "night";
            shell.classList.toggle("admin-night", isNight);
            shell.classList.toggle("admin-day", !isNight);
            toggle.dataset.themeIcon = isNight ? "moon" : "sun";
            toggle.setAttribute("aria-label", isNight ? "Включить светлую тему" : "Включить темную тему");
            toggle.setAttribute("title", isNight ? "Светлая тема" : "Темная тема");
        }

        var stored = "day";
        try { stored = window.localStorage.getItem(storageKey) || "day"; } catch (error) {}
        applyTheme(stored);
        toggle.addEventListener("click", function () {
            var next = shell.classList.contains("admin-night") ? "day" : "night";
            applyTheme(next);
            try { window.localStorage.setItem(storageKey, next); } catch (error) {}
        });
    }

    function phoneDigits(value) {
        var digits = String(value || "").replace(/\D/g, "");
        if (digits.length && digits.charAt(0) === "8") digits = "7" + digits.slice(1);
        if (digits.length && digits.charAt(0) === "9") digits = "7" + digits;
        return digits.slice(0, 11);
    }

    function formatPhone(value) {
        var digits = phoneDigits(value);
        if (!digits) return "";
        if (digits.charAt(0) !== "7") return digits;
        var result = "+7";
        if (digits.length > 1) result += " " + digits.slice(1, 4);
        if (digits.length > 4) result += " " + digits.slice(4, 7);
        if (digits.length > 7) result += "-" + digits.slice(7, 9);
        if (digits.length > 9) result += "-" + digits.slice(9, 11);
        return result;
    }

    function initPhone() {
        var input = document.querySelector("[data-employee-phone]");
        var form = document.getElementById("employee-card-form");
        if (!input) return;

        function validatePhone() {
            var digits = phoneDigits(input.value);
            var valid = (!digits && !input.required) || (digits.length === 11 && digits.slice(0, 2) === "79");
            input.setCustomValidity(valid ? "" : "Укажите российский мобильный номер в формате +7 900 000-00-00.");
            input.setAttribute("aria-invalid", valid ? "false" : "true");
            return valid;
        }

        input.value = formatPhone(input.value);
        input.addEventListener("input", function () {
            var cursorAtEnd = input.selectionStart === input.value.length;
            input.value = formatPhone(input.value);
            input.setCustomValidity("");
            input.setAttribute("aria-invalid", "false");
            if (cursorAtEnd) input.setSelectionRange(input.value.length, input.value.length);
        });
        input.addEventListener("blur", validatePhone);
        if (form) {
            form.addEventListener("submit", function (event) {
                if (!validatePhone()) {
                    event.preventDefault();
                    input.reportValidity();
                    input.focus();
                }
            });
        }
    }

    function fieldValue(field) {
        if (!field) return "";
        var value = field.value || "";
        if (field.tagName === "SELECT") {
            var option = field.options[field.selectedIndex];
            value = option ? option.textContent.trim() : "";
        }
        if (field.type === "date" && /^\d{4}-\d{2}-\d{2}$/.test(value)) {
            var parts = value.split("-");
            value = parts[2] + "." + parts[1] + "." + parts[0];
        }
        return value.trim();
    }

    function markCopied(button) {
        button.classList.add("is-copied");
        window.setTimeout(function () { button.classList.remove("is-copied"); }, 1300);
    }

    function initCopyControls() {
        document.querySelectorAll("[data-copy-target]").forEach(function (button) {
            button.addEventListener("click", function () {
                var field = document.querySelector(button.dataset.copyTarget || "");
                var value = fieldValue(field);
                if (!value) {
                    showNotice("Поле пока не заполнено", "info");
                    return;
                }
                copyText(value).then(function () {
                    markCopied(button);
                    showNotice("Значение скопировано");
                }).catch(function () { showNotice("Не удалось скопировать", "error"); });
            });
        });

        var copyCard = document.querySelector("[data-copy-card]");
        if (!copyCard) return;
        copyCard.addEventListener("click", function () {
            var lines = [];
            document.querySelectorAll("[data-card-field]").forEach(function (wrapper) {
                var field = wrapper.querySelector("input:not([type='hidden']), select, textarea, output");
                var value = wrapper.hasAttribute("data-card-text") ? wrapper.textContent.trim() : fieldValue(field);
                if (value) lines.push((wrapper.dataset.copyLabel || "Поле") + ": " + value);
            });
            copyText(lines.join("\n")).then(function () {
                markCopied(copyCard);
                showNotice("Карточка скопирована");
            }).catch(function () { showNotice("Не удалось скопировать карточку", "error"); });
        });
    }

    function initPrint() {
        var button = document.querySelector("[data-print-card]");
        if (button) button.addEventListener("click", function () { window.print(); });
    }

    function initPhoto() {
        var input = document.querySelector("[data-employee-photo-input]");
        var preview = document.querySelector("[data-employee-photo-preview]");
        var placeholder = document.querySelector("[data-employee-photo-placeholder]");
        if (input && preview) {
            input.addEventListener("change", function () {
                var file = input.files && input.files[0];
                if (!file || !String(file.type).startsWith("image/")) return;
                var objectUrl = window.URL.createObjectURL(file);
                preview.src = objectUrl;
                preview.hidden = false;
                if (placeholder) placeholder.hidden = true;
                preview.onload = function () { window.URL.revokeObjectURL(objectUrl); };
            });
        }

        var open = document.querySelector("[data-photo-open]");
        var modal = document.querySelector("[data-photo-modal]");
        var close = document.querySelector("[data-photo-close]");
        if (!open || !modal) return;
        function closeModal() { modal.hidden = true; }
        open.addEventListener("click", function () { modal.hidden = false; });
        if (close) close.addEventListener("click", closeModal);
        modal.addEventListener("click", function (event) { if (event.target === modal) closeModal(); });
        document.addEventListener("keydown", function (event) { if (event.key === "Escape") closeModal(); });
    }

    function initAccessToggle() {
        var toggle = document.querySelector("input[name='issue_access']");
        var wrap = document.querySelector("[data-access-role-wrap]");
        var select = wrap ? wrap.querySelector("select") : null;
        if (!toggle || !wrap || !select) return;
        function sync() {
            wrap.hidden = !toggle.checked;
            select.disabled = !toggle.checked;
        }
        sync();
        toggle.addEventListener("change", sync);
    }

    function initSpecialization() {
        var position = document.querySelector("[data-personnel-position]");
        var specialization = document.querySelector("[data-base-specialization]");
        var suggestion = document.querySelector("[data-specialization-suggestion]");
        var settlementCategory = document.getElementById("employee-settlement-category");
        if (!position || !specialization) return;
        var fields = specialization.form.elements;
        var accessRole = fields.namedItem("role") || fields.namedItem("access_role");
        var issueAccess = fields.namedItem("generate_access") || fields.namedItem("issue_access");
        var mechanicLevel = document.querySelector("[data-mechanic-role]");
        function selectedMechanic() {
            return mechanicLevel && accessRole && accessRole.value === mechanicLevel.dataset.mechanicRole;
        }

        var catalog = {};
        try {
            catalog = JSON.parse(specialization.dataset.specializationCatalog || "{}");
        } catch (error) {}

        function syncSpecializationOptions(applyDefault) {
            var config = catalog[position.value] || null;
            if (settlementCategory) {
                settlementCategory.value = (config && config.settlement_category_label) || "Не указана";
            }
            var allowed = config && Array.isArray(config.allowed) ? config.allowed.map(String) : [];
            var hasOptions = allowed.length > 0;
            var selectedAllowed = false;
            var defaultOption = null;

            Array.prototype.forEach.call(specialization.options, function (option) {
                if (!option.value) return;
                var isAllowed = allowed.indexOf(option.value) !== -1;
                // On opening a card, keep the stored option visible even if the catalogue changed.
                var preserveSelection = !applyDefault && option.selected;
                option.hidden = Boolean(position.value) && !isAllowed && !preserveSelection;
                option.disabled = option.hidden;
                if (option.selected && isAllowed) selectedAllowed = true;
                if (isAllowed && allowed.length === 1) defaultOption = option;
            });

            if ((!position.value || !hasOptions) && (applyDefault || !specialization.value)) {
                specialization.value = "";
                specialization.disabled = true;
                updateSpecializationSuggestion(null);
                if (issueAccess && !selectedMechanic()) {
                    issueAccess.checked = false;
                    issueAccess.dispatchEvent(new Event("change"));
                }
                return;
            }

            specialization.disabled = false;
            if (applyDefault && !selectedAllowed) {
                specialization.value = defaultOption ? defaultOption.value : "";
            }
            updateSpecializationSuggestion(defaultOption);
            var selectedOption = specialization.options[specialization.selectedIndex];
            var accessRoleId = selectedOption ? selectedOption.dataset.accessRoleId || "" : "";
            if (accessRole && accessRoleId) {
                accessRole.value = accessRoleId;
                accessRole.dispatchEvent(new Event("change"));
            }
            if (issueAccess && !accessRoleId && !selectedMechanic()) {
                issueAccess.checked = false;
                issueAccess.dispatchEvent(new Event("change"));
            }
        }

        function updateSpecializationSuggestion(defaultOption) {
            if (!suggestion) return;
            var showSuggestion = Boolean(defaultOption && !specialization.value);
            suggestion.hidden = !showSuggestion;
            suggestion.textContent = showSuggestion
                ? "По умолчанию для должности: «" + defaultOption.textContent.trim() + "»."
                : "";
        }

        syncSpecializationOptions(specialization.form.dataset.cardMode === "create");
        position.addEventListener("change", function () { syncSpecializationOptions(true); });
        specialization.addEventListener("change", function () { syncSpecializationOptions(false); });
    }

    function initWorkSchedule() {
        var schedule = document.querySelector("[data-work-schedule]");
        var brigade = document.querySelector("[data-work-brigade]");
        if (!schedule || !brigade) return;

        var watchHint = document.querySelector("[data-schedule-watch]");
        var profileReadOnly = schedule.disabled && brigade.disabled;
        var heading = document.querySelector("[data-card-watch]");
        var savedWatch = heading && heading.dataset.cardWatch;
        var initialSchedule = schedule.value;
        var initialBrigade = brigade.value;

        function showScheduleWatch() {
            if (!watchHint) return;
            var option = schedule.options[schedule.selectedIndex];
            var watch = option && (option.getAttribute("data-watch-0") || option.getAttribute("data-watch-" + brigade.value));
            var legacyWatch = !schedule.value && !brigade.value && watchHint.dataset.legacyWatch;
            watchHint.textContent = watch ? "По графику и бригаде: " + watch : legacyWatch ? "По данным 1С · " + legacyWatch : "";
            if (!heading) return;
            var edited = schedule.value !== initialSchedule || brigade.value !== initialBrigade;
            var label = edited ? watch || legacyWatch || "" : savedWatch;
            var seat = Array.from(document.querySelectorAll("[data-seat-watch]")).find(function (item) {
                return item.dataset.seatWatch === label;
            });
            var leader = seat && seat.dataset.seatLeader;
            heading.dataset.cardWatch = label;
            heading.querySelector("[data-watch-source]").textContent = edited ? "После сохранения" : "По графику";
            heading.querySelector("[data-watch-label]").textContent = label || "Вахта не определена";
            heading.querySelector("[data-watch-leader]").textContent = !label ? "Проверьте график и бригаду"
                : leader ? "— " + leader : "Руководитель не назначен";
        }

        function syncBrigades(preserveSelection) {
            if (profileReadOnly) {
                showScheduleWatch();
                return;
            }
            var selectedSchedule = schedule.options[schedule.selectedIndex];
            var brigadeCount = selectedSchedule
                ? Number(selectedSchedule.dataset.brigadeCount || 0)
                : 0;
            var selectedAllowed = false;

            Array.prototype.forEach.call(brigade.options, function (option) {
                if (!option.value) return;
                var allowed = Number(option.value) <= brigadeCount || (preserveSelection && option.selected);
                option.hidden = !allowed;
                option.disabled = !allowed;
                if (option.selected && allowed) selectedAllowed = true;
            });

            brigade.disabled = brigadeCount < 1 && !selectedAllowed;
            if (!selectedAllowed) brigade.value = "";
            if (!preserveSelection && brigadeCount === 1 && !brigade.value) brigade.value = "1";
            showScheduleWatch();
        }

        syncBrigades(schedule.form.dataset.cardMode === "detail");
        schedule.addEventListener("change", function () { syncBrigades(false); });
        brigade.addEventListener("change", showScheduleWatch);
        document.addEventListener("deputy-seats-updated", showScheduleWatch);
    }

    function initAssignment() {
        var roleWrap = document.querySelector("[data-employee-assignment-role]");
        var equipmentWrap = document.querySelector("[data-employee-assignment-equipment]");
        var role = roleWrap ? roleWrap.querySelector("select") : null;
        var shift = document.querySelector("select[name='assignment_shift_type']");
        var equipment = equipmentWrap ? equipmentWrap.querySelector("select") : null;
        var status = document.querySelector("[data-employee-assignment-status]");
        var statusTitle = status ? status.querySelector("[data-employee-assignment-status-title]") : null;
        var statusText = status ? status.querySelector("[data-employee-assignment-status-text]") : null;
        if (!role || !shift || !equipment) return;

        function updateStatus() {
            if (!statusTitle || !statusText || status.classList.contains("is-warning")) return;
            var shiftOption = shift.options[shift.selectedIndex];
            var equipmentOption = equipment.options[equipment.selectedIndex];
            var roleOption = role.options[role.selectedIndex];
            if (shift.value && equipmentOption && equipmentOption.value) {
                statusTitle.textContent = shiftOption.textContent.trim() + " · " + (equipmentOption.dataset.baseLabel || equipmentOption.textContent).trim();
                var unchanged = equipment.value === status.dataset.currentEquipment && shift.value === status.dataset.currentShift;
                statusText.textContent = unchanged ? "Текущее постоянное назначение сотрудника." : "Назначение будет сохранено вместе с карточкой.";
            } else if (shift.value) {
                statusTitle.textContent = "Выберите технику для смены";
                statusText.textContent = "Чтобы снять назначение, очистите смену.";
            } else if (status.dataset.currentEquipment) {
                statusTitle.textContent = "Назначение будет снято";
                statusText.textContent = "Изменение вступит в силу после сохранения карточки.";
            } else if (roleOption && roleOption.dataset.supportsEquipment === "false") {
                statusTitle.textContent = roleOption.textContent.trim();
                statusText.textContent = "Для этой роли постоянное назначение на смену и технику не требуется.";
            } else {
                statusTitle.textContent = "Рабочее назначение не задано";
                statusText.textContent = "Смена и техника могут быть назначены позднее.";
            }
        }

        function filterEquipment(preserveSelection) {
            var selectedRole = role.options[role.selectedIndex];
            var roleCode = selectedRole ? selectedRole.dataset.workRole || "" : "";
            var supportsEquipment = Array.prototype.some.call(equipment.options, function (option) {
                return option.value && option.dataset.workRole === roleCode;
            });
            if (!supportsEquipment && !preserveSelection) shift.value = "";
            shift.disabled = !supportsEquipment && !shift.value;
            var shiftType = shift.value;
            var selectedStillAllowed = false;
            Array.prototype.forEach.call(equipment.options, function (option) {
                if (!option.value) return;
                var roleAllowed = supportsEquipment && option.dataset.workRole === roleCode;
                var busyBy = shiftType ? option.dataset[shiftType === "day" ? "busyDay" : "busyNight"] || "" : "";
                var baseLabel = option.dataset.baseLabel || option.textContent.split(" — занято:")[0];
                option.textContent = busyBy ? baseLabel + " — занято: " + busyBy : baseLabel;
                var keep = preserveSelection && option.selected;
                option.hidden = !keep && !roleAllowed;
                option.disabled = !keep && (!roleAllowed || Boolean(busyBy));
                if (option.selected && !option.disabled) selectedStillAllowed = true;
            });
            if (!selectedStillAllowed || (!shiftType && !preserveSelection)) equipment.value = "";
            equipment.disabled = !equipment.value && (!supportsEquipment || !shiftType);
            updateStatus();
        }

        filterEquipment(true);
        role.addEventListener("change", function () { filterEquipment(false); });
        shift.addEventListener("change", function () { filterEquipment(false); });
        equipment.addEventListener("change", updateStatus);
    }

    function loginMessage(container) {
        // Копируем только показанные строки конкретного доступа.
        var preview = container.querySelector("[data-login-share-text]");
        return Array.from(preview.children, function (line) { return line.textContent.trim(); }).join("\n");
    }

    function initLoginShare() {
        document.querySelectorAll("[data-login-share]").forEach(function (container) {
            var copyButton = container.querySelector("[data-login-copy]");
            var shareButton = container.querySelector("[data-login-share-button]");
            var message = loginMessage(container);
            var feedback = container.querySelector("[data-invite-status]");

            function copyLogin(success) {
                copyText(message).then(function () {
                    if (feedback) feedback.textContent = success;
                    showNotice(success);
                }).catch(function () {
                    if (feedback) {
                        container.querySelector("details").open = true;
                        feedback.textContent = "Скопируйте выделенный текст вручную.";
                    }
                    var selection = window.getSelection();
                    if (selection) selection.selectAllChildren(container.querySelector("[data-login-share-text]"));
                    showNotice("Скопируйте выделенный текст вручную.", "error");
                });
            }
            if (copyButton) {
                copyButton.addEventListener("click", function () {
                    copyLogin(copyButton.hasAttribute("data-copy-max")
                        ? "Скопировано. Вставьте в личный чат сотрудника в MAX."
                        : "Данные для входа скопированы");
                });
            }
            if (shareButton) {
                shareButton.addEventListener("click", function () {
                    if (navigator.share) {
                        navigator.share({title: "Данные для входа", text: message}).catch(function () {});
                    } else {
                        copyLogin("Данные скопированы для отправки");
                    }
                });
            }
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        var employmentType = document.querySelector("[data-employment-type]");
        var contractorDetails = Array.prototype.slice.call(document.querySelectorAll("[data-contractor-details]"));
        function syncContractorDetails() {
            var visible = employmentType && employmentType.value === "contractor";
            contractorDetails.forEach(function (field) {
                field.hidden = !visible;
                field.querySelectorAll("input, select, textarea").forEach(function (control) {
                    control.disabled = !visible;
                });
            });
        }
        if (employmentType) {
            employmentType.addEventListener("change", syncContractorDetails);
            syncContractorDetails();
        }
        document.addEventListener("submit", async function (event) {
            var form = event.target.closest("[data-deputy-seat-form]");
            if (!form) return;
            event.preventDefault();
            var panel = form.closest("#deputy-seats");
            if (panel.getAttribute("aria-busy") === "true") return;
            panel.setAttribute("aria-busy", "true");
            var buttons = panel.querySelectorAll("button");
            buttons.forEach(button => { button.disabled = true; });
            try {
                var response = await fetch(form.getAttribute("action"), {
                    method: "POST", body: new FormData(form),
                    headers: {"X-Requested-With": "XMLHttpRequest"},
                });
                if (response.status === 403) throw new Error("Для изменения должности войдите как системный администратор.");
                var doc = new DOMParser().parseFromString(await response.text(), "text/html");
                var replacement = doc.querySelector("#deputy-seats");
                if (!replacement || response.redirected) throw new Error("Не удалось получить подтверждение. Обновите карточку и проверьте назначение.");
                panel.replaceWith(replacement);
                document.dispatchEvent(new Event("deputy-seats-updated"));
                replacement.querySelector("[data-seat-notice]")?.focus({preventScroll: true});
            } catch (error) {
                showNotice(error.message || "Не удалось получить подтверждение.", "error");
            } finally {
                panel.removeAttribute("aria-busy");
                buttons.forEach(button => { button.disabled = false; });
            }
        });
        initTheme();
        initNotices();
        initPhone();
        initCopyControls();
        initPrint();
        initPhoto();
        initAccessToggle();
        initSpecialization();
        initWorkSchedule();
        initAssignment();
        initLoginShare();
        document.querySelectorAll("[data-mechanic-role]").forEach(function (level) {
            var role = level.parentElement.querySelector("select[name=role]");
            if (!role) return;
            var issue = level.parentElement.querySelector("[data-first-grant]");
            var issueLabel = issue && issue.textContent;
            var editor = level.closest("[data-admin-assignment-editor]");
            var first = editor && document.querySelector("input[name=generate_access]");
            if (first) {
                var opt = first.closest("label");
                var hint = opt.querySelector("small");
                var original = hint.textContent;
                opt.after(level);
                first.addEventListener("change", syncRole);
            }
            function syncRole() {
                var selected = role.value === level.dataset.mechanicRole;
                level.hidden = level.disabled = !selected || !!(first && !first.checked);
                if (first) {
                    editor.classList.toggle("mechanic-selected", selected);
                    hint.textContent = selected ? "После сохранения можно скопировать приглашение для MAX." : original;
                }
                if (issue) issue.textContent = level.hidden ? issueLabel : "Выдать доступ к «Механику»";
            }
            syncRole();
            role.addEventListener("change", syncRole);
        });
        var apps = document.querySelector("[data-employee-apps]");
        if (apps) {
            var invite = apps.querySelector("[data-mechanic-invite]");
            var jump = document.querySelector("[data-invite-link]");
            var save = apps.querySelector("button[type=submit]");
            var phone = document.querySelector("#employee-card-form input[name=phone]");
            if (invite) {
                var details = invite.querySelector("details");
                if (details) details.addEventListener("toggle", function () {
                    if (details.open) invite.scrollIntoView({block: "center", behavior: "instant"});
                });
            }
            function syncApplications(event) {
                var boxes = Array.from(apps.querySelectorAll("input[name=applications]"));
                apps.querySelector("[data-app-count]").textContent = boxes.filter(box => box.checked).length;
                var links = apps.querySelector("[data-app-links]");
                var mechanic = boxes.find(box => box.value === "mechanic");
                var level = apps.querySelector("[data-mechanic-level]");
                if (level && mechanic) level.hidden = level.disabled = !mechanic.checked;
                var changed = boxes.some(box => box.checked !== box.defaultChecked)
                    || !!(level && !level.disabled && Array.from(level.elements).some(r => r.checked !== r.defaultChecked));
                var phoneChanged = !!(phone && mechanic && mechanic.checked &&
                    phone.value.replace(/\D/g, "").replace(/^8(?=\d{10}$)/, "7") !==
                    phone.defaultValue.replace(/\D/g, "").replace(/^8(?=\d{10}$)/, "7"));
                if (links) links.hidden = changed;
                if (invite) invite.hidden = changed || phoneChanged;
                if (jump) jump.hidden = changed || phoneChanged;
                if (save && level) save.disabled = phoneChanged || (!!invite && !changed);
                var notice = apps.querySelector("[data-app-dirty]");
                if (notice) {
                    notice.hidden = !changed && !phoneChanged;
                    notice.textContent = phoneChanged ? "Сначала сохраните новый номер в карточке сотрудника."
                        : "Сохраните выбор, чтобы обновить ссылки.";
                }
                // Keep both role options and their own save button above the sticky card footer.
                if (save && event && (event.target === mechanic || event.target.name === "mechanic_level")) {
                    save.scrollIntoView({block: "nearest", behavior: "instant"});
                }
            }
            apps.addEventListener("change", syncApplications);
            if (phone) phone.addEventListener("input", syncApplications);
            syncApplications();
        }
    });
})();
