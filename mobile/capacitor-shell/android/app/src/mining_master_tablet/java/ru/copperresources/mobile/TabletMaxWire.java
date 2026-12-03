package ru.copperresources.mobile;

import java.net.URI;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import javax.net.ssl.SSLParameters;
import org.java_websocket.client.WebSocketClient;
import org.java_websocket.handshake.ServerHandshake;
import org.json.JSONArray;
import org.json.JSONObject;

/** Minimal user-account transport. Schemas: MIT MaxApiTeam/PyMax v2.1.0; see assets/max-transport-NOTICE.txt.
 * No hidden windows, UI clicks, server relay, or access to the installed MAX application's credentials.
 */
final class TabletMaxWire implements AutoCloseable {
    private static final int CONTACT_INFO = 32;
    private static final int CHAT_INFO = 48;
    private static final int CHATS_LIST = 53;
    static final class Rejected extends Exception {
        final String code;
        Rejected(String value) { super("max_operation_rejected"); code = value.matches("[A-Za-z][A-Za-z0-9_.-]{0,79}") ? value : "rejected"; }
    }
    private final AtomicInteger sequence = new AtomicInteger();
    private static final class Pending {
        final int opcode; final CompletableFuture<JSONObject> result = new CompletableFuture<>();
        Pending(int opcode) { this.opcode = opcode; }
    }
    private final Map<Integer, Pending> pending = new ConcurrentHashMap<>();
    private final WebSocketClient socket;

    TabletMaxWire(String deviceId) throws Exception {
        socket = new WebSocketClient(URI.create("wss://api.oneme.ru/websocket"), Collections.singletonMap("Origin", "https://web.max.ru")) {
            @Override public void onOpen(ServerHandshake response) {}
            @Override public void onSetSSLParameters(SSLParameters parameters) {
                parameters.setEndpointIdentificationAlgorithm("HTTPS"); super.onSetSSLParameters(parameters);
            }
            @Override public void onMessage(String raw) {
                failPending(new IllegalStateException("max_frame"));
                close();
            }
            @Override public void onMessage(ByteBuffer raw) {
                try {
                    TabletMaxFrame frame = TabletMaxFrame.read(raw);
                    if (frame.command != 1 && frame.command != 3) return;
                    Pending request = pending.get(frame.sequence);
                    if (request == null || request.opcode != frame.opcode || !pending.remove(frame.sequence, request)) return;
                    if (frame.command == 3) request.result.completeExceptionally(new Rejected(frame.payload.optString("error", "rejected")));
                    else request.result.complete(frame.payload);
                } catch (Exception invalid) {
                    android.util.Log.w("MiningMasterTablet", "max_background frame_decode_failed type="
                        + invalid.getClass().getSimpleName() + " bytes=" + raw.remaining()
                        + " opcode=" + (raw.remaining() >= 6 ? raw.getShort(raw.position() + 4) & 65535 : -1));
                    failPending(new IllegalStateException("max_frame"));
                    close();
                }
            }
            @Override public void onClose(int code, String reason, boolean remote) {
                if (!pending.isEmpty()) android.util.Log.w("MiningMasterTablet", "max_background socket_closed ws_code=" + code);
                failPending(new IllegalStateException("max_disconnected"));
            }
            @Override public void onError(Exception failure) {
                if (!pending.isEmpty()) android.util.Log.w("MiningMasterTablet", "max_background socket_error type=" + failure.getClass().getSimpleName());
                failPending(new IllegalStateException("max_connection"));
            }
        };
        socket.setConnectionLostTimeout(30);
        if (!socket.connectBlocking(20, TimeUnit.SECONDS)) { socket.close(); throw new IllegalStateException("max_connect_timeout"); }
        JSONObject user = new JSONObject().put("deviceType", "WEB").put("locale", "ru").put("deviceLocale", "ru")
            .put("osVersion", "Android 11").put("deviceName", "Chrome")
            .put("headerUserAgent", "Mozilla/5.0 (Linux; Android 11; Tab11) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")
            .put("appVersion", "26.5.5").put("isPwa", false).put("screen", "1200x2000 1.0x").put("timezone", "Europe/Samara");
        try { rpc(6, new JSONObject().put("deviceId", deviceId).put("userAgent", user)
            .put("clientSessionId", java.math.BigInteger.valueOf(System.currentTimeMillis()))); }
        catch (Exception failure) { socket.close(); throw failure; }
    }
    private void failPending(Exception failure) {
        for (Pending request : pending.values()) request.result.completeExceptionally(failure);
        pending.clear();
    }
    JSONObject rpc(int opcode, JSONObject payload) throws Exception {
        int seq = sequence.getAndUpdate(value -> (value + 1) & 65535); Pending request = new Pending(opcode); pending.put(seq, request);
        try {
            socket.send(TabletMaxFrame.request(seq, opcode, payload));
            return request.result.get(25, TimeUnit.SECONDS);
        } catch (java.util.concurrent.ExecutionException wrapped) {
            if (wrapped.getCause() instanceof Rejected) throw (Rejected) wrapped.getCause();
            throw new IllegalStateException("max_request_failed_" + opcode, wrapped.getCause());
        } finally { pending.remove(seq); }
    }
    JSONObject requestQr() throws Exception { return rpc(288, new JSONObject()); }
    boolean qrConfirmed(String track) throws Exception {
        JSONObject response = rpc(289, new JSONObject().put("trackId", track));
        JSONObject status = response.optJSONObject("status"); return status != null && status.optBoolean("loginAvailable");
    }
    String confirmQr(String track) throws Exception {
        JSONObject response = rpc(291, new JSONObject().put("trackId", track));
        JSONObject attrs = response.optJSONObject("tokenAttrs"), login = attrs == null ? null : attrs.optJSONObject("LOGIN");
        if (login == null || login.optString("token").isEmpty()) throw new IllegalStateException("max_additional_verification");
        return login.getString("token");
    }
    JSONObject login(String token) throws Exception {
        return rpc(19, new JSONObject().put("token", token).put("interactive", false).put("chatsCount", 40)
            .put("chatsSync", -1).put("contactsSync", -1).put("presenceSync", -1).put("draftsSync", -1));
    }
    static String name(JSONObject contact) {
        JSONArray names = contact.optJSONArray("names");
        if (names == null || names.length() == 0) return "";
        JSONObject item = names.optJSONObject(0);
        if (item == null) return "";
        String full = item.optString("name");
        return full.isEmpty() ? (item.optString("firstName") + " " + item.optString("lastName")).trim() : full;
    }
    private TabletMaxDestination verifyTestDialog(JSONObject login, long self) throws Exception {
        JSONArray chats = login.optJSONArray("chats");
        if (findChat(chats, TabletMaxDestination.TEST_CHAT) == null) {
            chats = rpc(CHAT_INFO, new JSONObject().put("chatIds", new JSONArray().put(TabletMaxDestination.TEST_CHAT)))
                .optJSONArray("chats");
        }
        long peer = 0; int matches = 0;
        if (chats != null) for (int i = 0; i < chats.length(); i++) {
            JSONObject chat = chats.getJSONObject(i), participants = chat.optJSONObject("participants");
            if (TabletMaxDestination.chatId(chat) == TabletMaxDestination.TEST_CHAT && TabletMaxDestination.DIALOG.equals(chat.optString("type")) && participants != null) {
                java.util.Iterator<String> keys = participants.keys(); int others = 0;
                while (keys.hasNext()) { long id = Long.parseLong(keys.next()); if (id != self) { peer = id; others++; } }
                if (others != 1 || participants.length() > 2) return null;
                matches++;
            }
        }
        if (matches != 1 || peer == 0 || peer == self) return null;
        JSONArray contacts = rpc(CONTACT_INFO, new JSONObject().put("contactIds", new JSONArray().put(peer))).optJSONArray("contacts");
        if (contacts == null) return null;
        JSONObject approved = null;
        for (int i = 0; i < contacts.length(); i++) if (contacts.getJSONObject(i).optLong("id") == peer) approved = contacts.getJSONObject(i);
        boolean named = false;
        if (approved != null) {
            JSONArray names = approved.optJSONArray("names");
            if (names != null) for (int i = 0; i < names.length(); i++) {
                JSONObject item = names.getJSONObject(i);
                String value = (item.optString("name") + " " + item.optString("firstName") + " " + item.optString("lastName"))
                    .toLowerCase(java.util.Locale.ROOT);
                java.util.List<String> words = java.util.Arrays.asList(value.split("[^а-яё]+"));
                if (words.contains("василий") && words.contains("сергеев")) named = true;
            }
        }
        String link = approved == null ? "" : approved.optString("link");
        String expected = TabletMaxShare.RECIPIENT_URL.substring(TabletMaxShare.RECIPIENT_URL.lastIndexOf('/') + 1);
        if (approved == null || (!TabletMaxShare.RECIPIENT_URL.equals(link) && !expected.equals(link) && !named)) return null;
        return TabletMaxDestination.testDialog(peer);
    }

    boolean verifyDestination(JSONObject login, long self, TabletMaxDestination destination) throws Exception {
        if (destination.chat() == TabletMaxDestination.TEST_CHAT) {
            return destination.sameRoute(verifyTestDialog(login, self));
        }
        JSONObject room = findChat(login.optJSONArray("chats"), destination.chat());
        if (room == null) {
            JSONArray result = rpc(CHAT_INFO, new JSONObject().put("chatIds", new JSONArray().put(destination.chat())))
                .optJSONArray("chats");
            room = findChat(result, destination.chat());
        }
        return destination.matches(room, self);
    }

    private static JSONObject findChat(JSONArray chats, long id) {
        if (chats == null) return null;
        JSONObject found = null;
        for (int i = 0; i < chats.length(); i++) {
            JSONObject room = chats.optJSONObject(i);
            if (TabletMaxDestination.chatId(room) != id) continue;
            if (found != null) return null;
            found = room;
        }
        return found;
    }

    List<TabletMaxDestination> destinations(JSONObject login, long self) throws Exception {
        Map<Long, JSONObject> chats = new LinkedHashMap<>();
        JSONArray recent = login.optJSONArray("chats");
        addChats(chats, recent);
        if (recent == null || recent.length() >= 40) {
            long marker = System.currentTimeMillis();
            Set<Long> pageChats = new LinkedHashSet<>();
            for (int page = 0; page < 5; page++) {
                JSONObject response;
                try {
                    response = rpc(CHATS_LIST, new JSONObject().put("marker", marker));
                } catch (Rejected unsupportedPage) {
                    if (chats.isEmpty()) throw unsupportedPage;
                    break;
                }
                JSONArray rooms = response.optJSONArray("chats");
                if (rooms == null || rooms.length() == 0) break;
                int previous = pageChats.size();
                long oldest = marker;
                for (int i = 0; i < rooms.length(); i++) {
                    JSONObject room = rooms.optJSONObject(i);
                    long id = TabletMaxDestination.chatId(room);
                    if (id == 0) continue;
                    pageChats.add(id);
                    long last = room.optLong("lastEventTime");
                    if (last > 0) oldest = Math.min(oldest, last);
                }
                addChats(chats, rooms);
                long next = response.optLong("marker", oldest);
                if (pageChats.size() == previous || next <= 0 || next >= marker) break;
                marker = next;
            }
        }

        Set<Long> peers = new LinkedHashSet<>();
        for (JSONObject room : chats.values()) {
            long peer = TabletMaxDestination.dialogPeer(room, self);
            if (TabletMaxDestination.active(room) && peer != 0) peers.add(peer);
        }
        Map<Long, String> names = contactNames(peers);
        List<TabletMaxDestination> options = new ArrayList<>();
        for (JSONObject room : chats.values()) {
            TabletMaxDestination destination = TabletMaxDestination.listed(room, self,
                names.get(TabletMaxDestination.dialogPeer(room, self)));
            if (destination != null) options.add(destination);
        }
        options.sort(Comparator.comparing((TabletMaxDestination target) -> !TabletMaxDestination.GROUP.equals(target.type()))
            .thenComparing(TabletMaxDestination::title, String.CASE_INSENSITIVE_ORDER)
            .thenComparingLong(TabletMaxDestination::chat));
        return options;
    }

    private static void addChats(Map<Long, JSONObject> chats, JSONArray rooms) {
        if (rooms == null) return;
        for (int i = 0; i < rooms.length(); i++) {
            JSONObject room = rooms.optJSONObject(i);
            long id = TabletMaxDestination.chatId(room);
            if (id != 0) chats.putIfAbsent(id, room);
        }
    }

    private Map<Long, String> contactNames(Set<Long> peers) throws Exception {
        Map<Long, String> names = new LinkedHashMap<>();
        List<Long> ids = new ArrayList<>(peers);
        for (int offset = 0; offset < ids.size(); offset += 40) {
            List<Long> batch = ids.subList(offset, Math.min(offset + 40, ids.size()));
            JSONArray contacts;
            try {
                contacts = rpc(CONTACT_INFO, new JSONObject().put("contactIds", new JSONArray(batch))).optJSONArray("contacts");
            } catch (Rejected unavailableContacts) {
                continue;
            }
            if (contacts == null) continue;
            for (int i = 0; i < contacts.length(); i++) {
                JSONObject contact = contacts.optJSONObject(i);
                if (contact != null && peers.contains(contact.optLong("id"))) names.put(contact.optLong("id"), name(contact));
            }
        }
        return names;
    }
    JSONObject send(long chat, long cid, String text) throws Exception {
        return message(rpc(64, new JSONObject().put("chatId", chat).put("notify", true).put("message", new JSONObject()
            .put("text", text).put("cid", cid).put("elements", new JSONArray()).put("attaches", new JSONArray()))));
    }
    static JSONObject message(JSONObject payload) throws Exception {
        JSONObject nested = payload.optJSONObject("message");
        if (nested == null) return payload;
        JSONObject result = new JSONObject(nested.toString());
        if (payload.has("chatId")) result.put("chatId", payload.get("chatId"));
        return result;
    }
    JSONArray history(long chat) throws Exception {
        JSONObject response = rpc(49, new JSONObject().put("chatId", chat).put("forward", 0).put("backward", 100)
            .put("backwardTime", 0).put("forwardTime", 0).put("getChat", false).put("from", System.currentTimeMillis())
            .put("itemType", "REGULAR").put("getMessages", true).put("interactive", false));
        return response.optJSONArray("messages");
    }
    @Override public void close() { socket.close(); failPending(new IllegalStateException("max_closed")); }
}
