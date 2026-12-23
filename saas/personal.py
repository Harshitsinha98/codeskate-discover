"""Personal mode: one owner, one password, the simple UI.

Turned on by setting APP_PASSWORD. It exists so the hosted app can be used by a
single person from any device without setting up Google OAuth or billing:

  * Sign-in is a password check instead of Google. Google sign-in is refused, so
    nobody else can create an account and spend the operator's OpenAI credit.
  * Every request must belong to the single owner account, even if other rows
    exist in the users table from an earlier multi-user deployment.
  * The owner is on the Pro plan with no expiry, so every agent is unlocked. The
    Pro monthly credit ceiling still applies, which caps the OpenAI bill.

With APP_PASSWORD unset, none of this runs and the multi-user product behaves
exactly as before.
"""

from __future__ import annotations

import os
import secrets
import time

from sqlalchemy import select

from . import schema as s
from .engine import get_engine

OWNER_SUB = "personal-owner"


def enabled() -> bool:
    return bool(os.getenv("APP_PASSWORD", "").strip())


def check_password(supplied: str) -> bool:
    expected = os.getenv("APP_PASSWORD", "").strip()
    ok = bool(expected) and secrets.compare_digest(
        (supplied or "").encode("utf-8"), expected.encode("utf-8")
    )
    if not ok:
        # Slows down guessing. Serverless has no shared memory for a real lockout,
        # so the main defence is a long password; this just makes brute force dull.
        time.sleep(1.0)
    return ok


def owner() -> dict:
    """The single owner account, created on first sign-in."""
    email = (os.getenv("OWNER_EMAIL", "") or "owner@codeskate.local").strip().lower()
    with get_engine().begin() as c:
        row = c.execute(select(s.users).where(s.users.c.google_sub == OWNER_SUB)).first()
        if row is None:
            c.execute(s.users.insert().values(
                email=email, google_sub=OWNER_SUB, display_name="Owner",
                is_active=True, plan="pro", plan_expires_at=None,
            ))
        else:
            c.execute(s.users.update().where(s.users.c.google_sub == OWNER_SUB).values(
                is_active=True, plan="pro", plan_expires_at=None,
            ))
        row = c.execute(select(s.users).where(s.users.c.google_sub == OWNER_SUB)).first()
    return dict(row._mapping)


def is_owner(user: dict) -> bool:
    return user.get("google_sub") == OWNER_SUB
