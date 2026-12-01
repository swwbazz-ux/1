package ru.copperresources.mobile;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class TabletRendererRecoveryTest {
    @Test
    public void restartsAfterOneLossButStopsAnImmediateRecoveryLoop() {
        assertTrue(MiningMasterTabletActivity.canRestartRenderer(300, -1));
        assertFalse(MiningMasterTabletActivity.canRestartRenderer(30_299, 300));
        assertTrue(MiningMasterTabletActivity.canRestartRenderer(30_300, 300));
    }
}
