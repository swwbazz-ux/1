(function () {
    "use strict";
    var initial = document.getElementById("eo-live-manifest");
    if (!initial) return;
    var manifest = JSON.parse(initial.textContent);
    if (!manifest || !manifest.host) return;
    var body = document.body;
    var role = "excavator_operator";
    var modules = ["js/excavator-work-runtime-v1.js", "js/excavator-work-screen-v1.js"];
    var requested = "";
    var retryAfter = 0;
    var lastWorkerCheck = 0;
    var workerTarget = "";
    var pending = null;
    var ready = null;
    var retryAssetsAt = 0;

    function sameProtocol(candidate) {
        return candidate && candidate.roleCode === role &&
            candidate.appContractVersion === body.dataset.appContractVersion &&
            /^excavator-mobile-shell-v[0-9]+$/.test(candidate.shellVersion);
    }

    // Only the build may differ. Never bypass a role/protocol mismatch or
    // replace storage, the outbox or the transport in a running session.
    function compatible(server, worker) {
        return body.dataset.appRoleCode === role && sameProtocol(server) &&
            server.liveHost === manifest.host && (!worker || sameProtocol(worker));
    }

    function observe(event) {
        var state = event.detail;
        if (!state || state.serverUnavailable || !compatible(state.server, state.serviceWorker)) return;
        var target = state.server.shellVersion;
        if (document.hidden || navigator.onLine === false) return;
        var differs = target !== body.dataset.appShellVersion;
        if (navigator.serviceWorker && (workerTarget !== target || Date.now() >= lastWorkerCheck + 60000) &&
                (differs || (state.serviceWorker && state.serviceWorker.shellVersion !== target))) {
            lastWorkerCheck = Date.now();
            workerTarget = target;
            window.AppPwaContractGuard.getRegistration().then(function (registration) {
                if (registration && registration.update) return registration.update();
            }).catch(function () {});
        }
        if (!differs) {
            requested = "";
            return;
        }
        if (requested === target && Date.now() < retryAfter) return;
        if (requested !== target) retryAssetsAt = 0;
        requested = target;
        retryAfter = Date.now() + 15000;
        window.setTimeout(function () {
            if (requested === target && window.AppRealtime && !document.hidden) {
                window.AppRealtime.requestReconcile("excavator_release");
            }
        }, 0);
    }

    function load(name, integrity, version, staged) {
        var css = name.startsWith("css/");
        var old = css && Array.from(document.querySelectorAll('link[rel="stylesheet"]')).find(function (link) {
            return new URL(link.href).pathname === "/static/" + name;
        });
        if (css && !old) throw new Error("Missing stylesheet");
        if (!/^sha384-[a-zA-Z0-9+/]{64}$/.test(integrity)) throw new Error("Missing integrity");
        return new Promise(function (resolve, reject) {
            var node = document.createElement(css ? "link" : "script");
            var url = "/static/" + name + "?v=" + version;
            node.integrity = integrity;
            staged.push({node: node, old: old});
            var timer = setTimeout(fail, 10000);
            function fail() {
                clearTimeout(timer);
                reject(new Error("Excavator release asset unavailable"));
            }
            node.onerror = fail;
            node.onload = function () {
                clearTimeout(timer);
                if (!css && typeof node.installWorkModule !== "function") return fail();
                resolve(node.installWorkModule);
            };
            if (css) {
                node.rel = "stylesheet";
                node.media = "not all";
                node.href = url;
                old.after(node);
            } else {
                node.dataset.eoStage = "true";
                node.src = url;
                document.head.appendChild(node);
            }
        });
    }

    function safe(previous, next, version) {
        var guard = window.AppPwaContractGuard;
        var state = guard.getState();
        return !document.hidden && navigator.onLine !== false &&
            !state.serverUnavailable && compatible(state.server, state.serviceWorker) &&
            state.server.shellVersion === version && previous.isConnected &&
            previous.dataset.eoInitialized === "1" &&
            ["eoAccessId", "eoEmployeeId", "eoCurrentExcavatorId", "eoServerShiftId"].every(function (key) {
                return previous.dataset[key] === next.dataset[key];
            }) &&
            !window.excavatorHasPendingWork({liveWork: true}) &&
            !window.operationalOutboxPendingCount &&
            !document.querySelector("[data-eo-free-bucket-modal]:not([hidden]), [data-eo-hourly-report-modal]:not([hidden]), .app-confirm-modal:not([hidden]), .is-holding, .is-dragging, .is-pending");
    }

    // Never hold the realtime lane while the next scripts are downloading.
    // Only a subsequent, fresh fragment can install them.
    function take(previous, next, data) {
        var version = next.dataset.eoPwaVersion;
        if (ready && (ready.version !== version || !data ||
                JSON.stringify(ready.integrity) !== JSON.stringify(data.integrity))) ready.discard();
        if (version === body.dataset.appShellVersion) return null;
        var state = window.AppPwaContractGuard.getState();
        // A release of a persistent dependency (or rollback to a pre-live
        // build) must not disable the existing validated data channel.
        if (!data || data.host !== manifest.host || !compatible(state.server, state.serviceWorker)
                || version !== state.server.shellVersion) {
            next.dataset.eoPwaVersion = body.dataset.appShellVersion;
            return null;
        }
        if (ready && safe(previous, next, version)) return ready;
        next.dataset.eoPwaVersion = body.dataset.appShellVersion;
        if (!pending && !ready && Date.now() >= retryAssetsAt && !document.hidden && navigator.onLine !== false) {
            pending = prepare(version, data).then(function (release) {
                if (requested !== version) return release.discard();
                ready = release;
                window.AppRealtime.requestReconcile("excavator_release_ready");
            }).catch(function () {
                retryAssetsAt = Date.now() + 15000;
            }).finally(function () { pending = null; });
        }
        return null;
    }

    async function prepare(version, data) {
        var staged = [];
        var previousExports = {};
        var keys = ["ExcavatorWorkRuntime", "initExcavatorWorkShell", "applyOperationalStateRefresh",
            "excavatorHasPendingWork", "refreshExcavatorWorkFromServer", "syncExcavatorViewportHeight",
            "applyExcavatorPendingFieldEvents", "confirmExcavatorFieldEvent", "attendExcavatorFieldEvent"];
        function discard() {
            staged.forEach(function (item) { item.node.remove(); });
            Object.keys(previousExports).forEach(function (key) { window[key] = previousExports[key]; });
            ready = null;
        }
        try {
            var changedStyles = Object.keys(manifest.integrity).filter(function (name) {
                return name.startsWith("css/") && data.integrity[name] !== manifest.integrity[name];
            });
            var factories = await Promise.all(modules.concat(changedStyles).map(function (name) {
                return load(name, data.integrity[name], version, staged);
            }));
            return {
                version: version,
                integrity: data.integrity,
                discard: discard,
                start: function () {
                    keys.forEach(function (key) { previousExports[key] = window[key]; });
                    factories[0]();
                    factories[1]();
                },
                finish: function () {
                    staged.forEach(function (item) {
                        if (item.old) {
                            item.node.media = "all";
                            item.old.remove();
                        } else item.node.remove();
                    });
                    manifest = data;
                    body.dataset.appShellVersion = version;
                    ready = null;
                    requested = "";
                    window.dispatchEvent(new CustomEvent("excavator-release-applied", {detail: {version: version}}));
                }
            };
        } catch (error) {
            discard();
            throw error;
        }
    }

    window.ExcavatorLive = {compatible: compatible, take: take};
    window.addEventListener("app-pwa-contract-state", observe);
})();
