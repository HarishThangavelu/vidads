"""Tiny SQLite layer: brands, jobs, variants and their ratings (the "memory")."""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "adgen.db")
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brand TEXT NOT NULL,
    words TEXT NOT NULL,
    lang TEXT NOT NULL,
    duration INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | planning | generating | done | error
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS variants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    brand TEXT NOT NULL,
    idx INTEGER NOT NULL,
    plan_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | image | video | compose | done | error
    error TEXT,
    image_path TEXT,
    video_path TEXT,
    rating INTEGER NOT NULL DEFAULT 0,       -- -1 dislike, 0 none, 1 like
    downloaded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS brands (
    name TEXT PRIMARY KEY,
    notes TEXT NOT NULL DEFAULT ''           -- free-text profile, e.g. "always calm, gold, logo bottom right"
);
-- v2 story ads. client_id is 'admin' until Day 6 (accounts); every query already filters by it.
CREATE TABLE IF NOT EXISTS storyboards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL DEFAULT 'admin',
    brand TEXT NOT NULL,
    kit_id TEXT,
    brief TEXT NOT NULL DEFAULT '',          -- optional words from the client ("Black Friday", "Neu")
    lang TEXT NOT NULL DEFAULT 'de',
    total_s INTEGER NOT NULL DEFAULT 30,     -- 15 / 30 / 45 = 3 / 6 / 9 shots of 5 s
    category TEXT,
    title TEXT,
    product_json TEXT NOT NULL DEFAULT '{}', -- product facts snapshot (name, price, description, ...)
    images_json TEXT NOT NULL DEFAULT '[]',  -- [{file, alt, source_url}] copied into the storyboard folder
    packshot TEXT,                           -- file name of the main product image
    status TEXT NOT NULL DEFAULT 'drafting', -- drafting | draft | approved | error  (Day 2+: rendering | done)
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS shots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    storyboard_id INTEGER NOT NULL,
    client_id TEXT NOT NULL DEFAULT 'admin',
    idx INTEGER NOT NULL,
    duration_s REAL NOT NULL DEFAULT 5,
    kind TEXT NOT NULL,                      -- story | product | endcard
    prompt TEXT NOT NULL DEFAULT '',         -- English, for the video model
    camera TEXT NOT NULL DEFAULT 'static',   -- push-in | orbit | top-down | macro | handheld | static
    reference_image TEXT,                    -- file name in the storyboard folder, or NULL
    caption TEXT NOT NULL DEFAULT '',        -- client language, max 6 words
    voiceover TEXT NOT NULL DEFAULT '',      -- client language, one sentence
    status TEXT NOT NULL DEFAULT 'idea',     -- idea | queued | rendering | done | error
    clip_path TEXT,
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS shots_by_board ON shots(storyboard_id, idx);
CREATE TABLE IF NOT EXISTS usage (           -- counted actions for daily limits (and per-client usage later)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL DEFAULT 'admin',
    kind TEXT NOT NULL,                      -- storyboard | rethink
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS site_permissions (   -- "my own site / I have permission" ticks (allows the guest click)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL DEFAULT 'admin',
    url TEXT NOT NULL,
    ip TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS llm_usage (       -- tokens per LLM/image call (cost on the admin page later)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id TEXT NOT NULL DEFAULT 'admin',
    provider TEXT NOT NULL,                  -- gemini
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,                   -- planner | scene_image | director
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    thinking_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)
        # safe migrations: add columns only if missing (old databases keep their data)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(brands)").fetchall()}
        if "colors" not in cols:
            c.execute("ALTER TABLE brands ADD COLUMN colors TEXT NOT NULL DEFAULT '[]'")   # JSON list of hex
        if "logo_path" not in cols:
            c.execute("ALTER TABLE brands ADD COLUMN logo_path TEXT")
        jcols = {r["name"] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
        if "kit_id" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN kit_id TEXT")      # product page used for this job
        if "badge" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN badge TEXT")       # price/discount badge typed by the user
        if "details_json" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN details_json TEXT")   # edited site details + idea
        if "notice" not in jcols:
            c.execute("ALTER TABLE jobs ADD COLUMN notice TEXT")      # shown to the user, e.g. "basic text used"
        scols = {r["name"] for r in c.execute("PRAGMA table_info(storyboards)").fetchall()}
        for col, decl in (("video_path", "TEXT"), ("square_path", "TEXT"),          # v2 Day 2: finished video
                          ("want_square", "INTEGER NOT NULL DEFAULT 0"), ("progress", "TEXT")):
            if col not in scols:
                c.execute(f"ALTER TABLE storyboards ADD COLUMN {col} {decl}")
        shcols = {r["name"] for r in c.execute("PRAGMA table_info(shots)").fetchall()}
        if "attempt" not in shcols:                                   # "redo shot" counter (new take/seed)
            c.execute("ALTER TABLE shots ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0")


@contextmanager
def conn():
    with _lock:
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()


def q(sql, args=()):
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def run(sql, args=()):
    with conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def jobs_today():
    return q("SELECT COUNT(*) AS n FROM jobs WHERE date(created_at) = date('now')")[0]["n"]


def count_usage_today(kinds, client_id=None):
    marks = ",".join("?" * len(kinds))
    sql = f"SELECT COUNT(*) AS n FROM usage WHERE kind IN ({marks}) AND date(created_at) = date('now')"
    args = list(kinds)
    if client_id:
        sql += " AND client_id = ?"
        args.append(client_id)
    return q(sql, args)[0]["n"]


def add_usage(kind, client_id):
    run("INSERT INTO usage(client_id, kind) VALUES(?, ?)", (client_id, kind))


def brand_notes(brand):
    rows = q("SELECT notes FROM brands WHERE name = ?", (brand,))
    return rows[0]["notes"] if rows else ""


def set_brand_notes(brand, notes):
    run("INSERT INTO brands(name, notes) VALUES(?, ?) "
        "ON CONFLICT(name) DO UPDATE SET notes = excluded.notes", (brand, notes))


def set_brand_kit(brand, colors=None, logo_path=None):
    """Store brand colours and/or logo (from a product page). None = keep what is stored."""
    run("INSERT INTO brands(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (brand,))
    if colors:
        run("UPDATE brands SET colors=? WHERE name=?", (json.dumps(colors), brand))
    if logo_path:
        run("UPDATE brands SET logo_path=? WHERE name=?", (logo_path, brand))


def brand_kit(brand):
    rows = q("SELECT colors, logo_path FROM brands WHERE name = ?", (brand,))
    if not rows:
        return {"colors": [], "logo_path": None}
    try:
        colors = json.loads(rows[0]["colors"] or "[]")
    except ValueError:
        colors = []
    logo = rows[0]["logo_path"]
    return {"colors": colors, "logo_path": logo if logo and os.path.exists(logo) else None}


def brand_memory(brand):
    """What this brand liked and disliked recently. Newer feedback first, so it weighs more."""
    def plans(rows):
        out = []
        for r in rows:
            p = json.loads(r["plan_json"])
            out.append({k: p.get(k) for k in ("style", "scene_prompt", "motion_prompt", "headline")})
        return out

    liked = q("SELECT plan_json FROM variants WHERE brand = ? AND (rating = 1 OR downloaded = 1) "
              "ORDER BY id DESC LIMIT 5", (brand,))
    disliked = q("SELECT plan_json FROM variants WHERE brand = ? AND rating = -1 "
                 "ORDER BY id DESC LIMIT 3", (brand,))
    return {"notes": brand_notes(brand), "liked": plans(liked), "disliked": plans(disliked)}
