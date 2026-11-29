package com.jaitralabs.stockgplm

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

data class NtfyConfig(val serverUrl: String, val readerToken: String)

class NtfySettingsStore(private val context: Context) {
    companion object {
        const val DEFAULT_SERVER = "https://130-210-5-183.sslip.io"
        private const val KEY_ALIAS = "stock_gplm_ntfy_reader_token"
        private const val TOKEN_FILE = "ntfy_reader_token.enc"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
    }

    private val preferences = context.getSharedPreferences("ntfy_settings", Context.MODE_PRIVATE)

    fun save(serverUrl: String, readerToken: String) {
        val server = serverUrl.trim().trimEnd('/')
        require(server.startsWith("https://")) { "ntfy server must use HTTPS" }
        require(readerToken.isNotBlank()) { "Reader token is required" }
        val cipher = Cipher.getInstance(TRANSFORMATION).apply { init(Cipher.ENCRYPT_MODE, key()) }
        val encrypted = cipher.doFinal(readerToken.toByteArray(Charsets.UTF_8))
        context.openFileOutput(TOKEN_FILE, Context.MODE_PRIVATE).use { output ->
            output.write(cipher.iv.size)
            output.write(cipher.iv)
            output.write(encrypted)
        }
        preferences.edit().putString("server_url", server).apply()
    }

    fun config(): NtfyConfig? {
        val server = preferences.getString("server_url", null) ?: return null
        val token = try {
            val bytes = context.openFileInput(TOKEN_FILE).use { it.readBytes() }
            val ivLength = bytes.first().toInt() and 0xff
            require(ivLength in 12..16 && bytes.size > 1 + ivLength)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(128, bytes.copyOfRange(1, 1 + ivLength)))
            cipher.doFinal(bytes.copyOfRange(1 + ivLength, bytes.size)).toString(Charsets.UTF_8)
        } catch (_: Exception) {
            return null
        }
        return NtfyConfig(server, token)
    }

    fun clear() {
        preferences.edit().clear().apply()
        context.deleteFile(TOKEN_FILE)
    }

    private fun key(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(KEY_ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setRandomizedEncryptionRequired(true)
                .build(),
        )
        return generator.generateKey()
    }
}

@Composable
fun NtfySettingsCard(context: Context) {
    val store = remember(context) { NtfySettingsStore(context) }
    val saved = remember { store.config() }
    var server by remember { mutableStateOf(saved?.serverUrl ?: NtfySettingsStore.DEFAULT_SERVER) }
    var token by remember { mutableStateOf("") }
    var status by remember { mutableStateOf(if (saved == null) "Not connected" else "Connected to alerts") }
    Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
        Text("Phone alerts")
        OutlinedTextField(
            value = server,
            onValueChange = { server = it },
            modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
            label = { Text("ntfy server URL") },
            singleLine = true,
        )
        OutlinedTextField(
            value = token,
            onValueChange = { token = it },
            modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
            label = { Text(if (saved == null) "Phone reader token" else "New reader token (leave blank to keep)") },
            visualTransformation = PasswordVisualTransformation(),
            singleLine = true,
        )
        Button(
            modifier = Modifier.sizeIn(minHeight = 44.dp),
            onClick = {
                val chosenToken = token.ifBlank { store.config()?.readerToken.orEmpty() }
                try {
                    store.save(server, chosenToken)
                    token = ""
                    status = "Connected to alerts"
                    NtfySubscriber.start(context)
                    NtfyPollScheduler.schedule(context)
                } catch (error: IllegalArgumentException) {
                    status = error.message ?: "Could not save alert settings"
                }
            },
        ) { Text("Save alert connection") }
        Text(status, color = TextMuted)
        Text(
            "Send test alert from the PC with the S42 owner command; the phone reader token is encrypted with Android Keystore AES-GCM.",
            color = TextMuted,
        )
    }
}
