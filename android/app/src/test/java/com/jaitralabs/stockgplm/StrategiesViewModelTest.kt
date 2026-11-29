package com.jaitralabs.stockgplm

import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Clock
import java.time.Instant
import java.time.ZoneOffset

class StrategiesViewModelTest {
    private val rows = listOf(
        summary("draft", "Draft", listOf("15m")),
        summary("shadow", "Shadow", listOf("15m", "1d")),
        summary("active", "Active", listOf("5m")),
    )

    @Test
    fun tabGroupingCountsAndTimeframeFiltersAreDeterministic() {
        val counts = StrategyRules.counts(rows)
        assertEquals(1, counts["Draft"])
        assertEquals(1, counts["Shadow"])
        assertEquals(0, counts["Retired"])
        assertEquals(listOf("shadow"), StrategyRules.filter(rows, "Shadow", "15m").map { it.id })
        assertEquals(listOf("shadow"), StrategyRules.filter(rows, "Shadow", "All").map { it.id })
    }

    @Test
    fun recommendationCardMappingKeepsReasonsAndPromotionGates() {
        val parsed = StrategiesViewModel().parseList(
            """{"strategies":[{"id":"promote","name":"Promote me","state":"Backtested","recommendation":{"strategy_id":"promote","badge":"Promote","target_state":"Shadow","source_stage":"Backtested","reasons":["Economic gate passes"],"evidence":{"trades":42,"average_net_r":0.18,"profit_factor":1.43,"null_test_result":true,"source_stage":"Backtested"}}}]}""",
        )
        val waiting = StrategyRules.waitingRecommendation(parsed)
        assertNotNull(waiting)
        assertEquals("Promote", waiting?.recommendation?.badge)
        assertEquals(42, waiting?.recommendation?.evidence?.trades)
        assertEquals("Economic gate passes", waiting?.recommendation?.reasons?.single())
    }

    @Test
    fun reasonsAndAlertSwitchRulesMatchOwnerContract() {
        assertFalse(StrategyRules.isReasonValid(" x "))
        assertTrue(StrategyRules.isReasonValid("yes"))
        assertThrows(IllegalArgumentException::class.java) { StrategyRules.validatedReason("no") }
        assertTrue(StrategyRules.canToggleAlerts("Active"))
        assertFalse(StrategyRules.canToggleAlerts("Shadow"))
        assertFalse(StrategyRules.canToggleAlerts("Paused"))
    }

    @Test
    fun strategyWriteUsesExistingTwoMinuteConfirmationHelperAndIdempotencyKeys() = runTest {
        val api = RecordingWriteApi()
        val helper = ConfirmationHelper(
            api,
            Clock.fixed(Instant.parse("2026-11-30T10:01:00Z"), ZoneOffset.UTC),
        )
        val action = StrategyWriteAction(
            StrategyWriteKind.STATE,
            "fixture",
            "Pause fixture",
            targetState = "Paused",
        )
        val pending = helper.request(action.path(), action.body("owner pause"), "request-key")
        helper.confirm(pending, "confirm-key")

        assertEquals("api/v1/strategies/fixture/state", api.requestPath)
        assertEquals("request-key", api.requestKey)
        assertEquals("confirm-key", api.confirmKey)
        assertEquals(1, api.confirmCalls)
    }

    private fun summary(id: String, state: String, timeframes: List<String>) = StrategySummary(
        id = id,
        name = id,
        state = state,
        timeframes = timeframes,
    )
}

private class RecordingWriteApi : WriteApi {
    var requestPath = ""
    var requestKey = ""
    var confirmKey = ""
    var confirmCalls = 0

    override suspend fun requestWrite(
        path: String,
        body: JsonObject,
        idempotencyKey: String,
    ): PendingConfirmation {
        requestPath = path
        requestKey = idempotencyKey
        return PendingConfirmation(
            confirmationId = "pending",
            action = "strategy_state",
            args = body,
            requestedBy = "phone",
            created = "2026-11-30T10:00:00Z",
            expires = "2026-11-30T10:02:00Z",
        )
    }

    override suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement {
        confirmCalls++
        confirmKey = idempotencyKey
        return buildJsonObject {}
    }
}
