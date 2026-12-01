"""The editable ad details (auto-filled from the website, changed by the user) -> product info for the
planner, the director and the end card.

The form is the source of truth for these fields: what the user sees and edits is what the ad uses. A field the
user cleared stays empty (e.g. no price in the ad), even if the website had one.
"""
import re

from . import brandkit

LIMITS = {"company": 80, "product_name": 150, "price": 30, "sale_price": 30, "offer": 200, "slogan": 120}
MAX_IDEA = 400


def colors(text):
    """'#99cc00, #ff5e32' -> ['#99cc00', '#ff5e32'] (max 3, invalid ones dropped)."""
    out = []
    for c in re.split(r"[\s,;]+", text or ""):
        c = brandkit._norm_hex(c)
        if c and c not in out:
            out.append(c)
    return out[:3]


def clean(company="", product_name="", price="", sale_price="", offer="", slogan="", colors_text="", idea=""):
    d = {k: " ".join((v or "").split())[:LIMITS[k]] for k, v in (
        ("company", company), ("product_name", product_name), ("price", price), ("sale_price", sale_price),
        ("offer", offer), ("slogan", slogan))}
    d["colors"] = colors(colors_text)
    d["idea"] = " ".join((idea or "").split())[:MAX_IDEA]
    return d


def product_info(kit, d):
    """kit: what was read from the website (or None). d: clean() output."""
    kit = kit or {}
    p = {k: kit.get(k) for k in ("url", "description", "category")}
    p["url"] = (kit.get("selected") or {}).get("url") or kit.get("url")
    p["name"] = d["product_name"] or None
    p["brand"] = d["company"] or None
    if d["sale_price"]:
        p["price_text"], p["regular_price_text"] = d["sale_price"], d["price"] or None
    else:
        p["price_text"], p["regular_price_text"] = d["price"] or None, None
    now, before = brandkit._num(p["price_text"]), brandkit._num(p["regular_price_text"])
    if now and before and before > now:
        p["discount"] = round((1 - now / before) * 100)
    p["offer"] = d["offer"] or None
    p["slogan"] = d["slogan"] or None
    p["colors"] = d["colors"] or kit.get("colors") or []
    return {k: v for k, v in p.items() if v not in (None, "", [])}


def words_from(d):
    """Quick ads without typed words: use the offer, the product name or the company (max 6 words)."""
    for v in (d["offer"], d["product_name"], d["company"]):
        if v:
            v = re.sub(r"\s*[|·•–—]\s*", " ", v)          # "Dito Trolley | Signature Machine"
            return " ".join(v.split()[:6])
    return ""
