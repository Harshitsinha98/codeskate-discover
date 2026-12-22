"""End-to-end checks for the single-user web app (web/app.py).

No network and no paid model calls: job discovery, scoring, resume tailoring and
outreach are replaced with stubs, and every path (data, config, .env) points into
a temp directory so a real profile or API key is never touched.

Run:  .venv/bin/python tests/test_web_app.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "web"))

for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CODESKATE_PROVIDER",
            "CODESKATE_MODEL_CHEAP", "CODESKATE_MODEL_SMART", "CODESKATE_PASSWORD"):
    os.environ.pop(var, None)

from fastapi.testclient import TestClient  # noqa: E402

from codeskate import db  # noqa: E402
from codeskate.agents import discovery, fit_scoring, intake, outreach, resume_tailoring, skill_graph  # noqa: E402
from codeskate.models import FitScore, OutreachPack, ResumeBullet, SkillGraph, TailoredResume  # noqa: E402
import app as web  # noqa: E402

TMP = Path(tempfile.mkdtemp())
(TMP / "config").mkdir()
(TMP / "config" / "targets.yaml").write_text((ROOT / "config" / "targets.yaml").read_text())
(TMP / "config" / "companies.yaml").write_text("greenhouse:\n  - demo\n")

db.DATA_DIR = TMP / "data"
db.DB_PATH = TMP / "data" / "test.db"
web.INBOX_DIR = intake.INBOX_DIR = TMP / "data" / "inbox"
fit_scoring.CONFIG_DIR = web.CONFIG_DIR = discovery.CONFIG_DIR = TMP / "config"
web.LOCAL_TARGETS = TMP / "config" / "targets.local.yaml"
web.ENV_FILE = TMP / ".env"
(TMP / ".env").write_text("CODESKATE_PROVIDER=anthropic\nCODESKATE_MODEL_CHEAP=claude-haiku-4-5\n")
os.environ["CODESKATE_MODEL_CHEAP"] = "claude-haiku-4-5"

PASSED, FAILED = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  ok   {name}")
    else:
        FAILED += 1
        print(f"  FAIL {name}  {detail}")


def wait(c: TestClient, task_id: str) -> dict:
    for _ in range(200):
        t = c.get(f"/api/task/{task_id}").json()
        if t["state"] != "running":
            return t
        time.sleep(0.05)
    raise AssertionError("task never finished")


# --------------------------------------------------------------------------- stubs

LONG = "We need someone to build automations and integrations for customers. " * 10


def fake_fetch_all(config=None, on_board=None):
    jobs = [
        {"external_id": "gh:demo/1", "source": "greenhouse", "company": "Demo",
         "title": "Solutions Engineer", "location": "Bengaluru, India",
         "url": "https://example.com/1", "description": LONG},
        {"external_id": "gh:demo/2", "source": "greenhouse", "company": "Demo",
         "title": "Implementation Consultant", "location": "Remote - India",
         "url": "https://example.com/2", "description": LONG},
        {"external_id": "gh:demo/3", "source": "greenhouse", "company": "Demo",
         "title": "Senior Solutions Engineer", "location": "Pune, India",
         "url": "https://example.com/3", "description": LONG},
        {"external_id": "gh:demo/4", "source": "greenhouse", "company": "Demo",
         "title": "Solutions Engineer", "location": "Austin, TX",
         "url": "https://example.com/4", "description": LONG},
        {"external_id": "gh:demo/5", "source": "greenhouse", "company": "Demo",
         "title": "Account Executive", "location": "Mumbai, India",
         "url": "https://example.com/5", "description": LONG},
    ]
    if on_board:
        on_board("greenhouse", "demo", len(jobs), 0.1)
    return jobs, []


def fake_score(llm, brief, job, constraints):
    score = 82 if "Solutions" in job["title"] else 60
    return FitScore(score=score, verdict="strong" if score >= 70 else "stretch",
                    matched_skills=["integrations"], missing_skills=["kubernetes"],
                    reasoning=f"Fits because of integration work ({job['title']}).")


GRAPH = SkillGraph.model_validate({
    "candidate_name": "Harshit Sinha", "headline": "Service Desk Team Lead",
    "total_years_experience": 4.1, "seniority": "mid",
    "skills": [{"name": "WhatsApp API", "level": 3, "evidence": [{"source": "CRM", "detail": "built it"}]},
               {"name": "Kubernetes", "level": 1}],
    "achievements": [{"headline": "Built multi-tenant CRM", "source": "SNS-ADS-ERP",
                      "skills_used": ["WhatsApp API"]}],
})


def fake_tailor(llm, graph, title, company, description):
    return TailoredResume(headline="Solutions engineer", summary="Builds integrations.",
                          bullets=[ResumeBullet(text="Built multi-tenant CRM",
                                                source_achievement="Built multi-tenant CRM")],
                          skills_line=["WhatsApp API"], fabrication_check="all traced")


def fake_outreach(llm, graph, resume, title, company, description):
    return OutreachPack(cover_letter="Dear team", recruiter_dm="Hi there", hm_email_subject="Hello",
                        hm_email="Body", followup_message="Following up")


discovery.fetch_all = fake_fetch_all
fit_scoring.score_job = fake_score
skill_graph.build = lambda llm, raw: GRAPH
resume_tailoring.run = fake_tailor
outreach.run = fake_outreach

c = TestClient(web.app)

# --------------------------------------------------------------------------- flow

print("\nFirst visit walks you through setup in order")
s = c.get("/api/state").json()
check("asks for the OpenAI key first", s["next"]["action"] == "settings", str(s["next"]))
r = c.get("/")
check("home page serves the new UI", r.status_code == 200 and "Your next step" in r.text)

r = c.post("/api/settings/key", json={"api_key": "not-a-key-but-long-enough"})
check("rejects something that is not an OpenAI key", r.status_code == 400)
r = c.post("/api/settings/key", json={"api_key": "sk-test-" + "x" * 30})
check("accepts a real-looking key", r.status_code == 200, r.text)
env = web.ENV_FILE.read_text()
check("key written to .env", "OPENAI_API_KEY=sk-test-" in env)
check("provider switched to openai", "CODESKATE_PROVIDER=openai" in env)
check("leftover Claude model cleared", "claude" not in env, env)
s = c.get("/api/state").json()
check("state reports key set without revealing it",
      s["api_key_set"] and "sk-test" not in str(s), str(s)[:200])
check("models fall back to OpenAI defaults", not s["models"]["cheap"].startswith("claude"), str(s["models"]))
check("next step is uploading a resume", s["next"]["action"] == "upload", str(s["next"]))

print("\nResume and achievements")
r = c.post("/api/upload", files=[("files", ("resume.exe", b"x", "application/octet-stream"))])
check("refuses non-document uploads", r.status_code == 400)
r = c.post("/api/upload", files=[("files", ("resume.txt", b"Harshit Sinha, service desk lead", "text/plain"))])
check("accepts a text resume", r.status_code == 200, r.text)
r = c.post("/api/achievements", json={"text": "- Led a 20-person shift, SLA above 95%"})
check("saves typed achievements", r.status_code == 200 and (web.INBOX_DIR / "achievements.md").exists())
s = c.get("/api/state").json()
check("both files listed", set(s["inbox_files"]) == {"resume.txt", "achievements.md"}, str(s["inbox_files"]))
check("next step is reading the resume", s["next"]["action"] == "profile")

t = wait(c, c.post("/api/profile").json()["task_id"])
check("profile task finishes", t["state"] == "done", str(t))
check("profile task reports progress", t["progress"] == 100)
s = c.get("/api/state").json()
check("profile shows name", s["profile"]["name"] == "Harshit Sinha")
check("next step is preferences", s["next"]["action"] == "preferences", str(s["next"]))

print("\nPreferences")
r = c.post("/api/find", json={"limit": 5})
t = wait(c, r.json()["task_id"])
check("find refuses before preferences are set", t["state"] == "error" and "Choose" in t["error"], str(t))

setup = c.get("/api/setup").json()
check("catalogue includes the new AI & Solutions role", any(p["key"] == "ai" for p in setup["catalogue"]))
check("years pre-filled from resume", setup["years"] == 4.1, str(setup["years"]))
r = c.post("/api/setup", json={"roles": []})
check("needs at least one role", r.status_code == 422)
r = c.post("/api/setup", json={"roles": ["ai"], "cities": ["Bengaluru", "Pune"], "years": 4.1,
                               "min_salary_lpa": 8, "notice_period": "90 days",
                               "current_role": "Service Desk Team Lead", "remote_ok": True})
check("saves preferences", r.status_code == 200, r.text)
check("preferences written to the gitignored local file", web.LOCAL_TARGETS.exists())
gitignore = (ROOT / ".gitignore").read_text()
check("local preferences file is gitignored", "config/targets.local.yaml" in gitignore)
saved = c.get("/api/setup").json()
check("preferences read back", saved["configured"] and saved["roles"] == ["ai"]
      and saved["notice_period"] == "90 days" and saved["min_salary_lpa"] == 8, str(saved))
check("scoring now uses the local file",
      fit_scoring.load_targets().get("preset_keys") == ["ai"])
check("next step is finding jobs", c.get("/api/state").json()["next"]["action"] == "find")

print("\nFind jobs: search and score in one go")
t = wait(c, c.post("/api/find", json={"limit": 25}).json()["task_id"])
check("find task finishes", t["state"] == "done", str(t.get("error")))
res = t["result"] or {}
check("non-India posting dropped by discovery", c.get("/api/state").json()["jobs_total"] == 4,
      str(c.get("/api/state").json()["jobs_total"]))
check("relevant titles scored, incl. Remote - India", res.get("scored") == 2, str(res))
check("strong count reported", res.get("strong") == 1, str(res))
m = c.get("/api/matches?min_score=70").json()["matches"]
check("strong list has the Solutions Engineer", [x["title"] for x in m] == ["Solutions Engineer"], str(m))
check("match carries reason and skills", m and m[0]["reasoning"] and m[0]["matched"] == ["integrations"])
s = c.get("/api/state").json()
check("home points to reviewing strong matches", s["next"]["action"] == "jobs", str(s["next"]))

d = c.get("/api/diagnostics").json()
check("diagnostics explains the unscored rest", d["total"] == 2 and d["kept"] == 0, str(d))
check("diagnostics names the senior exclusion", d["top_exclusion_terms"][0]["value"] == "senior", str(d))

print("\nPrepare, apply, track")
jid = "gh:demo/1"
a = c.get(f"/api/application/{jid}").json()
check("application view works with a slash in the id", a["job"]["title"] == "Solutions Engineer")
check("nothing prepared yet", a["resume"] is None and a["stage"] is None)
check("form answers pre-filled", a["prefill"].get("Notice period") == "90 days"
      and a["prefill"].get("Expected salary") == "8+ LPA", str(a["prefill"]))

t = wait(c, c.post(f"/api/prepare/{jid}").json()["task_id"])
check("prepare task finishes", t["state"] == "done", str(t.get("error")))
a = c.get(f"/api/application/{jid}").json()
check("resume and outreach stored", a["resume"] and a["outreach"]["cover_letter"] == "Dear team")
check("job moved to ready-to-apply", a["stage"] == "tailored", a["stage"])

r = c.post(f"/api/applied/{jid}")
check("mark applied", r.status_code == 200 and r.json()["stage"] == "applied", r.text)
r = c.post(f"/api/applied/{jid}")
check("marking applied twice is harmless", r.json()["stage"] == "applied")

r = c.post("/api/save/gh:demo/2")
check("save another job", r.json()["stage"] == "shortlisted", r.text)
p = c.get("/api/pipeline").json()
check("pipeline lists both", len(p["applications"]) == 2)
check("pipeline exposes allowed moves", "screen" in p["moves"]["applied"])
r = c.post(f"/api/stage/{jid}", json={"to": "offer"})
check("illegal jump refused", r.status_code == 400)
r = c.post(f"/api/stage/{jid}", json={"to": "screen"})
check("legal move accepted", r.status_code == 200)
s = c.get("/api/state").json()
check("stats count applied and interviews", s["applied_total"] == 1 and s["interviews_total"] == 1, str(s))

r = c.post("/api/save/does-not-exist")
check("saving an unknown job is a 404", r.status_code == 404)

print("\nErrors are readable")
check("bad key message", "rejected" in web._friendly_error(Exception("Error code: 401 - invalid api key")))
check("no credit message", "credit" in web._friendly_error(Exception("429 insufficient_quota")))

print(f"\n\n{PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
