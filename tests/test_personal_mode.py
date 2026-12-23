"""Personal mode (APP_PASSWORD) of the hosted app, end to end.

SQLite stands in for Postgres, and discovery, scoring, profile extraction,
tailoring and outreach are stubbed, so nothing touches the network or a paid model.

Run:  .venv/bin/python tests/test_personal_mode.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

DB = Path(tempfile.mkdtemp()) / "personal.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB}"
os.environ["SECURE_COOKIES"] = "0"
os.environ["WORKER_IN_PROCESS"] = "0"
os.environ["APP_PASSWORD"] = "correct horse battery staple"
os.environ["OPENAI_API_KEY"] = "sk-test-not-used"
os.environ.pop("GOOGLE_CLIENT_ID", None)

from fastapi.testclient import TestClient  # noqa: E402

from codeskate.agents import discovery, fit_scoring, outreach, resume_builder, resume_tailoring, skill_graph  # noqa: E402
from codeskate.models import FullResume, FitScore, OutreachPack, ResumeBullet, SkillGraph, TailoredResume  # noqa: E402
from saas import app as app_module, personal, store  # noqa: E402

PASSED = FAILED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    PASSED += bool(cond)
    FAILED += not cond
    print(f"  {'ok  ' if cond else 'FAIL'} {name}" + ("" if cond else f"  {detail}"))


LONG = "Build integrations and automations for customers across India. " * 10
JOBS = [
    {"external_id": "gh:demo/1", "source": "greenhouse", "company": "Demo", "title": "Solutions Engineer",
     "location": "Bengaluru, India", "url": "https://example.com/1", "description": LONG},
    {"external_id": "gh:demo/2", "source": "greenhouse", "company": "Demo", "title": "Implementation Consultant",
     "location": "Remote - India", "url": "https://example.com/2", "description": LONG},
    {"external_id": "gh:demo/3", "source": "greenhouse", "company": "Demo", "title": "Account Executive",
     "location": "Pune, India", "url": "https://example.com/3", "description": LONG},
]
discovery.load_company_config = lambda: {"greenhouse": ["demo"]}
discovery.fetch_all = lambda config=None, on_board=None: (list(JOBS), [])
fit_scoring.score_job = lambda llm, brief, job, c: FitScore(
    score=84 if "Solutions" in job["title"] else 61, verdict="strong",
    matched_skills=["integrations"], missing_skills=["kubernetes"], reasoning="Integration work fits.")
skill_graph.build = lambda llm, raw: SkillGraph.model_validate({
    "candidate_name": "Harshit Sinha", "headline": "Service Desk Team Lead", "total_years_experience": 4.1,
    "skills": [{"name": "WhatsApp API", "level": 3, "evidence": [{"source": "CRM", "detail": "built"}]}],
    "achievements": [{"headline": "Built multi-tenant CRM", "source": "SNS-ADS-ERP", "skills_used": ["WhatsApp API"]}],
})
resume_tailoring.run = lambda llm, g, t, co, d: TailoredResume(
    headline="Solutions engineer", summary="Builds integrations.",
    bullets=[ResumeBullet(text="Built multi-tenant CRM", source_achievement="Built multi-tenant CRM")],
    skills_line=["WhatsApp API"], fabrication_check="ok")
outreach.run = lambda llm, g, r, t, co, d: OutreachPack(
    cover_letter="Dear team", recruiter_dm="Hi", hm_email_subject="Hello", hm_email="Body", followup_message="Following up")

resume_builder.run = lambda llm, docs, g, t, co, d: FullResume.model_validate({
    "name": "Harshit Sinha", "headline": "Solutions Engineer | Integrations", "summary": "Builds integrations for 4 years.",
    "contact": {"email": "h@example.com", "links": ["github.com/Harshitsinha98"]},
    "skills": [{"category": "Integrations", "items": ["WhatsApp API", "Webhooks"]}],
    "experience": [{"title": "Service Desk Team Lead", "company": "Acme Telecom", "start": "2022", "end": "Present",
                    "bullets": ["Led a 20-person shift", "Kept SLA above 99%"]}],
    "projects": [{"name": "Codeskate CRM", "tech": ["Firebase"], "bullets": ["Built multi-tenant CRM"]}],
    "education": [{"degree": "B.Tech", "institution": "Imaginary University"}]})

c = TestClient(app_module.app)


def run(kind: str, body: dict | None = None) -> dict:
    r = c.post(f"/api/jobs/{kind}", json=body or {})
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    for _ in range(100):
        t = c.post(f"/api/jobs/{job_id}/resume").json()
        if t["state"] not in ("queued", "running"):
            return t
    raise AssertionError("job never finished")


print("\nSign-in")
check("root sends you to the app", c.get("/", follow_redirects=False).headers.get("location") == "/app")
check("app page is the simple UI", "Your next step" in c.get("/app").text)
check("sign-in page is the password form", "/api/auth/password" in c.get("/signin").text)
check("API refuses without a session", c.get("/api/me").status_code == 401)
check("Google sign-in is switched off", c.get("/api/auth/google/start").status_code == 404)
check("wrong password refused", c.post("/api/auth/password", json={"password": "nope"}).status_code == 401)
r = c.post("/api/auth/password", json={"password": "correct horse battery staple"})
check("right password signs in", r.status_code == 200 and "cs_session" in r.cookies, r.text)
me = c.get("/api/me").json()
check("owner is on Pro with every agent unlocked", me["quota"]["plan"] == "pro" and not me["quota"]["blocked_agents"], str(me["quota"]))
check("server reports the OpenAI key is set", me["platform_ready"])

print("\nA second account cannot get in")
intruder = store.upsert_google_user("sub-x", "x@example.com", "X", None)
from saas import auth  # noqa: E402
sess = auth.new_session()
store.create_session(sess.token_hash, intruder["id"])
other = TestClient(app_module.app)
other.cookies.set("cs_session", sess.token)
check("non-owner session is rejected", other.get("/api/me").status_code == 401)

print("\nThe whole flow")
r = c.post("/api/documents", files=[("files", ("resume.txt", b"Harshit Sinha, service desk lead, CRM builder", "text/plain"))])
check("upload resume", r.status_code == 200, r.text)
r = c.post("/api/documents", files=[("files", ("achievements.md", b"# Achievements\n\n- Led a 20-person shift", "text/markdown"))])
check("upload achievements", r.status_code == 200)
t = run("profile")
check("profile job finishes", t["state"] == "done", str(t.get("error")))
r = c.post("/api/setup", json={"roles": ["ai"], "cities": ["Bengaluru"], "years": 4.1, "min_salary_lpa": 8,
                               "notice_period": "90 days", "current_role": "Service Desk Team Lead"})
check("save preferences", r.status_code == 200, r.text)
s = c.get("/api/setup").json()
check("notice period is stored", s["notice_period"] == "90 days", str(s))
t = run("discover")
check("discovery finishes", t["state"] == "done", str(t.get("error")))
t = run("score", {"limit": 25})
check("scoring finishes", t["state"] == "done", str(t.get("error")))
m = c.get("/api/matches?min_score=0").json()["matches"]
check("relevant jobs scored, sales job filtered out", sorted(x["title"] for x in m) == ["Implementation Consultant", "Solutions Engineer"], str(m))

jid = "gh:demo/1"
check("tailor works on Pro", run("tailor", {"external_id": jid})["state"] == "done")
check("outreach works", run("outreach", {"external_id": jid})["state"] == "done")
a = c.get(f"/api/apply/{jid}").json()
check("apply pack has resume, cover letter, notice period",
      a["resume"] and a["cover_letter"] == "Dear team" and a["prefill"].get("notice_period") == "90 days", str(a)[:300])
check("outreach artifact readable", c.get(f"/api/artifact/outreach/{jid}").json()["payload"]["recruiter_dm"] == "Hi")
r = c.get(f"/api/resume-pdf/{jid}")
check("PDF before writing it is a 404", r.status_code == 404)
t = run("resume_full", {"external_id": jid})
check("full resume job finishes", t["state"] == "done", str(t.get("error")))
probs = t["result"]["problems"]
check("fact check flags an invented employer", any("Acme" in p for p in probs), str(probs))
check("fact check flags an invented number", any("99" in p for p in probs), str(probs))
check("fact check flags an invented institution", any("Imaginary" in p for p in probs), str(probs))
r = c.get(f"/api/resume-pdf/{jid}")
check("PDF downloads", r.status_code == 200 and r.headers["content-type"] == "application/pdf"
      and r.content[:4] == b"%PDF", str(r.status_code))
check("PDF is named after you and the company", "Harshit_Sinha_Demo.pdf" in r.headers.get("content-disposition", ""))
check("mark applied", c.post(f"/api/apply/{jid}", json={"note": ""}).json()["stage"] == "applied")
p = c.get("/api/pipeline").json()
check("pipeline exposes allowed moves", "screen" in p["moves"]["applied"])
check("move to recruiter call", c.post(f"/api/stage/{jid}", json={"to": "screen"}).status_code == 200)

print("\nLogout")
c.post("/api/auth/logout")
check("logged out", c.get("/api/me").status_code == 401)

print("\nDatabase missing gives a setup page, not a crash")
from saas import engine  # noqa: E402
saved = os.environ.pop("DATABASE_URL")
app_module._schema_ready = False
r = TestClient(app_module.app).get("/app")
check("setup page shown", r.status_code == 503 and "connect a database" in r.text, r.text[:200])
os.environ["DATABASE_URL"] = saved
os.environ["POSTGRES_URL"] = "postgres://u:p@h/db?sslmode=require&supa=base-pooler.x"
os.environ.pop("DATABASE_URL")
check("POSTGRES_URL accepted and supa param removed",
      engine.database_url() == "postgresql+psycopg://u:p@h/db?sslmode=require", engine.database_url())
os.environ.pop("POSTGRES_URL")
os.environ["STORAGE_DATABASE_URL"] = "postgresql://u:p@h/neon?sslmode=require"
check("prefixed Vercel variable (STORAGE_DATABASE_URL) accepted",
      engine.database_url() == "postgresql+psycopg://u:p@h/neon?sslmode=require", engine.database_url())
os.environ.pop("STORAGE_DATABASE_URL")
os.environ["DATABASE_URL"] = saved

print(f"\n\n{PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
