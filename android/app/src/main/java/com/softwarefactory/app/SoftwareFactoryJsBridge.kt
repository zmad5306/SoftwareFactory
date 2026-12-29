package com.softwarefactory.app

import android.os.Handler
import android.os.Looper
import android.webkit.JavascriptInterface

class SoftwareFactoryJsBridge(
    private val appVersion: String,
    private val onThemeChangedCallback: (isDark: Boolean) -> Unit,
    private val onOpenServerSettingsCallback: () -> Unit,
    private val onSwipeRefreshToggleCallback: (enabled: Boolean) -> Unit,
    private val onBridgeReadyCallback: () -> Unit,
    private val onNotifyHumanNeededCallback: (
        id: Long,
        title: String,
        message: String,
        issueNumber: Int?,
        targetRepo: String,
        kind: String,
    ) -> Unit,
    private val onRequestNotificationPermissionCallback: () -> Unit,
    private val getNotificationStatusProvider: () -> String,
) {
    private val mainHandler = Handler(Looper.getMainLooper())

    @JavascriptInterface
    fun onThemeChanged(theme: String?) {
        val isDark = theme.equals("dark", ignoreCase = true)
        mainHandler.post { onThemeChangedCallback(isDark) }
    }

    @JavascriptInterface
    fun openServerSettings() {
        mainHandler.post { onOpenServerSettingsCallback() }
    }

    @JavascriptInterface
    fun setSwipeRefreshEnabled(enabled: Boolean) {
        mainHandler.post { onSwipeRefreshToggleCallback(enabled) }
    }

    @JavascriptInterface
    fun getAppVersion(): String = appVersion

    @JavascriptInterface
    fun onBridgeReady() {
        mainHandler.post { onBridgeReadyCallback() }
    }

    @JavascriptInterface
    fun notifyHumanNeeded(
        id: Long,
        title: String?,
        message: String?,
        issueNumber: Int,
        targetRepo: String?,
        kind: String?,
    ) {
        val resolvedIssue = if (issueNumber > 0) issueNumber else null
        mainHandler.post {
            onNotifyHumanNeededCallback(
                id,
                title.orEmpty().ifBlank { "SoftwareFactory needs a human" },
                message.orEmpty().ifBlank { "Tap to inspect in SoftwareFactory." },
                resolvedIssue,
                targetRepo.orEmpty(),
                kind.orEmpty().ifBlank { "needs_human" },
            )
        }
    }

    @JavascriptInterface
    fun requestNotificationPermission() {
        mainHandler.post { onRequestNotificationPermissionCallback() }
    }

    @JavascriptInterface
    fun getNotificationStatus(): String = getNotificationStatusProvider()
}
