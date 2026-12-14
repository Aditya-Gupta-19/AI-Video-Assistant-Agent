"""On-demand exports for a recording Report, with the same fields as the workspace."""

from html import escape
from io import BytesIO

NO_DECISION = "The recording has no verified explicit decision."

FORMATS = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def sections(report: dict) -> list[tuple[str, list[str]]]:
    contents = [
        ("Summary", [report["summary"]]),
        ("Key points", report["key_points"]),
        ("Decisions", report["decisions"] or [NO_DECISION]),
        ("Video flow", report["flow"]),
    ]
    for branch in report.get("topics", []):
        rows = [branch["definition"], *[
            f"{topic['name']} — {topic['definition']}" for topic in branch["subtopics"]
        ]]
        contents.append((branch["name"], rows))
    return contents


def render(kind: str, report: dict) -> bytes:
    if kind == "docx":
        from docx import Document

        doc = Document()
        doc.add_heading(report["title"], 0)
        for heading, entries in sections(report):
            if entries:
                doc.add_heading(heading, 1)
                for item in entries:
                    doc.add_paragraph(item)
        destination = BytesIO()
        doc.save(destination)
        return destination.getvalue()
    if kind == "pptx":
        from pptx import Presentation

        slides = Presentation()
        cover = slides.slides.add_slide(slides.slide_layouts[0])
        cover.shapes.title.text = report["title"]
        for heading, entries in sections(report):
            for start in range(0, len(entries), 3):
                slide = slides.slides.add_slide(slides.slide_layouts[1])
                slide.shapes.title.text = heading
                slide.placeholders[1].text = "\n".join(entries[start:start + 3])
        destination = BytesIO()
        slides.save(destination)
        return destination.getvalue()
    if kind == "pdf":
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate

        styles = getSampleStyleSheet()
        blocks = [Paragraph(escape(report["title"]), styles["Title"])]
        for heading, entries in sections(report):
            if entries:
                blocks.append(Paragraph(escape(heading), styles["Heading2"]))
                blocks.extend(Paragraph(escape(item), styles["BodyText"]) for item in entries)
        destination = BytesIO()
        SimpleDocTemplate(destination).build(blocks)
        return destination.getvalue()
    raise ValueError(f"Unsupported report format: {kind}")
