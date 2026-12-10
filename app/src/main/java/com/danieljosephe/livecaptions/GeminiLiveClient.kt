package com.danieljosephe.livecaptions

import android.util.Base64
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.util.concurrent.TimeUnit

/**
 * Gemini Live WebSocket transport.
 * The API key is held in memory and is never written to disk.
 */
class GeminiLiveClient(
    private val apiKey: String,
    private val model: String,
    private val onStatus: (String) -> Unit,
    private val onTranscript: (String, Boolean) -> Unit,
    private val onFailure: (String) -> Unit
) {
    private val http = OkHttpClient.Builder()
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    @Volatile private var socket: WebSocket? = null
    @Volatile private var ready = false

    fun connect() {
        val url = okhttp3.HttpUrl.Builder()
            .scheme("https")
            .host("generativelanguage.googleapis.com")
            .addPathSegments("ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
            .addQueryParameter("key", apiKey)
            .build()

        val request = Request.Builder().url(url).build()
        socket = http.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val setup = JsonObject().apply {
                    add("setup", JsonObject().apply {
                        addProperty("model", if (model.startsWith("models/")) model else "models/$model")
                        add("generationConfig", JsonObject().apply {
                            add("responseModalities", com.google.gson.JsonArray().apply { add("TEXT") })
                        })
                        add("inputAudioTranscription", JsonObject())
                    })
                }
                webSocket.send(setup.toString())
                onStatus("WebSocket открыт, ожидаю подтверждение Gemini…")
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val root = JsonParser.parseString(text).asJsonObject

                    // The API can return a structured setup/runtime error without
                    // closing the WebSocket. Surface it instead of staying "connecting".
                    if (root.has("error")) {
                        ready = false
                        onFailure("Gemini API: ${root.get("error")}")
                        return
                    }

                    if (root.has("setupComplete")) {
                        ready = true
                        onStatus("Gemini подключён, ожидаю аудио")
                    }

                    // Newer Live API responses may expose transcription at the
                    // top level; older responses place it inside serverContent.
                    val server = root.getAsJsonObject("serverContent")
                    val finalTranscript =
                        root.getAsJsonObject("inputTranscription")
                            ?: server?.getAsJsonObject("inputTranscription")
                    val interimTranscript =
                        root.getAsJsonObject("interimInputTranscription")
                            ?: server?.getAsJsonObject("interimInputTranscription")

                    val finalText = finalTranscript?.get("text")?.asString.orEmpty()
                    if (finalText.isNotBlank()) onTranscript(finalText, true)

                    val interimText = interimTranscript?.get("text")?.asString.orEmpty()
                    if (interimText.isNotBlank()) onTranscript(interimText, false)

                    if (server?.has("turnComplete") == true &&
                        server.get("turnComplete").asBoolean
                    ) {
                        onStatus("Распознавание активно")
                    }
                } catch (e: Exception) {
                    onFailure("Не удалось разобрать ответ Gemini: ${e.message}")
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                ready = false
                val httpError = response?.let { "HTTP ${it.code}: ${it.message}" }
                onFailure(httpError ?: (t.message ?: "Ошибка WebSocket"))
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                ready = false
                onStatus("Соединение закрыто ($code): $reason")
            }
        })
    }

    fun sendPcm16(audio: ByteArray) {
        if (!ready || audio.isEmpty()) return

        // Gemini Live expects realtimeInput.audio, not mediaChunks.
        val message = JsonObject().apply {
            add("realtimeInput", JsonObject().apply {
                add("audio", JsonObject().apply {
                    addProperty("mimeType", "audio/pcm;rate=16000")
                    addProperty("data", Base64.encodeToString(audio, Base64.NO_WRAP))
                })
            })
        }
        socket?.send(message.toString())
    }

    fun close() {
        ready = false
        socket?.close(1000, "User stopped")
        socket = null
        http.dispatcher.executorService.shutdown()
    }
}
