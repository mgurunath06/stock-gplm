package com.jaitralabs.stockgplm

import okhttp3.Interceptor
import okhttp3.Response

class ApiAuth(
    private val tokenStore: SecureTokenStore,
    private val authState: AuthStateMachine,
    private val onUnpaired: () -> Unit,
) : Interceptor {
    override fun intercept(chain: Interceptor.Chain): Response {
        val token = tokenStore.load()
        val request = if (token == null) {
            chain.request()
        } else {
            chain.request().newBuilder()
                .header("Authorization", "Bearer $token")
                .build()
        }
        val response = chain.proceed(request)
        if (authState.onHttpStatus(response.code)) {
            tokenStore.clear()
            onUnpaired()
        }
        return response
    }
}
