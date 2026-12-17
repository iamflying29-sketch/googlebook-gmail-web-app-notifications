package local.gmailghost

import android.content.Context
import android.util.Base64
import java.security.MessageDigest

/**
 * Installs the ghost's own files (bundled in this app) into /data/local/tmp/gmailghost on this
 * Googlebook and keeps the ghost running, through the app's own adb connection. Every check is one
 * short adb session. The ghost's runtime (Python, Playwright and Chromium, about 500 MB) and the
 * signed-in Gmail profiles are too big for an app and are put there once by the setup script; this
 * app reports it plainly when they are missing.
 */
object Ghost {
    const val DIR = "/data/local/tmp/gmailghost"
    private val FILES = listOf("ghost.sh", "env.sh", "node-wrap.sh", "ghostd.py")
    private val lock = Any()

    /** signedOut: the accounts whose saved Google sign-in has ended (the ghost saw Google's sign-in page). */
    class Result(val reachable: Boolean, val running: Boolean, val stoppedByUser: Boolean, val text: String,
                 val signedOut: List<String> = emptyList(), val markreadFailures: Int = 0, val markreadLast: String = "")

    /** The ghost records signed-out accounts in signed_out.json: {"account": first seen (epoch seconds)}. */
    private fun parseSignedOut(json: String): List<String> = try {
        if (json.isBlank()) emptyList() else org.json.JSONObject(json).keys().asSequence().toList().sorted()
    } catch (e: org.json.JSONException) {
        emptyList()
    }

    /** Installs changed files (restarting the ghost then) and makes sure the ghost is running. */
    fun check(ctx: Context): Result = synchronized(lock) {
        val adb = Adb.connect(ctx)
            ?: return Result(false, false, false, if (Adb.provisioned(ctx))
                "Wireless debugging on this Googlebook is not reachable right now."
            else "The app has no adb key yet.")
        adb.use {
            val runtime = it.exec("[ -x $DIR/rt/lib/ld-linux-x86-64.so.2 ] && echo yes").trim()
            if (runtime != "yes")
                return Result(true, false, false, "The ghost's runtime is missing from $DIR/rt, so the ghost cannot run. Run the setup script once.")
            val changed = install(ctx, it)
            val action = if (changed) "restart" else "ensure"
            val said = it.exec("sh $DIR/ghost.sh $action 2>&1").trim()
            val status = it.exec("sh $DIR/ghost.sh status 2>&1").trim()
            val first = status.lineSequence().firstOrNull() ?: ""
            val signedOut = parseSignedOut(it.exec("cat $DIR/signed_out.json 2>/dev/null"))
            val keeper = ensureKeeperAccess(it)
            val (mrFailures, mrLast) = parseMarkreadHealth(it.exec("cat $DIR/markread_health.json 2>/dev/null"))
            Result(true, first == "running", status.contains("stopped by you"),
                (if (changed) "Installed newer ghost files. " else "") + "Ghost said: $said\n$status" +
                    (if (signedOut.isEmpty()) "" else "\nSigned out by Google: " + signedOut.joinToString(", ")) +
                    (if (keeper.isEmpty()) "" else "\n$keeper") +
                    (if (mrFailures == 0) "" else "\nMark as read failed $mrFailures time(s) in a row: $mrLast"),
                signedOut, mrFailures, mrLast)
        }
    }

    private const val KEEPER = "local.notifkeeper"
    private const val COUNTS_PERMISSION = "com.google.android.gm.permission.READ_CONTENT_PROVIDER"
    private const val LISTENER = "local.notifkeeper/local.notifkeeper.KeeperListener"

    /**
     * Notification Keeper needs four things that a GooglebookOS update or a reinstall can take away: notification
     * access (its listener), the permission to post notifications, the settings permission that lets its Gmail
     * helper turn itself back on, and Gmail's unread-count permission (to clear a notification for an email read
     * elsewhere). At every check, whatever the Keeper asks for and does not hold is given back with the same adb
     * commands its setup uses, and the Keeper is told to run its self-check. The Keeper must never declare the
     * unread-count permission itself, which blocked every Gmail update until 2026-12-17. Returns what it did, or "".
     */
    private fun ensureKeeperAccess(adb: AdbClient): String {
        val user = android.os.Process.myUid() / 100000
        // grep reads the whole (short) report, so the package service always finishes writing it. A revoked
        // runtime permission has no "granted=" line at all, only its line under "requested permissions".
        fun report() = adb.exec("dumpsys package $KEEPER 2>/dev/null | grep -E 'Package \\[$KEEPER\\]|" +
            "POST_NOTIFICATIONS|WRITE_SECURE_SETTINGS|$COUNTS_PERMISSION'")
        fun listenerOn() = adb.exec("settings --user $user get secure enabled_notification_listeners").contains(LISTENER)
        val before = report()
        if (!before.contains("Package [$KEEPER]")) return "" // not installed
        val missing = mutableListOf<String>()
        if (!listenerOn()) {
            missing += "notification access"
            adb.exec("cmd notification allow_listener $LISTENER $user 2>&1")
        }
        for ((perm, label) in listOf("android.permission.POST_NOTIFICATIONS" to "permission to post notifications",
                "android.permission.WRITE_SECURE_SETTINGS" to "settings permission",
                COUNTS_PERMISSION to "Gmail's unread-count permission")) {
            if (before.contains(perm) && !before.contains("$perm: granted=true")) {
                missing += label
                adb.exec("pm grant --user $user $KEEPER $perm 2>&1")
            }
        }
        if (missing.isEmpty()) return ""
        val after = report()
        val stillMissing = missing.filter { label ->
            when (label) {
                "notification access" -> !listenerOn()
                "permission to post notifications" -> !after.contains("android.permission.POST_NOTIFICATIONS: granted=true")
                "settings permission" -> !after.contains("android.permission.WRITE_SECURE_SETTINGS: granted=true")
                else -> !after.contains("$COUNTS_PERMISSION: granted=true")
            }
        }
        // Let the Keeper clear its "needs attention" alert at once instead of at its next check.
        adb.exec("am broadcast --user $user -n $KEEPER/.DebugReceiver --ez healthcheck true >/dev/null 2>&1")
        val fixed = missing - stillMissing.toSet()
        return (if (fixed.isEmpty()) "" else "Gave Notification Keeper back: " + fixed.joinToString(", ") + ".") +
            (if (stillMissing.isEmpty()) "" else " Could not give it back: " + stillMissing.joinToString(", ") + ".")
    }

    /** The ghost counts Mark as read failures in a row in markread_health.json: {"failures": n, "last": "..."}. */
    private fun parseMarkreadHealth(json: String): Pair<Int, String> = try {
        if (json.isBlank()) 0 to "" else org.json.JSONObject(json).let { it.optInt("failures", 0) to it.optString("last", "") }
    } catch (e: org.json.JSONException) {
        0 to ""
    }

    /** Copies every bundled file whose fingerprint differs from the device's copy. True if any changed. */
    private fun install(ctx: Context, adb: AdbClient): Boolean {
        var changed = false
        adb.exec("mkdir -p $DIR/logs && chmod 700 $DIR")
        for (name in FILES) {
            val bytes = ctx.assets.open(name).use { it.readBytes() }
            val want = sha256(bytes)
            val have = adb.exec("sha256sum $DIR/$name 2>/dev/null").trim().substringBefore(' ')
            if (have == want) continue
            // Write a new copy beside the old one, check it, then put it in place in one step (a
            // running ghost keeps using the old copy until it is restarted).
            val mode = if (name.endsWith(".sh")) "755" else "644"
            val b64 = Base64.encodeToString(bytes, Base64.NO_WRAP)
            adb.exec(": > $DIR/.$name.b64")
            for (chunk in b64.chunked(3000)) adb.exec("echo -n '$chunk' >> $DIR/.$name.b64")
            val got = adb.exec("base64 -d $DIR/.$name.b64 > $DIR/.$name.new && chmod $mode $DIR/.$name.new && sha256sum $DIR/.$name.new")
                .trim().substringBefore(' ')
            if (got != want) throw java.io.IOException("the copy of $name did not arrive intact")
            adb.exec("mv -f $DIR/.$name.new $DIR/$name")
            changed = true
        }
        return changed
    }

    private fun sha256(b: ByteArray) =
        MessageDigest.getInstance("SHA-256").digest(b).joinToString("") { "%02x".format(it) }
}
