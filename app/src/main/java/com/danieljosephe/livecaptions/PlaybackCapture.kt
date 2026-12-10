package com.danieljosephe.livecaptions

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioPlaybackCaptureConfiguration
import android.media.AudioRecord
import android.media.projection.MediaProjection
import android.os.SystemClock
import java.io.ByteArrayOutputStream
import kotlin.concurrent.thread
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sqrt

/**
 * Captures eligible app playback. The Android playback mix is captured independently
 * of whether the output is routed to a speaker, wired headphones, or Bluetooth.
 *
 * Devices do not all support 16 kHz AudioRecord input. We negotiate a native capture
 * rate and resample the captured mono PCM to Gemini's 16 kHz format.
 */
class PlaybackCapture(
    private val projection: MediaProjection,
    private val onChunk: (ByteArray) -> Boolean,
    private val onError: (String) -> Unit,
    private val onStatus: (String) -> Unit,
    private val onMeter: (Int, Int, Long, Int, Long) -> Unit
) {
    @Volatile private var running = false
    private var recorder: AudioRecord? = null
    private var worker: Thread? = null

    val isRunning: Boolean get() = running

    fun start() {
        if (running) return

        val captureConfig = try {
            AudioPlaybackCaptureConfiguration.Builder(projection)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                .build()
        } catch (e: Exception) {
            onError("Не удалось настроить AudioPlaybackCapture: ${e.message ?: e.javaClass.simpleName}")
            return
        }

        val audioRecord = createRecorder(captureConfig) ?: return
        val sampleRate = audioRecord.sampleRate
        recorder = audioRecord
        running = true
        onMeter(0, 0, 0L, sampleRate, 0L)
        onStatus("AudioRecord запущен на ${sampleRate} Гц. Проверяю поток Android…")

        worker = thread(name = "LiveCaptionsPlayback") {
            val converter = Pcm16MonoResampler(sampleRate, 16_000)
            val buffer = ShortArray(maxOf(sampleRate / 10, 1_024))
            var blocks = 0L
            var bytesQueued = 0L
            var lastUiUpdate = SystemClock.elapsedRealtime()
            val startedAt = lastUiUpdate
            var reportedFirstBlock = false
            var reportedZeroSignal = false

            while (running) {
                val count = try {
                    audioRecord.read(buffer, 0, buffer.size, AudioRecord.READ_BLOCKING)
                } catch (e: Exception) {
                    if (running) onError("Ошибка чтения AudioRecord: ${e.message ?: e.javaClass.simpleName}")
                    break
                }

                when {
                    count > 0 -> {
                        blocks++
                        val converted = converter.convert(buffer, count)
                        if (converted.pcm.isNotEmpty()) {
                            if (!onChunk(converted.pcm)) {
                                if (running) onError("WebSocket не принял аудиоданные. Передача в Gemini остановлена.")
                                break
                            }
                            bytesQueued += converted.pcm.size
                        }

                        val now = SystemClock.elapsedRealtime()
                        if (!reportedFirstBlock) {
                            reportedFirstBlock = true
                            onStatus("Android передаёт аудиоблоки ($sampleRate Гц). Проверяю уровень сигнала…")
                        }
                        if (converted.peakPercent > 0 && reportedZeroSignal) {
                            reportedZeroSignal = false
                            onStatus("Получен ненулевой аудиосигнал. Отправляю звук в Gemini…")
                        } else if (converted.peakPercent == 0 &&
                            !reportedZeroSignal &&
                            now - startedAt >= 3_000L
                        ) {
                            reportedZeroSignal = true
                            onStatus(
                                "AudioRecord получает блоки, но в них цифровая тишина. " +
                                    "Проверьте воспроизведение и приложение-источник: Android может запрещать захват его звука."
                            )
                        }

                        if (now - lastUiUpdate >= 500L) {
                            onMeter(
                                converted.rmsPercent,
                                converted.peakPercent,
                                blocks,
                                sampleRate,
                                bytesQueued
                            )
                            lastUiUpdate = now
                        }
                    }

                    count == 0 -> {
                        val now = SystemClock.elapsedRealtime()
                        if (now - lastUiUpdate >= 1_000L) {
                            onMeter(0, 0, blocks, sampleRate, bytesQueued)
                            onStatus("AudioRecord запущен, но Android пока не отдаёт аудиоблоки.")
                            lastUiUpdate = now
                        }
                    }

                    else -> {
                        if (running) {
                            onError(
                                when (count) {
                                    AudioRecord.ERROR_INVALID_OPERATION ->
                                        "AudioRecord.read: ERROR_INVALID_OPERATION"
                                    AudioRecord.ERROR_BAD_VALUE ->
                                        "AudioRecord.read: ERROR_BAD_VALUE"
                                    AudioRecord.ERROR_DEAD_OBJECT ->
                                        "AudioRecord потерял системный аудиопоток (ERROR_DEAD_OBJECT)."
                                    else -> "AudioRecord.read вернул ошибку $count"
                                }
                            )
                        }
                        break
                    }
                }
            }
        }
    }

    private fun createRecorder(config: AudioPlaybackCaptureConfiguration): AudioRecord? {
        val rates = intArrayOf(48_000, 44_100, 32_000, 24_000, 16_000)
        val failures = mutableListOf<String>()

        for (rate in rates) {
            val minBuffer = try {
                AudioRecord.getMinBufferSize(
                    rate,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
                )
            } catch (e: Exception) {
                failures += "$rate Гц: ${e.message ?: e.javaClass.simpleName}"
                continue
            }

            if (minBuffer <= 0) {
                failures += "$rate Гц: getMinBufferSize вернул $minBuffer"
                continue
            }

            var candidate: AudioRecord? = null
            try {
                val format = AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(rate)
                    .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                    .build()

                candidate = AudioRecord.Builder()
                    .setAudioFormat(format)
                    .setBufferSizeInBytes(maxOf(minBuffer * 2, rate / 5 * 2))
                    .setAudioPlaybackCaptureConfig(config)
                    .build()

                if (candidate.state != AudioRecord.STATE_INITIALIZED) {
                    failures += "$rate Гц: AudioRecord не инициализирован"
                    candidate.release()
                    continue
                }

                candidate.startRecording()
                if (candidate.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
                    failures += "$rate Гц: startRecording не запустил запись"
                    candidate.release()
                    continue
                }

                return candidate
            } catch (e: Exception) {
                try { candidate?.release() } catch (_: Exception) { }
                failures += "$rate Гц: ${e.message ?: e.javaClass.simpleName}"
            }
        }

        onError(
            "Android не смог запустить системный AudioRecord. " +
                failures.joinToString("; ")
        )
        return null
    }

    @Synchronized
    fun stop() {
        running = false
        val currentRecorder = recorder
        try { currentRecorder?.stop() } catch (_: Exception) { }
        try { worker?.join(700) } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        }
        try { currentRecorder?.release() } catch (_: Exception) { }
        recorder = null
        worker = null
    }

    private data class ConvertedAudio(
        val pcm: ByteArray,
        val rmsPercent: Int,
        val peakPercent: Int
    )

    /**
     * Streaming box-filter resampler. It preserves fractional phase between reads,
     * averages source samples into 16 kHz output frames, and writes little-endian PCM16.
     */
    private class Pcm16MonoResampler(
        sourceRate: Int,
        targetRate: Int
    ) {
        private val sourceUnitsPerSample = targetRate.toDouble() / sourceRate.toDouble()
        private var accumulatedUnits = 0.0
        private var weightedSample = 0.0

        fun convert(input: ShortArray, sampleCount: Int): ConvertedAudio {
            val output = ByteArrayOutputStream((sampleCount * 2.0 * sourceUnitsPerSample).toInt() + 8)
            var sumSquares = 0.0
            var peak = 0

            for (index in 0 until sampleCount) {
                val sample = input[index].toInt()
                var remainingUnits = sourceUnitsPerSample

                while (remainingUnits > 1e-9) {
                    val available = 1.0 - accumulatedUnits
                    val used = min(remainingUnits, available)
                    weightedSample += sample.toDouble() * used
                    accumulatedUnits += used
                    remainingUnits -= used

                    if (accumulatedUnits >= 1.0 - 1e-9) {
                        val outputSample = (weightedSample / accumulatedUnits)
                            .roundToInt()
                            .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt())
                        output.write(outputSample and 0xff)
                        output.write((outputSample shr 8) and 0xff)

                        val absolute = kotlin.math.abs(outputSample)
                        peak = maxOf(peak, absolute)
                        sumSquares += outputSample.toDouble() * outputSample.toDouble()

                        accumulatedUnits = 0.0
                        weightedSample = 0.0
                    }
                }
            }

            val pcm = output.toByteArray()
            val outputSamples = pcm.size / 2
            val rms = if (outputSamples == 0) 0.0 else sqrt(sumSquares / outputSamples)
            return ConvertedAudio(
                pcm = pcm,
                rmsPercent = ((rms / 32767.0) * 100.0).roundToInt().coerceIn(0, 100),
                peakPercent = ((peak / 32767.0) * 100.0).roundToInt().coerceIn(0, 100)
            )
        }
    }
}
