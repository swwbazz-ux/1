/* Device readouts for the APK's main board, including its offline copy. */
(function (win, doc) {
    "use strict";
    const bridge = win.CopperFieldPage;
    if (!bridge?.postMessage || !bridge.addEventListener || win.CopperTabletDeviceStatus) return;
    let surface, group, status, timer;
    function render() {
        const slot = surface.querySelector(".dispatcher-topbar .dispatcher-command-actions");
        if (!status || !slot) return;
        if (group?.parentNode !== slot) {
            group = slot.querySelector("[data-cr-mm-device-status]");
        }
        if (!group) {
            group = surface.createElement("div");
            group.className = "cr-mm-device-status";
            group.dataset.crMmDeviceStatus = "";
            group.innerHTML = '<span class="cr-mm-cellular" role="img">' +
                '<span aria-hidden="true"><i></i><i></i><i></i><i></i></span></span>' +
                '<span class="cr-mm-battery" role="img">' +
                '<i aria-hidden="true"></i><span aria-hidden="true"></span></span>';
            slot.appendChild(group);
        }
        const {battery, charging, cellular} = status;
        const signal = group.firstElementChild;
        const charge = group.lastElementChild;
        const signalLabel = cellular < 0 ? "Мобильный сигнал недоступен" : "Мобильный сигнал: " + cellular + " из 4";
        signal.title = signalLabel;
        signal.setAttribute("aria-label", signalLabel);
        signal.querySelectorAll("i").forEach((bar, i) => bar.classList.toggle("is-filled", i < cellular));
        const chargeLabel = battery < 0 ? "Заряд недоступен" :
            "Заряд " + battery + " %" + (charging ? ", питание подключено" : "");
        charge.title = chargeLabel;
        charge.setAttribute("aria-label", chargeLabel);
        charge.style.setProperty("--cr-mm-battery-level", Math.max(0, battery) + "%");
        charge.classList.toggle("is-charging", charging);
        charge.classList.toggle("is-low", !charging && battery >= 0 && battery <= 15);
        charge.lastElementChild.textContent = battery < 0 ? "—" : battery + "%";
    }
    function read() {
        bridge.postMessage('{"op":"device_status"}');
    }
    function sync() {
        const root = surface.documentElement;
        const visible = !doc.hidden && (root.classList.contains("cr-mm-tablet-page") ||
            root.classList.contains("cr-mm-tablet") && root.dataset.crPanelOpen === "top");
        if (visible && !timer) {
            read();
            timer = win.setInterval(read, 5000);
        } else if (!visible && timer) {
            win.clearInterval(timer);
            timer = null;
        }
        if (visible && !group?.isConnected) render();
    }
    bridge.addEventListener("message", event => {
        let value;
        try { value = JSON.parse(event.data); } catch (_) { return; }
        if (!Number.isInteger(value?.battery) || value.battery < -1 || value.battery > 100 ||
            !Number.isInteger(value.cellular) || value.cellular < -1 || value.cellular > 4 ||
            typeof value.charging !== "boolean") return;
        if (status && status.battery === value.battery && status.cellular === value.cellular &&
            status.charging === value.charging && group?.isConnected) return;
        status = value;
        render();
    });
    const panelObserver = new MutationObserver(sync);
    const headerObserver = new MutationObserver(() => { if (!group?.isConnected && status) sync(); });
    function useSurface(next) {
        if (surface === next) return;
        panelObserver.disconnect();
        headerObserver.disconnect();
        win.clearInterval(timer);
        timer = null;
        surface = next;
        group = null;
        panelObserver.observe(next.documentElement, {attributes:true, attributeFilter:["class","data-cr-panel-open"]});
        headerObserver.observe(next.body, {childList:true, subtree:true});
        sync();
    }
    win.CopperTabletDeviceStatus = {useSurface};
    doc.addEventListener("visibilitychange", sync);
    useSurface(doc);
})(window, document);
