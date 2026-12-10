# LiveCaptions for Android

This is a **standalone Android client**. It does not depend on the Windows desktop application, its SQLite database, VB-CABLE, or a local network connection.

## Current scope

- Native Android UI built with Kotlin and Jetpack Compose.
- Microphone capture through Android `AudioRecord` at 16 kHz, mono, PCM 16-bit.
- Streaming audio to Gemini Live over a secure WebSocket.
- Live and final input transcription display.
- API key entry in app settings; the key is held in memory and is not persisted.
- Android runtime microphone permission.

## Build

Requirements: Android Studio Ladybug or newer, JDK 17, Android SDK 35.

1. Open the repository root in Android Studio.
2. Allow Gradle sync to finish.
3. Run the `app` configuration on an Android 8.0+ device or emulator with a microphone.
4. Open settings, paste a Google AI Studio API key, and select the Live model available to your API project.
5. Start recording and grant microphone access.

## Gemini API notes

The Android client uses the Gemini Developer API Live WebSocket endpoint (API v1beta). The default model is the same model name configured by the desktop application: `gemini-3.5-transcribe-live`. Model availability and Live API access depend on the Google account, project, and current API rollout. If the model is unavailable, enter a currently supported Live model name in settings.

Audio is sent as 16 kHz mono PCM. The client requests input-audio transcription and renders both interim and final text. This mobile implementation does not reuse the desktop Python SDK.

## Security

The API key is entered by the device owner and kept in process memory only. It is not written to SharedPreferences, files, logs, or source code. This is safer than embedding a shared key in an APK, but a client-side key can still be extracted from a running process or intercepted on a compromised device. For a public release, use a small authenticated backend to mint short-lived tokens rather than distributing a long-lived API key.

## Current limitations

This is the first Android implementation, not a feature-complete port of the Windows desktop app:

- Android captures the phone microphone only. It does not capture arbitrary app/system audio; Android restricts that capability and requires a separate MediaProjection flow with user consent.
- No screen scanning, Ollama integration, or local Whisper model is included yet.
- Recording is foreground-only. Background recording and a persistent foreground service need a separate UX and Android service implementation.
- Transcript history is kept in the current screen session only; durable session storage/export is not included yet.
- Custom glossary support is not wired to the Live API yet.

The original Windows application remains unchanged.
