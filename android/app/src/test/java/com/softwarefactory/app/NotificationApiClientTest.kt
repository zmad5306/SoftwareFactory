package com.softwarefactory.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NotificationApiClientTest {

    @Test
    fun buildUnreadUrl_normalizesTrailingSlashAndParams() {
        val url = NotificationApiClient.buildUnreadUrl("http://192.168.1.50:8420/", sinceId = 12L)
        assertEquals(
            "http://192.168.1.50:8420/api/notifications?unread_only=true&since_id=12&scope=all&limit=20",
            url,
        )
    }

    @Test
    fun buildUnreadUrl_clampsNegativeSinceIdToZero() {
        val url = NotificationApiClient.buildUnreadUrl("https://factory.example.com", sinceId = -5L)
        assertTrue(url.contains("since_id=0"))
    }

    @Test
    fun buildAckUrl_formatsEndpoint() {
        assertEquals(
            "http://10.0.2.2:8420/api/notifications/42/ack",
            NotificationApiClient.buildAckUrl("http://10.0.2.2:8420/", 42L),
        )
    }

    @Test
    fun parseNotificationsPayload_parsesAlertsAndHandlesNullIssueNumber() {
        val raw = """
            {
              "unread_count": 2,
              "latest_id": 19,
              "notifications": [
                {
                  "id": 19,
                  "kind": "needs_human",
                  "severity": "urgent",
                  "target_repo": "acme/payments",
                  "issue_number": 9,
                  "title": "Human needed: #9 Fix HMAC verifier",
                  "message": "[acme/payments] Missing test fixture",
                  "acknowledged": false,
                  "created_at": "2026-12-29T08:00:00Z"
                },
                {
                  "id": 18,
                  "kind": "run_error",
                  "severity": "urgent",
                  "target_repo": "acme/payments",
                  "issue_number": null,
                  "title": "",
                  "message": "",
                  "acknowledged": true,
                  "created_at": "2026-12-29T07:55:00Z"
                }
              ]
            }
        """.trimIndent()

        val result = NotificationApiClient.parseNotificationsPayload(raw)
        assertEquals(2, result.unreadCount)
        assertEquals(19L, result.latestId)
        assertEquals(2, result.notifications.size)

        val first = result.notifications[0]
        assertEquals(19L, first.id)
        assertEquals("needs_human", first.kind)
        assertEquals("acme/payments", first.targetRepo)
        assertEquals(9, first.issueNumber)
        assertEquals("Human needed: #9 Fix HMAC verifier", first.title)
        assertFalse(first.acknowledged)

        val second = result.notifications[1]
        assertEquals(18L, second.id)
        assertNull(second.issueNumber)
        assertTrue(second.title.isNotBlank())
        assertTrue(second.message.isNotBlank())
        assertTrue(second.acknowledged)
    }
}
