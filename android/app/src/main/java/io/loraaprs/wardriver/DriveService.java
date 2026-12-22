package io.loraaprs.wardriver;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Build;
import android.os.IBinder;
import android.os.PowerManager;

/** While a tracker is wanted, this keeps the app alive (with a notification) so Bluetooth and location go on in the background. */
public class DriveService extends Service {
    private static final String CHANNEL = "drive";
    private PowerManager.WakeLock wake;

    static void start(Context c, String text) {
        c.startForegroundService(new Intent(c, DriveService.class).putExtra("text", text));
    }

    static void stop(Context c) { c.stopService(new Intent(c, DriveService.class)); }

    /** Changes the text of the notification without starting anything. */
    static void say(Context c, String text) {
        c.getSystemService(NotificationManager.class).notify(1, note(c, text));
    }

    private static Notification note(Context c, String text) {
        c.getSystemService(NotificationManager.class).createNotificationChannel(
                new NotificationChannel(CHANNEL, "Recording a drive", NotificationManager.IMPORTANCE_LOW));
        PendingIntent open = PendingIntent.getActivity(c, 0, new Intent(c, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(c, CHANNEL).setSmallIcon(R.drawable.ic_note).setContentTitle("Wardriver")
                .setContentText(text).setContentIntent(open).setOngoing(true).setOnlyAlertOnce(true).build();
    }

    @Override public int onStartCommand(Intent i, int flags, int id) {
        String text = i == null ? null : i.getStringExtra("text");
        Notification n = note(this, text == null ? "Recording" : text);
        try {
            if (Build.VERSION.SDK_INT >= 30)
                startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION | ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE);
            else startForeground(1, n);
        } catch (RuntimeException e) {                 // Android refused, for example because a permission was taken away
            Core.get(this).event("log", "service: " + e);
            stopSelf();
            return START_NOT_STICKY;
        }
        if (wake == null) {
            wake = getSystemService(PowerManager.class).newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "wardriver:drive");
            wake.acquire(12 * 3600 * 1000L);
        }
        return START_NOT_STICKY;
    }

    @Override public void onDestroy() {
        if (wake != null && wake.isHeld()) wake.release();
        wake = null;
        super.onDestroy();
    }

    @Override public IBinder onBind(Intent i) { return null; }
}
