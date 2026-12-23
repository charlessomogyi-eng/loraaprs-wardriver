package io.loraaprs.wardriver;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.AlertDialog;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanCallback;
import android.bluetooth.le.ScanFilter;
import android.bluetooth.le.ScanResult;
import android.bluetooth.le.ScanSettings;
import android.content.ContentValues;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Environment;
import android.os.ParcelUuid;
import android.provider.MediaStore;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.JsResult;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.ArrayAdapter;

import java.io.File;
import java.io.FileOutputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/** Shows the Wardriver page and gives it the phone's own Bluetooth and location. Only that page is ever loaded in here. */
@SuppressLint({"MissingPermission", "SetJavaScriptEnabled"})
public class MainActivity extends Activity {
    private static final String HOME = "https://loraaprs.io/wardriver/app/";
    private WebView web;
    private Core core;
    private ValueCallback<Uri[]> picked;
    private Boolean scanAfterAsking;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        core = Core.get(this);
        web = new WebView(this);
        web.setBackgroundColor(0xff131211);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setUserAgentString(s.getUserAgentString() + " WardriverApp/" + BuildConfig.VERSION_CODE);
        web.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false);      // the page keeps running when it is not on screen
        web.addJavascriptInterface(new Bridge(), "WardriverNative");
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if ("https".equals(u.getScheme()) && "loraaprs.io".equals(u.getHost()) && u.getPath() != null && u.getPath().startsWith("/wardriver/app/")) return false;
                try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (RuntimeException e) { /* nothing on this phone opens it */ }
                return true;
            }
            @Override public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) v.loadDataWithBaseURL(null, "<body style='background:#131211;color:#f1e8d8;font:18px sans-serif;padding:40px 24px'><h2>No connection</h2>"
                        + "<p>The first start needs a data connection. After that the page also opens without one.</p><p><a style='color:#e08c1a' href='" + HOME + "'>Try again</a></p>", "text/html", "utf-8", null);
            }
            @Override public boolean onRenderProcessGone(WebView v, RenderProcessGoneDetail d) { core.event("log", "page process ended, reloading"); recreate(); return true; }
        });
        web.setWebChromeClient(new WebChromeClient() {
            // The page's own questions, titled with the app's name instead of the web address.
            @Override public boolean onJsConfirm(WebView v, String url, String msg, JsResult r) { return ask(msg, r, true); }
            @Override public boolean onJsAlert(WebView v, String url, String msg, JsResult r) { return ask(msg, r, false); }
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams p) {
                if (picked != null) picked.onReceiveValue(null);
                picked = cb;
                try { startActivityForResult(new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*"), 7); }
                catch (RuntimeException e) { picked = null; return false; }
                return true;
            }
        });
        core.poke = () -> web.evaluateJavascript("window.wdPoke&&wdPoke()", null);
        web.loadUrl(HOME);
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) requestPermissions(needed(), 1);
    }

    private boolean ask(String msg, JsResult r, boolean canSayNo) {
        if (isFinishing()) { r.cancel(); return true; }
        boolean[] yes = {false};
        AlertDialog.Builder b = new AlertDialog.Builder(this).setTitle("Wardriver").setMessage(msg)
                .setPositiveButton("OK", (d, w) -> yes[0] = true)
                .setOnDismissListener(d -> { if (yes[0]) r.confirm(); else r.cancel(); });
        if (canSayNo) b.setNegativeButton("Cancel", null);
        b.show();
        return true;
    }

    private static String[] needed() {
        List<String> p = new ArrayList<>();
        p.add(Manifest.permission.ACCESS_FINE_LOCATION); p.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        if (Build.VERSION.SDK_INT >= 31) { p.add(Manifest.permission.BLUETOOTH_SCAN); p.add(Manifest.permission.BLUETOOTH_CONNECT); }
        if (Build.VERSION.SDK_INT >= 33) p.add(Manifest.permission.POST_NOTIFICATIONS);
        if (Build.VERSION.SDK_INT <= 28) p.add(Manifest.permission.WRITE_EXTERNAL_STORAGE);
        return p.toArray(new String[0]);
    }

    private boolean ready() {
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) return false;
        return Build.VERSION.SDK_INT < 31 || (checkSelfPermission(Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED
                && checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED);
    }

    @Override public void onRequestPermissionsResult(int code, String[] p, int[] r) {
        core.onScreen(true);
        if (scanAfterAsking == null) return;
        boolean all = scanAfterAsking;
        scanAfterAsking = null;
        if (ready()) scan(all); else core.event("failed", "Allow precise location and nearby devices for this app in Android settings");
    }

    @Override protected void onStart() { super.onStart(); core.onScreen(true); }
    @Override protected void onStop() { core.onScreen(false); super.onStop(); }      // the page is not paused on purpose
    @Override public void onBackPressed() { moveTaskToBack(true); }

    @Override protected void onDestroy() {
        core.poke = null;
        web.destroy();
        super.onDestroy();
    }

    @Override protected void onActivityResult(int req, int res, Intent d) {
        if (req != 7 || picked == null) return;
        picked.onReceiveValue(res == RESULT_OK && d != null && d.getData() != null ? new Uri[]{d.getData()} : null);
        picked = null;
    }

    // ---------------------------------------------------------------- choosing a tracker
    private void scan(boolean all) {
        if (!ready()) { scanAfterAsking = all; requestPermissions(needed(), 2); return; }
        BluetoothAdapter a = Core.bluetooth(this) == null ? null : Core.bluetooth(this).getAdapter();
        if (a == null || !a.isEnabled()) { core.event("failed", "Bluetooth is off. Turn it on and tap Connect again"); return; }
        BluetoothLeScanner sc = a.getBluetoothLeScanner();
        if (sc == null) { core.event("failed", "Bluetooth is not ready, try again"); return; }
        List<BluetoothDevice> found = new ArrayList<>();
        List<String> names = new ArrayList<>();
        ArrayAdapter<String> list = new ArrayAdapter<>(this, android.R.layout.simple_list_item_1);
        ScanCallback cb = new ScanCallback() {
            @Override public void onScanResult(int type, ScanResult r) {
                BluetoothDevice d = r.getDevice();
                if (found.contains(d)) return;
                String n = r.getScanRecord() == null ? null : r.getScanRecord().getDeviceName();
                if (n == null) n = d.getName();
                if (n == null && all) return;                                   // nameless things are never the tracker
                found.add(d); names.add(n == null ? "Tracker" : n); list.add((n == null ? "Tracker" : n) + "   " + r.getRssi() + " dBm");
            }
            @Override public void onScanFailed(int e) { core.event("log", "scan failed " + e); }
        };
        List<ScanFilter> f = new ArrayList<>();
        if (!all) {
            f.add(new ScanFilter.Builder().setServiceUuid(new ParcelUuid(Core.KISS)).build());
            f.add(new ScanFilter.Builder().setServiceUuid(new ParcelUuid(Core.NUS)).build());
        }
        boolean[] chosen = {false};
        AlertDialog dlg = new AlertDialog.Builder(this).setTitle("Looking for trackers…")
                .setAdapter(list, (x, i) -> { chosen[0] = true; sc.stopScan(cb); core.open(found.get(i), names.get(i)); })
                .setNegativeButton("Cancel", null)
                .setOnDismissListener(x -> { try { sc.stopScan(cb); } catch (RuntimeException e) { /* Bluetooth was switched off */ } if (!chosen[0]) core.event("cancelled", ""); }).create();
        sc.startScan(f, new ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build(), cb);
        dlg.show();
    }

    // ---------------------------------------------------------------- what the page can call
    private final class Bridge {
        @JavascriptInterface public String info() { return core.info(); }
        @JavascriptInterface public String drain() { return core.drain(); }
        @JavascriptInterface public void connect(boolean all) { runOnUiThread(() -> scan(all)); }
        @JavascriptInterface public void retry() { core.retry(); }
        @JavascriptInterface public void disconnect() { core.close(); }
        @JavascriptInterface public void keepScreen(boolean on) {
            runOnUiThread(() -> { if (on) getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON); else getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON); });
        }
        /** Saves an export in the phone's Download folder. Returns nothing when it worked, otherwise the reason. */
        @JavascriptInterface public String save(String name, String mime, String text) {
            String safe = name.replaceAll("[^A-Za-z0-9._-]", "_");
            byte[] data = text.getBytes(StandardCharsets.UTF_8);
            try {
                if (Build.VERSION.SDK_INT >= 29) {
                    ContentValues v = new ContentValues();
                    v.put(MediaStore.Downloads.DISPLAY_NAME, safe);
                    v.put(MediaStore.Downloads.MIME_TYPE, "application/octet-stream");       // so Android keeps the file's own ending
                    Uri u = getContentResolver().insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, v);
                    if (u == null) return "no storage";
                    try (OutputStream o = getContentResolver().openOutputStream(u)) { o.write(data); }
                } else {
                    File dir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS);
                    try (OutputStream o = new FileOutputStream(new File(dir, safe))) { o.write(data); }
                }
                return "";
            } catch (Exception e) { return String.valueOf(e.getMessage()); }
        }
    }
}
