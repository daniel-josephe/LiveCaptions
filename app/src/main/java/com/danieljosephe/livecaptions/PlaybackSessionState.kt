package com.danieljosephe.livecaptions

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * In-process UI state shared by the foreground service and the Compose activity.
 */
object PlaybackSessionState {
    private val _status = MutableStateFlow("Готово к запуску")
    val status = _status.asStateFlow()

    private val _isRecording = MutableStateFlow(false)
    val isRecording = _isRecording.asStateFlow()

    private val _transcripts = MutableStateFlow<List<String>>(emptyList())
    val transcripts = _transcripts.asStateFlow()

    private val _interim = MutableStateFlow("")
    val interim = _interim.asStateFlow()

    private val _audioLevel = MutableStateFlow(0)
    val audioLevel = _audioLevel.asStateFlow()

    private val _audioPeak = MutableStateFlow(0)
    val audioPeak = _audioPeak.asStateFlow()

    private val _audioChunks = MutableStateFlow(0L)
    val audioChunks = _audioChunks.asStateFlow()

    private val _audioSampleRate = MutableStateFlow(0)
    val audioSampleRate = _audioSampleRate.asStateFlow()

    private val _audioBytesQueued = MutableStateFlow(0L)
    val audioBytesQueued = _audioBytesQueued.asStateFlow()

    fun reset() {
        _status.value = "Подключение к Gemini…"
        _isRecording.value = false
        _transcripts.value = emptyList()
        _interim.value = ""
        _audioLevel.value = 0
        _audioPeak.value = 0
        _audioChunks.value = 0L
        _audioSampleRate.value = 0
        _audioBytesQueued.value = 0L
    }

    fun setStatus(value: String) { _status.value = value }
    fun setRecording(value: Boolean) { _isRecording.value = value }

    fun setAudioMeter(
        rms: Int,
        peak: Int,
        blocks: Long,
        sampleRate: Int,
        bytesQueued: Long
    ) {
        _audioLevel.value = rms.coerceIn(0, 100)
        _audioPeak.value = peak.coerceIn(0, 100)
        _audioChunks.value = blocks
        _audioSampleRate.value = sampleRate
        _audioBytesQueued.value = bytesQueued
    }

    fun addTranscript(value: String) {
        _transcripts.value = _transcripts.value + value
        _interim.value = ""
    }

    fun setInterim(value: String) { _interim.value = value }
}
