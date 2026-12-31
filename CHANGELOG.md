# Changelog

## 2026-12-31 numbers, app launcher and pill

### Added

- Smart local dictation writes spoken numbers as digits: "three to one" -> "3 to 1",
  "question twenty seven" -> "question 27", "five point five" -> "5.5",
  "fifty percent" -> "50%". "one" stays a word unless it is clearly a number
  ("step one", "one dollar", "one or two"). On 400 older dictations it made 266
  changes and no wrong "1".
- Vaani is in the app search (Super, then "Vaani"), with its own icon. Opening
  it shows "Vaani is on" for a few seconds, or "Vaani is already on".
- Vaani runs as the `vaani` user service and starts again by itself after a
  crash or a low-memory kill. Login autostart and releases use the service.

### Changed

- The pill is flat smoked black instead of shiny glass. Both buttons have the
  same size and style and sit on the centres of the rounded ends, so the gap
  around them is even. The timer is centred and no longer tinted blue.

### Fixed

- Pausing a meeting no longer hides the meeting pill after 1.5 seconds.
- Numbers: "around two fifty orders" is 250, not 2:50; "thirty second timeout"
  stays a duration; "twenty thirty" is not a year; "one" after a sentence break
  or before "of"/"is" stays a word.

## 2026-12-26 local Parakeet dictation

Measured on 53 archived English dictations (5,838 words, Groq text as reference).

### Added

- Parakeet TDT 110M writes local English dictation: 11.8% word error rate,
  against 32.6% with Shruti. It hears three seconds before each packet.
- The language of each packet comes from Parakeet's own output, so there is no
  separate language model. Whisper Swift writes Hinglish.
- A pause of 0.25 seconds starts transcription early, so release often has
  nothing left to do.
- Spoken web and email addresses are written as addresses.
- Local dictation keeps audio and text for 48 hours, like cloud dictation.

### Changed

- Thinking pauses no longer add a full stop at each cut, and a cut inside a word
  no longer splits it ("come te" for "complete"). Packets are joined at a word
  both heard. On 37 older dictations wrong full stops fell from 156 to 85, with
  the same word error rate.
- The Hinglish model loads while the user talks. A single doubtful short clip
  counts as English.
- Shruti is now the fallback. `VAANI_LOCAL_MODEL=shruti` restores it.
- Very short Hinglish clips no longer come back as "BBBB" or as a repeated
  sentence.
- An optional local file, `swift/words.json`, lists words that the Hinglish
  model avoids or blanks, so that dictation keeps them.
- A recording without words pastes nothing. The fallback model invented a word.

## 2026-12-25 TrackPoint driver reload

### Fixed

- Middle button stopped working after the TrackPoint driver was reloaded. The
  recreated device got a new X id and default button scrolling, but Vaani read
  both only at startup. It now looks the TrackPoint up again on device changes.

## 2026-11-10 dictation speed and accuracy

Root causes came from the 48-hour chunk archive, logs, and history.

### Fixed

- Lost last words. The silence trim used three times the clip's noise
  floor; on this microphone that cut soft trailing speech. Speech detection
  now uses Silero VAD and keeps soft word endings.
- Invented words during pauses. Packets with no speech were sent to Whisper,
  which returned text such as "Undertekster av Amara.org-gemenskapen",
  "Takk for ating med", or the Hindi prompt ("bhej doonga, phir dashboard
  check kar dena"). These packets are no longer sent. English that Whisper
  labels as another language is kept without the Hindi retry. Known
  subtitle credits and repetition loops are removed.
- Slow transcription. Upload size dominated latency on this connection.
  Uploads use Opus instead of FLAC and drop long pauses. Packets are cut
  from 10 seconds instead of 20. A pause starts an early transcription, and
  a slow or rate-limited request also asks the backup model.
- Hindi and misdetected English. Whisper labelled accented English as Hindi or
  Marathi and pasted a Hindi translation; real Hindi came out garbled. Packets
  that Whisper does not label English now go to Gemini 2.5 Flash.
- No loud chime when dictation stops.
- Missing final words such as "or not?": a short last packet is sent with
  six seconds of the audio before it, and repeated words are removed.
- Learning while idle: Claude Code or Codex reviews recent transcripts;
  confirmed fixes for misheard names apply to later dictations.
- Accidental cancel. Esc must be pressed twice within 0.6 seconds.
- Pill buttons that did not respond. The pill could sit over the GNOME top
  bar, where GNOME Shell receives the clicks. The pill now stays inside the
  work area. A press on a button needs more movement to become a drag.
- Meeting transcripts with Hindi speech. Gemini word offsets are UTF-8 byte
  offsets; the code read them as character offsets, which moved text to
  the wrong speaker and dropped turns. Existing transcripts were rebuilt
  from the saved responses; the old files are kept as
  `transcript.pre-2026-11-10.md`.
- Meeting retries after a Gemini 429 now wake when the server allows,
  instead of after up to 30 minutes. The audio sweep keeps the saved
  Gemini responses.

## 2026-10-26 repository update

This update publishes the local changes made after the October 8 snapshot.
It does not install or activate a desktop release.

### Added

- Linux/X11 meeting capture through TrackPoint plus R.
- A separate meeting pill with waveform, elapsed time, pause, resume, and stop.
- Background Gemini transcription with speaker labels and Markdown timestamps.
- Saved meeting jobs with retry, crash recovery, and separate audio retention.
- A 48-hour dictation chunk archive with FLAC audio and transcript text.
- Recovery of available recordings after crashes and processing failures.

### Fixed

- PipeWire capture tail loss when recording stops.
- Dictation loss when capture reaches the ten-minute limit.
- Recorder cleanup that could stop another live Vaani process's recorder.
- Wrong-song assistant fallback for play commands.
- Audio startup and level-read overhead.
- Cancellation now removes the active temporary WAV.

### Documentation

- Updated the README for the current shortcuts, providers, meeting mode,
  release workflow, and local data retention.
- Clarified that logs and local archives can contain private speech data.
