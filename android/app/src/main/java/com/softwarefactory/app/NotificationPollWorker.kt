package com.softwarefactory.app

import android.content.Context
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import java.util.concurrent.TimeUnit

class NotificationPollWorker(
    appContext: Context,
    params: WorkerParameters,
) : Worker(appContext, params) {

    override fun doWork(): Result {
        val store = ServerStore(applicationContext)
        if (!store.notificationsEnabled) {
            return Result.success()
        }
        val serverUrl = store.activeServerUrl ?: return Result.success()
        if (!HumanAlertNotifier.hasNotificationPermission(applicationContext)) {
            return Result.success()
        }

        val lastSeenId = store.getLastNotifiedId(serverUrl)
        val fetched = NotificationApiClient.fetchUnreadSince(serverUrl, lastSeenId)
            ?: return Result.retry()

        val unseen = fetched.notifications
            .filter { !it.acknowledged && it.id > lastSeenId }
            .sortedBy { it.id }

        var maxNotifiedId = lastSeenId
        for (alert in unseen) {
            if (HumanAlertNotifier.postAlert(applicationContext, alert, serverUrl)) {
                if (alert.id > maxNotifiedId) {
                    maxNotifiedId = alert.id
                }
            }
        }
        if (maxNotifiedId > lastSeenId) {
            store.setLastNotifiedId(serverUrl, maxNotifiedId)
        }
        return Result.success()
    }

    companion object {
        private const val PERIODIC_WORK_NAME = "sf_human_needed_poll_periodic"
        private const val IMMEDIATE_WORK_NAME = "sf_human_needed_poll_now"

        fun schedule(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val request = PeriodicWorkRequestBuilder<NotificationPollWorker>(
                15,
                TimeUnit.MINUTES,
            )
                .setConstraints(constraints)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniquePeriodicWork(
                PERIODIC_WORK_NAME,
                ExistingPeriodicWorkPolicy.UPDATE,
                request,
            )
        }

        fun triggerImmediateCheck(context: Context) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val request = OneTimeWorkRequestBuilder<NotificationPollWorker>()
                .setConstraints(constraints)
                .build()
            WorkManager.getInstance(context.applicationContext).enqueueUniqueWork(
                IMMEDIATE_WORK_NAME,
                ExistingWorkPolicy.REPLACE,
                request,
            )
        }

        fun cancel(context: Context) {
            val wm = WorkManager.getInstance(context.applicationContext)
            wm.cancelUniqueWork(PERIODIC_WORK_NAME)
            wm.cancelUniqueWork(IMMEDIATE_WORK_NAME)
        }
    }
}
