"""Full resume builder — a complete resume rewritten for one job description.

Agent 8 (resume_tailoring) writes bullets to paste into an existing resume. This
one writes the whole document: header, summary, grouped skills, every role with
rewritten bullets, projects, education. It is then rendered to PDF.

Same rule as Agent 8: rewrite and reorder, never invent. The source of truth is
the candidate's own uploaded documents, and `verify()` checks the output against
them in code, because a prompt alone does not stop a model improvising.
"""

from __future__ import annotations

import re

from ..llm import LLM
from ..models import FullResume, SkillGraph

SYSTEM = """You are a senior resume writer. Rewrite ONE candidate's COMPLETE resume
for ONE specific job description, so it passes ATS keyword screening and reads
well to a hiring manager in under 30 seconds.

FACTS — non-negotiable:
* Use ONLY facts found in CANDIDATE DOCUMENTS and the PROFILE below. Employers,
  job titles, dates, degrees, institutions, numbers, tools and projects must all
  come from there.
* Never invent employers, titles, dates, metrics, certifications or technologies.
* Never compute new numbers. Quote the original figures exactly.
* If a date, phone number, or degree is not in the documents, leave the field
  empty. Do not guess.
* If the job asks for something the candidate lacks, leave it off the resume and
  list it in `left_out`.

TAILORING — be aggressive within those limits:
* `headline`: the candidate's real positioning, phrased in the job's language,
  e.g. "Service Desk Team Lead | API Integrations & AI Automation".
* `summary`: 3-4 lines aimed at THIS job. Lead with the overlap that matters most.
* Mirror the job description's exact vocabulary wherever it truthfully describes
  the candidate's work (ATS matches literal phrases). Record those phrases in
  `jd_keywords_used`.
* `skills`: 3-5 groups (e.g. "Integrations & APIs", "AI & Automation",
  "Operations & ITSM"), most relevant group first, only skills with evidence.
* `experience`: every real role, newest first. 3-6 bullets each, strongest and
  most relevant first. Start each bullet with a strong verb. Keep every metric.
  Cut bullets that are irrelevant to this job.
* `projects`: the 2-4 projects most relevant to this job, with tech used and a
  live link if one appears in the documents.
* Target one page for under 6 years of experience, two pages at most.
* Plain text only. No markdown, no emojis, no first person ("I")."""


def run(llm: LLM, documents: str, graph: SkillGraph | None, job_title: str,
        company: str, jd: str) -> FullResume:
    profile = ""
    if graph is not None:
        claimable = ", ".join(f"{s.name} ({s.level}/5)" for s in graph.claimable_skills()) or "none"
        ach = "\n".join(f"- {a.headline} | metric: {a.metric or 'none'}" for a in graph.achievements) or "- none"
        profile = f"Evidence-backed skills: {claimable}\nAchievements:\n{ach}"

    user = (
        f"=== TARGET JOB ===\n{job_title} at {company}\n\n{(jd or '')[:6000]}\n\n"
        f"=== PROFILE (extracted earlier) ===\n{profile or 'not available'}\n\n"
        f"=== CANDIDATE DOCUMENTS (the only source of facts) ===\n{documents[:24000]}"
    )
    return llm.json_call(
        agent="resume_builder",
        tier="smart",
        system=SYSTEM,
        user=user,
        schema=FullResume,
        max_tokens=6000,
    )


def _words(s: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split() if len(w) > 2}


def verify(resume: FullResume, documents: str) -> list[str]:
    """Things in the resume that do not appear in the candidate's documents."""
    src = (documents or "").lower()
    src_words = _words(documents)
    src_nums = set(re.findall(r"\d+(?:\.\d+)?", src))
    problems: list[str] = []

    for role in resume.experience:
        company_words = _words(role.company)
        if company_words and not (company_words & src_words):
            problems.append(f"Employer '{role.company}' is not in your documents")
    for edu in resume.education:
        inst = _words(edu.institution)
        if inst and not (inst & src_words):
            problems.append(f"Institution '{edu.institution}' is not in your documents")

    lines = [resume.summary, *(b for r in resume.experience for b in r.bullets),
             *(b for p in resume.projects for b in p.bullets)]
    seen: set[str] = set()
    for line in lines:
        for num in re.findall(r"\d+(?:\.\d+)?", line or ""):
            if len(num) > 1 and num not in src_nums and num not in seen:
                seen.add(num)
                problems.append(f"Number {num} does not appear in your documents")
    return problems
