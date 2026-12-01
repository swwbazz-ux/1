package ru.copperresources.mobile;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

public class TabletWebRuntimeTest {
    @Test public void assetsAreReadAndEmbeddedOnce() throws Exception {
        List<String> reads = new ArrayList<>();
        String script = TabletWebRuntime.build(name -> {
            reads.add(name);
            return marker(name);
        });
        assertEquals(new HashSet<>(reads).size(), reads.size());
        for (String name : reads) {
            assertTrue(script.contains(marker(name)));
            assertEquals(script.indexOf(marker(name)), script.lastIndexOf(marker(name)));
        }
        assertTrue(script.indexOf(marker("tablet/field-ledger.js")) < script.indexOf(marker("tablet/field-identity.js")));
        assertTrue(script.indexOf(marker("tablet/tablet-entry-fields.js")) < script.indexOf("function boot()"));
        assertTrue(script.indexOf(marker("tablet/vendor/dompurify.min.js"))
            < script.indexOf(marker("tablet/tablet-report-tabs.js")));
        assertTrue(script.contains("window.CopperTabletRuntimeDocument===document"));
    }

    private static String marker(String name) {
        return "/*asset:" + name + "*/";
    }
}
