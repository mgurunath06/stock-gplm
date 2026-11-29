package com.jaitralabs.stockgplm

import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Clock
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneOffset

class AlertJournalViewModelTest {
    @Test
    fun filtersCoverKindStrategySymbolAndDateRange() {
        val rows = listOf(
            alert(3, "a", "signal", "RELIANCE", "owner", "2026-11-30T09:15:00+05:30"),
            alert(2, "b", "drift", "RELIANCE", "owner", "2026-11-30T09:16:00+05:30"),
            alert(1, "c", "signal", "TCS", "other", "2026-11-29T09:15:00+05:30"),
        )
        val filtered = AlertFilterRules.apply(
            rows,
            AlertFilters(AlertKind.SIGNAL, "owner", "RELIANCE", "2026-11-30", "2026-11-30"),
        )
        assertEquals(listOf("a"), filtered.map(AlertHistoryRow::id))
    }

    @Test
    fun pagingMergeDeduplicatesAndKeepsNewestFirst() {
        val first = listOf(alert(5, "five"), alert(4, "four"))
        val second = listOf(alert(4, "four"), alert(3, "three"))
        assertEquals(listOf(5L, 4L, 3L), AlertPaging.merge(first, second).map(AlertHistoryRow::seq))
    }

    @Test
    fun shadowFlagProducesMarkerAndNeverClaimsPush() {
        val parsed = AlertJournalViewModel().alerts(
            """{"alerts":[{"seq":1,"id":"shadow","kind":"signal","shadow":true,"pushed":false}],"next_cursor":null,"has_more":false}""",
        ).alerts.single()
        assertEquals("Shadow", parsed.marker)
        assertFalse(parsed.pushed)
    }

    @Test
    fun weeklySummaryUsesOnlyClosedTradesFromTheWeek() {
        val rows = listOf(
            trade("a", "2026-11-30T10:00:00+05:30", 2.0),
            trade("b", "2026-12-01T10:00:00+05:30", -1.0),
            trade("old", "2026-11-29T10:00:00+05:30", 9.0),
            JournalTrade(signalId = "open", exitTime = null, netR = null),
        )
        val result = WeeklySummaryMath.calculate(rows, LocalDate.parse("2026-11-30"))
        assertEquals(2, result.trades)
        assertEquals(1, result.wins)
        assertEquals(0.5, result.winRate!!, 0.0001)
        assertEquals(0.5, result.averageNetR!!, 0.0001)
        assertEquals(2.0, result.bestNetR!!, 0.0001)
        assertEquals(-1.0, result.worstNetR!!, 0.0001)
    }

    @Test
    fun noteFlowReusesTwoMinuteConfirmationAndIdempotencyKeys() = runTest {
        val api = JournalFakeWriteApi()
        val clock = Clock.fixed(Instant.parse("2026-11-30T10:00:30Z"), ZoneOffset.UTC)
        val controller = JournalController(ConfirmationHelper(api, clock))
        val pending = controller.requestNote("signal-1", "Owner note", "request-key")
        assertEquals("api/v1/journal/signal-1/note", api.path)
        assertEquals("Owner note", (api.body["note"] as JsonPrimitive).content)
        assertEquals("request-key", api.requestKey)
        assertEquals(90, controller.countdown(pending).remainingSeconds(clock.instant()))
        controller.confirm(pending, "confirm-key")
        assertEquals("confirm-key", api.confirmKey)
        assertTrue(api.confirmed)
    }

    private fun alert(
        seq: Long,
        id: String,
        kind: String = "signal",
        symbol: String = "RELIANCE",
        strategy: String = "owner",
        time: String = "2026-11-30T09:15:00+05:30",
    ) = AlertHistoryRow(seq, id, kind, time, symbol, strategy = strategy)

    private fun trade(id: String, exit: String, netR: Double) = JournalTrade(
        signalId = id,
        entryTime = "2026-11-30T09:15:00+05:30",
        exitTime = exit,
        netR = netR,
    )
}

private class JournalFakeWriteApi : WriteApi {
    var path = ""
    var body = JsonObject(emptyMap())
    var requestKey = ""
    var confirmKey = ""
    var confirmed = false

    override suspend fun requestWrite(path: String, body: JsonObject, idempotencyKey: String): PendingConfirmation {
        this.path = path
        this.body = body
        requestKey = idempotencyKey
        return PendingConfirmation(
            "pending", "journal_note", JsonObject(emptyMap()), "phone",
            "2026-11-30T10:00:00Z", "2026-11-30T10:02:00Z",
        )
    }

    override suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement {
        confirmed = true
        confirmKey = idempotencyKey
        return JsonObject(emptyMap())
    }
}
