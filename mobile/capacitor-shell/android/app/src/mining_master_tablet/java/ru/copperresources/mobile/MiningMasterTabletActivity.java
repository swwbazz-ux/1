package ru.copperresources.mobile;

import android.app.AlertDialog;
import android.content.pm.ActivityInfo;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.provider.Settings;
import android.telephony.SignalStrength;
import android.telephony.SubscriptionManager;
import android.telephony.TelephonyManager;
import android.view.KeyEvent;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebView;
import android.widget.Toast;

import androidx.activity.OnBackPressedCallback;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.core.view.WindowInsetsControllerCompat;
import androidx.webkit.WebViewCompat;
import androidx.webkit.WebViewFeature;

import com.getcapacitor.BridgeWebViewClient;
import com.getcapacitor.WebViewListener;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.Collections;
import org.json.JSONArray;
import org.json.JSONObject;

/** This class and all device-management code exist only in the tablet flavor. */
public final class MiningMasterTabletActivity extends MainActivity {
    private static final long CARD_GRIP_DURATION_MS = 200;
    private static final long RENDERER_RETRY_WINDOW_MS = 30_000L;
    private static long lastRendererRestartAt = -1;
    private TabletKioskController kiosk;
    private TabletEdgeGuard edgeGuard;
    private TabletReportDownloads reportDownloads;
    private TabletWebPrint webPrint;
    private TabletAutoUpdate autoUpdate;
    private final Handler adminHandler = new Handler(Looper.getMainLooper());
    private final Runnable adminShortcut = () -> {
        if (kiosk != null && !isFinishing()) kiosk.showAdminEntry();
    };
    private String tabletScript = "";
    private String preparedPageUrl;
    private boolean displayingPreparedPage;
    private boolean loadingOfflineCopy;
    private boolean rendererLost;
    private boolean openingAfterCacheRefresh;
    private boolean systemInsetsKnown;
    private int systemInsetTopPx;
    private int systemInsetBottomPx;
    private long lastCardGripAt;

    @Override
    protected boolean keepWebContentVisibleOnNavigation() {
        return displayingPreparedPage;
    }

    private void vibrateCardGrip() {
        long now = SystemClock.elapsedRealtime();
        if (now - lastCardGripAt < 150) return;
        Vibrator vibrator = getSystemService(Vibrator.class);
        if (vibrator == null || !vibrator.hasVibrator()) return;
        lastCardGripAt = now;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            vibrator.vibrate(VibrationEffect.createOneShot(CARD_GRIP_DURATION_MS, VibrationEffect.DEFAULT_AMPLITUDE));
        } else {
            vibrator.vibrate(CARD_GRIP_DURATION_MS);
        }
    }

    private JSONObject readDeviceStatus() throws org.json.JSONException {
        BatteryManager battery = getSystemService(BatteryManager.class);
        int charge = battery == null ? -1 : battery.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY);
        return new JSONObject()
            .put("battery", charge >= 0 && charge <= 100 ? charge : -1)
            .put("charging", battery != null && battery.isCharging())
            .put("cellular", readCellularLevel());
    }

    private int readCellularLevel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.P) return -1;
        if (Settings.Global.getInt(getContentResolver(), Settings.Global.AIRPLANE_MODE_ON, 0) != 0) return 0;
        TelephonyManager modem = getSystemService(TelephonyManager.class);
        if (modem == null) return -1;
        try {
            int subscription = SubscriptionManager.getDefaultDataSubscriptionId();
            if (SubscriptionManager.isValidSubscriptionId(subscription)) {
                modem = modem.createForSubscriptionId(subscription);
            }
            int sim = modem.getSimState();
            if (sim == TelephonyManager.SIM_STATE_ABSENT) return 0;
            if (sim != TelephonyManager.SIM_STATE_READY) return -1;
            SignalStrength signal = modem.getSignalStrength();
            return signal == null ? -1 : signal.getLevel();
        } catch (SecurityException | UnsupportedOperationException ignored) {
            return -1;
        }
    }

    @Override
    protected boolean usesBackgroundConnectionService() { return false; }

    @Override
    protected void onCreate(Bundle state) {
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE);
        try {
            tabletScript = TabletWebRuntime.build(this::asset);
        } catch (java.io.IOException error) {
            android.util.Log.e("MiningMasterTablet", "Tablet layout assets are unavailable", error);
        }
        bridgeBuilder.addWebViewListener(new WebViewListener() {
            @Override public void onPageLoaded(WebView view) { injectTablet(view); }
            @Override public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                return recoverRenderer(view, detail.didCrash());
            }
        });
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        kiosk = new TabletKioskController(this);
        edgeGuard = new TabletEdgeGuard(this,
            () -> kiosk != null && kiosk.allowsEdgeGuard(), this::edgeGuardChanged);
        reportDownloads = new TabletReportDownloads(this);
        installSystemInsetsListener();
        if (getBridge() != null && getBridge().getWebView() != null) {
            WebView view = getBridge().getWebView();
            android.content.SharedPreferences runtime = getSharedPreferences("field_runtime", MODE_PRIVATE);
            if (!runtime.getBoolean("portrait_http_cache_purged", false)) {
                // 0.1.44 allowed protected <img> responses into WebView's HTTP cache.
                // Cookies, IndexedDB, and the offline shift journal are separate from this cache.
                view.clearCache(true);
                runtime.edit().putBoolean("portrait_http_cache_purged", true).apply();
            }
            reportDownloads.install(view);
            // Explicit release boundary: no DevTools on the delivered signed APK.
            WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG);
            view.getSettings().setAllowFileAccess(false);
            view.getSettings().setAllowContentAccess(false);
            view.getSettings().setSupportMultipleWindows(false);
            view.setDownloadListener((url, userAgent, disposition, mimeType, length) ->
                reportDownloads.download(url, userAgent, disposition, mimeType));
            webPrint = new TabletWebPrint(this, kiosk, view);
            autoUpdate = new TabletAutoUpdate(this, view);
            getBridge().setWebViewClient(createTabletWebViewClient());
            if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
                WebViewCompat.addDocumentStartJavaScript(view, webPrint.script(),
                    Collections.singleton(TabletUrlPolicy.ORIGIN));
                if (!tabletScript.isEmpty()) WebViewCompat.addDocumentStartJavaScript(view, systemInsetsScript() + tabletScript,
                    Collections.singleton(TabletUrlPolicy.ORIGIN));
            }
            installFieldBridge(view, runtime);
            // The initial load may have begun before the document-start hook was installed.
            injectTablet(view);
            if (view.getProgress() == 100) webPrint.pageFinished(view.getUrl());
            // Capacitor can start the first HTTP request before this WebViewClient
            // is attached. With no network, explicitly load the saved document.
            android.net.ConnectivityManager networks = getSystemService(android.net.ConnectivityManager.class);
            if (runtime.getInt("web_cache_build", 0) != BuildConfig.VERSION_CODE) {
                refreshWebCache(view, runtime);
            } else if (runtime.getBoolean("prepared",false) || (networks != null && networks.getActiveNetwork() == null)) {
                loadSavedBoard(view,TabletUrlPolicy.CONTROL_PATH,true);
            }
        }
        getOnBackPressedDispatcher().addCallback(this, new OnBackPressedCallback(true) {
            @Override public void handleOnBackPressed() {
                if (!rendererLost && getBridge() != null) {
                    WebView webView = getBridge().getWebView();
                    String url = webView.getUrl();
                    if (url != null && TabletUrlPolicy.entryPage(url)
                            && (TabletUrlPolicy.CONTROL_PATH + "login/").equals(android.net.Uri.parse(url).getPath())) return;
                    android.webkit.WebBackForwardList history = webView.copyBackForwardList();
                    int previous = history.getCurrentIndex() - 1;
                    if (!TabletUrlPolicy.controlPage(webView.getUrl()) && previous >= 0
                        && TabletUrlPolicy.workplaceNavigation(history.getItemAtIndex(previous).getUrl())) {
                        webView.goBack();
                        return;
                    }
                    webView.evaluateJavascript(
                        "(function(){var plan=window.CopperTabletPlanning;if(plan&&plan.isOpen()){plan.close();return;}var open=document.querySelector('[aria-modal=true]:not([hidden])');"
                        + "if(open){document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));}})();", null);
                }
                // Never finish the HOME activity or leave the workplace via Android Back.
            }
        });
        adminHandler.postDelayed(() -> { if (!isFinishing()) kiosk.offerInitialSetup(); }, 800L);
        immersive();
    }

    static boolean canRestartRenderer(long now, long lastAttempt) {
        return lastAttempt < 0 || now - lastAttempt >= RENDERER_RETRY_WINDOW_MS;
    }

    private boolean recoverRenderer(WebView view, boolean crashed) {
        if (rendererLost) return true;
        rendererLost = true;
        if (autoUpdate != null) {
            autoUpdate.rendererLost();
            autoUpdate = null;
        }
        if (webPrint != null) {
            webPrint.destroy();
            webPrint = null;
        }
        if (reportDownloads != null) {
            reportDownloads.destroy();
            reportDownloads = null;
        }
        if (view.getParent() instanceof ViewGroup parent) parent.removeView(view);
        view.destroy();
        if (isFinishing() || isDestroyed()) return true;

        // A fresh Activity uses the regular saved-board and kiosk startup, with
        // the same WebView data directory and journal.
        long now = SystemClock.elapsedRealtime();
        boolean restart = canRestartRenderer(now, lastRendererRestartAt);
        android.util.Log.w("MiningMasterTablet",
            "web_renderer event=gone crashed=" + crashed + " automatic=" + restart);
        if (restart) {
            lastRendererRestartAt = now;
            adminHandler.post(() -> {
                if (!isFinishing() && !isDestroyed()) recreate();
            });
        } else {
            new AlertDialog.Builder(this).setTitle("Рабочий экран")
                .setMessage("Не удалось восстановить экран. Нажмите «Повторить», чтобы открыть пульт.")
                .setCancelable(false)
                .setPositiveButton("Повторить", (dialog, button) -> {
                    lastRendererRestartAt = SystemClock.elapsedRealtime();
                    recreate();
                }).show();
        }
        return true;
    }

    private BridgeWebViewClient createTabletWebViewClient() {
        return new BridgeWebViewClient(getBridge()) {
            @Override public WebResourceResponse shouldInterceptRequest(WebView webView, WebResourceRequest request) {
                if (!request.isForMainFrame() && "GET".equals(request.getMethod())) {
                    if (TabletUrlPolicy.trusted(request.getUrl().toString())
                            && request.getUrl().getPath() != null
                            && request.getUrl().getPath().startsWith("/media/employee_photos/")
                            && !request.getRequestHeaders().entrySet().stream().anyMatch(header ->
                                "X-Copper-Field-Portrait".equalsIgnoreCase(header.getKey()) && "1".equals(header.getValue()))) {
                        // The personal loader performs the authenticated, no-store fetch. A
                        // server-rendered <img> must never create a second disk-cached copy.
                        return new WebResourceResponse("image/png", null, 404, "Not Found",
                            Collections.singletonMap("Cache-Control", "no-store"), null);
                    }
                    String file = TabletUrlPolicy.packagedIcon(request.getUrl().toString());
                    if (file != null) {
                        try {
                            return new WebResourceResponse("image/png", null, getAssets().open(file));
                        } catch (java.io.IOException missing) {
                            return new WebResourceResponse("image/png", null, 404, "Not Found", Collections.emptyMap(), null);
                        }
                    }
                }
                return super.shouldInterceptRequest(webView, request);
            }
            @Override public void onPageStarted(WebView webView, String url, android.graphics.Bitmap favicon) {
                if (autoUpdate != null) autoUpdate.pageStarted();
                if (url == null || !url.contains("#cr-saved-board")) loadingOfflineCopy = false;
                android.util.Log.i("MiningMasterTablet", "main_frame event=started route="
                    + TabletUrlPolicy.diagnosticRoute(url));
                webPrint.pageStarted();
                displayingPreparedPage = url != null && url.equals(preparedPageUrl);
                preparedPageUrl = null;
                try {
                    super.onPageStarted(webView, url, favicon);
                } finally {
                    displayingPreparedPage = false;
                }
            }
            @Override public void onPageFinished(WebView webView, String url) {
                if (openingAfterCacheRefresh && TabletUrlPolicy.entryPage(url)) {
                    // A fresh navigation can lose the browser session even while
                    // the verified device ticket and open shift are still valid.
                    openingAfterCacheRefresh = false;
                    webView.clearHistory();
                    android.util.Log.i("MiningMasterTablet", "web_cache event=restore_saved_session");
                    loadSavedBoard(webView, TabletUrlPolicy.CONTROL_PATH, true);
                    return;
                }
                if (openingAfterCacheRefresh && TabletUrlPolicy.controlPage(url)) {
                    // Completion of the synthetic cleanup document does not
                    // count as a successful load of the actual workplace.
                    webView.evaluateJavascript("!!document.querySelector('.dispatcher-board')", result -> {
                        if (openingAfterCacheRefresh && "true".equals(result)
                                && TabletUrlPolicy.controlPage(webView.getUrl())) {
                            openingAfterCacheRefresh = false;
                            webView.clearHistory();
                        }
                    });
                }
                android.util.Log.i("MiningMasterTablet", "main_frame event=finished route="
                    + TabletUrlPolicy.diagnosticRoute(url));
                super.onPageFinished(webView, url);
                webPrint.pageFinished(url);
                TabletTvController.get(MiningMasterTabletActivity.this).pageReady();
            }
            @Override public void onReceivedError(WebView webView, WebResourceRequest request,
                    android.webkit.WebResourceError error) {
                int code = error.getErrorCode();
                if ((code == ERROR_HOST_LOOKUP || code == ERROR_CONNECT || code == ERROR_TIMEOUT)
                        && showSavedBoard(webView, request)) return;
                if (request.isForMainFrame()) {
                    android.util.Log.w("MiningMasterTablet", "main_frame event=network_error code="
                        + error.getErrorCode() + " route="
                        + TabletUrlPolicy.diagnosticRoute(request.getUrl().toString()));
                    webPrint.pageFailed();
                }
                super.onReceivedError(webView, request, error);
            }
            @Override public void onReceivedHttpError(WebView webView, WebResourceRequest request,
                    android.webkit.WebResourceResponse response) {
                int status = response.getStatusCode();
                if ((status == 502 || status == 503 || status == 504) && showSavedBoard(webView, request)) return;
                if (request.isForMainFrame()) {
                    android.util.Log.w("MiningMasterTablet", "main_frame event=http_error status="
                        + response.getStatusCode() + " route="
                        + TabletUrlPolicy.diagnosticRoute(request.getUrl().toString()));
                    webPrint.pageFailed();
                }
                super.onReceivedHttpError(webView, request, response);
            }
            @Override public boolean shouldOverrideUrlLoading(WebView webView, WebResourceRequest request) {
                if (!TabletUrlPolicy.workplaceNavigation(request.getUrl().toString())) {
                    Toast.makeText(MiningMasterTabletActivity.this,
                        "На рабочем планшете доступны только страницы Горного мастера", Toast.LENGTH_SHORT).show();
                    return true;
                }
                return super.shouldOverrideUrlLoading(webView, request);
            }
            @Override public boolean shouldOverrideUrlLoading(WebView webView, String url) {
                return !TabletUrlPolicy.workplaceNavigation(url);
            }
        };
    }

    private void installFieldBridge(WebView view, android.content.SharedPreferences runtime) {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return;
        WebViewCompat.addWebMessageListener(view,"CopperFieldPage",Collections.singleton(TabletUrlPolicy.ORIGIN),
            (sender,message,origin,mainFrame,reply) -> {
                if (!mainFrame || !TabletUrlPolicy.trusted(sender.getUrl()) || !TabletUrlPolicy.ORIGIN.equals(origin.toString())
                    || message.getType()!=androidx.webkit.WebMessageCompat.TYPE_STRING) return;
                try {
                    String data=message.getData();
                    if (data==null || data.length()>28*1024*1024) return;
                    JSONObject obj=new JSONObject(data);
                    if ("device_status".equals(obj.optString("op"))) {
                        if (TabletUrlPolicy.tabletPage(sender.getUrl())) {
                            reply.postMessage(readDeviceStatus().toString());
                        }
                        return;
                    }
                    if ("card_grip".equals(obj.optString("op"))) {
                        if (TabletUrlPolicy.controlPage(sender.getUrl()) && sender.hasWindowFocus()) {
                            vibrateCardGrip();
                        }
                        return;
                    }
                    if ("tablet_update_window".equals(obj.optString("op"))) {
                        autoUpdate.answer(sender, obj.optString("token"), obj.optString("state"));
                        return;
                    }
                    if ("share_placement_max".equals(obj.optString("op"))) {
                        openMaxPlacement(obj.optString("text", ""));
                        return;
                    }
                    if ("tv_action".equals(obj.optString("op"))) {
                        String action = obj.optString("action");
                        TabletTvController tv = TabletTvController.get(this);
                        if ("state".equals(action)) tv.pageReady();
                        else if ("toggle".equals(action) || "settings".equals(action)) tv.action(action);
                        return;
                    }
                    if ("portrait_status".equals(obj.optString("op"))) {
                        String status=obj.optString("state"), source=obj.optString("source");
                        if ("purged".equals(status) && "storage".equals(source)) {
                            android.util.Log.i("MiningMasterTablet","field_portrait state=purged source=storage");
                            return;
                        }
                        if ("shown".equals(status) || "source_missing".equals(status) ||
                            "needs_session".equals(status) || "retry".equals(status) || "shift_mismatch".equals(status)) {
                            if (!("header".equals(source) || "signed".equals(source))) source="local";
                            android.util.Log.i("MiningMasterTablet","field_portrait state="+status+" source="+source);
                        }
                        return;
                    }
                    if ("field_queue_status".equals(obj.optString("op"))) {
                        String head = obj.optString("head"), status = obj.optString("status"), code = obj.optString("code");
                        String tail = obj.optString("tail");
                        if ("empty".equals(status) && obj.optInt("pending", -1) == 0) {
                            android.util.Log.i("MiningMasterTablet", "field_queue pending=0 blocked=0 status=empty");
                            return;
                        }
                        if (head.matches("[a-z_]+\\.[a-z_]{1,32}") &&
                                status.matches("pending|sending|retry|auth|conflict") && code.matches("[a-z0-9_]{0,48}")) {
                            android.util.Log.i("MiningMasterTablet", "field_queue pending=" + obj.optInt("pending")
                                + " blocked=" + obj.optInt("blocked") + " head=" + head
                                + (tail.matches("[a-z_]+\\.[a-z_]{1,32}") ? " tail=" + tail : "")
                                + " status=" + status + " code=" + code
                                + " head_shift=" + obj.optLong("head_shift") + " sequence=" + obj.optLong("sequence"));
                        }
                        return;
                    }
                    if ("shift_restore".equals(obj.optString("op"))) {
                        String source = obj.optString("source"), result = obj.optString("result");
                        if (source.matches("bootstrap|welcome|snapshot") &&
                                result.matches("archive|archive_missing|archive_error|login")) {
                            android.util.Log.i("MiningMasterTablet", "shift_restore source=" + source + " result=" + result);
                        }
                        return;
                    }
                    if ("queue_archive".equals(obj.optString("op"))) {
                        String code = obj.optString("code");
                        if (code.matches("[a-z_]{1,48}")) {
                            android.util.Log.i("MiningMasterTablet", "queue_archive code=" + code
                                + " count=" + obj.optInt("count") + " first=" + obj.optInt("first")
                                + " last=" + obj.optInt("last") + " known=" + obj.optInt("known")
                                + " pending=" + obj.optInt("pending")
                                + ("originals_checked".equals(code) ? " bound=" + obj.optInt("bound")
                                + " before_bound=" + obj.optInt("beforeBound") + " previous_grant=" + obj.optInt("unproven")
                                + " wrong_shift=" + obj.optInt("wrongShift") + " after_start=" + obj.optInt("afterStart") : ""));
                        }
                        return;
                    }
                    if ("placement_ack".equals(obj.optString("op"))) {
                        String type = obj.optString("type");
                        long sequence = obj.optLong("sequence");
                        if (type.matches("live\\.(assign|move)") && sequence > 0) {
                            android.util.Log.i("MiningMasterTablet", "placement_ack type=" + type + " sequence=" + sequence);
                        }
                        return;
                    }
                    if ("shift_close_ack".equals(obj.optString("op"))) {
                        long shift = obj.optLong("shift"), sequence = obj.optLong("sequence");
                        int pending = obj.optInt("pending", -1);
                        String reconciliation = obj.optString("reconciliation");
                        if (shift > 0 && sequence > 0 && pending >= 0
                                && reconciliation.matches("applied|already_closed|replayed_historical_close")) {
                            android.util.Log.i("MiningMasterTablet", "shift_close_ack shift=" + shift
                                + " sequence=" + sequence + " reconciliation=" + reconciliation + " pending=" + pending);
                        }
                        return;
                    }
                    if ("field_sse".equals(obj.optString("op"))) {
                        String phase = obj.optString("phase");
                        long version = obj.optLong("version", -1);
                        if (phase.matches("heartbeat|change|applied") && version >= 0 && version <= 9007199254740991L) {
                            android.util.Log.i("MiningMasterTablet", "field_sse phase=" + phase + " version=" + version);
                        }
                        return;
                    }
                    if ("pending_board_painted".equals(obj.optString("op"))) {
                        long version = obj.optLong("version", -1);
                        if (version >= 0 && version <= 9007199254740991L) {
                            android.util.Log.i("MiningMasterTablet", "pending_board_painted version=" + version
                                + " placements=" + obj.optBoolean("placements"));
                        }
                        return;
                    }
                    if ("snapshot_received".equals(obj.optString("op"))) {
                        String via = obj.optString("via");
                        if ("master-field/2".equals(obj.optString("protocol")) && ("cookie".equals(via) || "device_ticket".equals(via))) {
                            android.util.Log.i("MiningMasterTablet","field_sync event=snapshot_received protocol=master-field/2 via=" + via
                                + " remote_open=" + obj.optBoolean("remote_open")
                                + " local_open=" + obj.optBoolean("local_open")
                                + " pending=" + Math.max(0, obj.optInt("pending"))
                                + " remote_shift=" + obj.optLong("remote_shift") + " local_shift=" + obj.optLong("local_shift")
                                + " head_shift=" + obj.optLong("head_shift")
                                + " pending_close=" + "shift.close".equals(obj.optString("tail"))
                                + " same_shift_key=" + obj.optBoolean("same_shift_key")
                                + " head_before=" + obj.optBoolean("head_before"));
                        }
                        return;
                    }
                    if ("prepared".equals(obj.optString("op"))) {
                        getSharedPreferences("field_runtime",MODE_PRIVATE).edit().putBoolean("prepared",true).apply();
                        return;
                    }
                    String path=obj.getString("route");
                    if (!path.startsWith(TabletUrlPolicy.CONTROL_PATH) || path.startsWith("//") || path.contains("#")) return;
                    String address=TabletUrlPolicy.ORIGIN+path, html=obj.getString("html");
                    if (!(TabletUrlPolicy.tabletPage(address)||TabletUrlPolicy.entryPage(address)) ||
                        !html.startsWith("<!doctype html>") || !html.contains("data-cr-field-local")) return;
                    sender.post(() -> {
                        if (isFinishing() || isDestroyed()) return;
                        // Only an allowed local document replacing an already open workplace
                        // may skip the cover. Cold startup and the personal entry keep it.
                        preparedPageUrl = TabletUrlPolicy.tabletPage(sender.getUrl()) && TabletUrlPolicy.tabletPage(address)
                            ? address : null;
                        sender.loadDataWithBaseURL(address, TabletUrlPolicy.allowPackagedIcons(html),
                            "text/html", "UTF-8", address);
                    });
                } catch (org.json.JSONException invalid) { android.util.Log.w("MiningMasterTablet","Invalid field page"); }
            });
    }

    private void refreshWebCache(WebView view, android.content.SharedPreferences runtime) {
        view.stopLoading();
        view.clearCache(true);
        view.clearFormData();
        view.clearHistory();
        openingAfterCacheRefresh = true;
        runtime.edit().putInt("web_cache_build", BuildConfig.VERSION_CODE).apply();
        android.util.Log.i("MiningMasterTablet", "web_cache event=refresh build=" + BuildConfig.VERSION_CODE);
        try {
            String html = "<!doctype html><html data-cr-cache-refresh><head><meta charset=utf-8></head>"
                + "<body style='background:#101b21' data-start-url=\"" + BuildConfig.APP_START_URL + "\">"
                + "<script>" + asset("tablet/tablet-cache-refresh.js") + "</script></body></html>";
            String bootstrap = TabletUrlPolicy.START_URL + "?cache-refresh=" + BuildConfig.VERSION_CODE;
            view.loadDataWithBaseURL(bootstrap, html, "text/html", "UTF-8", bootstrap);
        } catch (java.io.IOException missing) {
            view.loadUrl(BuildConfig.APP_START_URL);
        }
    }

    // A failed GET of an allowed workplace page restores that employee's local screen.
    private boolean showSavedBoard(WebView view, WebResourceRequest request) {
        if (loadingOfflineCopy || !request.isForMainFrame() || !"GET".equals(request.getMethod())
                || !(TabletUrlPolicy.tabletPage(request.getUrl().toString()) || TabletUrlPolicy.entryPage(request.getUrl().toString()))) return false;
        String path=request.getUrl().getEncodedPath();
        String query=request.getUrl().getEncodedQuery();
        String requested=path+(query==null?"":"?"+query);
        loadingOfflineCopy = true;
        view.post(() -> {
            if (!isFinishing() && !isDestroyed() && loadingOfflineCopy) loadSavedBoard(view,requested);
        });
        return true;
    }

    private void loadSavedBoard(WebView view) {
        loadSavedBoard(view,TabletUrlPolicy.CONTROL_PATH);
    }

    private void loadSavedBoard(WebView view,String requested) {
        loadSavedBoard(view,requested,false);
    }

    private void loadSavedBoard(WebView view,String requested,boolean startup) {
        String url = TabletUrlPolicy.START_URL + "#cr-saved-board="+android.net.Uri.encode(requested)+(startup?"&startup=1":"");
        loadingOfflineCopy = true;
        try {
            String html = asset("tablet/tablet-planning-offline.html");
            if (startup) html = html.replace("data-cr-saved-board>", "data-cr-saved-board data-cr-startup>");
            view.stopLoading();
            view.loadDataWithBaseURL(url, TabletUrlPolicy.allowPackagedIcons(html), "text/html", "UTF-8", url);
        } catch (java.io.IOException error) {
            loadingOfflineCopy = false;
            android.util.Log.e("MiningMasterTablet", "Saved board shell missing", error);
        }
    }

    private String asset(String name) throws java.io.IOException {
        try (InputStream input = getAssets().open(name); ByteArrayOutputStream output = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            int count;
            while ((count = input.read(buffer)) != -1) output.write(buffer, 0, count);
            return output.toString(StandardCharsets.UTF_8.name());
        }
    }

    private void injectTablet(WebView view) {
        if (rendererLost) return;
        if (!tabletScript.isEmpty() && (TabletUrlPolicy.tabletPage(view.getUrl()) || TabletUrlPolicy.entryPage(view.getUrl()))) {
            recordSystemInsets(ViewCompat.getRootWindowInsets(getWindow().getDecorView()));
            view.evaluateJavascript(systemInsetsScript() + tabletScript, null);
        }
    }

    private void installSystemInsetsListener() {
        android.view.View decor = getWindow().getDecorView();
        ViewCompat.setOnApplyWindowInsetsListener(decor, (view, insets) -> {
            if (recordSystemInsets(insets)) publishSystemInsets();
            // Preserve normal dispatch to Capacitor, startup overlay and the IME layout.
            return ViewCompat.onApplyWindowInsets(view, insets);
        });
        decor.addOnLayoutChangeListener((view, left, top, right, bottom,
                oldLeft, oldTop, oldRight, oldBottom) -> {
            if (right - left != oldRight - oldLeft || bottom - top != oldBottom - oldTop) {
                refreshSystemInsets();
            }
        });
        refreshSystemInsets();
        ViewCompat.requestApplyInsets(decor);
    }

    private boolean recordSystemInsets(WindowInsetsCompat insets) {
        if (insets == null) return false;
        // Stable insets remain the fallback on unverified devices. The verified native
        // edge guard publishes zero only after Android confirms its policy is active.
        Insets bars = insets.getInsetsIgnoringVisibility(WindowInsetsCompat.Type.systemBars());
        Insets gestures = insets.getInsets(WindowInsetsCompat.Type.systemGestures()
            | WindowInsetsCompat.Type.mandatorySystemGestures());
        int top = Math.max(bars.top, gestures.top);
        int bottom = Math.max(bars.bottom, gestures.bottom);
        if (systemInsetsKnown && systemInsetTopPx == top && systemInsetBottomPx == bottom) return false;
        systemInsetsKnown = true;
        systemInsetTopPx = top;
        systemInsetBottomPx = bottom;
        return true;
    }

    private void refreshSystemInsets() {
        recordSystemInsets(ViewCompat.getRootWindowInsets(getWindow().getDecorView()));
        publishSystemInsets();
    }

    private void publishSystemInsets() {
        if (rendererLost || !systemInsetsKnown || getBridge() == null || getBridge().getWebView() == null) return;
        WebView view = getBridge().getWebView();
        if (TabletUrlPolicy.tabletPage(view.getUrl())) {
            view.evaluateJavascript(systemInsetsScript(), null);
        }
    }

    private String systemInsetsScript() {
        if (!systemInsetsKnown) return "";
        boolean guarded = edgeGuard != null && edgeGuard.active();
        int top = guarded ? 0 : systemInsetTopPx;
        int bottom = guarded ? 0 : systemInsetBottomPx;
        return "(function(){if(window.top!==window||location.origin!==" + JSONObject.quote(TabletUrlPolicy.ORIGIN)
            + "||" + new JSONArray(TabletUrlPolicy.TABLET_PATHS).toString()
            + ".indexOf(location.pathname)===-1)return;function apply(){var root=document.documentElement;"
            + "if(!root)return;var ratio=Number(window.devicePixelRatio);"
            + "if(!Number.isFinite(ratio)||ratio<=0)ratio=1;"
            + "root.setAttribute('data-cr-tablet-edge-guard','" + (guarded ? "active" : "inactive") + "');"
            + "root.style.setProperty('--cr-tablet-system-top',(" + top + "/ratio)+'px');"
            + "root.style.setProperty('--cr-tablet-system-bottom',(" + bottom + "/ratio)+'px');}"
            + "if(document.documentElement)apply();else document.addEventListener('DOMContentLoaded',apply,{once:true});})();";
    }

    String updateMaintenanceStatus() {
        return autoUpdate == null ? TabletAutoUpdate.installedBuildLabel() : autoUpdate.maintenanceStatus();
    }

    private void openMaxPlacement(String text) {
        TabletMaxBackground.get(this).share(this, text);
    }

    @Override public void onResume() {
        super.onResume();
        TabletMaxBackground.get(this).attach(this);
        TabletTvController.get(this).attach(this);
        TabletTvController.get(this).returnedToApp();
        immersive();
        refreshSystemInsets();
        if (kiosk != null) kiosk.onResume();
        if (edgeGuard != null) edgeGuard.onResume();
        if (webPrint != null) webPrint.onResume();
        if (autoUpdate != null) autoUpdate.resume();
    }

    @Override public void onWindowFocusChanged(boolean focused) {
        super.onWindowFocusChanged(focused);
        if (focused) {
            immersive();
            refreshSystemInsets();
        }
    }

    private void immersive() {
        WindowInsetsControllerCompat controller = WindowCompat.getInsetsController(getWindow(), getWindow().getDecorView());
        controller.setSystemBarsBehavior(WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
        controller.hide(WindowInsetsCompat.Type.systemBars());
    }

    private void edgeGuardChanged() {
        if (isFinishing()) return;
        immersive();
        refreshSystemInsets();
    }

    boolean releaseEdgeGuard() { return edgeGuard == null || edgeGuard.release(); }

    boolean beginTvRoute(long duration) { return releaseEdgeGuard() && kiosk != null && kiosk.beginTvRouting(duration); }
    void finishTvRoute() { if (kiosk != null) kiosk.finishTvRouting(); }
    void publishTv(JSONObject value) {
        if (rendererLost || getBridge() == null || isFinishing()) return;
        WebView view = getBridge().getWebView();
        if (view != null && TabletUrlPolicy.trusted(view.getUrl())) view.post(() -> {
            if (!rendererLost && !isFinishing()) view.evaluateJavascript("window.CopperTabletTv&&window.CopperTabletTv.setState(" + value.toString() + ");", null);
        });
    }

    @Override public boolean dispatchKeyEvent(KeyEvent event) {
        if (event.getKeyCode() == KeyEvent.KEYCODE_VOLUME_UP) {
            if (event.getAction() == KeyEvent.ACTION_DOWN && event.getRepeatCount() == 0) {
                adminHandler.postDelayed(adminShortcut, 2500L);
            } else if (event.getAction() == KeyEvent.ACTION_UP) {
                adminHandler.removeCallbacks(adminShortcut);
            }
        }
        return super.dispatchKeyEvent(event);
    }

    @Override public void onPause() {
        if (autoUpdate != null) autoUpdate.pause();
        adminHandler.removeCallbacks(adminShortcut);
        if (edgeGuard != null) edgeGuard.onPause();
        if (webPrint != null) webPrint.onPause();
        if (kiosk != null) kiosk.onPause();
        super.onPause();
    }

    @Override public void onDestroy() {
        if (autoUpdate != null) autoUpdate.destroy();
        adminHandler.removeCallbacksAndMessages(null);
        if (edgeGuard != null) edgeGuard.destroy();
        if (webPrint != null) webPrint.destroy();
        if (kiosk != null) kiosk.destroy();
        if (reportDownloads != null) reportDownloads.destroy();
        super.onDestroy();
    }
}
