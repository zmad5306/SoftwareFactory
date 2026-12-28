package com.softwarefactory.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UrlHelperTest {

    @Test
    fun normalizeServerUrl_addsHttpSchemeAndStripsTrailingSlash() {
        assertEquals("http://192.168.1.50:8420", UrlHelper.normalizeServerUrl("192.168.1.50:8420/"))
        assertEquals("http://10.0.2.2:8420", UrlHelper.normalizeServerUrl("  10.0.2.2:8420  "))
        assertEquals(
            "https://factory.example.com/subpath",
            UrlHelper.normalizeServerUrl("https://factory.example.com/subpath///"),
        )
    }

    @Test
    fun normalizeServerUrl_rejectsBlankAndUnsafeSchemes() {
        assertNull(UrlHelper.normalizeServerUrl(""))
        assertNull(UrlHelper.normalizeServerUrl("   "))
        assertNull(UrlHelper.normalizeServerUrl("javascript:alert(1)"))
        assertNull(UrlHelper.normalizeServerUrl("file:///etc/passwd"))
        assertNull(UrlHelper.normalizeServerUrl("http://"))
    }

    @Test
    fun isSameServerOrigin_matchesHostSchemeAndDefaultPorts() {
        assertTrue(
            UrlHelper.isSameServerOrigin(
                "http://192.168.1.50:8420/api/overview",
                "http://192.168.1.50:8420",
            ),
        )
        assertTrue(
            UrlHelper.isSameServerOrigin(
                "https://factory.example.com:443/runs",
                "https://factory.example.com",
            ),
        )
        assertFalse(
            UrlHelper.isSameServerOrigin(
                "https://github.com/zmad5306/SoftwareFactory/pull/7",
                "http://192.168.1.50:8420",
            ),
        )
        assertFalse(
            UrlHelper.isSameServerOrigin(
                "http://192.168.1.50:9000/",
                "http://192.168.1.50:8420",
            ),
        )
    }

    @Test
    fun overviewEndpoint_appendsPathCleanly() {
        assertEquals(
            "http://10.0.2.2:8420/api/overview",
            UrlHelper.overviewEndpoint("http://10.0.2.2:8420"),
        )
        assertEquals(
            "https://factory.example.com/sf/api/overview",
            UrlHelper.overviewEndpoint("https://factory.example.com/sf/"),
        )
    }

    @Test
    fun displayHost_removesScheme() {
        assertEquals("192.168.1.50:8420", UrlHelper.displayHost("http://192.168.1.50:8420/"))
        assertEquals("factory.example.com", UrlHelper.displayHost("https://factory.example.com"))
    }
}
