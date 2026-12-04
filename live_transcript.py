#!/usr/bin/env python3
"""Currycaster live transcript.

Captures the full show mix from a PulseAudio/PipeWire source, transcribes it
locally (NVIDIA Parakeet through onnx-asr, or faster-whisper) and publishes a
WebVTT file that only grows while the show is live. Podcast apps poll the file (a Range request from the last
byte they read) and show new cues as they arrive. Once the show has ended, the
same URL is the episode transcript.

Currycaster runs this script as a separate, low-priority process, so a crash,
a missing model or a slow CPU can't reach playout audio. It also runs on its own:

    python3 live_transcript.py --list-sources
    python3 live_transcript.py --check
    python3 live_transcript.py --source <source-name> --output live.vtt
    python3 live_transcript.py --input recorded-show.mp3 --output test.vtt

Only the standard library is imported at module level. numpy and the speech
engine are imported when transcription starts, so Currycaster can import this
module for its config helpers without them installed.
"""
import argparse, json, logging, os, queue, re, resource, shlex, shutil, signal, subprocess, sys, tempfile, threading, time
from collections import namedtuple
from datetime import datetime, timezone

CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".config", "currycaster")
CONFIG_FILE = os.path.join(CONFIG_DIR, "transcript_config.json")
LOCK_FILE = os.path.join(CONFIG_DIR, "live_transcript.lock")

DEFAULTS = {
    "enabled": False,            # Currycaster only shows the Transcript menu when this is true
    "source": "",                # PulseAudio/PipeWire source carrying the full show mix ("" = default source)
    "channel_map": "",           # optional, e.g. "aux0,aux1" to pick the main-mix pair from a multichannel source
    "capture_command": "",       # optional override; must write s16le 16 kHz mono PCM to stdout ({source} is replaced)
    "output_path": "~/currycaster-transcripts/live-%Y-%m-%d.vtt",  # strftime codes allowed
    "upload_command": "",        # optional shell command run after each update; {path} and {name} are replaced
    "engine": "parakeet",        # "parakeet" (onnx-asr) or "whisper" (faster-whisper)
    "model": "",                 # "" = engine default: nemo-parakeet-tdt-0.6b-v2 / small.en
    "device": "cpu",             # "cpu", "cuda" or "auto"
    "compute_type": "int8",      # "int8" on CPU; with whisper on CUDA use "float16" or "int8_float16"
    "cpu_threads": 4,
    "language": "en",            # whisper only
    "beam_size": 1,              # whisper only
    "vocabulary": "",            # whisper only: names and terms to bias the model, e.g. "Podcasting 2.0, boostagram"
    "nice": 19,                  # process niceness; 19 is the lowest priority
    "max_hours": 6,              # safety cap: stop automatically after this long
    "resume_minutes": 30,        # restarting within this window appends to the same file instead of starting over
    "python": "",                # interpreter Currycaster uses to run this script ("" = Currycaster's own)
}

SR = 16000                       # Whisper's sample rate
BLOCK = 0.1                      # capture read size in seconds
PAUSE = 0.4                      # silence that ends an utterance
LONG_PAUSE = 1.0                 # silence after which even a short utterance is sent
MIN_CHUNK = 4.0                  # don't cut at a short pause before this much audio
MAX_CHUNK = 10.0                 # force a cut in continuous speech after this much audio
HOLDBACK = 1.5                   # on a forced cut, re-transcribe the last seconds with the next chunk
OVERLAP = 0.5                    # ...starting this far before the first uncommitted word
STEP = 0.5                       # how often to look for a cut point
MAX_LAG = 60.0                   # skip ahead if transcription falls this far behind live
CUE_CHARS, CUE_SECONDS, LINE_CHARS = 84, 6.0, 42

HALLUCINATIONS = re.compile(
    r"amara\.org|subtitles? by|captions? by|transcri(bed|ption) by|thanks? (you )?for watching|"
    r"please subscribe|^\W*you\W*$", re.I)
ANNOTATION = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|♪")    # [Music], (laughs), *sigh*, ♪

Word = namedtuple("Word", "start end text")
log = logging.getLogger("live_transcript")


# --- config ---
def load_config(path=CONFIG_FILE):
    cfg = dict(DEFAULTS)
    try:
        with open(path) as f: cfg.update(json.load(f))
    except FileNotFoundError: pass
    except Exception as e: log.warning(f"Ignoring unreadable {path}: {e}")
    return cfg

def save_config(updates, path=CONFIG_FILE):
    """Merges updates into the config file without touching other keys."""
    try:
        with open(path) as f: data = json.load(f)
    except Exception: data = {}
    data.update(updates)
    tmp = path + ".tmp"
    with open(tmp, "w") as f: json.dump(data, f, indent=4)
    os.replace(tmp, path)

def output_path_for(cfg, when=None):
    return os.path.abspath(datetime.fromtimestamp(when or time.time()).strftime(os.path.expanduser(cfg["output_path"])))


# --- helpers ---
def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

def vtt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02}.{ms:03}"

def emit(event, **fields):
    """Status line for Currycaster, which reads this process's stdout."""
    try:
        sys.stdout.write(json.dumps({"event": event, **fields}) + "\n"); sys.stdout.flush()
    except Exception: pass

def capture_command(cfg):
    """Picks a capture tool that writes raw 16 kHz s16le PCM to stdout. Returns (command, channels)."""
    src, cmap = cfg["source"].strip(), cfg["channel_map"].strip()
    ch = len(cmap.split(",")) if cmap else 1
    if cfg["capture_command"]:
        return shlex.split(cfg["capture_command"].replace("{source}", shlex.quote(src or "default"))), 1
    if shutil.which("parec"):
        cmd = ["parec", "--raw", "--format=s16le", f"--rate={SR}", f"--channels={ch}", "--latency-msec=100",
               "--client-name=Currycaster Transcript"]
        if cmap: cmd.append(f"--channel-map={cmap}")
        return cmd + ([f"--device={src}"] if src else []), ch
    if shutil.which("pw-record"):
        cmd = ["pw-record", "--rate", str(SR), "--channels", str(ch), "--format", "s16", "--latency", "100ms"]
        if cmap: cmd += ["--channel-map", cmap.upper()]
        return cmd + (["--target", src] if src else []) + ["-"], ch
    if shutil.which("ffmpeg"):
        if cmap: log.warning("channel_map needs parec or pw-record; ffmpeg captures a mono downmix of every channel")
        return ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "pulse", "-i", src or "default",
                "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"], 1
    raise RuntimeError("No capture tool found: install pulseaudio-utils (parec), pipewire-utils or ffmpeg")

def file_command(path, realtime):
    return ["ffmpeg", "-nostdin", "-loglevel", "error"] + (["-re"] if realtime else []) + \
           ["-i", path, "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]


# --- capture ---
class Capture(threading.Thread):
    """Reads PCM from a capture process and stamps each block with its time on the
    session timeline. Restarts the capture process if it dies (e.g. PipeWire restart);
    after a restart the timeline is re-anchored to the wall clock."""
    EOF = None

    def __init__(self, cmd, session_start, channels=1, is_file=False):
        super().__init__(daemon=True, name="capture")
        self.cmd, self.session_start, self.channels, self.is_file = cmd, session_start, channels, is_file
        self.q, self.stop_evt, self.proc = queue.Queue(), threading.Event(), None
        self.error = None

    def run(self):
        backoff, frame = 1.0, 2 * self.channels
        block = int(SR * BLOCK) * frame
        while not self.stop_evt.is_set():
            errlog = tempfile.TemporaryFile()                 # a file, so a chatty tool can't block on a full pipe
            try:
                self.proc = subprocess.Popen(self.cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errlog)
            except OSError as e:
                self.error = f"cannot start {self.cmd[0]}: {e}"; log.error(self.error); emit("error", message=self.error)
                if self.is_file: break
                self.stop_evt.wait(backoff); backoff = min(backoff * 2, 10); continue
            anchor = 0.0 if self.is_file else max(0.0, time.time() - self.session_start)
            samples, rest = 0, b""
            log.info(f"Capture started: {' '.join(self.cmd)} (timeline {anchor:.1f}s)")
            while True:
                data = self.proc.stdout.read(block)
                if not data: break
                data = rest + data
                usable = len(data) - len(data) % frame
                data, rest = data[:usable], data[usable:]
                if data:
                    if not self.is_file:                       # audio dropped upstream: follow the wall clock
                        drift = (time.time() - self.session_start) - (anchor + samples / SR)
                        if drift > 1.0:
                            log.warning(f"Capture fell {drift:.1f}s behind the clock; re-anchoring"); anchor += drift
                    self.q.put((anchor + samples / SR, data))
                    samples += len(data) // frame
            rc = self.proc.wait()
            errlog.seek(0); err = errlog.read()[-2000:].decode(errors="replace").strip(); errlog.close()
            if self.is_file or self.stop_evt.is_set(): break
            self.error = f"capture exited ({rc}) after {samples / SR:.1f}s" + (f": {err[-300:]}" if err else "")
            log.warning(self.error + "; restarting"); emit("warning", message=self.error)
            backoff = 1.0 if samples > SR * 5 else min(backoff * 2, 10)
            self.stop_evt.wait(backoff)
        self.q.put(self.EOF)

    def discard(self):
        """Drops queued audio. Returns True if the end of input was among it."""
        eof = False
        try:
            while True: eof = self.q.get_nowait() is self.EOF or eof
        except queue.Empty: return eof

    def stop(self):
        self.stop_evt.set()
        if self.proc and self.proc.poll() is None:
            try: self.proc.terminate()
            except Exception: pass


# --- speech recognition ---
# Each engine provides speech(audio) -> [(start, end)] from Silero VAD and
# words(audio) -> [Word]; times are in seconds from the start of the audio.
ENGINES = {"parakeet": ("onnx_asr", "onnx-asr[cpu,hub]", "nemo-parakeet-tdt-0.6b-v2"),
           "whisper": ("faster_whisper", "faster-whisper", "small.en")}

def make_recognizer(cfg):
    if cfg["engine"] == "parakeet": return ParakeetRecognizer(cfg)
    if cfg["engine"] == "whisper": return WhisperRecognizer(cfg)
    raise ValueError(f"unknown engine {cfg['engine']!r} (use \"parakeet\" or \"whisper\")")

def model_name(cfg):
    return cfg["model"] or ENGINES.get(cfg["engine"], ("", "", ""))[2]


class ParakeetRecognizer:
    """NVIDIA Parakeet TDT through onnx-asr. Its encoder only processes the audio it's
    given (Whisper always encodes a padded 30 s window), so short live chunks are cheap,
    and as a transducer it doesn't invent sentences over music the way Whisper can."""

    def __init__(self, cfg):
        import numpy as np, onnx_asr, onnxruntime as ort
        self.np = np
        so = ort.SessionOptions(); so.intra_op_num_threads = int(cfg["cpu_threads"]); so.inter_op_num_threads = 1
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if cfg["device"] in ("cuda", "auto") else ["CPUExecutionProvider"]
        quant = "int8" if cfg["compute_type"].startswith("int8") else None
        self.model = onnx_asr.load_model(model_name(cfg), quantization=quant, sess_options=so, providers=providers).with_timestamps()
        self.vad = onnx_asr.load_vad("silero", sess_options=so)

    def speech(self, audio):
        np = self.np
        segs = next(iter(self.vad.segment_batch(audio[None, :], np.array([len(audio)], np.int64), SR,
                                                min_silence_duration_ms=PAUSE * 1000, speech_pad_ms=100,
                                                min_speech_duration_ms=200, max_speech_duration_s=3600)))
        return [(s / SR, e / SR) for s, e in segs]

    def words(self, audio):
        r = self.model.recognize(audio, sample_rate=SR)
        words = []
        for tok, ts in zip(r.tokens or [], r.timestamps or []):
            if tok.startswith((" ", "▁")) or not words: words.append([ts, ts, " " + tok.lstrip(" ▁")])
            else: words[-1][2] += tok
            words[-1][1] = ts
        out = []
        for i, (start, last, text) in enumerate(words):
            nxt = words[i + 1][0] if i + 1 < len(words) else None
            end = min(nxt, last + 0.4) if nxt is not None else last + 0.3   # token times are starts; estimate the end
            if text.strip(): out.append(Word(start, max(end, start + 0.08), text))
        return out


class WhisperRecognizer:
    def __init__(self, cfg):
        from faster_whisper import WhisperModel
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        self.cfg = cfg
        self.model = WhisperModel(model_name(cfg), device=cfg["device"], compute_type=cfg["compute_type"],
                                  cpu_threads=int(cfg["cpu_threads"]))
        self._vad_opts = VadOptions(threshold=0.5, min_silence_duration_ms=int(PAUSE * 1000), speech_pad_ms=100,
                                    min_speech_duration_ms=200)
        self._vad = get_speech_timestamps

    def speech(self, audio):
        return [(r["start"] / SR, r["end"] / SR) for r in self._vad(audio, self._vad_opts)]

    def words(self, audio):
        segments, _ = self.model.transcribe(
            audio, language=self.cfg["language"] or None, beam_size=int(self.cfg["beam_size"]),
            word_timestamps=True, condition_on_previous_text=False, initial_prompt=self.cfg["vocabulary"] or None,
            vad_filter=True, vad_parameters=dict(min_silence_duration_ms=500, speech_pad_ms=200),
            temperature=[0.0, 0.2, 0.4], no_speech_threshold=0.6, log_prob_threshold=-1.0,
            compression_ratio_threshold=2.4, hallucination_silence_threshold=2.0)
        out = []
        for seg in segments:
            text = seg.text.strip()
            # Whisper invents text over music and silence; drop the usual suspects.
            if not re.search(r"\w", ANNOTATION.sub("", text)) or HALLUCINATIONS.search(text):
                log.debug(f"Dropped segment: {text!r}"); continue
            if seg.no_speech_prob > 0.8 and seg.avg_logprob < -0.7:
                log.debug(f"Dropped unlikely segment: {text!r}"); continue
            out += [Word(w.start, w.end, w.word) for w in seg.words or [] if w.word.strip()]
        return out


# --- WebVTT output ---
class VttWriter:
    """Append-only WebVTT file. Each update rewrites the whole file to a temp file and
    renames it into place, so readers only ever see complete cues, and bytes that were
    already published never change (Range readers stay correct)."""

    def __init__(self, path, resume_minutes, uploader=None):
        self.path, self.uploader = path, uploader
        self.data, self.cue_id, self.last_start, self.last_end = b"", 0, 0.0, 0.0
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and self._try_resume(resume_minutes): return
        if os.path.exists(path):
            aside = "{0}.{2}{1}".format(*os.path.splitext(path), time.strftime("%Y%m%d-%H%M%S", time.localtime(os.path.getmtime(path))))
            os.replace(path, aside); log.info(f"Moved previous transcript aside to {aside}")
        self.start, self.resumed = time.time(), False
        self._append(f"WEBVTT\n\nNOTE start: {iso(self.start)}\n\n"
                     "NOTE Live transcript from Currycaster. While the show is live this file only grows;\n"
                     "fetch it again with a Range request from the last byte read. Cue times are\n"
                     "seconds since the start time above.\n\n")

    def _try_resume(self, resume_minutes):
        with open(self.path, "rb") as f: data = f.read()
        m = re.search(rb"^NOTE start: (\S+)$", data, re.M)
        if not (data.startswith(b"WEBVTT") and data.endswith(b"\n\n") and m): return False
        if time.time() - os.path.getmtime(self.path) > resume_minutes * 60: return False
        self.data, self.resumed = data, True
        self.start = datetime.fromisoformat(m.group(1).decode().replace("Z", "+00:00")).timestamp()
        cues = re.findall(rb"^(\d+)\n(\S+) --> (\S+)", data, re.M)
        if cues:
            self.cue_id = int(cues[-1][0])
            self.last_start, self.last_end = (self._secs(x.decode()) for x in cues[-1][1:])
        log.info(f"Resuming {self.path} (started {iso(self.start)}, {self.cue_id} cues)")
        self.note(f"resumed: {iso(time.time())}")
        return True

    @staticmethod
    def _secs(ts):
        h, m, s = ts.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)

    def _append(self, text):
        self.data += text.encode("utf-8")
        tmp = os.path.join(os.path.dirname(self.path), "." + os.path.basename(self.path) + ".tmp")
        with open(tmp, "wb") as f:
            f.write(self.data); f.flush(); os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, self.path)
        if self.uploader: self.uploader.notify()

    def note(self, text):
        self._append(f"NOTE {' '.join(text.replace('-->', '->').split())}\n\n")   # one line: a blank line would end the NOTE

    def add_cues(self, cues):
        """cues: list of (start, end, text) on the session timeline. Returns what was written."""
        out, written = [], []
        for start, end, text in cues:
            start = max(start, self.last_end, self.last_start)   # keep cues in order and non-overlapping
            end = max(end, start + 0.3)
            text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            self.cue_id += 1
            out.append(f"{self.cue_id}\n{vtt_time(start)} --> {vtt_time(end)}\n{wrap(text)}\n\n")
            self.last_start, self.last_end = start, end
            written.append((start, end, text))
        if out: self._append("".join(out))
        return written


def wrap(text, width=LINE_CHARS):
    """Two caption lines of roughly equal length when the cue is long."""
    if len(text) <= width: return text
    words, best = text.split(" "), None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        score = max(len(a), len(b))
        if best is None or score < best[0]: best = (score, a + "\n" + b)
    return best[1] if best else text

def build_cues(words, offset):
    """Groups words into caption-sized cues on the session timeline."""
    cues, cur = [], []
    def flush():
        if cur: cues.append((offset + cur[0].start, offset + cur[-1].end, re.sub(r"\s+", " ", "".join(w.text for w in cur)).strip()))
    for w in words:
        if cur and w.text.startswith(" "):                  # never split a word like "2" + ".0"
            length = len("".join(x.text for x in cur).strip())
            if (w.start - cur[-1].end > 1.0 or w.end - cur[0].start > CUE_SECONDS or length + len(w.text) > CUE_CHARS
                    or (length >= 30 and cur[-1].text.rstrip()[-1:] in ".?!")):
                flush(); cur = []
        cur.append(w)
    flush()
    return cues


# --- upload hook ---
class Uploader(threading.Thread):
    """Runs the upload command after updates, one at a time, coalescing updates that
    arrive while an upload is running. Failures are logged and never stop transcription."""

    def __init__(self, command, path):
        super().__init__(daemon=True, name="uploader")
        self.cmd = command.replace("{path}", shlex.quote(path)).replace("{name}", shlex.quote(os.path.basename(path)))
        self.evt, self.stopping, self.lock = threading.Event(), False, threading.Lock()

    def notify(self): self.evt.set()

    def _upload(self):
        with self.lock:
            t = time.time()
            try:
                r = subprocess.run(self.cmd, shell=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                if r.returncode: log.warning(f"Upload failed ({r.returncode}): {r.stderr.decode(errors='replace')[-300:]}")
                else: log.debug(f"Uploaded in {time.time() - t:.2f}s")
            except Exception as e: log.warning(f"Upload error: {e}")

    def run(self):
        while not self.stopping:
            self.evt.wait(); self.evt.clear()
            if not self.stopping: self._upload()

    def finish(self):
        self.stopping = True; self.evt.set(); self._upload()


# --- the live loop ---
class LiveTranscriber:
    def __init__(self, cfg, recognizer, writer, realtime=True):
        import numpy as np
        self.np, self.cfg, self.asr, self.writer, self.realtime = np, cfg, recognizer, writer, realtime
        self.buf, self.buf_t0, self.since_eval, self.boundary = np.zeros(0, np.float32), None, 0.0, None
        self.latencies, self.asr_time, self.audio_time, self.cues = [], 0.0, 0.0, 0

    def feed(self, t, pcm, channels):
        np = self.np
        a = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768.0
        if channels > 1: a = a.reshape(-1, channels).mean(axis=1)
        if self.buf_t0 is None: self.buf_t0 = t
        if t - (self.buf_t0 + len(self.buf) / SR) > 0.5:     # capture restarted: close out what we have
            self.process(final=True); self.buf = np.zeros(0, np.float32); self.buf_t0 = t
        self.buf = np.concatenate([self.buf, a]); self.since_eval += len(a) / SR
        if self.since_eval >= STEP:
            self.since_eval = 0.0; self.process()

    def drop(self, seconds):
        n = int(seconds * SR); self.buf = self.buf[n:]; self.buf_t0 += n / SR

    def reset(self):
        self.buf, self.buf_t0, self.boundary = self.np.zeros(0, self.np.float32), None, None

    def skip_to_live(self, behind):
        self.writer.note(f"skipped {vtt_time(self.buf_t0 or 0)} to {vtt_time((self.buf_t0 or 0) + behind)}: transcription fell behind")
        self.reset()

    def process(self, final=False):
        dur = len(self.buf) / SR
        if dur < 0.3: return
        regions = self.asr.speech(self.buf)
        if not regions:                                     # music or silence: nothing to send
            if final: self.drop(dur)
            elif dur > 1.5: self.drop(dur - 0.5)
            return
        lead = regions[0][0] - 0.3
        if lead > 1.0:                                      # trim leading non-speech
            self.drop(lead); regions = [(s - lead, e - lead) for s, e in regions]; dur -= lead
        if final: return self.transcribe(dur, commit_all=True)
        cut = None
        for i, (s, e) in enumerate(regions):
            gap = (regions[i + 1][0] if i + 1 < len(regions) else dur) - e
            if gap >= PAUSE and (e >= MIN_CHUNK or (i == len(regions) - 1 and gap >= LONG_PAUSE)):
                cut = e + min(gap / 2, 0.3)
        if cut is not None: self.transcribe(cut, commit_all=True)
        elif dur >= MAX_CHUNK: self.transcribe(dur, commit_all=False)

    def transcribe(self, cut, commit_all):
        audio, t0 = self.buf[:int(cut * SR)], self.buf_t0
        t = time.time()
        words = self.asr.words(audio)
        spent = time.time() - t
        self.asr_time += spent; self.audio_time += cut
        if self.boundary is not None:                       # drop words already committed from the previous chunk
            words = [w for w in words if t0 + (w.start + w.end) / 2 >= self.boundary]
            self.boundary = None
        if commit_all:
            commit, keep_from = words, cut
        else:
            # Continuous speech: commit words that end before the last HOLDBACK seconds and
            # transcribe the rest again with the next chunk. That chunk starts OVERLAP seconds
            # early so the first uncommitted word keeps its onset; the overlap is dropped above.
            limit = cut - HOLDBACK
            commit = [w for w in words if w.end <= limit]
            rest = words[len(commit):]
            if not commit or commit[-1].end < 1.0: commit, keep_from = words, cut
            elif rest: keep_from, self.boundary = max(0.5, rest[0].start - OVERLAP), t0 + rest[0].start
            else: keep_from = commit[-1].end
        written = self.writer.add_cues(build_cues(commit, t0))
        now = time.time()
        for start, end, text in written:
            lat = now - (self.writer.start + end) if self.realtime else None
            if lat is not None: self.latencies.append(lat)
            emit("cue", start=round(start, 2), end=round(end, 2), text=text, latency=lat and round(lat, 2))
        self.cues += len(written)
        log.info(f"chunk {t0:8.1f}s +{cut:4.1f}s  asr {spent:4.2f}s  {len(written)} cue(s)"
                 + (f"  latency {self.latencies[-1]:.1f}s" if written and self.realtime else ""))
        self.drop(keep_from)

    def stats(self):
        lat = sorted(self.latencies)
        pct = lambda p: round(lat[min(len(lat) - 1, int(p * len(lat)))], 2) if lat else None
        ru = resource.getrusage(resource.RUSAGE_SELF)
        return dict(cues=self.cues, rtf=round(self.asr_time / self.audio_time, 3) if self.audio_time else None,
                    latency_p50=pct(0.5), latency_p90=pct(0.9), cpu_seconds=round(ru.ru_utime + ru.ru_stime, 1))


def missing_engine(cfg):
    """Error message if the engine's package isn't importable, else None."""
    if cfg["engine"] not in ENGINES: return f"unknown engine {cfg['engine']!r} (use \"parakeet\" or \"whisper\")"
    module, package, _ = ENGINES[cfg["engine"]]
    try:
        __import__("numpy"); __import__(module)
    except ImportError as e:
        return f"{cfg['engine']} engine needs {package} ({e}); run: pip install '{package}'"
    return None


def pid_alive(pid):
    if os.path.exists("/proc/self/stat"):                   # Linux: a crashed parent can linger as a zombie
        try:
            with open(f"/proc/{pid}/stat") as f: return f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError: return False
    try: os.kill(pid, 0)
    except ProcessLookupError: return False
    except PermissionError: pass
    return True


def run(cfg, args):
    msg = missing_engine(cfg)
    if msg: log.error(msg); emit("error", message=msg); return 2

    try:
        import fcntl
        os.makedirs(CONFIG_DIR, exist_ok=True)
        lock = open(LOCK_FILE, "w"); fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        msg = "another live transcript is already running"; log.error(msg); emit("error", message=msg); return 3
    except ImportError: pass

    try: os.nice(int(cfg["nice"]))
    except Exception as e: log.warning(f"Could not lower priority: {e}")

    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stopping.set())

    realtime = not (args.input and args.fast)
    path = os.path.abspath(args.output) if args.output else output_path_for(cfg)
    try:
        cmd, channels = (file_command(args.input, realtime), 1) if args.input else capture_command(cfg)
        uploader = Uploader(cfg["upload_command"], path) if cfg["upload_command"] else None
        if uploader: uploader.start()
        writer = VttWriter(path, float(cfg["resume_minutes"]), uploader)
    except Exception as e:
        msg = f"could not start: {e}"; log.error(msg); emit("error", message=msg); return 1
    emit("started", path=path, start=iso(writer.start), start_ts=writer.start, resumed=writer.resumed)

    # Capture starts before the model loads, so the first seconds of the show are buffered, not lost.
    cap = Capture(cmd, writer.start, channels, is_file=bool(args.input)); cap.start()
    emit("loading", model=model_name(cfg))
    t = time.time()
    try:
        rec = make_recognizer(cfg)
    except Exception as e:
        msg = f"could not load model {model_name(cfg)!r}: {e}"
        log.error(msg); emit("error", message=msg); cap.stop(); writer.note(f"stopped: {iso(time.time())} ({msg})")
        if uploader: uploader.finish()
        return 4
    log.info(f"{cfg['engine']} model {model_name(cfg)} ({cfg['device']}/{cfg['compute_type']}, {cfg['cpu_threads']} threads) loaded in {time.time() - t:.1f}s")
    emit("ready", model=model_name(cfg))

    lt = LiveTranscriber(cfg, rec, writer, realtime)
    deadline = time.time() + float(cfg["max_hours"]) * 3600
    last_stats, reason, failures = time.time(), "stopped", 0
    while not stopping.is_set():
        if args.parent_pid and not pid_alive(args.parent_pid): reason = "Currycaster exited"; break
        if time.time() > deadline: reason = f"max_hours ({cfg['max_hours']}) reached"; break
        try: item = cap.q.get(timeout=0.5)
        except queue.Empty: continue
        if item is Capture.EOF: reason = "end of input"; break
        behind = cap.q.qsize() * BLOCK
        if realtime and behind > MAX_LAG:
            log.warning(f"Transcription is {behind:.0f}s behind live; skipping ahead")
            emit("warning", message=f"fell {behind:.0f}s behind; skipped ahead to live")
            if cap.discard(): reason = "end of input"; break
            lt.skip_to_live(behind); continue
        try:
            lt.feed(item[0], item[1], channels); failures = 0
        except Exception as e:                              # one bad chunk shouldn't end the transcript
            failures += 1; log.exception("Transcription failed"); emit("warning", message=f"transcription failed: {e}")
            lt.reset()
            if failures >= 5: reason = f"repeated failures ({e})"; break
        if time.time() - last_stats > 30:
            last_stats = time.time(); emit("stats", behind=round(behind, 1), **lt.stats())
    log.info(f"Stopping: {reason}")
    cap.stop()
    behind = cap.q.qsize() * BLOCK
    if realtime and behind > 15:                            # don't make Stop wait on a long backlog
        cap.discard(); lt.skip_to_live(behind)
    try:
        while realtime:                                     # transcribe what was captured before the stop
            item = cap.q.get_nowait()
            if item is Capture.EOF: break
            lt.feed(item[0], item[1], channels)
    except queue.Empty: pass
    try: lt.process(final=True)
    except Exception as e: log.warning(f"Final chunk failed: {e}")
    writer.note(f"stopped: {iso(time.time())}")
    if uploader: uploader.finish()
    final = lt.stats(); final["wall_seconds"] = round(time.time() - t, 1)
    log.info(f"Done: {json.dumps(final)}")
    emit("stopped", reason=reason, path=path, **final)
    return 0


def check(cfg):
    """One-time setup check: downloads the model and verifies the capture source carries audio."""
    msg = missing_engine(cfg)
    if msg: print(msg); return 2
    import numpy as np
    t = time.time()
    rec = make_recognizer(cfg)
    rec.words(np.zeros(SR, np.float32))
    print(f"{cfg['engine']} model {model_name(cfg)} ready ({time.time() - t:.1f}s)")
    cmd, ch = capture_command(cfg)
    print("Capturing 5 s with: " + " ".join(cmd))
    try:
        out = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=5).stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout or b""
    a = np.frombuffer(out[:len(out) - len(out) % (2 * ch)], "<i2").astype(np.float32) / 32768.0
    if not len(a): print("No audio captured. Check the source name (--list-sources)."); return 1
    rms = 20 * np.log10(max(1e-9, float(np.sqrt(np.mean(a ** 2)))))
    peak = 20 * np.log10(max(1e-9, float(np.max(np.abs(a)))))
    print(f"Captured {len(a) / SR / ch:.1f}s: level {rms:.1f} dBFS RMS, peak {peak:.1f} dBFS")
    if peak < -50: print("That's nearly silent. Play something through the show mix and check the source.")
    return 0


def main():
    p = argparse.ArgumentParser(description="Live WebVTT transcript of the show mix (Currycaster)")
    p.add_argument("--config", default=CONFIG_FILE, help="config file (default: %(default)s)")
    p.add_argument("--source", help="PulseAudio/PipeWire source name (see --list-sources)")
    p.add_argument("--channel-map", help='channels to capture from a multichannel source, e.g. "aux0,aux1"')
    p.add_argument("--output", help="WebVTT file to write (default: output_path from the config)")
    p.add_argument("--engine", choices=list(ENGINES), help="speech recognition engine")
    p.add_argument("--model", help="model name (default depends on the engine)")
    p.add_argument("--upload-command", help="shell command run after each update ({path}, {name})")
    p.add_argument("--input", help="transcribe an audio file instead of a live source (for testing)")
    p.add_argument("--fast", action="store_true", help="with --input: run as fast as possible instead of real time")
    p.add_argument("--parent-pid", type=int, help=argparse.SUPPRESS)
    p.add_argument("--list-sources", action="store_true", help="list capture sources and exit")
    p.add_argument("--check", action="store_true", help="download the model, test the source and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "huggingface_hub", "faster_whisper"):       # their INFO lines would flood the log
        logging.getLogger(name).setLevel(logging.WARNING)
    cfg = load_config(args.config)
    for key in ("source", "channel_map", "engine", "model", "upload_command"):
        if getattr(args, key) is not None: cfg[key] = getattr(args, key)
    if args.list_sources:
        if not shutil.which("pactl"): print("pactl not found (install pulseaudio-utils)"); return 1
        print("Default source: " + subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True).stdout.strip())
        return subprocess.run(["pactl", "list", "short", "sources"]).returncode
    if args.check: return check(cfg)
    return run(cfg, args)


if __name__ == "__main__":
    sys.exit(main())
