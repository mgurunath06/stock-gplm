package com.jaitralabs.stockgplm

import okhttp3.Interceptor
import okhttp3.Response

interface DeviceTokenStore {
    fun load(): String?
    fun clear()
}

class ApiAuth(
    private val tokenStore: DeviceTokenStore,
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
        onResponse(response.code)
        return response
    }

    fun onResponse(status: Int) {
        if (authState.onHttpStatus(status)) {
            tokenStore.clear()
            onUnpaired()
        }
    }
}
