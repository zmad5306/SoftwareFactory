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
}
