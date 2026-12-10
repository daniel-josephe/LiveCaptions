package com.danieljosephe.livecaptions

import android.Manifest
import android.content.pm.PackageManager
import android.os.Bundle
import android.os.Build
import android.app.Activity
import android.content.Intent
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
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
import androidx.compose.foundation.text.BasicTextField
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
    var apiKey by remember { mutableStateOf("") }
    var model by remember { mutableStateOf("gemini-3.5-transcribe-live") }
    var status by remember { mutableStateOf("Готово к запуску") }
    var isRecording by remember { mutableStateOf(false) }
    var showSettings by remember { mutableStateOf(false) }
    var interim by remember { mutableStateOf("") }
    val lines = remember { mutableStateListOf<String>() }
    var client by remember { mutableStateOf<GeminiLiveClient?>(null) }
    var capture by remember { mutableStateOf<AudioCapture?>(null) }
    var playbackCapture by remember { mutableStateOf<PlaybackCapture?>(null) }
    var audioSource by remember { mutableStateOf("playback") }
    val projectionManager = remember { context.getSystemService(android.content.Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager }
    var pendingStart by remember { mutableStateOf(false) }

    fun stopSession() {
        capture?.stop()
        capture = null
        playbackCapture?.stop()
        playbackCapture = null
        client?.close()
        client = null
        isRecording = false
        interim = ""
        status = "Запись остановлена"
    }

    fun beginSession(projection: MediaProjection?) {
        lines.clear()
        interim = ""
        isRecording = true
        status = "Подключение к Gemini…"
        var audioStarted = false
        val live = GeminiLiveClient(
            apiKey = apiKey.trim(),
            model = model.trim(),
            onStatus = { message ->
                mainHandler.post {
                    status = message
                    if (message == "Gemini подключён" && !audioStarted) {
                        audioStarted = true
                        if (audioSource == "playback" && projection != null) {
                            playbackCapture?.start()
                        } else {
                            capture?.start()
                        }
                    }
                }
            },
            onTranscript = { text, final ->
                mainHandler.post {
                    if (final) {
                        lines.add(text)
                        interim = ""
                    } else interim = text
                }
            },
            onFailure = { message ->
                mainHandler.post {
                    status = message
                    isRecording = false
                    capture?.stop()
                    capture = null
                    playbackCapture?.stop()
                    playbackCapture = null
                }
            }
        )
        client = live
        if (audioSource == "playback" && projection != null) {
            playbackCapture = PlaybackCapture(
                projection = projection,
                onChunk = { bytes -> live.sendPcm16(bytes) },
                onError = { message -> mainHandler.post { status = message; stopSession() } }
            )
        } else {
            capture = AudioCapture(
                onChunk = { bytes -> live.sendPcm16(bytes) },
                onError = { message -> mainHandler.post { status = message } }
            )
        }
        live.connect()
    }

    val projectionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.StartActivityForResult()
    ) { result ->
        if (result.resultCode == Activity.RESULT_OK && result.data != null) {
            try {
                val projection = projectionManager.getMediaProjection(result.resultCode, result.data!!)
                beginSession(projection)
            } catch (e: Exception) {
                status = "Не удалось получить разрешение MediaProjection: ${e.message}"
                isRecording = false
            }
        } else {
            status = "Захват системного звука отменён"
            isRecording = false
        }
    }

    val permissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted && pendingStart) {
            pendingStart = false
            status = "Разрешение получено. Нажмите «Начать» ещё раз."
        } else if (!granted) {
            pendingStart = false
            status = "Нет разрешения на запись аудио"
        }
    }

    fun startSession() {
        if (apiKey.isBlank()) {
            status = "Сначала укажите Gemini API key в настройках"
            showSettings = true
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
                status = "Захват звука приложений требует Android 10 или новее"
                return
            }
            projectionLauncher.launch(projectionManager.createScreenCaptureIntent())
        } else {
            beginSession(null)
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
                Spacer(Modifier.height(14.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("СУБТИТРЫ", color = SecondaryText, fontSize = 11.sp, fontWeight = FontWeight.Bold, letterSpacing = 1.5.sp)
                    Spacer(Modifier.weight(1f))
                    Text("${lines.size} фрагм.", color = SecondaryText, fontSize = 11.sp)
                }
                Spacer(Modifier.height(10.dp))
                Surface(
                    modifier = Modifier.weight(1f).fillMaxWidth(),
                    color = SurfaceDark,
                    shape = RoundedCornerShape(20.dp)
                ) {
                    if (lines.isEmpty() && interim.isBlank()) {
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
                            items(lines) { line ->
                                Text(line, color = MainText, fontSize = 16.sp, lineHeight = 24.sp)
                            }
                            if (interim.isNotBlank()) {
                                item { Text(interim, color = Accent.copy(alpha = .8f), fontSize = 16.sp, lineHeight = 24.sp) }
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
                    if (audioSource == "playback") "Захват аудио других приложений. Android может блокировать отдельные источники." else "Аудио микрофона передаётся в Google Gemini.",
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
