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
 * Minimal Gemini Live WebSocket transport.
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
        // OkHttp HttpUrl accepts only http/https. newWebSocket() performs the
        // HTTP -> WebSocket upgrade and uses wss on the wire for an https URL.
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
                onStatus("Подключение к Gemini…")
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val root = JsonParser.parseString(text).asJsonObject
                    if (root.has("setupComplete")) {
                        ready = true
                        onStatus("Gemini подключён")
                    }
                    val server = root.getAsJsonObject("serverContent") ?: return
                    val transcription = server.getAsJsonObject("inputTranscription")
                    val transcript = transcription?.get("text")?.asString.orEmpty()
                    if (transcript.isNotBlank()) onTranscript(transcript, true)
                    val interim = server.getAsJsonObject("interimInputTranscription")
                        ?.get("text")?.asString.orEmpty()
                    if (interim.isNotBlank()) onTranscript(interim, false)
                    if (server.has("turnComplete") && server.get("turnComplete").asBoolean) {
                        onStatus("Распознавание активно")
                    }
                } catch (e: Exception) {
                    onFailure("Не удалось разобрать ответ Gemini: ${e.message}")
                }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                ready = false
                onFailure(t.message ?: "Ошибка WebSocket")
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                ready = false
                onStatus("Соединение закрыто")
            }
        })
    }

    fun sendPcm16(audio: ByteArray) {
        if (!ready) return
        val message = JsonObject().apply {
            add("realtimeInput", JsonObject().apply {
                add("mediaChunks", com.google.gson.JsonArray().apply {
                    add(JsonObject().apply {
                        addProperty("mimeType", "audio/pcm;rate=16000")
                        addProperty("data", Base64.encodeToString(audio, Base64.NO_WRAP))
                    })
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
