package com.jaitralabs.stockgplm

data class PairingPayload(
    val version: Int,
    val api: String,
    val code: String,
    val name: String,
)

object PairingPayloadParser {
    fun parse(raw: String, apiWhenCodeOnly: String? = null): PairingPayload {
        val input = raw.trim()
        require(input.isNotEmpty()) { "Pairing code is required" }
        if (!input.startsWith("{")) {
            val api = normalizeApi(requireNotNull(apiWhenCodeOnly?.takeIf { it.isNotBlank() }) {
                "PC URL is required when pasting only the code"
            })
            return PairingPayload(1, api, input, "Stock GPLM")
        }
        val values = parseFlatObject(input)
        val version = values["v"]?.toIntOrNull() ?: error("Pairing version is missing")
        require(version == 1) { "Unsupported pairing version" }
        val api = normalizeApi(values["api"] ?: error("Pairing API URL is missing"))
        val code = values["code"]?.takeIf(String::isNotBlank) ?: error("Pairing code is missing")
        val name = values["name"]?.takeIf(String::isNotBlank) ?: error("Pairing name is missing")
        return PairingPayload(version, api, code, name)
    }

    private fun normalizeApi(value: String): String {
        val answer = value.trim().trimEnd('/')
        require(answer.startsWith("https://") || answer.startsWith("http://")) {
            "PC URL must start with https:// or http://"
        }
        return answer
    }

    private fun parseFlatObject(source: String): Map<String, String> {
        var index = 0
        fun whitespace() { while (index < source.length && source[index].isWhitespace()) index++ }
        fun string(): String {
            require(index < source.length && source[index++] == '"') { "Invalid pairing JSON" }
            val out = StringBuilder()
            while (index < source.length) {
                val character = source[index++]
                if (character == '"') return out.toString()
                if (character != '\\') {
                    out.append(character)
                    continue
                }
                require(index < source.length) { "Invalid pairing JSON escape" }
                when (val escaped = source[index++]) {
                    '"', '\\', '/' -> out.append(escaped)
                    'b' -> out.append('\b')
                    'f' -> out.append('\u000C')
                    'n' -> out.append('\n')
                    'r' -> out.append('\r')
                    't' -> out.append('\t')
                    'u' -> {
                        require(index + 4 <= source.length) { "Invalid pairing JSON unicode escape" }
                        out.append(source.substring(index, index + 4).toInt(16).toChar())
                        index += 4
                    }
                    else -> error("Invalid pairing JSON escape")
                }
            }
            error("Unterminated pairing JSON string")
        }

        whitespace()
        require(index < source.length && source[index++] == '{') { "Invalid pairing JSON" }
        val result = linkedMapOf<String, String>()
        while (true) {
            whitespace()
            if (index < source.length && source[index] == '}') {
                index++
                break
            }
            val key = string()
            whitespace()
            require(index < source.length && source[index++] == ':') { "Invalid pairing JSON" }
            whitespace()
            val value = if (index < source.length && source[index] == '"') {
                string()
            } else {
                val start = index
                while (index < source.length && source[index] != ',' && source[index] != '}') index++
                source.substring(start, index).trim()
            }
            result[key] = value
            whitespace()
            if (index < source.length && source[index] == ',') {
                index++
                continue
            }
            require(index < source.length && source[index] == '}') { "Invalid pairing JSON" }
        }
        whitespace()
        require(index == source.length) { "Unexpected text after pairing JSON" }
        return result
    }
}
