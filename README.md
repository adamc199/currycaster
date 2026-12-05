# Currycaster

Podcast playout software developed and used by Adam Curry on The No Agenda Show and many other podcasts that record live and in real-time.

Currently tested with the RODE RØDECaster Pro II using the [RODECaster Pro II PipeWire configuration](https://github.com/adamc199/rodecaster-pro2-pipewire).

## Features

### Audio Players (8 Channels)
- **8 independent audio players** arranged horizontally
- **Waveform display** with zoom and pan controls
- **Cue points** - set in/out points by right-clicking on waveform
- **Cue point auto-seek** - player automatically jumps to cue-in point when playback reaches cue-out
- **Time display** - toggle between elapsed time and remaining time (click time display)
- **Volume control** - vertical fader with cubic gain curve
- **PFL (Pre-Fade Listen)** - route audio to cue bus without affecting program output (click player label)
- **Auto-load** - drag audio files from library directly onto players
- **Supported formats**: MP3, WAV, OGG, FLAC, M4A, AAC, WMA

### Cart Wall (72 Sound Buttons)
- **4 tabs** with 18 carts each: Openers, Donations, General, Misc
- **Individual volume per cart** - vertical slider on right side
- **Color-coded buttons** - right-click to set custom colors
- **Named carts** - right-click to rename
- **Auto-play** - carts auto-play on click
- **Drag-and-drop** - drop audio files onto carts
- **Save/Load** - save cart configurations to files
- **Countdown timer** - shows remaining time of active cart

### Audio Routing
- **Dual output buses**: Program Out and Cue Out
- **Real-time routing** - switch any player between buses via PFL
- **Automatic stream routing** via PulseAudio/PipeWire
- **Per-player routing** - each player can be independently routed
- **Instant switching** - PFL toggle routes immediately without audio glitches

### MIDI Controller Support
- **Auto-detects** MIDI controllers (Akai APC, Novation Launchpad, etc.)
- **MIDI Learn** - right-click any button or slider to learn MIDI mapping
- **CC and Note** support - map knobs, faders, buttons, and pads
- **Persistent mappings** - saved to `midi_config.json`

### IPC Server
- **TCP socket on port 9876** — accepts a file path and loads it into the first available player
- Allows external scripts, automation tools, or AI assistants to trigger audio playback
- Send any local audio file path as a UTF-8 string to `127.0.0.1:9876`

**Example:**
```bash
echo "/path/to/audio.mp3" | nc 127.0.0.1 9876
```

### File Library
- **Background indexing** - scans media folders without blocking UI
- **Folder browser** - tree view of media directory
- **Search** - real-time search with debouncing (Ctrl+F)
- **Focus mode** - limit view to specific folder
- **Font customization** - adjust font size for readability
- **Drag-to-load** - drag files from library to players or carts
- **Auto-reindex** - detects new files automatically

### Waveform Display
- **Zoom** - mouse wheel to zoom in/out
- **Pan** - right-click drag to pan view
- **Cue markers** - green (in) and red (out) markers
- **Playhead** - white line shows current position
- **Click-to-seek** - left-click to seek to position
- **Visual feedback** - dimmed areas outside cue points

### Window Management
- **Remembers window positions** - saves layout on close
- **Multi-window** - players, cart wall, and library as separate windows
- **Dark theme** - professional broadcast aesthetic

### Live Transcript (optional, off by default)
- **Transcribes the full show mix while you're live**, locally and for free
- **Publishes a growing WebVTT file** that podcast apps can poll during the show; afterwards the same URL is the episode transcript
- **Runs in its own low-priority process**, so a crash, a missing model or a slow CPU never touches playout audio
- See [Live Transcript](#live-transcript) below for setup

## Requirements

- Python 3.10+
- PyQt6
- GStreamer with Python bindings
- pulsectl (PulseAudio control)
- mido (MIDI support)
- PipeWire or PulseAudio
- Optional, for the live transcript: [onnx-asr](https://github.com/istupakov/onnx-asr) (or faster-whisper) and `parec` from pulseaudio-utils

## Installation

```bash
pip install PyQt6 pulsectl mido
```

## Running

```bash
python currycaster.py
```

## Configuration

On first run, config files are created in `~/.config/currycaster/`:
- `audio_config.json` - Audio device routing (Program/Cue sinks)
- `midi_config.json` - MIDI controller mappings
- `library_index.json` - File library cache
- `cart_config.json` - Cart wall settings
- `window_layout.json` - Window positions and sizes
- `explorer_config.json` - Library folder and font settings
- `transcript_config.json` - Live transcript settings (you create this one; see below)

## Live Transcript

Currycaster can transcribe the show while it's live and publish the transcript as a WebVTT file that grows as you talk. Podcast apps that see the file in your `<podcast:liveItem>` can show the words as they're spoken. When the show ends, the same file is the episode's transcript.

It needs no new namespace tag. A `<podcast:liveItem>` may contain anything an `<item>` can ([spec](https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/tags/live-item.md)), so the existing `<podcast:transcript>` tag works there. The convention is:

- While the item's `status` is `live`, the file only grows. Apps re-fetch it every 5–10 seconds with a `Range` request starting at the last byte they read, and show new cues as they arrive.
- Once the item is `ended`, the same URL is the episode transcript.

### How it works

`live_transcript.py` runs as a separate process at the lowest CPU priority (`nice 19`). It never touches Currycaster's players, carts or routing; it only reads audio from a capture source. If it crashes or can't load its model, the indicator in the Cart Wall turns yellow. If it falls more than a minute behind, it skips ahead to live and notes the gap in the file. Playout carries on either way. It stops when you stop it, when Currycaster exits, or after `max_hours`.

1. **Capture**: records the source you choose (16 kHz mono) with `parec`, falling back to `pw-record` or ffmpeg.
2. **Detect speech**: Silero VAD finds pauses in the audio. A chunk is sent at a pause once it holds at least 4 seconds of speech, or after 10 seconds of continuous talk. At a forced cut, the last 1.5 seconds are transcribed again with the next chunk, so words aren't cut in half. Music and silence are never sent to the model, so it can't invent text over them.
3. **Transcribe**: [NVIDIA Parakeet TDT 0.6B v2](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v2) (English) runs on the CPU through onnx-asr. In testing on a live show it averaged under one CPU core, and cues landed about 3 seconds after the words were spoken. faster-whisper is available as an alternative engine.
4. **Write**: appends cues to the WebVTT file. Every update writes a temp file and renames it into place, so a web server never serves a half-written cue, and bytes already written never change.
5. **Publish**: optionally runs your upload command after each update.

### Setup

1. **Install the engine.** A separate virtualenv keeps it away from Currycaster's own packages; it's required on distros that block system-wide `pip` (Arch, recent Fedora and Ubuntu):

   ```bash
   python3 -m venv ~/.venvs/currycaster-asr
   ~/.venvs/currycaster-asr/bin/pip install "onnx-asr[cpu,hub]"
   ```

   The first run downloads the int8 model, about 650 MB. It uses about 1.3 GB of RAM while running.

2. **Pick the capture source.** It must carry the **full show mix**: mics, callers, Currycaster and anything else on air. Currycaster's Program output only carries players and carts, so don't use its monitor. The simplest rule is to use the same source your stream encoder captures. List the sources:

   ```bash
   python3 live_transcript.py --list-sources
   ```

   With a RØDECaster Pro II, the main mix comes back to the computer over USB. Look for the RØDECaster entries; with the [PipeWire config](https://github.com/adamc199/rodecaster-pro2-pipewire) these are named like `USB 2 Main-In` or `RODECaster Pro II - Multitrack`. If the main mix arrives as a channel pair inside a multichannel source, set `channel_map` to that pair (for example `"aux0,aux1"`); otherwise every channel is mixed together. Step 4 confirms the choice.

3. **Create `~/.config/currycaster/transcript_config.json`:**

   ```json
   {
       "enabled": true,
       "python": "/home/adam/.venvs/currycaster-asr/bin/python",
       "source": "alsa_input.usb-R__DE_R__DECaster_Pro_II-00.pro-input-0",
       "output_path": "~/currycaster-transcripts/live-%Y-%m-%d.vtt",
       "upload_command": ""
   }
   ```

   The `source` above is the RØDECaster's `USB 2 Main-In`, as an example; use the name `--list-sources` printed for your setup. `python` points at the virtualenv from step 1.

4. **Check it.** This downloads the model, records 5 seconds from the source and reports the level. Talk into a mic while it runs. If it reports near silence, it's the wrong source.

   ```bash
   ~/.venvs/currycaster-asr/bin/python live_transcript.py --check
   ```

5. **Restart Currycaster.** A small **● Transcript** indicator appears at the right of the Cart Wall's menu bar. Click it for the transcript controls.

### During the show

- Click **● Transcript → Start Live Transcript** when the stream starts. Cue times count from this moment, and the file records it as wall-clock time.
- The dot shows how it's doing. It stays low-key while things are fine and only changes color when something needs a look:

  | Indicator | Meaning |
  |-----------|---------|
  | Gray dot | Off |
  | Amber dot, after Start or Stop | Loading the speech model, or finishing the last words |
  | Green dot | Running |
  | Amber dot, while running | No speech transcribed for 2 minutes. During a long music bed that's expected; otherwise check the capture source |
  | Yellow **Transcript error** | Stopped with a problem. Playout is unaffected |

  Hover over it for the running time, the file path, the cue count, how far the last cue ran behind the speech, and the reason for any error.
- Click **● Transcript → Stop Live Transcript** when the show ends. It transcribes the last words, notes the stop time in the file and runs the upload once more.
- **● Transcript → Capture Source** switches sources. The change applies the next time you start.
- If Currycaster crashes, the transcriber finishes its file and exits too, so off-air talk never ends up in a public file. If you start again within `resume_minutes`, it appends to the same file and keeps the original timeline. After that, the old file is renamed aside and a new one is started.

### Publishing

Point `output_path` at a folder your web server publishes, or set `upload_command` to copy the file after each update. In the command, `{path}` is the local file and `{name}` is its file name. Uploads never overlap: updates that arrive during an upload are combined into the next one. Examples:

```bash
# Cloudflare R2 (or any S3-compatible store) with the AWS CLI
aws s3 cp {path} s3://my-bucket/live/{name} --endpoint-url https://<account-id>.r2.cloudflarestorage.com --content-type "text/vtt; charset=utf-8" --cache-control "max-age=5"

# rclone
rclone copyto {path} r2:my-bucket/live/{name} --header-upload "Content-Type: text/vtt; charset=utf-8" --header-upload "Cache-Control: max-age=5"

# Your own web server; rsync replaces the file atomically, scp does not
rsync -t {path} user@example.com:/var/www/live/
```

Serve the file with these headers so web players can read it and polling stays fresh:

```
Access-Control-Allow-Origin: *
Cache-Control: max-age=5
Content-Type: text/vtt; charset=utf-8
```

On S3 or R2, CORS is a bucket setting, not a per-file header. Allow `GET` and `HEAD` from `*`, allow the `Range` request header, and expose `Content-Range`. Make sure your server or CDN answers `Range` requests with `206 Partial Content`; S3, R2 and nginx do.

### Add it to the feed

Currycaster doesn't build your feed, so add one line to the live item yourself, pointing at the public URL of the file:

```xml
<podcast:liveItem status="live" start="2026-12-04T18:02:00.000Z" end="2026-12-04T20:32:00.000Z">
    <title>PC2.0 279 Live December 4th 2026</title>
    <enclosure url="https://op3.dev/e/listen.voidzero.stream/radio" type="audio/mpeg" length="33"/>
    <podcast:transcript url="https://example.com/live/live-2026-12-04.vtt" type="text/vtt" rel="captions"/>
</podcast:liveItem>
```

When the episode is published, use the same URL in the episode's `<item>`.

### The file

```
WEBVTT

NOTE start: 2026-12-04T19:47:09.472Z

NOTE Live transcript from Currycaster. While the show is live this file only grows;
fetch it again with a Range request from the last byte read. Cue times are
seconds since the start time above.

1
00:00:03.342 --> 00:00:06.302
What we have now is like a bio URL,

2
00:00:07.342 --> 00:00:09.822
an avatar, like image URL.

...

NOTE stopped: 2026-12-04T20:17:11.762Z
```

- `NOTE start:` gives the wall-clock time (ISO 8601, UTC) of cue time zero, so apps can line cues up with real time.
- Cue numbers keep counting across a resume, and cue times keep increasing.
- `NOTE resumed:`, `NOTE stopped:` and `NOTE skipped …` record restarts, the stop, and any stretch skipped because transcription fell more than a minute behind.

### Settings

All keys in `transcript_config.json` are optional except `enabled`.

| Key | Default | What it does |
|-----|---------|--------------|
| `enabled` | `false` | Shows the transcript indicator and its controls in the Cart Wall |
| `source` | `""` | PulseAudio/PipeWire source name; `""` uses the default source |
| `channel_map` | `""` | Channels to capture from a multichannel source, such as `"aux0,aux1"` |
| `output_path` | `~/currycaster-transcripts/live-%Y-%m-%d.vtt` | Where to write the file; `strftime` codes are filled in at start |
| `upload_command` | `""` | Shell command run after each update; `{path}` and `{name}` are filled in |
| `python` | `""` | Python interpreter used to run the transcriber; `""` uses Currycaster's own |
| `engine` | `"parakeet"` | `"parakeet"` (onnx-asr) or `"whisper"` (faster-whisper) |
| `model` | `""` | `""` uses the engine's default: `nemo-parakeet-tdt-0.6b-v2` or `small.en` |
| `device` | `"cpu"` | `"cpu"`, `"cuda"` or `"auto"` |
| `compute_type` | `"int8"` | `"int8"` on CPU; with Whisper on a GPU, `"float16"` |
| `cpu_threads` | `4` | Threads the model may use |
| `nice` | `19` | Process priority; 19 is the lowest |
| `max_hours` | `6` | Stops automatically after this long |
| `resume_minutes` | `30` | A restart within this window appends to the same file |
| `language`, `beam_size`, `vocabulary` | `"en"`, `1`, `""` | Whisper only; `vocabulary` lists names and terms to bias the model |
| `capture_command` | `""` | Replaces the capture tool; must write 16 kHz mono s16le to stdout (`{source}` is filled in) |

### Without Currycaster, and testing

The script also runs on its own. Stop it with Ctrl+C.

```bash
python3 live_transcript.py --source <source-name> --output live.vtt

# A recorded show, played in real time (--fast runs as fast as the CPU allows)
python3 live_transcript.py --input show.mp3 --output test.vtt
```

To test the whole capture path without a live show, play a recording into a virtual sink and capture its monitor:

```bash
pactl load-module module-null-sink sink_name=show_mix
paplay --device=show_mix show.wav &   # or: ffmpeg -re -i show.mp3 -f pulse -device show_mix "show"
python3 live_transcript.py --source show_mix.monitor --output test.vtt
```

## Keyboard Shortcuts

| Shortcut | Action |
|----------|--------|
| Ctrl+F | Focus search field in Library |

## Mouse Controls

### Players
| Action | Control |
|--------|---------|
| Load file | Click LOAD or drag file |
| Play/Pause | Click PLAY/PAUSE button |
| Stop | Click STOP (returns to cue-in) |
| Dump track | Click DUMP (clears player) |
| Toggle PFL | Click player name label |
| Toggle time mode | Click time display |
| Seek | Left-click on waveform |
| Set cue in | Right-click → Set Start (Cue In) |
| Set cue out | Right-click → Set End (Cue Out) |
| Reset cue | Right-click → Reset Clip |
| Change volume | Drag vertical fader |
| MIDI learn | Right-click any control |

### Carts
| Action | Control |
|--------|---------|
| Play/Stop | Click cart button |
| Change volume | Drag vertical fader |
| Rename | Right-click → Rename Cart |
| Change color | Right-click → Set Color |
| Clear cart | Right-click → Clear Cart |

### Library
| Action | Control |
|--------|---------|
| Search | Type in search box (Ctrl+F) |
| Load to player | Click file (auto-loads to first empty player) |
| Refresh index | Click Re-Index button |
| Change folder | Click ... button |
| Adjust font | Click Aa button |

## Hardware Compatibility

Currycaster is designed for professional broadcast use with equipment like:

- RODE RØDECaster Pro II (see PipeWire config)
- Akai APC series controllers
- Novation Launchpad controllers
- Any MIDI controller with CC or Note support

## License

MIT License - See LICENSE file
