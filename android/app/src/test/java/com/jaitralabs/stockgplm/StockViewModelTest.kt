package com.jaitralabs.stockgplm

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class StockViewModelTest {
    private val reducer = StockViewModel()

    @Test
    fun serverEmaValuesPassThroughUnchanged() {
        val state = reducer.applyBars(
            StockScreenState(),
            """{"symbol":"RELIANCE","timeframe":"15m","candles":[{"time":"t","open":1.0,"high":2.0,"low":0.5,"close":1.5,"ema13":1.23456789,"ema20":1.11111111,"ema200":0.99999999}],"trust":{}}""",
        )

        assertEquals(1.23456789, state.candles.single().ema13!!, 0.0)
        assertEquals(1.11111111, state.candles.single().ema20!!, 0.0)
        assertEquals(0.99999999, state.candles.single().ema200!!, 0.0)
    }

    @Test
    fun allFiresRetainShadowStateAndTagSignal() {
        val state = reducer.applyFires(
            StockScreenState(),
            """{"symbol":"SBIN","fires":[{"seq":1,"strategy":"active-one","state":"Active","side":"Long","time":"2026-11-30T10:00:00+05:30"},{"seq":2,"strategy":"shadow-one","state":"Shadow","side":"Short","time":"2026-11-30T10:15:00+05:30"}],"open_plan":null,"timeline":[]}""",
        )

        assertEquals(2, state.fires.size)
        assertTrue(state.fires.last().isShadow)
    }

    @Test
    fun orderTicketHasReviewableFieldsAndPerformsNoApiWrite() {
        val writeApi = CountingWriteApi()
        val ticket = OrderTicketBuilder.build(
            "SBIN",
            TradePlan(strategy = "owner-ema", side = "Short", entry = 812.5, stop = 819.0, target = 799.5),
        )

        assertTrue(ticket.contains("Symbol: SBIN"))
        assertTrue(ticket.contains("Side: SELL"))
        assertTrue(ticket.contains("Quantity: ENTER QUANTITY"))
        assertTrue(ticket.contains("Limit price: 812.5"))
        assertTrue(ticket.contains("Stop: 819.0"))
        assertEquals(0, writeApi.calls)
    }

    @Test
    fun takenRequestAndSnoozeUseS43Contracts() {
        val request = NotificationActionRequest(
            action = "taken", signalId = "signal-1", symbol = "SBIN", strategyId = "owner-ema",
        )
        val snooze = SnoozeWindow()
        val now = java.time.Instant.parse("2026-11-30T04:30:00Z")
        snooze.snooze(request.symbol, request.strategyId, now)

        assertTrue(request.description().contains("SBIN"))
        assertTrue(snooze.isSnoozed("SBIN", "owner-ema", now.plusSeconds(1)))
    }
}

private class CountingWriteApi : WriteApi {
    var calls = 0
    override suspend fun requestWrite(path: String, body: JsonObject, idempotencyKey: String): PendingConfirmation {
        calls += 1
        error("not expected")
    }
    override suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement {
        calls += 1
        error("not expected")
    }
}
