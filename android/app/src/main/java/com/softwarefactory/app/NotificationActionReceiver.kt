package com.softwarefactory.app

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationManagerCompat
import java.util.concurrent.Executors

class NotificationActionReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_MARK_READ) return
        val serverUrl = intent.getStringExtra(HumanAlertNotifier.EXTRA_SERVER_URL) ?: return
        val notificationId = intent.getLongExtra(HumanAlertNotifier.EXTRA_NOTIFICATION_ID, -1L)
        val androidNotifId = intent.getIntExtra(EXTRA_ANDROID_NOTIF_ID, -1)

        if (androidNotifId > 0) {
            NotificationManagerCompat.from(context).cancel(androidNotifId)
        }
        if (notificationId <= 0L) return

        val pendingResult = goAsync()
        executor.execute {
            try {
                NotificationApiClient.acknowledgeNotification(serverUrl, notificationId)
            } finally {
                pendingResult.finish()
            }
        }
    }

    companion object {
        const val ACTION_MARK_READ = "com.softwarefactory.app.ACTION_MARK_READ"
        const val EXTRA_ANDROID_NOTIF_ID = "sf_android_notif_id"
        private val executor = Executors.newSingleThreadExecutor()
    }
}
