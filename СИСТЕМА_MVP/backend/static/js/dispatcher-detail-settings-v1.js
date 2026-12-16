/* Dispatcher detail-card work settings.
   Owns horizon, block, rock type, dump destinations and their save request. */
(function (global, document) {
    "use strict";

    function createDispatcherDetailSettings(options) {
        options = options || {};
        var detailLayer = options.detailLayer || null;
        var getCsrfToken = options.getCsrfToken || function () { return ""; };
        var dispatcherRoleIsReadonly = options.roleIsReadonly || function () { return false; };
        var dispatcherShiftIsOpen = options.getShiftOpen || function () { return false; };
        var currentDispatcherBoardVersion = options.getBoardVersion || function () { return 0; };
        var closeEquipmentCard = options.closeEquipmentCard || function () {};
        var getRequestToken = options.getRequestToken || function () { return 0; };

        var detailSettings = document.querySelector("[data-gd-detail-settings]");
        var highlightRequired = detailSettings && detailSettings.dataset.gdRequiredFields !== undefined;
        var detailSettingsTitle = document.querySelector("[data-gd-detail-settings-title]");
        var detailSettingsHint = document.querySelector("[data-gd-detail-settings-hint]");
        var detailSettingsStatus = document.querySelector("[data-gd-detail-settings-status]");
        var detailSettingHorizon = document.querySelector("[data-gd-setting-horizon]");
        var loadingSource = document.querySelector("[data-gd-loading-source]");
        var detailSettingBlock = document.querySelector("[data-gd-setting-block]");
        var detailSettingRock = document.querySelector("[data-gd-setting-rock]");
        var detailDestinationList = document.querySelector("[data-gd-destination-list]");
        var detailDestinationAdd = document.querySelector("[data-gd-destination-add]");
        var detailDestinationCount = document.querySelector("[data-gd-destination-count]");
        var detailSettingSave = document.querySelector("[data-gd-setting-save]");
        var detailDumpPointOptions = [];
        var blockOptionalRockIds = new Set();
        var detailDestinationLabels = Object.create(null);

        function rememberDetailDestinationLabel(id, name) {
            var key = String(id || "");
            if (key && name) detailDestinationLabels[key] = String(name);
        }

        function detailDestinationLabel(id) {
            return detailDestinationLabels[String(id || "")] || "";
        }

        function fillDetailSettingSelect(select, items, selectedId, defaultLabel) {
            if (!select) return;
            select.innerHTML = "";
            var placeholder = document.createElement("option");
            placeholder.value = "";
            placeholder.textContent = defaultLabel || "Выберите";
            placeholder.selected = true;
            select.appendChild(placeholder);
            (items || []).forEach(function (item) {
                var option = document.createElement("option");
                option.value = String(item.id || "");
                option.textContent = item.name || "";
                option.selected = String(item.id || "") === String(selectedId || "");
                select.appendChild(option);
            });
        }

        function fillDetailDestinationSelect(select, selectedId, takenIds) {
            if (!select) return;
            var currentId = String(selectedId || "");
            var taken = takenIds || Object.create(null);
            var listed = Object.create(null);
            select.innerHTML = "";
            var placeholder = document.createElement("option");
            placeholder.value = "";
            placeholder.textContent = "Выберите";
            placeholder.selected = !currentId;
            select.appendChild(placeholder);
            (detailDumpPointOptions || []).forEach(function (item) {
                var id = String(item.id || "");
                if (!id || listed[id]) return;
                listed[id] = true;
                rememberDetailDestinationLabel(id, item.name);
                // Уже назначенная в другой строке точка не должна предлагаться
                // к выбору; своя точка текущей строки остаётся на месте.
                if (id !== currentId && taken[id]) return;
                var option = document.createElement("option");
                option.value = id;
                option.textContent = item.name || "";
                option.selected = id === currentId;
                select.appendChild(option);
            });
            if (currentId && !listed[currentId]) {
                var kept = document.createElement("option");
                kept.value = currentId;
                kept.textContent = detailDestinationLabel(currentId) || currentId;
                kept.selected = true;
                select.appendChild(kept);
            }
            select.value = currentId;
        }

        function detailDestinationRows() {
            return detailDestinationList
                ? Array.prototype.slice.call(detailDestinationList.querySelectorAll("[data-gd-destination-row]"))
                : [];
        }

        function detailDestinationTakenIds(exceptRow) {
            var taken = Object.create(null);
            detailDestinationRows().forEach(function (row) {
                if (row === exceptRow) return;
                var select = row.querySelector("[data-gd-destination-select]");
                var id = select ? String(select.value || "") : "";
                if (id) taken[id] = true;
            });
            return taken;
        }

        function updateRequiredField(field) {
            if (!highlightRequired || !field) return;
            var required = field !== detailSettingBlock || !blockOptionalRockIds.has(detailSettingRock && detailSettingRock.value);
            if (required && !field.disabled && !String(field.value || "").trim()) {
                field.setAttribute("aria-invalid", "true");
            } else {
                field.removeAttribute("aria-invalid");
            }
        }

        function refreshDetailDestinationRows() {
            var rows = detailDestinationRows();
            var chosenCount = 0;
            rows.forEach(function (row) {
                var select = row.querySelector("[data-gd-destination-select]");
                var remove = row.querySelector("[data-gd-destination-remove]");
                if (select) {
                    // Список пересобирается: точки, занятые другими строками,
                    // в него не попадают, своя точка строки сохраняется.
                    fillDetailDestinationSelect(
                        select,
                        select.value,
                        detailDestinationTakenIds(row)
                    );
                    if (select.value) chosenCount += 1;
                    updateRequiredField(select);
                }
                if (remove) remove.disabled = rows.length <= 1;
            });
            if (detailDestinationCount) {
                var count = highlightRequired ? chosenCount : rows.length;
                detailDestinationCount.textContent = count
                    ? count + " " + (count === 1 ? "точка" : count < 5 ? "точки" : "точек")
                    : "не назначены";
            }
            if (detailDestinationAdd) {
                detailDestinationAdd.disabled = dispatcherRoleIsReadonly()
                    || !dispatcherShiftIsOpen()
                    || rows.length >= detailDumpPointOptions.length;
            }
        }

        function addDetailDestinationRow(destination) {
            if (!detailDestinationList) return;
            var row = document.createElement("div");
            row.className = "gd-detail-destination-row";
            row.setAttribute("data-gd-destination-row", "");

            var selectLabel = document.createElement("label");
            var selectCaption = document.createElement("span");
            selectCaption.textContent = "Точка";
            var select = document.createElement("select");
            select.setAttribute("data-gd-destination-select", "");
            if (destination && destination.dump_point_id) {
                rememberDetailDestinationLabel(destination.dump_point_id, destination.name);
            }
            fillDetailDestinationSelect(
                select,
                destination && destination.dump_point_id,
                detailDestinationTakenIds(null)
            );
            selectLabel.appendChild(selectCaption);
            selectLabel.appendChild(select);

            var distanceLabel = document.createElement("label");
            distanceLabel.className = "gd-detail-destination-distance";
            var distanceCaption = document.createElement("span");
            distanceCaption.textContent = "Плечо, км";
            var distance = document.createElement("input");
            distance.type = "text";
            distance.inputMode = "decimal";
            distance.maxLength = 12;
            distance.placeholder = "—";
            distance.value = String(destination && destination.transport_distance_km || "").replace(".", ",");
            distance.setAttribute("data-gd-destination-distance", "");
            distanceLabel.appendChild(distanceCaption);
            distanceLabel.appendChild(distance);

            var remove = document.createElement("button");
            remove.type = "button";
            remove.className = "gd-detail-destination-remove";
            remove.setAttribute("data-gd-destination-remove", "");
            remove.setAttribute("aria-label", "Убрать точку разгрузки");
            remove.textContent = "×";

            select.addEventListener("change", refreshDetailDestinationRows);
            remove.addEventListener("click", function () {
                row.remove();
                refreshDetailDestinationRows();
            });
            row.appendChild(selectLabel);
            row.appendChild(distanceLabel);
            row.appendChild(remove);
            detailDestinationList.appendChild(row);
            refreshDetailDestinationRows();
        }

        function collectDetailDestinations() {
            var seen = Object.create(null);
            var destinations = [];
            detailDestinationRows().forEach(function (row) {
                var select = row.querySelector("[data-gd-destination-select]");
                var distance = row.querySelector("[data-gd-destination-distance]");
                var id = select ? String(select.value || "") : "";
                if (!id || seen[id]) return;
                seen[id] = true;
                destinations.push({
                    dump_point_id: id,
                    transport_distance_km: distance ? distance.value : ""
                });
            });
            return destinations;
        }

        function showLocationFields() {
            var usePoint = Boolean(loadingSource && loadingSource.value);
            if (detailSettingHorizon) detailSettingHorizon.disabled = usePoint;
            if (detailSettingBlock) detailSettingBlock.disabled = usePoint;
            updateRequiredField(detailSettingHorizon);
            updateRequiredField(detailSettingBlock);
        }

        if (loadingSource) loadingSource.addEventListener("change", showLocationFields);
        if (highlightRequired) {
            [detailSettingHorizon, detailSettingBlock, detailSettingRock].forEach(function (field) {
                if (field) field.addEventListener(field === detailSettingRock ? "change" : "input", function () {
                    updateRequiredField(field);
                    if (field === detailSettingRock) updateRequiredField(detailSettingBlock);
                });
            });
        }

        function renderDetailSettings(settings) {
            if (!detailSettings) return;
            if (!settings || !settings.editable) {
                detailSettings.hidden = true;
                return;
            }
            detailSettings.hidden = false;
            if (detailSettingsTitle) detailSettingsTitle.textContent = settings.title || "Рабочие параметры комплекса";
            if (detailSettingsHint) detailSettingsHint.textContent = settings.hint || "";
            if (detailSettingsStatus) detailSettingsStatus.textContent = "";
            if (detailSettingHorizon) detailSettingHorizon.value = settings.loading_horizon || "";
            if (detailSettingBlock) detailSettingBlock.value = settings.loading_block || "";
            fillDetailSettingSelect(
                loadingSource,
                settings.loading_points,
                settings.loading_point_id,
                "Забой"
            );
            blockOptionalRockIds = new Set((settings.rock_types || []).filter(function (rock) {
                return rock.requires_block === false;
            }).map(function (rock) { return String(rock.id); }));
            fillDetailSettingSelect(detailSettingRock, settings.rock_types, settings.rock_type_id);
            showLocationFields();
            updateRequiredField(detailSettingRock);
            detailDumpPointOptions = settings.dump_points || [];
            if (detailDestinationList) detailDestinationList.innerHTML = "";
            var destinations = Array.isArray(settings.destinations) ? settings.destinations : [];
            if (!destinations.length && settings.dump_point_id) {
                destinations = [{
                    dump_point_id: settings.dump_point_id,
                    transport_distance_km: settings.transport_distance_km || ""
                }];
            }
            if (highlightRequired) {
                var activePoints = new Set(detailDumpPointOptions.map(function (point) { return String(point.id); }));
                destinations = destinations.filter(function (row) { return activePoints.has(String(row.dump_point_id)); });
            }
            destinations.forEach(addDetailDestinationRow);
            if (!destinations.length) {
                if (highlightRequired) addDetailDestinationRow();
                else if (detailDumpPointOptions.length) addDetailDestinationRow({dump_point_id: detailDumpPointOptions[0].id});
            }
            refreshDetailDestinationRows();
            if (detailSettingSave) detailSettingSave.disabled = dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
        }

        function detailSettingsErrorMessage(code) {
            if (code === "invalid_loading_point") return "Выберите действующую точку отгрузки из справочника.";
            if (code === "stale_board") return "Данные пульта уже изменились. Закройте карточку и откройте снова.";
            if (code === "dispatcher_shift_required") return "Сначала откройте смену Горного диспетчера.";
            if (code === "invalid_transport_distance") return "Плечо должно быть числом не меньше нуля.";
            if (code === "invalid_work_settings") return "Выберите действующие породу и точку разгрузки.";
            if (code === "inactive_role") return "Роль неактивна — доступен только просмотр.";
            return "Не удалось сохранить параметры.";
        }

        function saveDetailSettings() {
            if (!detailLayer || !detailSettingSave || detailSettingSave.disabled) return;
            var requestToken = getRequestToken();
            var url = detailLayer.dataset.gdSettingsUrl || "";
            if (!url) return;
            var destinations = collectDetailDestinations();
            if (!detailSettingRock || !detailSettingRock.value || !destinations.length) {
                if (detailSettingsStatus) detailSettingsStatus.textContent = "Выберите породу и хотя бы одну точку.";
                return;
            }
            var loadingPointId = loadingSource ? loadingSource.value : "";
            var usePoint = Boolean(loadingPointId);
            detailSettingSave.disabled = true;
            if (detailSettingsStatus) detailSettingsStatus.textContent = "Сохраняю…";
            fetch(url, {
                method: "POST",
                credentials: "same-origin",
                cache: "no-store",
                headers: {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(),
                    "X-Requested-With": "XMLHttpRequest"
                },
                body: JSON.stringify({
                    state_version: currentDispatcherBoardVersion(),
                    loading_source: usePoint ? "point" : "face",
                    loading_point_id: loadingPointId,
                    loading_horizon: !usePoint && detailSettingHorizon ? detailSettingHorizon.value : "",
                    loading_block: !usePoint && detailSettingBlock ? detailSettingBlock.value : "",
                    rock_type_id: detailSettingRock.value,
                    dump_point_ids: destinations.map(function (row) { return row.dump_point_id; }),
                    destinations: destinations
                })
            }).then(function (response) {
                return response.json().catch(function () { return {}; }).then(function (payload) {
                    if (!response.ok || !payload || payload.ok !== true ||
                        payload.contract !== "dispatcher-equipment-settings-v2" || !payload.settings) {
                        var error = new Error("settings_request_failed");
                        error.code = (payload && payload.error) || "";
                        throw error;
                    }
                    return payload;
                });
            }).then(function (payload) {
                if (global.AppRealtime && typeof global.AppRealtime.wake === "function") {
                    global.AppRealtime.wake("dispatcher_settings_saved");
                }
                if (requestToken !== getRequestToken()) return;
                renderDetailSettings(payload.settings);
                if (detailSettingsStatus) detailSettingsStatus.textContent = "Настройки сохранены";
                global.setTimeout(function () {
                    if (requestToken === getRequestToken()) closeEquipmentCard();
                }, 650);
            }).catch(function (error) {
                if (requestToken !== getRequestToken()) return;
                if (detailSettingsStatus) detailSettingsStatus.textContent = detailSettingsErrorMessage(error && error.code);
                detailSettingSave.disabled = dispatcherRoleIsReadonly() || !dispatcherShiftIsOpen();
            });
        }

        function resetDetailSettings() {
            if (detailSettings) detailSettings.hidden = true;
            if (detailSettingsStatus) detailSettingsStatus.textContent = "";
        }

        if (detailSettingSave) {
            detailSettingSave.addEventListener("click", saveDetailSettings);
        }
        if (detailDestinationAdd) {
            detailDestinationAdd.addEventListener("click", function () {
                var usedIds = collectDetailDestinations().map(function (row) {
                    return String(row.dump_point_id);
                });
                var nextPoint = detailDumpPointOptions.find(function (option) {
                    return usedIds.indexOf(String(option.id)) === -1;
                });
                if (nextPoint) addDetailDestinationRow({dump_point_id: nextPoint.id});
            });
        }

        return {
            collectDestinations: collectDetailDestinations,
            render: renderDetailSettings,
            reset: resetDetailSettings
        };
    }

    global.createDispatcherDetailSettings = createDispatcherDetailSettings;
})(window, document);
