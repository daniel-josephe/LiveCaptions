package com.danieljosephe.livecaptions

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.MicOff
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat

private val Canvas = Color(0xFF0D1117)
private val SurfaceDark = Color(0xFF161D27)
private val SurfaceRaised = Color(0xFF1E2938)
private val Accent = Color(0xFF75A7FF)
private val MainText = Color(0xFFE8EEF7)
private val SecondaryText = Color(0xFF8C9AAF)
private val Green = Color(0xFF42C99A)
private val Red = Color(0xFFFF6B72)

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent { LiveCaptionsApp() }
    }
}

@Composable
private fun LiveCaptionsApp() {
    val context = androidx.compose.ui.platform.LocalContext.current
    val mainHandler = remember { Handler(Looper.getMainLooper()) }
    val playbackStatus by PlaybackSessionState.status.collectAsState()
    val playbackRecording by PlaybackSessionState.isRecording.collectAsState()
    val playbackLines by PlaybackSessionState.transcripts.collectAsState()
    val playbackInterim by PlaybackSessionState.interim.collectAsState()
    val playbackAudioLevel by PlaybackSessionState.audioLevel.collectAsState()
    val playbackAudioPeak by PlaybackSessionState.audioPeak.collectAsState()
    val playbackAudioChunks by PlaybackSessionState.audioChunks.collectAsState()
    val playbackAudioSampleRate by PlaybackSessionState.audioSampleRate.collectAsState()
    val playbackAudioBytesQueued by PlaybackSessionState.audioBytesQueued.collectAsState()

    var apiKey by remember { mutableStateOf("") }
    var model by remember { mutableStateOf("gemini-3.5-transcribe-live") }
    var micStatus by remember { mutableStateOf("Готово к запуску") }
    var micRecording by remember { mutableStateOf(false) }
    var showSettings by remember { mutableStateOf(false) }
    var micInterim by remember { mutableStateOf("") }
    val micLines = remember { mutableStateListOf<String>() }
    var client by remember { mutableStateOf<GeminiLiveClient?>(null) }
    var capture by remember { mutableStateOf<AudioCapture?>(null) }
    var audioSource by remember { mutableStateOf("playback") }
    var pendingStart by remember { mutableStateOf(false) }

    val isRecording = if (audioSource == "playback") playbackRecording else micRecording
    val status = if (audioSource == "playback") playbackStatus else micStatus
    val visibleLines = if (audioSource == "playback") playbackLines else micLines.toList()
    val visibleInterim = if (audioSource == "playback") playbackInterim else micInterim

    fun stopSession() {
        if (audioSource == "playback") {
            val stopIntent = Intent(context, PlaybackCaptureService::class.java).apply {
                action = PlaybackCaptureService.ACTION_STOP
            }
            context.startService(stopIntent)
        } else {
            capture?.stop()
            capture = null
            client?.close()
            client = null
            micRecording = false
            micInterim = ""
            micStatus = "Запись остановлена"
        }
    }

    fun beginMicrophoneSession() {
        micLines.clear()
        micInterim = ""
        micRecording = true
        micStatus = "Подключение к Gemini…"
        var audioStarted = false
        val live = GeminiLiveClient(
            apiKey = apiKey.trim(),
            model = model.trim(),
            onStatus = { message ->
                mainHandler.post {
                    micStatus = message
                    if (message == "Gemini подключён" && !audioStarted) {
                        audioStarted = true
                        capture?.start()
                    }
                }
            },
            onTranscript = { text, final ->
                mainHandler.post {
                    if (final) {
                        micLines.add(text)
                        micInterim = ""
                    } else micInterim = text
                }
            },
            onFailure = { message ->
                mainHandler.post {
                    micStatus = message
                    micRecording = false
                    capture?.stop()
                    capture = null
                }
            }
        )
        client = live
        capture = AudioCapture(
            onChunk = { bytes -> live.sendPcm16(bytes) },
            onError = { message -> mainHandler.post { micStatus = message } }
        )
        live.connect()
    }

    val projectionManager = remember {
        context.getSystemService(android.content.Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
    }
    val projectionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == Activity.RESULT_OK && result.data != null) {
            try {
                PlaybackSessionState.reset()
                val serviceIntent = Intent(context, PlaybackCaptureService::class.java).apply {
                    putExtra(PlaybackCaptureService.EXTRA_RESULT_CODE, result.resultCode)
                    putExtra(PlaybackCaptureService.EXTRA_PROJECTION_DATA, result.data)
                    putExtra(PlaybackCaptureService.EXTRA_API_KEY, apiKey.trim())
                    putExtra(PlaybackCaptureService.EXTRA_MODEL, model.trim())
                }
                ContextCompat.startForegroundService(context, serviceIntent)
            } catch (e: Exception) {
                PlaybackSessionState.setRecording(false)
                PlaybackSessionState.setStatus("Не удалось запустить службу захвата: ${e.message}")
            }
        } else {
            PlaybackSessionState.setStatus("Захват системного звука отменён")
            PlaybackSessionState.setRecording(false)
        }
    }

    val permissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted && pendingStart) {
            pendingStart = false
            micStatus = "Разрешение получено. Нажмите «Начать» ещё раз."
        } else if (!granted) {
            pendingStart = false
            micStatus = "Нет разрешения на запись аудио"
        }
    }

    fun startSession() {
        if (apiKey.isBlank()) {
            showSettings = true
            if (audioSource == "playback") PlaybackSessionState.setStatus("Сначала укажите Gemini API key в настройках")
            else micStatus = "Сначала укажите Gemini API key в настройках"
            return
        }
        if (ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO)
            != PackageManager.PERMISSION_GRANTED) {
            pendingStart = true
            permissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
            return
        }
        if (audioSource == "playback") {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
                PlaybackSessionState.setStatus("Захват звука приложений требует Android 10 или новее")
                return
            }
            projectionLauncher.launch(projectionManager.createScreenCaptureIntent())
        } else {
            beginMicrophoneSession()
        }
    }

    MaterialTheme(
        colorScheme = darkColorScheme(
            background = Canvas,
            surface = SurfaceDark,
            primary = Accent,
            onBackground = MainText,
            onSurface = MainText
        )
    ) {
        Surface(modifier = Modifier.fillMaxSize(), color = Canvas) {
            Column(
                modifier = Modifier.fillMaxSize().padding(horizontal = 20.dp, vertical = 18.dp)
            ) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(modifier = Modifier.weight(1f)) {
                        Text("LIVE CAPTIONS", color = MainText, fontSize = 12.sp, fontWeight = FontWeight.Bold, letterSpacing = 2.sp)
                        Text("Речь в текст", color = SecondaryText, fontSize = 13.sp)
                    }
                    IconButton(onClick = { showSettings = !showSettings }) {
                        Icon(Icons.Default.Settings, contentDescription = "Настройки", tint = SecondaryText)
                    }
                }
                Spacer(Modifier.height(22.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("ИСТОЧНИК", color = SecondaryText, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                    Spacer(Modifier.width(12.dp))
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        RadioButton(selected = audioSource == "playback", onClick = { if (!isRecording) audioSource = "playback" })
                        Text("Звук приложений", color = MainText, fontSize = 12.sp)
                    }
                    Spacer(Modifier.width(8.dp))
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        RadioButton(selected = audioSource == "mic", onClick = { if (!isRecording) audioSource = "mic" })
                        Text("Микрофон", color = MainText, fontSize = 12.sp)
                    }
                }
                Spacer(Modifier.height(8.dp))
                if (showSettings) {
                    SettingsPanel(
                        apiKey = apiKey,
                        onApiKey = { apiKey = it },
                        model = model,
                        onModel = { model = it }
                    )
                    Spacer(Modifier.height(16.dp))
                }
                Row(
                    modifier = Modifier.fillMaxWidth()
                        .background(SurfaceDark, RoundedCornerShape(18.dp))
                        .padding(16.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Box(Modifier.size(9.dp).background(if (isRecording) Green else SecondaryText, CircleShape))
                    Spacer(Modifier.width(10.dp))
                    Text(status, color = SecondaryText, fontSize = 13.sp, modifier = Modifier.weight(1f))
                    Text(if (isRecording) "LIVE" else "IDLE", color = if (isRecording) Green else SecondaryText, fontSize = 11.sp, fontWeight = FontWeight.Bold)
                }
                if (audioSource == "playback") {
                    Text(
                        "Вход PCM $playbackAudioSampleRate Гц · RMS $playbackAudioLevel% · пик $playbackAudioPeak% · блоки $playbackAudioChunks · WebSocket принял ${playbackAudioBytesQueued / 1024L} КБ",
                        color = if (playbackAudioPeak > 0) Green else SecondaryText,
                        fontSize = 11.sp,
                        lineHeight = 16.sp
                    )
                    Spacer(Modifier.height(12.dp))
                }
                Spacer(Modifier.height(14.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("СУБТИТРЫ", color = SecondaryText, fontSize = 11.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.5.sp)
                    Spacer(Modifier.weight(1f))
                    Text("${visibleLines.size} фрагм.", color = SecondaryText, fontSize = 11.sp)
                }
                Spacer(Modifier.height(10.dp))
                Surface(
                    modifier = Modifier.weight(1f).fillMaxWidth(),
                    color = SurfaceDark,
                    shape = RoundedCornerShape(20.dp)
                ) {
                    if (visibleLines.isEmpty() && visibleInterim.isBlank()) {
                        Box(Modifier.fillMaxSize().padding(24.dp), contentAlignment = Alignment.Center) {
                            Column(horizontalAlignment = Alignment.CenterHorizontally) {
                                Icon(Icons.Default.Mic, contentDescription = null, tint = SurfaceRaised, modifier = Modifier.size(42.dp))
                                Spacer(Modifier.height(12.dp))
                                Text("Здесь появится распознанная речь", color = SecondaryText, fontSize = 14.sp)
                                Spacer(Modifier.height(5.dp))
                                Text("Нажмите кнопку записи ниже", color = SecondaryText.copy(alpha = .65f), fontSize = 12.sp)
                            }
                        }
                    } else {
                        LazyColumn(
                            modifier = Modifier.fillMaxSize().padding(16.dp),
                            verticalArrangement = Arrangement.spacedBy(12.dp)
                        ) {
                            items(visibleLines) { line ->
                                Text(line, color = MainText, fontSize = 16.sp, lineHeight = 24.sp)
                            }
                            if (visibleInterim.isNotBlank()) {
                                item { Text(visibleInterim, color = Accent.copy(alpha = .8f), fontSize = 16.sp, lineHeight = 24.sp) }
                            }
                        }
                    }
                }
                Spacer(Modifier.height(16.dp))
                Button(
                    onClick = { if (isRecording) stopSession() else startSession() },
                    modifier = Modifier.fillMaxWidth().height(58.dp),
                    shape = RoundedCornerShape(16.dp),
                    colors = ButtonDefaults.buttonColors(
                        containerColor = if (isRecording) Color(0xFF49252B) else Accent,
                        contentColor = if (isRecording) Red else Color(0xFF07111F)
                    )
                ) {
                    Icon(if (isRecording) Icons.Default.MicOff else Icons.Default.Mic, contentDescription = null)
                    Spacer(Modifier.width(9.dp))
                    Text(if (isRecording) "Остановить запись" else "Начать запись", fontSize = 15.sp, fontWeight = FontWeight.SemiBold)
                }
                Spacer(Modifier.height(8.dp))
                Text(
                    if (audioSource == "playback") "Захват продолжится в фоне; Android покажет постоянное уведомление." else "Аудио микрофона передаётся в Google Gemini.",
                    color = SecondaryText.copy(alpha = .65f),
                    fontSize = 11.sp,
                    modifier = Modifier.align(Alignment.CenterHorizontally)
                )
            }
        }
    }
}

@Composable
private fun SettingsPanel(
    apiKey: String,
    onApiKey: (String) -> Unit,
    model: String,
    onModel: (String) -> Unit
) {
    Column(
        modifier = Modifier.fillMaxWidth().background(SurfaceDark, RoundedCornerShape(18.dp)).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        Text("НАСТРОЙКИ GEMINI", color = SecondaryText, fontSize = 11.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.sp)
        Text("API key", color = MainText, fontSize = 13.sp)
        OutlinedTextField(
            value = apiKey,
            onValueChange = onApiKey,
            modifier = Modifier.fillMaxWidth(),
            singleLine = true,
            placeholder = { Text("Вставьте ключ Google AI Studio") },
            visualTransformation = androidx.compose.ui.text.input.PasswordVisualTransformation()
        )
        Text("Модель Live API", color = MainText, fontSize = 13.sp)
        OutlinedTextField(
            value = model,
            onValueChange = onModel,
            modifier = Modifier.fillMaxWidth(),
            singleLine = true
        )
        Text(
            "Ключ хранится только в памяти приложения и исчезает после его закрытия. Не передавайте APK с собственным ключом.",
            color = SecondaryText,
            fontSize = 11.sp,
            lineHeight = 16.sp
        )
    }
}
