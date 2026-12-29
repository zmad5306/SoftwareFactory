package com.softwarefactory.app

import android.content.Context
import android.content.SharedPreferences

class ServerStore(context: Context) {

    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var activeServerUrl: String?
        get() = prefs.getString(KEY_ACTIVE_URL, null)?.takeIf { it.isNotBlank() }
        set(value) {
            prefs.edit().putString(KEY_ACTIVE_URL, value).apply()
        }

    var keepScreenAwake: Boolean
        get() = prefs.getBoolean(KEY_KEEP_AWAKE, false)
        set(value) {
            prefs.edit().putBoolean(KEY_KEEP_AWAKE, value).apply()
        }

    var pullToRefreshEnabled: Boolean
        get() = prefs.getBoolean(KEY_PULL_TO_REFRESH, true)
        set(value) {
            prefs.edit().putBoolean(KEY_PULL_TO_REFRESH, value).apply()
        }

    var notificationsEnabled: Boolean
        get() = prefs.getBoolean(KEY_NOTIFICATIONS_ENABLED, true)
        set(value) {
            prefs.edit().putBoolean(KEY_NOTIFICATIONS_ENABLED, value).apply()
        }

    fun getLastNotifiedId(serverUrl: String): Long {
        val key = lastNotifiedKey(serverUrl)
        return prefs.getLong(key, 0L)
    }

    fun setLastNotifiedId(serverUrl: String, id: Long) {
        val key = lastNotifiedKey(serverUrl)
        val current = prefs.getLong(key, 0L)
        if (id > current) {
            prefs.edit().putLong(key, id).apply()
        }
    }

    private fun lastNotifiedKey(serverUrl: String): String {
        val normalized = UrlHelper.normalizeServerUrl(serverUrl) ?: serverUrl.trim().lowercase()
        return "${KEY_LAST_NOTIFIED_PREFIX}${normalized.lowercase()}"
    }

    fun getSavedServers(): List<SavedServer> {
        return SavedServer.decodeList(prefs.getString(KEY_SAVED_SERVERS, null))
    }

    fun upsertServer(
        url: String,
        label: String? = null,
        lastRepo: String? = null,
        demoMode: Boolean? = null,
    ): SavedServer {
        val normalized = UrlHelper.normalizeServerUrl(url) ?: url.trim()
        val current = getSavedServers().toMutableList()
        val existing = current.firstOrNull { it.url.equals(normalized, ignoreCase = true) }
        current.removeAll { it.url.equals(normalized, ignoreCase = true) }

        val resolvedLabel = label?.trim()?.takeIf { it.isNotEmpty() }
            ?: existing?.label
            ?: UrlHelper.displayHost(normalized)

        val updated = SavedServer(
            url = normalized,
            label = resolvedLabel,
            lastRepo = lastRepo ?: existing?.lastRepo,
            demoMode = demoMode ?: existing?.demoMode ?: false,
        )
        current.add(0, updated)
        val trimmed = current.take(MAX_SAVED_SERVERS)

        prefs.edit()
            .putString(KEY_SAVED_SERVERS, SavedServer.encodeList(trimmed))
            .putString(KEY_ACTIVE_URL, normalized)
            .apply()

        return updated
    }

    fun removeServer(url: String) {
        val remaining = getSavedServers().filterNot { it.url.equals(url, ignoreCase = true) }
        val editor = prefs.edit().putString(KEY_SAVED_SERVERS, SavedServer.encodeList(remaining))
        if (activeServerUrl.equals(url, ignoreCase = true)) {
            editor.putString(KEY_ACTIVE_URL, remaining.firstOrNull()?.url)
        }
        editor.apply()
    }

    companion object {
        private const val PREFS_NAME = "software_factory_prefs"
        private const val KEY_ACTIVE_URL = "active_server_url"
        private const val KEY_SAVED_SERVERS = "saved_servers_json"
        private const val KEY_KEEP_AWAKE = "keep_screen_awake"
        private const val KEY_PULL_TO_REFRESH = "pull_to_refresh"
        private const val KEY_NOTIFICATIONS_ENABLED = "notifications_enabled"
        private const val KEY_LAST_NOTIFIED_PREFIX = "last_notified_id_"
        private const val MAX_SAVED_SERVERS = 10
    }
}
