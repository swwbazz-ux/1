package ru.copperresources.mobile;

import java.util.List;
import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

public class TabletMaxDestinationTest {
    private static final long SERVICE_OWNER = 123L, TEST_PEER = 234L;
    private static final long GROUP_ID = -8_000_000_000_000_000_123L;

    private JSONObject room(long id, String type) throws Exception {
        return new JSONObject().put("id", id).put("type", type).put("status", "ACTIVE").put("title", "Планёрка");
    }

    private TabletMaxDestination group(long id) {
        return new TabletMaxDestination(id, 0L, TabletMaxDestination.GROUP, "Планёрка");
    }

    @Test public void recoversTheExistingTestRecipientAndKeepsOldJobsBoundAfterSavingAGroup() throws Exception {
        JSONObject oldJob = new JSONObject().put("recipient", TEST_PEER);
        JSONObject state = new JSONObject().put("chat_id", TabletMaxDestination.TEST_CHAT)
            .put("recipient_id", TEST_PEER).put("jobs", new JSONArray().put(oldJob));
        TabletMaxDestination original = TabletMaxDestination.current(state);
        assertNotNull(original);
        assertEquals(TabletMaxDestination.TEST_CHAT, original.chat());
        assertTrue(original.sameRoute(TabletMaxDestination.forJob(oldJob)));

        TabletMaxDestination target = group(GROUP_ID);
        state.put("destination", target.saved());
        JSONObject reopened = new JSONObject(state.toString());
        assertEquals(target, TabletMaxDestination.current(reopened));
        assertEquals(original, TabletMaxDestination.forJob(reopened.getJSONArray("jobs").getJSONObject(0)));
    }

    @Test public void eachNewJobKeepsItsOwnChatAfterAnotherChange() throws Exception {
        TabletMaxDestination first = group(GROUP_ID);
        TabletMaxDestination second = group(GROUP_ID + 1);
        JSONObject job = new JSONObject().put("destination", first.saved());
        JSONObject state = new JSONObject().put("destination", second.saved()).put("jobs", new JSONArray().put(job));
        assertTrue(second.sameRoute(TabletMaxDestination.current(state)));
        assertTrue(first.sameRoute(TabletMaxDestination.forJob(job)));
    }

    @Test public void deduplicationRequiresTheSameAccountAndRecipientAsWellAsText() throws Exception {
        TabletMaxDestination target = group(GROUP_ID);
        JSONObject job = new JSONObject().put("owner", SERVICE_OWNER).put("hash", "snapshot")
            .put("state", "QUEUED").put("destination", target.saved());
        JSONArray jobs = new JSONArray().put(job);
        assertSame(job, TabletMaxBackground.findDuplicate(jobs, SERVICE_OWNER, target, "snapshot", 10));
        assertNull(TabletMaxBackground.findDuplicate(jobs, SERVICE_OWNER, group(GROUP_ID + 1), "snapshot", 10));
        assertNull(TabletMaxBackground.findDuplicate(jobs, SERVICE_OWNER + 1, target, "snapshot", 10));
        assertNull(TabletMaxBackground.findDuplicate(jobs, SERVICE_OWNER, target, "different snapshot", 10));

        JSONObject oldJob = new JSONObject().put("owner", SERVICE_OWNER).put("hash", "snapshot")
            .put("state", "UNCERTAIN").put("recipient", TEST_PEER);
        jobs.put(oldJob);
        assertSame(oldJob, TabletMaxBackground.findDuplicate(jobs, SERVICE_OWNER,
            TabletMaxDestination.testDialog(TEST_PEER), "snapshot", 10));
    }

    @Test public void checksGroupTypeAndExactChatIdentityEvenAfterRename() throws Exception {
        JSONObject available = room(GROUP_ID, "CHAT");
        TabletMaxDestination selected = TabletMaxDestination.listed(available, SERVICE_OWNER, null);
        assertEquals(group(GROUP_ID), selected);
        assertTrue(selected.matches(available.put("title", "Планёрка (смены)"), SERVICE_OWNER));
        assertFalse(selected.matches(available.put("id", GROUP_ID + 1), SERVICE_OWNER));
        assertFalse(selected.matches(available.put("id", GROUP_ID).put("type", "CHANNEL"), SERVICE_OWNER));
        assertNull(TabletMaxDestination.listed(available, SERVICE_OWNER, null));
        available.put("type", "CHAT").put("status", "LEFT");
        assertFalse(selected.matches(available, SERVICE_OWNER));
        assertNull(TabletMaxDestination.listed(available, SERVICE_OWNER, null));
    }

    @Test public void rejectsOtherParticipantsAndNonDialogs() throws Exception {
        JSONObject members = new JSONObject().put(Long.toString(SERVICE_OWNER), 1).put(Long.toString(TEST_PEER), 1);
        JSONObject dialog = room(10, "DIALOG").put("participants", members);
        TabletMaxDestination target = TabletMaxDestination.listed(dialog, SERVICE_OWNER, "Проверочный диалог");
        assertNotNull(target);
        assertEquals(TEST_PEER, target.peer());
        assertTrue(target.matches(dialog, SERVICE_OWNER));
        assertNull(TabletMaxDestination.listed(dialog, SERVICE_OWNER + 1, "Проверочный диалог"));
        members.remove(Long.toString(TEST_PEER));
        members.put("567", 1);
        assertFalse(target.matches(dialog, SERVICE_OWNER));
        members.put("678", 1);
        assertNull(TabletMaxDestination.listed(dialog, SERVICE_OWNER, "Проверочный диалог"));
    }

    @Test public void equalGroupTitlesAreDistinguishableInThePicker() {
        String[] labels = TabletMaxDestinationDialog.labels(List.of(group(GROUP_ID), group(GROUP_ID + 1),
            new TabletMaxDestination(10, TEST_PEER, "DIALOG", "Планёрка")));
        assertNotEquals(labels[0], labels[1]);
        assertTrue(labels[0].contains(Long.toString(GROUP_ID)));
        assertEquals("Диалог · Планёрка", labels[2]);
    }
}
