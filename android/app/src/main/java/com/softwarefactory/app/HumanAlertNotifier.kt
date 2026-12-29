package com.softwarefactory.app

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat

object HumanAlertNotifier {

    const val CHANNEL_ID = "needs_human_alerts"
    const val EXTRA_SERVER_URL = "sf_server_url"
    const val EXTRA_ISSUE_NUMBER = "sf_issue_number"
    const val EXTRA_TARGET_REPO = "sf_target_repo"
    const val EXTRA_NOTIFICATION_ID = "sf_notification_id"

    fun ensureChannel(context: Context) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            ?: return
        if (manager.getNotificationChannel(CHANNEL_ID) != null) return

        val channel = NotificationChannel(
            CHANNEL_ID,
            context.getString(R.string.notif_channel_name),
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = context.getString(R.string.notif_channel_description)
            enableVibration(true)
            enableLights(true)
            lightColor = Color.parseColor("#DC2626")
            lockscreenVisibility = NotificationCompat.VISIBILITY_PUBLIC
            setShowBadge(true)
        }
        manager.createNotificationChannel(channel)
    }

    fun hasNotificationPermission(context: Context): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
            return NotificationManagerCompat.from(context).areNotificationsEnabled()
        }
        return ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.POST_NOTIFICATIONS,
        ) == PackageManager.PERMISSION_GRANTED
    }

    fun androidNotificationId(alertId: Long): Int {
        return (10_000 + (alertId % 50_000)).toInt()
    }

    fun postAlert(
        context: Context,
        alert: HumanAlertNotification,
        serverUrl: String,
    ): Boolean {
        ensureChannel(context)
        if (!hasNotificationPermission(context)) {
            return false
        }

        val notifId = androidNotificationId(alert.id)
        val openIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_SERVER_URL, serverUrl)
            putExtra(EXTRA_NOTIFICATION_ID, alert.id)
            putExtra(EXTRA_TARGET_REPO, alert.targetRepo)
            if (alert.issueNumber != null) {
                putExtra(EXTRA_ISSUE_NUMBER, alert.issueNumber)
            }
        }
        val contentPendingIntent = PendingIntent.getActivity(
            context,
            notifId,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val ackIntent = Intent(context, NotificationActionReceiver::class.java).apply {
            action = NotificationActionReceiver.ACTION_MARK_READ
            putExtra(EXTRA_SERVER_URL, serverUrl)
            putExtra(EXTRA_NOTIFICATION_ID, alert.id)
            putExtra(NotificationActionReceiver.EXTRA_ANDROID_NOTIF_ID, notifId)
        }
        val ackPendingIntent = PendingIntent.getBroadcast(
            context,
            notifId + 100_000,
            ackIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val subText = buildList {
            if (alert.targetRepo.isNotBlank()) add(alert.targetRepo)
            if (alert.issueNumber != null) add("#${alert.issueNumber}")
        }.joinToString(" · ")

        val builder = NotificationCompat.Builder(context, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_notifications)
            .setColor(Color.parseColor("#DC2626"))
            .setContentTitle(alert.title)
            .setContentText(alert.message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(alert.message))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setAutoCancel(true)
            .setContentIntent(contentPendingIntent)
            .addAction(0, context.getString(R.string.notif_action_mark_read), ackPendingIntent)

        if (subText.isNotBlank()) {
            builder.setSubText(subText)
        }

        return try {
            NotificationManagerCompat.from(context).notify(notifId, builder.build())
            true
        } catch (_: SecurityException) {
            false
        }
    }
}
