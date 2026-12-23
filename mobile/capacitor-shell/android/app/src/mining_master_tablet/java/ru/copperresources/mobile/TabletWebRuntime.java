package ru.copperresources.mobile;

import java.io.IOException;
import org.json.JSONArray;
import org.json.JSONObject;

/** Assembles the packaged WebView assets in their initialization order. */
final class TabletWebRuntime {
    @FunctionalInterface
    interface AssetReader {
        String read(String name) throws IOException;
    }

    private TabletWebRuntime() {}

    static String build(AssetReader assets) throws IOException {
        StringBuilder script = new StringBuilder("(function(){\n");
        script.append("if(window.top!==window||location.origin!==")
            .append(JSONObject.quote(TabletUrlPolicy.ORIGIN))
            .append("||window.CopperTabletRuntimeDocument===document)return;\n")
            .append("var workplace=").append(new JSONArray(TabletUrlPolicy.TABLET_PATHS))
            .append(".includes(location.pathname);\n")
            .append("if(!workplace&&!").append(new JSONArray(TabletUrlPolicy.ENTRY_PATHS))
            .append(".includes(location.pathname))return;\n");
        appendScripts(script, assets,
            "tablet/tablet-dispatcher-sounds.js",
            "tablet/field-ledger.js", "tablet/field-transport.js", "tablet/field-archive.js",
            "tablet/field-reports.js", "tablet/field-identity.js", "tablet/field-portrait.js",
            "tablet/field-live-actions.js", "tablet/tablet-planning-cache.js",
            // Handle focus before the server-rendered phone input requests autofocus.
            "tablet/tablet-entry-fields.js");
        script.append("""
            function addStyle(id,css){
                if(document.getElementById(id))return;
                var style=document.createElement('style');
                style.id=id;
                style.textContent=css;
                document.head.appendChild(style);
            }
            function boot(){
                if(window.CopperTabletRuntimeDocument===document || !document.head ||
                    document.documentElement.hasAttribute('data-cr-cache-refresh'))return;
            """);
        appendStyle(script, assets, "cr-tablet-dialog-scale-css", "tablet/tablet-dialog-scale.css");
        appendStyle(script, assets, "cr-tablet-entry-fields-css", "tablet/tablet-entry-fields.css");
        script.append("if(workplace){\n");
        appendStyle(script, assets, "cr-mining-master-tablet-css", "tablet/mining-master-tablet.css");
        appendStyle(script, assets, "cr-tablet-planning-copy-css", "tablet/tablet-planning-copy.css");
        script.append("""
            var savedBoard=document.documentElement.hasAttribute('data-cr-saved-board');
            if(!savedBoard && typeof window.initSharedShiftLogin!=='function'){
            """);
        appendScripts(script, assets, "shared-shift-login.js");
        script.append("}\n");
        // Live and saved boards share the presentation layer.
        appendScripts(script, assets,
            "tablet/mining-master-tablet.js", "tablet/tablet-planning-draft.js",
            "tablet/tablet-placement-text.js", "tablet/tablet-planning-copy.js",
            "tablet/tablet-planning-entry.js", "tablet/tablet-tv.js", "tablet/tablet-device-status.js");
        script.append("if(!savedBoard){\n");
        appendScripts(script, assets, "tablet/vendor/dompurify.min.js", "tablet/tablet-report-tabs.js");
        return script.append("""
                }
            } else if(document.querySelector('#tablet-phone,[data-tablet-welcome],form[action*=login]') ||
                document.body?.dataset.appRoleCode==='mining_master'){
                window.CopperTabletPlanningCache.clearOnLogin().catch(function(){});
            }
                window.CopperTabletRuntimeDocument=document;
            }
            if(document.readyState==='loading'){
                document.addEventListener('DOMContentLoaded',boot,{once:true});
            }else{
                boot();
            }
            })();
            """).toString();
    }

    private static void appendScripts(StringBuilder script, AssetReader assets, String... names) throws IOException {
        for (String name : names) script.append(assets.read(name)).append('\n');
    }

    private static void appendStyle(StringBuilder script, AssetReader assets, String id, String path) throws IOException {
        script.append("addStyle(").append(JSONObject.quote(id)).append(',')
            .append(JSONObject.quote(assets.read(path))).append(");\n");
    }
}
