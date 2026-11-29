package com.jaitralabs.stockgplm

import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class HealthViewModelTest {
    private val payload = """
        {
          "readiness":{"days":[
            {"date":"2026-11-30","missing":false,"steps":{
              "SERVICE_UP":{"status":"green","green_at":"2026-11-30T08:31:00+05:30","message":"up"},
              "AUTHENTICATED":{"status":"red","needs_owner":true,"message":"token rejected"},
              "SUBSCRIBED":{"status":"amber","message":"waiting"},
              "FIRST_DATA_RECEIVED":{"status":"green","green_at":"2026-11-30T09:16:04+05:30","message":"data"}
            }},
            {"date":"2026-11-28","missing":true,"steps":{
              "SERVICE_UP":{"status":"missing"},"AUTHENTICATED":{"status":"missing"},
              "SUBSCRIBED":{"status":"missing"},"FIRST_DATA_RECEIVED":{"status":"missing"}
            }}
          ]},
          "processes":[{"name":"api","display_name":"api","state":"running","uptime_seconds":3661,"last_heartbeat_age_seconds":65}],
          "collector":{"state":"failed","heartbeat_age_seconds":125,"exit_code":78},
          "storage":{"pc":{"used_percent":81.0},"oracle":{"used_percent":91.0},"minute_files":{"missing":["A"]},"warnings":[{"level":"red","message":"disk"}]},
          "paired_devices":[{"id":"phone-1","name":"Pixel","last_seen":"2026-11-30T09:00:00Z","revoked":false}],
          "current_device_id":"phone-1"
        }
    """.trimIndent()

    @Test
    fun readinessStepsMapStatusColoursTimesAndOwnerAuthReason() {
        val state = HealthViewModel().reduce(payload)

        assertEquals(HealthTone.GREEN, state.todaySteps[0].tone)
        assertEquals("08:31:00", state.todaySteps[0].time)
        assertEquals(HealthTone.RED, state.todaySteps[1].tone)
        assertEquals("Shoonya sign-in needed", state.todaySteps[1].reason)
        assertEquals(HealthTone.AMBER, state.todaySteps[2].tone)
        assertEquals(0xFF2BD4A4, HealthTone.GREEN.colorArgb)
        assertEquals(0xFFFF6B6B, HealthTone.RED.colorArgb)
    }

    @Test
    fun missingTradingDayStaysMissingInsteadOfGreen() {
        val days = HealthViewModel().reduce(payload).readinessDays

        assertFalse(days[0].missing)
        assertEquals(HealthTone.RED, days[0].tone)
        assertTrue(days[1].missing)
        assertEquals(HealthTone.MISSING, days[1].tone)
    }

    @Test
    fun heartbeatAgeUsesCompactPhoneFormatting() {
        assertEquals("59s", HealthViewModel.formatAge(59))
        assertEquals("1m 5s", HealthViewModel.formatAge(65))
        assertEquals("1h 1m", HealthViewModel.formatAge(3661))
        assertEquals("No heartbeat", HealthViewModel.formatAge(null))
        assertEquals("1h 1m", HealthViewModel().reduce(payload).processes.single().uptime)
    }

    @Test
    fun processActionReusesConfirmationAndConfirmIdempotencyKeys() = runTest {
        val api = HealthRecordingWriteApi()
        val action = ConfirmedHealthAction(
            HealthAction(HealthActionKind.PROCESS, "engine", "restart"),
            ConfirmationHelper(api),
            requestKey = "request-key",
            tapSession = ConfirmationTapSession { "confirm-key" },
        )

        assertEquals(action.prepare(), action.prepare())
        action.confirm()
        action.confirm()

        assertEquals(listOf("request-key"), api.requestKeys)
        assertEquals(listOf("confirm-key", "confirm-key"), api.confirmKeys)
    }

    @Test
    fun apiRestartShowsReconnectUntilARefreshSucceeds() = runTest {
        val api = HealthRecordingWriteApi()
        val outcome = ConfirmedHealthAction(
            HealthAction(HealthActionKind.PROCESS, "api", "restart"),
            ConfirmationHelper(api),
        ).confirm()
        val reconnect = ApiRestartReconnectState()

        assertTrue(outcome.apiRestarting)
        reconnect.started()
        assertEquals("API restarting - reconnecting", reconnect.label)
        reconnect.attempted(false)
        assertTrue(reconnect.reconnecting)
        reconnect.attempted(true)
        assertFalse(reconnect.reconnecting)
        assertEquals(2, reconnect.attempts)
    }

    @Test
    fun revokeSelfWarnsAndCompletesPairScreenFlow() = runTest {
        val device = HealthViewModel().reduce(payload).devices.single()
        val action = HealthAction(
            HealthActionKind.REVOKE_DEVICE,
            device.id,
            displayName = device.name,
            isThisPhone = device.isThisPhone,
        )

        assertTrue(action.warning.contains("return to Pair"))
        val outcome = ConfirmedHealthAction(action, ConfirmationHelper(HealthRecordingWriteApi())).confirm()
        assertTrue(outcome.revokedThisPhone)
    }
}

private class HealthRecordingWriteApi : WriteApi {
    val requestKeys = mutableListOf<String>()
    val confirmKeys = mutableListOf<String>()

    override suspend fun requestWrite(
        path: String,
        body: JsonObject,
        idempotencyKey: String,
    ): PendingConfirmation {
        requestKeys += idempotencyKey
        return PendingConfirmation(
            confirmationId = "confirmation-1",
            action = "test",
            args = buildJsonObject {},
            requestedBy = "phone",
            created = "2099-11-30T10:00:00Z",
            expires = "2099-11-30T10:02:00Z",
        )
    }

    override suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement {
        confirmKeys += idempotencyKey
        return JsonPrimitive(true)
    }
}
