"""The ONE render queue of Server A (2 GB RAM): quick-ad jobs and story-ad renders run one at a time.

Items: an int (quick-ad job id) or ("story", storyboard_id).
"""
import queue

JOB_QUEUE: "queue.Queue" = queue.Queue()
