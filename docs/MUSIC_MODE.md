# Stitchell Music on Glass (0.13.20)

Open **Music** on Home, Living Room, Kitchen or Master Bedroom. The wearable
player observes the same fixed Music Assistant endpoints as the existing
Stitchell Music TV apps and SH-05 Audio dashboard. It does not modify either
of those interfaces.

- Home selects current playback automatically; an entry from a room selects
  that room. **Rooms** changes the selected control target without moving
  or starting playback.
- Track title, artist, playback status, position and local room volume reflect
  reported HA state. Previous, Play/Pause, Next and volume steps are available
  when the selected player supports them.
- Transport follows a reciprocal, allowlisted group leader, while volume
  targets only the selected output. The Spotify tile does not issue transport
  commands when Music Assistant owns Spotify playback.
- **Link rooms** links an idle online compatible room to a playing group leader
  or disconnects an existing follower. Confirm by tapping again. No TV app
  launch, wake, arbitrary target, queue replacement or compatibility fallback
  is automatically invoked. Offline/busy/unknown groups fail closed.
- The fixed paired-glasses route accepts only room/action keys, checks fresh
  HA player state and features, and uses generic media_player services.
  Existing pairing and VECTOR note behavior are unchanged.

This release does not add catalog search, playlist browsing or queue transfer;
those can follow once physical transport and compatibility have been tested.

Checks: `node tests/test_music_hud.cjs`, `python tests/music_contract.py`,
`node tests/test_vector_hud.cjs`, `python tests/vector_note_contract.py`.
These are local isolated tests, not physical speaker or Neural Band validation.
