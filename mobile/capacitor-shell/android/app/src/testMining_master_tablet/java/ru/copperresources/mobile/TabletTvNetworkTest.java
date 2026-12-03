package ru.copperresources.mobile;

import java.util.ArrayList;
import java.util.List;
import org.junit.Test;
import static org.junit.Assert.*;
import static ru.copperresources.mobile.TabletTvNetwork.Result.*;

public class TabletTvNetworkTest {
    private static final TabletTvNetwork.Link TV_WIFI = new TabletTvNetwork.Link("Зал", 7);
    private static final TabletTvNetwork.Link BEFORE = new TabletTvNetwork.Link("Мастерская", 3);

    @Test public void wakesWifiAndWaitsForSavedNetworkFromMobileOnly() {
        FakeRadio radio = new FakeRadio();
        radio.enabled = false;
        TabletTvNetwork connection = prepare(radio);
        assertEquals(WAITING, connection.advance(0));
        assertEquals(WAITING, connection.advance(200));
        assertEquals(List.of("wifi:true"), radio.commands);
        radio.enabled = true;
        assertEquals(WAITING, connection.advance(500));
        assertEquals(List.of("wifi:true", "join:7"), radio.commands);
        assertEquals(WAITING, connection.advance(1_000));
        radio.link = TV_WIFI;
        assertEquals(READY, connection.advance(1_500));
        assertEquals(TV_WIFI, connection.prepared());
        connection.restore();
        assertEquals(List.of("wifi:true", "join:7", "wifi:false"), radio.commands);
    }

    @Test public void switchesFromAnotherNetworkAndRestoresItAfterShowing() {
        FakeRadio radio = new FakeRadio();
        radio.link = BEFORE;
        TabletTvNetwork connection = prepare(radio);
        assertEquals(WAITING, connection.advance(0));
        assertEquals(WAITING, connection.advance(500));
        radio.link = TV_WIFI;
        assertEquals(READY, connection.advance(2_000));
        connection.restore();
        assertEquals(List.of("join:7", "join:3"), radio.commands);
    }

    @Test public void upgradesExistingPairingUsingUniquelyVisibleSavedNetwork() {
        FakeRadio radio = new FakeRadio();
        TabletTvNetwork connection = new TabletTvNetwork(radio, "", -1, 0);
        assertEquals(WAITING, connection.advance(0));
        assertEquals(WAITING, connection.advance(500));
        radio.visible = TV_WIFI.id();
        assertEquals(WAITING, connection.advance(1_000));
        radio.link = TV_WIFI;
        assertEquals(READY, connection.advance(1_500));
        assertEquals(TV_WIFI, connection.prepared());
        connection.restore();
        assertEquals(List.of("scan", "join:7"), radio.commands);
    }

    @Test public void whenSavedNetworkStaysUnavailableCancelWithoutSwitchingWlan() {
        FakeRadio radio = new FakeRadio();
        radio.link = BEFORE;
        radio.saved = -1;
        radio.visible = 20;
        TabletTvNetwork connection = prepare(radio);
        assertEquals(WAITING, connection.advance(0));
        assertEquals(UNAVAILABLE, connection.advance(TabletTvNetwork.WAIT_MS));
        connection.restore();
        assertTrue(radio.commands.isEmpty());
    }

    @Test public void currentSavedNetworkIsReadyImmediately() {
        FakeRadio radio = new FakeRadio();
        radio.link = TV_WIFI;
        TabletTvNetwork connection = prepare(radio);
        assertEquals(READY, connection.advance(0));
        connection.restore();
        assertTrue(radio.commands.isEmpty());
    }

    @Test public void existingPairingCanStillUseWifiDirectWithoutAnAccessPoint() {
        FakeRadio radio = new FakeRadio();
        TabletTvNetwork connection = new TabletTvNetwork(radio, "", -1, 0);
        assertEquals(WAITING, connection.advance(0));
        assertEquals(READY, connection.advance(TabletTvNetwork.WAIT_MS));
        assertNull(connection.prepared());
        assertEquals(List.of("scan"), radio.commands);
    }

    @Test public void wifiRefusalDoesNotAttemptToUseTheCastSettings() {
        FakeRadio radio = new FakeRadio();
        radio.enabled = false;
        radio.allowEnable = false;
        TabletTvNetwork connection = prepare(radio);
        assertEquals(WIFI_FAILED, connection.advance(0));
        connection.restore();
        assertEquals(List.of("wifi:true"), radio.commands);
    }

    private static TabletTvNetwork prepare(FakeRadio radio) {
        return new TabletTvNetwork(radio, TV_WIFI.name(), TV_WIFI.id(), 0);
    }

    private static final class FakeRadio implements TabletTvNetwork.Radio {
        final List<String> commands = new ArrayList<>();
        TabletTvNetwork.Link link;
        boolean enabled = true, allowEnable = true;
        int saved = 7, visible = -1;
        @Override public boolean enabled() { return enabled; }
        @Override public boolean setEnabled(boolean enabled) {
            commands.add("wifi:" + enabled);
            return allowEnable;
        }
        @Override public TabletTvNetwork.Link association() { return link; }
        @Override public int savedId(String name, int preferredId) { return saved; }
        @Override public int uniqueVisibleSavedId(long now) { return visible; }
        @Override public void scan() { commands.add("scan"); }
        @Override public boolean join(int id) { commands.add("join:" + id); return true; }
    }
}
