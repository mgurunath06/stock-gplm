package com.jaitralabs.stockgplm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class AcceptanceChecklistTest {
    @Test
    fun everyGateFourRequirementIsPresent() {
        val ids = AcceptanceChecklist.checks.map { it.id }.toSet()

        assertTrue(ids.containsAll(setOf(
            "install", "pair", "ntfy-test",
            "today-mobile", "stocks-mobile", "stock-mobile", "strategies-mobile",
            "health-mobile", "alerts-mobile", "journal-mobile", "alert-latency",
            "action-open-chart", "action-snooze", "action-taken",
            "action-keep-paused", "action-resume", "battery-saver", "phone-restart",
            "killed-app", "offline-cache", "revoke-pc", "revoke-phone", "pc-silent",
            "two-trading-days",
        )))
        assertEquals(ids.size, AcceptanceChecklist.checks.size)
    }

    @Test
    fun passFailNoteAndTimeReplaceTheStateForOneCheck() {
        val model = AcceptanceChecklistModel()
        val firstTime = Instant.parse("2026-11-30T09:16:00Z")
        val secondTime = Instant.parse("2026-11-30T09:17:00Z")

        model.record("install", AcceptanceStatus.FAIL, "release key missing", firstTime)
        val updated = model.record("install", AcceptanceStatus.PASS, "debug installed", secondTime)

        assertEquals(AcceptanceStatus.PASS, updated.status)
        assertEquals("debug installed", updated.note)
        assertEquals(secondTime, updated.recordedAt)
        assertEquals(1, model.allResults().size)
    }

    @Test
    fun latencyUsesCandleCloseAndSixtySecondThreshold() {
        val close = Instant.parse("2026-11-30T03:45:00Z")
        assertEquals(60_000L, AcceptanceLatency.calculateMillis(close, close.plusSeconds(60)))
        assertTrue(AcceptanceLatency.passes(60_000L))
        assertFalse(AcceptanceLatency.passes(60_001L))
        assertFalse(AcceptanceLatency.passes(-1L))

        val model = AcceptanceChecklistModel()
        assertEquals(AcceptanceStatus.PASS, model.recordLatency(close, close.plusSeconds(59)).status)
        assertEquals(AcceptanceStatus.FAIL, model.recordLatency(close, close.plusSeconds(61)).status)
    }

    @Test
    fun timestampParserAndReportContainRecordedEvidence() {
        val close = Instant.parse("2026-11-30T09:15:00+05:30")
        assertEquals(
            close,
            CandleCloseTimestampParser.parse("Acceptance test; candle close: 2026-11-30T09:15:00+05:30"),
        )
        val model = AcceptanceChecklistModel()
        model.recordLatency(close, close.plusSeconds(42))
        model.record("install", AcceptanceStatus.PASS, "release installed", close.plusSeconds(5))

        val report = model.report(close.plusSeconds(50))

        assertTrue(report.contains("Gate 4: PENDING"))
        assertTrue(report.contains("Latency threshold: 60 seconds"))
        assertTrue(report.contains("42000 ms"))
        assertTrue(report.contains("release installed"))
        assertTrue(report.contains("Recorded:"))
    }
}
