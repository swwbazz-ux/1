package ru.copperresources.mobile;

import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.widget.Toast;
import androidx.appcompat.app.AlertDialog;
import java.lang.ref.WeakReference;
import java.util.Collections;
import org.json.JSONObject;

/** One enrollment, then bounded reconnect to that exact receiver. No screen capture/server required. */
final class TabletTvController {
    private static TabletTvController instance;
    static synchronized TabletTvController get(Context context) {
        if (instance == null) instance = new TabletTvController(context.getApplicationContext());
        return instance;
    }
    private final Context context;
    private final SharedPreferences saved;
    private final Handler main = new Handler(Looper.getMainLooper());
    private WeakReference<MiningMasterTabletActivity> activity = new WeakReference<>(null);
    private TabletTvStatus status;
    private TabletTvGuard reconnect;
    private boolean pending, pairing, routing;
    private TabletTvNetwork wifi;
    private int priorEnabled;
    private String phase = "idle";
    private final Runnable wifiPoll = this::prepareWifi;
    private final Runnable timeout = () -> cancel(pairing
        ? "Телевизор не подключён. На работе включите ТВ и выберите его в списке."
        : "Телевизор не найден. Включите его и повторите подключение.");

    private TabletTvController(Context context) {
        this.context = context; saved = context.getSharedPreferences("mining_master_tv", Context.MODE_PRIVATE);
        BroadcastReceiver receiver = new BroadcastReceiver() {
            @Override public void onReceive(Context ignored, Intent intent) {
                android.os.Parcelable value = intent.getParcelableExtra("android.hardware.display.extra.WIFI_DISPLAY_STATUS");
                TabletTvStatus next = TabletTvStatus.read(value);
                if (next == null) {
                    android.util.Log.w("MiningMasterTablet", "tv_route event=status_unreadable parcel=" + (value == null ? "missing" : value.getClass().getName()));
                    return;
                }
                status = next;
                android.util.Log.i("MiningMasterTablet", "tv_route event=status feature=" + next.feature + " active=" + next.activeState + " peers=" + next.peers.size());
                if (next.activeState == 2 && next.active != null) {
                    if (routing && (pairing || connected()) && !savePairing(next.active)) {
                        cancel("Не удалось сохранить телевизор. Повторите подключение."); return;
                    }
                    if (connected() && (!pending || routing)) {
                        phase = "connected";
                        if (routing) { finishRouting(); notice("Экран приложения показывается на ТВ."); }
                    }
                } else if (!pending) {
                    phase = "idle";
                    restoreWifi();
                }
                publish(); TabletTvService.refresh();
            }
        };
        IntentFilter filter = new IntentFilter("android.hardware.display.action.WIFI_DISPLAY_STATUS_CHANGED");
        if (android.os.Build.VERSION.SDK_INT >= 33) context.registerReceiver(receiver, filter, Context.RECEIVER_NOT_EXPORTED);
        else context.registerReceiver(receiver, filter);
    }
    void attach(MiningMasterTabletActivity current) { activity = new WeakReference<>(current); publish(); }
    void pageReady() { publish(); }
    boolean pending() { return pending; }
    boolean reconnecting() { return routing && !pairing && reconnect != null; }
    String reconnectLabel() { return reconnect == null ? null : reconnect.label(status == null ? Collections.emptyList() : status.peers, SystemClock.elapsedRealtime()); }
    boolean consumeReconnect(String label, int count) { return reconnecting() && reconnect.consume(label, count, status == null ? Collections.emptyList() : status.peers, SystemClock.elapsedRealtime()); }
    private boolean connected() { return status != null && status.activeState == 2 && status.active != null && status.active.address.equals(saved.getString("address", "")); }
    void action(String op) {
        if ("settings".equals(op)) { settings(); return; }
        if (pending) { cancel("Подключение к ТВ отменено."); return; }
        if (connected()) { stop(); return; }
        begin(saved.getString("address", "").isEmpty());
    }
    private void begin(boolean first) {
        MiningMasterTabletActivity current = activity.get(); if (current == null || current.isFinishing()) return;
        if (android.os.Build.VERSION.SDK_INT != 30) { notice("Подключение ТВ подготовлено для Android 11 этого планшета."); return; }
        if (current.checkSelfPermission(android.Manifest.permission.ACCESS_FINE_LOCATION) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            notice("Для поиска ТВ нужно разрешение Android на ближайшие устройства. Включите его при подготовке планшета."); return;
        }
        if (!TabletTvService.available()) { notice("Помощник ТВ выключен. Включите его через обслуживание планшета."); return; }
        try {
            pairing = first;
            wifi = new TabletTvNetwork(TabletTvNetwork.androidRadio(context),
                first ? "" : saved.getString("wifi_name", ""), first ? -1 : saved.getInt("wifi_id", -1),
                SystemClock.elapsedRealtime());
            pending = true; phase = "wifi";
            publish();
            prepareWifi();
        } catch (RuntimeException unavailable) {
            String message = "Не удалось подготовить Wi-Fi для подключения к ТВ.";
            if (pending) cancel(message);
            else notice(message);
        }
    }

    private void prepareWifi() {
        if (!pending || routing || wifi == null) return;
        try {
            switch (wifi.advance(SystemClock.elapsedRealtime())) {
                case READY -> {
                    android.util.Log.i("MiningMasterTablet", "tv_route event=wifi_ready associated=" + (wifi.prepared() != null));
                    openCastSettings();
                }
                case WAITING -> main.postDelayed(wifiPoll, 500);
                case UNAVAILABLE -> cancel("Сохранённая сеть ТВ недоступна. Проверьте Wi-Fi в кабинете.");
                case WIFI_FAILED -> cancel("Не удалось включить Wi-Fi для подключения к ТВ.");
            }
        } catch (RuntimeException failure) {
            cancel("Не удалось подготовить Wi-Fi для подключения к ТВ.");
        }
    }

    private void openCastSettings() {
        MiningMasterTabletActivity current = activity.get();
        if (current == null || current.isFinishing()) { cancel("Подключение к ТВ отменено."); return; }
        priorEnabled = Settings.Global.getInt(context.getContentResolver(), "wifi_display_on", 0);
        long duration = pairing ? 120_000 : 30_000;
        reconnect = pairing ? null : new TabletTvGuard(saved.getString("address", ""), SystemClock.elapsedRealtime() + duration);
        try {
            if (!current.beginTvRoute(duration)) throw new IllegalStateException("tv_route_lease");
            routing = true; phase = "connecting";
            if (!Settings.Global.putInt(context.getContentResolver(), "wifi_display_on", 1)) throw new IllegalStateException("tv_route_enable");
            main.postDelayed(timeout, duration); publish();
            Intent intent = new Intent(Settings.ACTION_CAST_SETTINGS).setClassName("com.android.settings", "com.android.settings.Settings$WifiDisplaySettingsActivity");
            current.startActivity(intent);
            if (pairing) notice("Выберите телевизор. После подключения приложение запомнит его для кнопки «На ТВ».");
            android.util.Log.i("MiningMasterTablet", "tv_route event=begin mode=" + (pairing ? "pair" : "reconnect"));
        } catch (RuntimeException failure) { cancel("Не удалось открыть подключение ТВ. Повторите попытку."); }
    }

    private boolean savePairing(TabletTvGuard.Peer peer) {
        TabletTvNetwork.Link link = wifi == null ? null : wifi.prepared();
        if (!pairing && (link == null || !saved.getString("wifi_name", "").isEmpty())) return true;
        SharedPreferences.Editor edit = saved.edit().putString("address", peer.address).putString("name", peer.name);
        if (link != null) edit.putString("wifi_name", link.name()).putInt("wifi_id", link.id());
        else edit.remove("wifi_name").remove("wifi_id");
        return edit.commit();
    }

    void returnedToApp() {
        if (routing) cancel("Подключение к ТВ отменено.");
        else publish();
    }
    void cancel(String message) {
        if (!pending) return;
        phase = connected() ? "connected" : "idle";
        if (!connected()) {
            if (routing) try { Settings.Global.putInt(context.getContentResolver(), "wifi_display_on", priorEnabled); } catch (RuntimeException ignored) {}
            restoreWifi();
        }
        finishRouting(); publish(); notice(message);
        android.util.Log.i("MiningMasterTablet", "tv_route event=cancel");
    }
    private void finishRouting() {
        boolean usedSettings = routing;
        pending = false; routing = false; reconnect = null;
        main.removeCallbacks(timeout); main.removeCallbacks(wifiPoll);
        MiningMasterTabletActivity current = activity.get();
        if (usedSettings && current != null) {
            current.finishTvRoute();
            context.startActivity(new Intent(context, MiningMasterTabletActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_REORDER_TO_FRONT));
        }
    }

    private void restoreWifi() {
        TabletTvNetwork attempt = wifi;
        wifi = null;
        if (attempt != null) {
            try { attempt.restore(); }
            catch (RuntimeException ignored) { android.util.Log.w("MiningMasterTablet", "tv_route event=wifi_restore_failed"); }
        }
    }
    private void stop() {
        try {
            if (!Settings.Global.putInt(context.getContentResolver(), "wifi_display_on", 0)) throw new IllegalStateException();
            phase = "stopping"; publish();
        } catch (RuntimeException failure) { notice("Не удалось остановить показ. Повторите попытку."); }
    }
    private void settings() {
        MiningMasterTabletActivity current = activity.get(); if (current == null) return;
        new AlertDialog.Builder(current).setTitle("Телевизор раскомандировки")
            .setMessage(saved.getString("name", "Телевизор ещё не выбран") + "\n\nПосле первого подключения кнопка «На ТВ» будет подключать этот телевизор.")
            .setPositiveButton("Выбрать другой", (dialog, which) -> { if (pending) cancel("Подключение отменено."); begin(true); })
            .setNegativeButton("Закрыть", null).show();
    }
    private void notice(String text) { main.post(() -> Toast.makeText(context, text, Toast.LENGTH_LONG).show()); }
    private void publish() {
        MiningMasterTabletActivity current = activity.get(); if (current == null) return;
        try { current.publishTv(new JSONObject().put("phase", phase).put("name", saved.getString("name", "")).put("helper", TabletTvService.available())); }
        catch (org.json.JSONException ignored) {}
    }
}
