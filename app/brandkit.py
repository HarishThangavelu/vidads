"""Website link -> products (name, price, sale price, images), company name, slogan, current offer, logo, colours.

Polite by design: honest User-Agent, robots.txt is checked and respected for every URL we fetch, and we only
fetch the page the client gave us, the shop's public product list, images and logo. No bypassing of bot protection: if the shop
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
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image

from .robots import Robots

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
            try:
                r = self._get(origin + "/robots.txt", MAX_PAGE, check_robots=False)
                if r.status_code in (401, 403):
                    rp = Robots(disallow_all=True)
                elif r.status_code >= 500 or r.status_code == 429:
                    rp = Robots(disallow_all=True)  # server trouble / rate limited: be conservative
                elif r.status_code >= 400:
                    rp = Robots(allow_all=True)     # no robots.txt = everything allowed
                else:
                    rp = Robots(r.text)             # most specific rule wins (RFC 9309)
            except BrandKitError:
                raise
            except Exception:
                rp = Robots(disallow_all=True)      # unreachable robots.txt: don't guess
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


def _group_indian(int_part):
    """1234567 -> '12,34,567' (lakh/crore grouping, as Indian shops show prices)."""
    s = str(int_part)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(([head] if head else []) + groups) + "," + tail


def _fmt_price(price, currency):
    """The amount in the shop's own currency, written the way that currency is usually written.
    Never converted: only the formatting changes, the number stays exactly what the shop says."""
    if not price:
        return None
    try:
        p = float(str(price).replace(",", ".")) if not isinstance(price, (int, float)) else float(price)
    except ValueError:
        return str(price)
    cur = (currency or "").upper()
    whole, cents = f"{p:.2f}".split(".")
    en = f"{int(whole):,}.{cents}"                                   # 1,234.50
    de = en.replace(",", "X").replace(".", ",").replace("X", ".")    # 1.234,50
    if cur == "EUR":
        return f"{de} €"
    if cur == "INR":
        return f"₹{_group_indian(int(whole))}.{cents}"
    if cur in ("USD", "AUD", "CAD", "NZD", "SGD"):
        return ("$" if cur == "USD" else cur + " ") + en
    if cur == "GBP":
        return f"£{en}"
    if cur == "CHF":
        return f"CHF {en.replace(',', chr(8217))}"                   # CHF 1’234.50
    if cur:
        return f"{en} {cur}"
    return de                                                        # currency unknown: just the number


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


# ================================================================== reading a site
#
# Order (cheapest and most exact first):
#   (a) shop APIs: Shopify /products.json (or /collections/<x>/products.json, /products/<handle>.json),
#       WooCommerce Store API /wp-json/wc/store/v1/products
#   (b) the page HTML: product page (JSON-LD, gallery) or, for a homepage, site info + links to product pages
#   (c) only if (a) and (b) found nothing: the page rendered by a headless browser (separate container,
#       hard memory cap), reading its text and the shop data its JavaScript downloads
# robots.txt and the SSRF checks apply to every request on every path.

RENDERER_URL = os.environ.get("RENDERER_URL", "http://renderer:9000")
MAX_PRODUCTS = 1000                               # products in the picker (paged + search in the page)
THUMB_SIDE = 400
MAX_SITE_IMAGES = 4                               # hero / banner images from a homepage
_IMG_EXT = re.compile(r"\.(jpe?g|png|webp|avif)(\?|$)", re.I)
_CURRENCY_SIGNS = (("€", "EUR"), ("₹", "INR"), ("£", "GBP"), ("CHF", "CHF"), ("$", "USD"))


def _num(v):
    """'3.99', '1.234,50', '₹ 250', 2500 -> float, or None (0 counts as no price)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    s = re.sub(r"[^\d.,]", "", str(v))
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".") if len(s.rsplit(",", 1)[1]) in (1, 2) else s.replace(",", "")
    try:
        n = float(s)
    except ValueError:
        return None
    return n if n > 0 else None


def _product(name, price=None, regular=None, currency=None, images=(), url=None, description=None,
             brand=None, category=None, thumb=None):
    """One product record. images: [(url, alt)]. price = what you pay now, regular = before a discount."""
    price, regular = _num(price), _num(regular)
    if price is None and regular is not None:
        price, regular = regular, None
    if regular is not None and price is not None and regular <= price:
        regular = None
    discount = round((1 - price / regular) * 100) if price and regular else None
    desc = re.sub(r"<[^>]+>", " ", html.unescape(description or ""))
    return {"name": " ".join(html.unescape(str(name)).split())[:200],
            "price": price, "regular_price": regular, "currency": currency,
            "price_text": _fmt_price(price, currency) if price else None,
            "regular_price_text": _fmt_price(regular, currency) if regular else None,
            "discount": discount if discount and 0 < discount < 95 else None,
            "images": [(u, (a or "")[:200]) for u, a in images if u][:MAX_IMAGES],
            "thumb": thumb or (images[0][0] if images else None),
            "url": url, "description": " ".join(desc.split())[:1000] or None,
            "brand": brand, "category": category}


def _get_json(f, url):
    try:
        r = f.get(url, MAX_PAGE * 2)
    except (BrandKitError, httpx.HTTPError) as e:       # robots-disallowed or unreachable: just skip
        print(f"[brandkit] skip {url[:120]}: {e}", flush=True)
        return None
    if r.status_code != 200:
        return None
    try:
        return json.loads(r.text)
    except ValueError:
        return None


# ------------------------------------------------------------------ (a) shop APIs

def _origin(url):
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def _is_shopify(text, headers):
    return ("cdn.shopify.com" in text or "Shopify.shop" in text
            or "shopify" in (headers.get("powered-by", "") + headers.get("x-shopid", "")).lower())


def _shopify_currency(f, base, text):
    """The shop's OWN currency (the one /products.json prices are in), never a currency the storefront converted
    to for our location: /meta.json first, then the storefront's currency only if its exchange rate is 1."""
    meta = _get_json(f, f"{_origin(base)}/meta.json")
    if isinstance(meta, dict) and re.fullmatch(r"[A-Z]{3}", str(meta.get("currency") or "")):
        return meta["currency"]
    m = re.search(r'Shopify\.currency\s*=\s*\{\s*"active"\s*:\s*"([A-Z]{3})"\s*,\s*"rate"\s*:\s*"([\d.]+)"', text)
    if m and float(m.group(2)) == 1.0:
        return m.group(1)
    return None


def _shopify(f, url, currency):
    """Products from Shopify's public JSON. Returns (products, single) where single=True for a product link."""
    o, path = _origin(url), urlsplit(url).path
    m = re.search(r"/products/([^/?#]+)", path)
    if m:
        data = _get_json(f, f"{o}/products/{m.group(1)}.json")
        items, single = ([data["product"]] if isinstance(data, dict) and data.get("product") else []), True
    else:
        c = re.search(r"/collections/([^/?#]+)", path)
        list_url = f"{o}/collections/{c.group(1)}/products.json" if c else f"{o}/products.json"
        items, single = [], False
        for page in range(1, MAX_PRODUCTS // 250 + 1):            # 250 per page is Shopify's maximum
            data = _get_json(f, f"{list_url}?limit=250&page={page}")
            batch = data.get("products") or [] if isinstance(data, dict) else []
            items += batch
            if len(batch) < 250:
                break
    out = []
    for p in items:
        if not isinstance(p, dict) or not p.get("title"):
            continue
        variants = [v for v in p.get("variants") or [] if isinstance(v, dict)]
        v = next((x for x in variants if x.get("available")), variants[0] if variants else {})
        imgs = [(im.get("src"), im.get("alt") or "") for im in p.get("images") or [] if isinstance(im, dict)]
        thumb = imgs[0][0] + ("&" if "?" in imgs[0][0] else "?") + f"width={THUMB_SIDE}" if imgs else None
        out.append(_product(p["title"], v.get("price"), v.get("compare_at_price"), currency, imgs,
                            f"{o}/products/{p.get('handle')}", p.get("body_html"),
                            p.get("vendor"), p.get("product_type") or None, thumb))
    return out, single


def _is_woo(text):
    t = text.lower()
    return "woocommerce" in t or "wc-block" in t or "/wp-content/plugins/woocommerce" in t


def _woo(f, url, slug=None):
    o = _origin(url)
    data = None
    for path in ("/wp-json/wc/store/v1/products", "/wp-json/wc/store/products"):
        data = _get_json(f, f"{o}{path}?" + (f"slug={slug}" if slug else "per_page=100&page=1"))
        if isinstance(data, list):
            break
    if not isinstance(data, list):
        return []
    if not slug and len(data) == 100:                        # more pages (100 is the Store API maximum)
        for page in range(2, MAX_PRODUCTS // 100 + 1):
            more = _get_json(f, f"{o}{path}?per_page=100&page={page}")
            if not isinstance(more, list) or not more:
                break
            data += more
            if len(more) < 100:
                break
    out = []
    for p in data:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        pr = p.get("prices") or {}
        div = 10 ** int(pr.get("currency_minor_unit") or 0)
        val = lambda k: (int(pr[k]) / div) if str(pr.get(k) or "").isdigit() else None
        imgs = [(im.get("src"), im.get("alt") or "") for im in p.get("images") or [] if isinstance(im, dict)]
        thumb = next((im.get("thumbnail") for im in p.get("images") or [] if isinstance(im, dict)), None)
        price, regular = val("price"), val("regular_price")
        out.append(_product(p["name"], price, regular if regular and price and regular > price else None,
                            pr.get("currency_code"), imgs, p.get("permalink"),
                            p.get("short_description") or p.get("description"), None,
                            ", ".join(c.get("name", "") for c in p.get("categories") or [] if isinstance(c, dict))
                            or None, thumb))
    return out


# ------------------------------------------------------------------ (b) HTML

def _html_product(soup, base, ld):
    """The product of a product page (JSON-LD / og / gallery), or None if this is not a product page."""
    product = next((o for o in ld if _types(o) & {"product", "productgroup"} and o.get("name")), {})
    is_product = bool(product) or (_meta(soup, "og:type") or "").lower().startswith("product") \
        or bool(_meta(soup, "product:price:amount"))
    if not is_product:
        return None
    name = _s(product.get("name")) or _meta(soup, "og:title", "twitter:title") or \
        (soup.title.string.strip() if soup.title and soup.title.string else "")
    desc = _s(product.get("description")) or _meta(soup, "og:description", "description", "twitter:description")
    price, currency = _offer(product)
    if not price:
        price = _meta(soup, "product:price:amount", "og:price:amount")
        currency = _meta(soup, "product:price:currency", "og:price:currency")
    regular = _meta(soup, "product:original_price:amount")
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

    # images: JSON-LD + the product gallery markup, then og:image / twitter:image / image_src
    alts = _ld_image_alts(product.get("image"))
    cands = [(u, alts.get(u, "")) for u in _images_of(product.get("image"))]
    cands += _gallery_images(soup)
    cands += [(x, "") for x in (_meta(soup, "og:image", "og:image:secure_url"), _meta(soup, "twitter:image")) if x]
    link = soup.find("link", rel=lambda r_: r_ and "image_src" in r_)
    if link and link.get("href"):
        cands.append((link["href"], ""))
    return _product(name or "", price, regular, currency, _dedupe_images(cands, base), base, desc,
                    _s(product.get("brand")), category)


def _dedupe_images(cands, base):
    by_key, order = {}, []                    # one entry per image; the unsized (biggest) URL wins
    for c, alt in cands:
        u = urljoin(base, (c or "").strip())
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
    return [tuple(by_key[k]) for k in order]


_PRODUCT_LINK = re.compile(r"/(products?|produkte?|artikel|item|shop|p|dp|services?|leistungen|angebote?)/[^/?#]+",
                           re.I)


def _product_links(soup, base, ld):
    """Homepage mode: products/services linked from the page (JSON-LD ItemList first, then links)."""
    host = urlsplit(base).netloc.lower()
    out, seen = [], set()

    def add(u, name, img):
        u = urljoin(base, u).split("#")[0]
        if u in seen or urlsplit(u).netloc.lower() != host or not name:
            return
        seen.add(u)
        out.append(_product(name, images=[(urljoin(base, img), "")] if img else (), url=u))
    for o in ld:
        if "itemlist" in _types(o):
            for it in o.get("itemListElement") or []:
                it = it.get("item", it) if isinstance(it, dict) else None
                if isinstance(it, dict) and isinstance(it.get("url"), str):
                    imgs = _images_of(it.get("image"))
                    add(it["url"], _s(it.get("name")), imgs[0] if imgs else None)
    for a in soup.find_all("a", href=True):
        if len(out) >= MAX_PRODUCTS:
            break
        href = a["href"]
        if not _PRODUCT_LINK.search(urlsplit(urljoin(base, href)).path):
            continue
        img = a.find("img")
        name = " ".join(a.get_text(" ").split()) or (img.get("alt") if img else "") or a.get("title") or ""
        if 2 <= len(name) <= 120:
            add(href, name, _largest_src(img) if img else None)
    return out


_ANNOUNCE = (".announcement-bar", "[class*=announcement]", "[id*=announcement]", "[class*=promo-bar]",
             "[class*=promobar]", "[class*=top-bar]", "[class*=topbar]", "[class*=notice-bar]", "[class*=marquee]")
_HERO = ("[class*=hero]", "[class*=banner]", "[class*=slideshow]", "[class*=slider]", "[class*=carousel]")
_OFFER_WORDS = re.compile(r"\d+\s?%|\bfree\b|gratis|kostenlos|\boff\b|rabatt|\bsale\b|\bdeal|\bsave\b|spare|"
                          r"versandkostenfrei|free (delivery|shipping)|angebot|aktion|black friday|code", re.I)


def _company_from_title(title, host):
    parts = [p.strip() for p in re.split(r"\s[|–—·:-]\s", title or "") if p.strip()]
    hostkey = re.sub(r"[^a-z0-9]", "", host.lower().removeprefix("www.").split(".")[0])
    for p in parts:
        if hostkey and re.sub(r"[^a-z0-9]", "", p.lower()) in (hostkey, hostkey.replace("the", "")):
            return p
    return parts[-1] if len(parts) > 1 else None


def _site_info(soup, base, ld, product_page):
    org = next((o for o in ld if _types(o) & {"organization", "onlinestore", "store", "localbusiness"}), {})
    site = next((o for o in ld if "website" in _types(o)), {})
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    company = _meta(soup, "og:site_name", "application-name") or _s(org.get("name")) or _s(site.get("name")) \
        or _company_from_title(title, urlsplit(base).netloc)
    slogan = _s(org.get("slogan"))
    if not slogan and not product_page:           # on a product page the h1 is the product name
        for sel in _HERO + ("main", "body"):
            box = soup.select_one(sel)
            h = box.find(["h1", "h2"]) if box else None
            txt = " ".join(h.get_text(" ").split()) if h else ""
            if 8 <= len(txt) <= 90 and (not company or txt.lower() != company.lower()):
                slogan = txt
                break
    offer = None
    for sel in _ANNOUNCE:
        for el in soup.select(sel)[:3]:
            txt = " ".join(el.get_text(" ").split())
            if 6 <= len(txt) <= 200:
                offer = txt
                break
        if offer:
            break
    hero = []
    if not product_page:
        for sel in _HERO:
            for img in soup.select(f"{sel} img")[:6]:
                src = _largest_src(img)
                if src:
                    hero.append((src, img.get("alt") or ""))
        og = _meta(soup, "og:image", "og:image:secure_url")
        if og:
            hero.append((og, ""))
    return {"company": company, "slogan": slogan, "offer": offer,
            "description": _meta(soup, "og:description", "description"),
            "site_images": _dedupe_images(hero, base)[:MAX_SITE_IMAGES]}


# ------------------------------------------------------------------ (c) headless browser

_NAME_KEYS = ("product_name", "productname", "name", "title", "product_title", "producttitle", "item_name")
_SALE_KEYS = ("selling_price", "sellingprice", "sale_price", "saleprice", "special_price", "final_price",
              "offer_price", "current_price", "selectedvarsellprice", "price", "amount")
_REG_KEYS = ("mrp", "regular_price", "regularprice", "compare_at_price", "original_price", "list_price",
             "old_price", "was_price", "selectedvarmrp")


def _jget(d, keys):
    low = {k.lower(): v for k, v in d.items() if isinstance(k, str)}
    for k in keys:
        v = low.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def _jimages(d, base):
    out = []
    for k, v in d.items():
        if not isinstance(k, str) or not re.search(r"image|img|photo|thumb|picture|media", k, re.I):
            continue
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, dict):
                x = x.get("src") or x.get("url") or x.get("image")
            if isinstance(x, str) and (_IMG_EXT.search(x) or "image" in x.lower()) and \
                    x.startswith(("http", "/")):
                out.append((urljoin(base, x), ""))
    return out


def _jproduct(d, base, currency):
    name = _jget(d, _NAME_KEYS)
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 150:
        return None
    src = [d] + [x for k in ("variants", "prices", "offers", "price") for x in
                 ((d.get(k) if isinstance(d.get(k), list) else [d.get(k)]) if k in d else []) if isinstance(x, dict)]
    price = next((p for s in src for p in [_num(_jget(s, _SALE_KEYS))] if p), None)
    regular = next((p for s in src for p in [_num(_jget(s, _REG_KEYS))] if p), None)
    desc = _jget(d, ("description", "short_description", "shortdescription"))
    return _product(name, price, regular, currency, _jimages(d, base),
                    description=desc if isinstance(desc, str) else None)


def _json_products(bodies, base, currency):
    """Lists of product-like objects in the JSON a page's JavaScript downloaded."""
    found = {}

    def walk(o, depth):
        if depth > 6 or len(found) >= MAX_PRODUCTS:
            return
        if isinstance(o, list):
            dicts = [x for x in o[:500] if isinstance(x, dict)]
            if len(dicts) >= 2:
                named = [x for x in dicts if isinstance(_jget(x, _NAME_KEYS), str)]
                with_img = [x for x in named if _jimages(x, base)]
                if len(named) >= 0.6 * len(dicts) and len(with_img) >= 0.3 * len(dicts):
                    for x in dicts:
                        p = _jproduct(x, base, currency)
                        if p and p["name"].lower() not in found:
                            found[p["name"].lower()] = p
                    return
            for x in o[:500]:
                walk(x, depth + 1)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v, depth + 1)
    for b in bodies:
        try:
            walk(json.loads(b), 0)
        except ValueError:
            continue
    items = list(found.values())
    items.sort(key=lambda p: (p["discount"] is None, not p["images"]))    # offers first, then with images
    return items


def _currency_from_json(bodies):
    """Most common currency code named in the data a page's JavaScript downloaded."""
    codes = {}
    for b in bodies:
        for m in re.finditer(r'"(?:currency|currency_?code|currencyCode|priceCurrency|currency_iso)"\s*:\s*"([A-Z]{3})"',
                             b, re.I):
            codes[m.group(1).upper()] = codes.get(m.group(1).upper(), 0) + 1
    return max(codes, key=codes.get) if codes else None


def _currency_from_text(text):
    counts = [(text.count(sign), code) for sign, code in _CURRENCY_SIGNS]
    best = max(counts)
    return best[1] if best[0] else None


def _info_from_text(text):
    """Slogan and offer from a rendered page's visible text (apps that draw everything themselves)."""
    lines = [" ".join(x.split()) for x in (text or "").splitlines()]
    lines = [x for x in lines if x]
    slogan = next((x for x in lines if 15 <= len(x) <= 80 and len(x.split()) >= 3 and not x.isupper()
                   and not _OFFER_WORDS.search(x) and not re.search(r"sign|log ?in|password|cookie", x, re.I)), None)
    offer = None
    for i, x in enumerate(lines):
        if _OFFER_WORDS.search(x) and len(x) <= 120:
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            offer = f"{x} {nxt}" if nxt and nxt[:1].islower() and len(nxt) <= 80 else x
            break
    return slogan, offer


def _render(url, allow_click=False):
    try:
        r = httpx.post(f"{RENDERER_URL}/render", json={"url": url, "allow_click": bool(allow_click)},
                       timeout=90, trust_env=False)
        data = r.json()
    except Exception as e:
        print(f"[brandkit] renderer unavailable: {type(e).__name__}: {e}", flush=True)
        return None
    if r.status_code != 200 or data.get("error"):
        print(f"[brandkit] renderer: {data.get('error')}", flush=True)
        return None
    return data


def _enough_memory(mb=400, wait_s=30):
    """The browser peaks at ~600 MB (its hard cap). Reads never overlap renders (one work queue), but right
    after a render the memory takes a few seconds to come back, so wait for it a little before giving up."""
    deadline = time.time() + wait_s
    while True:
        try:
            with open("/proc/meminfo") as fh:
                info = dict(line.split(":", 1) for line in fh)
            free_mb = int(info["MemAvailable"].split()[0]) // 1024
        except Exception:
            return True
        if free_mb >= mb:
            return True
        if time.time() >= deadline:
            print(f"[brandkit] only {free_mb} MB free: not starting the browser", flush=True)
            return False
        time.sleep(2)


# ------------------------------------------------------------------ downloads

def _download(f, url, max_side=2000):
    r = f.get(url, MAX_IMAGE)
    if r.status_code != 200:
        raise ValueError(f"HTTP {r.status_code}")
    return _open_image(r.content, max_side=max_side)


def _save_images(f, cands, out_dir, prefix, limit):
    """Download images one by one (never more than one decoded bitmap in RAM). Returns image entries."""
    out = []
    for u, alt in cands[:MAX_CANDIDATES]:
        if len(out) >= limit:
            break
        try:
            img = _download(f, u)
        except Exception as e:                 # robots-disallowed, not an image, too big, ...
            print(f"[brandkit] skip image {u[:120]}: {e}", flush=True)
            continue
        if min(img.size) < MIN_SIDE:
            continue
        try:
            path = _save(img, os.path.join(out_dir, f"{prefix}_{len(out)}"))
        except Exception as e:
            print(f"[brandkit] could not save image {u[:120]}: {e}", flush=True)
            continue
        out.append({"source_url": u, "file": os.path.basename(path), "width": img.width, "height": img.height,
                    "alt": (alt or "")[:200]})
        del img
    return out


def _save_thumbs(f, products, out_dir):
    """Small picture per product for the picker (6 at a time, each downscaled while decoding)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(i):
        u = products[i].get("thumb")
        if not u:
            return
        try:
            img = _download(f, u, max_side=THUMB_SIDE)
            products[i]["thumb_file"] = os.path.basename(_save(img, os.path.join(out_dir, f"t_{i}")))
        except Exception as e:
            print(f"[brandkit] no thumb {u[:100]}: {e}", flush=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(one, range(len(products))))


def _logo_and_colors(f, soup, base, ld, out_dir):
    logo_img, logo_url, logo_file = None, None, None
    for u in _logo_candidates(soup, base, ld)[:6]:
        try:
            cand = _download(f, u, max_side=800)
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
    return logo_url, logo_file, brand_colors(_meta(soup, "theme-color"), logo_img)


# ------------------------------------------------------------------ main entries

def _fetch_page(f, url):
    try:
        r = f.get(url, MAX_PAGE)
    except BrandKitError as e:
        if str(e) == "robots":
            raise BrandKitError("This website's robots.txt does not allow automatic access to that page. "
                                "Please upload photos instead.")
        raise
    except httpx.HTTPError:
        raise BrandKitError("Could not load the page (timeout or connection error). Please upload photos instead.")
    body_start = r.text[:4000].lower() if r.content else ""
    if r.status_code in (401, 403, 429, 503) or "cf-chl" in body_start or "just a moment" in body_start:
        raise BrandKitError(f"The website blocked automatic access (HTTP {r.status_code}). "
                            "Please upload photos instead.")
    if r.status_code >= 400:
        raise BrandKitError(f"The page returned HTTP {r.status_code}. Is the link correct?")
    return r


def read_site(url, out_dir, allow_click=False):
    """Read a product page, shop homepage or company website. Saves images, thumbnails and logo into out_dir.
    allow_click: the user confirmed it is their site or they have permission, so the headless browser may click
    one "continue as guest" button on a login screen. Returns the kit. Raises BrandKitError for the user."""
    from bs4 import BeautifulSoup
    url = (url or "").strip()
    if not urlsplit(url).scheme:
        url = "https://" + url
    os.makedirs(out_dir, exist_ok=True)
    f = _Fetcher()
    notes = []
    try:
        r = _fetch_page(f, url)
        base, text = r.final_url, r.text
        soup = BeautifulSoup(text, "lxml")
        ld = _ld_objects(soup)
        html_product = _html_product(soup, base, ld)
        site = _site_info(soup, base, ld, product_page=html_product is not None)
        currency = None
        products, single, source = [], False, "html"

        # (a) shop APIs
        if _is_shopify(text, r.headers):
            currency = _shopify_currency(f, base, text)
            products, single = _shopify(f, base, currency)
            source = "shopify"
            notes.append(f"Shopify shop: {len(products)} product(s) from its public product list."
                         if products else "Shopify shop, but its product list was not available.")
        elif _is_woo(text):
            slug = urlsplit(base).path.rstrip("/").rsplit("/", 1)[-1] if html_product else None
            products = _woo(f, base, slug)
            single = bool(slug and products)
            source = "woocommerce"
            notes.append(f"WooCommerce shop: {len(products)} product(s) from its Store API." if products
                         else "WooCommerce shop, but its Store API was not available.")
        if single and products and html_product:      # API data is exact; keep the page's gallery as extra
            products[0]["images"] = (products[0]["images"] + [i for i in html_product["images"]
                                     if i[0] not in {u for u, _ in products[0]["images"]}])[:MAX_IMAGES]

        # (b) HTML
        if not products:
            if html_product:
                products, single, source = [html_product], True, "html"
                notes.append("Product page read from its HTML.")
            else:
                products = _product_links(soup, base, ld)
                if products:
                    source = "html"
                    notes.append(f"Homepage: {len(products)} product/service link(s) found.")

        # (c) headless browser, only if nothing was found
        if not products and not site["site_images"]:
            if not _enough_memory():
                notes.append("The server is busy, so the page was not rendered in a browser. Try again in a minute.")
            else:
                rendered = _render(base, allow_click)
                if rendered:
                    source = "browser"
                    rsoup = BeautifulSoup(rendered.get("html") or "", "lxml")
                    rld = _ld_objects(rsoup)
                    rtext = rendered.get("text") or ""
                    bodies = [j["body"] for j in rendered.get("json") or []]
                    currency = currency or _currency_from_json(bodies) or _currency_from_text(rtext)
                    html_product = _html_product(rsoup, base, rld)
                    products = [html_product] if html_product else _json_products(bodies, base, currency)
                    single = bool(html_product)
                    if not products:
                        products = _product_links(rsoup, base, rld)
                    slogan, offer = _info_from_text(rtext)
                    site["slogan"] = site["slogan"] or slogan
                    site["offer"] = site["offer"] or offer
                    if not site["company"]:
                        site["company"] = _company_from_title(rendered.get("title"), urlsplit(base).netloc)
                    notes.append("Read with a browser (the site is a JavaScript app)"
                                 + (f", clicked '{rendered['clicked']}'" if rendered.get("clicked") else "")
                                 + f": {len(products)} product(s) found.")
                    if rendered.get("guest_button") and not rendered.get("clicked"):
                        notes.append(f"This site opens on a login screen. To read its products, tick “This is my "
                                     f"own website / I have permission” and load again: the reader will then click "
                                     f"“{rendered['guest_button']}” once, like a visitor (it never signs in).")
                else:
                    notes.append("The page could not be rendered in a browser.")

        logo_url, logo_file, colors = _logo_and_colors(f, soup, base, ld, out_dir)
        site_imgs = _save_images(f, site["site_images"], out_dir, "site", MAX_SITE_IMAGES)
        if len(products) >= MAX_PRODUCTS:
            notes.append(f"This shop has {MAX_PRODUCTS} or more products: the first {MAX_PRODUCTS} are listed. "
                         "Use the search, or paste the link of the product page itself.")
            products = products[:MAX_PRODUCTS]
        kit = {"url": base, "source": source, "notes": notes, "company": site["company"],
               "slogan": site["slogan"], "offer": site["offer"], "site_description": site["description"],
               "currency": currency, "logo_url": logo_url, "logo_file": logo_file, "colors": colors,
               "site_images": site_imgs, "products": [], "selected": None, "images": list(site_imgs)}
        if len(products) == 1 or single:
            _select(f, kit, products[0], out_dir)
        elif products:
            _save_thumbs(f, products, out_dir)
            kit["products"] = products
        if not products and not site_imgs:
            notes.append("No products or pictures found: please upload photos.")
        return _with_legacy_fields(kit)
    finally:
        f.close()


def _select(f, kit, product, out_dir):
    """Make one product the kit's product: download its images (or read its page if we only have a link)."""
    if not product.get("price") and product.get("url") and len(product.get("images") or []) <= 1:
        try:                                        # a link from a homepage: read the product page itself
            from bs4 import BeautifulSoup
            r = _fetch_page(f, product["url"])
            soup = BeautifulSoup(r.text, "lxml")
            page = _html_product(soup, r.final_url, _ld_objects(soup))
            if page:
                product = {**page, "name": page["name"] or product["name"],
                           "images": page["images"] or product["images"]}
        except BrandKitError as e:
            kit["notes"].append(f"Could not read {product['url']}: {e}")
    for name in os.listdir(out_dir):                # images of a previously picked product
        if name.startswith("img_"):
            os.remove(os.path.join(out_dir, name))
    imgs = _save_images(f, product.get("images") or [], out_dir, "img", MAX_IMAGES)
    kit["selected"] = {k: v for k, v in product.items() if k not in ("images", "thumb")}
    kit["images"] = imgs + list(kit.get("site_images") or [])
    return kit


def select_product(kit, index, out_dir):
    """The user picked product number `index` from the kit's product list."""
    if not 0 <= index < len(kit.get("products") or []):
        raise BrandKitError("Unknown product.")
    f = _Fetcher()
    try:
        _select(f, kit, kit["products"][index], out_dir)
        kit["selected_index"] = index
        return _with_legacy_fields(kit)
    finally:
        f.close()


def _with_legacy_fields(kit):
    """Fields the planner, director and end card already read (name, price_text, brand, ...)."""
    p = kit.get("selected") or {}
    kit.update(name=p.get("name") or "", brand=p.get("brand") or kit.get("company"),
               description=p.get("description") or kit.get("site_description") or "",
               category=p.get("category"), price=p.get("price"),
               currency=p.get("currency") or kit.get("currency"), price_text=p.get("price_text"),
               regular_price_text=p.get("regular_price_text"), discount=p.get("discount"))
    return kit


def from_product_url(url, out_dir):
    """Old name, kept for callers that read one product page."""
    return read_site(url, out_dir)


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
