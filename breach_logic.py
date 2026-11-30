"""
Determines breach status (OK / About to Breach / Breached) for a Jira issue
based on that category's configured breach field and thresholds.
"""

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil import parser as date_parser

import config

import jira_client


STATUS_OK = "OK"
STATUS_WARNING = "About to Breach"
STATUS_BREACHED = "Breached"
STATUS_UNKNOWN = "Unknown (no due date set)"


def _parse_datetime(value):
    if not value:
        return None
    try:
        dt = date_parser.parse(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


JIRA_TZ = ZoneInfo(config.JIRA_TIMEZONE)


def jira_now():
    """Current time in the Jira timezone (not the PC clock's)."""
    return datetime.now(JIRA_TZ)


def to_jira_time(dt):
    """A PC-local time (naive) or any aware time, in the Jira timezone."""
    return (dt if dt.tzinfo else dt.astimezone()).astimezone(JIRA_TZ)


def jira_time_label():
    """e.g. "Jira time · America/New_York (EDT)" -- the zone the report uses."""
    return f"Jira time · {config.JIRA_TIMEZONE} ({jira_now():%Z})"


def format_due_datetime(dt):
    """Formats a due/resolved datetime in whatever timezone Jira reported it
    in (the authenticating account's Jira profile timezone) -- no conversion
    to UTC or the local machine's timezone -- with that offset shown explicitly
    so it's never ambiguous which timezone the time is in."""
    if dt is None:
        return "N/A"
    offset = dt.strftime("%z")
    if offset:
        return f"{dt.strftime('%Y-%m-%d %H:%M')} (UTC{offset[:3]}:{offset[3:]})"
    return dt.strftime("%Y-%m-%d %H:%M")


def _extract_option_value(raw):
    """Jira option-type fields come back as {"value": "..."} (or {"name": ...});
    plain text fields come back as a bare string."""
    if isinstance(raw, dict):
        return raw.get("value") or raw.get("name")
    return raw


JIRA_SLA_FIELD = "customfield_10031"  # Jira's "Time to resolution" SLA (Jira Service Management)
ESCALATION_PATH_FIELD = "customfield_10883"
SLA_EXCLUDED_ESCALATION_PATHS = {"network", "a2p"}  # exact path names
SLA_EXCLUDED_ESCALATION_TEXT = ("salesforce l3",)  # any path containing this text
SLA_EXCLUDED_ARIA_PATH = "aria"  # excluded only when a linked ticket is an ARI-n ticket
SLA_EXCLUDED_LINK_PREFIX = "ari-"


def linked_keys(fields):
    """Keys of every issue linked to a Jira issue (either direction)."""
    keys = []
    for link in fields.get("issuelinks") or []:
        other = link.get("outwardIssue") or link.get("inwardIssue")
        if other and other.get("key"):
            keys.append(other["key"])
    return keys


WEARABLE_PATTERN = re.compile(r"\b(wearables?|watch(es|ed|ing)?)\b", re.IGNORECASE)


def _adf_text(node):
    """Plain text of a Jira rich-text (ADF) value, or of a plain string."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return " ".join(_adf_text(n) for n in node)
    if isinstance(node, dict):
        children = " ".join(_adf_text(c) for c in node.get("content") or [])
        return " ".join(p for p in (node.get("text", ""), children) if p)
    return str(node)


def ticket_text(fields):
    """Summary and description of a Jira issue as plain text."""
    return f"{fields.get('summary') or ''} {_adf_text(fields.get('description'))}"


def is_excluded_open_breached(status, escalation_path, linked=(), text=""):
    """Tickets (open or resolved, live or historical) are left out of the SLA counts, SLA % and
    Excel / Teams reports, whatever their status, when: the escalation path is Network or A2P, or
    contains "Salesforce L3"; or it is "Aria" with a linked ARI- ticket (`linked` = linked keys);
    or the summary / description mentions a wearable or watch (`text`, see ticket_text)."""
    if WEARABLE_PATTERN.search(text or ""):
        return True
    path = str(escalation_path or "").strip().lower()
    if any(needle in path for needle in SLA_EXCLUDED_ESCALATION_TEXT):
        return True
    if path == SLA_EXCLUDED_ARIA_PATH and any(str(k).lower().startswith(SLA_EXCLUDED_LINK_PREFIX) for k in linked):
        return True
    return path in SLA_EXCLUDED_ESCALATION_PATHS


def _sla_cycle(issue):
    """(cycle, ended) from Jira's own SLA, or None. ended=True for a finished cycle
    (resolved ticket), False for the cycle still running (open ticket)."""
    raw = jira_client.get_field_value(issue, JIRA_SLA_FIELD)
    if not isinstance(raw, dict):
        return None
    if raw.get("ongoingCycle"):
        return raw["ongoingCycle"], False
    completed = raw.get("completedCycles") or []
    if completed:
        return completed[-1], True
    return None


def _remaining_ms(cycle, ended):
    """Time left on Jira's SLA in milliseconds (negative = past the goal).
    Jira's remainingTime = goal - elapsed, so pauses are already taken out."""
    goal = (cycle.get("goalDuration") or {}).get("millis")
    elapsed = (cycle.get("elapsedTime") or {}).get("millis")
    if not ended and cycle.get("paused") and goal is not None and elapsed is not None:
        # Clock stopped (e.g. waiting for customer): the time left is frozen at goal - elapsed.
        return goal - elapsed
    remaining = (cycle.get("remainingTime") or {}).get("millis")
    if remaining is None and not ended:
        breach_dt = _parse_datetime((cycle.get("breachTime") or {}).get("jira"))
        if breach_dt is not None:
            remaining = (breach_dt - datetime.now(timezone.utc)).total_seconds() * 1000
    return remaining


def _resolved_open_cycle_remaining_ms(cycle, resolved_dt):
    """Remaining SLA time (ms) as it stood when the ticket was resolved, for a resolved
    ticket whose Jira cycle is still running. A paused cycle stopped at its elapsed
    value. An un-paused cycle is assumed to have run on since resolution, so the time
    after resolution is taken back off. Returns None if the numbers are missing."""
    goal = (cycle.get("goalDuration") or {}).get("millis")
    elapsed = (cycle.get("elapsedTime") or {}).get("millis")
    if goal is None or elapsed is None:
        return _remaining_ms(cycle, False)
    if not cycle.get("paused") and resolved_dt is not None:
        since = (datetime.now(timezone.utc) - resolved_dt).total_seconds() * 1000
        elapsed = max(0, elapsed - max(0, since))
    return goal - elapsed


def evaluate(issue: dict, category_config: dict):
    """
    Returns a dict: {status, due_date, hours_remaining, severity} for one issue.
    hours_remaining is negative if the deadline has already passed.
    """
    breach_type = category_config["breach_type"]
    severity = None

    if breach_type == "sla_from_created":
        created_raw = jira_client.get_field_value(issue, "created")
        created_dt = _parse_datetime(created_raw)

        severity_raw = jira_client.get_field_value(issue, category_config["severity_field"])
        severity = _extract_option_value(severity_raw)
        sla_minutes = category_config.get("sla_minutes", {}).get(severity)

        if created_dt is not None and sla_minutes is not None:
            due_dt = created_dt + timedelta(minutes=sla_minutes)
        else:
            due_dt = None
    elif breach_type == "date_field":
        raw_value = jira_client.get_field_value(issue, category_config["breach_field"])
        due_dt = _parse_datetime(raw_value)
    elif breach_type == "sla":
        # Placeholder: if you switch a category to breach_type "sla", wire
        # this up to the Jira Service Management SLA endpoint:
        #   GET /rest/servicedeskapi/request/{issueKey}/sla
        # and pull ongoingCycle.remainingTime.millis from the response.
        due_dt = None
    else:
        due_dt = None

    if breach_type == "sla_from_created":
        cycle = _sla_cycle(issue)
        if cycle and not cycle[1]:
            remaining = _remaining_ms(*cycle)
            if remaining is not None:
                hours = remaining / 3600000.0
                if hours < 0:
                    status = STATUS_BREACHED
                elif hours <= category_config["warn_hours"]:
                    status = STATUS_WARNING
                else:
                    status = STATUS_OK
                if cycle[0].get("paused"):
                    # Jira's breach time is stale while the clock is stopped; project from now.
                    due_dt = datetime.now(timezone.utc) + timedelta(milliseconds=remaining)
                else:
                    due_dt = _parse_datetime((cycle[0].get("breachTime") or {}).get("jira"))
                return {"status": status, "due_date": due_dt, "hours_remaining": round(hours, 1),
                        "severity": severity}

    if due_dt is None:
        return {"status": STATUS_UNKNOWN, "due_date": None, "hours_remaining": None, "severity": severity}

    now = datetime.now(timezone.utc)
    delta_hours = (due_dt - now).total_seconds() / 3600.0

    if delta_hours < 0:
        status = STATUS_BREACHED
    elif delta_hours <= category_config["warn_hours"]:
        status = STATUS_WARNING
    else:
        status = STATUS_OK

    return {"status": status, "due_date": due_dt, "hours_remaining": round(delta_hours, 1), "severity": severity}


def evaluate_resolution(issue: dict, category_config: dict):
    """
    For an already-resolved issue, checks whether its resolution date fell
    within the configured SLA (created + sla_minutes[severity]).
    Returns a dict: {status, due_date, resolved_date, severity}.
    status is STATUS_OK ("resolved within SLA"), STATUS_BREACHED, or
    STATUS_UNKNOWN if the SLA or resolution date couldn't be determined.
    """
    created_raw = jira_client.get_field_value(issue, "created")
    created_dt = _parse_datetime(created_raw)

    severity_raw = jira_client.get_field_value(issue, category_config["severity_field"])
    severity = _extract_option_value(severity_raw)
    sla_minutes = category_config.get("sla_minutes", {}).get(severity)

    resolved_raw = jira_client.get_field_value(issue, "resolutiondate")
    resolved_dt = _parse_datetime(resolved_raw)

    # Jira keeps the SLA cycle open (paused) when a resolved ticket is reopened and
    # closed again, so a running cycle is still the answer: its remaining time says
    # whether the time already spent was within the goal.
    cycle = _sla_cycle(issue)
    if cycle and not cycle[1]:
        remaining = _resolved_open_cycle_remaining_ms(cycle[0], resolved_dt)
        if remaining is not None:
            status = STATUS_OK if remaining >= 0 else STATUS_BREACHED
            due_dt = created_dt + timedelta(minutes=sla_minutes) if created_dt and sla_minutes else None
            return {"status": status, "due_date": due_dt, "resolved_date": resolved_dt, "severity": severity}

    if cycle and cycle[1]:
        remaining = _remaining_ms(*cycle)
        if remaining is not None:
            status = STATUS_OK if remaining >= 0 else STATUS_BREACHED
            due_dt = created_dt + timedelta(minutes=sla_minutes) if created_dt and sla_minutes else None
            return {"status": status, "due_date": due_dt, "resolved_date": resolved_dt, "severity": severity}

    if created_dt is None or sla_minutes is None or resolved_dt is None:
        return {"status": STATUS_UNKNOWN, "due_date": None, "resolved_date": resolved_dt, "severity": severity}

    due_dt = created_dt + timedelta(minutes=sla_minutes)
    status = STATUS_OK if resolved_dt <= due_dt else STATUS_BREACHED
    return {"status": status, "due_date": due_dt, "resolved_date": resolved_dt, "severity": severity}
