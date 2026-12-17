package local.gmailghost

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences

object Prefs {
    fun get(c: Context): SharedPreferences = c.getSharedPreferences("state", Context.MODE_PRIVATE)
}

/**
 * Remembers the last check and tells you, with one notification, when the ghost has not been running
 * for 30 minutes (unless you stopped it yourself), because Mark as read cannot work then. The
 * notification goes away by itself as soon as a check finds the ghost running again.
 */
object Status {
    private const val CHANNEL = "not-running"
    private const val NOTE_ID = 1
    private const val ALERT_AFTER_MS = 30 * 60_000L
    const val LAST_CHECK = "lastCheck"
    const val LAST_OK = "lastOk"
    const val LAST_TEXT = "lastText"
    private const val DOWN_SINCE = "downSince"

    private const val SIGNED_OUT_CHANNEL = "signed-out"
    private const val SIGNED_OUT_NOTE_ID = 2

    /**
     * One notification while Google has signed the ghost out of an account, because Mark as read
     * cannot work for that account until it is signed in again. It goes away by itself once the ghost
     * has opened that account's Inbox again. Only a check that reached the ghost changes it.
     */
    private fun signedOutAlert(c: Context, r: Ghost.Result) {
        if (!r.reachable) return
        val nm = c.getSystemService(NotificationManager::class.java)
        if (r.signedOut.isEmpty()) {
            nm.cancel(SIGNED_OUT_NOTE_ID)
            return
        }
        val who = r.signedOut.joinToString(", ")
        nm.createNotificationChannel(NotificationChannel(SIGNED_OUT_CHANNEL, "Signed out of an account",
            NotificationManager.IMPORTANCE_DEFAULT))
        val open = PendingIntent.getActivity(c, 0, Intent(c, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val text = "Google ended the Gmail Ghost's saved sign-in for $who, so Mark as read cannot work for " +
            (if (r.signedOut.size == 1) "it" else "them") + " until it is signed in again."
        nm.notify(SIGNED_OUT_NOTE_ID, Notification.Builder(c, SIGNED_OUT_CHANNEL)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle("Gmail Ghost needs signing in again: $who")
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(open)
            .setOnlyAlertOnce(true)
            .build())
    }

    private const val FAILING_CHANNEL = "markread-failing"
    private const val FAILING_NOTE_ID = 3

    /**
     * One notification while Mark as read keeps failing for a reason other than a sign-out (2 failures in a row),
     * for example after Google changed Gmail's web page. It clears itself after the next success.
     */
    private fun failingAlert(c: Context, r: Ghost.Result) {
        if (!r.reachable) return
        val nm = c.getSystemService(NotificationManager::class.java)
        if (r.markreadFailures < 2) {
            nm.cancel(FAILING_NOTE_ID)
            return
        }
        nm.createNotificationChannel(NotificationChannel(FAILING_CHANNEL, "Mark as read failing",
            NotificationManager.IMPORTANCE_DEFAULT))
        val open = PendingIntent.getActivity(c, 0, Intent(c, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val text = "Mark as read failed ${r.markreadFailures} times in a row. Last reason: ${r.markreadLast}"
        nm.notify(FAILING_NOTE_ID, Notification.Builder(c, FAILING_CHANNEL)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle("Gmail Ghost: Mark as read is failing")
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(open)
            .setOnlyAlertOnce(true)
            .build())
    }

    fun record(c: Context, r: Ghost.Result) {
        signedOutAlert(c, r)
        failingAlert(c, r)
        val now = System.currentTimeMillis()
        val p = Prefs.get(c)
        val e = p.edit().putLong(LAST_CHECK, now).putString(LAST_TEXT, r.text)
        if (r.running || r.stoppedByUser) {
            e.putLong(LAST_OK, now).remove(DOWN_SINCE).apply()
            c.getSystemService(NotificationManager::class.java).cancel(NOTE_ID)
        } else {
            if (!p.contains(DOWN_SINCE)) e.putLong(DOWN_SINCE, now)
            e.apply()
            maybeAlert(c, r.text)
        }
    }

    fun recordError(c: Context, error: String) =
        record(c, Ghost.Result(false, false, false, "The check failed: $error"))

    private fun maybeAlert(c: Context, reason: String) {
        val since = Prefs.get(c).getLong(DOWN_SINCE, System.currentTimeMillis())
        if (System.currentTimeMillis() - since < ALERT_AFTER_MS) return
        val nm = c.getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "Not running", NotificationManager.IMPORTANCE_DEFAULT))
        val open = PendingIntent.getActivity(c, 0, Intent(c, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        nm.notify(NOTE_ID, Notification.Builder(c, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle("Gmail Ghost is not running, so Mark as read cannot work")
            .setContentText(reason.lineSequence().first())
            .setStyle(Notification.BigTextStyle().bigText(reason.lineSequence().take(3).joinToString("\n")))
            .setContentIntent(open)
            .setOnlyAlertOnce(true)
            .build())
    }
}
