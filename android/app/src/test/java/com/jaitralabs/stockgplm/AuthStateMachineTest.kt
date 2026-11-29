package com.jaitralabs.stockgplm

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AuthStateMachineTest {
    @Test
    fun unauthorizedResponseReturnsToPairing() {
        val state = AuthStateMachine(initiallyPaired = true)
        assertTrue(state.onHttpStatus(401))
        assertFalse(state.isPaired)
    }

    @Test
    fun otherResponsesKeepPairing() {
        val state = AuthStateMachine(initiallyPaired = true)
        assertFalse(state.onHttpStatus(500))
        assertTrue(state.isPaired)
    }
}
