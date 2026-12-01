"""The ONE work queue of Server A (2 GB RAM): quick-ad jobs, story-ad renders and website reads run one at a
time, never at the same time (a page read may start a headless browser; a render runs rembg and ffmpeg).

Items: an int (quick-ad job id), ("story", storyboard_id) or ("task", task_id) for a website read.
Tasks live in memory only: after a restart the page shows an error and the user clicks "Load" again.
"""
import itertools
import queue
import threading
import time
import traceback

JOB_QUEUE: "queue.Queue" = queue.Queue()

CURRENT = {"kind": None, "since": None}          # what the single worker is doing right now

_tasks = {}
_lock = threading.Lock()
_ids = itertools.count(1)
KEEP_S = 3600


class TaskError(Exception):
    """A message for the user (shown as the task's error)."""


def submit(fn, label):
    """Queue fn() as a task. Returns the task id."""
    with _lock:
        now = time.time()
        for k in [k for k, t in _tasks.items() if now - t["created"] > KEEP_S]:
            del _tasks[k]
        tid = f"t{next(_ids)}"
        _tasks[tid] = {"fn": fn, "label": label, "status": "queued", "result": None, "error": None,
                       "created": now}
    JOB_QUEUE.put(("task", tid))
    return tid


def run_task(tid):
    t = _tasks.get(tid)
    if not t:
        return
    t["status"] = "running"
    try:
        t["result"] = t["fn"]()
        t["status"] = "done"
    except TaskError as e:
        t["error"], t["status"] = str(e), "error"
    except Exception as e:
        traceback.print_exc()
        t["error"], t["status"] = f"Something went wrong ({type(e).__name__}). Please try again.", "error"
    finally:
        t["fn"] = None


def status(tid):
    t = _tasks.get(tid)
    if not t:
        return None
    out = {"status": t["status"], "error": t["error"], "result": t["result"] if t["status"] == "done" else None}
    if t["status"] == "queued":
        out["waiting_for"] = {"job": "a quick ad being made", "story": "a story video being made",
                              "task": "another website being read"}.get(CURRENT["kind"], "the work queue")
        out["queued"] = JOB_QUEUE.qsize()
    return out
