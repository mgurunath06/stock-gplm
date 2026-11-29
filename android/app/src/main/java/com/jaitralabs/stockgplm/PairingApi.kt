package com.jaitralabs.stockgplm

import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import java.io.IOException

class PairingApi(private val client: OkHttpClient = OkHttpClient()) {
    fun pair(payload: PairingPayload, deviceName: String, callback: (Result<String>) -> Unit) {
        val body = "{\"code\":\"${jsonEscape(payload.code)}\",\"device_name\":\"${jsonEscape(deviceName)}\"}"
            .toRequestBody("application/json; charset=utf-8".toMediaType())
        val request = Request.Builder().url(payload.api + "/api/v1/pair").post(body).build()
        client.newCall(request).enqueue(object : Callback {
            override fun onFailure(call: Call, error: IOException) = callback(Result.failure(error))

            override fun onResponse(call: Call, response: Response) {
                response.use {
                    val content = it.body?.string().orEmpty()
                    if (!it.isSuccessful) {
                        callback(Result.failure(IOException("Pairing failed (HTTP ${it.code})")))
                        return
                    }
                    val token = jsonString(content, "token")
                    callback(if (token == null) Result.failure(IOException("Pairing response has no token")) else Result.success(token))
                }
            }
        })
    }

    private fun jsonEscape(value: String): String = buildString {
        value.forEach { character ->
            append(when (character) {
                '"' -> "\\\""
                '\\' -> "\\\\"
                '\n' -> "\\n"
                '\r' -> "\\r"
                '\t' -> "\\t"
                else -> character
            })
        }
    }

    private fun jsonString(source: String, key: String): String? {
        val marker = "\"$key\""
        var index = source.indexOf(marker)
        if (index < 0) return null
        index = source.indexOf(':', index + marker.length) + 1
        while (index > 0 && index < source.length && source[index].isWhitespace()) index++
        if (index <= 0 || index >= source.length || source[index++] != '"') return null
        val out = StringBuilder()
        while (index < source.length) {
            val character = source[index++]
            if (character == '"') return out.toString()
            if (character == '\\' && index < source.length) {
                out.append(when (val escaped = source[index++]) {
                    'n' -> '\n'
                    'r' -> '\r'
                    't' -> '\t'
                    else -> escaped
                })
            } else out.append(character)
        }
        return null
    }
}
