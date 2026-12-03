package ru.copperresources.mobile;

import android.app.Activity;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.ComponentName;
import android.content.Context;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.os.Handler;
import android.os.Looper;
import android.widget.Toast;
import java.lang.ref.WeakReference;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import org.json.JSONArray;
import org.json.JSONObject;

/** Encrypted durable outbox. Networking never starts an Activity or controls another application's UI. */
final class TabletMaxBackground {
    interface Result<T> { void done(T value); void failed(String message); }
    record DestinationChoices(long owner, TabletMaxDestination current, List<TabletMaxDestination> options) {}
    private static final String SETUP_REQUIRED = "Сначала подключите служебный MAX в обслуживании планшета.";
    private static final int JOB = 84350;
    private static TabletMaxBackground instance;
    static synchronized TabletMaxBackground get(Context context) {
        if (instance == null) instance = new TabletMaxBackground(context.getApplicationContext());
        return instance;
    }
    private final Context context;
    private final TabletMaxSession store;
    private final ExecutorService control = Executors.newSingleThreadExecutor(), network = Executors.newSingleThreadExecutor();
    private final Handler main = new Handler(Looper.getMainLooper());
    private WeakReference<Activity> activity = new WeakReference<>(null);
    private Toast statusToast;
    private final java.util.LinkedHashSet<String> completedNotices = new java.util.LinkedHashSet<>();
    private volatile boolean cancelPairing;
    private TabletMaxBackground(Context context) {
        this.context = context; store = new TabletMaxSession(context);
        ConnectivityManager manager = context.getSystemService(ConnectivityManager.class);
        if (manager != null) manager.registerDefaultNetworkCallback(new ConnectivityManager.NetworkCallback() {
            @Override public void onAvailable(Network available) { kick(); }
        });
    }
    void attach(Activity current) { activity = new WeakReference<>(current); kick(); }
    private void notice(String message) {
        main.post(() -> showNotice(message));
    }
    private void showNotice(String message) {
        Activity current = activity.get();
        if (current == null || current.isFinishing() || !current.hasWindowFocus()) return;
        // Replace the progress toast immediately rather than queue success behind it.
        if (statusToast != null) statusToast.cancel();
        statusToast = Toast.makeText(current, message, Toast.LENGTH_LONG);
        statusToast.show();
        android.util.Log.i("MiningMasterTablet", "max_feedback text=" + message);
    }
    private boolean internetAvailable() {
        ConnectivityManager manager = context.getSystemService(ConnectivityManager.class);
        NetworkCapabilities capabilities = manager == null ? null : manager.getNetworkCapabilities(manager.getActiveNetwork());
        return capabilities != null && capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET);
    }
    private void jobNotice(String id, String state, boolean existing) {
        final String message;
        if ("SENT".equals(state)) message = existing ? "Эта расстановка уже отправлена в MAX." : "✓ Расстановка отправлена в MAX.";
        else if (!"QUEUED".equals(state)) message = "Проверяем подтверждение отправки в MAX…";
        else message = internetAvailable() ? "Отправляем расстановку в MAX…"
            : "Нет интернета. Расстановка отправится автоматически, когда появится связь.";
        main.post(() -> {
            if ("SENT".equals(state)) {
                completedNotices.add(id);
                if (completedNotices.size() > 100) completedNotices.remove(completedNotices.iterator().next());
            } else if (completedNotices.contains(id)) return;
            showNotice(message);
        });
    }
    private static boolean ready(JSONObject s) { return !s.optString("token").isEmpty() && !s.optBoolean("auth_required"); }
    void cancelPairing() { cancelPairing = true; }
    void startPairing(Result<JSONObject> result) {
        cancelPairing = false;
        control.execute(() -> {
            try {
                JSONObject s = store.read();
                try (TabletMaxWire wire = new TabletMaxWire(s.getString("device_id"))) {
                    if (!s.optString("token").isEmpty()) {
                        try {
                            checkedLogin(wire, s);
                            android.util.Log.i("MiningMasterTablet", "max_background event=paired");
                            main.post(() -> result.done(new JSONObject())); kick(); return;
                        } catch (TabletMaxWire.Rejected invalid) {
                            // Only ask for a new QR authorization after MAX rejected the saved token.
                        }
                    }
                    long pairingDeadline = System.currentTimeMillis() + 15 * 60_000L;
                    while (!cancelPairing && System.currentTimeMillis() < pairingDeadline) {
                    JSONObject qr = wire.requestQr();
                    java.net.URI link = java.net.URI.create(qr.getString("qrLink"));
                    if (!"https".equals(link.getScheme()) || !"max.ru".equals(link.getHost()) || link.getUserInfo() != null)
                        throw new IllegalStateException("max_qr_origin");
                    main.post(() -> result.done(qr));
                    String track = qr.getString("trackId");
                    long expires = qr.getLong("expiresAt"), interval = Math.max(750, Math.min(5_000, qr.optLong("pollingInterval", 1_000)));
                    while (!cancelPairing && System.currentTimeMillis() < expires) {
                        if (wire.qrConfirmed(track)) {
                            String token = wire.confirmQr(track);
                            JSONObject login = wire.login(token), contact = login.getJSONObject("profile").getJSONObject("contact");
                            long self = contact.getLong("id");
                            if (!"Горный мастер".equalsIgnoreCase(TabletMaxWire.name(contact)) || (s.optLong("self_id") != 0 && s.getLong("self_id") != self))
                                throw new IllegalStateException("max_service_account_identity");
                            if (cancelPairing) return;
                            store.change(state -> state.put("token", login.optString("token", token)).put("self_id", self)
                                .put("auth_required", false));
                            android.util.Log.i("MiningMasterTablet", "max_background event=paired");
                            main.post(() -> result.done(new JSONObject())); kick(); return;
                        }
                        Thread.sleep(interval);
                    }
                    }
                    if (!cancelPairing) main.post(() -> result.failed("Подключение остановлено. Откройте его ещё раз, когда будете готовы сканировать QR."));
                }
            } catch (Exception failure) { diagnostic("pairing_failed", failure); if (!cancelPairing) main.post(() -> result.failed("Не удалось подтвердить служебный аккаунт MAX. Попробуйте новое подключение.")); }
        });
    }
    private JSONObject checkedLogin(TabletMaxWire wire, JSONObject saved) throws Exception {
        String token = saved.getString("token");
        long owner = saved.getLong("self_id");
        JSONObject login;
        try {
            login = wire.login(token);
        } catch (TabletMaxWire.Rejected rejected) {
            store.change(state -> {
                if (state.optLong("self_id") == owner && token.equals(state.optString("token"))) {
                    state.put("auth_required", true);
                }
            });
            throw rejected;
        }
        if (owner == 0 || login.getJSONObject("profile").getJSONObject("contact").getLong("id") != owner) {
            throw new IllegalStateException("max_session_owner");
        }
        String renewed = login.optString("token");
        if ((!renewed.isEmpty() && !renewed.equals(token)) || saved.optBoolean("auth_required")) {
            store.change(state -> {
                if (state.optLong("self_id") == owner && token.equals(state.optString("token"))) {
                    state.put("token", renewed.isEmpty() ? token : renewed).put("auth_required", false);
                }
            });
        }
        return login;
    }

    void loadDestinations(Result<DestinationChoices> result) {
        control.execute(() -> {
            try {
                JSONObject state = store.read();
                if (!ready(state)) {
                    main.post(() -> result.failed(SETUP_REQUIRED));
                    return;
                }
                TabletMaxDestination selected = TabletMaxDestination.current(state);
                if (!internetAvailable()) {
                    String message = "Подключите интернет, чтобы загрузить чаты MAX.";
                    if (selected != null) message += "\n\nТекущий получатель — " + selected.label();
                    String feedback = message;
                    main.post(() -> result.failed(feedback));
                    return;
                }
                long owner = state.getLong("self_id");
                try (TabletMaxWire wire = new TabletMaxWire(state.getString("device_id"))) {
                    JSONObject login;
                    try {
                        login = checkedLogin(wire, state);
                    } catch (TabletMaxWire.Rejected rejected) {
                        main.post(() -> result.failed(SETUP_REQUIRED));
                        return;
                    }
                    List<TabletMaxDestination> options = wire.destinations(login, owner);
                    TabletMaxDestination test = TabletMaxDestination.testDialog(state.optLong("recipient_id"));
                    if (test != null && options.stream().noneMatch(test::sameRoute) && canSendTo(wire, login, owner, test)) {
                        options.add(test);
                    }
                    main.post(() -> result.done(new DestinationChoices(owner, selected, options)));
                }
            } catch (Exception failure) {
                diagnostic("destinations_failed", failure);
                main.post(() -> result.failed("Не удалось загрузить чаты MAX. Повторите попытку."));
            }
        });
    }

    void saveDestination(long owner, TabletMaxDestination destination, Result<TabletMaxDestination> result) {
        control.execute(() -> {
            try {
                store.change(state -> {
                    if (!ready(state) || state.optLong("self_id") != owner) throw new IllegalStateException("max_session_owner");
                    state.put("destination", destination.saved());
                });
                main.post(() -> result.done(destination));
            } catch (Exception failure) {
                diagnostic("destination_save_failed", failure);
                main.post(() -> result.failed("Не удалось сохранить получателя MAX."));
            }
        });
    }

    void share(Activity current, String raw) {
        String text = TabletMaxShare.preparedText(raw); activity = new WeakReference<>(current);
        control.execute(() -> {
            try {
                JSONObject currentState = store.read();
                if (!ready(currentState)) {
                    main.post(() -> {
                        if (current.isFinishing() || !current.hasWindowFocus()) return;
                        try { TabletMaxSetup.show(current, this); }
                        catch (RuntimeException failure) { diagnostic("setup_failed", failure); notice("Не удалось открыть подключение MAX."); }
                    }); return;
                }
                if (TabletMaxDestination.current(currentState) == null) {
                    notice("Выберите получателя в MAX через обслуживание планшета.");
                    return;
                }
                final boolean[] added = {false}; final String[] id = {""}, feedbackState = {"QUEUED"};
                store.change(s -> {
                    TabletMaxDestination destination = TabletMaxDestination.current(s);
                    long owner = s.getLong("self_id");
                    JSONArray jobs = s.getJSONArray("jobs"); long now = System.currentTimeMillis(); String hash = hash(text);
                    JSONObject duplicate = findDuplicate(jobs, owner, destination, hash, now);
                    if (duplicate != null) {
                        id[0] = duplicate.getString("id"); feedbackState[0] = duplicate.getString("state"); return;
                    }
                    // Retain recent receipts but keep the encrypted journal bounded.
                    JSONArray kept = new JSONArray();
                    for (int i = 0; i < jobs.length(); i++) {
                        JSONObject old = jobs.getJSONObject(i);
                        if (!"SENT".equals(old.optString("state")) || now - old.optLong("created") < 24 * 60 * 60_000L) kept.put(old);
                    }
                    if (kept.length() >= 50) throw new IllegalStateException("max_outbox_full");
                    long cid = Math.max(now, s.optLong("last_cid") + 1); s.put("last_cid", cid);
                    id[0] = UUID.randomUUID().toString();
                    kept.put(new JSONObject().put("id", id[0]).put("cid", cid).put("created", now).put("hash", hash)
                        .put("text", text).put("owner", owner).put("destination", destination.saved()).put("state", "QUEUED"));
                    s.put("jobs", kept); added[0] = true;
                });
                android.util.Log.i("MiningMasterTablet", "max_background event=" + (added[0] ? "queued" : "existing") + " id=" + id[0]);
                jobNotice(id[0], feedbackState[0], !added[0]);
                schedule(); kick();
            } catch (Exception failure) { diagnostic("enqueue_failed", failure); notice("Не удалось сохранить отправку в MAX. Расстановка осталась на планшете."); }
        });
    }
    static JSONObject findDuplicate(JSONArray jobs, long owner, TabletMaxDestination destination,
                                    String hash, long now) throws Exception {
        for (int i = 0; i < jobs.length(); i++) {
            JSONObject job = jobs.getJSONObject(i);
            String status = job.optString("state");
            if (owner == job.optLong("owner") && hash.equals(job.optString("hash")) && !"FAILED".equals(status)
                    && (!"SENT".equals(status) || now - job.optLong("created") < 5_000)
                    && destination.sameRoute(TabletMaxDestination.forJob(job))) {
                return job;
            }
        }
        return null;
    }

    void kick() { network.execute(() -> flush(null)); }
    void runJob(Runnable finished) { network.execute(() -> flush(finished)); }
    private void schedule() {
        JobScheduler scheduler = context.getSystemService(JobScheduler.class);
        if (scheduler != null) scheduler.schedule(new JobInfo.Builder(JOB, new ComponentName(context, TabletMaxJobService.class))
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY).setMinimumLatency(30_000).setPersisted(true)
            .setBackoffCriteria(30_000, JobInfo.BACKOFF_POLICY_EXPONENTIAL).build());
    }
    private static boolean pending(JSONObject s) throws Exception {
        JSONArray jobs = s.getJSONArray("jobs");
        for (int i = 0; i < jobs.length(); i++) if (!"SENT".equals(jobs.getJSONObject(i).optString("state")) && !"FAILED".equals(jobs.getJSONObject(i).optString("state"))) return true;
        return false;
    }
    private void update(String id, String state, JSONObject receipt) throws Exception {
        store.change(s -> { JSONArray jobs = s.getJSONArray("jobs");
            for (int i = 0; i < jobs.length(); i++) { JSONObject job = jobs.getJSONObject(i);
                if (id.equals(job.getString("id"))) {
                    job.put("state", state);
                    if (receipt != null) job.put("message_id", receipt.optString("id")).put("server_time", receipt.optLong("time"));
                }
            }
        });
    }
    private void flush(Runnable finished) {
        try {
            JSONObject s = store.read(); if (!ready(s) || !pending(s)) return;
            try (TabletMaxWire wire = new TabletMaxWire(s.getString("device_id"))) {
                JSONObject login;
                try { login = checkedLogin(wire, s); }
                catch (TabletMaxWire.Rejected invalid) { notice("Для отправки нужно переподключить служебный MAX."); return; }
                long self = s.getLong("self_id");
                Set<Long> blockedChats = new HashSet<>();
                Map<Long, TabletMaxDestination> checkedChats = new HashMap<>();
                JSONArray jobs = s.getJSONArray("jobs");
                for (int i = 0; i < jobs.length(); i++) {
                    JSONObject job = jobs.getJSONObject(i); String state = job.getString("state"), id = job.getString("id");
                    if ("SENT".equals(state) || "FAILED".equals(state)) continue;
                    TabletMaxDestination destination = TabletMaxDestination.forJob(job);
                    if (job.getLong("owner") != self || destination == null) { update(id, "FAILED", null); continue; }
                    long chat = destination.chat();
                    if (blockedChats.contains(chat)) continue;
                    TabletMaxDestination checked = checkedChats.get(chat);
                    if (checked == null) {
                        if (!canSendTo(wire, login, self, destination)) {
                            blockedChats.add(chat);
                            notice("Чат MAX недоступен. Расстановка сохранена.");
                            continue;
                        }
                        checkedChats.put(chat, destination);
                    } else if (!destination.sameRoute(checked)) {
                        update(id, "FAILED", null);
                        continue;
                    }
                    if (!"QUEUED".equals(state)) {
                        JSONObject receipt;
                        try {
                            receipt = findReceipt(wire.history(chat), job, chat, self);
                        } catch (TabletMaxWire.Rejected unavailable) {
                            blockedChats.add(chat);
                            diagnostic("history_rejected", unavailable);
                            notice("Проверяем подтверждение отправки в MAX.");
                            continue;
                        }
                        if (receipt != null) { update(id, "SENT", receipt); logReceipt(id, receipt, "reconciled"); jobNotice(id, "SENT", false); continue; }
                        // No blind resend after losing the acknowledgement. Query again on reconnect.
                        update(id, "UNCERTAIN", null);
                        blockedChats.add(chat);
                        notice("Проверяем подтверждение отправки в MAX.");
                        continue;
                    }
                    update(id, "INFLIGHT", null);
                    try {
                        JSONObject receipt = wire.send(chat, job.getLong("cid"), job.getString("text"));
                        if (!receiptMatches(receipt, job, chat, self)) throw new IllegalStateException("max_receipt_mismatch");
                        update(id, "SENT", receipt); logReceipt(id, receipt, "acknowledged"); jobNotice(id, "SENT", false);
                    } catch (TabletMaxWire.Rejected rejected) {
                        update(id, "QUEUED", null);
                        blockedChats.add(chat);
                        diagnostic("send_rejected", rejected);
                        notice("MAX отклонил отправку в выбранный чат. Расстановка сохранена.");
                    } catch (Exception ambiguous) { update(id, "UNCERTAIN", null); throw ambiguous; }
                }
            }
        } catch (Exception failure) {
            diagnostic("retry_pending", failure);
            try {
                JSONArray jobs = store.read().getJSONArray("jobs");
                for (int i = 0; i < jobs.length(); i++) {
                    JSONObject job = jobs.getJSONObject(i); String state = job.getString("state");
                    if ("SENT".equals(state) || "FAILED".equals(state)) continue;
                    if ("QUEUED".equals(state) && internetAvailable())
                        notice("MAX пока недоступен. Расстановка сохранена — отправим автоматически.");
                    else jobNotice(job.getString("id"), state, false);
                    break;
                }
            } catch (Exception ignored) { /* Preserve the original transport/storage failure. */ }
        }
        finally {
            try { JSONObject state = store.read(); if (ready(state) && pending(state)) schedule(); }
            catch (Exception ignored) { /* Never replace an unreadable encrypted outbox. */ }
            if (finished != null) main.post(finished);
        }
    }
    private static boolean canSendTo(TabletMaxWire wire, JSONObject login, long self,
                                     TabletMaxDestination destination) throws Exception {
        try { return wire.verifyDestination(login, self, destination); }
        catch (TabletMaxWire.Rejected unavailable) {
            diagnostic("destination_check_failed", unavailable);
            return false;
        }
    }

    static boolean receiptMatches(JSONObject receipt, JSONObject job, long chat, long self) {
        return !receipt.optString("id").isEmpty() && job.optString("text").equals(receipt.optString("text"))
            && (!receipt.has("cid") || receipt.optLong("cid") == job.optLong("cid"))
            && (!receipt.has("sender") || receipt.optLong("sender") == self)
            && (!receipt.has("chatId") || receipt.optLong("chatId") == chat);
    }
    private static JSONObject findReceipt(JSONArray history, JSONObject job, long chat, long self) throws Exception {
        if (history != null) for (int i = 0; i < history.length(); i++) {
            JSONObject item = TabletMaxWire.message(history.getJSONObject(i));
            if (item.optLong("cid", -1) == job.getLong("cid") && receiptMatches(item, job, chat, self)) return item;
        }
        return null;
    }
    private static void logReceipt(String id, JSONObject receipt, String kind) {
        android.util.Log.i("MiningMasterTablet", "max_background event=" + kind + " id=" + id + " message_id=" + receipt.optString("id")
            + " server_time=" + receipt.optLong("time"));
    }
    private static String hash(String value) throws Exception {
        byte[] digest = MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8));
        StringBuilder result = new StringBuilder(); for (byte b : digest) result.append(String.format(java.util.Locale.ROOT, "%02x", b & 255)); return result.toString();
    }
    private static void diagnostic(String stage, Exception failure) {
        String detail = failure instanceof TabletMaxWire.Rejected ? ((TabletMaxWire.Rejected) failure).code
            : failure.getMessage() != null && failure.getMessage().matches("max_[a-z_]+[0-9]*") ? failure.getMessage() : "";
        android.util.Log.w("MiningMasterTablet", "max_background event=" + stage + " type=" + failure.getClass().getSimpleName()
            + (detail.isEmpty() ? "" : " code=" + detail));
    }
}
