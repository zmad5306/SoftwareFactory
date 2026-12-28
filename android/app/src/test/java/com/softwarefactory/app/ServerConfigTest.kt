package com.softwarefactory.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerConfigTest {

    @Test
    fun encodeAndDecodeList_roundTripsSavedServers() {
        val original = listOf(
            SavedServer(
                url = "http://192.168.1.50:8420",
                label = "Workstation",
                lastRepo = "zmad5306/SoftwareFactory",
                demoMode = false,
            ),
            SavedServer(
                url = "http://10.0.2.2:8420",
                label = "Emulator Demo",
                lastRepo = "acme/demo-repo",
                demoMode = true,
            ),
        )

        val encoded = SavedServer.encodeList(original)
        val decoded = SavedServer.decodeList(encoded)

        assertEquals(original, decoded)
    }

    @Test
    fun decodeList_handlesInvalidOrBlankJsonGracefully() {
        assertTrue(SavedServer.decodeList(null).isEmpty())
        assertTrue(SavedServer.decodeList("").isEmpty())
        assertTrue(SavedServer.decodeList("not-valid-json").isEmpty())
    }
}
