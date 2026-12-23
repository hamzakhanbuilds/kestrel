"""PDF rendering of a :class:`~bot.interfaces.reports.Report` (daily, weekly and the monthly statement).

The PDF carries exactly the text of the report (``Report.as_text`` and the PDF cannot disagree because both read the same
sections) and the standing reminder.  reportlab is imported lazily so the bot starts without it being touched.
"""

from __future__ import annotations

import re
from pathlib import Path
from xml.sax.saxutils import escape

from bot.core.extras import missing_extra
from bot.interfaces.files import atomic_write_bytes
from bot.interfaces.reports import Report, build_report
from bot.interfaces.service import ControlPlane

__all__ = ["render_pdf", "report_filename", "write_report_pdf"]


def report_filename(report: Report) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", report.title.lower()).strip("-")
    return f"{slug}-{report.period_start:%Y%m%d}-{report.period_end:%Y%m%d}.pdf"


def render_pdf(report: Report, directory: Path) -> Path:
    import io  # noqa: PLC0415

    try:
        from reportlab.lib import colors  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        raise RuntimeError(missing_extra("pdf", "PDF reports")) from exc
    from reportlab.lib.pagesizes import A4  # noqa: PLC0415
    from reportlab.lib.styles import getSampleStyleSheet  # noqa: PLC0415
    from reportlab.lib.units import mm  # noqa: PLC0415
    from reportlab.platypus import (  # noqa: PLC0415
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    styles = getSampleStyleSheet()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, title=report.title, leftMargin=16 * mm, rightMargin=16 * mm
    )
    story = [
        Paragraph(escape(report.title), styles["Title"]),
        Paragraph(
            f"{report.period_start:%Y-%m-%d} to {report.period_end:%Y-%m-%d}", styles["Normal"]
        ),
        Spacer(1, 6 * mm),
    ]
    for section in report.sections:
        story.append(Paragraph(escape(section.heading), styles["Heading3"]))
        rows = [
            [Paragraph(escape(k), styles["Normal"]), Paragraph(escape(v), styles["Normal"])]
            for k, v in section.rows
        ]
        if rows:
            table = Table(rows, colWidths=[70 * mm, 100 * mm])
            table.setStyle(
                TableStyle(
                    [
                        ("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ]
                )
            )
            story.append(table)
        story.append(Spacer(1, 4 * mm))
    story.append(Paragraph(f"<i>{escape(report.footer)}</i>", styles["Normal"]))
    doc.build(story)
    path = directory / report_filename(report)
    atomic_write_bytes(path, buffer.getvalue(), mode=0o600)
    return path


async def write_report_pdf(plane: ControlPlane, period: str, *, by: str, source: str) -> Path:
    directory = plane.reports_folder(period, by=by, source=source)
    return render_pdf(await build_report(plane, period), directory)
