# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/).

## [Unreleased]

### Added

- `bench/timing.py` measures how far each engine is from the true start of every
  word. `bench/make_clips.ps1` creates the clips with the voices of Windows.

### Changed

- whisper.cpp word times now come from its DTW alignment. On the benchmark
  (base model) the median error goes from 96 to 26 ms and the words more than
  0.2 s off from 24% to 4%. Custom models keep the previous times.

### Fixed

- The first word after a pause no longer lights up before the pause, when
  Whisper starts it on the tail of the previous phrase.

## [0.2.0] - 2026-12-14

### Added

- `wordcaps restyle`: regroup a captions file for another style without
  transcribing again. Capitals, punctuation and caption lengths follow the new
  style, and typos fixed by hand stay fixed.
- Captions files keep the original words under `source`. Files written by 0.1
  still work, and 0.1 can read the new ones.
- `--vocab "Name, Other Name"` on `burn` and `transcribe`, to get names and
  technical terms spelled right.
- A note when a captions file is used with a style it was not grouped for.
- The test suite runs on Windows too, and CI transcribes with a real
  faster-whisper model.

### Fixed

- faster-whisper backend: transcription crashed with recent PyAV releases
  (`open() got an unexpected keyword argument 'metadata_errors'`).
- Windows: videos with some accented or non-Latin file names crashed `burn`,
  `preview` and `sheet`, and `wordcaps export` crashed on non-Latin text when
  sent to a file or a pipe.
- Windows: when ffmpeg stops early its error is shown instead of a traceback.
- ASS export: the caption stays on screen during pauses between its words
  (thanks to [@ahjin2](https://github.com/ahjin2)).
- faster-whisper backend: hyphenated words ("word-by-word") are joined into one
  word instead of being split into pieces across captions.
- faster-whisper backend: a model that cannot be downloaded or loaded now gives
  a short, actionable error instead of a Python traceback.

## [0.1.0] - 2026-09-21

### Added

- `wordcaps burn`: transcribe a video and burn in word-by-word karaoke captions
  in a single ffmpeg pass, with an editable JSON captions file.
- Silence-aware transcription: speech is detected from the loudness envelope
  and transcribed segment by segment, so leading silence cannot shift words.
- Word edges snapped onto speech onsets and offsets, with a log of every change
  and a warning for words far from any speech.
- Speech coverage check on the finished video (`wordcaps verify`, run
  automatically after `burn`).
- Backends: whisper.cpp (with automatic CPU fallback) and faster-whisper.
- Six style presets (`reel`, `box`, `pop`, `ocean`, `landscape`, `minimal`),
  TOML styles with `extends`, `--set` overrides and emphasis words.
- `--overlay-only` export as ProRes 4444 with alpha for video editors.
- SRT, WebVTT and ASS export; the ASS keeps the per-word highlight.
- `preview`, `sheet`, `styles`, `models` and `doctor` commands.
- Resumable model downloads.
