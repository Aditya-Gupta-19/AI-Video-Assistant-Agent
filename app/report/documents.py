"""Build the one-page PDF and one-slide PPTX from one report dict `r`:
  title, aim (what the video is about), approach[str] (how it explains it), key_points[str],
  decisions/facts [{text, ...}], warnings, images{"flow": png bytes}.
Sections: aim, flow, key points, important decisions, key facts. No timestamps, no transcript.
Everything in `r` comes from a video or a model, so it is escaped before it reaches HTML.
One page means fixed caps (CAPS) on how much is shown; the full detail stays in the app, not in the report."""
from __future__ import annotations

import base64
import io
from html import escape

CAPS = {"key_points": (6, 170), "decisions": (5, 150), "facts": (8, 100)}  # (items, characters)
NO_DECISION = "The video states no explicit decision."


def _cap(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _view(r: dict) -> dict[str, list[str]]:
    """The few lines that fit on one page: {section: [text]}."""
    def text(i) -> str:
        return i if isinstance(i, str) else i["text"]

    return {k: [_cap(text(i), chars) for i in r.get(k, [])[:count]] for k, (count, chars) in CAPS.items()}


def _how(r: dict) -> str:
    return "Explained through: " + " · ".join(r["approach"][:5]) if r.get("approach") else ""


def build_pdf(r: dict) -> bytes:
    # Imported here, not at the top: WeasyPrint needs pango at import time and the rest of the app must not.
    from weasyprint import HTML

    return HTML(string=html_of(r)).write_pdf()


def html_of(r: dict) -> str:
    e, v = escape, _view(r)

    def block(title: str, rows: list[str], empty: str) -> str:
        items = "".join(f"<li>{e(t)}</li>" for t in rows)
        return f"<h2>{title}</h2>" + (f"<ul>{items}</ul>" if rows else f"<p class=none>{empty}</p>")

    flow = ("<h2>Flow of the video</h2><div class=flow>"
            f"<img src='data:image/png;base64,{base64.b64encode(r['images']['flow']).decode()}'></div>"
            if "flow" in r["images"] else "")
    facts = "".join(f"<div class=tile>{e(t)}</div>" for t in v["facts"]) or "<p class=none>None found.</p>"
    how = _how(r)
    notes = " · ".join(e(w) for w in r["warnings"])
    return f"""<!doctype html><html><head><meta charset=utf-8><style>
      @page {{ size: 420mm 297mm; margin: 12mm }}
      body {{ font-family: 'DejaVu Sans', sans-serif; font-size: 12.5pt; line-height: 1.4; color: #1c2833 }}
      h1 {{ font-size: 30pt; margin: 0 0 4pt; color: #1f4e79 }} p {{ margin: 0 }}
      h2 {{ font-size: 15pt; margin: 12pt 0 6pt; color: #1f4e79; border-bottom: 1px solid #d5dbe1; padding-bottom: 2pt }}
      .aim {{ font-size: 16pt }} .how {{ color: #566573; margin-top: 3pt }} .none {{ color: #999 }}
      .note {{ color: #7f8c8d; font-size: 8.5pt; margin-top: 8pt }}
      ul {{ padding-left: 15pt; margin: 0 }} li {{ margin-bottom: 5pt }}
      .flow {{ text-align: center }} .flow img {{ max-width: 100%; max-height: 90mm }}
      table.cols {{ width: 100%; table-layout: fixed; border-spacing: 10pt 0 }} td {{ vertical-align: top }}
      .tile {{ float: left; box-sizing: border-box; width: 48%; margin: 0 1% 6pt 0; padding: 5pt 7pt; background: #eaf2fb;
        border-left: 3pt solid #2471a3; border-radius: 3pt; font-size: 11.5pt }}
    </style></head><body>
      <h1>{e(r['title'])}</h1>
      <p class=aim>{e(_cap(r['aim'], 300))}</p>
      {f'<p class=how>{e(how)}</p>' if how else ''}
      {flow}
      <table class=cols><tr>
        <td>{block('Key points', v['key_points'], 'None.')}</td>
        <td>{block('Important decisions', v['decisions'], NO_DECISION)}</td>
        <td><h2>Key facts</h2>{facts}</td>
      </tr></table>
      {f'<p class=note>Notes: {notes}</p>' if notes else ''}
    </body></html>"""


def build_pptx(r: dict) -> bytes:
    from PIL import Image
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Inches, Pt

    v = _view(r)
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(20), Inches(11.25)  # one big 16:9 slide, so small text stays readable
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    navy, grey = RGBColor(0x1F, 0x4E, 0x79), RGBColor(0x56, 0x65, 0x73)

    def text(x, y, w, h, s, size, bold=False, color=None):
        tf = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h)).text_frame
        tf.word_wrap = True
        tf.paragraphs[0].text = s
        tf.paragraphs[0].font.size, tf.paragraphs[0].font.bold = Pt(size), bold
        if color:
            tf.paragraphs[0].font.color.rgb = color
        return tf

    def bullets(x, y, w, h, title, rows, empty):
        tf = text(x, y, w, h, title, 18, True, navy)
        for line in rows or [empty]:
            p = tf.add_paragraph()
            p.text = "• " + line
            p.font.size, p.space_before = Pt(13), Pt(6)

    def picture(png, x, y, w, h):  # as large as fits the box, centred, aspect kept
        iw, ih = Image.open(io.BytesIO(png)).size
        k = min(w / iw, h / ih)
        slide.shapes.add_picture(io.BytesIO(png), Inches(x + (w - iw * k) / 2), Inches(y + (h - ih * k) / 2),
                                 Inches(iw * k), Inches(ih * k))

    text(0.5, 0.25, 19, 0.8, r["title"], 30, True, navy)
    text(0.5, 1.05, 19, 0.8, _cap(r["aim"], 300), 15)
    if _how(r):
        text(0.5, 1.9, 19, 0.4, _how(r), 12, color=grey)
    if "flow" in r["images"]:
        text(0.5, 2.35, 19, 0.4, "Flow of the video", 18, True, navy)
        picture(r["images"]["flow"], 0.5, 2.8, 19, 2.3)
    bullets(0.5, 5.3, 6.2, 5.2, "Key points", v["key_points"], "None.")
    bullets(7.0, 5.3, 6.2, 5.2, "Important decisions", v["decisions"], NO_DECISION)
    text(13.5, 5.3, 6, 0.4, "Key facts", 18, True, navy)
    for n, fact in enumerate(v["facts"]):
        box = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(13.5 + n % 2 * 3.05), Inches(5.85 + n // 2 * 1.1),
                                     Inches(2.95), Inches(1.0))
        box.fill.solid()
        box.fill.fore_color.rgb = RGBColor(0xEA, 0xF2, 0xFB)
        box.line.color.rgb = RGBColor(0x24, 0x71, 0xA3)
        box.text_frame.word_wrap = True
        box.text_frame.text = fact
        box.text_frame.paragraphs[0].font.size = Pt(10.5)
        box.text_frame.paragraphs[0].font.color.rgb = RGBColor(0x1C, 0x28, 0x33)
    if r["warnings"]:
        text(0.5, 10.85, 19, 0.35, "Notes: " + " · ".join(r["warnings"]), 10, color=grey)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()
