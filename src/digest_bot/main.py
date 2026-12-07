"""CLI: fetch support-raised tasks + comments, build a report, post it (or print it with --dry-run)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import requests

from digest_bot.asana_client import (
    AsanaError,
    fetch_open_tasks,
    fetch_stories,
    fetch_user_email,
)
from digest_bot.config import load_config
from digest_bot.digest import (
    PROJECTS,
    build_daily,
    build_stalled,
    build_support_pending,
    escape,
    monospace_fallback,
    payload_problems,
)
from digest_bot.metrics import daily_report, stalled_report, support_pending
from digest_bot.models import comments_from_stories, from_asana, raised_by
from digest_bot.slack_client import SlackError, lookup_user_id, post_message

REPORTS = ("daily", "stalled", "support")
STORY_WORKERS = 6  # parallel comment fetches; well under Asana's concurrency limits


def _err(msg: str) -> None:
    print(f"error: {msg}", file=sys.stderr)


def _alert(config: dict, token: str, report: str, channel: str, reason: str) -> None:
    """Tell #test-channel the tables were swapped for plain text, so it never goes unnoticed again."""
    msg = (f":warning: Tech Digest: the {report} report's tables were rejected, so it was posted as plain text "
           f"in <#{channel}>. Reason: {escape(reason[:1500])}")
    print(f"warning: {msg}", file=sys.stderr)
    try:
        post_message(config["slack"]["test_channel"], {"text": msg, "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": msg}}]}, token)
    except SlackError as exc:  # the report itself already went out; never fail the run over the alert
        _err(f"could not post the fallback alert: {exc}")


def _post(channel: str, payload: dict, token: str, config: dict | None = None, report: str = "") -> str:
    problems = payload_problems(payload)
    if not problems:
        try:
            return post_message(channel, payload, token)
        except SlackError as exc:
            if exc.code != "invalid_blocks":
                raise
            problems = [f"Slack said invalid_blocks {exc.detail}".strip()]
    ts = post_message(channel, monospace_fallback(payload), token)
    if config:
        _alert(config, token, report, channel, "; ".join(problems))
    return ts


def slack_ids_for(tasks: list, extra_gids, asana_token: str, slack_token: str | None, session=None,
                  email_of=fetch_user_email, lookup=lookup_user_id) -> dict[str, str]:
    """Asana gid -> Slack user id for everyone the report names (assignees, raisers, tagged agents), so they
    can be @-mentioned. Matched by email. Anyone not found keeps their plain name; a lookup never fails the run."""
    if not slack_token:
        return {}
    emails: dict[str, str | None] = {}
    for t in tasks:
        if t.assignee_gid and t.assignee_email:
            emails[t.assignee_gid] = t.assignee_email.lower()
    gids = {g for t in tasks for g in (t.assignee_gid, t.created_by_gid) if g} | {g for g in extra_gids if g}
    out: dict[str, str] = {}
    by_email: dict[str, str | None] = {}
    for g in sorted(gids):
        if g not in emails:
            try:
                emails[g] = email_of(g, asana_token, session=session)
            except AsanaError:
                emails[g] = None
        e = emails[g]
        if e and e not in by_email:
            by_email[e] = lookup(e, slack_token, session=session)
        if e and by_email.get(e):
            out[g] = by_email[e]
    print(f"Slack mentions: {len(out)} of {len(gids)} people matched", file=sys.stderr)
    return out


def _channel(config: dict, now: datetime, test: bool, report: str = "daily") -> str:
    """test_channel for test runs, and for every run before slack.test_until (an IST date).
    The support report goes to the support team's own channel; the others to #tech-cs-issues."""
    slack = config["slack"]
    until = slack.get("test_until")
    today = now.astimezone(ZoneInfo(config["timezone"])).date().isoformat()
    if test or (until and today < str(until)):
        return slack["test_channel"]
    return slack["support_channel"] if report == "support" else slack["channel"]


def run(report: str = "daily", dry_run: bool = False, config_path: str = "config.yaml",
        now: datetime | None = None, test: bool = False) -> int:
    asana_token = os.environ.get("ASANA_TOKEN")
    slack_token = os.environ.get("SLACK_BOT_TOKEN")
    if not asana_token:
        _err("ASANA_TOKEN is not set")
        return 2
    if not dry_run and not slack_token:
        _err("SLACK_BOT_TOKEN is not set (use --dry-run to preview without posting)")
        return 2

    config = load_config(config_path)
    now = now or datetime.now(UTC)
    team = config["asana"].get("support_team") or {}
    session = requests.Session()  # one connection pool for every Asana call
    try:
        by_gid: dict[str, object] = {}
        project_of: dict[str, str] = {}
        for key, _, _ in PROJECTS:  # Bug Tracking first, so a task in both projects counts there once
            gid = config["asana"][key]
            for t in raised_by([from_asana(r, gid) for r in fetch_open_tasks(gid, asana_token, session=session)], team):
                if t.gid not in by_gid:
                    by_gid[t.gid] = t
                    project_of[t.gid] = key
        tasks = list(by_gid.values())
        with ThreadPoolExecutor(max_workers=STORY_WORKERS) as pool:
            stories = pool.map(lambda t: fetch_stories(t.gid, asana_token, session=session), tasks)
            ignored = config["asana"].get("ignore_commenters") or {}
            comments = {t.gid: [c for c in comments_from_stories(s) if c.author_gid not in ignored]
                        for t, s in zip(tasks, stories)}
        # Support-team accounts can be tagged in the support report, so they are looked up too.
        ids = slack_ids_for(tasks, team.keys() if report == "support" else (), asana_token, slack_token, session)
        split = {key: [t for t in tasks if project_of[t.gid] == key] for key, _, _ in PROJECTS}
        if report == "stalled":
            payload = build_stalled({k: stalled_report(ts, comments, team, now) for k, ts in split.items()},
                                    config, now, ids)
        elif report == "support":
            # Nothing waiting -> a thank-you message instead of the table (Husain, 18 Nov).
            payload = build_support_pending({k: support_pending(ts, comments, team, now) for k, ts in split.items()},
                                            config, now, ids)
        else:
            payload = build_daily({k: daily_report(ts, comments, team, now) for k, ts in split.items()},
                                  config, now, ids)
        if dry_run:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        channel = _channel(config, now, test, report)
        ts = _post(channel, payload, slack_token, config, report)
    except (AsanaError, SlackError) as exc:
        _err(str(exc))
        return 1
    print(f"Posted {report} ts={ts}")
    return 0


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Post an Asana tech requests report to Slack.")
    parser.add_argument("--report", choices=REPORTS, default="daily")
    parser.add_argument("--dry-run", action="store_true", help="print the Slack payload instead of posting")
    parser.add_argument("--test", action="store_true", help="post to slack.test_channel instead of the real channel")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    sys.exit(run(report=args.report, dry_run=args.dry_run, config_path=args.config, test=args.test))


if __name__ == "__main__":
    main()
