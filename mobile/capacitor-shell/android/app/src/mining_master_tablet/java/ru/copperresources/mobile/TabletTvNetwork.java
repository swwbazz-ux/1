package ru.copperresources.mobile;

import android.content.Context;
import android.net.wifi.ScanResult;
import android.net.wifi.SupplicantState;
import android.net.wifi.WifiConfiguration;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import java.util.ArrayList;
import java.util.List;

/** Prepares the saved WLAN before opening the Android screen-mirroring route. */
final class TabletTvNetwork {
    static final long WAIT_MS = 15_000;
    enum Result { WAITING, READY, UNAVAILABLE, WIFI_FAILED }

    record Link(String name, int id) {}

    interface Radio {
        boolean enabled();
        boolean setEnabled(boolean enabled);
        Link association();
        int savedId(String name, int preferredId);
        int uniqueVisibleSavedId(long now);
        void scan();
        boolean join(int id);
    }

    private final Radio radio;
    private final String expectedName;
    private final int expectedId;
    private final long deadline;
    private final Link original;
    private boolean enabledHere;
    private boolean scanned;
    private int requestedId = -1;
    private Link prepared;

    TabletTvNetwork(Radio radio, String expectedName, int expectedId, long now) {
        this.radio = radio;
        this.expectedName = expectedName;
        this.expectedId = expectedId;
        deadline = now + WAIT_MS;
        original = radio.association();
    }

    Result advance(long now) {
        if (!radio.enabled()) {
            if (now >= deadline) return Result.WIFI_FAILED;
            if (!enabledHere && !(enabledHere = radio.setEnabled(true))) return Result.WIFI_FAILED;
            return Result.WAITING;
        }
        Link current = radio.association();
        if (current != null && (expectedName.isEmpty() || expectedName.equals(current.name()))) {
            prepared = current;
            return Result.READY;
        }
        if (now >= deadline) {
            // Existing installations and first pairing can still use Wi-Fi Direct.
            return expectedName.isEmpty() ? Result.READY : Result.UNAVAILABLE;
        }
        if (requestedId < 0) {
            if (expectedName.isEmpty() && !scanned) {
                scanned = true;
                radio.scan();
            }
            int selected = expectedName.isEmpty() ? radio.uniqueVisibleSavedId(now)
                : radio.savedId(expectedName, expectedId);
            if (selected >= 0) {
                requestedId = selected;
                if (!radio.join(selected) && !expectedName.isEmpty()) return Result.UNAVAILABLE;
            }
        }
        return Result.WAITING;
    }

    Link prepared() { return prepared; }

    void restore() {
        Link current = radio.association();
        int usedId = prepared == null ? requestedId : prepared.id();
        if (current != null && usedId >= 0 && current.id() != usedId) return;
        if (enabledHere) radio.setEnabled(false);
        else if (original != null && requestedId >= 0 && original.id() != requestedId
            && (current == null || current.id() != original.id())) radio.join(original.id());
    }

    @SuppressWarnings("deprecation") // This controller runs on the managed Android 11 Tab 11.
    static Radio androidRadio(Context context) {
        WifiManager wifi = context.getApplicationContext().getSystemService(WifiManager.class);
        if (wifi == null) throw new IllegalStateException("wifi_service_unavailable");
        return new Radio() {
            private List<WifiConfiguration> configured() {
                List<WifiConfiguration> list = wifi.getConfiguredNetworks();
                return list == null ? List.of() : list;
            }

            @Override public boolean enabled() { return wifi.isWifiEnabled(); }
            @Override public boolean setEnabled(boolean enabled) { return wifi.setWifiEnabled(enabled); }

            @Override public Link association() {
                WifiInfo info = wifi.getConnectionInfo();
                if (info == null || info.getSupplicantState() != SupplicantState.COMPLETED
                        || info.getNetworkId() < 0) return null;
                String name = ssid(info.getSSID());
                if (name.isEmpty()) {
                    for (WifiConfiguration network : configured()) {
                        if (network.networkId == info.getNetworkId()) {
                            name = ssid(network.SSID);
                            break;
                        }
                    }
                }
                return name.isEmpty() ? null : new Link(name, info.getNetworkId());
            }

            @Override public int savedId(String name, int preferredId) {
                int match = -1;
                int count = 0;
                for (WifiConfiguration network : configured()) {
                    if (!ssid(network.SSID).equals(name)) continue;
                    if (network.networkId == preferredId) return preferredId;
                    match = network.networkId;
                    count++;
                }
                return count == 1 ? match : -1;
            }

            @Override public int uniqueVisibleSavedId(long now) {
                List<String> visible = new ArrayList<>();
                for (ScanResult scan : wifi.getScanResults()) {
                    long age = now - scan.timestamp / 1000;
                    if (age >= 0 && age <= WAIT_MS) visible.add(ssid(scan.SSID));
                }
                int match = -1;
                for (WifiConfiguration network : configured()) {
                    if (!visible.contains(ssid(network.SSID))) continue;
                    if (match >= 0) return -1;
                    match = network.networkId;
                }
                return match;
            }

            @Override public void scan() { wifi.startScan(); }
            @Override public boolean join(int id) { return wifi.enableNetwork(id, true); }
        };
    }

    private static String ssid(String raw) {
        if (raw == null || "<unknown ssid>".equals(raw)) return "";
        return raw.length() >= 2 && raw.startsWith("\"") && raw.endsWith("\"")
            ? raw.substring(1, raw.length() - 1) : raw;
    }
}
