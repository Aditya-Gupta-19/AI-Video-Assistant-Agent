import json
import logging
import sys
from contextvars import ContextVar

job_id_var: ContextVar[str | None] = ContextVar("job_id", default=None)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "job_id": job_id_var.get(),
        }
        out.update(getattr(record, "extra_fields", {}))
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # Chatty libraries: fontTools alone writes thousands of INFO lines while a PDF is built, which is both
    # noise and (it is pure Python) enough CPU to slow every request.
    for noisy in ("fontTools", "weasyprint", "matplotlib", "PIL", "httpx", "httpcore", "urllib3", "yt_dlp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
