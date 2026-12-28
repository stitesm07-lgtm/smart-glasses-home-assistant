# VECTOR Mode — foreground pilot (0.13.16)

Open the **VECTOR** shortcut on the Home page of Stitchell Glass. No changes
to the existing cards, pairing storage, HA proxy API, or room controls are
required.

- **Read-only status:** Enter or use the device's text-composition/dictation
  input for "Kitchen status", "Home status", or "temperature". This reads
  the already-scoped dashboard states, not unrestricted HA entities.
- **Notes:** Dictate or enter a note, then choose **Save as note**. Alternatively,
  submit "Note: ...". At most 20 notes are retained on the current paired
  browser's local storage. These notes are not synchronized or delivered to an
  engineering agent.
- **Mic check:** Explicitly request microphone permission, then speak for
  approximately six seconds. The app calculates an audio-level measurement
  locally; it does not record or transmit the microphone data.
- **Arm Hey Vector:** This optional experiment requires the web runtime to
  expose on-device SpeechRecognition and a ready English language model.
  It uses a strict leading phrase match, not the custom openWakeWord model.
  Say "Hey Vector" followed by an optional supported command. Listening
  stops after the command, at the 90-second timeout, when stopped,
  on exit, on page hide, or when the pairing is invalidated.
  No automatic download or remote speech-recognition fallback is used.
- **If speech recognition is unavailable:** Use the Meta text composer,
  selecting the input with Neural Band or touchpad. Microphone availability
  also depends on your platform permissions, developer verification, and
  device software. A standard URL shortcut may not be eligible for capture.
- No voice-driven device control, backend changes, camera access, new API
  permissions, or on-device background wake service are provided in this pilot.

The system-wide "Hey Meta" wake word is not replaced. Physical validation on
the target glasses is necessary. The dashboard always remains usable without
microphone access.

## Local test

`node tests/test_vector_hud.cjs` exercises the read-only command handling,
local notes, simulated wake recognition, time/exit cleanup, and unsupported
speech fallback. It does not test the real Meta microphone or neural band.
