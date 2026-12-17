(function () {
    "use strict";

    const link = document.getElementById("download");
    // In-app browsers may block automatic downloads. Keep the same link available.
    function start() {
        if (document.visibilityState !== "visible") return;
        document.removeEventListener("visibilitychange", start);
        document.getElementById("download-title").textContent = "Начинаем загрузку";
        document.getElementById("download-hint").textContent = "Если загрузка не началась, нажмите кнопку ниже.";
        link.click();
    }

    document.addEventListener("visibilitychange", start);
    start();
})();
