    function updateDispatcherThemeIcons() {
        document.querySelectorAll("[data-dispatcher-theme-toggle]").forEach(function (toggle) {
            var shell = toggle.closest("[data-dispatcher-theme]") || document.querySelector("[data-dispatcher-theme]");
            var isNight = shell ? shell.classList.contains("dispatcher-night") : (localStorage.getItem("dispatcher-theme") || "night") === "night";
            toggle.textContent = "";
            toggle.dataset.themeIcon = isNight ? "moon" : "sun";
            toggle.setAttribute("aria-label", isNight ? "Переключить на дневной режим" : "Переключить на ночной режим");
            toggle.setAttribute("title", isNight ? "Дневной режим" : "Ночной режим");
        });
    }

    function bindDispatcherThemeToggle(toggle) {
        if (!toggle || toggle.dataset.themeBound === "true") {
            return;
        }
        toggle.dataset.themeBound = "true";
        toggle.addEventListener("click", function () {
            window.setTimeout(updateDispatcherThemeIcons, 0);
        });
    }

    function initDispatcherThemeControls() {
        updateDispatcherThemeIcons();
        document.querySelectorAll("[data-dispatcher-theme-toggle]").forEach(bindDispatcherThemeToggle);
    }

    window.initDispatcherThemeControls = initDispatcherThemeControls;
    initDispatcherThemeControls();

    function padDispatcherClockPart(value) {
        return String(value).padStart(2, "0");
    }

    function initDispatcherRadialClocks() {
        document.querySelectorAll(".dispatcher-radial-clock").forEach(function (clock) {
            if (clock.dataset.clockBound === "true") return;
            clock.dataset.clockBound = "true";
            var stopTimer = null;
            var board = clock.closest("[data-dispatcher-embedded-cards] .dispatcher-board");
            if (board) {
                var serverTime = Date.parse(board.dataset.serverNow);
                var offset = Number.isFinite(serverTime) ? serverTime - Date.now() : 0;
                window.dispatcherBoardTime = function () { return Date.now() + offset; };
            }
            var timeNode = clock.querySelector(".dispatcher-radial-clock-face strong");
            var dateNode = clock.querySelector(".dispatcher-radial-clock-face span");

            function updateClockTime() {
                if (!clock.isConnected) {
                    window.clearInterval(clockInterval);
                    return;
                }
                var now = window.dispatcherBoardTime ? new Date(window.dispatcherBoardTime()) : new Date();
                var businessParts = new Intl.DateTimeFormat("ru-RU", {
                    timeZone: "Asia/Vladivostok",
                    year: "numeric",
                    month: "2-digit",
                    day: "2-digit",
                    hour: "2-digit",
                    minute: "2-digit",
                    hourCycle: "h23"
                }).formatToParts(now).reduce(function (parts, item) {
                    parts[item.type] = item.value;
                    return parts;
                }, {});
                if (timeNode) {
                    timeNode.innerHTML = '<span class="dispatcher-radial-clock-hour">' + businessParts.hour + '</span><span class="dispatcher-radial-clock-separator" aria-hidden="true">:</span><span class="dispatcher-radial-clock-minute">' + businessParts.minute + '</span>';
                }
                if (dateNode) {
                    dateNode.textContent = businessParts.day + "." + businessParts.month + "." + businessParts.year;
                }
            }

            function isMusicModeSaved() {
                try {
                    return window.sessionStorage.getItem("dispatcher-radial-clock-music") === "true";
                } catch (error) {
                    return false;
                }
            }

            function saveMusicMode(isActive) {
                try {
                    window.sessionStorage.setItem("dispatcher-radial-clock-music", isActive ? "true" : "false");
                } catch (error) {}
            }

            function setClockMusicActive(isActive) {
                window.clearTimeout(stopTimer);
                clock.classList.toggle("is-music", isActive);
                clock.classList.remove("is-music-stopping");
                clock.setAttribute("aria-pressed", isActive ? "true" : "false");
                clock.setAttribute("title", isActive ? "Выключить визуальный режим" : "Включить визуальный режим");
            }

            function toggleClockMusic() {
                if (!clock.classList.contains("is-music")) {
                    setClockMusicActive(true);
                    saveMusicMode(true);
                    return;
                }

                window.clearTimeout(stopTimer);
                clock.classList.remove("is-music");
                clock.classList.add("is-music-stopping");
                clock.setAttribute("aria-pressed", "false");
                clock.setAttribute("title", "Включить визуальный режим");
                saveMusicMode(false);
                stopTimer = window.setTimeout(function () {
                    clock.classList.remove("is-music-stopping");
                }, 700);
            }

            updateClockTime();
            var clockInterval = window.setInterval(updateClockTime, 1000);
            clock.setAttribute("role", "button");
            clock.setAttribute("tabindex", "0");
            setClockMusicActive(isMusicModeSaved());
            clock.addEventListener("click", toggleClockMusic);
            clock.addEventListener("keydown", function (event) {
                if (event.key !== "Enter" && event.key !== " ") {
                    return;
                }
                event.preventDefault();
                toggleClockMusic();
            });
        });
    }

    window.initDispatcherRadialClocks = initDispatcherRadialClocks;
    initDispatcherRadialClocks();
