"""v2 story ads: create a storyboard from chosen images, review/edit it, approve it, render it.

Nothing expensive runs before approval: creating a storyboard is one LLM call (the director), each
"new idea" for a shot is one more. Both count against MAX_STORYBOARDS_PER_DAY.
"Make video" (approve) and "redo shot" put the storyboard into the ONE render queue (workqueue); they count
against MAX_STORY_RENDERS_PER_DAY. Rendering only makes shots that have no up-to-date clip, then stitches.

Statuses: drafting -> draft -> approved (queued) -> rendering -> done | render_error ; error = director failed.
"""
import io
import json
import os
import re
import shutil
import traceback
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from PIL import Image
from pydantic import BaseModel

from . import db, details, director, editor, gemini, pipeline, templates, workqueue
from .auth import auth, current_client

MAX_STORYBOARDS_PER_DAY = int(os.environ.get("MAX_STORYBOARDS_PER_DAY", "30"))  # director calls per day
MAX_STORY_RENDERS_PER_DAY = int(os.environ.get("MAX_STORY_RENDERS_PER_DAY", "20"))  # make video + redo shot
SHOT_PROVIDER = os.environ.get("SHOT_PROVIDER", "placeholder")                    # placeholder | wan (Day 4)
MAX_IMAGES = 12
MAX_UPLOAD = 10 * 1024 * 1024
HERE = os.path.dirname(__file__)
IMG_RE = re.compile(r"^img_\d{2}\.(jpg|png)$")
EDITABLE = ("draft", "done", "render_error")

router = APIRouter()
DIRECTOR_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="director")  # LLM only, not the render queue


def board_dir(sb_id):
    d = os.path.join(db.DATA_DIR, "storyboards", str(int(sb_id)))
    os.makedirs(d, exist_ok=True)
    return d


def recover_after_restart():
    db.run("UPDATE storyboards SET status='error', error='Interrupted by a server restart, please start again' "
           "WHERE status='drafting'")
    # renders resume where they stopped: finished shots keep their clips
    db.run("UPDATE shots SET status='idea' WHERE status IN ('rendering', 'queued')")
    for r in db.q("SELECT id FROM storyboards WHERE status IN ('approved', 'rendering') ORDER BY id"):
        db.run("UPDATE storyboards SET status='approved', progress='Waiting in the queue…' WHERE id=?", (r["id"],))
        workqueue.JOB_QUEUE.put(("story", r["id"]))


def _check_render_limit():
    if db.count_usage_today(("render",)) >= MAX_STORY_RENDERS_PER_DAY:
        raise HTTPException(429, f"Daily limit of {MAX_STORY_RENDERS_PER_DAY} story videos reached (cost guard). "
                                 "Try again tomorrow.")


def _check_ai():
    """The director needs Gemini: say so clearly instead of failing later."""
    if director.DIRECTOR_PROVIDER == "gemini" and not gemini.PAID_TIER:
        raise HTTPException(503, gemini.PAUSED_MSG)


def _check_limit():
    if db.count_usage_today(("storyboard", "rethink")) >= MAX_STORYBOARDS_PER_DAY:
        raise HTTPException(429, f"Daily limit of {MAX_STORYBOARDS_PER_DAY} storyboard ideas reached (cost guard). "
                                 "Try again tomorrow.")


def _board(sb_id, client):
    rows = db.q("SELECT * FROM storyboards WHERE id=? AND client_id=?", (sb_id, client))
    if not rows:
        raise HTTPException(404, "Storyboard not found")
    return rows[0]


def _shots(sb_id, client):
    return db.q("SELECT * FROM shots WHERE storyboard_id=? AND client_id=? ORDER BY idx", (sb_id, client))


def _kit(kit_id):
    if not kit_id or not (kit_id.isalnum() and len(kit_id) == 16):
        return None, None
    d = os.path.join(db.DATA_DIR, "brandkit", kit_id)
    try:
        with open(os.path.join(d, "kit.json"), encoding="utf-8") as f:
            return json.load(f), d
    except (OSError, ValueError):
        return None, None


def _save_upload(data, path_no_ext):
    """Decode an uploaded photo safely, downscale to max 2000 px, save as JPEG (PNG if it has alpha)."""
    try:
        im = Image.open(io.BytesIO(data))
        if im.width * im.height > 40_000_000:
            raise ValueError("too many pixels")
        if im.format == "JPEG":
            im.draft("RGB", (2000, 2000))
        im.load()
    except Exception:
        raise HTTPException(400, "One of the photos could not be read (JPG, PNG or WEBP, max 10 MB).")
    im.thumbnail((2000, 2000))
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im.convert("RGBA").save(path_no_ext + ".png", "PNG")
        return os.path.basename(path_no_ext + ".png")
    im.convert("RGB").save(path_no_ext + ".jpg", "JPEG", quality=92)
    return os.path.basename(path_no_ext + ".jpg")


# ------------------------------------------------------------------ pages

@router.get("/story", response_class=HTMLResponse)
def story_page(user=Depends(auth)):
    with open(os.path.join(HERE, "static", "story.html"), encoding="utf-8") as f:
        return f.read()


# ------------------------------------------------------------------ create (runs the director in the background)

@router.post("/api/storyboards")
async def create_storyboard(
    brand: str = Form(""),
    lang: str = Form("de"),
    total_s: int = Form(30),
    brief: str = Form(""),
    kit_id: str | None = Form(None),
    kit_images: str = Form(""),              # comma-separated kit file names, in the order the user picked
    packshot: str = Form(""),                # a kit file name, or "upload:N"
    photo: list[UploadFile] | None = File(None),
    logo: UploadFile | None = File(None),    # replaces the website's logo
    company: str = Form(""), product_name: str = Form(""), price: str = Form(""), sale_price: str = Form(""),
    offer: str = Form(""), slogan: str = Form(""), colors: str = Form(""), idea: str = Form(""),
    client=Depends(current_client),
):
    _check_ai()
    _check_limit()
    if total_s not in director.LENGTHS:
        raise HTTPException(400, "Length must be 15, 30 or 45 seconds.")
    det = details.clean(company, product_name, price, sale_price, offer, slogan, colors, idea or brief)
    brief = det["idea"]                      # "Your idea" (the old short brief goes the same way)
    brand = brand or det["company"]
    if not brand.strip():
        raise HTTPException(400, "Please fill in the brand / customer.")
    kit, kit_d = _kit(kit_id)
    picked = [n.strip() for n in kit_images.split(",") if n.strip()] if kit else []
    kit_by_file = {im["file"]: im for im in (kit or {}).get("images", [])}
    picked = [n for n in dict.fromkeys(picked) if n in kit_by_file][:MAX_IMAGES]
    uploads = [p for p in (photo or []) if p is not None and p.filename][:MAX_IMAGES - len(picked)]
    if not picked and not uploads:
        raise HTTPException(400, "Pick at least one product image (or upload photos).")
    upload_data = []
    for u in uploads:
        data = await u.read()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(400, "Photo too large (max 10 MB).")
        upload_data.append(data)

    logo_data = await logo.read() if logo is not None and logo.filename else None
    if logo_data and len(logo_data) > 5 * 1024 * 1024:
        raise HTTPException(400, "Logo too large (max 5 MB).")
    brand = brand.strip().lower()[:60]
    product = details.product_info(kit, det)
    sb_id = db.run("INSERT INTO storyboards(client_id, brand, kit_id, brief, lang, total_s, product_json) "
                   "VALUES(?,?,?,?,?,?,?)", (client, brand, kit_id if kit else None, brief,
                                             lang if lang in ("de", "en") else "de", total_s,
                                             json.dumps(product, ensure_ascii=False)))
    d = board_dir(sb_id)
    try:
        images, pack_file = [], None
        for name in picked:                    # copy: kit folders are cleaned up after 3 days
            ext = name.rsplit(".", 1)[-1]
            new = f"img_{len(images):02d}.{ext}"
            shutil.copyfile(os.path.join(kit_d, name), os.path.join(d, new))
            src = kit_by_file[name]
            images.append({"file": new, "alt": src.get("alt") or "", "source_url": src.get("source_url")})
            if name == packshot:
                pack_file = new
        for i, data in enumerate(upload_data):
            new = _save_upload(data, os.path.join(d, f"img_{len(images):02d}"))
            images.append({"file": new, "alt": "", "source_url": None})
            if packshot == f"upload:{i}":
                pack_file = new
        pack_file = pack_file or images[0]["file"]
        if logo_data:
            from PIL import Image
            import io as _io
            Image.open(_io.BytesIO(logo_data)).convert("RGBA").save(os.path.join(d, "logo.png"), "PNG")
        elif kit and kit.get("logo_file") and os.path.exists(os.path.join(kit_d, kit["logo_file"])):
            shutil.copyfile(os.path.join(kit_d, kit["logo_file"]), os.path.join(d, "logo.png"))
        db.run("UPDATE storyboards SET images_json=?, packshot=? WHERE id=?",
               (json.dumps(images, ensure_ascii=False), pack_file, sb_id))
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        msg = e.detail if isinstance(e, HTTPException) else f"could not save the images: {type(e).__name__}"
        db.run("UPDATE storyboards SET status='error', error=? WHERE id=?", (str(msg)[:300], sb_id))
        raise
    db.add_usage("storyboard", client)
    DIRECTOR_POOL.submit(_direct, sb_id, client)
    return {"id": sb_id}


def _direct(sb_id, client):
    try:
        sb = _board(sb_id, client)
        result = director.make_storyboard(
            json.loads(sb["product_json"]), json.loads(sb["images_json"]), sb["packshot"], board_dir(sb_id),
            sb["lang"], sb["total_s"], sb["brief"], db.brand_memory(sb["brand"]))
        with db.conn() as c:                   # all shots + status in one transaction
            c.execute("DELETE FROM shots WHERE storyboard_id=?", (sb_id,))
            for i, s in enumerate(result["shots"]):
                c.execute("INSERT INTO shots(storyboard_id, client_id, idx, duration_s, kind, prompt, camera, "
                          "reference_image, caption, voiceover) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (sb_id, client, i, s["duration_s"], s["kind"], s["prompt"], s["camera"],
                           s["reference_image"], s["caption"], s["voiceover"]))
            c.execute("UPDATE storyboards SET status='draft', category=?, title=?, total_s=?, "
                      "updated_at=datetime('now') WHERE id=?",
                      (result["category"], result["title"], len(result["shots"]) * director.SHOT_SECONDS, sb_id))
    except Exception as e:
        traceback.print_exc()
        db.run("UPDATE storyboards SET status='error', error=? WHERE id=?", (str(e)[:500], sb_id))


# ------------------------------------------------------------------ read

def _warnings(sb, shots):
    """Rule checks for the review screen (the user may break rules by editing; we say so, we don't block)."""
    w = []
    video = [s for s in shots if s["kind"] != "endcard"]
    n_prod = sum(1 for s in video if s["kind"] == "product")
    if n_prod == 0:
        w.append("No product shot: the product only appears on the end card.")
    if n_prod > 2:
        w.append("More than two product shots: labels may get distorted.")
    for a, b in zip(video, video[1:]):
        if a["camera"] == b["camera"]:
            w.append(f"Shots {a['idx'] + 1} and {b['idx'] + 1} use the same camera move ({a['camera']}).")
    for s in shots:
        if s["kind"] == "product" and s["reference_image"] != sb["packshot"]:
            w.append(f"Shot {s['idx'] + 1} is a product shot but does not use the packshot.")
    return w


def _public(sb, client):
    shots = _shots(sb["id"], client)
    base = f"/api/storyboards/{sb['id']}/file/"
    images = json.loads(sb["images_json"])
    product = json.loads(sb["product_json"])
    return {
        "id": sb["id"], "brand": sb["brand"], "status": sb["status"], "error": sb["error"],
        "title": sb["title"], "category": sb["category"], "lang": sb["lang"], "brief": sb["brief"],
        "total_s": sum(s["duration_s"] for s in shots) if shots else sb["total_s"],
        "product": {k: product.get(k) for k in ("name", "price_text", "url")},
        "packshot": sb["packshot"],
        "logo_url": base + "logo.png" if os.path.exists(os.path.join(board_dir(sb["id"]), "logo.png")) else None,
        "images": [{**im, "url": base + im["file"]} for im in images],
        "shots": [{**{k: s[k] for k in ("id", "idx", "duration_s", "kind", "prompt", "camera", "reference_image",
                                        "caption", "voiceover", "status", "error", "attempt")},
                   "clip_url": (f"/api/storyboards/{sb['id']}/shots/{s['id']}/clip?v={s['attempt']}"
                                if s["status"] == "done" and s["clip_path"] and os.path.exists(s["clip_path"])
                                else None)} for s in shots],
        "warnings": _warnings(sb, shots) if sb["status"] in EDITABLE else [],
        "cameras": list(director.CAMERAS),
        "progress": sb["progress"], "want_square": bool(sb["want_square"]),
        "video_url": _vurl(sb, "video_path", ""), "square_url": _vurl(sb, "square_path", "&square=1"),
        "out_of_date": bool(sb["video_path"]) and sb["status"] == "draft",
        "shot_provider": SHOT_PROVIDER,
    }


def _vurl(sb, col, extra):
    p = sb[col]
    if not p or not os.path.exists(p):
        return None
    return f"/api/storyboards/{sb['id']}/video?v={int(os.path.getmtime(p))}{extra}"


@router.get("/api/storyboards")
def list_storyboards(client=Depends(current_client)):
    rows = db.q("SELECT id, brand, title, status, total_s, packshot, created_at FROM storyboards "
                "WHERE client_id=? ORDER BY id DESC LIMIT 20", (client,))
    for r in rows:
        r["packshot_url"] = f"/api/storyboards/{r['id']}/file/{r.pop('packshot')}" if r.get("packshot") else None
    return rows


@router.get("/api/storyboards/{sb_id}")
def get_storyboard(sb_id: int, client=Depends(current_client)):
    return _public(_board(sb_id, client), client)


@router.get("/api/storyboards/{sb_id}/file/{name}")
def storyboard_file(sb_id: int, name: str, client=Depends(current_client)):
    _board(sb_id, client)
    if not (IMG_RE.match(name) or name == "logo.png"):
        raise HTTPException(404)
    p = os.path.join(board_dir(sb_id), name)
    if not os.path.exists(p):
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png" if name.endswith(".png") else "image/jpeg")


# ------------------------------------------------------------------ edit

def _editable(sb_id, client):
    sb = _board(sb_id, client)
    if sb["status"] not in EDITABLE:
        raise HTTPException(409, f"This storyboard can't be edited now (status: {sb['status']}).")
    return sb


def _touch(sb_id):
    """Any edit sets the storyboard back to draft; an existing video stays viewable but is out of date."""
    db.run("UPDATE storyboards SET status='draft', updated_at=datetime('now') WHERE id=?", (sb_id,))


def _stale(shot_id):
    """The shot's picture changed: its clip must be made again (captions/voice only need a new stitch)."""
    db.run("UPDATE shots SET status='idea' WHERE id=?", (shot_id,))


class ShotEdit(BaseModel):
    caption: str | None = None
    voiceover: str | None = None
    prompt: str | None = None
    camera: str | None = None
    reference_image: str | None = None       # file name, or "" for none


def _shot(sb_id, shot_id, client):
    rows = db.q("SELECT * FROM shots WHERE id=? AND storyboard_id=? AND client_id=?", (shot_id, sb_id, client))
    if not rows:
        raise HTTPException(404, "Shot not found")
    return rows[0]


@router.patch("/api/storyboards/{sb_id}/shots/{shot_id}")
def edit_shot(sb_id: int, shot_id: int, body: ShotEdit, client=Depends(current_client)):
    sb = _editable(sb_id, client)
    shot = _shot(sb_id, shot_id, client)
    upd = {}
    if body.caption is not None:
        cap = " ".join(body.caption.split())
        if len(cap.split()) > director.MAX_CAPTION_WORDS:
            raise HTTPException(400, f"Caption: max {director.MAX_CAPTION_WORDS} words.")
        upd["caption"] = cap[:80]
    if body.voiceover is not None:
        vo = " ".join(body.voiceover.split())
        if len(vo.split()) > director.MAX_VOICE_WORDS + 6:
            raise HTTPException(400, "Voiceover too long for a 5 s shot (one short sentence).")
        upd["voiceover"] = vo[:240]
    if body.prompt is not None and shot["kind"] != "endcard":
        upd["prompt"] = body.prompt.strip()[:700]
    if body.camera is not None and shot["kind"] != "endcard":
        if body.camera not in director.CAMERAS:
            raise HTTPException(400, "Unknown camera move.")
        upd["camera"] = body.camera
    if body.reference_image is not None and shot["kind"] != "endcard":
        files = {im["file"] for im in json.loads(sb["images_json"])}
        ref = body.reference_image or None
        if ref is not None and ref not in files:
            raise HTTPException(400, "Unknown image.")
        if ref is None and shot["kind"] == "product":
            raise HTTPException(400, "A product shot needs a product image.")
        upd["reference_image"] = ref
    changed = {k for k, v in upd.items() if shot[k] != v}
    if changed:
        db.run(f"UPDATE shots SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), shot_id))
        if changed & {"prompt", "camera", "reference_image"} or (shot["kind"] == "endcard" and "caption" in changed):
            _stale(shot_id)                    # the end card has its text baked in
        _touch(sb_id)
    return get_storyboard(sb_id, client)


class Order(BaseModel):
    shot_ids: list[int]


@router.put("/api/storyboards/{sb_id}/order")
def reorder(sb_id: int, body: Order, client=Depends(current_client)):
    _editable(sb_id, client)
    shots = _shots(sb_id, client)
    if sorted(body.shot_ids) != sorted(s["id"] for s in shots):
        raise HTTPException(400, "The order must contain every shot exactly once.")
    kind = {s["id"]: s["kind"] for s in shots}
    if kind[body.shot_ids[-1]] != "endcard":
        raise HTTPException(400, "The end card stays the last shot.")
    with db.conn() as c:
        for i, sid in enumerate(body.shot_ids):
            c.execute("UPDATE shots SET idx=? WHERE id=?", (i, sid))
    _touch(sb_id)
    return get_storyboard(sb_id, client)


@router.delete("/api/storyboards/{sb_id}/shots/{shot_id}")
def delete_shot(sb_id: int, shot_id: int, client=Depends(current_client)):
    _editable(sb_id, client)
    shot = _shot(sb_id, shot_id, client)
    if shot["kind"] == "endcard":
        raise HTTPException(400, "The end card can't be deleted.")
    shots = _shots(sb_id, client)
    if len(shots) <= 2:
        raise HTTPException(400, "A story needs at least one shot before the end card.")
    with db.conn() as c:
        c.execute("DELETE FROM shots WHERE id=?", (shot_id,))
        for i, s in enumerate(x for x in shots if x["id"] != shot_id):
            c.execute("UPDATE shots SET idx=? WHERE id=?", (i, s["id"]))
    _touch(sb_id)
    return get_storyboard(sb_id, client)


class Rethink(BaseModel):
    hint: str = ""


@router.post("/api/storyboards/{sb_id}/shots/{shot_id}/rethink")
def rethink(sb_id: int, shot_id: int, body: Rethink, client=Depends(current_client)):
    """A new idea for one shot (one LLM call, runs in this request's thread, not in the render queue)."""
    sb = _editable(sb_id, client)
    _shot(sb_id, shot_id, client)
    _check_ai()
    _check_limit()
    shots = _shots(sb_id, client)
    idx = next(i for i, s in enumerate(shots) if s["id"] == shot_id)
    db.add_usage("rethink", client)
    try:
        new = director.rethink_shot(json.loads(sb["product_json"]), sb["lang"], shots, idx,
                                    json.loads(sb["images_json"]), sb["packshot"], board_dir(sb_id),
                                    " ".join(body.hint.split())[:200], db.brand_memory(sb["brand"]))
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(502, f"The director could not write a new idea ({type(e).__name__}). Try again.")
    db.run("UPDATE shots SET prompt=?, camera=?, reference_image=?, caption=?, voiceover=? WHERE id=?",
           (new["prompt"], new["camera"], new["reference_image"], new["caption"], new["voiceover"], shot_id))
    _stale(shot_id)
    _touch(sb_id)
    return get_storyboard(sb_id, client)


class Approve(BaseModel):
    square: bool = False                     # also make a 1:1 version


@router.post("/api/storyboards/{sb_id}/approve")
def approve(sb_id: int, body: Approve | None = None, client=Depends(current_client)):
    """'Make video': queue the storyboard. Only shots without an up-to-date clip are rendered."""
    sb = _editable(sb_id, client)
    if sb["status"] == "done":
        raise HTTPException(409, "The video is already up to date. Change something or use 'Redo shot'.")
    shots = _shots(sb_id, client)
    if not shots or shots[-1]["kind"] != "endcard" or len(shots) < 2:
        raise HTTPException(400, "The storyboard needs at least one shot and the end card last.")
    _check_render_limit()
    _queue(sb_id, client, (body or Approve()).square)
    return get_storyboard(sb_id, client)


def _queue(sb_id, client, square):
    db.add_usage("render", client)
    db.run("UPDATE storyboards SET status='approved', want_square=?, error=NULL, progress='Waiting in the queue…', "
           "updated_at=datetime('now') WHERE id=?", (1 if square else 0, sb_id))
    db.run("UPDATE shots SET status='queued' WHERE storyboard_id=? AND status IN ('idea', 'error')", (sb_id,))
    workqueue.JOB_QUEUE.put(("story", sb_id))


@router.post("/api/storyboards/{sb_id}/shots/{shot_id}/redo")
def redo_shot(sb_id: int, shot_id: int, client=Depends(current_client)):
    """Make one shot again (a new take), keep all others, then stitch again."""
    sb = _board(sb_id, client)
    if sb["status"] not in ("done", "render_error"):
        raise HTTPException(409, "Redo works on a finished video. Use 'Make video' for a draft.")
    _shot(sb_id, shot_id, client)
    _check_render_limit()
    db.run("UPDATE shots SET status='idea', attempt=attempt+1 WHERE id=?", (shot_id,))
    _queue(sb_id, client, bool(sb["want_square"]))
    return get_storyboard(sb_id, client)


# ------------------------------------------------------------------ video files

@router.get("/api/storyboards/{sb_id}/video")
def storyboard_video(sb_id: int, square: int = 0, download: int = 0, client=Depends(current_client)):
    sb = _board(sb_id, client)
    p = sb["square_path" if square else "video_path"]
    if not p or not os.path.exists(p):
        raise HTTPException(404)
    name = f"story_{sb_id}{'_1x1' if square else ''}.mp4"
    return FileResponse(p, media_type="video/mp4", filename=name if download else None)


@router.get("/api/storyboards/{sb_id}/shots/{shot_id}/clip")
def shot_clip(sb_id: int, shot_id: int, client=Depends(current_client)):
    s = _shot(sb_id, shot_id, client)
    if not s["clip_path"] or not os.path.exists(s["clip_path"]):
        raise HTTPException(404)
    return FileResponse(s["clip_path"], media_type="video/mp4")


# ------------------------------------------------------------------ rendering (runs in the ONE queue worker)

def _set(sb_id, **kw):
    db.run(f"UPDATE storyboards SET {', '.join(k + '=?' for k in kw)}, updated_at=datetime('now') WHERE id=?",
           (*kw.values(), sb_id))


def _packshot_cutout(sb, d):
    """Packshot without background (cached per packshot). rembg is the RAM-heavy step: once per storyboard."""
    stem = os.path.splitext(sb["packshot"])[0]
    p = os.path.join(d, f"cut_{stem}.png")
    if not os.path.exists(p):
        with open(os.path.join(d, sb["packshot"]), "rb") as f:
            png = pipeline.cutout(f.read())
        with open(p, "wb") as f:
            f.write(png)
    return p


def _make_shot(s, sb, images, product, cut, d, raw):
    if SHOT_PROVIDER != "placeholder":
        raise RuntimeError(f"SHOT_PROVIDER={SHOT_PROVIDER} is not connected yet (Day 4); use placeholder")
    pack = sb["packshot"]
    others = [im["file"] for im in images if im["file"] != pack]
    dur = float(s["duration_s"])
    ref = s["reference_image"] if s["reference_image"] in [im["file"] for im in images] else None
    if s["kind"] == "endcard":
        with open(cut, "rb") as f:
            colors = (product.get("colors") or templates.colors_from_image(f.read())
                      or pipeline.CATEGORY_COLORS.get(sb["category"] or "other", []))
        logo = os.path.join(d, "logo.png")
        look = pipeline.template_order(sb["category"] or "other", sb["brief"] or "")[0]
        editor.endcard(cut, raw, s["caption"], product.get("name") or sb["title"], product.get("price_text"),
                       colors, logo if os.path.exists(logo) else None, look, dur)
    elif s["kind"] == "product":
        backdrop = ref if ref and ref != pack else (others[s["idx"] % len(others)] if others else pack)
        editor.product_shot(cut, os.path.join(d, backdrop), s["camera"], dur, raw, s["attempt"])
    else:
        if ref:
            path, abstract = ref, False
        elif others:
            path, abstract = others[(s["idx"] + s["attempt"]) % len(others)], False
        else:                                  # only the packshot: story shots must not show the product
            path, abstract = pack, True
        editor.story_shot(os.path.join(d, path), s["camera"], dur, raw, s["attempt"], abstract)


def render_storyboard(sb_id):
    rows = db.q("SELECT * FROM storyboards WHERE id=?", (sb_id,))
    if not rows or rows[0]["status"] != "approved":
        return                                 # edited or rendered meanwhile
    sb, client = rows[0], rows[0]["client_id"]
    d = board_dir(sb_id)
    _set(sb_id, status="rendering", progress="Preparing…", error=None)
    try:
        images, product = json.loads(sb["images_json"]), json.loads(sb["product_json"])
        shots = _shots(sb_id, client)
        cut = _packshot_cutout(sb, d)
        for k, s in enumerate(shots):
            if s["status"] == "done" and s["clip_path"] and os.path.exists(s["clip_path"]):
                continue
            db.run("UPDATE shots SET status='rendering', error=NULL WHERE id=?", (s["id"],))
            _set(sb_id, progress=f"Making shot {k + 1} of {len(shots)}…")
            raw = os.path.join(d, f"raw_{s['id']}_{s['attempt']}.mp4")
            try:
                _make_shot(s, sb, images, product, cut, d, raw)
            except Exception as e:
                db.run("UPDATE shots SET status='error', error=? WHERE id=?", (str(e)[:300], s["id"]))
                raise RuntimeError(f"Shot {k + 1}: {e}")
            if s["clip_path"] and s["clip_path"] != raw and os.path.exists(s["clip_path"]):
                os.remove(s["clip_path"])      # the old take of a redone shot
            db.run("UPDATE shots SET status='done', clip_path=? WHERE id=?", (raw, s["id"]))

        _set(sb_id, progress="Voiceover…")
        shots = _shots(sb_id, client)
        durs = [float(s["duration_s"]) for s in shots]
        starts, total = editor.shot_starts(durs)
        items, rate, voice_end = editor.voice_plan([s["voiceover"] for s in shots], starts, total, sb["lang"], d)
        hold = round(min(1.5, max(0.0, voice_end + 0.35 - total)), 2)   # end card stays a bit longer if needed
        if hold:
            durs[-1] += hold
            total += hold
        tmp = [p for p, _ in items]

        _set(sb_id, progress="Putting the shots together…")
        finished = []
        for s, dur in zip(shots, durs):        # finished shot (format + caption) is cached until clip/caption change
            out = os.path.join(d, f"fin_{s['id']}.mp4")
            cap = None if s["kind"] == "endcard" else s["caption"]
            key = json.dumps([os.path.basename(s["clip_path"]), cap, dur, editor.XFADE])
            key_path = out + ".key"
            cached = os.path.exists(out) and os.path.exists(key_path) and open(key_path).read() == key
            if not cached:
                editor.finish_shot(s["clip_path"], out, dur, cap, d, s["id"])
                with open(key_path, "w") as f:
                    f.write(key)
            finished.append(out)
        silent = os.path.join(d, "silent.mp4")
        tmp.append(silent)
        editor.stitch(finished, durs, silent)

        _set(sb_id, progress="Music and final mix…")
        final_tmp = os.path.join(d, "story.tmp.mp4")
        editor.mix_audio(silent, items, pipeline.pick_music(), final_tmp, total)
        final = os.path.join(d, "story.mp4")
        os.replace(final_tmp, final)
        square = None
        if sb["want_square"]:
            _set(sb_id, progress="Making the 1:1 version…")
            sq_tmp = os.path.join(d, "story_1x1.tmp.mp4")
            editor.square_version(final, sq_tmp)
            square = os.path.join(d, "story_1x1.mp4")
            os.replace(sq_tmp, square)
        keep = {os.path.basename(p) for p in finished} | {os.path.basename(s["clip_path"]) for s in shots}
        keep |= {os.path.basename(p) + ".key" for p in finished}
        for name in os.listdir(d):              # temp files + clips/finished shots of deleted or redone shots
            if (name.startswith(("raw_", "fin_")) and name not in keep) or name.startswith(("vo_", "shade_", "cap_")):
                os.remove(os.path.join(d, name))
        for p in tmp:
            if os.path.exists(p):
                os.remove(p)
        if not sb["want_square"]:
            old_sq = os.path.join(d, "story_1x1.mp4")
            if os.path.exists(old_sq):
                os.remove(old_sq)
        _set(sb_id, status="done", progress=None, video_path=final, square_path=square)
        print(f"[story {sb_id}] done: {total:.1f}s (end card +{hold}s), fastest voice line {rate}%", flush=True)
    except Exception as e:
        traceback.print_exc()
        _set(sb_id, status="render_error", progress=None, error=str(e)[:500])
