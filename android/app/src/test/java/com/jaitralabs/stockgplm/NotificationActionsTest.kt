package com.jaitralabs.stockgplm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class NotificationActionsTest {
    @Test
    fun mapsActionsForEveryNotificationKind() {
        fun message(topic: String, kind: String, tags: Set<String> = emptySet()) = NtfyMessage(
            id = "id", topic = topic, title = "title", message = "body", tags = tags,
            click = null, actions = emptyList(), extras = mapOf("kind" to kind),
        )
        assertEquals(
            listOf(
                PhoneNotificationAction.OPEN_CHART,
                PhoneNotificationAction.SNOOZE,
                PhoneNotificationAction.TAKEN,
            ),
            NotificationActionMapper.actions(message("gplm-alerts", "setup")),
        )
        assertEquals(
            listOf(PhoneNotificationAction.KEEP_PAUSED, PhoneNotificationAction.RESUME),
            NotificationActionMapper.actions(message("gplm-system", "drift_recovery", setOf("drift"))),
        )
        assertEquals(
            listOf(PhoneNotificationAction.OPEN_HEALTH),
            NotificationActionMapper.actions(message("gplm-system", "pc_silent", setOf("pc-silent"))),
        )
        assertEquals(
            listOf(PhoneNotificationAction.OPEN_HEALTH),
            NotificationActionMapper.actions(message("gplm-system", "morning_ready", setOf("morning"))),
        )
    }

    @Test
    fun snoozeIsThirtyMinutesAndScopedToSymbolAndStrategy() {
        val start = Instant.parse("2026-11-30T10:00:00Z")
        val snoozes = SnoozeWindow()
        snoozes.snooze("SBIN", "owner-ema", start)

        assertTrue(snoozes.isSnoozed("sbin", "owner-ema", start.plusSeconds(1_799)))
        assertFalse(snoozes.isSnoozed("SBIN", "other", start.plusSeconds(1)))
        assertFalse(snoozes.isSnoozed("RELIANCE", "owner-ema", start.plusSeconds(1)))
        assertFalse(snoozes.isSnoozed("SBIN", "owner-ema", start.plusSeconds(1_800)))
    }

    @Test
    fun countdownUsesEarlierOfServerExpiryAndTwoMinutes() {
        val created = Instant.parse("2026-11-30T10:00:00Z")
        val countdown = ConfirmationCountdown(created, Instant.parse("2026-11-30T10:05:00Z"))

        assertEquals(120, countdown.remainingSeconds(created))
        assertFalse(countdown.isExpired(created.plusSeconds(119)))
        assertTrue(countdown.isExpired(created.plusSeconds(120)))
    }

    @Test
    fun doubleTapReusesOneIdempotencyKey() {
        val session = ConfirmationTapSession { "confirm-key" }
        assertEquals("confirm-key", session.idempotencyKey())
        assertEquals(session.idempotencyKey(), session.idempotencyKey())
    }
}
