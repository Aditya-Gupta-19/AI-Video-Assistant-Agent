"""Private mode: when a job asks for it, speech and language calls use ONLY local models.

Free hosted providers may keep and train on what is sent to them, so a private job must never reach them,
even as a fallback. The flag lives in a context variable so every provider lookup sees it without plumbing."""
from contextvars import ContextVar

private_var: ContextVar[bool] = ContextVar("private", default=False)
