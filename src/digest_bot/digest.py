"""Build Slack payloads for the daily digest and the stalled-conversations report. Pure: no I/O."""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from digest_bot.metrics import DailyReport, group_by_assignee
from digest_bot.models import Comment, Task

BLOCK_TEXT_MAX = 3000
PROJECT_URL = "https://app.asana.com/1/{workspace}/project/{gid}"

def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:BLOCK_TEXT_MAX]}}


def _date(now: datetime, config: dict) -> str:
    local = now.astimezone(ZoneInfo(config["timezone"]))
    return f"{local:%A}, {local.day} {local:%b}"


# Only Bug Tracking is reported (Husain, 10 Nov). To bring Requests to Tech Team back, add:
# ("requests_to_tech", "📨", "Requests to Tech Team")
PROJECTS = (("bug_tracking", "🐞", "Bug Tracking"),)


def _project_link(key: str, label: str, config: dict) -> dict:
    url = PROJECT_URL.format(workspace=config["asana"]["workspace"], gid=config["asana"][key])
    return _section(f"🔗 <{url}|Open {label}>")


NAME_MAX = 55
TABLE_ROWS_MAX = 99  # Slack allows 100 rows per table, header included


BLANK = "—"  # Slack rejects the whole table (invalid_blocks) if any cell text is empty


def _cell(text: str) -> dict:
    return {"type": "raw_text", "text": text if text and text.strip() else BLANK}


def _link_cell(task: Task) -> dict:
    name = (task.name or "").strip()
    name = (name if len(name) <= NAME_MAX else name[: NAME_MAX - 1] + "…") or BLANK
    if not (task.url or "").startswith("http"):
        return _cell(name)
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [
        {"type": "link", "url": task.url, "text": name}]}]}


def _person(name: str | None) -> str:
    """Asana users without a display name show their email; turn akash.mathur@x into Akash Mathur."""
    if not name:
        return "Unassigned"
    if "@" in name:
        return " ".join(part.capitalize() for part in re.split(r"[._-]", name.split("@")[0]) if part)
    return name


def _people_cell(people: list[tuple[str | None, str]], slack_ids: dict[str, str]) -> dict:
    """@-mention each person who has a Slack account (gid -> Slack id), plain name otherwise.
    `people` is [(asana gid, display name)]."""
    people = [(g, n) for g, n in people if n]
    if not any(g in slack_ids for g, _ in people):
        return _cell(", ".join(n for _, n in people))
    els: list[dict] = []
    for g, n in people:
        if els:
            els.append({"type": "text", "text": ", "})
        els.append({"type": "user", "user_id": slack_ids[g]} if g in slack_ids else {"type": "text", "text": n})
    return {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": els}]}


def _raised_cell(task: Task, team: dict, slack_ids: dict[str, str]) -> dict:
    return _people_cell([(task.created_by_gid, team.get(task.created_by_gid, BLANK))], slack_ids)


def _assignee_cell(task: Task, slack_ids: dict[str, str]) -> dict:
    return _people_cell([(task.assignee_gid, _person(task.assignee_name))], slack_ids)


def _table(header: list[str], rows: list[list[dict]], settings: list[dict]) -> dict:
    return {"type": "table", "column_settings": settings,
            "rows": [[_cell(h) for h in header], *rows[:TABLE_ROWS_MAX]]}


def _ordered(items: list, key) -> list:
    """Biggest assignee group first, Unassigned last, oldest request first within a group."""
    return [it for _, _, its in group_by_assignee(items, key=key) for it in its]


def _more(items: list) -> list[dict]:
    hidden = len(items) - TABLE_ROWS_MAX
    return [_section(f"_+{hidden} more in Asana_")] if hidden > 0 else []


NO_REPLY_LABEL = "First response pending by Prod & Tech (2+ days)"
TABLE_ROWS = [
    ("Open requests pending on Prod & Tech", "open"),
    ("Open for more than 4 days", "over_4d"),
    ("Assigned to a support team member", "assigned_to_support"),
]
RIGHT = {"align": "right"}
CENTER = {"align": "center"}
DIVIDER = "┃"  # two divider columns make the summary read as two tables side by side
WRAP = {"is_wrapped": True}


def _daily_section(key: str, emoji: str, label: str, report: DailyReport, config: dict,
                   now: datetime, slack_ids: dict[str, str]) -> list[dict]:
    team = config["asana"].get("support_team") or {}
    metrics = [(name, str(getattr(report, attr))) for name, attr in TABLE_ROWS]
    metrics.append((NO_REPLY_LABEL, str(len(report.no_reply))))
    raised = [(n, str(c)) for n, c in report.raised_by]
    # One table: summary metrics on the left, raised-by counts on the right; the shorter side is padded.
    height = max(len(metrics), len(raised))
    pad = [("", "")]
    summary = [[_cell(a), _cell(b), _cell(DIVIDER), _cell(DIVIDER), _cell(c), _cell(d)]
               for (a, b), (c, d) in zip(metrics + pad * (height - len(metrics)),
                                         raised + pad * (height - len(raised)))]
    blocks = [
        {"type": "divider"},
        _section(f"*{emoji} {label.upper()}*"),
        _table(["📊 Summary", "Count", DIVIDER, DIVIDER, "🙋 Raised by", "Count"], summary,
               [WRAP, RIGHT, CENTER, CENTER, WRAP, RIGHT]),
    ]
    blocks.append(_section(f"*⏳ {escape(NO_REPLY_LABEL)} — {len(report.no_reply)}*\n"
                           f"_Requests with a due date are not included_"))
    if report.no_reply:
        tasks = sorted(report.no_reply, key=lambda t: t.created_at)  # longest wait first
        rows = [[_cell(str(i)), _link_cell(t), _raised_cell(t, team, slack_ids),
                 _assignee_cell(t, slack_ids), _cell(_days(max(0, (now - t.created_at).days)))]
                for i, t in enumerate(tasks, 1)]
        blocks.append(_table(["#", "Request", "Raised by", "Assigned to", "Waiting since raised"],
                             rows, [RIGHT, WRAP, WRAP, WRAP, RIGHT]))
        blocks += _more(tasks)
    else:
        blocks.append(_section("✅ Every request older than 2 days has a first response from Prod &amp; Tech"))
    blocks.append(_project_link(key, label, config))
    return blocks


def build_daily(reports: dict[str, DailyReport], config: dict, now: datetime,
                slack_ids: dict[str, str] | None = None) -> dict:
    """One message, one section per project in PROJECTS."""
    mentions = " ".join(f"<@{u}>" for u in config["slack"]["mention_user_ids"])
    header = f"🛠️ Tech Requests — Daily Digest · {_date(now, config)}"
    blocks = [_section(f"*{header}*\ncc {mentions}\n_Open requests raised by the support team_")]
    for key, emoji, label in PROJECTS:
        blocks += _daily_section(key, emoji, label, reports.get(key) or DailyReport(0, 0, 0), config, now,
                                  slack_ids or {})
    return {"text": f"{header} — cc {mentions}", "blocks": blocks[:50]}


def build_stalled(items: dict[str, list[tuple[Task, Comment | None]]], config: dict, now: datetime,
                  slack_ids: dict[str, str] | None = None) -> dict:
    slack_ids = slack_ids or {}
    team = config["asana"].get("support_team") or {}
    header = f"⏰ Stalled conversations · {_date(now, config)}"
    blocks = [_section(f"*{header}*\n_Open support requests where Prod &amp; Tech have not replied for 24h+, or not at all "
                       f"after 2 days · support follow-ups don't count · requests with a due date are not included_")]

    def row(i: int, item) -> list[dict]:
        task, last = item
        if last is None:
            since = f"No reply yet (raised {_days(max(0, (now - task.created_at).days))} ago)"
            by = "—"
        else:
            since = f"{_days(max(1, (now - last.created_at).days))} ago"
            by = _person(last.author_name) if last.author_name else "—"
        return [_cell(str(i)), _link_cell(task), _raised_cell(task, team, slack_ids),
                _assignee_cell(task, slack_ids), _cell(since), _cell(by)]

    for key, emoji, label in PROJECTS:
        its = _ordered(items.get(key) or [], lambda it: it[0])
        blocks += [{"type": "divider"}, _section(f"*{emoji} {label.upper()} — {len(its)} stalled*")]
        if its:
            blocks.append(_table(["#", "Request", "Raised by", "Assigned to", "Last Prod & Tech reply",
                                  "Last Prod & Tech reply by"], [row(i, it) for i, it in enumerate(its, 1)],
                                 [RIGHT, WRAP, WRAP, WRAP, WRAP, WRAP]))
            blocks += _more(its)
        else:
            blocks.append(_section("✅ No stalled conversations"))
        blocks.append(_project_link(key, label, config))
    return {"text": header, "blocks": blocks[:50]}


def _ago(now: datetime, then: datetime) -> str:
    hours = int((now - then).total_seconds() // 3600)
    if hours < 24:
        return "1 hour ago" if hours == 1 else f"{hours} hours ago"
    return f"{_days(hours // 24)} ago"


PRAISE = (
    "Every time Prod &amp; Tech tagged us, we replied within 3 hours. Great follow-through, team! 🙌",
    "Nothing is waiting on support right now. Brilliant work keeping the conversations moving! 🚀",
    "No Prod &amp; Tech tag has gone unanswered for 3+ hours. Keep it up! 💪",
    "Zero requests waiting on us. That's the kind of response time our customers notice. 👏",
)


def build_support_praise(config: dict, now: datetime) -> dict:
    """Nothing waiting on support: say thanks instead of staying silent. The line rotates per slot."""
    local = now.astimezone(ZoneInfo(config["timezone"]))
    line = PRAISE[(local.timetuple().tm_yday * 3 + local.hour) % len(PRAISE)]
    header = f"🎉 Support is all caught up · {_date(now, config)}"
    return {"text": header, "blocks": [_section(f"*{header}*\n{line}")]}


def build_support_pending(items: dict[str, list[tuple[Task, Comment, list[str]]]], config: dict,
                          now: datetime, slack_ids: dict[str, str] | None = None) -> dict:
    """Prod & Tech tagged a support agent who has not replied for 3h+. Goes to the support team's own channel.
    When nothing is waiting anywhere, the message is a thank-you instead (build_support_praise)."""
    if not any(items.values()):
        return build_support_praise(config, now)
    slack_ids = slack_ids or {}
    team = config["asana"].get("support_team") or {}
    header = f"📣 Support reply pending · {_date(now, config)}"
    blocks = [_section(f"*{header}*\n_Open requests where Prod &amp; Tech tagged a support agent who has not "
                       f"replied for 3+ hours · longest waiting first_")]
    for key, emoji, label in PROJECTS:
        its = items.get(key) or []
        blocks += [{"type": "divider"}, _section(f"*{emoji} {label.upper()} — {len(its)} waiting on support*")]
        if its:
            rows = [[_cell(str(i)), _link_cell(t), _people_cell(_tagged(ask, tagged, team), slack_ids),
                     _raised_cell(t, team, slack_ids),
                     _cell(_person(ask.author_name) if ask.author_name else "—"), _cell(_ago(now, ask.created_at))]
                    for i, (t, ask, tagged) in enumerate(its, 1)]
            blocks.append(_table(["#", "Request", "Tagged (needs to reply)", "Raised by", "Tagged by",
                                  "Tagged"], rows, [RIGHT, WRAP, WRAP, WRAP, WRAP, RIGHT]))
            blocks += _more(its)
        else:
            blocks.append(_section("✅ Support has answered every Prod &amp; Tech tag"))
        blocks.append(_project_link(key, label, config))
    return {"text": header, "blocks": blocks[:50]}


def _tagged(ask: Comment, names: list[str], team: dict) -> list[tuple[str | None, str]]:
    """One (gid, name) per tagged agent, in `names` order; the gid is the account that was tagged."""
    gid_of: dict[str, str] = {}
    for g in ask.mentions:
        if g in team:
            gid_of.setdefault(team[g], g)
    return [(gid_of.get(n), n) for n in names]


def _el_text(el: dict) -> str:
    return el.get("text") or (f"@{el['user_id']}" if el.get("type") == "user" else "")


def _cell_text(cell: dict) -> str:
    if cell["type"] == "raw_text":
        return cell["text"]
    return "".join(_el_text(el) for sec in cell.get("elements", []) for el in sec.get("elements", []))


def _pad(row: list[str], widths: list[int]) -> str:
    return "  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip()


def _code(lines: list[str]) -> dict:
    nl = chr(10)
    return _section("```" + nl + nl.join(lines) + nl + "```")


def monospace_fallback(payload: dict) -> dict:
    """Same message with every table block rendered as monospace code blocks (split to fit Slack's limits)."""
    blocks = []
    for b in payload["blocks"]:
        if b["type"] != "table":
            blocks.append(b)
            continue
        # Asana text: escape mrkdwn control chars and stop it from closing the code block.
        rows = [[escape(_cell_text(c)).replace("`", "'") for c in row] for row in b["rows"]]
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        lines = [_pad(rows[0], widths), "  ".join("-" * w for w in widths), *(_pad(r, widths) for r in rows[1:])]
        chunk: list[str] = []
        for line in lines:
            line = line[: BLOCK_TEXT_MAX - 10]
            if chunk and sum(len(x) + 1 for x in chunk) + len(line) + 8 > BLOCK_TEXT_MAX:
                blocks.append(_code(chunk))
                chunk = []
            chunk.append(line)
        blocks.append(_code(chunk))
    return {**payload, "blocks": blocks[:BLOCKS_MAX]}


BLOCKS_MAX = 50
TABLE_COLS_MAX = 20
CELL_TEXT_MAX = 1000


def payload_problems(payload: dict) -> list[str]:
    """Slack rules we know of that make chat.postMessage fail with invalid_blocks. Empty list = safe to send."""
    out = []
    blocks = payload.get("blocks") or []
    if not (payload.get("text") or "").strip():
        out.append("message text is empty")
    if len(blocks) > BLOCKS_MAX:
        out.append(f"{len(blocks)} blocks (max {BLOCKS_MAX})")
    for i, b in enumerate(blocks):
        if b["type"] == "section":
            text = b["text"]["text"]
            if not text.strip() or len(text) > BLOCK_TEXT_MAX:
                out.append(f"block {i}: section text length {len(text)}")
        if b["type"] != "table":
            continue
        rows, settings = b["rows"], b.get("column_settings") or []
        width = len(rows[0]) if rows else 0
        if not rows or len(rows) > TABLE_ROWS_MAX + 1:
            out.append(f"block {i}: {len(rows)} table rows (max {TABLE_ROWS_MAX + 1})")
        if width > TABLE_COLS_MAX or (settings and len(settings) != width):
            out.append(f"block {i}: {width} columns, {len(settings)} column settings")
        for r, row in enumerate(rows):
            if len(row) != width:
                out.append(f"block {i} row {r}: {len(row)} cells, header has {width}")
            for c, cell in enumerate(row):
                text = _cell_text(cell)
                if not text.strip() or len(text) > CELL_TEXT_MAX:
                    out.append(f"block {i} row {r} col {c}: cell text length {len(text.strip())}")
                if cell["type"] == "rich_text":
                    for sec in cell["elements"]:
                        for el in sec["elements"]:
                            if el.get("type") == "link" and not str(el.get("url", "")).startswith("http"):
                                out.append(f"block {i} row {r} col {c}: bad link url")
                            if el.get("type") == "user" and not re.fullmatch(r"[UW][A-Z0-9]+", str(el.get("user_id"))):
                                out.append(f"block {i} row {r} col {c}: bad user id")
    return out
