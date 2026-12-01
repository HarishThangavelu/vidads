"""The ad pipeline: 3-4 words + product photo -> plan -> scene image -> video -> finished ad.

Step 1  plan_ads()    an LLM reads the photo + words + brand memory and writes N ad plans
Step 2  make_scene()  the REAL product is placed into the planned scene (9:16)
Step 3  animate()     the scene becomes a short video
Step 4  compose()     ffmpeg adds perfect text, logo, music and a Polly voiceover

Every step has providers you switch in .env:
  LLM_PROVIDER    bedrock (AWS credits) | anthropic (API key)
  IMAGE_PROVIDER  nova (AWS credits)    | gemini (Nano Banana key) | none (free: product on blurred backdrop)
  VIDEO_PROVIDER  zoom (free, on server)| luma (AWS credits, ~$3.75/video) | fal (Kling, API key)
                  | template (free, on server: product cutout + motion-design template, skips make_scene)
"""
import base64
import io
import json
import os
import random
import re
import subprocess
import tempfile
import textwrap
import time

import httpx

from . import gemini

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "bedrock")
LLM_MODEL = os.environ.get("LLM_MODEL", "us.amazon.nova-lite-v1:0")
IMAGE_PROVIDER = os.environ.get("IMAGE_PROVIDER", "nova")
IMAGE_MODEL = os.environ.get("IMAGE_MODEL", "gemini-3.1-flash-image")   # only for IMAGE_PROVIDER=gemini
VIDEO_PROVIDER = os.environ.get("VIDEO_PROVIDER", "zoom")
VIDEO_MODEL = os.environ.get("VIDEO_MODEL", "fal-ai/kling-video/v2.5-turbo/pro/image-to-video")  # fal only

AWS_REGION = os.environ.get("AWS_REGION", "eu-central-1")               # Polly
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "us-east-1")          # LLM + Nova Canvas
LUMA_REGION = os.environ.get("LUMA_REGION", "us-west-2")                # Luma Ray2 lives in Oregon
LUMA_S3_BUCKET = os.environ.get("LUMA_S3_BUCKET", "")                   # bucket in LUMA_REGION
LUMA_RESOLUTION = os.environ.get("LUMA_RESOLUTION", "540p")

MUSIC_DIR = os.environ.get("MUSIC_DIR", "/app/music")
FONT = os.environ.get("FONT", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
W, H = 720, 1280
POLLY_VOICES = {"de": "Vicki", "en": "Joanna"}   # neural voices


def _boto(service, region):
    import boto3
    return boto3.client(service, region_name=region)


# ================================================================ Step 1: plan

PLAN_SYSTEM = """You are the creative director of a small ad studio. A busy small business gives you
a photo of their product and 3-4 words. You turn that into short vertical (9:16) social-media video ads.

Rules:
- The product in the photo must stay EXACTLY as it is: same package, label, colours, text. Never redesign it.
- Keep the product still and centred; put the motion in the surroundings (light, mist, leaves, particles,
  slow camera push-in). Moving products get distorted labels.
- Never ask the image or video model to write text. All text is added later by us.
- scene_prompt, motion_prompt and product_label are ALWAYS in English (the image/video models only read English).
- headline: max 4 words, punchy, in the requested language. subline: max 6 words, requested language.
- voiceover: one short sentence (max 12 words), requested language, natural, no hype words like "revolutionary".
- First decide the product "category" from the photo and any product page info, then follow its playbook
  for scene_prompt, motion_prompt, mood and copy:
  meat_grill: sizzle, flames, glistening close-ups, dark warm tones, energetic
  packaged_food: steam, crumbs, bright table, appetite appeal, friendly
  organic_ingredients (raw ingredients, ayurveda, organic): macro textures, roots/leaves/grains, natural
    daylight, calm, trustworthy
  beverages: condensation, splashes, ice, fresh, cool tones
  cosmetics: soft light, water ripples, clean, premium
  places (hotel, rooms, venues): slow gimbal walk-through feel, daylight, spacious, calm
  fashion (fashion, accessories): bold colour blocks, fast cuts, confident
  other: clean studio look
- Copy quality: write natural, correct, idiomatic text in the requested language. In German use proper
  compound words ("Bohnenvielfalt", not "Bohnen Vielfalt"), correct capitalisation and umlauts, no
  anglicisms unless the customer used them. Short and punchy. Re-read every headline, subline and voiceover
  and fix spelling and grammar before answering.
- If the brand has liked earlier ads, make all variants but the LAST one close to those styles, and make the
  LAST variant deliberately different (new mood/setting) so we learn if their taste changes.
  If there is no history, make every variant a clearly different style.
- Avoid anything resembling the disliked ads.

Answer with JSON only, no prose: {"category": "...", "variants": [{"style": "...", "product_label": "...",
"scene_prompt": "...", "motion_prompt": "...", "headline": "...", "subline": "...", "voiceover": "...",
"badge": "..."}]}

badge: a price or discount ONLY if the customer's words contain one (e.g. "-30%", "19,99 €"), copied exactly;
otherwise "". Never invent prices or discounts.

product_label: 2-5 words naming the physical product as seen, e.g. "white supplement jar", "green tea box".
scene_prompt: max 600 characters, describes ONLY the surroundings around the unchanged product, e.g.
"dark walnut table, dried ashwagandha roots and green leaves around, soft golden morning light, light mist,
premium natural mood, shallow depth of field, empty calm space in the upper third".
motion_prompt: max 300 characters, what moves, e.g. "slow camera push-in, soft mist drifting, golden light
flickers gently, leaves move slightly. The product stays completely still and unchanged."
"""


CATEGORIES = ("meat_grill", "packaged_food", "organic_ingredients", "beverages", "cosmetics", "places",
              "fashion", "other")
CATEGORY_LABELS = {"meat_grill": "Meat & grill", "packaged_food": "Packaged food", "organic_ingredients":
                   "Organic & natural", "beverages": "Beverages", "cosmetics": "Cosmetics", "places": "Places",
                   "fashion": "Fashion", "other": "Other"}
# brand-less fallback colours per category (used only when neither brand kit nor product gives colours)
CATEGORY_COLORS = {"meat_grill": ["#b5381f", "#e08a2e"], "packaged_food": ["#e2862b", "#d6402f"],
                   "organic_ingredients": ["#6f8f3a", "#c08b5c"], "beverages": ["#1f7fb8", "#4fc1d9"],
                   "cosmetics": ["#c98a9b", "#b9a37a"], "places": ["#3f7d8c", "#c9a46a"],
                   "fashion": ["#222a6b", "#e0473c"], "other": ["#3a6ea5", "#c9a24a"]}
_SALE_RE = re.compile(
    r"(?:^|\s)-\s?\d{1,2}\s?%"                                    # "-30%"
    r"|\b\d{1,2}\s?%\s*(?:rabatt|off|günstiger|reduziert)"          # "30% Rabatt"
    r"|\b(?:rabatt|sale|angebot|sonderangebot|black friday|cyber monday|deals?|reduziert|sparen|gratis"
    r"|discount|offer|aktion|schnäppchen)\b", re.I)


def is_sale(text):
    """Real discount/offer wording ("-30%", "Black Friday", "Rabatt"), not "100% natürlich" or "ideal"."""
    return bool(_SALE_RE.search(text or ""))


def template_order(category, words, badge=""):
    """Which look comes first: sale words -> sale first; natural products -> natural first; else premium."""
    if is_sale(f"{words} {badge}"):
        return ("sale", "premium", "natural") if category != "organic_ingredients" else ("sale", "natural", "premium")
    if category in ("organic_ingredients", "packaged_food"):
        return ("natural", "premium", "sale")
    if category in ("cosmetics", "places", "beverages"):
        return ("premium", "natural", "sale")
    if category in ("fashion", "meat_grill"):
        return ("sale", "premium", "natural")
    return TEMPLATE_ORDER


def _plan_schema(n):
    """Gemini structured output: always valid JSON with exactly n variants."""
    from google.genai import types
    S, T = types.Schema, types.Type
    s = lambda d="": S(type=T.STRING, description=d or None)
    variant = S(type=T.OBJECT, properties={
        "template": S(type=T.STRING, enum=list(TEMPLATE_ORDER)),
        "style": s(), "product_label": s(), "scene_prompt": s(), "motion_prompt": s(),
        "headline": s("max 4 words"), "subline": s("max 6 words"), "voiceover": s("max 12 words"),
        "badge": s("price/discount from the customer's words, else empty"),
    }, required=["template", "style", "product_label", "scene_prompt", "motion_prompt", "headline",
                 "subline", "voiceover", "badge"],
        property_ordering=["template", "style", "product_label", "scene_prompt", "motion_prompt", "headline",
                           "subline", "voiceover", "badge"])
    return S(type=T.OBJECT, properties={
        "category": S(type=T.STRING, enum=list(CATEGORIES)),
        "variants": S(type=T.ARRAY, items=variant, min_items=n, max_items=n),
    }, required=["category", "variants"], property_ordering=["category", "variants"])


def _call_with_retries(fn, tries=3):
    """Retry temporary LLM errors (overloaded 503, rate limit 429, timeouts) with a short backoff."""
    for attempt in range(tries):
        try:
            return fn()
        except Exception as e:
            msg = f"{type(e).__name__} {e}"
            transient = any(k in msg for k in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "overloaded",
                                                "Timeout", "timed out", "500 INTERNAL", "ServerError"))
            if not transient or attempt == tries - 1:
                raise
            wait = (5, 15)[min(attempt, 1)]
            print(f"plan_ads: LLM busy ({msg[:80]}), retry in {wait}s", flush=True)
            time.sleep(wait)


def fallback_plans(words, lang, n, subline=None):
    """No LLM available: simple plans from the customer's own words, so a template job still delivers."""
    w = " ".join((words or "").split())
    de = lang != "en"
    sub = {"premium": "Jetzt entdecken" if de else "Discover it now",
           "sale": "Nur für kurze Zeit" if de else "Limited time only",
           "natural": "Natürlich gut" if de else "Naturally good"}
    out = []
    for i in range(n):
        t = TEMPLATE_ORDER[i % len(TEMPLATE_ORDER)]
        out.append({"style": t.capitalize(), "template": t, "headline": w, "subline": subline or sub[t],
                    "voiceover": "", "badge": "", "product_label": "the product", "scene_prompt": "",
                    "motion_prompt": "", "category": "other", "_fallback": True})
    return out


def plan_ads(words, photo_bytes, photo_mime, lang, n, memory, _retry=True, product=None, badge=None, idea=None):
    """product: optional product page info (name, description, category, price) from the brand kit."""
    language = {"de": "German", "en": "English"}.get(lang, "German")
    user_text = (
        f"Words from the customer: {words!r}\n"
        f"Language for headline, subline and voiceover: {language}\n"
        f"Number of variants: {n}\n"
        f"Brand notes: {memory.get('notes') or '(none)'}\n"
        f"Ads they LIKED recently (newest first): {json.dumps(memory.get('liked', []), ensure_ascii=False)}\n"
        f"Ads they DISLIKED recently: {json.dumps(memory.get('disliked', []), ensure_ascii=False)}\n"
    )
    if badge:
        user_text += f"Price/discount badge shown in the video: {badge!r} (use it as the badge, copy fits it)\n"
    if idea:
        user_text += (f"The customer's idea for this ad (follow it): {idea!r}\n"
                      "Never invent prices or discounts; only use the ones in the product info, badge or idea.\n")
    user_text += "Prices: use them exactly as given, in the shop's own currency; never convert currencies or change amounts.\n"
    if product:
        info = {k: product.get(k) for k in ("name", "brand", "category", "price_text", "regular_price_text", "discount", "offer", "slogan", "description")
                if product.get(k)}
        if info.get("description"):
            info["description"] = info["description"][:500]
        user_text += f"Product page info: {json.dumps(info, ensure_ascii=False)}\n"
    if VIDEO_PROVIDER == "template":
        looks = {"premium": "dark, elegant premium look", "sale": "bold, loud sale/offer look",
                 "natural": "light, warm, calm natural look"}
        user_text += ("The videos use fixed motion-design looks, in this order: "
                      + "; ".join(f"variant {i + 1} = {looks[template_for(i)]}" for i in range(n))
                      + f". Return exactly {n} variants. Add \"template\": \"premium\" | \"sale\" | \"natural\" "
                      "to each variant (one of each). Write headline, subline and voiceover to fit each look.\n")
    def _call():
        if LLM_PROVIDER == "anthropic":
            import anthropic
            msg = anthropic.Anthropic().messages.create(
                model=LLM_MODEL, max_tokens=3000, system=PLAN_SYSTEM,
                messages=[{"role": "user", "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": photo_mime,
                                                 "data": base64.b64encode(photo_bytes).decode()}},
                    {"type": "text", "text": user_text}]}])
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        elif LLM_PROVIDER == "gemini":  # paid tier only (app/gemini.py)
            from google.genai import types
            client = gemini.client()  # keep a reference, or it closes mid-request
            resp = client.models.generate_content(
                model=LLM_MODEL,
                contents=[types.Part.from_bytes(data=photo_bytes, mime_type=photo_mime), user_text],
                config=types.GenerateContentConfig(system_instruction=PLAN_SYSTEM, temperature=0.8,
                                                   response_mime_type="application/json",
                                                   response_schema=_plan_schema(n)))
            gemini.log_usage(resp, LLM_MODEL, "planner")
            text = resp.text or ""

        else:  # bedrock Converse API: works with Amazon Nova, Claude and other Bedrock models
            fmt = {"image/png": "png", "image/webp": "webp"}.get(photo_mime, "jpeg")
            resp = _boto("bedrock-runtime", BEDROCK_REGION).converse(
                modelId=LLM_MODEL,
                system=[{"text": PLAN_SYSTEM}],
                messages=[{"role": "user", "content": [
                    {"image": {"format": fmt, "source": {"bytes": photo_bytes}}},
                    {"text": user_text}]}],
                inferenceConfig={"maxTokens": 3000, "temperature": 0.8},
            )
            text = "".join(c.get("text", "") for c in resp["output"]["message"]["content"])

        return text

    text = _call_with_retries(_call)
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise RuntimeError(f"Planner returned no JSON: {text[:300]}")
    raw = match.group(0)
    try:
        data = json.loads(raw)
        variants = data["variants"][:n]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        try:  # LLMs sometimes emit trailing commas; repair that once
            data = json.loads(re.sub(r",\s*([}\]])", r"\1", raw))
            variants = data["variants"][:n]
        except (json.JSONDecodeError, KeyError, TypeError):
            if _retry:
                print(f"plan_ads: bad JSON ({e}), asking the LLM again", flush=True)
                return plan_ads(words, photo_bytes, photo_mime, lang, n, memory, _retry=False, product=product,
                                badge=badge, idea=idea)
            raise RuntimeError(f"Planner returned invalid JSON: {e}") from e
    if not variants:
        raise RuntimeError("Planner returned zero variants")
    variants = [v for v in variants if isinstance(v, dict)]
    if not variants:
        raise RuntimeError("Planner returned zero variants")
    category = data.get("category") if isinstance(data, dict) else None
    category = category if category in CATEGORIES else "other"
    for v in variants:
        v["category"] = category
    return variants


# ================================================================ Step 2: scene image

_REMBG_SESSION = None


def _rembg_session():
    """One global rembg session (the u2net model is ~170 MB in RAM, so load it once, lazily)."""
    global _REMBG_SESSION
    if _REMBG_SESSION is None:
        from rembg import new_session
        _REMBG_SESSION = new_session("u2net")
    return _REMBG_SESSION


def _rounded(img, radius_frac=0.06):
    """Fallback 'cutout': the original photo with rounded corners (RGBA)."""
    from PIL import Image, ImageDraw
    img = img.convert("RGBA")
    mask = Image.new("L", img.size, 0)
    r = int(min(img.size) * radius_frac)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.width - 1, img.height - 1), radius=r, fill=255)
    img.putalpha(mask)
    return img


def cutout(photo_bytes):
    """Remove the background from a product photo -> RGBA PNG bytes, cropped to the product.

    Falls back to the original photo with rounded corners if rembg fails or the mask is (almost) empty.
    """
    from PIL import Image
    src = Image.open(io.BytesIO(photo_bytes))
    src.load()
    if max(src.size) > 1600:                          # keep memory/CPU low on the 2 GB box
        src.thumbnail((1600, 1600), Image.LANCZOS)
    if src.mode in ("RGBA", "LA", "PA") or (src.mode == "P" and "transparency" in src.info):
        rgba = src.convert("RGBA")
        alpha = rgba.getchannel("A")
        clear = sum(alpha.point(lambda a: 255 if a < 16 else 0).histogram()[255:]) / float(alpha.width * alpha.height)
        if clear > 0.05:                              # already cut out (shop PNGs): keep it, don't re-cut
            bbox = alpha.point(lambda a: 255 if a > 24 else 0).getbbox()
            if bbox:
                out = io.BytesIO()
                rgba.crop(bbox).save(out, "PNG")
                return out.getvalue()
        flat = Image.new("RGB", rgba.size, (255, 255, 255))   # transparent -> white, never black
        flat.paste(rgba, (0, 0), alpha)
        src = flat
    else:
        src = src.convert("RGB")
    result = None
    try:
        from rembg import remove
        cut = remove(src, session=_rembg_session(), post_process_mask=True).convert("RGBA")
        alpha = cut.getchannel("A")
        solid = alpha.point(lambda a: 255 if a > 24 else 0)
        bbox = solid.getbbox()
        coverage = sum(solid.histogram()[255:]) / float(alpha.width * alpha.height)
        if bbox and coverage > 0.02:
            l, t, r, b = bbox
            pad = int(0.01 * max(cut.size))
            result = cut.crop((max(0, l - pad), max(0, t - pad), min(cut.width, r + pad), min(cut.height, b + pad)))
        else:
            print(f"cutout: mask almost empty (coverage {coverage:.3f}), using rounded photo", flush=True)
    except Exception as e:
        print(f"cutout failed ({e!r}), using rounded photo", flush=True)
    if result is None:
        result = _rounded(src)
    out = io.BytesIO()
    result.save(out, "PNG")
    return out.getvalue()


def _canvas(photo_bytes, blurred_backdrop):
    """Put the product photo on a 720x1280 canvas: centred, lower-middle, top third free for the headline."""
    from PIL import Image, ImageFilter
    prod = Image.open(io.BytesIO(photo_bytes)).convert("RGB")
    if blurred_backdrop:
        bg = prod.copy()
        scale = max(W / bg.width, H / bg.height)
        bg = bg.resize((int(bg.width * scale) + 1, int(bg.height * scale) + 1))
        left, top = (bg.width - W) // 2, (bg.height - H) // 2
        bg = bg.crop((left, top, left + W, top + H)).filter(ImageFilter.GaussianBlur(40))
    else:
        bg = Image.new("RGB", (W, H), (235, 235, 235))
    box_w, box_h = int(W * 0.72), int(H * 0.48)
    scale = min(box_w / prod.width, box_h / prod.height)
    p = prod.resize((max(1, int(prod.width * scale)), max(1, int(prod.height * scale))), Image.LANCZOS)
    bg.paste(p, ((W - p.width) // 2, int(H * 0.40) + (box_h - p.height) // 2))
    out = io.BytesIO()
    bg.save(out, "PNG")
    return out.getvalue()


def make_scene(photo_bytes, photo_mime, plan):
    if IMAGE_PROVIDER == "none":
        return _canvas(photo_bytes, blurred_backdrop=True)

    if IMAGE_PROVIDER == "nova":
        # Nova Canvas OUTPAINTING: keeps the masked product pixel-exact, paints a new scene around it.
        body = {
            "taskType": "OUTPAINTING",
            "outPaintingParams": {
                "image": base64.b64encode(_canvas(photo_bytes, blurred_backdrop=False)).decode(),
                "text": plan["scene_prompt"][:1000],
                "negativeText": "text, letters, words, watermark, logo, extra products, people, hands",
                "maskPrompt": plan.get("product_label") or "the product",
                "outPaintingMode": "PRECISE",
            },
            "imageGenerationConfig": {"numberOfImages": 1, "quality": "standard", "cfgScale": 7.0},
        }
        resp = _boto("bedrock-runtime", BEDROCK_REGION).invoke_model(
            modelId=os.environ.get("NOVA_CANVAS_MODEL", "amazon.nova-canvas-v1:0"), body=json.dumps(body))
        data = json.loads(resp["body"].read())
        if data.get("error") or not data.get("images"):
            raise RuntimeError(f"Nova Canvas: {data.get('error') or 'no image returned'}")
        return base64.b64decode(data["images"][0])

    # gemini / Nano Banana (paid tier only, app/gemini.py)
    from google.genai import types
    client = gemini.client()
    prompt = (f"Place this exact product, completely unchanged (same label, colours, text), into this scene: "
              f"{plan['scene_prompt']}. Vertical 9:16, product centred in the lower half, no text anywhere.")
    resp = client.models.generate_content(
        model=IMAGE_MODEL,
        contents=[types.Part.from_bytes(data=photo_bytes, mime_type=photo_mime), prompt],
        config=types.GenerateContentConfig(response_modalities=["IMAGE"],
                                           image_config=types.ImageConfig(aspect_ratio="9:16")))
    gemini.log_usage(resp, IMAGE_MODEL, "scene_image")
    for cand in resp.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if part.inline_data and part.inline_data.data:
                return part.inline_data.data
    raise RuntimeError("Image model returned no image (it may have refused the prompt)")


# ================================================================ Step 3: video

def _zoom(image_bytes, duration, out_path):
    """Free 'camera push-in' made by ffmpeg on our own server."""
    img = out_path + ".png"
    with open(img, "wb") as f:
        f.write(image_bytes)
    fps, frames = 25, int(duration) * 25
    vf = (f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
          f"zoompan=z='min(1+0.12*on/{frames},1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
          f":d={frames}:s={W}x{H}:fps={fps}")
    res = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", img, "-vf", vf,
                          "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast",
                          "-pix_fmt", "yuv420p", out_path], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"zoom failed: {res.stderr[-300:]}")
    return out_path


def _luma(image_bytes, motion_prompt, duration, out_path):
    """Luma Ray2 on Amazon Bedrock (paid from AWS credits). Output lands in S3, we download it."""
    if not LUMA_S3_BUCKET:
        raise RuntimeError("Set LUMA_S3_BUCKET (an S3 bucket in us-west-2) to use VIDEO_PROVIDER=luma")
    br = _boto("bedrock-runtime", LUMA_REGION)
    job = br.start_async_invoke(
        modelId="luma.ray-v2:0",
        modelInput={
            "prompt": motion_prompt[:500],
            "keyframes": {"frame0": {"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": base64.b64encode(image_bytes).decode()}}},
            "aspect_ratio": "9:16",
            "duration": "9s" if int(duration) >= 9 else "5s",
            "resolution": LUMA_RESOLUTION,
            "loop": False,
        },
        outputDataConfig={"s3OutputDataConfig": {"s3Uri": f"s3://{LUMA_S3_BUCKET}/luma/"}},
    )
    arn = job["invocationArn"]
    for _ in range(120):  # up to 20 minutes
        time.sleep(10)
        st = br.get_async_invoke(invocationArn=arn)
        if st["status"] == "Completed":
            break
        if st["status"] == "Failed":
            raise RuntimeError(f"Luma failed: {st.get('failureMessage', '')[:300]}")
    else:
        raise RuntimeError("Luma timed out")
    uri = st["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"]
    bucket, _, prefix = uri.replace("s3://", "", 1).partition("/")
    s3 = _boto("s3", LUMA_REGION)
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=bucket, Prefix=prefix).get("Contents", [])
            if o["Key"].endswith(".mp4")]
    if not keys:
        raise RuntimeError("Luma finished but no mp4 found in S3")
    s3.download_file(bucket, keys[0], out_path)
    return out_path


def _fal(image_bytes, motion_prompt, duration, out_path):
    import fal_client
    image_url = fal_client.upload(image_bytes, "image/png")
    result = fal_client.subscribe(VIDEO_MODEL, arguments={
        "prompt": motion_prompt,
        "image_url": image_url,
        "duration": "10" if int(duration) >= 10 else "5",
        "negative_prompt": "text, letters, watermark, distorted label, changing product, blur, low quality",
    })
    with httpx.stream("GET", result["video"]["url"], timeout=300, follow_redirects=True) as r:
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    return out_path


TEMPLATE_ORDER = ("premium", "sale", "natural")


def template_for(idx, plan=None):
    """Variant index -> template name (0 premium, 1 sale, 2 natural), unless the plan names a valid one."""
    t = (plan or {}).get("template")
    return t if t in TEMPLATE_ORDER else TEMPLATE_ORDER[idx % len(TEMPLATE_ORDER)]


_LOOK_WORDS = {"premium": ("premium", "elegant", "dark", "luxur"), "sale": ("sale", "offer", "bold", "loud"),
               "natural": ("natural", "natur", "calm", "warm", "light")}


def assign_templates(plans, n, words="", order=None):
    """Template mode: give every plan a distinct template and make sure there are n plans.

    LLMs sometimes return fewer variants or skip a look; we match each plan to the look it was written for
    (its "template" field or keywords in "style"), then fill missing looks by reusing a plan's text.
    """
    looks = list(TEMPLATE_ORDER)
    for p in plans:
        t = p.get("template") if p.get("template") in looks else None
        if not t:
            style = (p.get("style") or "").lower()
            t = next((k for k, kws in _LOOK_WORDS.items() if any(w in style for w in kws)), None)
        p["template"] = t
    used, out = set(), []
    for p in plans:                                   # keep plans whose look is known and not taken yet
        if p["template"] and p["template"] not in used:
            used.add(p["template"])
            out.append(p)
    rest = [p for p in plans if p not in out]
    for t in looks:                                   # fill the remaining looks
        if len(out) >= n:
            break
        if t in used:
            continue
        src = rest.pop(0) if rest else dict(out[-1] if out else plans[0])   # reuse text, new look
        src = dict(src, template=t)
        used.add(t)
        out.append(src)
    if order is None:
        cat = next((p.get("category") for p in plans if p.get("category")), "other")
        order = template_order(cat, words, next((p.get("badge") for p in plans if p.get("badge")), ""))
    out.sort(key=lambda p: list(order).index(p["template"]))
    for p in out:
        p["style"] = p["template"].capitalize()
    return out[:n]


_DISCOUNT_RE = re.compile(r"-\s?\d{1,2}\s?%|\b\d{1,2}\s?%(?=\s*(?:rabatt|off|günstiger|reduziert))", re.I)
_PRICE_RE = re.compile(r"\d+(?:[.,]\d{1,2})?\s?(?:€|eur\b|\$|£|chf\b)|(?:€|\$|£)\s?\d", re.I)


def badge_for(plan, words, override=None):
    """Badge text: what the user typed in the badge field, else the planner's badge if it is a real price or
    discount, else a discount in the words ("-30%", "30% Rabatt"). Never "100%" from "100% natürlich"."""
    if override and override.strip():
        return override.strip()[:14]
    b = (plan.get("badge") or "").strip()
    if b and (_DISCOUNT_RE.search(b) or _PRICE_RE.search(b)):
        return b[:14]
    m = _DISCOUNT_RE.search(words or "")
    return m.group(0).replace(" ", "")[:14] if m else ""


def animate_template(cutout_png, plan, idx, words, duration, out_path, colors=None, logo_path=None, badge=None):
    """VIDEO_PROVIDER=template: the finished motion-design video, text and logo already drawn."""
    from . import templates
    return templates.render(template_for(idx, plan), cutout_png, out_path, plan.get("headline"),
                            plan.get("subline"), badge_for(plan, words, badge), colors, logo_path, duration)


def finish_clip(clip_path, plan, words, duration, out_path, colors=None, logo_path=None, badge=None, idx=0):
    """Task 4b: the customer's own clip (e.g. made in Kling/Wan) -> 720x1280, looped/trimmed to duration,
    with our headline, subline, badge and logo faded in. Audio (music + voice) is added later by compose()."""
    from . import templates
    out_dir = os.path.dirname(out_path)
    text_png, badge_png, (bx, by) = templates.clip_overlays(
        out_dir, idx, plan.get("headline"), plan.get("subline"), badge_for(plan, words, badge), colors, logo_path)
    dur = float(duration)
    inputs = ["-threads", "2", "-stream_loop", "-1", "-i", clip_path, "-loop", "1", "-i", text_png]
    f = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps=25,format=yuv420p[v0];"
         f"[1:v]format=rgba,fade=t=in:st=0.4:d=0.6:alpha=1[t];[v0][t]overlay=0:0:shortest=0[v1]")
    last = "[v1]"
    if badge_png:
        inputs += ["-loop", "1", "-i", badge_png]
        f += (f";[2:v]format=rgba,fade=t=in:st=1.2:d=0.35:alpha=1[b];"
              f"[v1][b]overlay={bx}:{by}[v2]")
        last = "[v2]"
    cmd = (["ffmpeg", "-y", "-loglevel", "error"] + inputs +
           ["-filter_complex", f, "-map", last, "-t", f"{dur:.2f}", "-an", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "19", "-pix_fmt", "yuv420p", "-threads", "2", out_path])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise RuntimeError("clip processing took too long (is the clip broken?)")
    if res.returncode != 0:
        raise RuntimeError(f"clip processing failed: {res.stderr[-300:]}")
    return out_path


def clip_frame(clip_path, out_jpg):
    """A still from the clip (for the planner when no product photo was given)."""
    for pre in (["-ss", "1"], []):
        try:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-threads", "2"] + pre +
                           ["-i", clip_path, "-frames:v", "1", "-q:v", "3", out_jpg],
                           capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return False
        if os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
            return True
    return False


def animate(image_bytes, motion_prompt, duration, out_path):
    if VIDEO_PROVIDER == "luma":
        return _luma(image_bytes, motion_prompt, duration, out_path)
    if VIDEO_PROVIDER == "fal":
        return _fal(image_bytes, motion_prompt, duration, out_path)
    return _zoom(image_bytes, duration, out_path)


# ================================================================ Step 4: compose

def voiceover(text, lang, out_path):
    """Amazon Polly (paid from AWS credits). Returns None if Polly is not configured."""
    if not text or os.environ.get("VOICEOVER", "on") == "off":
        return None
    try:
        r = _boto("polly", AWS_REGION).synthesize_speech(
            Text=text, OutputFormat="mp3", Engine="neural", VoiceId=POLLY_VOICES.get(lang, "Vicki"))
        with open(out_path, "wb") as f:
            f.write(r["AudioStream"].read())
        return out_path
    except Exception as e:  # no AWS credentials, region without neural voice, ...
        print(f"[voiceover skipped] {e}")
        return None


def pick_music():
    if not os.path.isdir(MUSIC_DIR):
        return None
    tracks = [f for f in os.listdir(MUSIC_DIR) if f.lower().endswith((".mp3", ".wav", ".m4a"))]
    return os.path.join(MUSIC_DIR, random.choice(tracks)) if tracks else None


def _probe_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 5.0


def compose(video_in, out_path, headline, subline, logo_path=None, voice_path=None, music_path=None,
            draw_text=True):
    """Text is drawn by ffmpeg, never by the AI, so it is always spelled correctly.

    draw_text=False is for template videos, which already contain their text (and logo, if given).
    """
    dur = _probe_duration(video_in)
    tmp = tempfile.mkdtemp()
    head_file = os.path.join(tmp, "head.txt")
    sub_file = os.path.join(tmp, "sub.txt")
    with open(head_file, "w") as f:
        f.write("\n".join(textwrap.wrap((headline or "").upper(), 14)))
    with open(sub_file, "w") as f:
        f.write("\n".join(textwrap.wrap(subline or "", 26)))

    fade = "if(lt(t,0.4),0,if(lt(t,0.9),(t-0.4)/0.5,1))"
    v = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,"
         f"drawbox=x=0:y=90:w=iw:h=330:color=black@0.35:t=fill,"
         f"drawtext=fontfile={FONT}:expansion=none:textfile={head_file}:fontcolor=white:fontsize=72:"
         f"line_spacing=10:x=(w-text_w)/2:y=130:alpha='{fade}':shadowcolor=black@0.6:shadowx=3:shadowy=3,"
         f"drawtext=fontfile={FONT}:expansion=none:textfile={sub_file}:fontcolor=white:fontsize=38:"
         f"x=(w-text_w)/2:y=330:alpha='{fade}'[v0]")
    if not draw_text:
        v = f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[v0]"

    inputs = ["-i", video_in]
    filters = [v]
    vlabel = "[v0]"
    idx = 1
    if logo_path:
        inputs += ["-i", logo_path]
        filters.append(f"[{idx}:v]scale=160:-1[logo];{vlabel}[logo]overlay=W-w-30:H-h-40[v1]")
        vlabel = "[v1]"
        idx += 1

    audio_parts = []
    if music_path:
        inputs += ["-stream_loop", "-1", "-i", music_path]
        filters.append(f"[{idx}:a]volume=0.25,atrim=0:{dur},afade=t=out:st={max(dur - 1, 0)}:d=1[mus]")
        audio_parts.append("[mus]")
        idx += 1
    if voice_path:
        inputs += ["-i", voice_path]
        filters.append(f"[{idx}:a]adelay=600|600,volume=1.6[vo]")
        audio_parts.append("[vo]")
        idx += 1

    maps = ["-map", vlabel]
    if len(audio_parts) == 2:
        filters.append(f"{''.join(audio_parts)}amix=inputs=2:duration=first:dropout_transition=0[aout]")
        maps += ["-map", "[aout]"]
    elif len(audio_parts) == 1:
        maps += ["-map", audio_parts[0]]

    cmd = (["ffmpeg", "-y", "-loglevel", "error"] + inputs +
           ["-filter_complex", ";".join(filters)] + maps +
           ["-t", f"{dur:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_path])
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr[-500:]}")
    return out_path
