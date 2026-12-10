package com.danieljosephe.livecaptions

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import androidx.core.app.NotificationCompat

/**
 * Keeps playback capture and the Gemini WebSocket alive when the activity is backgrounded.
 * Android requires a visible media-projection foreground service for this use case.
 */
class PlaybackCaptureService : Service() {
    private var projection: MediaProjection? = null
    private var playbackCapture: PlaybackCapture? = null
    private var client: GeminiLiveClient? = null
    private var stopping = false
    private var sessionGeneration = 0
    private val mainHandler = Handler(Looper.getMainLooper())

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val command = intent ?: run {
            stopSelf(startId)
            return START_NOT_STICKY
        }
        if (command.action == ACTION_STOP) {
            stopSession()
            return START_NOT_STICKY
        }

        // Must enter foreground before obtaining/using the MediaProjection on Android 14+.
        createNotificationChannel()
        val notification = buildNotification("Подготовка захвата системного звука")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }

        if (client != null) return START_NOT_STICKY
        stopping = false
        val currentGeneration = ++sessionGeneration

        val resultCode = command.getIntExtra(EXTRA_RESULT_CODE, 0)
        val data = if (Build.VERSION.SDK_INT >= 33) {
            command.getParcelableExtra(EXTRA_PROJECTION_DATA, Intent::class.java)
        } else {
            @Suppress("DEPRECATION")
            command.getParcelableExtra(EXTRA_PROJECTION_DATA)
        }

        if (resultCode == 0 || data == null) {
            fail("Не получены данные разрешения MediaProjection")
            return START_NOT_STICKY
        }

        try {
            val manager = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
            projection = manager.getMediaProjection(resultCode, data)
            projection?.registerCallback(object : MediaProjection.Callback() {
                override fun onStop() {
                    mainHandler.post {
                        if (currentGeneration == sessionGeneration) {
                            stopSession("Системный захват остановлен Android")
                        }
                    }
                }
            }, mainHandler)

            val apiKey = command.getStringExtra(EXTRA_API_KEY).orEmpty()
            val model = command.getStringExtra(EXTRA_MODEL).orEmpty()
            if (apiKey.isBlank() || model.isBlank()) {
                fail("Не указаны Gemini API key или модель")
                return START_NOT_STICKY
            }

            PlaybackSessionState.reset()
            client = GeminiLiveClient(
                apiKey = apiKey,
                model = model,
                onStatus = { message ->
                    mainHandler.post {
                        PlaybackSessionState.setStatus(message)
                        updateNotification(message)
                        if (message == "Gemini подключён" && playbackCapture == null) {
                            startPlaybackCapture()
                        }
                    }
                },
                onTranscript = { text, final ->
                    mainHandler.post {
                        if (final) PlaybackSessionState.addTranscript(text)
                        else PlaybackSessionState.setInterim(text)
                    }
                },
                onFailure = { message ->
                    mainHandler.post { fail("Gemini: $message") }
                }
            )
            client?.connect()
        } catch (e: Exception) {
            fail("Не удалось запустить системный захват: ${e.message}")
        }

        return START_NOT_STICKY
    }

    private fun startPlaybackCapture() {
        val activeProjection = projection ?: return
        val activeClient = client ?: return
        val capture = PlaybackCapture(
            projection = activeProjection,
            onChunk = { bytes -> activeClient.sendPcm16(bytes) },
            onError = { message -> mainHandler.post { fail(message) } },
            onStatus = { message ->
                mainHandler.post {
                    PlaybackSessionState.setStatus(message)
                    updateNotification(message)
                }
            },
            onMeter = { rms, peak, blocks, sampleRate, bytesQueued ->
                mainHandler.post {
                    PlaybackSessionState.setAudioMeter(rms, peak, blocks, sampleRate, bytesQueued)
                }
            }
        )
        playbackCapture = capture
        capture.start()
        if (capture.isRunning) {
            PlaybackSessionState.setRecording(true)
            PlaybackSessionState.setStatus("Захват запущен. Проверяю входящий звук…")
        }
    }

    private fun fail(message: String) {
        PlaybackSessionState.setStatus(message)
        stopSession(message)
    }

    private fun stopSession(finalStatus: String = "Запись остановлена") {
        if (stopping) return
        stopping = true
        sessionGeneration++
        playbackCapture?.stop()
        playbackCapture = null
        client?.close()
        client = null
        // PlaybackCapture.stop() also stops its MediaProjection. This covers failures
        // that happen before AudioRecord has been created.
        try { projection?.stop() } catch (_: Exception) { }
        projection = null
        PlaybackSessionState.setRecording(false)
        PlaybackSessionState.setStatus(finalStatus)
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "LiveCaptions audio capture",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Показывает, когда LiveCaptions захватывает системный звук"
            }
            getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
        }
    }

    private fun buildNotification(message: String): Notification {
        val stopIntent = Intent(this, PlaybackCaptureService::class.java).apply {
            action = ACTION_STOP
        }
        val stopPendingIntent = android.app.PendingIntent.getService(
            this,
            1,
            stopIntent,
            android.app.PendingIntent.FLAG_UPDATE_CURRENT or
                (if (Build.VERSION.SDK_INT >= 23) android.app.PendingIntent.FLAG_IMMUTABLE else 0)
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("LiveCaptions")
            .setContentText(message)
            .setOngoing(true)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .addAction(android.R.drawable.ic_media_pause, "Остановить", stopPendingIntent)
            .build()
    }

    private fun updateNotification(message: String) {
        getSystemService(NotificationManager::class.java)
            .notify(NOTIFICATION_ID, buildNotification(message))
    }

    override fun onDestroy() {
        if (client != null || playbackCapture != null || projection != null) {
            playbackCapture?.stop()
            playbackCapture = null
            client?.close()
            client = null
            try { projection?.stop() } catch (_: Exception) { }
            projection = null
        }
        super.onDestroy()
    }

    companion object {
        const val ACTION_STOP = "com.danieljosephe.livecaptions.STOP_PLAYBACK_CAPTURE"
        const val EXTRA_RESULT_CODE = "projection_result_code"
        const val EXTRA_PROJECTION_DATA = "projection_data"
        const val EXTRA_API_KEY = "api_key"
        const val EXTRA_MODEL = "model"
        private const val CHANNEL_ID = "livecaptions_capture"
        private const val NOTIFICATION_ID = 42
    }
}
