"""Small pure helpers for the Streamlit app (kept apart so they can be tested without a browser)."""
import textwrap
from urllib.parse import quote

# pipeline order and the plain-language label shown while a job runs
STAGES = [
    ("intake", "Checking the input"), ("fetch", "Fetching the video"), ("probe", "Inspecting the audio"),
    ("normalize", "Preparing the audio"), ("chunk", "Splitting into sections"), ("transcribe", "Transcribing speech"),
    ("merge", "Cleaning the transcript"), ("map", "Reading each section"), ("reduce", "Writing the summary"),
    ("index", "Indexing for questions"), ("verify", "Checking the facts"), ("report", "Building the reports"),
]
LABELS = dict(STAGES)
# what is happening right now, in the user's words (one line per stage, shown while the job runs)
ACTIVITY = {
    "intake": "Checking the video is safe and within the limits", "fetch": "Getting your video",
    "probe": "Finding the best audio track", "normalize": "Cleaning up the audio",
    "chunk": "Cutting the audio into sections at natural pauses", "transcribe": "Listening to the speech and writing it down",
    "merge": "Stitching the sections together and removing repeats",
    "map": "Reading every section for facts, steps, decisions and questions",
    "reduce": "Writing the summary and working out the flow", "index": "Getting the video ready for your questions",
    "verify": "Double-checking the findings against the transcript", "report": "Designing your one-page PDF and slide",
}
TIPS = [
    "Every answer in the chat comes with a quote and a time from the video.",
    "Ask anything once it is ready. If the video does not say it, you will be told so.",
    "You will get a one-page PDF and a one-slide PowerPoint with the key points.",
    "The flow diagram shows the order in which the video builds its explanation.",
    "Long videos are cut at pauses and transcribed section by section.",
]


def clock(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    h, m, s = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def error_parts(status: int, body) -> tuple[str, str]:
    """(what happened, what to do) from an API error response, typed or not."""
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("message"):
        reason = f" ({detail['reason']})" if detail.get("reason") else ""
        return detail["message"] + reason, detail.get("next_step", "Try again.")
    if status == 422:
        return "That input was not accepted.", "Check it and try again."
    return f"The server returned an error ({status}).", "Try again; if it repeats, report the job id."


def progress(job: dict) -> tuple[float, str]:
    """(0..1, label of what is happening now) for a queued or running job."""
    done = len(job.get("stages_done", []))
    if job["state"] == "queued":
        return 0.0, "Waiting in the queue"
    return done / len(STAGES), LABELS.get(job.get("stage") or "", "Working")


def stage_rows(job: dict) -> list[tuple[str, str]]:
    """(marker, label) for every stage: done, the one running now, and those still to come."""
    done, now = set(job.get("stages_done", [])), job.get("stage") if job["state"] == "running" else None
    return [("✅" if key in done else "⏳" if key == now else "▫️", label) for key, label in STAGES]


def activity(job: dict, tick: int) -> str:
    """The live line for the running stage, with dots that move on every refresh."""
    if job["state"] == "queued":
        return "Waiting for a free worker" + "." * (tick % 3 + 1)
    return ACTIVITY.get(job.get("stage") or "", "Working") + "." * (tick % 3 + 1)


def tip(tick: int) -> str:
    return TIPS[tick // 3 % len(TIPS)]  # changes every third refresh (about 6 seconds)


# Backgrounds: one picture per mode (soft shapes drawn as SVG, so nothing is downloaded).
def _svg(body: str) -> str:
    return "data:image/svg+xml," + quote(
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 1600 900' preserveAspectRatio='xMidYMid slice'>" + body + "</svg>")


PICTURES = {
    "Light": _svg("<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='#eaf3ff'/>"
                  "<stop offset='1' stop-color='#fdf9f0'/></linearGradient></defs><rect width='1600' height='900' fill='url(#g)'/>"
                  "<circle cx='1420' cy='110' r='270' fill='#cfe3f7' opacity='.6'/><circle cx='140' cy='790' r='310' fill='#d6ebdc' opacity='.55'/>"
                  "<path d='M0 690 C300 610 600 770 900 690 S1400 610 1600 690 V900 H0Z' fill='#b9d6ee' opacity='.35'/>"
                  "<path d='M0 770 C350 700 650 840 1000 770 S1450 710 1600 770 V900 H0Z' fill='#9cc4e6' opacity='.3'/>"),
    "Dark": _svg("<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='#080d18'/>"
                 "<stop offset='1' stop-color='#161d36'/></linearGradient></defs><rect width='1600' height='900' fill='url(#g)'/>"
                 "<circle cx='1420' cy='110' r='290' fill='#1d3a63' opacity='.55'/><circle cx='140' cy='790' r='330' fill='#3a2a62' opacity='.4'/>"
                 "<path d='M0 690 C300 610 600 770 900 690 S1400 610 1600 690 V900 H0Z' fill='#1a2b4d' opacity='.7'/>"
                 "<path d='M0 770 C350 700 650 840 1000 770 S1450 710 1600 770 V900 H0Z' fill='#223a66' opacity='.5'/>"),
}
THEMES = {  # mode: (page, sidebar, panels, text, border, color-scheme)
    "Light": ("#ffffff", "rgba(243,246,250,.92)", "rgba(255,255,255,.80)", "#1c2833", "#cfd8e3", "light"),
    "Dark": ("#0e1117", "rgba(14,19,32,.92)", "rgba(24,31,50,.80)", "#e6edf3", "#34405a", "dark"),
}


def theme_css(mode: str) -> str:
    page, side, panel, text, border, scheme = THEMES.get(mode, THEMES["Light"])
    return f"""<style>
    .stApp {{ background: {page} url("{PICTURES.get(mode, PICTURES["Light"])}") center / cover fixed no-repeat; color-scheme: {scheme} }}
    [data-testid="stAppViewContainer"], [data-testid="stHeader"], [data-testid="stMain"] {{ background: transparent }}
    [data-testid="stSidebar"], [data-testid="stSidebar"] > div {{ background: {side} }}
    .stApp h1, .stApp h2, .stApp h3, .stApp h4, .stApp p, .stApp li, .stApp label, .stApp span,
    [data-testid="stMetricValue"], [data-testid="stMetricLabel"], [data-testid="stCaptionContainer"] {{ color: {text} }}
    [data-testid="stAlert"], [data-testid="stFileUploaderDropzone"], [data-baseweb="input"], [data-baseweb="base-input"],
    [data-testid="stVerticalBlockBorderWrapper"], [data-testid="stBaseButton-secondary"] {{
      background: {panel} !important; border-color: {border} !important }}
    input, textarea {{ color: {text} !important; background: transparent !important }}
    [data-testid="stBaseButton-primary"] p, [data-testid="stBaseButton-primary"] span {{ color: #ffffff }}
    </style>"""


# Look of the home page; the hero keeps its own colours whatever background is chosen.
BASE_CSS = """<style>
.stApp .hero { background: linear-gradient(135deg, #1f4e79, #2e86c1); border-radius: 16px; padding: 22px 28px; margin: 4px 0 18px }
.stApp .hero .tag { font-size: 1.35rem; font-weight: 600; color: #ffffff }
.stApp .hero .chips { margin-top: 12px }
.stApp .hero .chips span { display: inline-block; background: rgba(255,255,255,.18); color: #ffffff; border-radius: 999px;
  padding: 3px 12px; margin: 0 6px 6px 0; font-size: .85rem }
.stApp .step-num { display: inline-block; width: 28px; height: 28px; line-height: 28px; text-align: center; border-radius: 50%;
  background: #2471a3; color: #ffffff; font-weight: 700; margin-right: 8px }
</style>"""


def flow_dot(steps: list[str], head: str | None = None, vertical: bool = False) -> str:
    """Graphviz source for a chain of boxes (drawn in the browser by st.graphviz_chart, so the UI host needs no
    Graphviz). `head` is an optional first box in another colour. Text is quoted so it cannot add DOT syntax."""
    def label(s: str, n: int = 90) -> str:
        s = " ".join(s.split())
        s = s if len(s) <= n else s[: n - 1].rstrip() + "…"
        lines = [ln.replace("\\", " ").replace('"', "'") for ln in textwrap.wrap(s, 26) or [""]]
        return '"' + "\\n".join(lines) + '"'

    nodes = [f'h [label={label(head, 140)} fillcolor="#fdf2e0" color="#b9770e"];'] if head else []
    nodes += [f"n{i} [label={label(f'{i + 1}. {s}')}];" for i, s in enumerate(steps)]
    chain = " -> ".join([*(["h"] if head else []), *(f"n{i}" for i in range(len(steps)))])
    return (f'digraph {{ rankdir={"TB" if vertical else "LR"}; bgcolor="transparent"; '
            'node [shape=box style="rounded,filled" fillcolor="#eaf2fb" color="#2471a3" fontname="Helvetica" '
            'fontcolor="#1c2833" fontsize=12 margin="0.15,0.1"]; edge [color="#8395a7"]; '
            + " ".join(nodes) + f" {chain}; }}")
