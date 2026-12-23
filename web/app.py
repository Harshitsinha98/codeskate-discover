"""Web interface — the layer a user actually sees.

Wraps the existing agents rather than reimplementing them: every endpoint here
calls the same functions the CLI calls. The agents stay the engine; this is the
steering wheel.

Long operations (discovery, scoring, profile extraction) run on background
threads with a pollable task registry, because they take minutes and a browser
request cannot wait that long. That constraint is also why this cannot be
deployed to a serverless platform as-is.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import sys
import threading
import traceback
import uuid
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
# `uvicorn --app-dir web` puts only web/ on the path; the role presets live in
# the saas package and are plain Python with no extra dependencies.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from codeskate import db  # noqa: E402
from codeskate.agents import (  # noqa: E402
    career_manager,
    discovery,
    fit_scoring,
    gap_analysis,
    interview_prep,
    intake,
    outreach,
    pipeline,
    resume_builder,
    resume_tailoring,
    skill_graph,
)
from codeskate.llm import LLM, SpendLimitExceeded  # noqa: E402
from codeskate.models import SkillGraph, TailoredResume  # noqa: E402
from codeskate.settings import CONFIG_DIR, INBOX_DIR, load_settings  # noqa: E402
from saas import presets  # noqa: E402

STATIC = Path(__file__).parent / "static"
LOCAL_TARGETS = CONFIG_DIR / "targets.local.yaml"
ENV_FILE = ROOT / ".env"

app = FastAPI(title="CodeSkate", docs_url="/api/docs")


# ---------------------------------------------------------------------------
# access control
# ---------------------------------------------------------------------------
#
# Mandatory before this is reachable from the internet. The app holds an LLM API
# key and will spend money on behalf of whoever opens it, so an unprotected
# public URL is an open invitation to drain your credits. The spend guard caps
# the damage at CODESKATE_SPEND_LIMIT_USD, which is a real safety net — but a
# net, not a lock.
#
# Set CODESKATE_PASSWORD to require a password. Left unset, the app runs open,
# which is fine on localhost and unacceptable anywhere else.

APP_PASSWORD = os.getenv("CODESKATE_PASSWORD", "").strip()
PUBLIC_PATHS = {"/healthz"}


@app.middleware("http")
async def require_password(request: Request, call_next):  # noqa: ANN001, ANN201
    if not APP_PASSWORD or request.url.path in PUBLIC_PATHS:
        return await call_next(request)

    header = request.headers.get("authorization", "")
    if header.startswith("Basic "):
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8", "replace")
            supplied = decoded.split(":", 1)[1] if ":" in decoded else ""
        except Exception:  # noqa: BLE001
            supplied = ""
        # Constant-time compare so the response time can't be used to guess it.
        if secrets.compare_digest(supplied, APP_PASSWORD):
            return await call_next(request)

    return Response(
        status_code=401,
        content="Authentication required",
        headers={"WWW-Authenticate": 'Basic realm="CodeSkate"'},
    )


@app.get("/healthz")
def healthz() -> dict:
    """Unauthenticated, for platform health checks. Reveals nothing."""
    return {"ok": True}


# ---------------------------------------------------------------------------
# task registry — long jobs run on threads, the browser polls for progress
# ---------------------------------------------------------------------------

TASKS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


def _new_task(label: str) -> str:
    task_id = uuid.uuid4().hex[:12]
    with _LOCK:
        TASKS[task_id] = {
            "label": label, "state": "running", "log": [], "result": None, "error": None,
            "progress": 0,
        }
    return task_id


def _log(task_id: str, line: str, progress: int | None = None) -> None:
    with _LOCK:
        TASKS[task_id]["log"].append(line)
        if progress is not None:
            TASKS[task_id]["progress"] = max(0, min(100, progress))


def _finish(task_id: str, result: Any = None, error: str | None = None) -> None:
    with _LOCK:
        TASKS[task_id]["state"] = "error" if error else "done"
        TASKS[task_id]["result"] = result
        TASKS[task_id]["error"] = error
        TASKS[task_id]["progress"] = 100


def _run(task_id: str, fn) -> None:
    def wrapper() -> None:
        try:
            _finish(task_id, result=fn(task_id))
        except SpendLimitExceeded as e:
            _finish(task_id, error=f"Your spending limit was reached: {e}")
        except SystemExit as e:
            _finish(task_id, error=str(e))
        except Exception as e:  # noqa: BLE001
            _finish(task_id, error=_friendly_error(e))
            traceback.print_exc()

    threading.Thread(target=wrapper, daemon=True).start()


def _friendly_error(e: Exception) -> str:
    """Turn the provider errors people actually hit into something actionable."""
    text = f"{type(e).__name__}: {e}"
    low = text.lower()
    if "401" in low or "invalid api key" in low or "incorrect api key" in low or "authentication" in low:
        return "Your OpenAI key was rejected. Open Settings and paste a fresh key."
    if "429" in low or "insufficient_quota" in low or "rate limit" in low:
        return "OpenAI says the account is out of credit or rate-limited. Add credit at platform.openai.com and try again."
    if "model" in low and ("not found" in low or "does not exist" in low):
        return "The AI model name in Settings is not available on your OpenAI account. Pick another model in Settings."
    return text


def _llm():
    """Fresh connection per caller — SQLite objects are not thread-safe."""
    settings = load_settings()
    if not settings.api_key:
        raise SystemExit("Add your OpenAI key in Settings first.")
    conn = db.connect()
    return LLM(settings, conn), conn


# ---------------------------------------------------------------------------
# preferences (what you are looking for)
# ---------------------------------------------------------------------------


def _load_local_targets() -> dict:
    if LOCAL_TARGETS.exists():
        return yaml.safe_load(LOCAL_TARGETS.read_text()) or {}
    return {}


def _inbox_files() -> list[str]:
    if not INBOX_DIR.exists():
        return []
    return sorted(p.name for p in INBOX_DIR.iterdir() if p.is_file() and not p.name.startswith("."))


def _graph(conn) -> SkillGraph | None:
    raw = db.load_profile(conn)
    return SkillGraph.model_validate(raw) if raw else None


@app.get("/api/setup")
def get_setup() -> dict:
    conn = db.connect()
    saved = _load_local_targets()
    raw = db.load_profile(conn)
    constraints = saved.get("constraints") or {}
    return {
        "configured": bool(saved.get("preset_keys")),
        "roles": saved.get("preset_keys") or [],
        "cities": saved.get("cities") or list(presets.DEFAULT_CITIES),
        "years": constraints.get("years_of_experience")
        or (raw or {}).get("total_years_experience") or 0,
        "min_salary_lpa": constraints.get("minimum_salary_inr_lpa") or 0,
        "notice_period": constraints.get("notice_period") or "",
        "current_role": constraints.get("current_role") or (raw or {}).get("headline") or "",
        "remote_ok": saved.get("remote_ok", True),
        "avoid": [t.strip() for t in saved.get("avoid") or []],
        "suggested_roles": presets.suggest(raw),
        "catalogue": presets.catalogue(),
        "all_cities": presets.city_catalogue(),
    }


class SetupBody(BaseModel):
    roles: list[str] = Field(min_length=1, max_length=4)
    cities: list[str] = Field(default_factory=list, max_length=20)
    years: float = Field(default=0, ge=0, le=50)
    min_salary_lpa: float = Field(default=0, ge=0, le=500)
    notice_period: str = Field(default="", max_length=60)
    current_role: str = Field(default="", max_length=200)
    remote_ok: bool = True
    avoid: list[str] = Field(default_factory=list, max_length=40)


@app.post("/api/setup")
def post_setup(body: SetupBody) -> dict:
    existing = _load_local_targets()
    keep = dict(existing.get("constraints") or {})
    if body.notice_period.strip():
        keep["notice_period"] = body.notice_period.strip()
    else:
        keep.pop("notice_period", None)
    try:
        config = presets.targets_for(
            body.roles,
            years=body.years,
            cities=body.cities or list(presets.DEFAULT_CITIES),
            remote_ok=body.remote_ok,
            min_salary_lpa=body.min_salary_lpa,
            current_role=body.current_role,
            avoid=body.avoid,
            keep_constraints=keep,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if not body.min_salary_lpa:
        config["constraints"].pop("minimum_salary_inr_lpa", None)
    config["avoid"] = body.avoid

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_TARGETS.write_text(
        "# Written by the CodeSkate web app. Personal — gitignored, never commit it.\n"
        + yaml.safe_dump(config, sort_keys=False, allow_unicode=True)
    )
    return {"ok": True, "roles": config["preset_keys"]}


@app.get("/api/diagnostics")
def diagnostics() -> dict:
    """Why the match list looks the way it does. Free — no model involved."""
    conn = db.connect()
    targets = fit_scoring.load_targets()
    return fit_scoring.report(db.unscored_candidates(conn), targets)


# ---------------------------------------------------------------------------
# settings — the API key lives in .env, which is gitignored
# ---------------------------------------------------------------------------

_KEY_RE = re.compile(r"^sk-[A-Za-z0-9_\-]{20,}$")


def _write_env(updates: dict[str, str]) -> None:
    lines = ENV_FILE.read_text().splitlines() if ENV_FILE.exists() else []
    seen: set[str] = set()
    out = []
    for line in lines:
        name = line.split("=", 1)[0].strip()
        if name in updates:
            out.append(f"{name}={updates[name]}")
            seen.add(name)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in seen]
    ENV_FILE.write_text("\n".join(out) + "\n")
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        pass
    os.environ.update(updates)


class KeyBody(BaseModel):
    api_key: str = Field(min_length=20, max_length=300)
    model_cheap: str = Field(default="", max_length=80)
    model_smart: str = Field(default="", max_length=80)


@app.post("/api/settings/key")
def save_key(body: KeyBody) -> dict:
    """Store the OpenAI key locally. It is never sent back to the browser."""
    key = body.api_key.strip()
    if not _KEY_RE.match(key):
        raise HTTPException(400, "That does not look like an OpenAI key. It should start with sk-")
    updates = {"CODESKATE_PROVIDER": "openai", "OPENAI_API_KEY": key}
    # Switching provider: Claude model names left over from .env.example would
    # make every OpenAI call fail, so fall back to the OpenAI defaults.
    for var, given in (("CODESKATE_MODEL_CHEAP", body.model_cheap),
                       ("CODESKATE_MODEL_SMART", body.model_smart)):
        if given.strip():
            updates[var] = given.strip()
        elif os.getenv(var, "").strip().lower().startswith("claude"):
            updates[var] = ""
    _write_env(updates)
    return {"ok": True}


class ModelsBody(BaseModel):
    model_cheap: str = Field(min_length=2, max_length=80)
    model_smart: str = Field(min_length=2, max_length=80)
    spend_limit_usd: float = Field(default=20, gt=0, le=500)


@app.post("/api/settings/models")
def save_models(body: ModelsBody) -> dict:
    _write_env({
        "CODESKATE_MODEL_CHEAP": body.model_cheap.strip(),
        "CODESKATE_MODEL_SMART": body.model_smart.strip(),
        "CODESKATE_SPEND_LIMIT_USD": f"{body.spend_limit_usd:.2f}",
    })
    return {"ok": True}


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


def _next_step(conn, s: dict) -> dict:
    """The single most useful thing to do now, wired to a button in the UI."""
    if not s["api_key_set"]:
        return {"action": "settings", "label": "Add your OpenAI key",
                "why": "The AI needs it to read your resume and score jobs. It stays on this computer."}
    if not s["inbox_files"]:
        return {"action": "upload", "label": "Upload your resume",
                "why": "Everything is built from it. A PDF is fine."}
    if not s["profile"]:
        return {"action": "profile", "label": "Let the AI read your resume",
                "why": "One pass to pull out your skills and what you can prove. About ₹2."}
    if not s["preferences_set"]:
        return {"action": "preferences", "label": "Tell it what job you want",
                "why": "Pick the kind of role and the cities. This decides which jobs you see."}
    if s["jobs_scored"] == 0:
        return {"action": "find", "label": "Find my jobs",
                "why": "Reads company career pages directly, then scores each job against you."}
    strong = conn.execute(
        """SELECT COUNT(*) c FROM fit_scores f LEFT JOIN applications a
           ON a.external_id = f.external_id WHERE f.score >= 70 AND a.external_id IS NULL"""
    ).fetchone()["c"]
    if strong:
        return {"action": "jobs", "label": f"Review {strong} strong match{'es' if strong > 1 else ''}",
                "why": "These scored 70+ and you have not acted on them yet."}
    followups = pipeline.needs_followup(conn)
    if followups:
        return {"action": "tracker", "label": f"Follow up on {len(followups)} application(s)",
                "why": "They have gone quiet. A short nudge often gets a reply."}
    return {"action": "find", "label": "Search again for new jobs",
            "why": "Companies post new jobs every day. Run this every 2–3 days."}


@app.get("/api/state")
def state() -> dict:
    conn = db.connect()
    settings = load_settings()
    graph = _graph(conn)
    funnel = pipeline.funnel(conn)

    s = {
        "provider": settings.provider,
        "models": {"cheap": settings.model_cheap, "smart": settings.model_smart},
        "api_key_set": bool(settings.api_key),
        "spend": {
            "used": round(db.total_spend(conn), 4),
            "limit": settings.spend_limit_usd,
        },
        "inbox_files": _inbox_files(),
        "preferences_set": bool(_load_local_targets().get("preset_keys")),
        "profile": None
        if graph is None
        else {
            "name": graph.candidate_name,
            "headline": graph.headline,
            "seniority": graph.seniority,
            "years": graph.total_years_experience,
            "skills_total": len(graph.skills),
            "skills_proven": len(graph.claimable_skills()),
            "achievements": len(graph.achievements),
            "skills": [
                {"name": s.name, "level": s.level, "years": s.years, "proven": bool(s.evidence)}
                for s in sorted(graph.skills, key=lambda s: (-s.level, s.name))
            ],
        },
        "jobs_total": conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"],
        "jobs_scored": conn.execute("SELECT COUNT(*) c FROM fit_scores").fetchone()["c"],
        "strong_matches": conn.execute(
            "SELECT COUNT(*) c FROM fit_scores WHERE score >= 70").fetchone()["c"],
        "funnel": {k: v for k, v in funnel.items() if v},
        "applied_total": sum(funnel.get(k, 0) for k in (
            "applied", "screen", "interview", "onsite", "offer", "accepted", "rejected", "ghosted")),
        "interviews_total": sum(funnel.get(k, 0) for k in ("screen", "interview", "onsite")),
        "gap_report": db.latest_gap_report(conn),
    }
    s["next"] = _next_step(conn, s)
    return s


@app.get("/api/task/{task_id}")
def task_status(task_id: str) -> dict:
    with _LOCK:
        task = TASKS.get(task_id)
    if not task:
        raise HTTPException(404, "unknown task")
    return task


@app.get("/api/spend")
def spend() -> dict:
    conn = db.connect()
    rows = conn.execute(
        """SELECT agent, model, COUNT(*) calls, SUM(input_tokens) tin,
                  SUM(output_tokens) tout, SUM(cost_usd) cost
           FROM llm_calls GROUP BY agent, model ORDER BY cost DESC"""
    ).fetchall()
    return {
        "total": round(db.total_spend(conn), 4),
        "limit": load_settings().spend_limit_usd,
        "by_agent": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# Pod 1 — intake and profiling
# ---------------------------------------------------------------------------


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...)) -> dict:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for f in files:
        name = Path(f.filename or "upload").name
        if not name.lower().endswith((".pdf", ".md", ".txt", ".markdown")):
            continue
        (INBOX_DIR / name).write_bytes(await f.read())
        saved.append(name)
    if not saved:
        raise HTTPException(400, "Only PDF, .md and .txt files are accepted")
    return {"saved": saved}


class NoteBody(BaseModel):
    text: str = Field(min_length=20, max_length=20000)


@app.post("/api/achievements")
def save_achievements(body: NoteBody) -> dict:
    """Typed achievements, saved as a document the profile builder reads."""
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    (INBOX_DIR / "achievements.md").write_text("# Achievements\n\n" + body.text.strip() + "\n")
    return {"saved": "achievements.md"}


@app.delete("/api/upload/{name}")
def delete_upload(name: str) -> dict:
    path = INBOX_DIR / Path(name).name
    if path.exists():
        path.unlink()
    return {"deleted": name}


@app.post("/api/profile")
def build_profile() -> dict:
    task_id = _new_task("Reading your resume")

    def job(tid: str):
        _log(tid, "Reading your documents", 10)
        raw, files = intake.collect()
        _log(tid, f"Read {len(files)} file(s): {', '.join(files)}", 25)
        llm, conn = _llm()
        _log(tid, "Pulling out your skills and achievements (about a minute)", 40)
        graph = skill_graph.build(llm, raw)
        db.save_profile(conn, graph.model_dump_json())
        proven = len(graph.claimable_skills())
        _log(tid, f"Done: {len(graph.skills)} skills, {proven} backed by evidence", 100)
        return {"skills": len(graph.skills), "proven": proven, "achievements": len(graph.achievements)}

    _run(task_id, job)
    return {"task_id": task_id}


class GapRequest(BaseModel):
    role: str = Field(min_length=2, max_length=120)


@app.post("/api/gaps")
def gaps(req: GapRequest) -> dict:
    task_id = _new_task(f"Checking what you need for {req.role}")

    def job(tid: str):
        llm, conn = _llm()
        graph = _graph(conn)
        if not graph:
            raise SystemExit("Let the AI read your resume first")
        _log(tid, "Comparing your evidence against the role", 40)
        report = gap_analysis.run(llm, graph, req.role)
        db.save_gap_report(conn, req.role, report.model_dump_json())
        _log(tid, f"Readiness {report.readiness_pct}%", 100)
        return report.model_dump()

    _run(task_id, job)
    return {"task_id": task_id}


# ---------------------------------------------------------------------------
# Pod 2 — market
# ---------------------------------------------------------------------------


def _discover(tid: str, conn, start: int, end: int) -> int:
    counter = {"n": 0}
    total = max(1, sum(len(v) for v in discovery.load_company_config().values()))

    def on_board(ats: str, label: str, count: int, seconds: float) -> None:
        counter["n"] += 1
        pct = start + int((end - start) * counter["n"] / total)
        _log(tid, f"{label}: {count} openings", pct)

    _log(tid, "Checking company career pages (free)", start)
    jobs, errors = discovery.fetch_all(on_board=on_board)
    jobs = discovery.india_only(discovery.dedupe(jobs))
    new = db.upsert_jobs(conn, jobs) if jobs else 0
    _log(tid, f"Found {len(jobs)} openings in India, {new} new since last time", end)
    for e in errors:
        _log(tid, f"Could not reach: {e}")
    return new


def _score(tid: str, conn, llm: LLM, limit: int, start: int, end: int) -> dict:
    graph = _graph(conn)
    if not graph:
        raise SystemExit("Let the AI read your resume first")
    targets = fit_scoring.load_targets()
    brief = skill_graph.profile_brief(graph)
    constraints = fit_scoring.constraints_text(targets)

    # Filter every unscored posting first (free), then fetch full rows only for the
    # survivors. Capping before filtering would hide relevant jobs.
    candidates = db.unscored_candidates(conn)
    kept = fit_scoring.prefilter(candidates, targets)
    _log(tid, f"{len(kept)} of {len(candidates)} openings fit your preferences", start)
    kept_ids = [r["external_id"] for r in kept[:limit]]
    rows = db.jobs_by_ids(conn, kept_ids)
    if not rows:
        _log(tid, "No new openings matched your preferences", end)
        return {"scored": 0, "survivors": 0}

    strong = 0
    for i, j in enumerate(rows, 1):
        result = fit_scoring.score_job(llm, brief, j, constraints)
        db.save_fit_score(conn, j["external_id"], result.model_dump())
        strong += result.score >= 70
        pct = start + int((end - start) * i / len(rows))
        _log(tid, f"{result.score:>3}/100  {j['company']} · {j['title'][:60]}", pct)
    return {"scored": len(rows), "strong": strong, "survivors": len(kept)}


@app.post("/api/discover")
def discover_ep() -> dict:
    task_id = _new_task("Finding openings")

    def job(tid: str):
        conn = db.connect()
        return {"new": _discover(tid, conn, 5, 100)}

    _run(task_id, job)
    return {"task_id": task_id}


class ScoreRequest(BaseModel):
    limit: int = Field(default=25, ge=1, le=200)


@app.post("/api/score")
def score(req: ScoreRequest) -> dict:
    task_id = _new_task(f"Scoring up to {req.limit} jobs")

    def job(tid: str):
        llm, conn = _llm()
        return _score(tid, conn, llm, req.limit, 5, 100)

    _run(task_id, job)
    return {"task_id": task_id}


@app.post("/api/find")
def find(req: ScoreRequest) -> dict:
    """Search and score in one go — the button most people need."""
    task_id = _new_task("Finding and scoring jobs for you")

    def job(tid: str):
        llm, conn = _llm()
        if not _load_local_targets().get("preset_keys"):
            raise SystemExit("Choose what job you want first (step 3).")
        new = _discover(tid, conn, 2, 45)
        result = _score(tid, conn, llm, req.limit, 50, 100)
        result["new"] = new
        return result

    _run(task_id, job)
    return {"task_id": task_id}


def _match_row(r) -> dict:
    return {
        "id": r["external_id"],
        "company": r["company"],
        "title": r["title"],
        "location": r["location"],
        "url": r["url"],
        "score": r["score"],
        "verdict": r["verdict"],
        "matched": json.loads(r["matched_skills"] or "[]"),
        "missing": json.loads(r["missing_skills"] or "[]"),
        "reasoning": r["reasoning"],
        "stage": r["stage"],
    }


@app.get("/api/matches")
def matches(limit: int = 60, min_score: int = 0) -> dict:
    conn = db.connect()
    rows = db.top_matches(conn, max(1, min(limit, 500)), min_score)
    out = [_match_row(r) for r in rows]
    for m in out:
        m["has_resume"] = db.has_artifact(conn, "resume", m["id"])
    return {"matches": out}


# ---------------------------------------------------------------------------
# Pod 3 — execution
# ---------------------------------------------------------------------------


class ShortlistRequest(BaseModel):
    min_score: int = 70
    limit: int = 10


@app.post("/api/shortlist")
def shortlist(req: ShortlistRequest) -> dict:
    conn = db.connect()
    rows = conn.execute(
        """SELECT f.external_id, f.score FROM fit_scores f
           LEFT JOIN applications a ON a.external_id = f.external_id
           WHERE f.score >= ? AND a.external_id IS NULL
           ORDER BY f.score DESC LIMIT ?""",
        (req.min_score, req.limit),
    ).fetchall()
    for r in rows:
        db.add_application(conn, r["external_id"])
        db.record_outcome(conn, "shortlisted", f"score {r['score']}", r["external_id"])
    return {"added": len(rows)}


@app.post("/api/save/{job_id:path}")
def save_job(job_id: str) -> dict:
    conn = db.connect()
    if not db.job_by_id(conn, job_id):
        raise HTTPException(404, "That job is no longer in your list")
    added = db.add_application(conn, job_id)
    if added:
        db.record_outcome(conn, "shortlisted", "saved from matches", job_id)
    return {"saved": True, "stage": db.get_application(conn, job_id)["stage"]}


def _tailor(tid: str, conn, llm: LLM, job_id: str) -> dict:
    graph = _graph(conn)
    if not graph:
        raise SystemExit("Let the AI read your resume first")
    j = db.job_by_id(conn, job_id)
    if not j:
        raise SystemExit("That job is no longer in your list")
    if not graph.achievements:
        raise SystemExit(
            "Your profile has no achievements yet. Add a few in Profile (with numbers, "
            "e.g. 'kept SLA above 95% for a 20-person shift'), re-read your resume, then try again."
        )
    db.add_application(conn, job_id)
    _log(tid, f"Rewriting your resume for {j['title']} at {j['company']}", 20)
    resume = resume_tailoring.run(llm, graph, j["title"], j["company"], j["description"] or "")
    violations = resume_tailoring.verify(resume, graph)
    db.save_artifact(conn, "resume", resume.model_dump_json(), job_id)
    current = db.get_application(conn, job_id)["stage"]
    if pipeline.can_move(current, "tailored"):
        pipeline.advance(conn, job_id, "tailored", "resume generated")
    _log(tid, "Checked every line against your real achievements", 55)
    return {"resume": resume.model_dump(), "violations": violations}


def _outreach(tid: str, conn, llm: LLM, job_id: str) -> dict:
    graph = _graph(conn) or SkillGraph()
    j = db.job_by_id(conn, job_id)
    stored = db.latest_artifact(conn, "resume", job_id)
    if not stored:
        raise SystemExit("Rewrite the resume for this job first")
    _log(tid, "Writing cover letter and messages for the recruiter", 70)
    pack = outreach.run(
        llm, graph, TailoredResume.model_validate(stored),
        j["title"], j["company"], j["description"] or "",
    )
    db.save_artifact(conn, "outreach", pack.model_dump_json(), job_id)
    _log(tid, "Ready", 100)
    return pack.model_dump()


@app.post("/api/prepare/{job_id:path}")
def prepare(job_id: str) -> dict:
    """Resume + cover letter + messages in one go."""
    task_id = _new_task("Preparing your application")

    def job(tid: str):
        llm, conn = _llm()
        result = _tailor(tid, conn, llm, job_id)
        result["outreach"] = _outreach(tid, conn, llm, job_id)
        return result

    _run(task_id, job)
    return {"task_id": task_id}


@app.post("/api/resume-full/{job_id:path}")
def resume_full(job_id: str) -> dict:
    task_id = _new_task("Writing your full resume for this job")

    def job(tid: str):
        llm, conn = _llm()
        j = db.job_by_id(conn, job_id)
        if not j:
            raise SystemExit("That job is no longer in your list")
        _log(tid, "Reading your documents", 10)
        documents, _files = intake.collect()
        _log(tid, f"Rewriting your whole resume for {j['title']} at {j['company']}", 30)
        resume = resume_builder.run(llm, documents, _graph(conn), j["title"], j["company"],
                                    j["description"] or "")
        problems = resume_builder.verify(resume, documents)
        data = resume.model_dump(mode="json")
        data["_problems"] = problems
        db.add_application(conn, job_id)
        db.save_artifact(conn, "resume_full", json.dumps(data), job_id)
        current = db.get_application(conn, job_id)["stage"]
        if pipeline.can_move(current, "tailored"):
            pipeline.advance(conn, job_id, "tailored", "full resume generated")
        _log(tid, f"Ready. Fact check: {len(problems)} item(s) to review", 100)
        return {"problems": problems}

    _run(task_id, job)
    return {"task_id": task_id}


@app.get("/api/resume-pdf/{job_id:path}")
def resume_pdf_ep(job_id: str) -> Response:
    from codeskate import resume_pdf as renderer
    from codeskate.models import FullResume

    conn = db.connect()
    payload = db.latest_artifact(conn, "resume_full", job_id)
    if payload is None:
        raise HTTPException(404, "Create the full resume for this job first")
    j = db.job_by_id(conn, job_id)
    resume = FullResume.model_validate({k: v for k, v in payload.items() if not k.startswith("_")})
    return Response(
        renderer.render(resume), media_type="application/pdf",
        headers={"Content-Disposition":
                 f'inline; filename="{renderer.filename(resume, j["company"] if j else "")}"'},
    )


@app.post("/api/tailor/{job_id:path}")
def tailor(job_id: str) -> dict:
    task_id = _new_task("Rewriting your resume")

    def job(tid: str):
        llm, conn = _llm()
        return _tailor(tid, conn, llm, job_id)

    _run(task_id, job)
    return {"task_id": task_id}


@app.post("/api/outreach/{job_id:path}")
def outreach_ep(job_id: str) -> dict:
    task_id = _new_task("Writing messages")

    def job(tid: str):
        llm, conn = _llm()
        return _outreach(tid, conn, llm, job_id)

    _run(task_id, job)
    return {"task_id": task_id}


@app.post("/api/prep/{job_id:path}")
def prep(job_id: str) -> dict:
    task_id = _new_task("Building interview prep")

    def job(tid: str):
        llm, conn = _llm()
        graph = _graph(conn) or SkillGraph()
        j = db.job_by_id(conn, job_id)
        if not j:
            raise SystemExit("That job is no longer in your list")
        _log(tid, "Likely questions, your best stories, and where you may get caught out", 30)
        brief = interview_prep.run(
            llm, graph, j["title"], j["company"], j["description"] or "", None, "screen"
        )
        db.save_artifact(conn, "prep_brief", brief.model_dump_json(), job_id)
        _log(tid, "Ready", 100)
        return brief.model_dump()

    _run(task_id, job)
    return {"task_id": task_id}


@app.get("/api/application/{job_id:path}")
def application(job_id: str) -> dict:
    """Everything already generated for one job. Free — reads stored results only."""
    conn = db.connect()
    j = db.job_by_id(conn, job_id)
    if not j:
        raise HTTPException(404, "That job is no longer in your list")
    score_row = conn.execute(
        "SELECT * FROM fit_scores WHERE external_id = ?", (job_id,)).fetchone()
    app_row = db.get_application(conn, job_id)
    graph = _graph(conn)
    targets = _load_local_targets()
    c = targets.get("constraints") or {}
    prefill = {
        "Full name": graph.candidate_name if graph else None,
        "Current title": graph.headline if graph else None,
        "Years of experience": graph.total_years_experience if graph else None,
        "Notice period": c.get("notice_period"),
        "Expected salary": f"{float(c['minimum_salary_inr_lpa']):g}+ LPA" if c.get("minimum_salary_inr_lpa") else None,
        "Preferred locations": ", ".join((targets.get("cities") or [])[:3]) or None,
    }
    return {
        "job": {"id": job_id, "title": j["title"], "company": j["company"],
                "location": j["location"], "url": j["url"]},
        "score": None if not score_row else {
            "score": score_row["score"], "verdict": score_row["verdict"],
            "reasoning": score_row["reasoning"],
            "matched": json.loads(score_row["matched_skills"] or "[]"),
            "missing": json.loads(score_row["missing_skills"] or "[]"),
        },
        "stage": app_row["stage"] if app_row else None,
        "resume": db.latest_artifact(conn, "resume", job_id),
        "resume_full": db.latest_artifact(conn, "resume_full", job_id),
        "outreach": db.latest_artifact(conn, "outreach", job_id),
        "prep": db.latest_artifact(conn, "prep_brief", job_id),
        "prefill": {k: v for k, v in prefill.items() if v not in (None, "", 0)},
    }


@app.post("/api/applied/{job_id:path}")
def mark_applied(job_id: str) -> dict:
    conn = db.connect()
    if not db.job_by_id(conn, job_id):
        raise HTTPException(404, "That job is no longer in your list")
    db.add_application(conn, job_id)
    row = db.get_application(conn, job_id)
    if row["stage"] != "applied" and pipeline.can_move(row["stage"], "applied"):
        pipeline.advance(conn, job_id, "applied", "marked applied")
        db.record_outcome(conn, "applied", "", job_id)
    return {"stage": db.get_application(conn, job_id)["stage"]}


@app.get("/api/artifact/{kind}/{job_id:path}")
def artifact(kind: str, job_id: str) -> dict:
    conn = db.connect()
    payload = db.latest_artifact(conn, kind, job_id)
    if payload is None:
        raise HTTPException(404, f"no {kind} generated for this job yet")
    return {"kind": kind, "job_id": job_id, "payload": payload}


# ---------------------------------------------------------------------------
# Pod 5 — pipeline
# ---------------------------------------------------------------------------


@app.get("/api/pipeline")
def pipeline_view() -> dict:
    conn = db.connect()
    return {
        "stages": pipeline.STAGES,
        "moves": {k: sorted(v) for k, v in pipeline._FORWARD.items()},  # noqa: SLF001
        "funnel": pipeline.funnel(conn),
        "rates": pipeline.conversion_rates(conn),
        "applications": [
            {
                "id": r["external_id"], "company": r["company"], "title": r["title"],
                "stage": r["stage"], "score": r["score"], "days": r["days_in_stage"],
                "url": r["url"],
            }
            for r in db.list_applications(conn)
        ],
        "needs_followup": [r["external_id"] for r in pipeline.needs_followup(conn)],
        "ghosts": [r["external_id"] for r in pipeline.ghost_candidates(conn)],
    }


class StageRequest(BaseModel):
    to: str
    note: str = ""


@app.post("/api/stage/{job_id:path}")
def set_stage(job_id: str, req: StageRequest) -> dict:
    conn = db.connect()
    try:
        pipeline.advance(conn, job_id, req.to, req.note)
    except pipeline.InvalidTransition as e:
        raise HTTPException(400, str(e)) from e
    return {"id": job_id, "stage": req.to}


# Kept for the CLI's sake: the old to-do list, still available to the UI.
@app.get("/api/next")
def next_list() -> dict:
    conn = db.connect()
    return {"actions": [
        {"label": a.label, "why": a.why} for a in career_manager.next_actions(conn, limit=6)
    ]}


# ---------------------------------------------------------------------------
# static frontend
# ---------------------------------------------------------------------------


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/static/brag-template.md")
def brag_template() -> FileResponse:
    """Served from docs/ rather than duplicated into static/."""
    path = ROOT / "docs" / "brag-template.md"
    return FileResponse(path, media_type="text/markdown", filename="brag-template.md")


app.mount("/static", StaticFiles(directory=STATIC), name="static")

# Note: no app-level handler for SystemExit. It derives from BaseException, not
# Exception, so Starlette refuses to register one. The agent modules raise it for
# missing config, which only happens inside background tasks — and _run() already
# converts it into a task error the UI can display.
