package com.danieljosephe.livecaptions

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import kotlin.concurrent.thread
import kotlin.math.sqrt

/**
 * Captures eligible playback from other apps, not the microphone.
 * Android requires explicit MediaProjection consent for every capture session.
 */
class PlaybackCapture(
    private val projection: MediaProjection,
    private val onChunk: (ByteArray) -> Unit,
    private val onError: (String) -> Unit,
    private val onMeter: (Int, Long) -> Unit
) {
    @Volatile private var running = false
    private var recorder: AudioRecord? = null
    private var worker: Thread? = null

    val isRunning: Boolean get() = running

    fun start() {
        if (running) return
        try {
            val format = AudioFormat.Builder()
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                .setSampleRate(16_000)
                .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                .build()

            val config = AudioPlaybackCaptureConfiguration.Builder(projection)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                .build()

            val minBuffer = AudioRecord.getMinBufferSize(
                16_000,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT
            )
            if (minBuffer <= 0) {
                onError("Android не поддерживает формат захвата 16 кГц PCM (код $minBuffer)")
                return
            }

            val audioRecord = AudioRecord.Builder()
                .setAudioFormat(format)
                .setBufferSizeInBytes(maxOf(minBuffer * 2, 12_800))
                .setAudioPlaybackCaptureConfig(config)
                .build()

            if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release()
                onError("AudioRecord не инициализирован: системный захват создать не удалось")
                return
            }

            recorder = audioRecord
            audioRecord.startRecording()
            if (audioRecord.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                audioRecord.release()
                recorder = null
                onError("AudioRecord создан, но Android не перевёл его в режим записи")
                return
            }

            running = true
            worker = thread(name = "LiveCaptionsPlayback") {
                val buffer = ShortArray(3_200)
                var chunks = 0L
                var lastMeterAt = System.nanoTime()
                while (running) {
                    val count = audioRecord.read(buffer, 0, buffer.size)
                    if (count > 0) {
                        chunks++
                        var sumSquares = 0.0
                        for (i in 0 until count) {
                            val value = buffer[i].toInt()
                            sumSquares += value.toDouble() * value.toDouble()
                        }
                        val rms = sqrt(sumSquares / count)
                        val level = ((rms / 32767.0) * 100.0).toInt().coerceIn(0, 100)

                        val bytes = ByteArray(count * 2)
                        for (i in 0 until count) {
                            val value = buffer[i].toInt()
                            bytes[i * 2] = (value and 0xff).toByte()
                            bytes[i * 2 + 1] = ((value shr 8) and 0xff).toByte()
                        }
                        onChunk(bytes)

                        val now = System.nanoTime()
                        if (now - lastMeterAt >= 500_000_000L) {
                            onMeter(level, chunks)
                            lastMeterAt = now
                        }
                    } else if (count < 0) {
                        if (running) onError("Ошибка чтения системного аудио: AudioRecord.read() вернул $count")
                        break
                    }
                }
            }
        } catch (e: SecurityException) {
            onError("Android отклонил захват. Повторно разрешите запись экрана/аудио.")
        } catch (e: Exception) {
            onError("Не удалось запустить захват системного звука: ${e.javaClass.simpleName}: ${e.message}")
        }
    }

    fun stop() {
        running = false
        try { recorder?.stop() } catch (_: Exception) { }
        worker?.join(700)
        recorder?.release()
        recorder = null
        worker = null
    }
}
