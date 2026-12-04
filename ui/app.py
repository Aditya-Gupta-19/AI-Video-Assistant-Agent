"""AI Video Assistant: upload a video or paste a link, read the summary, ask questions, download the report.
Run: streamlit run ui/app.py   (API_URL points at the backend, default http://localhost:8000)"""
import os

import httpx
import streamlit as st
from util import (
    BASE_CSS,
    STAGES,
    activity,
    clock,
    error_parts,
    flow_dot,
    progress,
    stage_rows,
    theme_css,
    tip,
)

API = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")
st.set_page_config(page_title="Video Analyzer", page_icon="🎬", layout="wide")
KEEP = ("mode",)  # session values that survive going back to the start page
ACTIVE = ("queued", "running")


def call(method: str, path: str, timeout: float = 30, **kw):
    """(response, None) on success or (None, (what happened, what to do))."""
    try:
        r = httpx.request(method, API + path, timeout=timeout, **kw)
    except httpx.HTTPError:
        return None, ("Cannot reach the server.", "Check that the backend is running, then try again.")
    if r.status_code >= 400:
        try:
            body = r.json()
        except ValueError:
            body = None
        return None, error_parts(r.status_code, body)
    return r, None


def show_error(err) -> None:
    st.error(err[0])
    st.info(err[1])


def start_job(response, err) -> None:
    if err:
        show_error(err)
        return
    st.session_state.pop("chat", None)
    st.query_params["job"] = response.json()["job_id"]
    st.rerun()


def go_home(stopped: bool = False) -> None:
    """Back to the page where a video is added, forgetting the current one."""
    st.query_params.clear()
    for k in [k for k in st.session_state if k not in KEEP]:
        del st.session_state[k]
    if stopped:
        st.session_state["stopped"] = True
    st.rerun()


def set_mode(name: str) -> None:
    st.session_state["mode"] = name


def header() -> str:
    """Title on the left, the two Light / Dark buttons on the right. Returns the chosen mode."""
    mode = st.session_state.get("mode", "Light")
    title, light, dark = st.columns([8, 1, 1], vertical_alignment="center")
    title.title("🎬 Video Analyzer")
    for col, name, icon in ((light, "Light", "☀️"), (dark, "Dark", "🌙")):
        col.button(f"{icon} {name}", key=f"mode:{name}", on_click=set_mode, args=(name,), width="stretch",
                   type="primary" if mode == name else "secondary")
    return mode


def sidebar(busy: bool) -> None:
    """The only thing on the left. Off while an analysis runs: it has to be stopped first."""
    if st.sidebar.button("Analyse another video", disabled=busy, width="stretch",
                         help="Stop the current analysis first." if busy else None):
        go_home()


def intake_view() -> None:
    if st.session_state.pop("stopped", False):
        st.info("The analysis was stopped. Add another video whenever you are ready.")
    st.markdown('<div class="hero"><div class="tag">Drop in a video. Get the story, the steps and the answers.</div>'
                '<div class="chips"><span>Summary</span><span>Flow diagram</span><span>Decisions</span>'
                '<span>Key facts</span><span>Ask questions</span><span>PDF + PowerPoint</span></div></div>',
                unsafe_allow_html=True)
    st.subheader("Start here: add your video")
    up, link = st.columns(2, gap="large")
    with up, st.container(border=True):
        st.markdown("#### ⬆️ Upload a video")
        st.caption("Video or audio file with English speech, up to 500 MB (MP4, MOV, MKV, MP3, WAV ...).")
        f = st.file_uploader("Choose a file", label_visibility="collapsed")
        if f and st.button("Analyse this file", type="primary"):
            with st.spinner("Uploading..."):
                start_job(*call("POST", "/jobs/upload", timeout=900, content=f.getvalue()))
    with link, st.container(border=True):
        st.markdown("#### 🔗 Paste a video link")
        st.caption("A link to a video on YouTube or another video site, or straight to a video file.")
        url = st.text_input("Video link", placeholder="https://www.youtube.com/watch?v=...", label_visibility="collapsed")
        if url and st.button("Analyse this link", type="primary"):
            start_job(*call("POST", "/jobs", json={"url": url.strip()}))
    st.caption("Speech from your video is sent to free AI services to be transcribed and summarised. "
               )
    st.subheader("What you get")
    for col, (n, head, body) in zip(st.columns(3), [
            ("1", "Understand it fast", "A clear summary, the flow of the video as a diagram, and its key facts."),
            ("2", "See what was decided", "Decisions, the steps taken, and every question the video asks."),
            ("3", "Ask and take it away", "Chat with the video, backed by quotes, and download a one-page PDF or slide.")]):
        with col, st.container(border=True):
            st.markdown(f'<span class="step-num">{n}</span>**{head}**', unsafe_allow_html=True)
            st.caption(body)


def items_view(items: list[dict], empty: str) -> None:
    if not items:
        st.caption(empty)
    for it in items:
        owner = f" — **{it['owner']}**" if it.get("owner") else ""
        when = f"`{clock(it['t'])}` " if it.get("t") is not None else ""
        st.markdown(f"{when}{it['text']}{owner}")
        if it.get("quote"):
            st.caption(f"“{it['quote']}”")


def chat_view(job_id: str) -> None:
    history = st.session_state.setdefault("chat", [])
    for m in history:
        with st.chat_message(m["role"]):
            st.markdown(m["text"])
            for s in m.get("sources", []):
                st.caption(f"▶ {clock(s['t'])}  “{s['quote']}”")
    if q := st.chat_input("Ask something about this video"):
        history.append({"role": "user", "text": q})
        with st.spinner("Searching the transcript..."):
            r, err = call("POST", f"/jobs/{job_id}/ask", timeout=300, json={"question": q})
        if err:
            history.append({"role": "assistant", "text": f"{err[0]} {err[1]}"})
        else:
            a = r.json()
            history.append({"role": "assistant", "text": a["answer"], "sources": a["sources"]})
        st.rerun()


@st.fragment(run_every=2)
def reports_watch(job_id: str) -> None:
    """Shown with a result whose report files are still being built: reloads the page once they are there."""
    r, _ = call("GET", f"/jobs/{job_id}")
    if r and r.json()["state"] not in ACTIVE:
        st.rerun()


def report_button(job_id: str, kind: str, label: str, pending: bool = False) -> None:
    if pending:  # the summary is shown as soon as it exists; the files follow a few seconds later
        st.button(label, disabled=True, help="Being prepared", width="stretch", key=f"pending:{kind}")
        return
    key = f"report:{job_id}:{kind}"
    if key not in st.session_state:  # fetched once: every click or tab switch reruns this script
        r, err = call("GET", f"/jobs/{job_id}/report/{kind}", timeout=120)
        st.session_state[key] = None if err else (r.content, r.headers["content-type"])
    got = st.session_state[key]
    if got:
        st.download_button(label, got[0], f"report.{kind}", mime=got[1], width="stretch")
    else:
        st.button(label, disabled=True, help="Not available for this video", width="stretch")


def result_view(job_id: str, job: dict) -> None:
    key = f"result:{job_id}"
    if key not in st.session_state:
        r, err = call("GET", f"/jobs/{job_id}/result")
        if err:
            return show_error(err)
        st.session_state[key] = r.json()
    brief = st.session_state[key]["brief"]
    kinds = (("decisions", "Decisions"), ("actions", "Actions"), ("questions", "Open questions"), ("facts", "Key facts"))
    if job["state"] == "done_partial" or brief.get("basic_mode"):
        st.warning("This result is partial. See the notes below.")
    for w in job.get("warnings", []):
        st.caption(f"⚠ {w}")

    head, pdf, pptx = st.columns([4, 1, 1], vertical_alignment="center")
    head.header(brief["title"])
    pending = job["state"] in ACTIVE  # ready to read, report files still being built
    with pdf:
        report_button(job_id, "pdf", "⬇ Download PDF", pending)
    with pptx:
        report_button(job_id, "pptx", "⬇ Download PowerPoint", pending)
    if pending:
        reports_watch(job_id)
    for col, (kind, label) in zip(st.columns(4), kinds):
        col.metric(label, len(brief.get(kind, [])))

    tabs = st.tabs(["Flow", "Summary", *(f"{label} ({len(brief.get(kind, []))})" for kind, label in kinds),
                    "Ask questions"])
    with tabs[0]:
        if brief.get("aim"):
            st.info(brief["aim"])
        if brief.get("approach"):
            st.markdown("**Explained through:** " + " · ".join(brief["approach"]))
        if brief.get("flow"):
            st.graphviz_chart(flow_dot(brief["flow"]), width="stretch")
        else:
            st.caption("This video has too little structure to draw a flow.")
    with tabs[1]:
        st.write(brief["summary"])
        st.subheader("Key points")
        for p in brief.get("key_points", []):
            st.markdown(f"- {p}")
        if not brief.get("key_points"):
            st.caption("No key points (basic mode).")
        st.write("**Keywords:** " + (", ".join(brief["keywords"]) or "none"))
    empty = {"decisions": "The video states no explicit decision.", "actions": "No steps were found.",
             "questions": "No questions were asked in this video.", "facts": "No key facts found."}
    for tab, (kind, _) in zip(tabs[2:6], kinds):
        with tab:
            if kind == "actions":
                steps = [a["text"] for a in brief.get("actions", [])]
                if len(steps) >= 2:
                    st.graphviz_chart(flow_dot(steps[:12], head=brief.get("aim") or None, vertical=True),
                                      width="stretch")
            items_view(brief.get(kind, []), empty[kind])
    with tabs[6]:
        chat_view(job_id)


@st.fragment(run_every=2)
def progress_panel(job_id: str) -> None:
    """Refreshes itself every 2 seconds. It is a fragment, not a sleep loop, so the page is never stuck 'running':
    pressing Streamlit's own Stop cannot freeze it, and the Stop button below really cancels the job."""
    r, err = call("GET", f"/jobs/{job_id}")
    if err:
        return show_error(err)
    job = r.json()
    if job["state"] not in ACTIVE or job.get("ready"):
        st.rerun()  # whole page: show the result, the failure, and enable the sidebar button again
    tick = st.session_state["tick"] = st.session_state.get("tick", 0) + 1  # one per refresh, drives the moving text
    frac, label = progress(job)
    st.subheader("Analysing your video")
    st.progress(frac, text=f"{label}  ({len(job['stages_done'])}/{len(STAGES)})")
    steps, side = st.columns([3, 2], gap="large")
    with steps, st.container(border=True):
        st.markdown(f"**{activity(job, tick)}**")
        st.markdown("  \n".join(f"{mark} {name}" for mark, name in stage_rows(job)))
    with side, st.container(border=True):
        st.markdown("**While you wait**")
        st.write(tip(tick))
        st.caption("This can take several minutes for long videos. You can leave this page open.")
    if st.button("⏹ Stop this analysis", key="stop"):
        call("POST", f"/jobs/{job_id}/cancel")
        go_home(stopped=True)


mode = header()
st.markdown(BASE_CSS + theme_css(mode), unsafe_allow_html=True)
job_id = st.query_params.get("job")
job, job_err = None, None
if job_id:
    resp, job_err = call("GET", f"/jobs/{job_id}")
    job = resp.json() if resp else None
waiting = bool(job and job["state"] in ACTIVE and not job.get("ready"))  # nothing to show yet
sidebar(busy=waiting)
if not job_id:
    intake_view()
elif job_err:
    show_error(job_err)
elif waiting:
    progress_panel(job_id)
elif job["state"] == "failed":
    show_error((job["error"]["message"], job["error"]["next_step"]))
else:
    result_view(job_id, job)
