package com.softwarefactory.app

import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL

sealed class ConnectionCheckResult {
    data class Success(
        val normalizedUrl: String,
        val targetRepo: String,
        val defaultBranch: String,
        val activeProfile: String,
        val demoMode: Boolean,
    ) : ConnectionCheckResult()

    data class Failure(val message: String) : ConnectionCheckResult()
}

object ServerConnectionTester {

    private const val TIMEOUT_MS = 5000

    fun check(rawUrl: String): ConnectionCheckResult {
        val normalized = UrlHelper.normalizeServerUrl(rawUrl)
            ?: return ConnectionCheckResult.Failure("Invalid server URL")

        var conn: HttpURLConnection? = null
        return try {
            val endpoint = URL(UrlHelper.overviewEndpoint(normalized))
            conn = (endpoint.openConnection() as HttpURLConnection).apply {
                requestMethod = "GET"
                connectTimeout = TIMEOUT_MS
                readTimeout = TIMEOUT_MS
                setRequestProperty("Accept", "application/json")
            }

            val code = conn.responseCode
            if (code !in 200..299) {
                return ConnectionCheckResult.Failure("Server responded with HTTP $code")
            }

            val body = BufferedReader(InputStreamReader(conn.inputStream)).use { it.readText() }
            val json = JSONObject(body)
            val repo = json.optString("target_repo", "").ifBlank { "SoftwareFactory" }
            val branch = json.optString("default_branch", "main")
            val profile = json.optString("active_profile", "local")
            val demoMode = json.optBoolean("demo_mode", false)

            ConnectionCheckResult.Success(
                normalizedUrl = normalized,
                targetRepo = repo,
                defaultBranch = branch,
                activeProfile = profile,
                demoMode = demoMode,
            )
        } catch (e: Exception) {
            val detail = e.localizedMessage?.takeIf { it.isNotBlank() } ?: e.javaClass.simpleName
            ConnectionCheckResult.Failure(detail)
        } finally {
            conn?.disconnect()
        }
    }
}
