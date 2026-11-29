package com.jaitralabs.stockgplm

import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ApiAuthTest {
    @Test
    fun unauthorizedClearsTokenAndSignalsUnpairedState() {
        val tokens = FakeTokenStore("secret")
        val state = AuthStateMachine(initiallyPaired = true)
        var signalled = false
        val auth = ApiAuth(tokens, state) { signalled = true }

        auth.onResponse(401)

        assertNull(tokens.load())
        assertFalse(state.isPaired)
        assertTrue(signalled)
    }
}

private class FakeTokenStore(private var token: String?) : DeviceTokenStore {
    override fun load(): String? = token
    override fun clear() {
        token = null
    }
}
