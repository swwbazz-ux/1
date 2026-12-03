package ru.copperresources.mobile;

import java.util.Iterator;
import org.json.JSONException;
import org.json.JSONObject;

/** An account-approved MAX chat. The title is for display, the IDs are for delivery. */
record TabletMaxDestination(long chat, long peer, String type, String title) {
    static final String GROUP = "CHAT";
    static final String DIALOG = "DIALOG";
    static final long TEST_CHAT = 504342722L;

    TabletMaxDestination {
        title = title.replaceAll("[\\p{Cntrl}\\u202A-\\u202E\\u2066-\\u2069]", " ").trim();
        if (chat == 0 || title.isEmpty() || (GROUP.equals(type) ? peer != 0 : !DIALOG.equals(type) || peer == 0)) {
            throw new IllegalArgumentException("max_destination");
        }
    }

    static TabletMaxDestination current(JSONObject state) throws JSONException {
        if (state.has("destination")) return read(state.getJSONObject("destination"));
        return state.optLong("chat_id") == TEST_CHAT ? testDialog(state.optLong("recipient_id")) : null;
    }

    static TabletMaxDestination forJob(JSONObject job) throws JSONException {
        if (job.has("destination")) return read(job.getJSONObject("destination"));
        // Older versions could queue only the original test dialogue.
        return testDialog(job.optLong("recipient"));
    }

    static TabletMaxDestination testDialog(long peer) {
        return peer == 0 ? null : new TabletMaxDestination(TEST_CHAT, peer, DIALOG, TabletMaxShare.RECIPIENT_NAME);
    }

    private static TabletMaxDestination read(JSONObject saved) throws JSONException {
        return new TabletMaxDestination(saved.getLong("chat"), saved.getLong("peer"),
            saved.getString("type"), saved.getString("title"));
    }

    JSONObject saved() throws JSONException {
        return new JSONObject().put("chat", chat).put("peer", peer).put("type", type).put("title", title);
    }

    String label() { return (GROUP.equals(type) ? "Группа · " : "Диалог · ") + title; }

    boolean sameRoute(TabletMaxDestination other) {
        return other != null && chat == other.chat && peer == other.peer && type.equals(other.type);
    }

    static long chatId(JSONObject chat) {
        if (chat == null) return 0;
        try { return Long.parseLong(chat.optString("id")); }
        catch (NumberFormatException invalid) { return 0; }
    }

    static boolean active(JSONObject chat) {
        return chat != null && "ACTIVE".equals(chat.optString("status"));
    }

    static long dialogPeer(JSONObject room, long owner) {
        if (room == null || !DIALOG.equals(room.optString("type"))) return 0;
        JSONObject members = room.optJSONObject("participants");
        if (members == null || members.length() != 2 || !members.has(Long.toString(owner))) return 0;
        Iterator<String> keys = members.keys();
        while (keys.hasNext()) {
            String member = keys.next();
            if (member.equals(Long.toString(owner))) continue;
            try { return Long.parseLong(member); }
            catch (NumberFormatException invalid) { return 0; }
        }
        return 0;
    }

    static TabletMaxDestination listed(JSONObject room, long owner, String dialogName) {
        if (!active(room)) return null;
        long id = chatId(room);
        String type = room.optString("type");
        long peer = dialogPeer(room, owner);
        String title = GROUP.equals(type) ? room.optString("title") : dialogName;
        if (id == 0 || title == null || title.trim().isEmpty() || (!GROUP.equals(type) && peer == 0)) return null;
        try { return new TabletMaxDestination(id, peer, type, title); }
        catch (IllegalArgumentException malformedName) { return null; }
    }

    boolean matches(JSONObject room, long owner) {
        return active(room) && chatId(room) == chat && type.equals(room.optString("type"))
            && (GROUP.equals(type) || dialogPeer(room, owner) == peer);
    }
}
