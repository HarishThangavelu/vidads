"""AdGen web app: upload photo + 3-4 words, get finished vertical video ads."""
import json
import os
import queue
import secrets
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from . import db, pipeline

NUM_VARIANTS = int(os.environ.get("NUM_VARIANTS", "3"))
MAX_JOBS_PER_DAY = int(os.environ.get("MAX_JOBS_PER_DAY", "20"))   # cost guard
APP_USER = os.environ.get("APP_USER", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
HERE = os.path.dirname(__file__)

app = FastAPI(title="AdGen")
security = HTTPBasic()


def auth(creds: HTTPBasicCredentials = Depends(security)):
    ok_user = secrets.compare_digest(creds.username.encode(), APP_USER.encode())
    ok_pass = bool(APP_PASSWORD) and secrets.compare_digest(creds.password.encode(), APP_PASSWORD.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})
    return creds.username


TEMPLATE_WORKERS = int(os.environ.get("TEMPLATE_WORKERS", "1"))  # template variants rendered at once (RAM!)
JOB_QUEUE: "queue.Queue[int]" = queue.Queue()                    # ONE worker: max 1 job running server-wide


def _job_worker():
    while True:
        job_id = JOB_QUEUE.get()
        try:
            run_job(job_id)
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
    threading.Thread(target=_job_worker, daemon=True, name="job-worker").start()


def job_dir(job_id):
    d = os.path.join(db.DATA_DIR, "jobs", str(job_id))
    os.makedirs(d, exist_ok=True)
    return d


# ------------------------------------------------------------------ background worker

def run_variant(job, variant_id, plan, photo, mime, logo_path, cutout_png=None, colors=None):
    d = job_dir(job["id"])
    i = plan["_idx"]
    try:
        if cutout_png is not None:  # VIDEO_PROVIDER=template: no scene image, the template is the video
            db.run("UPDATE variants SET status='video' WHERE id=?", (variant_id,))
            raw = pipeline.animate_template(cutout_png, plan, i, job["words"], job["duration"],
                                            os.path.join(d, f"raw_{i}.mp4"), colors, logo_path)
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


def run_job(job_id):
    job = db.q("SELECT * FROM jobs WHERE id=?", (job_id,))[0]
    try:
        photo, mime, logo_path = _job_inputs(job_id)
        db.run("UPDATE jobs SET status='planning' WHERE id=?", (job_id,))
        memory = db.brand_memory(job["brand"])
        plans = pipeline.plan_ads(job["words"], photo, mime, job["lang"], NUM_VARIANTS, memory)

        if pipeline.VIDEO_PROVIDER == "template":
            plans = pipeline.assign_templates(plans, NUM_VARIANTS)
        db.run("UPDATE jobs SET status='generating' WHERE id=?", (job_id,))
        cutout_png = colors = None
        workers = None
        if pipeline.VIDEO_PROVIDER == "template":
            # one cutout per job, shared by all variants (rembg is the RAM-heavy step)
            cutout_png = pipeline.cutout(photo)
            with open(os.path.join(job_dir(job_id), "cutout.png"), "wb") as f:
                f.write(cutout_png)
            from . import templates
            colors = templates.colors_from_image(cutout_png)   # replaced by brand-kit colours in Task 3
            workers = TEMPLATE_WORKERS
        work = []
        for i, plan in enumerate(plans):
            plan["_idx"] = i
            vid = db.run("INSERT INTO variants(job_id, brand, idx, plan_json) VALUES(?,?,?,?)",
                         (job_id, job["brand"], i, json.dumps(plan, ensure_ascii=False)))
            work.append((vid, plan))
        with ThreadPoolExecutor(max_workers=max(1, workers or len(work))) as pool:
            for vid, plan in work:
                pool.submit(run_variant, job, vid, plan, photo, mime, logo_path, cutout_png, colors)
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
    photo: UploadFile = File(...),
    logo: UploadFile | None = File(None),
    user=Depends(auth),
):
    if db.jobs_today() >= MAX_JOBS_PER_DAY:
        raise HTTPException(429, f"Daily limit of {MAX_JOBS_PER_DAY} jobs reached (cost guard).")
    if len(words.split()) > 8:
        raise HTTPException(400, "Keep it short: 3-4 words are enough.")
    mime = photo.content_type or "image/jpeg"
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        raise HTTPException(400, "Photo must be JPG, PNG or WEBP.")
    photo_bytes = await photo.read()
    if len(photo_bytes) > 10 * 1024 * 1024:
        raise HTTPException(400, "Photo too large (max 10 MB).")

    brand = brand.strip().lower()[:60]
    job_id = db.run("INSERT INTO jobs(brand, words, lang, duration) VALUES(?,?,?,?)",
                    (brand, words.strip(), lang if lang in ("de", "en") else "de", 10 if duration >= 10 else 5))
    d = job_dir(job_id)
    with open(os.path.join(d, "product" + (".png" if mime == "image/png" else ".jpg")), "wb") as f:
        f.write(photo_bytes)
    logo_path = None
    if logo is not None and logo.filename:
        logo_path = os.path.join(d, "logo.png")
        with open(logo_path, "wb") as f:
            f.write(await logo.read())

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
                 voiceover=p.get("voiceover"))
        v["video_url"] = f"/api/variants/{v['id']}/video" if v.pop("video_path") else None
    ahead = 0
    if rows[0]["status"] == "queued":
        ahead = db.q("SELECT COUNT(*) AS n FROM jobs WHERE id < ? AND status IN "
                     "('queued', 'planning', 'generating')", (job_id,))[0]["n"]
    return {**rows[0], "variants": variants, "jobs_ahead": ahead}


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
    return db.brand_memory(brand.strip().lower())


@app.put("/api/brands/{brand}")
def put_brand(brand: str, body: Notes, user=Depends(auth)):
    db.set_brand_notes(brand.strip().lower(), body.notes[:1000])
    return {"ok": True}


@app.get("/healthz")
def healthz():
    return {"ok": True}
