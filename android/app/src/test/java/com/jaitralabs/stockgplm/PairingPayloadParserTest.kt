package com.jaitralabs.stockgplm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class PairingPayloadParserTest {
    @Test
    fun parsesQrPayload() {
        val payload = PairingPayloadParser.parse(
            """{"v":1,"api":"https://pc.tailnet.ts.net:8766","code":"ABCD2345","name":"Stock GPLM"}""",
        )
        assertEquals(1, payload.version)
        assertEquals("https://pc.tailnet.ts.net:8766", payload.api)
        assertEquals("ABCD2345", payload.code)
        assertEquals("Stock GPLM", payload.name)
    }

    @Test
    fun codeOnlyRequiresPcUrl() {
        assertThrows(IllegalArgumentException::class.java) {
            PairingPayloadParser.parse("ABCD2345")
        }
        assertEquals(
            "https://pc.tailnet.ts.net",
            PairingPayloadParser.parse("ABCD2345", "https://pc.tailnet.ts.net/").api,
        )
    }
}
