package com.jaitralabs.stockgplm

import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test
import java.time.Clock
import java.time.Instant
import java.time.ZoneOffset

class ConfirmationHelperTest {
    @Test
    fun expiredConfirmationIsRefusedWithoutCallingApi() = runTest {
        val api = FakeWriteApi()
        val helper = ConfirmationHelper(
            api,
            Clock.fixed(Instant.parse("2026-11-30T10:02:00Z"), ZoneOffset.UTC),
        )
        val pending = PendingConfirmation(
            confirmationId = "confirmation-1",
            action = "strategy_state",
            args = buildJsonObject {},
            requestedBy = "phone",
            created = "2026-11-30T10:00:00Z",
            expires = "2026-11-30T10:05:00Z",
        )

        assertThrows(ConfirmationExpiredException::class.java) {
            helper.ensureConfirmable(pending)
        }
        assertEquals(0, api.confirmCalls)
    }
}

private class FakeWriteApi : WriteApi {
    var confirmCalls = 0

    override suspend fun requestWrite(
        path: String,
        body: JsonObject,
        idempotencyKey: String,
    ): PendingConfirmation = error("not used")

    override suspend fun confirm(confirmationId: String, idempotencyKey: String): JsonElement {
        confirmCalls++
        error("not used")
    }
}
