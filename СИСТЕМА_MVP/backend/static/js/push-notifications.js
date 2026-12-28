(function (window, document) {
    "use strict";

    /* Подписка телефона на уведомления и значок на иконке приложения.

       Разрешение не спрашиваем при загрузке: браузер запоминает отказ навсегда,
       и переспросить будет нельзя. Ждём осознанного нажатия на кнопку
       [data-push-enable] либо продолжаем работу, если разрешение уже выдано. */

    var KEY_URL = "/push/key/";
    var SUBSCRIBE_URL = "/push/subscribe/";
    var PENDING_URL = "/push/pending/";
    var dispatcher = document.body && document.body.dataset.appRoleCode === "dispatcher";
    var MUTE_KEY = "dispatcher-push-muted-v1";
    var statusTimer;

    // Уведомления Windows и звук открытого Пульта настраиваются отдельно.
    // Учитываем выбор и на страницах без шапки, например в отчётах.
    function muted() {
        if (!dispatcher) return false;
        try { return window.localStorage.getItem(MUTE_KEY) === "1"; }
        catch (error) { return false; }
    }

    function showPreference(message) {
        if (!dispatcher) return;
        var button = document.querySelector("[data-dispatcher-push-toggle]");
        if (!button) return;
        var on = !muted() && window.Notification.permission === "granted";
        button.hidden = false;
        button.setAttribute("aria-pressed", String(on));
        button.title = "Уведомления на этом компьютере " + (on ? "включены" : "выключены");
        var status = document.querySelector("[data-dispatcher-push-status]");
        if (status && message) {
            window.clearTimeout(statusTimer);
            status.textContent = message;
            status.hidden = false;
            statusTimer = window.setTimeout(function () { status.hidden = true; }, 3500);
        }
    }

    function dispatcherWorker(registration) {
        return registration && registration.active &&
            registration.active.scriptURL === window.location.origin + "/dispatcher-sw.js";
    }

    async function disconnect(registration, subscription) {
        if (!dispatcher || !dispatcherWorker(registration) || !subscription) return;
        // Отключаем именно эту подписку даже при недоступности сервера.
        var endpoint = subscription.endpoint;
        await subscription.unsubscribe();
        if (await registration.pushManager.getSubscription()) throw Error("Подписка активна");
        window.fetch("/push/unsubscribe/", {
            method: "POST", credentials: "same-origin", keepalive: true,
            headers: {"Content-Type": "application/json", "X-CSRFToken": csrfToken()},
            body: JSON.stringify({endpoint: endpoint})
        }).catch(function () {});
    }

    async function stopDispatcherPush() {
        hideInvite();
        var setup = document.querySelector("[data-push-setup]");
        if (setup) setup.hidden = true;
        var registration = await window.navigator.serviceWorker.getRegistration();
        if (!dispatcherWorker(registration)) return;
        var subscription = await registration.pushManager.getSubscription();
        if (muted()) await disconnect(registration, subscription);
    }

    function bindPreference() {
        var button = document.querySelector("[data-dispatcher-push-toggle]");
        if (button) button.addEventListener("click", async function () {
            if (button.disabled) return;
            button.disabled = true;
            try {
                if (!muted() && window.Notification.permission === "granted") {
                    window.localStorage.setItem(MUTE_KEY, "1");
                    await stopDispatcherPush();
                    showPreference("Уведомления выключены");
                } else {
                    if (window.Notification.permission === "denied") {
                        showPreference("Разрешите уведомления в браузере");
                        return;
                    }
                    window.localStorage.removeItem(MUTE_KEY);
                    if (await enable({interactive: true})) {
                        hideInvite();
                        showPreference("Уведомления включены");
                    } else {
                        window.localStorage.setItem(MUTE_KEY, "1");
                        await stopDispatcherPush();
                        showPreference("Не удалось включить уведомления");
                    }
                }
            } catch (error) {
                showPreference("Сбой настройки. Повторите");
            } finally {
                button.disabled = false;
            }
        });
        showPreference();
        window.addEventListener("storage", function (event) {
            if (event.key !== MUTE_KEY) return;
            if (muted()) hideInvite();
            showPreference();
        });
    }

    function cookie(name) {
        var prefix = name + "=";
        var item = document.cookie.split(";").map(function (part) {
            return part.trim();
        }).find(function (part) {
            return part.indexOf(prefix) === 0;
        });
        return item ? decodeURIComponent(item.slice(prefix.length)) : "";
    }

    function csrfToken() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return cookie("csrftoken") || (meta && meta.content) || "";
    }

    function urlBase64ToUint8Array(value) {
        var padding = "=".repeat((4 - (value.length % 4)) % 4);
        var base64 = (value + padding).replace(/-/g, "+").replace(/_/g, "/");
        var raw = window.atob(base64);
        var output = new Uint8Array(raw.length);
        for (var i = 0; i < raw.length; i += 1) {
            output[i] = raw.charCodeAt(i);
        }
        return output;
    }

    function supported() {
        return Boolean(
            window.navigator &&
            "serviceWorker" in window.navigator &&
            "PushManager" in window &&
            window.Notification
        );
    }

    function setBadge(count) {
        try {
            if (count > 0 && window.navigator.setAppBadge) {
                window.navigator.setAppBadge(count);
            } else if (window.navigator.clearAppBadge) {
                window.navigator.clearAppBadge();
            }
        } catch (error) {}
    }

    function refreshBadge() {
        return window.fetch(PENDING_URL, {
            credentials: "same-origin",
            cache: "no-store",
            headers: {"X-Requested-With": "XMLHttpRequest"}
        }).then(function (response) {
            return response.ok ? response.json() : null;
        }).then(function (payload) {
            if (payload && payload.ok) setBadge(Number(payload.badge) || 0);
        }).catch(function () {});
    }

    function subscribe(registration, publicKey) {
        if (muted() || (dispatcher && !dispatcherWorker(registration))) return Promise.resolve(null);
        return registration.pushManager.getSubscription().then(function (existing) {
            if (muted()) return null;
            if (existing) return existing;
            return registration.pushManager.subscribe({
                userVisibleOnly: true,
                applicationServerKey: urlBase64ToUint8Array(publicKey)
            });
        }).then(function (subscription) {
            if (!subscription) return null;
            if (muted()) return disconnect(registration, subscription).then(function () { return null; });
            var payload = subscription.toJSON ? subscription.toJSON() : {};
            return window.fetch(SUBSCRIBE_URL, {
                method: "POST",
                credentials: "same-origin",
                cache: "no-store",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfToken(),
                    "X-Requested-With": "XMLHttpRequest"
                },
                body: JSON.stringify({
                    endpoint: subscription.endpoint,
                    keys: payload.keys || {}
                })
            }).then(function (response) {
                if (muted()) return disconnect(registration, subscription).then(function () { return null; });
                if (dispatcher && !response.ok) return null;
                showPreference();
                return subscription;
            });
        });
    }

    function enable(options) {
        var interactive = !!(options && options.interactive);
        if (!supported() || muted()) return Promise.resolve(false);

        return window.fetch(KEY_URL, {credentials: "same-origin", cache: "no-store"})
            .then(function (response) {
                return response.ok ? response.json() : null;
            })
            .then(function (payload) {
                if (muted() || !payload || !payload.ok || !payload.configured || !payload.public_key) {
                    return false;
                }
                var permission = window.Notification.permission;
                if (permission === "denied") return false;
                if (permission !== "granted") {
                    /* Спрашиваем только по явному действию человека. */
                    if (!interactive) return false;
                    return window.Notification.requestPermission().then(function (result) {
                        if (result !== "granted") return false;
                        return window.navigator.serviceWorker.ready.then(function (registration) {
                            return subscribe(registration, payload.public_key);
                        }).then(Boolean);
                    });
                }
                return window.navigator.serviceWorker.ready.then(function (registration) {
                    return subscribe(registration, payload.public_key);
                }).then(Boolean);
            })
            .catch(function () {
                return false;
            });
    }

    function bindEnableButtons() {
        document.querySelectorAll("[data-push-enable]").forEach(function (button) {
            if (button.dataset.pushEnableBound === "true") return;
            button.dataset.pushEnableBound = "true";
            button.addEventListener("click", function () {
                button.disabled = true;
                enable({interactive: true}).then(function (ok) {
                    button.disabled = false;
                    button.dataset.pushEnabled = ok ? "true" : "false";
                    if (ok) {
                        showPreference();
                        refreshBadge();
                        hideInvite();
                    } else {
                        /* Человек нажал «Блокировать» — кнопка больше не поможет. */
                        renderInvite();
                    }
                });
            });
        });
    }

    /* Приглашение включить уведомления в начале смены.

       Показываем только пока разрешение не запрошено. Отказ «Позже» прячет
       карточку до следующей смены и НЕ тратит единственную попытку спросить:
       системное окно всплывает лишь по нажатию «Включить». */
    /* У каждой роли свой поддомен, поэтому хранилище и так раздельное. */
    var DISMISS_KEY = "push-invite-dismissed-shift";

    function inviteNode() {
        return document.querySelector("[data-push-invite]");
    }

    function dismissedShift() {
        try {
            return window.localStorage.getItem(DISMISS_KEY) || "";
        } catch (error) {
            return "";
        }
    }

    function hideInvite() {
        var invite = inviteNode();
        if (invite) invite.hidden = true;
    }

    function renderInvite() {
        var invite = inviteNode();
        if (!invite || !supported()) return;
        if (muted()) return hideInvite();

        var permission = window.Notification.permission;
        if (permission === "granted") {
            invite.hidden = true;
            return;
        }
        if (permission === "denied") {
            /* Кнопка бесполезна: разрешение можно вернуть только в настройках. */
            var title = invite.querySelector("[data-push-title]");
            var text = invite.querySelector("[data-push-text]");
            var actions = invite.querySelector("[data-push-actions]");
            if (title) title.textContent = "Уведомления запрещены";
            if (text) {
                /* Название приложения берём из карточки: экран у каждой роли свой. */
                var appName = invite.dataset.appName || "приложение";
                text.textContent = "События смены придётся смотреть в приложении."
                    + " Включить можно в настройках телефона: " + appName + " → Уведомления.";
            }
            if (actions) actions.hidden = true;
            invite.hidden = false;
            return;
        }
        if (dismissedShift() && dismissedShift() === String(invite.dataset.shiftKey || "")) {
            invite.hidden = true;
            return;
        }
        invite.hidden = false;
    }

    function bindInvite() {
        var invite = inviteNode();
        if (!invite || invite.dataset.pushInviteBound === "true") return;
        invite.dataset.pushInviteBound = "true";
        var later = invite.querySelector("[data-push-later]");
        if (later) {
            later.addEventListener("click", function () {
                try {
                    window.localStorage.setItem(DISMISS_KEY, String(invite.dataset.shiftKey || ""));
                } catch (error) {}
                invite.hidden = true;
            });
        }
    }

    function start() {
        if (!supported()) return;
        if (dispatcher) bindPreference();
        bindEnableButtons();
        bindInvite();
        renderInvite();
        /* Уже разрешено — молча продлеваем подписку: она может истечь. */
        if (muted()) {
            stopDispatcherPush().catch(function () { showPreference("Не удалось отключить уведомления"); });
        } else if (window.Notification.permission === "granted") {
            enable({interactive: false});
        }
        refreshBadge();
        /* Вернулись в приложение — значок мог устареть. */
        document.addEventListener("visibilitychange", function () {
            if (!document.hidden) refreshBadge();
        });
    }

    window.AppPushNotifications = {
        enable: enable,
        refreshBadge: refreshBadge,
        setBadge: setBadge,
        // Не показываем мастер первой настройки после осознанной отписки.
        supported: function () { return supported() && !muted(); },
        /* Экран водителя перерисовывает вкладки, приглашение надо переподнять. */
        refreshInvite: function () {
            bindEnableButtons();
            bindInvite();
            renderInvite();
        }
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
})(window, document);
