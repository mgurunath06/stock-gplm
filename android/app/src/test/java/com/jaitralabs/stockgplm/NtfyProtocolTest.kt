package com.jaitralabs.stockgplm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class NtfyProtocolTest {
    @Test
    fun parsesMessageOpenAndKeepaliveLines() {
        assertEquals(NtfyStreamEvent.Open, NtfyJsonLineParser.parse("""{"event":"open"}"""))
        assertEquals(NtfyStreamEvent.Keepalive, NtfyJsonLineParser.parse("""{"event":"keepalive"}"""))
        val event = NtfyJsonLineParser.parse(
            """{"id":"m1","event":"message","topic":"gplm-alerts","title":"RELIANCE BUY 15m · EMA","message":"Entry 100 · stop 98 · target 104","tags":["signal"],"click":"https://pc/stock/RELIANCE","actions":[{"action":"view","label":"Open chart","url":"https://pc/chart"}],"extras":{"kind":"setup","signal_id":"signal-1","symbol":"RELIANCE","strategy_id":"owner-ema","strategy_version":"1"}}""",
        ) as NtfyStreamEvent.Message
        assertEquals("m1", event.value.id)
        assertEquals(setOf("signal"), event.value.tags)
        assertEquals("Open chart", event.value.actions.single().label)
        assertEquals("signal-1", event.value.extras["signal_id"])
    }

    @Test
    fun resumesFromLastIdAndDeduplicates() {
        val tracker = NtfyResumeTracker(lastMessageId = "old", deliveredIds = setOf("old"))
        assertEquals("old", tracker.sinceId())
        assertFalse(tracker.accept("old"))
        assertTrue(tracker.accept("new"))
        assertFalse(tracker.accept("new"))
        assertEquals("new", tracker.sinceId())
    }

    @Test
    fun backoffDoublesAndCapsAtSixtySeconds() {
        assertEquals(listOf(1_000L, 2_000L, 4_000L, 8_000L, 16_000L, 32_000L, 60_000L),
            (0..6).map(NtfyBackoff::delayMillis))
        assertEquals(60_000L, NtfyBackoff.delayMillis(20))
    }

    @Test
    fun mapsAllNotificationChannels() {
        fun message(topic: String, vararg tags: String) = NtfyMessage(
            "id", topic, "title", "body", tags.toSet(), null, emptyList(),
        )
        assertEquals(GplmNotificationChannel.SIGNALS, NtfyChannelMapper.map(message("gplm-alerts", "signal")))
        assertEquals(GplmNotificationChannel.DRIFT, NtfyChannelMapper.map(message("gplm-system", "drift")))
        assertEquals(GplmNotificationChannel.PC_SYSTEM, NtfyChannelMapper.map(message("gplm-system", "pc-silent")))
        assertEquals(GplmNotificationChannel.MORNING_READY, NtfyChannelMapper.map(message("gplm-system", "morning")))
    }

    @Test
    fun buildsSignalPresentationAndDeepLink() {
        val message = NtfyMessage(
            "id", "gplm-alerts", "SBIN SELL 5m · Owner EMA", "Entry 812 · stop 818 · target 800",
            setOf("signal"), null, emptyList(),
        )
        val signal = requireNotNull(SignalNotificationParser.parse(message))
        assertEquals("SBIN", signal.symbol)
        assertEquals("SHORT", signal.side)
        assertEquals("↓", signal.arrow)
        assertEquals("Entry 812 · stop 818 · target 800", signal.levels)
        assertEquals("stockgplm://stock/SBIN", StockDeepLink.build(signal.symbol))
    }
}
