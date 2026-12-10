package com.danieljosephe.livecaptions

import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.NoiseSuppressor
import android.media.audiofx.AcousticEchoCanceler
import kotlin.concurrent.thread

class AudioCapture(
    private val onChunk: (ByteArray) -> Unit,
    private val onError: (String) -> Unit
) {
    @Volatile private var running = false
    private var recorder: AudioRecord? = null
    private var worker: Thread? = null

    fun start() {
        if (running) return
        val sampleRate = 16_000
        val minBuffer = AudioRecord.getMinBufferSize(
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT
        )
        if (minBuffer <= 0) {
            onError("Устройство не поддерживает запись PCM 16 кГц")
            return
        }
        val bufferSize = maxOf(minBuffer * 2, 6400)
        val audioRecord = AudioRecord(
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
            sampleRate,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            bufferSize
        )
        if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
            audioRecord.release()
            onError("Не удалось инициализировать микрофон")
            return
        }
        recorder = audioRecord
        if (NoiseSuppressor.isAvailable()) {
            NoiseSuppressor.create(audioRecord.audioSessionId)
        }
        if (AcousticEchoCanceler.isAvailable()) {
            AcousticEchoCanceler.create(audioRecord.audioSessionId)
        }
        running = true
        audioRecord.startRecording()
        worker = thread(name = "LiveCaptionsAudio") {
            val buffer = ShortArray(3200) // 200 ms at 16 kHz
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
                    onError("Ошибка чтения микрофона: $count")
                    break
                }
            }
        }
    }

    fun stop() {
        running = false
        try { recorder?.stop() } catch (_: Exception) { }
        worker?.join(500)
        recorder?.release()
        recorder = null
        worker = null
    }
}
