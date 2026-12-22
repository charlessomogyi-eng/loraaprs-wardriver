package io.loraaprs.wardriver;

import android.annotation.SuppressLint;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothGatt;
import android.bluetooth.BluetoothGattCallback;
import android.bluetooth.BluetoothGattCharacteristic;
import android.bluetooth.BluetoothGattDescriptor;
import android.bluetooth.BluetoothGattService;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothProfile;
import android.content.Context;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayDeque;
import java.util.UUID;

/**
 * The tracker link and the phone's location. It belongs to the process, not to the screen, so it carries on when the page is hidden or gone.
 * Everything that happens is put in a queue with the time and place it happened; the page collects it when it can.
 */
@SuppressLint("MissingPermission")
@SuppressWarnings("deprecation")
final class Core {
    static final UUID KISS = UUID.fromString("00000001-ba2a-46c9-ae49-01b0961f68bb");
    static final UUID NUS = UUID.fromString("6e400001-b5a3-f393-e0a9-e50e24dcca9e");
    private static final UUID CCCD = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb");
    private static final int QUEUE_MAX = 20000;
    private static Core one;

    static synchronized Core get(Context c) { if (one == null) one = new Core(c.getApplicationContext()); return one; }

    private final Context ctx;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ArrayDeque<JSONObject> queue = new ArrayDeque<>();
    private BluetoothDevice device;
    private BluetoothGatt gatt;
    private boolean want, up, locating, visible;
    private int tries;
    private String svc = "", name = "";
    private JSONObject fix;
    Runnable poke;                                      // tells the page, if there is one, that something is waiting

    private Core(Context c) { ctx = c; }

    // ---------------------------------------------------------------- queue
    synchronized void put(JSONObject o) {
        if (queue.size() >= QUEUE_MAX) queue.pollFirst();
        queue.add(o);
        if (poke != null) main.post(() -> { if (poke != null) poke.run(); });
    }

    void event(String kind, String msg) {
        try { put(new JSONObject().put("k", kind).put("t", System.currentTimeMillis()).put("msg", msg).put("name", name).put("svc", svc)); }
        catch (JSONException e) { /* cannot happen with plain text */ }
    }

    synchronized String drain() {
        JSONArray a = new JSONArray();
        while (!queue.isEmpty() && a.length() < 500) a.put(queue.pollFirst());
        return a.toString();
    }

    synchronized String info() {
        try {
            return new JSONObject().put("app", BuildConfig.VERSION_NAME).put("android", android.os.Build.VERSION.SDK_INT)
                    .put("want", want).put("connected", up).put("name", name).put("svc", svc).put("fix", fix == null ? JSONObject.NULL : fix).toString();
        } catch (JSONException e) { return "{}"; }
    }

    // ---------------------------------------------------------------- tracker
    void open(BluetoothDevice d, String shownName) {
        main.post(() -> {
            closeGatt();
            device = d; name = shownName == null ? "" : shownName; want = true; tries = 0;
            try { DriveService.start(ctx, "Connecting to " + name); } catch (RuntimeException e) { event("log", "service: " + e); }
            connectNow();
        });
    }

    void retry() { main.post(() -> { if (want && !up) { main.removeCallbacks(again); connectNow(); } }); }

    void close() {
        main.post(() -> {
            want = false;
            main.removeCallbacks(again);
            closeGatt();
            DriveService.stop(ctx);
            event("closed", "");
            if (!visible) locate(false);
        });
    }

    boolean wanted() { return want; }

    private final Runnable again = this::connectNow;

    private void connectNow() {
        if (!want || device == null) return;
        closeGatt();
        event("connecting", "");
        try { gatt = device.connectGatt(ctx, false, cb, BluetoothDevice.TRANSPORT_LE); }
        catch (RuntimeException e) { event("log", "connect: " + e); }
        main.removeCallbacks(again);
        main.postDelayed(again, 40000);                 // no answer at all: start again (cancelled when the link is up)
    }

    private void closeGatt() {
        up = false;
        BluetoothGatt g = gatt;
        gatt = null;
        if (g != null) try { g.disconnect(); g.close(); } catch (RuntimeException e) { /* Bluetooth is switched off */ }
    }

    private void lost(String why) {
        boolean was = up;
        closeGatt();
        if (!want) return;
        event(was ? "lost" : "failed", why);
        DriveService.say(ctx, "Tracker lost, trying to reconnect");
        tries = was ? 0 : tries + 1;
        main.removeCallbacks(again);
        main.postDelayed(again, Math.min(15000, 1500 + tries * 2000L));
    }

    private final BluetoothGattCallback cb = new BluetoothGattCallback() {
        @Override public void onConnectionStateChange(BluetoothGatt g, int status, int state) {
            main.post(() -> {
                if (g != gatt) return;
                if (state == BluetoothProfile.STATE_CONNECTED) { if (!g.requestMtu(247)) g.discoverServices(); }
                else if (state == BluetoothProfile.STATE_DISCONNECTED) lost("status " + status);
            });
        }

        @Override public void onMtuChanged(BluetoothGatt g, int mtu, int status) { main.post(() -> { if (g == gatt && !up) g.discoverServices(); }); }

        @Override public void onServicesDiscovered(BluetoothGatt g, int status) {
            main.post(() -> {
                if (g != gatt || up) return;
                BluetoothGattService s = g.getService(KISS);
                svc = "kiss";
                if (s == null) { s = g.getService(NUS); svc = "text"; }
                if (s == null) { event("log", "no KISS or text service on this device"); lost("not a tracker"); return; }
                for (BluetoothGattCharacteristic c : s.getCharacteristics()) {
                    if ((c.getProperties() & BluetoothGattCharacteristic.PROPERTY_NOTIFY) == 0) continue;
                    g.setCharacteristicNotification(c, true);
                    BluetoothGattDescriptor d = c.getDescriptor(CCCD);
                    if (d == null) { listening(); return; }
                    d.setValue(BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE);
                    if (!g.writeDescriptor(d)) lost("could not switch on notifications");
                    return;
                }
                lost("the tracker offers no notify characteristic");
            });
        }

        @Override public void onDescriptorWrite(BluetoothGatt g, BluetoothGattDescriptor d, int status) {
            main.post(() -> { if (g == gatt) { if (status == BluetoothGatt.GATT_SUCCESS) listening(); else lost("notifications refused, status " + status); } });
        }

        @Override public void onCharacteristicChanged(BluetoothGatt g, BluetoothGattCharacteristic c) {
            byte[] v = c.getValue();
            if (v == null || g != gatt) return;
            StringBuilder h = new StringBuilder(v.length * 2);
            for (byte b : v) h.append(Character.forDigit(b >> 4 & 15, 16)).append(Character.forDigit(b & 15, 16));
            try { put(new JSONObject().put("k", "data").put("t", System.currentTimeMillis()).put("hex", h.toString()).put("svc", svc).put("fix", fix == null ? JSONObject.NULL : fix)); }
            catch (JSONException e) { /* cannot happen */ }
        }
    };

    private void listening() {
        up = true; tries = 0;
        main.removeCallbacks(again);
        event("connected", "");
        DriveService.say(ctx, "Recording, connected to " + name);
    }

    // ---------------------------------------------------------------- location: on while the page is on screen or a tracker is wanted
    void onScreen(boolean on) { main.post(() -> { visible = on; locate(on || want); }); }

    private void locate(boolean on) {
        LocationManager lm = ctx.getSystemService(LocationManager.class);
        if (on == locating || lm == null) return;
        try {
            if (on) lm.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1000, 0, place, Looper.getMainLooper());
            else lm.removeUpdates(place);
            locating = on;
        } catch (RuntimeException e) { event("log", "location: " + e); }      // no permission yet, or no GPS in this phone
    }

    private final LocationListener place = new LocationListener() {
        @Override public void onLocationChanged(Location l) {
            try {
                fix = new JSONObject().put("lat", Math.round(l.getLatitude() * 1e6) / 1e6).put("lon", Math.round(l.getLongitude() * 1e6) / 1e6)
                        .put("acc", Math.round(l.getAccuracy())).put("spd", l.hasSpeed() ? (Object) (double) l.getSpeed() : JSONObject.NULL)
                        .put("hdg", l.hasBearing() ? (Object) (double) l.getBearing() : JSONObject.NULL).put("t", l.getTime());
            } catch (JSONException e) { return; }
            if (visible && poke != null) poke.run();
        }
        @Override public void onStatusChanged(String p, int s, Bundle b) { }
        @Override public void onProviderEnabled(String p) { }
        @Override public void onProviderDisabled(String p) { event("log", "location is switched off on this phone"); }
    };

    static BluetoothManager bluetooth(Context c) { return c.getSystemService(BluetoothManager.class); }
}
