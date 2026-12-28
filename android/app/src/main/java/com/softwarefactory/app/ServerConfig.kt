package com.softwarefactory.app

import org.json.JSONArray
import org.json.JSONObject

data class SavedServer(
    val url: String,
    val label: String,
    val lastRepo: String? = null,
    val demoMode: Boolean = false,
) {
    fun toJson(): JSONObject {
        return JSONObject().apply {
            put("url", url)
            put("label", label)
            if (lastRepo != null) put("lastRepo", lastRepo)
            put("demoMode", demoMode)
        }
    }

    companion object {
        fun fromJson(obj: JSONObject): SavedServer? {
            val url = obj.optString("url", "").takeIf { it.isNotBlank() } ?: return null
            val label = obj.optString("label", "").ifBlank { UrlHelper.displayHost(url) }
            val lastRepo = obj.optString("lastRepo", "").takeIf { it.isNotBlank() }
            val demoMode = obj.optBoolean("demoMode", false)
            return SavedServer(
                url = url,
                label = label,
                lastRepo = lastRepo,
                demoMode = demoMode,
            )
        }

        fun encodeList(servers: List<SavedServer>): String {
            val array = JSONArray()
            servers.forEach { array.put(it.toJson()) }
            return array.toString()
        }

        fun decodeList(raw: String?): List<SavedServer> {
            if (raw.isNullOrBlank()) return emptyList()
            return try {
                val array = JSONArray(raw)
                buildList {
                    for (i in 0 until array.length()) {
                        val item = array.optJSONObject(i)?.let { fromJson(it) }
                        if (item != null) add(item)
                    }
                }
            } catch (_: Exception) {
                emptyList()
            }
        }
    }
}
