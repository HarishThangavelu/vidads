"""Product page link -> product name, price, description, product images, logo and brand colours.

Polite by design: honest User-Agent, robots.txt is checked and respected for every URL we fetch, and we only
fetch the page the client gave us plus its images and logo. No bypassing of bot protection: if the shop
blocks us, we say so and the user uploads photos instead.
"""
import html
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import time
import uuid
from urllib import robotparser
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image

USER_AGENT = "AdGenBot/0.1 (+https://ads.nexorg.in)"
ROBOTS_TOKEN = "AdGenBot"
TIMEOUT = 15
MAX_PAGE = 5 * 1024 * 1024
MAX_IMAGE = 12 * 1024 * 1024
MIN_SIDE = 300
MAX_IMAGES = 12                                   # whole gallery (story ads use several images)
MAX_CANDIDATES = 16
Image.MAX_IMAGE_PIXELS = 40_000_000               # decompression-bomb guard (2 GB server)


class BrandKitError(Exception):
    """Something the user should see (blocked by robots.txt, page unreachable, ...)."""


# ------------------------------------------------------------------ safe fetching

def _check_host(url):
    """Only public http(s) hosts. Stops links to localhost, the LAN or the cloud metadata service."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BrandKitError("Please give a normal http(s) link to a product page.")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror:
        raise BrandKitError(f"Could not find the website {parts.hostname}.")
    ips = [ipaddress.ip_address(info[4][0]) for info in infos]
    if not ips or any(not ip.is_global for ip in ips):
        raise BrandKitError("That address is not a public website.")
    return ips[0]


def _pinned(url, ip):
    """Same URL, but connecting to the IP we already checked (no second DNS lookup = no DNS rebinding).
    Host header and TLS SNI/certificate check still use the real hostname."""
    parts = urlsplit(url)
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    netloc = host + (f":{parts.port}" if parts.port else "")
    return parts._replace(netloc=netloc).geturl(), parts.netloc, parts.hostname


class _Fetcher:
    def __init__(self):
        self.client = httpx.Client(timeout=TIMEOUT, trust_env=False,    # no proxies from the environment
                                   headers={"User-Agent": USER_AGENT, "Accept-Language": "de,en;q=0.8"})
        self.robots = {}

    def close(self):
        self.client.close()

    def allowed(self, url):
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self._get(origin + "/robots.txt", MAX_PAGE, check_robots=False)
                if r.status_code in (401, 403):
                    rp.disallow_all = True
                elif r.status_code >= 500 or r.status_code == 429:
                    rp.disallow_all = True          # server trouble / rate limited: be conservative
                elif r.status_code >= 400:
                    rp.allow_all = True             # no robots.txt = everything allowed
                else:
                    rp.parse(r.text.splitlines())
            except BrandKitError:
                raise
            except Exception:
                rp.disallow_all = True              # unreachable robots.txt: don't guess
            self.robots[origin] = rp
        return self.robots[origin].can_fetch(ROBOTS_TOKEN, url)

    def _get(self, url, limit, check_robots=True):
        """GET with manual redirects (each hop is host-checked and robots-checked) and a size cap."""
        for _ in range(6):
            ip = _check_host(url)
            if check_robots and not self.allowed(url):
                raise BrandKitError("robots")
            pinned, host_header, hostname = _pinned(url, ip)
            with self.client.stream("GET", pinned, headers={"Host": host_header},
                                    extensions={"sni_hostname": hostname}) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers.get("location", ""))
                    continue
                body = bytearray()
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > limit:
                        raise BrandKitError("File too large.")
                # body is already decompressed: drop encoding/length headers or httpx decodes twice
                headers = [(k, v) for k, v in r.headers.items()
                           if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
                resp = httpx.Response(r.status_code, headers=headers, content=bytes(body), request=r.request)
                resp.final_url = url
                return resp
        raise BrandKitError("Too many redirects.")

    def get(self, url, limit):
        return self._get(url, limit)


# ------------------------------------------------------------------ parsing

def _ld_objects(soup):
    """Every JSON object found in the page's JSON-LD blocks (flattening lists and @graph)."""
    out = []

    def walk(o):
        if isinstance(o, list):
            for x in o:
                walk(x)
        elif isinstance(o, dict):
            out.append(o)
            if "@graph" in o:
                walk(o["@graph"])
    for s in soup.find_all("script", type=lambda t: t and "ld+json" in t.lower()):
        raw = s.string or s.get_text() or ""
        try:
            walk(json.loads(raw, strict=False))
        except ValueError:
            continue
    return out


def _types(o):
    t = o.get("@type", [])
    return {x.lower() for x in (t if isinstance(t, list) else [t]) if isinstance(x, str)}


def _images_of(v):
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [x for x in (v.get("contentUrl") or v.get("url"),) if isinstance(x, str)]
    if isinstance(v, list):
        return [u for x in v for u in _images_of(x)]
    return []


def _ld_image_alts(v):
    """{url: caption/name} for JSON-LD ImageObjects (plain URL strings have no alt)."""
    out = {}
    for x in (v if isinstance(v, list) else [v]):
        if isinstance(x, dict):
            u = x.get("contentUrl") or x.get("url")
            alt = _s(x.get("caption")) or _s(x.get("name")) or _s(x.get("description"))
            if isinstance(u, str) and alt:
                out[u] = alt
    return out


# product-gallery containers of common shop systems. Only these, never every <img> on the page:
# product pages also show related products, which must not end up in this product's ad.
_GALLERY_SELECTORS = (
    ".woocommerce-product-gallery__image",                     # WooCommerce
    ".product__media-item", ".product__media", ".product-single__media",   # Shopify themes
    ".product-gallery__image", ".product-gallery img", ".product-images img",
    "[data-zoom-image]", "[data-large_image]",
    ".product-image-gallery img", ".gallery-placeholder img",  # Magento
    ".product-detail-media img", ".gallery-slider-image",      # Shopware
)


def _largest_src(img):
    """Biggest URL an <img>/<a> offers: data-large_image / zoom attributes, srcset, then src."""
    for k in ("data-large_image", "data-zoom-image", "data-full", "data-src-large", "data-zoom"):
        if img.get(k) and not img[k].startswith("data:"):
            return img[k]
    best, best_w = None, -1
    for k in ("srcset", "data-srcset"):
        for part in (img.get(k) or "").split(","):
            bits = part.strip().split()
            if not bits or bits[0].startswith("data:"):
                continue
            w = int(bits[1][:-1]) if len(bits) > 1 and bits[1].endswith("w") and bits[1][:-1].isdigit() else 0
            if w > best_w:
                best, best_w = bits[0], w
    if best:
        return best
    for k in ("data-src", "src", "href"):
        v = img.get(k)
        if v and not v.startswith("data:") and (k != "href" or re.search(r"\.(jpe?g|png|webp)(\?|$)", v, re.I)):
            return v
    return None


def _gallery_images(soup):
    """[(url, alt)] from the product gallery markup, in page order."""
    out = []
    for sel in _GALLERY_SELECTORS:
        for el in soup.select(sel):
            img = el if el.name in ("img", "a") else (el.find("img") or el.find("a"))
            a = el if el.name == "a" else el.find("a")
            src = None
            if img is not None:
                src = _largest_src(img)
            if a is not None and a.get("href") and re.search(r"\.(jpe?g|png|webp)(\?|$)", a["href"], re.I):
                src = a["href"] if not (img is not None and img.get("data-large_image")) else src
            if src:
                alt = (img.get("alt") or img.get("title") or "").strip() if img is not None else ""
                out.append((src, alt))
        if len(out) >= 2:                  # first selector that finds a real gallery wins
            break
    return out


_SIZE_SUFFIX = re.compile(r"(-\d{2,4}x\d{2,4}|_\d{2,4}x\d{0,4}|@\dx)(?=\.\w{3,4}$)", re.I)


def _image_key(u):
    """Same image in different sizes -> same key (WordPress '-1024x1024', Shopify '_600x', ?width=)."""
    p = urlsplit(u)
    return (p.netloc.lower(), _SIZE_SUFFIX.sub("", p.path).lower())


def _sized(u):
    return bool(_SIZE_SUFFIX.search(urlsplit(u).path)) or "width=" in urlsplit(u).query


def _offer(product):
    offers = product.get("offers")
    if isinstance(product.get("hasVariant"), list) and not offers:
        for v in product["hasVariant"]:
            if isinstance(v, dict) and v.get("offers"):
                offers = v["offers"]
                break
    for o in (offers if isinstance(offers, list) else [offers]):
        if not isinstance(o, dict):
            continue
        price = o.get("price") or o.get("lowPrice")
        cur = o.get("priceCurrency")
        spec = o.get("priceSpecification")
        if price is None and isinstance(spec, (dict, list)):
            spec = spec[0] if isinstance(spec, list) and spec else spec
            if isinstance(spec, dict):
                price, cur = spec.get("price"), cur or spec.get("priceCurrency")
        price = _s(price)
        if price:
            return price, _s(cur)
    return None, None


def _meta(soup, *keys):
    for k in keys:
        tag = soup.find("meta", attrs={"property": k}) or soup.find("meta", attrs={"name": k})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return None


def _fmt_price(price, currency):
    if not price:
        return None
    try:
        p = float(str(price).replace(",", "."))
        txt = f"{p:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")   # German style 1.234,50
    except ValueError:
        txt = str(price)
    sym = {"EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF", "INR": "₹"}.get((currency or "").upper(), currency or "")
    return f"{txt} {sym}".strip()


def _logo_candidates(soup, base, ld):
    cands = []
    for o in ld:                                            # Organization / Brand logo in JSON-LD
        if _types(o) & {"organization", "brand", "store", "onlinestore"}:
            cands += _images_of(o.get("logo"))
    header = soup.find(["header"]) or soup
    for img in header.find_all("img", limit=60):            # an <img> that says it is the logo
        hay = " ".join([img.get("src", ""), img.get("alt", ""), " ".join(img.get("class", [])),
                        img.get("id", "")]).lower()
        if "logo" in hay:
            src = img.get("src") or img.get("data-src")
            if src and not src.startswith("data:"):
                cands.append(src)
    links = [(" ".join(l.get("rel") or []).lower(), l["href"]) for l in soup.find_all("link", href=True)]
    for want in ("apple-touch-icon", "icon"):            # big touch icon first, then any favicon
        cands += [h for rel, h in links if want in rel.split() or (want == "apple-touch-icon" and want in rel)]
    seen, out = set(), []
    for c in cands:
        u = urljoin(base, c)
        if u not in seen and not u.startswith("data:"):
            seen.add(u)
            out.append(u)
    return out


# ------------------------------------------------------------------ colours

def _hex_ok(c):
    import colorsys
    r, g, b = (int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    chroma = max(r, g, b) - min(r, g, b)
    return s >= 0.18 and chroma >= 0.12 and 0.08 <= l <= 0.88   # no near-white, near-black or grey


def _norm_hex(v):
    v = (v or "").strip().lower()
    if v.startswith("#") and len(v) == 4:
        v = "#" + "".join(ch * 2 for ch in v[1:])
    return v if v.startswith("#") and len(v) == 7 and all(ch in "0123456789abcdef" for ch in v[1:]) else None


def brand_colors(theme_color, logo_img):
    from . import templates
    out = []
    t = _norm_hex(theme_color)
    if t and _hex_ok(t):
        out.append(t)
    if logo_img is not None:
        buf = io.BytesIO()
        logo_img.convert("RGBA").save(buf, "PNG")
        for c in templates.colors_from_image(buf.getvalue(), n=3):
            if all(_far(c, o) for o in out):
                out.append(c)
    return out[:3]


def _far(a, b):
    return sum(abs(int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) for i in (1, 3, 5)) > 60


# ------------------------------------------------------------------ main entry

def _is_svg(data):
    head = data[:600].lstrip().lower()
    return head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head) or b"<svg" in head[:300]


def _svg_ratio(data):
    """height/width of an SVG from its viewBox or width/height attributes, or None."""
    head = data[:4000].decode("utf-8", "replace")
    m = re.search(r"<svg[^>]*?viewBox\s*=\s*[\"']\s*[-\d.]+[\s,]+[-\d.]+[\s,]+([\d.]+)[\s,]+([\d.]+)", head, re.S | re.I)
    if m and float(m.group(1)) > 0:
        return float(m.group(2)) / float(m.group(1))
    w = re.search(r"<svg[^>]*?\swidth\s*=\s*[\"']([\d.]+)", head, re.S | re.I)
    h = re.search(r"<svg[^>]*?\sheight\s*=\s*[\"']([\d.]+)", head, re.S | re.I)
    if w and h and float(w.group(1)) > 0:
        return float(h.group(1)) / float(w.group(1))
    return None


def _open_image(data, max_side=2000):
    """Decode safely: bounded pixels, big images downscaled right away so we never hold huge bitmaps."""
    if _is_svg(data):                             # most shop logos are SVG: rasterise (no external files)
        ratio = _svg_ratio(data)
        if ratio is None or ratio > 4 or ratio < 0.02:
            raise ValueError("SVG without a sane size")
        import cairosvg
        data = cairosvg.svg2png(bytestring=data, output_width=800, output_height=max(1, int(800 * ratio)),
                                unsafe=False)
    img = Image.open(io.BytesIO(data))
    if getattr(img, "n_frames", 1) > 1:
        img.seek(0)
    if img.format == "ICO":                       # pick the biggest icon size
        img.size = max(img.ico.sizes())
    if img.width * img.height > Image.MAX_IMAGE_PIXELS:
        raise ValueError("image too large")
    if img.format == "JPEG":
        img.draft("RGB", (max_side, max_side))    # cheap DCT downscale while decoding
    img.load()
    if img.mode not in ("RGB", "RGBA", "L", "LA", "P"):
        img = img.convert("RGB")
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side), Image.LANCZOS)
    return img


def _s(v):
    """JSON-LD text value -> str or None ('x', {"@value": 'x'}, {"name": 'x'}, ['x', ...])."""
    if isinstance(v, list):
        v = v[0] if v else None
    if isinstance(v, dict):
        v = v.get("@value") or v.get("name")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return html.unescape(v).strip() if isinstance(v, str) else None   # JSON-LD often has "&amp;"


def _save(img, path_no_ext):
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        path = path_no_ext + ".png"
        img.convert("RGBA").save(path, "PNG")
    else:
        path = path_no_ext + ".jpg"
        img.convert("RGB").save(path, "JPEG", quality=92)
    return path


def from_product_url(url, out_dir):
    """Read a product page. Saves images + logo into out_dir. Raises BrandKitError with a user message."""
    from bs4 import BeautifulSoup
    url = (url or "").strip()
    if not urlsplit(url).scheme:
        url = "https://" + url
    f = _Fetcher()
    try:
        try:
            r = f.get(url, MAX_PAGE)
        except BrandKitError as e:
            if str(e) == "robots":
                raise BrandKitError("This shop's robots.txt does not allow automatic access to that page. "
                                    "Please upload the product photos instead.")
            raise
        except httpx.HTTPError:
            raise BrandKitError("Could not load the page (timeout or connection error). "
                                "Please upload the product photos instead.")
        body_start = r.text[:4000].lower() if r.content else ""
        if r.status_code in (401, 403, 429, 503) or "cf-chl" in body_start or "just a moment" in body_start:
            raise BrandKitError(f"The shop blocked automatic access (HTTP {r.status_code}). "
                                "Please upload the product photos instead.")
        if r.status_code >= 400:
            raise BrandKitError(f"The page returned HTTP {r.status_code}. Is the link correct?")
        base = r.final_url
        soup = BeautifulSoup(r.text, "lxml")

        ld = _ld_objects(soup)
        product = next((o for o in ld if _types(o) & {"product", "productgroup"} and o.get("name")), {})
        name = _s(product.get("name")) or _meta(soup, "og:title", "twitter:title") or \
            (soup.title.string.strip() if soup.title and soup.title.string else "")
        desc = _s(product.get("description")) or _meta(soup, "og:description", "description", "twitter:description")
        price, currency = _offer(product)
        if not price:
            price = _meta(soup, "product:price:amount", "og:price:amount")
            currency = _meta(soup, "product:price:currency", "og:price:currency")
        brand = _s(product.get("brand"))
        crumbs = []                                   # breadcrumbs help the planner pick the category
        for o in ld:
            if "breadcrumblist" in _types(o) and isinstance(o.get("itemListElement"), list):
                for it in o["itemListElement"]:
                    if isinstance(it, dict):
                        nm = _s(it.get("name")) or (_s(it["item"].get("name")) if isinstance(it.get("item"), dict) else None)
                        if nm:
                            crumbs.append(nm)
                break
        category = " > ".join(x for x in [_s(product.get("category"))] + crumbs[:-1] if x)[:200] or None

        # ---- product images: JSON-LD + the product gallery markup, then og:image / twitter:image / image_src
        alts = _ld_image_alts(product.get("image"))
        cands = [(u, alts.get(u, "")) for u in _images_of(product.get("image"))]
        cands += _gallery_images(soup)
        cands += [(x, "") for x in (_meta(soup, "og:image", "og:image:secure_url"), _meta(soup, "twitter:image")) if x]
        link = soup.find("link", rel=lambda r_: r_ and "image_src" in r_)
        if link and link.get("href"):
            cands.append((link["href"], ""))
        by_key, order = {}, []                    # one entry per image; the unsized (biggest) URL wins
        for c, alt in cands:
            u = urljoin(base, c.strip())
            if not u.startswith("http"):
                continue
            k = _image_key(u)
            if k not in by_key:
                by_key[k] = [u, alt]
                order.append(k)
            else:
                if _sized(by_key[k][0]) and not _sized(u):
                    by_key[k][0] = u
                by_key[k][1] = by_key[k][1] or alt
        urls = [by_key[k] for k in order]

        # each image is saved to disk right away: never more than one decoded bitmap in RAM (2 GB server)
        os.makedirs(out_dir, exist_ok=True)
        images = []
        for u, alt in urls[:MAX_CANDIDATES]:
            if len(images) >= MAX_IMAGES:
                break
            try:
                ir = f.get(u, MAX_IMAGE)
                if ir.status_code != 200:
                    continue
                img = _open_image(ir.content)
                del ir
            except Exception as e:                 # robots-disallowed, not an image, too big, ...
                print(f"[brandkit] skip image {u[:120]}: {e}", flush=True)
                continue
            if min(img.size) < MIN_SIDE:
                continue
            try:
                path = _save(img, os.path.join(out_dir, f"img_{len(images)}"))
            except Exception as e:
                print(f"[brandkit] could not save image {u[:120]}: {e}", flush=True)
                continue
            images.append({"source_url": u, "file": os.path.basename(path), "width": img.width,
                           "height": img.height, "alt": (alt or "")[:200]})
            del img

        # ---- logo + colours
        logo_img, logo_url, logo_file = None, None, None
        for u in _logo_candidates(soup, base, ld)[:6]:
            try:
                lr = f.get(u, MAX_IMAGE)
                if lr.status_code != 200:
                    continue
                cand = _open_image(lr.content, max_side=800)
            except Exception:
                continue
            if max(cand.size) < 48:               # tiny favicon: useless for colours and as a logo
                continue
            logo_img, logo_url = cand, u
            break
        if logo_img is not None:
            try:
                logo_img = logo_img.convert("RGBA")
                logo_img.save(os.path.join(out_dir, "logo.png"), "PNG")
                logo_file = "logo.png"
            except Exception as e:
                print(f"[brandkit] could not save logo: {e}", flush=True)
                logo_img = logo_url = None
        colors = brand_colors(_meta(soup, "theme-color"), logo_img)

        return {
            "url": base,
            "name": (name or "").strip()[:200],
            "brand": (brand or "").strip()[:100] or None,
            "description": (desc or "").strip()[:1000],
            "category": category,
            "price": price,
            "currency": currency,
            "price_text": _fmt_price(price, currency),
            "images": images,
            "logo_url": logo_url,
            "logo_file": logo_file,
            "colors": colors,
        }
    finally:
        f.close()


def new_kit_dir(data_dir, keep_days=3):
    """New folder for one /api/brandkit call; folders older than keep_days are removed."""
    root = os.path.join(data_dir, "brandkit")
    if os.path.isdir(root):
        cutoff = time.time() - keep_days * 86400
        for name in os.listdir(root):
            p = os.path.join(root, name)
            try:
                if os.path.getmtime(p) < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass
    kit_id = uuid.uuid4().hex[:16]
    return kit_id, os.path.join(data_dir, "brandkit", kit_id)
