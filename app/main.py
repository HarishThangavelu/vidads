"""AdGen web app: upload photo + 3-4 words, get finished vertical video ads."""
import json
import os
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

import shutil

from . import brandkit, db, gemini, pipeline, stories, workqueue
from .auth import auth

NUM_VARIANTS = int(os.environ.get("NUM_VARIANTS", "3"))
MAX_JOBS_PER_DAY = int(os.environ.get("MAX_JOBS_PER_DAY", "20"))   # cost guard
HERE = os.path.dirname(__file__)

app = FastAPI(title="AdGen")
app.include_router(stories.router)


TEMPLATE_WORKERS = int(os.environ.get("TEMPLATE_WORKERS", "1"))  # template variants rendered at once (RAM!)
JOB_QUEUE = workqueue.JOB_QUEUE                                  # ONE worker: max 1 job running server-wide


def _job_worker():
    while True:
        item = JOB_QUEUE.get()
        try:
            if isinstance(item, tuple) and item[0] == "story":
                stories.render_storyboard(item[1])
            else:
                run_job(item)
        except Exception:
            traceback.print_exc()
        finally:
            JOB_QUEUE.task_done()


@app.on_event("startup")
def startup():
    db.init()
    # jobs cut off by a restart can't resume mid-way; waiting jobs are picked up again in order
    db.run("UPDATE jobs SET status='error', error='Interrupted by a server restart, please start again' "
           "WHERE status IN ('planning', 'generating')")
    for row in db.q("SELECT id FROM jobs WHERE status='queued' ORDER BY id"):
        JOB_QUEUE.put(row["id"])
    stories.recover_after_restart()       # story renders resume: finished shots are kept
    threading.Thread(target=_job_worker, daemon=True, name="job-worker").start()


def job_dir(job_id):
    d = os.path.join(db.DATA_DIR, "jobs", str(job_id))
    os.makedirs(d, exist_ok=True)
    return d


# ------------------------------------------------------------------ background worker

def run_variant(job, variant_id, plan, photo, mime, logo_path, cutout_png=None, colors=None, clip_path=None):
    d = job_dir(job["id"])
    i = plan["_idx"]
    try:
        if clip_path:  # Task 4b: the customer's own clip gets our text, badge, logo, music and voice
            db.run("UPDATE variants SET status='video' WHERE id=?", (variant_id,))
            raw = pipeline.finish_clip(clip_path, plan, job["words"], job["duration"],
                                       os.path.join(d, f"raw_{i}.mp4"), colors, logo_path, job.get("badge"), i)
            db.run("UPDATE variants SET status='compose' WHERE id=?", (variant_id,))
            voice = pipeline.voiceover(plan.get("voiceover"), job["lang"], os.path.join(d, f"voice_{i}.mp3"))
            final = pipeline.compose(raw, os.path.join(d, f"ad_{i}.mp4"), None, None, None, voice,
                                     pipeline.pick_music(), draw_text=False)
            db.run("UPDATE variants SET video_path=?, status='done' WHERE id=?", (final, variant_id))
            return
        if cutout_png is not None:  # VIDEO_PROVIDER=template: no scene image, the template is the video
            db.run("UPDATE variants SET status='video' WHERE id=?", (variant_id,))
            raw = pipeline.animate_template(cutout_png, plan, i, job["words"], job["duration"],
                                            os.path.join(d, f"raw_{i}.mp4"), colors, logo_path,
                                            job.get("badge"))
            db.run("UPDATE variants SET status='compose' WHERE id=?", (variant_id,))
            voice = pipeline.voiceover(plan.get("voiceover"), job["lang"], os.path.join(d, f"voice_{i}.mp3"))
            final = pipeline.compose(raw, os.path.join(d, f"ad_{i}.mp4"), None, None, None, voice,
                                     pipeline.pick_music(), draw_text=False)  # text + logo already drawn
            db.run("UPDATE variants SET video_path=?, status='done' WHERE id=?", (final, variant_id))
            return
        db.run("UPDATE variants SET status='image' WHERE id=?", (variant_id,))
        try:
            img = pipeline.make_scene(photo, mime, plan)
        except Exception as e:  # image AI failed -> still deliver an ad: product on a blurred backdrop
            print(f"[scene fallback] {e}")
            img = pipeline._canvas(photo, blurred_backdrop=True)
        img_path = os.path.join(d, f"scene_{i}.png")
        with open(img_path, "wb") as f:
            f.write(img)
        db.run("UPDATE variants SET image_path=?, status='video' WHERE id=?", (img_path, variant_id))

        raw = pipeline.animate(img, plan["motion_prompt"], job["duration"], os.path.join(d, f"raw_{i}.mp4"))

        db.run("UPDATE variants SET status='compose' WHERE id=?", (variant_id,))
        voice = pipeline.voiceover(plan.get("voiceover"), job["lang"], os.path.join(d, f"voice_{i}.mp3"))
        final = pipeline.compose(raw, os.path.join(d, f"ad_{i}.mp4"), plan.get("headline"),
                                 plan.get("subline"), logo_path, voice, pipeline.pick_music())
        db.run("UPDATE variants SET video_path=?, status='done' WHERE id=?", (final, variant_id))
    except Exception as e:
        traceback.print_exc()
        db.run("UPDATE variants SET status='error', error=? WHERE id=?", (str(e)[:500], variant_id))


def _job_inputs(job_id):
    """Photo + logo are stored in the job folder, so a queued job only needs its id."""
    d = job_dir(job_id)
    mime, photo = "image/jpeg", None
    for name, m in (("product.jpg", "image/jpeg"), ("product.png", "image/png")):
        p = os.path.join(d, name)
        if os.path.exists(p):
            with open(p, "rb") as f:
                photo, mime = f.read(), m
            break
    if photo is None:
        raise RuntimeError("Product photo missing")
    logo = os.path.join(d, "logo.png")
    return photo, mime, (logo if os.path.exists(logo) else None)


CLIP_EXT = ("mp4", "mov", "m4v", "webm")
MAX_CLIP = 100 * 1024 * 1024


def _job_clip(job_id):
    d = job_dir(job_id)
    for ext in CLIP_EXT:
        p = os.path.join(d, f"clip.{ext}")
        if os.path.exists(p):
            return p
    return None


def _brand_dir(brand):
    import hashlib
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in brand)[:40] or "_"
    safe += "-" + hashlib.sha1(brand.encode()).hexdigest()[:8]     # "a.b" and "a_b" get different folders
    d = os.path.join(db.DATA_DIR, "brands", safe)
    os.makedirs(d, exist_ok=True)
    return d


def run_job(job_id):
    job = db.q("SELECT * FROM jobs WHERE id=?", (job_id,))[0]
    try:
        photo, mime, logo_path = _job_inputs(job_id)
        kit = db.brand_kit(job["brand"])
        logo_path = logo_path or kit["logo_path"]            # uploaded logo wins, else the brand's saved logo
        db.run("UPDATE jobs SET status='planning' WHERE id=?", (job_id,))
        memory = db.brand_memory(job["brand"])
        try:
            plans = pipeline.plan_ads(job["words"], photo, mime, job["lang"], NUM_VARIANTS, memory,
                                      product=_kit_info(job.get("kit_id")), badge=job.get("badge"))
        except Exception as e:
            if pipeline.VIDEO_PROVIDER != "template" and not _job_clip(job_id):
                raise
            print(f"[planner fallback] {type(e).__name__}: {str(e)[:200]}", flush=True)
            plans = pipeline.fallback_plans(job["words"], job["lang"], NUM_VARIANTS)
            db.run("UPDATE jobs SET notice=? WHERE id=?",
                   ("Basic text used: AI writing is paused (the paid Gemini plan is not switched on yet)."
                    if gemini.paused() else "Basic text used: the AI text writer was not reachable.", job_id))

        if pipeline.VIDEO_PROVIDER == "template" or _job_clip(job_id):
            plans = pipeline.assign_templates(plans, NUM_VARIANTS, f'{job["words"]} {job.get("badge") or ""}')
        db.run("UPDATE jobs SET status='generating' WHERE id=?", (job_id,))
        cutout_png = colors = None
        workers = None
        clip_path = _job_clip(job_id)
        if clip_path:                         # own clip: no cutout needed (saves RAM), variants one by one
            colors = kit["colors"] or pipeline.CATEGORY_COLORS.get(plans[0].get("category"), [])
            workers = TEMPLATE_WORKERS
        elif pipeline.VIDEO_PROVIDER == "template":
            # one cutout per job, shared by all variants (rembg is the RAM-heavy step)
            cutout_png = pipeline.cutout(photo)
            with open(os.path.join(job_dir(job_id), "cutout.png"), "wb") as f:
                f.write(cutout_png)
            from . import templates
            colors = (kit["colors"] or templates.colors_from_image(cutout_png)        # brand, else product,
                      or pipeline.CATEGORY_COLORS.get(plans[0].get("category"), []))  # else category colours
            workers = TEMPLATE_WORKERS
        work = []
        for i, plan in enumerate(plans):
            plan["_idx"] = i
            vid = db.run("INSERT INTO variants(job_id, brand, idx, plan_json) VALUES(?,?,?,?)",
                         (job_id, job["brand"], i, json.dumps(plan, ensure_ascii=False)))
            work.append((vid, plan))
        with ThreadPoolExecutor(max_workers=max(1, workers or len(work))) as pool:
            for vid, plan in work:
                pool.submit(run_variant, job, vid, plan, photo, mime, logo_path, cutout_png, colors, clip_path)
        db.run("UPDATE jobs SET status='done' WHERE id=?", (job_id,))
    except Exception as e:
        traceback.print_exc()
        db.run("UPDATE jobs SET status='error', error=? WHERE id=?", (str(e)[:500], job_id))


# ------------------------------------------------------------------ API

@app.get("/", response_class=HTMLResponse)
def index(user=Depends(auth)):
    with open(os.path.join(HERE, "static", "index.html"), encoding="utf-8") as f:
        return f.read()


@app.post("/api/jobs")
async def create_job(
    brand: str = Form(...),
    words: str = Form(...),
    lang: str = Form("de"),
    duration: int = Form(5),
    photo: list[UploadFile] | None = File(None),   # up to 5 photos; the first is used for now
    logo: UploadFile | None = File(None),
    kit_id: str | None = Form(None),          # product page loaded via /api/brandkit (optional)
    kit_image: str | None = Form(None),       # chosen product image from that page, e.g. "img_0.jpg"
    badge: str | None = Form(None),           # optional price/discount badge, e.g. "-30%"
    clip: UploadFile | None = File(None),     # Task 4b: own video clip (mp4), used instead of a template
    user=Depends(auth),
):
    if db.jobs_today() >= MAX_JOBS_PER_DAY:
        raise HTTPException(429, f"Daily limit of {MAX_JOBS_PER_DAY} jobs reached (cost guard).")
    if len(words.split()) > 8:
        raise HTTPException(400, "Keep it short: 3-4 words are enough.")
    kit_id = kit_id if kit_id and kit_id.isalnum() and len(kit_id) == 16 else None
    uploads = [p for p in (photo or []) if p is not None and p.filename][:5]
    if uploads:
        mime = uploads[0].content_type or "image/jpeg"
        if mime not in ("image/jpeg", "image/png", "image/webp"):
            raise HTTPException(400, "Photo must be JPG, PNG or WEBP.")
        photo_bytes = await uploads[0].read()
        if len(photo_bytes) > 10 * 1024 * 1024:
            raise HTTPException(400, "Photo too large (max 10 MB).")
    elif kit_id and kit_image and kit_image.startswith("img_") and kit_file_path(kit_id, kit_image):
        with open(kit_file_path(kit_id, kit_image), "rb") as f:
            photo_bytes = f.read()
        mime = "image/png" if kit_image.endswith(".png") else "image/jpeg"
    elif clip is not None and clip.filename:
        photo_bytes, mime = None, "image/jpeg"   # a still from the clip is used for the planner
    else:
        raise HTTPException(400, "Upload a product photo or load a product page and pick an image.")
    clip_ext = None
    if clip is not None and clip.filename:
        clip_ext = clip.filename.rsplit(".", 1)[-1].lower() if "." in clip.filename else ""
        if clip_ext not in CLIP_EXT:
            raise HTTPException(400, "Video clip must be MP4, MOV or WEBM.")
    if mime == "image/webp":                  # store as PNG so the rest of the pipeline sees jpg/png only
        from PIL import Image
        import io as _io
        try:
            im = Image.open(_io.BytesIO(photo_bytes))
            if im.width * im.height > 40_000_000:
                raise ValueError("too many pixels")
            buf = _io.BytesIO()
            im.save(buf, "PNG")
        except Exception:
            raise HTTPException(400, "Could not read that WEBP photo (broken or too large).")
        photo_bytes, mime = buf.getvalue(), "image/png"

    brand = brand.strip().lower()[:60]
    badge = (badge or "").strip()[:14] or None
    kit = _kit_info(kit_id)
    if kit and (kit.get("colors") or kit.get("logo_file")):   # the product page's brand look -> this brand
        logo_src = os.path.join(db.DATA_DIR, "brandkit", kit_id, "logo.png") if kit.get("logo_file") else None
        brand_logo = None
        if logo_src and os.path.exists(logo_src):
            brand_logo = os.path.join(_brand_dir(brand), "logo.png")
            shutil.copyfile(logo_src, brand_logo)
        db.set_brand_kit(brand, kit.get("colors"), brand_logo)
    job_id = db.run("INSERT INTO jobs(brand, words, lang, duration, kit_id, badge) VALUES(?,?,?,?,?,?)",
                    (brand, words.strip(), lang if lang in ("de", "en") else "de", 10 if duration >= 10 else 5,
                     kit_id, badge))
    d = job_dir(job_id)
    try:
        if clip_ext:
            clip_path, size = os.path.join(d, f"clip.{clip_ext}"), 0
            with open(clip_path, "wb") as f:
                while chunk := await clip.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_CLIP:
                        raise HTTPException(400, "Video clip too large (max 100 MB).")
                    f.write(chunk)
            if not pipeline.clip_frame(clip_path, os.path.join(d, "clip_frame.jpg")):
                raise HTTPException(400, "Could not read that video clip.")
            if photo_bytes is None:
                os.replace(os.path.join(d, "clip_frame.jpg"), os.path.join(d, "product.jpg"))
        if photo_bytes is not None:
            with open(os.path.join(d, "product" + (".png" if mime == "image/png" else ".jpg")), "wb") as f:
                f.write(photo_bytes)
        logo_path = None
        if logo is not None and logo.filename:
            logo_path = os.path.join(d, "logo.png")
            with open(logo_path, "wb") as f:
                f.write(await logo.read())
    except Exception as e:                    # never leave a half-created job 'queued'
        shutil.rmtree(d, ignore_errors=True)
        msg = e.detail if isinstance(e, HTTPException) else f"upload failed: {type(e).__name__}"
        db.run("UPDATE jobs SET status='error', error=? WHERE id=?", (str(msg)[:200], job_id))
        raise

    JOB_QUEUE.put(job_id)          # status stays 'queued' until the single worker picks it up
    return {"job_id": job_id}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int, user=Depends(auth)):
    rows = db.q("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not rows:
        raise HTTPException(404)
    variants = db.q("SELECT id, idx, plan_json, status, error, video_path, rating FROM variants "
                    "WHERE job_id=? ORDER BY idx", (job_id,))
    for v in variants:
        p = json.loads(v.pop("plan_json"))
        v.update(style=p.get("style"), headline=p.get("headline"), subline=p.get("subline"),
                 category=pipeline.CATEGORY_LABELS.get(p.get("category")) if p.get("category") else None,
                 voiceover=p.get("voiceover"))
        v["video_url"] = f"/api/variants/{v['id']}/video" if v.pop("video_path") else None
    ahead = 0
    if rows[0]["status"] == "queued":
        ahead = db.q("SELECT COUNT(*) AS n FROM jobs WHERE id < ? AND status IN "
                     "('queued', 'planning', 'generating')", (job_id,))[0]["n"]
    return {**rows[0], "variants": variants, "jobs_ahead": ahead}


class BrandKitRequest(BaseModel):
    url: str
    brand: str | None = None


@app.post("/api/brandkit")
def post_brandkit(body: BrandKitRequest, user=Depends(auth)):
    """Read a product page: name, price, description, images, logo, colours. Saves colours + logo to the brand."""
    kit_id, d = brandkit.new_kit_dir(db.DATA_DIR)
    try:
        kit = brandkit.from_product_url(body.url[:2000], d)
    except brandkit.BrandKitError as e:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(422, str(e))
    except Exception as e:
        traceback.print_exc()
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(502, f"Could not read that page ({type(e).__name__}). Please upload photos instead.")
    with open(os.path.join(d, "kit.json"), "w") as f:
        json.dump(kit, f, ensure_ascii=False)
    brand = (body.brand or "").strip().lower()[:60]
    if brand and (kit["colors"] or kit["logo_file"]):
        logo_path = None
        if kit["logo_file"]:
            logo_path = os.path.join(_brand_dir(brand), "logo.png")
            shutil.copyfile(os.path.join(d, kit["logo_file"]), logo_path)
        db.set_brand_kit(brand, kit["colors"], logo_path)
    return {
        "kit_id": kit_id, "url": kit["url"], "name": kit["name"], "brand": kit["brand"],
        "description": kit["description"], "price": kit["price"], "currency": kit["currency"],
        "price_text": kit["price_text"], "colors": kit["colors"], "saved_to_brand": brand or None,
        "logo_url": f"/api/brandkit/{kit_id}/file/{kit['logo_file']}" if kit["logo_file"] else None,
        "images": [{**im, "url": f"/api/brandkit/{kit_id}/file/{im['file']}"} for im in kit["images"]],
    }


def _kit_info(kit_id):
    """Saved product page info for a job (or None)."""
    if not kit_id or not (kit_id.isalnum() and len(kit_id) == 16):
        return None
    try:
        with open(os.path.join(db.DATA_DIR, "brandkit", kit_id, "kit.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def kit_file_path(kit_id, name):
    """Path of a file saved by /api/brandkit, or None (ids and names are checked, no path tricks)."""
    if not (kit_id.isalnum() and len(kit_id) == 16):
        return None
    if name != "logo.png" and not (name.startswith("img_") and name[4:].split(".")[0].isdigit()
                                   and name.rsplit(".", 1)[-1] in ("jpg", "png")):
        return None
    p = os.path.join(db.DATA_DIR, "brandkit", kit_id, name)
    return p if os.path.exists(p) else None


@app.get("/api/brandkit/{kit_id}/file/{name}")
def brandkit_file(kit_id: str, name: str, user=Depends(auth)):
    p = kit_file_path(kit_id, name)
    if not p:
        raise HTTPException(404)
    return FileResponse(p, media_type="image/png" if p.endswith(".png") else "image/jpeg")


class Rating(BaseModel):
    rating: int  # -1, 0, 1


@app.post("/api/variants/{variant_id}/rate")
def rate(variant_id: int, body: Rating, user=Depends(auth)):
    db.run("UPDATE variants SET rating=? WHERE id=?", (max(-1, min(1, body.rating)), variant_id))
    return {"ok": True}


@app.get("/api/variants/{variant_id}/video")
def video(variant_id: int, download: int = 0, user=Depends(auth)):
    rows = db.q("SELECT video_path FROM variants WHERE id=?", (variant_id,))
    if not rows or not rows[0]["video_path"] or not os.path.exists(rows[0]["video_path"]):
        raise HTTPException(404)
    if download:
        db.run("UPDATE variants SET downloaded=1 WHERE id=?", (variant_id,))  # a download = strong "like"
        return FileResponse(rows[0]["video_path"], media_type="video/mp4", filename=f"ad_{variant_id}.mp4")
    return FileResponse(rows[0]["video_path"], media_type="video/mp4")


class Notes(BaseModel):
    notes: str


@app.get("/api/brands/{brand}")
def get_brand(brand: str, user=Depends(auth)):
    b = brand.strip().lower()
    kit = db.brand_kit(b)
    return {**db.brand_memory(b), "colors": kit["colors"], "has_logo": bool(kit["logo_path"])}


@app.put("/api/brands/{brand}")
def put_brand(brand: str, body: Notes, user=Depends(auth)):
    db.set_brand_notes(brand.strip().lower(), body.notes[:1000])
    return {"ok": True}


@app.get("/api/status")
def app_status(user=Depends(auth)):
    """Shown as a banner on every page while AI writing is paused."""
    return {"ai_paused": gemini.paused(), "message": gemini.PAUSED_MSG if gemini.paused() else ""}


@app.get("/healthz")
def healthz():
    return {"ok": True}
