package com.softwarefactory.app

import java.net.URI
import java.util.Locale

object UrlHelper {

    fun normalizeServerUrl(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return null

        val withScheme = if (
            trimmed.startsWith("http://", ignoreCase = true) ||
            trimmed.startsWith("https://", ignoreCase = true)
        ) {
            trimmed
        } else if (trimmed.contains("://")) {
            // Unsupported scheme (e.g. javascript:, file:, ftp:)
            return null
        } else {
            "http://$trimmed"
        }

        val uri = try {
            URI(withScheme)
        } catch (_: Exception) {
            return null
        }

        val scheme = uri.scheme?.lowercase(Locale.US) ?: return null
        if (scheme != "http" && scheme != "https") return null

        val host = uri.host?.takeIf { it.isNotBlank() } ?: return null
        val portPart = if (uri.port != -1) ":${uri.port}" else ""
        val cleanPath = (uri.rawPath ?: "").trimEnd('/')

        return "$scheme://$host$portPart$cleanPath"
    }

    fun overviewEndpoint(normalizedServerUrl: String): String {
        return "${normalizedServerUrl.trimEnd('/')}/api/overview"
    }

    fun isSameServerOrigin(targetUrl: String, serverUrl: String): Boolean {
        val target = parseOrigin(targetUrl) ?: return false
        val server = parseOrigin(serverUrl) ?: return false
        return target == server
    }

    fun displayHost(serverUrl: String): String {
        val normalized = normalizeServerUrl(serverUrl) ?: return serverUrl
        return normalized
            .removePrefix("https://")
            .removePrefix("http://")
    }

    private data class Origin(val scheme: String, val host: String, val port: Int)

    private fun parseOrigin(url: String): Origin? {
        val uri = try {
            URI(url)
        } catch (_: Exception) {
            return null
        }
        val scheme = uri.scheme?.lowercase(Locale.US) ?: return null
        if (scheme != "http" && scheme != "https") return null
        val host = uri.host?.lowercase(Locale.US)?.takeIf { it.isNotBlank() } ?: return null
        val port = when {
            uri.port != -1 -> uri.port
            scheme == "https" -> 443
            else -> 80
        }
        return Origin(scheme, host, port)
    }
}
