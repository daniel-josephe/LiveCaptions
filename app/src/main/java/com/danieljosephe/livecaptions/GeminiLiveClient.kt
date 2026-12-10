package com.danieljosephe.livecaptions

import android.util.Base64
import com.google.gson.JsonObject
import com.google.gson.JsonParser
import okhttp3.Call
import okhttp3.Callback
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.io.IOException
import java.util.concurrent.TimeUnit

/**
 * Gemini Live transport. The API key is held in memory and is never logged or persisted.
 * Before opening the Live socket, the key is checked against the Gemini REST API.
 */
class GeminiLiveClient(
    private val apiKey: String,
    private val model: String,
    private val onStatus: (String) -> Unit,
    private val onTranscript: (String, Boolean) -> Unit,
    private val onFailure: (String) -> Unit
) {
    private val http = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(20, TimeUnit.SECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    @Volatile private var socket: WebSocket? = null
    @Volatile private var ready = false
    @Volatile private var closed = false
    @Volatile private var setupConfirmed = false
    @Volatile private var sendFailureReported = false

    fun connect() {
        if (apiKey.isBlank()) {
            onFailure("API key пуст. Укажите ключ в настройках.")
            return
        }

        onStatus("Проверяю Gemini API key…")
        val validationUrl = okhttp3.HttpUrl.Builder()
            .scheme("https")
            .host("generativelanguage.googleapis.com")
            .addPathSegments("v1beta/models")
            .addQueryParameter("key", apiKey)
            .build()

        val validationRequest = Request.Builder().url(validationUrl).get().build()
        http.newCall(validationRequest).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) {
                if (!closed) onFailure("Не удалось проверить API key: ${e.message ?: "ошибка сети"}")
            }

            override fun onResponse(call: Call, response: Response) {
                response.use {
                    if (closed) return
                    if (!it.isSuccessful) {
                        val details = it.body?.string().orEmpty().take(700)
                        onFailure(
                            "Проверка API key не пройдена: HTTP ${it.code} ${it.message}" +
                                if (details.isNotBlank()) ". Ответ Google: $details" else ""
                        )
                        return
                    }
                }
                if (!closed) connectLive()
            }
        })
    }

    private fun connectLive() {
        onStatus("API key принят. Подключаю Gemini Live…")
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
                onStatus("WebSocket открыт. Ожидаю setupComplete от Gemini…")
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                try {
                    val root = JsonParser.parseString(text).asJsonObject
                    if (root.has("error")) {
                        ready = false
                        onFailure("Gemini Live отклонил запрос: ${root.get("error")}")
                        webSocket.close(1000, "Gemini returned an error")
                        return
                    }

                    if (root.has("setupComplete")) {
                        setupConfirmed = true
                        ready = true
                        onStatus("Gemini подключён")
                    }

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

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                ready = false
                onStatus("Gemini закрывает соединение ($code): $reason")
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                ready = false
                val httpError = response?.let {
                    val details = it.body?.string().orEmpty().take(700)
                    "HTTP ${it.code} ${it.message}" +
                        if (details.isNotBlank()) ". Ответ Google: $details" else ""
                }
                onFailure(httpError ?: (t.message ?: "Ошибка WebSocket"))
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                ready = false
                onStatus("Соединение закрыто ($code): $reason")
            }
        })

        // A successful HTTP WebSocket upgrade does not mean Gemini accepted the setup.
        Thread {
            try {
                Thread.sleep(15_000)
                if (!closed && !setupConfirmed) {
                    onFailure(
                        "Gemini не прислал setupComplete за 15 секунд. API key прошёл REST-проверку, " +
                            "но Live API не подтвердил модель '$model'. Проверьте доступность модели и формат setup."
                    )
                    socket?.close(1000, "Setup confirmation timeout")
                }
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }.start()
    }

    fun sendPcm16(audio: ByteArray): Boolean {
        if (audio.isEmpty()) return true
        if (!ready || closed) return false

        val activeSocket = socket ?: return false
        if (activeSocket.queueSize() > 2L * 1024L * 1024L) {
            if (!sendFailureReported) {
                sendFailureReported = true
                onFailure("Очередь отправки Gemini превысила 2 МБ. Соединение не успевает принимать аудио.")
            }
            return false
        }

        val message = JsonObject().apply {
            add("realtimeInput", JsonObject().apply {
                add("audio", JsonObject().apply {
                    addProperty("mimeType", "audio/pcm;rate=16000")
                    addProperty("data", Base64.encodeToString(audio, Base64.NO_WRAP))
                })
            })
        }

        val accepted = activeSocket.send(message.toString())
        if (!accepted && !sendFailureReported) {
            sendFailureReported = true
            onFailure("Gemini WebSocket отклонил аудиоблок: соединение закрыто или очередь отправки переполнена.")
        }
        return accepted
    }

    fun close() {
        closed = true
        ready = false
        socket?.close(1000, "User stopped")
        socket = null
        http.dispatcher.cancelAll()
        http.dispatcher.executorService.shutdown()
    }
}
