package com.softwarefactory.app

import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL

data class HumanAlertNotification(
    val id: Long,
    val kind: String,
    val severity: String,
    val targetRepo: String,
    val issueNumber: Int?,
    val title: String,
    val message: String,
    val acknowledged: Boolean,
    val createdAt: String,
)

data class NotificationsFetchResult(
    val notifications: List<HumanAlertNotification>,
    val unreadCount: Int,
    val latestId: Long,
)

object NotificationApiClient {

    private const val CONNECT_TIMEOUT_MS = 5_000
    private const val READ_TIMEOUT_MS = 8_000

    fun buildUnreadUrl(serverUrl: String, sinceId: Long, limit: Int = 20): String {
        val base = serverUrl.trim().trimEnd('/')
        return "$base/api/notifications?unread_only=true&since_id=${sinceId.coerceAtLeast(0)}&scope=all&limit=$limit"
    }

    fun buildAckUrl(serverUrl: String, notificationId: Long): String {
        val base = serverUrl.trim().trimEnd('/')
        return "$base/api/notifications/$notificationId/ack"
    }

    fun parseNotificationsPayload(rawJson: String): NotificationsFetchResult {
        val root = JSONObject(rawJson)
        val arr = root.optJSONArray("notifications")
        val items = mutableListOf<HumanAlertNotification>()
        if (arr != null) {
            for (i in 0 until arr.length()) {
                val obj = arr.optJSONObject(i) ?: continue
                val id = obj.optLong("id", 0L)
                if (id <= 0L) continue
                val issueNum = if (obj.isNull("issue_number")) {
                    null
                } else {
                    val parsed = obj.optInt("issue_number", -1)
                    if (parsed > 0) parsed else null
                }
                val title = obj.optString("title").ifBlank {
                    if (issueNum != null) "Human needed: Issue #$issueNum" else "SoftwareFactory needs a human"
                }
                val message = obj.optString("message").ifBlank { "Tap to inspect in SoftwareFactory." }
                items.add(
                    HumanAlertNotification(
                        id = id,
                        kind = obj.optString("kind", "needs_human"),
                        severity = obj.optString("severity", "urgent"),
                        targetRepo = obj.optString("target_repo", ""),
                        issueNumber = issueNum,
                        title = title,
                        message = message,
                        acknowledged = obj.optBoolean("acknowledged", false),
                        createdAt = obj.optString("created_at", ""),
                    ),
                )
            }
        }
        val unreadCount = root.optInt("unread_count", items.count { !it.acknowledged })
        val latestId = root.optLong("latest_id", items.maxOfOrNull { it.id } ?: 0L)
        return NotificationsFetchResult(
            notifications = items,
            unreadCount = unreadCount,
            latestId = latestId,
        )
    }

    fun fetchUnreadSince(serverUrl: String, sinceId: Long): NotificationsFetchResult? {
        val endpoint = buildUnreadUrl(serverUrl, sinceId)
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                setRequestProperty("Accept", "application/json")
            }
            if (conn.responseCode !in 200..299) {
                return null
            }
            val body = BufferedReader(InputStreamReader(conn.inputStream)).use { it.readText() }
            parseNotificationsPayload(body)
        } catch (_: Exception) {
            null
        } finally {
            conn?.disconnect()
        }
    }

    fun acknowledgeNotification(serverUrl: String, notificationId: Long): Boolean {
        if (notificationId <= 0L) return false
        val endpoint = buildAckUrl(serverUrl, notificationId)
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(endpoint).openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                doOutput = true
                setRequestProperty("Accept", "application/json")
                setRequestProperty("Content-Type", "application/json")
            }
            conn.outputStream.use { it.write("{}".toByteArray(Charsets.UTF_8)) }
            conn.responseCode in 200..299
        } catch (_: Exception) {
            false
        } finally {
            conn?.disconnect()
        }
    }
}
