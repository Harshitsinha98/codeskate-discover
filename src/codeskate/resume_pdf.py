"""Render a FullResume as a clean, ATS-friendly PDF.

Single column, standard section names, real text (not an image), so applicant
tracking systems can parse it. Uses fpdf2's built-in Helvetica, which needs no
font files; text is folded to Latin-1 first because the core fonts cannot encode
anything else.
"""

from __future__ import annotations

import re
import unicodedata

from fpdf import FPDF

from .models import FullResume

INK = (17, 24, 39)
MUTED = (75, 85, 99)
ACCENT = (55, 48, 163)

_REPLACE = {
    "\u2022": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u20b9": "INR ", "\u00a0": " ",
    "\u2192": "->", "\u2190": "<-", "\u2713": "", "\u2714": "", "\u00b7": "|",
}


def _t(text: str | None) -> str:
    s = str(text or "")
    for a, b in _REPLACE.items():
        s = s.replace(a, b)
    s = unicodedata.normalize("NFKD", s)
    s = s.encode("latin-1", "ignore").decode("latin-1")
    return re.sub(r"[ \t]+", " ", s).strip()


class _PDF(FPDF):
    def footer(self) -> None:
        if self.page_no() > 1:
            self.set_y(-12)
            self.set_font("Helvetica", "", 8)
            self.set_text_color(*MUTED)
            self.cell(0, 6, f"Page {self.page_no()}", align="R")


def render(resume: FullResume) -> bytes:
    pdf = _PDF(format="A4", unit="mm")
    pdf.set_margins(16, 14, 16)
    pdf.set_auto_page_break(True, margin=14)
    pdf.add_page()
    pdf.set_title(_t(f"{resume.name} - Resume"))
    pdf.set_author(_t(resume.name))
    width = pdf.w - pdf.l_margin - pdf.r_margin

    def section(title: str) -> None:
        pdf.ln(3)
        pdf.set_font("Helvetica", "B", 10.5)
        pdf.set_text_color(*ACCENT)
        pdf.cell(0, 6, title.upper(), new_x="LMARGIN", new_y="NEXT")
        y = pdf.get_y()
        pdf.set_draw_color(*ACCENT)
        pdf.set_line_width(0.3)
        pdf.line(pdf.l_margin, y, pdf.l_margin + width, y)
        pdf.ln(1.8)
        pdf.set_text_color(*INK)

    def bullet(text: str) -> None:
        pdf.set_font("Helvetica", "", 9.6)
        pdf.set_text_color(*INK)
        y = pdf.get_y()
        pdf.set_fill_color(*INK)
        pdf.ellipse(pdf.l_margin + 1.4, y + 1.85, 1.1, 1.1, style="F")
        pdf.set_x(pdf.l_margin + 4.5)
        pdf.multi_cell(width - 4.5, 4.6, _t(text), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(0.4)

    def two_sided(left: str, right: str, bold: bool = True) -> None:
        pdf.set_font("Helvetica", "B" if bold else "", 10 if bold else 9.4)
        pdf.set_text_color(*INK if bold else MUTED)
        right_w = pdf.get_string_width(_t(right)) + 2 if right else 0
        x, y = pdf.get_x(), pdf.get_y()
        pdf.multi_cell(width - right_w, 5, _t(left), new_x="LMARGIN", new_y="NEXT")
        end_y = pdf.get_y()
        if right:
            pdf.set_xy(pdf.l_margin + width - right_w, y)
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(*MUTED)
            pdf.cell(right_w, 5, _t(right), align="R")
            pdf.set_xy(x, end_y)

    # header
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(*INK)
    pdf.cell(0, 9, _t(resume.name), new_x="LMARGIN", new_y="NEXT")
    if resume.headline:
        pdf.set_font("Helvetica", "", 10.5)
        pdf.set_text_color(*ACCENT)
        pdf.multi_cell(0, 5.2, _t(resume.headline), new_x="LMARGIN", new_y="NEXT")
    c = resume.contact
    contact = [x for x in (c.email, c.phone, c.location, *c.links) if x]
    if contact:
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(*MUTED)
        pdf.multi_cell(0, 4.6, _t("  |  ".join(contact)), new_x="LMARGIN", new_y="NEXT")

    if resume.summary:
        section("Summary")
        pdf.set_font("Helvetica", "", 9.8)
        pdf.multi_cell(0, 4.8, _t(resume.summary), new_x="LMARGIN", new_y="NEXT")

    if resume.skills:
        section("Skills")
        for g in resume.skills:
            if not g.items:
                continue
            pdf.set_font("Helvetica", "B", 9.6)
            label = _t(g.category) + ": "
            pdf.write(4.8, label)
            pdf.set_font("Helvetica", "", 9.6)
            pdf.write(4.8, _t(", ".join(g.items)))
            pdf.ln(5.4)

    if resume.experience:
        section("Experience")
        for i, r in enumerate(resume.experience):
            if i:
                pdf.ln(1.5)
            dates = " - ".join(x for x in (r.start, r.end) if x)
            two_sided(r.title, dates)
            sub = ", ".join(x for x in (r.company, r.location) if x)
            pdf.set_font("Helvetica", "I", 9.4)
            pdf.set_text_color(*MUTED)
            pdf.cell(0, 4.8, _t(sub), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(0.6)
            for b in r.bullets:
                bullet(b)

    if resume.projects:
        section("Projects")
        for i, p in enumerate(resume.projects):
            if i:
                pdf.ln(1.2)
            two_sided(p.name, p.link or "")
            if p.tech:
                pdf.set_font("Helvetica", "I", 9)
                pdf.set_text_color(*MUTED)
                pdf.multi_cell(0, 4.6, _t(", ".join(p.tech)), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(0.4)
            for b in p.bullets:
                bullet(b)

    if resume.education:
        section("Education")
        for e in resume.education:
            two_sided(e.degree, e.year or "")
            pdf.set_font("Helvetica", "", 9.4)
            pdf.set_text_color(*MUTED)
            line = ", ".join(x for x in (e.institution, e.detail) if x)
            pdf.multi_cell(0, 4.8, _t(line), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(0.8)

    if resume.certifications:
        section("Certifications")
        for cert in resume.certifications:
            bullet(cert)

    return bytes(pdf.output())


def filename(resume: FullResume, company: str) -> str:
    def slug(s: str) -> str:
        return re.sub(r"[^A-Za-z0-9]+", "_", _t(s)).strip("_")
    return f"{slug(resume.name) or 'Resume'}_{slug(company) or 'Job'}.pdf"
