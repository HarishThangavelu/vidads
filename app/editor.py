"""Story-ad editor (v2, Day 2): shot clips -> one finished vertical ad.

1. Placeholder shots (SHOT_PROVIDER=placeholder): each shot is made from the chosen images with camera-like
   motion (push-in, orbit pan, top-down turn, macro, handheld sway, static drift). Product shots: the real
   packshot cutout over a blurred backdrop with parallax (the label is never touched). End card: a template
   (packshot + logo + price + call to action).
2. finish_shot(): any raw clip (placeholder now, Wan later) -> 720x1280, 25 fps, exact length, caption.
3. stitch(): shots in order, 0.3 s cross-fades (or hard cuts).
4. mix_audio(): one voiceover line per shot (Polly) timed to its shot, music ducked under the voice.

Memory: frames are streamed into ffmpeg one at a time, every ffmpeg call uses 2 threads, one shot at a time.
"""
import html
import math
import os
import random
import subprocess

from PIL import Image, ImageFilter, ImageOps

from . import templates
from .templates import FONT_BLACK, FPS, H, W

XFADE = float(os.environ.get("STORY_XFADE", "0.3"))           # cross-fade length between shots
TRANSITION = os.environ.get("STORY_TRANSITION", "fade")       # fade | cut
CAPTION_TOP = 150
POLLY_VOICES = {"de": "Vicki", "en": "Joanna"}


def _run(cmd, what, timeout=600):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{what} took too long")
    if r.returncode != 0:
        raise RuntimeError(f"{what} failed: {r.stderr[-400:]}")


def probe_duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                        "default=nw=1:nk=1", path], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def _pipe_frames(out_path, frame_fn, duration):
    """frame_fn(t) -> RGB image W x H. Streams frames into ffmpeg (no audio)."""
    n = int(round(duration * FPS))
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
           "-pix_fmt", "yuv420p", "-threads", "2", out_path]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in range(n):
            proc.stdin.write(frame_fn(i / FPS).tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise RuntimeError(f"shot ffmpeg failed: {err[-300:]}")
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return out_path


# ------------------------------------------------------------------ camera motion (placeholder shots)

def _ease(t):
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))


def _camera_path(camera, attempt):
    """-> (max_zoom, fn(p, t) -> (zoom, dx, dy, angle_deg)); dx/dy are fractions of the free margin (-1..1).
    attempt varies direction and focus point, so "redo shot" gives a different take."""
    rnd = random.Random(f"{camera}-{attempt}")
    sgn = 1 if attempt % 2 == 0 else -1
    fx, fy = rnd.uniform(-0.35, 0.35), rnd.uniform(-0.35, 0.35)
    if camera == "push-in":
        return 1.16, lambda p, t: (1.0 + 0.14 * p, fx * p, fy * p, 0.0)
    if camera == "macro":
        return 1.46, lambda p, t: (1.30 + 0.14 * p, fx, fy, 0.0)
    if camera == "orbit":
        return 1.20, lambda p, t: (1.16, sgn * (-0.9 + 1.8 * p), fy * 0.3, sgn * (-1.0 + 2.0 * p))
    if camera == "top-down":
        return 1.30, lambda p, t: (1.22 + 0.05 * p, 0.0, 0.0, sgn * 5.0 * p)
    if camera == "handheld":
        ph = rnd.uniform(0, math.tau)
        return 1.18, lambda p, t: (1.12 + 0.03 * p, 0.25 * math.sin(1.1 * t + ph) + 0.1 * math.sin(2.9 * t),
                                   0.2 * math.sin(0.8 * t + ph * 2) + 0.08 * math.sin(3.3 * t),
                                   0.5 * math.sin(0.7 * t + ph))
    return 1.07, lambda p, t: (1.02 + 0.04 * p, fx * 0.3 * p, 0.0, 0.0)          # static: gentle drift


def _load_rgb(path, max_side=2400):
    im = Image.open(path)
    if im.format == "JPEG":
        im.draft("RGB", (max_side, max_side))
    im = im.convert("RGB")
    im.thumbnail((max_side, max_side), Image.LANCZOS)
    return im


def _mover(img, camera, attempt, extra_zoom=1.0):
    """frame(t, dur) -> W x H view of img moved along the camera path (sub-pixel smooth, affine)."""
    zmax, path = _camera_path(camera, attempt)
    zmax *= extra_zoom
    k = max(W * zmax / img.width, H * zmax / img.height)              # base = cover at max zoom, uncropped
    base = img.resize((max(W, int(img.width * k + 0.5)), max(H, int(img.height * k + 0.5))), Image.BICUBIC)
    bw, bh = base.size

    def frame(t, dur):
        z, dx, dy, ang = path(_ease(t / dur), t)
        z *= extra_zoom
        s = zmax / z                                                  # base pixels per output pixel
        th = math.radians(ang)
        c, si = math.cos(th), math.sin(th)
        hx = s * (W / 2 * abs(c) + H / 2 * abs(si))                    # half extents of the rotated view
        hy = s * (W / 2 * abs(si) + H / 2 * abs(c))
        mx, my = max(0.0, bw / 2 - hx), max(0.0, bh / 2 - hy)        # free margin around the centre
        cx = bw / 2 + max(-1.0, min(1.0, dx)) * mx
        cy = bh / 2 + max(-1.0, min(1.0, dy)) * my
        a, b, d, e = s * c, -s * si, s * si, s * c
        return base.transform((W, H), Image.AFFINE,
                              (a, b, cx - a * W / 2 - b * H / 2, d, e, cy - d * W / 2 - e * H / 2),
                              Image.BILINEAR)
    return frame


def story_shot(image_path, camera, duration, out_path, attempt=0, abstract=False):
    """A story shot from one image. abstract=True (only the packshot exists and story shots must not show
    the product): a heavily blurred, darker version, so it reads as mood, not product."""
    img = _load_rgb(image_path)
    if abstract:
        img.thumbnail((400, 400))
        img = img.filter(ImageFilter.GaussianBlur(28))
        img = Image.blend(img, Image.new("RGB", img.size, (20, 16, 12)), 0.35)
    mv = _mover(img, camera, attempt)
    return _pipe_frames(out_path, lambda t: mv(t, duration), duration)


def product_shot(cutout_png_path, backdrop_path, camera, duration, out_path, attempt=0):
    """The real packshot (cutout, never distorted) over a soft blurred backdrop, with parallax:
    the backdrop moves more than the product, like a slow camera move in a studio."""
    bg = _load_rgb(backdrop_path, 1400)
    bg.thumbnail((900, 900))
    bg = bg.filter(ImageFilter.GaussianBlur(16))
    bg = Image.blend(bg, Image.new("RGB", bg.size, (24, 20, 16)), 0.25)
    mv = _mover(bg, camera if camera != "macro" else "push-in", attempt)
    cut = Image.open(cutout_png_path).convert("RGBA")
    prod = templates._fit_product(cut, int(W * 0.74), int(H * 0.50))
    shadow, pad = templates._shadow_of(prod, blur=26, opacity=0.55)
    px0, py0 = (W - prod.width) / 2, H * 0.60 - prod.height / 2
    sgn = 1 if attempt % 2 == 0 else -1
    zoom_to = 1.08 if camera in ("push-in", "macro") else 1.03

    def frame(t):
        p = _ease(t / duration)
        f = mv(t, duration).convert("RGBA")
        s = 1.0 + (zoom_to - 1.0) * p
        pr = templates._scaled(prod, s)
        sh = templates._scaled(shadow, s)
        drift = (-sgn * 14 * (p - 0.5)) if camera == "orbit" else 0.0      # foreground moves against the bg
        x = px0 - (pr.width - prod.width) / 2 + drift
        y = py0 - (pr.height - prod.height) / 2
        templates._paste(f, sh, x - pad * s, y - pad * s + 18)
        templates._paste(f, pr, x, y)
        return f.convert("RGB")
    return _pipe_frames(out_path, frame, duration)


def _short_name(name):
    n = (name or "").strip()
    for sep in (" – ", " — ", " | ", " - ", ": "):
        n = n.split(sep)[0]
    for suffix in (" kaufen", " online kaufen", " bestellen"):
        if n.lower().endswith(suffix):
            n = n[: -len(suffix)]
    return n.strip()[:60]


def endcard(cutout_png_path, out_path, cta, product_name, price_text, colors, logo_path, template, duration):
    """Rendered by us, never AI: packshot + logo + price + call to action."""
    with open(cutout_png_path, "rb") as f:
        cut = f.read()
    return templates.render(template, cut, out_path, cta or "", _short_name(product_name), price_text or "",
                            colors, logo_path, duration)


# ------------------------------------------------------------------ finishing one shot (format + caption)

def caption_layers(text, out_dir, key):
    """(shade_png, text_png, text_y) for one caption, or (None, None, 0) when there is no caption."""
    if not (text or "").strip():
        return None, None, 0
    shade = Image.new("RGBA", (W, 520), (0, 0, 0, 0))
    shade.putalpha(ImageOps.invert(Image.linear_gradient("L").resize((W, 520))).point(lambda v: int(v * 0.55)))
    layer = templates._text_layer(text.strip(), FONT_BLACK, W - 100, 230, 78, 40, 3, (255, 255, 255, 255),
                                  shadow=(0, 0, 0, 210))
    sp, tp = os.path.join(out_dir, f"shade_{key}.png"), os.path.join(out_dir, f"cap_{key}.png")
    full = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    full.alpha_composite(shade, (0, 0))
    full.save(sp, "PNG")
    layer.save(tp, "PNG")
    return sp, tp, CAPTION_TOP


def finish_shot(raw_path, out_path, duration, caption=None, work_dir=None, key="x"):
    """Any clip -> 720x1280, 25 fps, exactly `duration` s (short clips hold their last frame), caption faded
    in (shade + text sliding up a little) and out before the cross-fade."""
    d = float(duration)
    v = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={FPS},"
         f"tpad=stop_mode=clone:stop_duration={d:.2f},trim=duration={d:.3f},setpts=PTS-STARTPTS,format=yuv420p")
    inputs = ["-i", raw_path]
    shade, text, ty = caption_layers(caption, work_dir or os.path.dirname(out_path), key)
    if shade:
        t_in, t_out = 0.25, max(0.6, d - XFADE - 0.35)
        inputs += ["-loop", "1", "-t", f"{d:.2f}", "-i", shade, "-loop", "1", "-t", f"{d:.2f}", "-i", text]
        v += (f"[v0];[1:v]format=rgba,fade=t=in:st={t_in}:d=0.4:alpha=1,fade=t=out:st={t_out:.2f}:d=0.3:alpha=1[s];"
              f"[2:v]format=rgba,fade=t=in:st={t_in}:d=0.4:alpha=1,fade=t=out:st={t_out:.2f}:d=0.3:alpha=1[c];"
              f"[v0][s]overlay=0:0:eof_action=pass[v1];"
              f"[v1][c]overlay=x=(W-w)/2:y='{ty}+26*max(0\\,1-(t-{t_in})/0.45)':eof_action=pass,format=yuv420p")
    v += "[vout]"
    _run(["ffmpeg", "-y", "-loglevel", "error", "-threads", "2"] + inputs +
         ["-filter_complex", v, "-map", "[vout]", "-an", "-t", f"{d:.3f}", "-c:v", "libx264", "-preset", "veryfast",
          "-crf", "19", "-pix_fmt", "yuv420p", "-r", str(FPS), "-threads", "2", out_path], "finishing a shot")
    for p in (shade, text):
        if p and os.path.exists(p):
            os.remove(p)
    return out_path


# ------------------------------------------------------------------ timeline

def shot_starts(durations, transition=None):
    """Start time of each shot in the final video (cross-fades overlap neighbouring shots)."""
    x = XFADE if (transition or TRANSITION) == "fade" else 0.0
    starts, t = [], 0.0
    for d in durations:
        starts.append(t)
        t += d - x
    total = t + (x if durations else 0.0)
    return starts, total


def stitch(clips, durations, out_path, transition=None):
    """Finished shots (same format) -> one silent video."""
    transition = transition or TRANSITION
    if len(clips) == 1:
        _run(["ffmpeg", "-y", "-loglevel", "error", "-i", clips[0], "-c", "copy", out_path], "stitching")
        return out_path
    inputs = []
    for c in clips:
        inputs += ["-threads", "1", "-i", c]      # one decoder thread per shot: RAM stays ~350 MB for 9 shots
    if transition == "fade":
        starts, _ = shot_starts(durations, "fade")
        f, last = [], "[0:v]"
        for k in range(1, len(clips)):
            lab = f"[x{k}]"
            f.append(f"{last}[{k}:v]xfade=transition=fade:duration={XFADE}:offset={starts[k]:.3f}{lab}")
            last = lab
        graph = ";".join(f) + f";{last}format=yuv420p[vout]"
    else:
        graph = "".join(f"[{k}:v]" for k in range(len(clips))) + f"concat=n={len(clips)}:v=1:a=0,format=yuv420p[vout]"
    _run(["ffmpeg", "-y", "-loglevel", "error"] + inputs +
         ["-filter_complex", graph, "-filter_complex_threads", "1", "-map", "[vout]", "-an", "-c:v", "libx264",
          "-preset", "veryfast", "-crf", "20", "-x264-params", "rc-lookahead=10", "-pix_fmt", "yuv420p",
          "-threads", "2", out_path], "stitching", timeout=900)
    return out_path


# ------------------------------------------------------------------ audio

def polly_line(text, lang, out_path, rate=None):
    """One voiceover line. rate e.g. 110 (percent) speeds it up via SSML. Returns path or None."""
    if not (text or "").strip() or os.environ.get("VOICEOVER", "on") == "off":
        return None
    from . import pipeline
    kw = dict(Text=text.strip(), TextType="text")
    if rate and rate != 100:
        kw = dict(Text=f'<speak><prosody rate="{int(rate)}%">{html.escape(text.strip())}</prosody></speak>',
                  TextType="ssml")
    try:
        r = pipeline._boto("polly", pipeline.AWS_REGION).synthesize_speech(
            OutputFormat="mp3", Engine="neural", VoiceId=POLLY_VOICES.get(lang, "Vicki"), **kw)
        with open(out_path, "wb") as f:
            f.write(r["AudioStream"].read())
        return out_path
    except Exception as e:
        print(f"[voiceover skipped] {e}", flush=True)
        return None


def voice_plan(lines, starts, total, lang, work_dir, end_hold=1.5):
    """One voiceover line per shot, each placed at its shot's start (+0.3 s). A line may run up to 0.6 s into
    the next shot; only lines that are still too long for their slot are re-spoken faster (max 115 %), so one
    long line never speeds up the whole script. The end card may be held up to end_hold s longer for the last
    line. Returns [(path, start_s)], the fastest rate used and when the voice ends."""
    LEAD, SPILL, GAP, MAX_RATE = 0.3, 0.6, 0.12, 115
    slots = []
    for k, st in enumerate(starts):
        nxt = starts[k + 1] + SPILL if k + 1 < len(starts) else total + end_hold - 0.35
        slots.append((st + (0.45 if k == 0 else LEAD), nxt))
    spoken = {}
    for k, text in enumerate(lines):
        if not (text or "").strip():
            continue
        p = polly_line(text, lang, os.path.join(work_dir, f"vo_{k}.mp3"))
        if not p:
            return [], 100, 0.0                     # Polly unavailable: silent ad
        dur = probe_duration(p)
        room = slots[k][1] - slots[k][0]
        rate = 100
        if dur > room > 0:
            rate = min(MAX_RATE, int(math.ceil(100 * dur / room)) + 2)
            p2 = polly_line(text, lang, os.path.join(work_dir, f"vo_{k}.mp3"), rate) or p
            dur = probe_duration(p2)
        spoken[k] = (p, dur, rate)
    items, end, fastest = [], 0.0, 100
    for k in sorted(spoken):
        p, dur, rate = spoken[k]
        start = max(slots[k][0], end + GAP)
        items.append((p, start))
        end = start + dur
        fastest = max(fastest, rate)
    return items, fastest, end


def mix_audio(video_path, voice_items, music_path, out_path, total):
    """Video + voice lines (timed) + music ducked under the voice (sidechain) -> final MP4."""
    T = f"{total:.3f}"
    inputs = ["-i", video_path]
    f, idx = [], 1
    vo_labels = []
    for k, (p, start) in enumerate(voice_items):
        inputs += ["-i", p]
        ms = int(start * 1000)
        f.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,adelay={ms}|{ms},volume=1.5[v{k}]")
        vo_labels.append(f"[v{k}]")
        idx += 1
    voice = None
    if vo_labels:
        f.append("".join(vo_labels) + f"amix=inputs={len(vo_labels)}:normalize=0:duration=longest,apad,"
                 f"atrim=0:{T}[vo]")
        voice = "[vo]"
    out_label = None
    if music_path:
        inputs += ["-stream_loop", "-1", "-i", music_path]
        fade_st = max(0.0, total - 1.8)
        f.append(f"[{idx}:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{T},volume=0.32,"
                 f"afade=t=in:st=0:d=0.8,afade=t=out:st={fade_st:.2f}:d=1.8[m0]")
        idx += 1
        if voice:
            f.append("[vo]asplit=2[vo1][vosc]")
            f.append("[m0][vosc]sidechaincompress=threshold=0.02:ratio=9:attack=20:release=450:makeup=1[mduck]")
            f.append("[vo1][mduck]amix=inputs=2:normalize=0:duration=first[aout]")
        else:
            f.append("[m0]anull[aout]")
        out_label = "[aout]"
    elif voice:
        out_label = voice
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-threads", "2"] + inputs
    if out_label:
        cmd += ["-filter_complex", ";".join(f), "-map", "0:v", "-map", out_label, "-c:a", "aac", "-b:a", "160k"]
    else:
        cmd += ["-map", "0:v"]
    cmd += ["-c:v", "copy", "-t", T, "-movflags", "+faststart", out_path]
    _run(cmd, "mixing audio")
    return out_path


def square_version(video_path, out_path):
    """1:1 (720x720): the vertical video centred over a blurred, filled copy of itself. Nothing is cut off."""
    g = ("[0:v]split=2[a][b];[a]scale=720:720:force_original_aspect_ratio=increase,crop=720:720,"
         "boxblur=20:2,eq=brightness=-0.06[bg];[b]scale=-2:720[fg];[bg][fg]overlay=(W-w)/2:0,format=yuv420p[v]")
    _run(["ffmpeg", "-y", "-loglevel", "error", "-threads", "2", "-i", video_path, "-filter_complex", g,
          "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-c:a", "copy",
          "-threads", "2", "-movflags", "+faststart", out_path], "making the 1:1 version")
    return out_path
