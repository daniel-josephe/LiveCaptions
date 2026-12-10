package com.danieljosephe.livecaptions

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import kotlin.concurrent.thread

/**
 * Captures eligible playback from other apps, not the microphone.
 * Android requires explicit MediaProjection consent for every capture session.
 */
class PlaybackCapture(
    private val projection: MediaProjection,
    private val onChunk: (ByteArray) -> Unit,
    private val onError: (String) -> Unit
) {
    @Volatile private var running = false
    private var recorder: AudioRecord? = null
    private var worker: Thread? = null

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
                onError("Android не поддерживает формат захвата 16 кГц PCM")
                return
            }

            val audioRecord = AudioRecord.Builder()
                .setAudioFormat(format)
                .setBufferSizeInBytes(maxOf(minBuffer * 2, 12_800))
                .setAudioPlaybackCaptureConfig(config)
                .build()

            if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
                audioRecord.release()
                onError("Не удалось создать системный захват аудио")
                return
            }

            recorder = audioRecord
            running = true
            audioRecord.startRecording()
            worker = thread(name = "LiveCaptionsPlayback") {
                val buffer = ShortArray(3_200)
                while (running) {
                    val count = audioRecord.read(buffer, 0, buffer.size)
                    if (count > 0) {
                        val bytes = ByteArray(count * 2)
                        for (i in 0 until count) {
                            val value = buffer[i].toInt()
                            bytes[i * 2] = (value and 0xff).toByte()
                            bytes[i * 2 + 1] = ((value shr 8) and 0xff).toByte()
                        }
                        onChunk(bytes)
                    } else if (count < 0) {
                        if (running) onError("Ошибка захвата системного звука: $count")
                        break
                    }
                }
            }
        } catch (e: SecurityException) {
            onError("Android отклонил захват. Повторно разрешите запись экрана/аудио.")
        } catch (e: Exception) {
            onError("Не удалось запустить захват системного звука: ${e.message}")
        }
    }

    fun stop() {
        running = false
        try { recorder?.stop() } catch (_: Exception) { }
        worker?.join(700)
        recorder?.release()
        recorder = null
        worker = null
        try { projection.stop() } catch (_: Exception) { }
    }
}
