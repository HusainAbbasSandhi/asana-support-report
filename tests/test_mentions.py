"""Assigned to / Raised by / tagged agents are Slack @-mentions when the person has a Slack account."""
from datetime import UTC, datetime, timedelta
from pathlib import Path

from digest_bot.config import load_config
from digest_bot.digest import (
    build_daily,
    build_stalled,
    build_support_pending,
    monospace_fallback,
    payload_problems,
)
from digest_bot.main import slack_ids_for
from digest_bot.metrics import DailyReport
from digest_bot.models import Comment, Task

NOW = datetime(2026, 11, 18, 8, 0, tzinfo=UTC)
CFG = load_config(str(Path(__file__).parent.parent / "config.yaml"))
HAYDAR = "1213456649719771"  # a support_team gid in config.yaml
IDS = {HAYDAR: "U0HAYDAR", "77": "U0AKASH"}


def task(assignee_gid="77", assignee="akash.mathur@reelo.io"):
    return Task(gid="1", name="T1", url="https://app.asana.com/0/1/1", created_at=NOW - timedelta(days=5),
                assignee_name=assignee, section_name=None, priority=None, status=None, requester=None,
                module=None, created_by_gid=HAYDAR, assignee_gid=assignee_gid)


def users(payload):
    return [el["user_id"] for b in payload["blocks"] if b["type"] == "table" for row in b["rows"] for c in row
            if c["type"] == "rich_text" for s in c["elements"] for el in s["elements"] if el["type"] == "user"]


def test_daily_and_stalled_tag_raiser_and_assignee():
    daily = build_daily({"bug_tracking": DailyReport(1, 1, 0, no_reply=[task()])}, CFG, NOW, IDS)
    stalled = build_stalled({"bug_tracking": [(task(), None)]}, CFG, NOW, IDS)
    for p in (daily, stalled):
        assert users(p) == ["U0HAYDAR", "U0AKASH"]
        assert payload_problems(p) == [] and payload_problems(monospace_fallback(p)) == []


def test_unknown_people_keep_their_plain_name():
    p = build_stalled({"bug_tracking": [(task(assignee_gid="99"), None)]}, CFG, NOW, {})
    assert users(p) == [] and "Akash Mathur" in str(p) and "Haydar" in str(p)


def test_support_report_tags_the_agent_who_must_reply():
    ask = Comment(NOW - timedelta(hours=5), "tech", "Akash", (HAYDAR,))
    p = build_support_pending({"bug_tracking": [(task(), ask, ["Haydar Abbas"])]}, CFG, NOW, IDS)
    assert users(p) == ["U0HAYDAR", "U0HAYDAR"]  # tagged agent, then raised by
    assert payload_problems(p) == []


def test_bad_user_id_is_caught():
    p = build_stalled({"bug_tracking": [(task(), None)]}, CFG, NOW, {HAYDAR: "not-an-id"})
    assert payload_problems(p)


def test_slack_ids_for_matches_by_email_and_never_fails():
    looked = []

    def email_of(gid, token, session=None):
        return {HAYDAR: "haydar@reelo.io"}.get(gid)

    def lookup(email, token, session=None):
        looked.append(email)
        return {"haydar@reelo.io": "U0HAYDAR", "akash.mathur@reelo.io": "U0AKASH"}.get(email)

    t = Task(**{**task().__dict__, "assignee_email": "Akash.Mathur@reelo.io"})
    got = slack_ids_for([t], ["5"], "a", "s", email_of=email_of, lookup=lookup)
    assert got == {HAYDAR: "U0HAYDAR", "77": "U0AKASH"}
    assert sorted(looked) == ["akash.mathur@reelo.io", "haydar@reelo.io"]
    assert slack_ids_for([t], [], "a", None) == {}  # dry run without a Slack token: plain names
