# Stitchell Music on Glass (0.13.25)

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
- **Link rooms** links an idle online compatible room to an idle, ready, playing, or paused group leader
  or disconnects an existing follower. Confirm by tapping again. Select the leader or a verified follower; connection status is checked against the actual group roster. The two LG TV outputs can explicitly open Stitchell Music, or wake the selected TV and open it, before linking. These actions require confirmation and wait for the music output to report ready. No TV power toggle, arbitrary target, queue replacement or compatibility fallback is automatically invoked. Busy/unknown groups fail closed.
- The fixed paired-glasses route accepts only room/action keys, checks fresh
  HA player state and features (including native IntFlag capability values), and uses generic media_player services.
  Existing pairing and VECTOR note behavior are unchanged.

**Search** opens a foreground catalog with the wearable's ordinary text
composer (including device dictation where supported). Search tracks or
playlists, or choose **My playlists** for the existing Music Assistant library.
Four results appear per page; library requests are paged. The catalog has an **Output** picker and **Link rooms** control. Changing output or explicitly linking/disconnecting rooms refreshes catalog tickets, keeps the search query, and requires a fresh playback confirmation. Offline outputs are labeled; they cannot play until ready. For the two LG TVs, choose Open TV music or Wake TV & open and confirm. An offline search selection can be refreshed in place when the same output reconnects, using the exact original item. Refresh only grants a new selection ticket; it never starts music. Unsupported native sync targets can be used through the existing Compatibility output if they are members. Search and browsing
never start playback. Selecting a result opens an explicit confirmation with
the currently selected output room and group status; choose Play now or Add to queue (the latter requires an
active or paused queue). Select an online Music Assistant room instead of the
raw Spotify player to play from the catalog. The catalog returns sanitized
metadata and short-lived, single-use pairing/room-bound selection tickets,
not raw playable URLs. Room membership is verified again before selection.
No new Spotify login, external generator, or TV app changes are required.
Queue transfer remains outside this release.

Checks: `node tests/test_catalog_hud.cjs`, `python tests/catalog_contract.py`,
`node tests/test_music_hud.cjs`, `python tests/music_contract.py`, `python tests/tv_music_contract.py`,
`node tests/test_vector_hud.cjs`, `python tests/vector_note_contract.py`.
These are local isolated tests, not physical speaker or Neural Band validation.
