package com.jaitralabs.stockgplm

import android.content.Context

class PairedPcStore(context: Context) {
    private val preferences = context.getSharedPreferences("paired_pc_metadata", Context.MODE_PRIVATE)

    fun saveApi(api: String) {
        preferences.edit().putString("api_base_url", api).apply()
    }

    fun api(): String? = preferences.getString("api_base_url", null)

    fun clear() {
        preferences.edit().clear().apply()
    }
}
