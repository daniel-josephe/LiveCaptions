# LiveCaptions for Android

This is a **standalone Android client**. It does not depend on the Windows desktop application, its SQLite database, VB-CABLE, or a local network connection.

## Current scope

- Native Android UI built with Kotlin and Jetpack Compose.
- **Primary audio source: playback capture from other Android apps** using `AudioPlaybackCaptureConfiguration` and `MediaProjection`.
- Optional microphone capture through Android `AudioRecord`.
- 16 kHz, mono, PCM 16-bit audio streamed to Gemini Live over a secure WebSocket.
- Live and final input transcription display.
- API key entry in app settings; the key is held in memory and is not persisted.
- Android runtime audio permission and the system MediaProjection consent dialog for playback capture.

## Capturing headphone and speaker audio

The playback-capture API taps eligible audio inside Android's audio playback pipeline. It is not recording sound acoustically through the phone microphone, so the selected output route can be wired headphones, Bluetooth headphones, or the phone speaker.

1. Select **Звук приложений** in the app.
2. Start playback in the app you want to transcribe (browser, media player, etc.).
3. In LiveCaptions, tap **Начать запись**.
4. Grant Android's system capture permission.
5. Android starts a foreground service and displays a persistent LiveCaptions notification. Recording is hosted by the foreground service and can continue when the activity is backgrounded. Screen-off behavior and notification visibility depend on Android version, device policy, and notification permission. Use the notification's **Остановить** action when it is visible, or the in-app button to stop recording.

Android controls which app audio can be captured. The source app must allow playback capture (its capture policy and audio usage must permit it). Media and game audio are the intended categories. Calls/voice-communication streams, DRM-protected content, and apps that opt out may not be captured. If Android blocks the source, LiveCaptions cannot override that restriction. Captured audio may be silent for unsupported source apps; this is an OS restriction, not a headphone/speaker setting.

Playback capture is available on Android 10 (API 29) and newer. On older Android versions, use the optional microphone mode instead.

## Build

Requirements: Android Studio Ladybug or newer, JDK 17, Android SDK 35.

1. Open the repository root in Android Studio.
2. Allow Gradle sync to finish.
3. Run the `app` configuration on an Android 10+ device for playback capture, or Android 8.0+ for microphone mode.
4. Open settings, paste a Google AI Studio API key, and select the Live model available to your API project.
5. Select the audio source and start recording. Android will request microphone permission and, for playback capture, separate system capture consent.

## Gemini API notes

The Android client uses the Gemini Developer API Live WebSocket endpoint (API v1beta). The default model is the same model name configured by the desktop application: `gemini-3.5-transcribe-live`. Model availability and Live API access depend on the Google account, project, and current API rollout. If the model is unavailable, enter a currently supported Live model name in settings.

Audio is sent as 16 kHz mono PCM. The client requests input-audio transcription and renders both interim and final text. This mobile implementation does not reuse the desktop Python SDK.

## Security

The API key is entered by the device owner and kept in process memory only. It is not written to SharedPreferences, files, logs, or source code. This is safer than embedding a shared key in an APK, but a client-side key can still be extracted from a running process or intercepted on a compromised device. For a public release, use a small authenticated backend to mint short-lived tokens rather than distributing a long-lived API key.

## Current limitations

This is an initial Android implementation, not a feature-complete port of the Windows desktop app:

- Playback capture runs in a media-projection foreground service. Android or the user can revoke projection access or stop the service; notification visibility also depends on the Android 13+ notification permission.
- Android does not guarantee capture of every app. Source apps can opt out; communication audio and protected content are restricted by the OS.
- The API captures the device's eligible playback mix, not arbitrary Bluetooth hardware microphone input or a separate physical audio cable.
- No screen scanning, Ollama integration, or local Whisper model is included yet.
- Transcript history is kept in the current screen session only; durable session storage/export is not included yet.
- Custom glossary support is not wired to the Live API yet.

The original Windows application remains unchanged.
