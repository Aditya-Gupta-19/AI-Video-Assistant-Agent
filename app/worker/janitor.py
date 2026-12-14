"""Retention: delete what is older than JOB_RETENTION_HOURS. Removing a job row cascades to its stage results,
retrieval passages and report files; stray files on disk (from crashed or abandoned jobs) are swept by age."""
import logging
import shutil
import time

from app.config import settings
from app.db import conversations, media_usage, queue, recording_uploads

log = logging.getLogger(__name__)


def sweep() -> dict:
    sessions = conversations.purge_expired()
    objects = recording_uploads.cleanup()
    jobs = queue.purge_expired()
    usage = media_usage.purge_old()
    cutoff = time.time() - settings.job_retention_hours * 3600
    files = 0
    for folder in (settings.upload_dir, settings.work_dir):
        if not folder.exists():
            continue
        for item in folder.iterdir():
            try:
                if item.stat().st_mtime < cutoff:
                    shutil.rmtree(item) if item.is_dir() else item.unlink()
                    files += 1
            except OSError:
                log.warning("could not remove %s", item)
    if jobs or files or sessions or objects or usage:
        log.info("retention sweep", extra={
            "extra_fields": {"jobs": jobs, "files": files, "sessions": sessions, "objects": objects, "usage": usage},
        })
    return {"jobs": jobs, "files": files}
