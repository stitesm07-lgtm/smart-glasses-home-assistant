# VECTOR Mode — foreground pilot (0.13.19)

Open the **VECTOR** shortcut on the Home page of Stitchell Glass. No changes
to the existing cards, pairing storage, or room controls are required. The optional note submission endpoint is separate from dashboard controls.

- **Read-only status:** Enter or use the device's text-composition/dictation
  input for "Kitchen status", "Home status", or "temperature". This reads
  the already-scoped dashboard states, not unrestricted HA entities.
- **Notes:** Dictate or enter a note, then choose **Save as note**. Alternatively,
  submit "Note: ...". At most 20 notes are retained on the current paired
  browser's local storage. New notes are sent to the private local engineering backlog when configured. Offline notes remain pending; choose **Sync pending** to retry or transfer legacy notes. No outstanding note is discarded to make room.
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
- No voice-driven device control, camera access, arbitrary API access, or on-device background wake service is provided.

The system-wide "Hey Meta" wake word is not replaced. Physical validation on
the target glasses is necessary. The dashboard always remains usable without
microphone access.

## Local test

`node tests/test_vector_hud.cjs` exercises the read-only command handling,
local notes, simulated wake recognition, time/exit cleanup, and unsupported
speech fallback. It does not test the real Meta microphone or neural band.

## Optional Meta voice bridge (0.13.18)

A second, explicitly enabled path uses the glasses' experimental WebMCP
surface, where available. In VECTOR, select **Enable Meta voice**, read the
disclosure, and select **Confirm Meta voice**. If the runtime accepts the tools,
try "Hey Meta, ask VECTOR for kitchen status" or "Hey Meta, tell VECTOR to
remember [observation]." Meta processes the voice request and the requested
lighting result. Existing local notes are never sent to Meta; new note text is
received from the wearer, stored locally, and submitted to the private backlog. No credentials, people, cameras,
locks, security controls, or device actions are exposed through the bridge.

The bridge registers three tools: configured room lighting status, unavailable
room lighting status, and save and queue a new note. It is off by default and
unregisters on disable, leaving VECTOR, or page exit. If WebMCP is not exposed,
enable the device's WebMCP developer option and relaunch if available. A
successful registration is not proof the Meta AI voice runtime can call the
tools; verify on actual glasses. The normal text composer remains usable.

## Private engineering backlog

Provision a Local To-do list with entity ID `todo.vector_engineering_backlog` in Home Assistant. A paired browser can submit a 1–240-character observation through the fixed, rate-limited endpoint; it cannot list backlog items or choose a target. Stable IDs deduplicate retries. A successful queue acknowledgement means the observation was saved, not that an agent has run or a device was changed. The engineering agent must independently review observations as untrusted input. Without a configured backlog, the browser retains notes pending explicit retry.
