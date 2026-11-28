"""v2 story ads, Day 1: create a storyboard from chosen images, review/edit it, approve it.

Nothing expensive runs before approval: creating a storyboard is one LLM call (the director), each
"new idea" for a shot is one more. Both count against MAX_STORYBOARDS_PER_DAY. Rendering comes on Day 2.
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

from . import db, director
from .auth import auth, current_client

MAX_STORYBOARDS_PER_DAY = int(os.environ.get("MAX_STORYBOARDS_PER_DAY", "30"))  # director calls per day
MAX_IMAGES = 12
MAX_UPLOAD = 10 * 1024 * 1024
HERE = os.path.dirname(__file__)
IMG_RE = re.compile(r"^img_\d{2}\.(jpg|png)$")
EDITABLE = ("draft", "approved")

router = APIRouter()
DIRECTOR_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="director")  # LLM only, not the render queue


def board_dir(sb_id):
    d = os.path.join(db.DATA_DIR, "storyboards", str(int(sb_id)))
    os.makedirs(d, exist_ok=True)
    return d


def recover_after_restart():
    db.run("UPDATE storyboards SET status='error', error='Interrupted by a server restart, please start again' "
           "WHERE status='drafting'")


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
    brand: str = Form(...),
    lang: str = Form("de"),
    total_s: int = Form(30),
    brief: str = Form(""),
    kit_id: str | None = Form(None),
    kit_images: str = Form(""),              # comma-separated kit file names, in the order the user picked
    packshot: str = Form(""),                # a kit file name, or "upload:N"
    photo: list[UploadFile] | None = File(None),
    client=Depends(current_client),
):
    _check_limit()
    if total_s not in director.LENGTHS:
        raise HTTPException(400, "Length must be 15, 30 or 45 seconds.")
    brief = " ".join((brief or "").split())
    if len(brief.split()) > 12:
        raise HTTPException(400, "Keep the brief short (max 12 words).")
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

    brand = brand.strip().lower()[:60]
    product = {k: kit.get(k) for k in ("url", "name", "brand", "description", "category", "price_text", "colors")} \
        if kit else {}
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
        if kit and kit.get("logo_file") and os.path.exists(os.path.join(kit_d, kit["logo_file"])):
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
        "shots": [{k: s[k] for k in ("id", "idx", "duration_s", "kind", "prompt", "camera", "reference_image",
                                     "caption", "voiceover", "status")} for s in shots],
        "warnings": _warnings(sb, shots) if sb["status"] in EDITABLE else [],
        "cameras": list(director.CAMERAS),
    }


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
    """Any edit after approval needs a new approval (nothing has been rendered yet on Day 1)."""
    db.run("UPDATE storyboards SET status='draft', updated_at=datetime('now') WHERE id=?", (sb_id,))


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
    if upd:
        db.run(f"UPDATE shots SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), shot_id))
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
    _touch(sb_id)
    return get_storyboard(sb_id, client)


@router.post("/api/storyboards/{sb_id}/approve")
def approve(sb_id: int, client=Depends(current_client)):
    """'Make video'. Day 1: marks the storyboard approved. Day 2 queues the shots for rendering."""
    _editable(sb_id, client)
    shots = _shots(sb_id, client)
    if not shots or shots[-1]["kind"] != "endcard" or len(shots) < 2:
        raise HTTPException(400, "The storyboard needs at least one shot and the end card last.")
    db.run("UPDATE storyboards SET status='approved', updated_at=datetime('now') WHERE id=?", (sb_id,))
    return get_storyboard(sb_id, client)
