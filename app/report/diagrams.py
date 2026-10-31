"""The flow diagram of the report: the video's topics as numbered boxes in the order it covers them.
Drawn by Graphviz from plain text, deterministic. flow_png returns PNG bytes or raises; the caller skips the
diagram and the job ends partial."""
from __future__ import annotations

import subprocess
import textwrap

LABEL = 48  # longest label drawn; longer text is cut so boxes stay readable
MIN_STEPS = 3  # fewer than this is not a flow


def short(text: str, n: int = LABEL) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _q(text: str) -> str:
    return '"' + text.replace("\\", " ").replace('"', "'").replace("\n", " ") + '"'  # safe DOT string


def _wrapped(text: str, width: int = 18) -> str:
    """Quoted DOT string broken into short lines (backslash-n is DOT's own line break)."""
    return '"' + "\\n".join(_q(line)[1:-1] for line in textwrap.wrap(text, width) or [""]) + '"'


def _dot(source: str) -> bytes:
    p = subprocess.run(["dot", "-Tpng", "-Gdpi=130"], input=source.encode(), capture_output=True, timeout=60,
                       check=False)
    if p.returncode != 0 or not p.stdout.startswith(b"\x89PNG"):
        raise RuntimeError(f"graphviz failed: {p.stderr.decode(errors='replace')[:200]}")
    return p.stdout


NODE = ('node [shape=box style="rounded,filled" fillcolor="#eaf2fb" color="#2471a3" penwidth=1.5 '
        'fontname="DejaVu Sans" fontsize=13 margin="0.18,0.12"]')


def flow_png(steps: list[str]) -> bytes:
    edges = " -> ".join(f"n{i}" for i in range(len(steps)))  # always left to right: it is a band across the page
    nodes = "\n".join(f"n{i} [label={_wrapped(f'{i + 1}. {short(s)}')}];" for i, s in enumerate(steps))
    return _dot(f'digraph G {{ rankdir=LR; {NODE}; edge [color="#566573" penwidth=1.5]; {nodes}\n{edges}; }}')
