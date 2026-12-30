import calendar
import copy
import datetime
import re
import sys

from flask import request
from pylon.core.tools import log
from sqlalchemy import func, select
from tools import api_tools, auth, config as c, register_openapi, rpc_tools

PROMPT_LIB_MODE = "prompt_lib"

OPENAPI_TAG = "usage/usage"

SCOPE_PROJECT = "project"
SCOPE_USER = "user"

SCOPE_PARAM = {
    "name": "scope",
    "in": "query",
    "required": False,
    "schema": {"type": "string", "enum": [SCOPE_PROJECT, SCOPE_USER], "default": SCOPE_PROJECT},
    "description": (
        "Whose usage and limit to report. 'project' is the whole project against the "
        "project limit; 'user' is the caller's own usage in it against their member limit."
    ),
    "example": SCOPE_PROJECT,
}

PERIOD_PARAM = {
    "name": "period",
    "in": "query",
    "required": False,
    "schema": {"type": "string", "pattern": r"^\d{4}(0[1-9]|1[0-2])$"},
    "description": (
        "Month to report as YYYYMM, not in the future. Defaults to the current UTC month. "
        "Limits are always today's, also for a past month."
    ),
    "example": "202612",
}

# Amount fields stripped for members who may not see platform cost figures
AMOUNT_FIELDS = ("spend", "monthly_limit", "effective_limit", "remaining", "currency")

# Used when the runtime plugin cannot be reached; matches its own default
DEFAULT_WARNING_PCT = 80


def _strip_model_prefixes(model: str):
    """Model id as the configuration registry stores it.

    LiteLLM reports the resolved name, which carries a provider prefix and, for a
    shared model, the owning project id. Neither is part of the configured name.
    """
    without_provider = model.rsplit("/", 1)[-1]
    #
    return re.sub(r"^\d+_", "", without_provider)


def _cache_hit_rate(billable_input_tokens, cache_read_tokens, cache_creation_tokens):
    """Share of prompt tokens served from the cache, 0-100, or None with no prompt tokens (#7412).

    The denominator is every prompt token once: full-price input, cache reads and cache writes
    (written because they were not cached yet). billable_input_tokens has the cache removed in
    both provider conventions, so the rate can never pass 100%.
    """
    billable = int(billable_input_tokens or 0)
    reads = int(cache_read_tokens or 0)
    writes = int(cache_creation_tokens or 0)
    prompt_tokens = billable + reads + writes
    #
    return round(reads / prompt_tokens * 100, 2) if prompt_tokens else None


def _period_event_where(project_id: int, start, end, user_id=None):
    """WHERE clauses scoping usage_event to the budget window for Usage-page analytics."""
    from ...models.usage_event import UsageEvent  # pylint: disable=C0415
    from ...methods._counters import EVENT_TYPE_LLM  # pylint: disable=C0415
    #
    clauses = [
        UsageEvent.project_id == int(project_id),
        UsageEvent.ts >= start,
        UsageEvent.ts < end,
        UsageEvent.event_type == EVENT_TYPE_LLM,
        UsageEvent.budget_exempt.isnot(True),
    ]
    if user_id is not None:
        clauses.append(UsageEvent.user_id == int(user_id))
    return clauses



def _usage_top_agents(project_id: int, start, end, user_id=None, limit: int = 5, sort_by: str = "spend"):
    """Top N agents/pipelines by spend or runs for the period.

    type is "pipeline" when elitea_core says the application is one: usage_event always stores
    root_entity_type='application', pipelines included (#7413).
    """
    from ...models.usage_event import UsageEvent  # pylint: disable=C0415
    from ...methods._analytics import (  # pylint: disable=C0415
        AGENT_ROOT_TYPES, ENTITY_TYPE_EVALUATION, application_kind, application_meta, cost_usd,
        fetch_all, root_project_expr, run_name_expr,
    )
    #
    clauses = _period_event_where(project_id, start, end, user_id)
    agent_conditions = [
        *clauses,
        UsageEvent.root_entity_type.in_(AGENT_ROOT_TYPES),
        UsageEvent.root_entity_id.isnot(None),
        func.coalesce(UsageEvent.entity_type, "") != ENTITY_TYPE_EVALUATION,
    ]
    #
    order_col = (
        func.count(func.distinct(UsageEvent.run_id)).desc()
        if sort_by == "runs"
        else func.sum(func.coalesce(UsageEvent.cost_nano_usd, 0)).desc()
    )
    stmt = (
        select(
            UsageEvent.root_entity_type.label("type"),
            UsageEvent.root_entity_id.label("id"),
            root_project_expr().label("root_project_id"),
            run_name_expr().label("name"),
            func.count(func.distinct(UsageEvent.run_id)).label("runs"),
            func.sum(func.coalesce(UsageEvent.cost_nano_usd, 0)).label("cost_nano"),
        )
        .where(*agent_conditions)
        .group_by(UsageEvent.root_entity_type, UsageEvent.root_entity_id, root_project_expr())
        .order_by(order_col)
        .limit(limit)
    )
    #
    rows = fetch_all(stmt)
    applications = application_meta(
        project_id, refs=[(row["root_project_id"], row["id"]) for row in rows],
    )
    #
    return [
        {
            "type": application_kind(applications, row["root_project_id"], row["id"], row["type"]),
            "id": row["id"],
            "root_project_id": row["root_project_id"],
            "name": row["name"] or f"#{row['id']}",
            "runs": int(row["runs"] or 0),
            "spend": cost_usd(row["cost_nano"]),
        }
        for row in rows
    ]


def _usage_top_skills(project_id: int, start, end, user_id=None, limit: int = 5, sort_by: str = "spend"):
    """Top N skills by spend or runs for the period."""
    from ...models.usage_event import UsageEvent  # pylint: disable=C0415
    from ...methods._analytics import (  # pylint: disable=C0415
        ENTITY_TYPE_SKILL, cost_usd, fetch_all, root_project_expr, run_name_expr,
    )
    #
    clauses = _period_event_where(project_id, start, end, user_id)
    skill_conditions = [
        *clauses,
        UsageEvent.root_entity_type == ENTITY_TYPE_SKILL,
        UsageEvent.root_entity_id.isnot(None),
    ]
    #
    order_col = (
        func.count(func.distinct(UsageEvent.run_id)).desc()
        if sort_by == "runs"
        else func.sum(func.coalesce(UsageEvent.cost_nano_usd, 0)).desc()
    )
    stmt = (
        select(
            UsageEvent.root_entity_id.label("id"),
            root_project_expr().label("root_project_id"),
            run_name_expr().label("name"),
            func.count(func.distinct(UsageEvent.run_id)).label("uses"),
            func.sum(func.coalesce(UsageEvent.cost_nano_usd, 0)).label("cost_nano"),
        )
        .where(*skill_conditions)
        .group_by(UsageEvent.root_entity_id, root_project_expr())
        .order_by(order_col)
        .limit(limit)
    )
    #
    rows = fetch_all(stmt)
    #
    return [
        {
            "id": row["id"],
            "root_project_id": row["root_project_id"],
            "name": row["name"] or f"#{row['id']}",
            "uses": int(row["uses"] or 0),
            "spend": cost_usd(row["cost_nano"]),
        }
        for row in rows
    ]


def _available_periods(project_id: int, user_id=None):
    """YYYYMM strings for all months that have counter data, newest-first.

    Always includes the current month even if no spend has been recorded yet, so a new
    project always has something to show in the picker. Limited to 24 months.
    """
    from ...methods._counters import (  # pylint: disable=C0415
        ALL_MODELS_SENTINEL, PERIOD_MONTH, PROJECT_USER_SENTINEL,
    )
    from ...models.usage_counter import UsageCounter  # pylint: disable=C0415
    from ...methods._analytics import fetch_all  # pylint: disable=C0415
    #
    counter_user = int(user_id) if user_id is not None else PROJECT_USER_SENTINEL
    stmt = (
        select(UsageCounter.period_start)
        .where(
            UsageCounter.period_kind == PERIOD_MONTH,
            UsageCounter.project_id == int(project_id),
            UsageCounter.user_id == counter_user,
            UsageCounter.model_name == ALL_MODELS_SENTINEL,
        )
        .order_by(UsageCounter.period_start.desc())
        .limit(24)
    )
    rows = fetch_all(stmt)
    periods = [row["period_start"].strftime("%Y%m") for row in rows if row["period_start"]]
    current = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m")
    if current not in periods:
        periods.insert(0, current)
    return periods


def _usage_monthly_history(project_id: int, user_id=None, n_months: int = 4, anchor_period: str = None):
    """Last N completed months of spend before anchor_period, oldest-first.

    anchor_period defaults to the current month. Uses a single IN-query instead of N round-trips.
    """
    from ...methods._counters import (  # pylint: disable=C0415
        ALL_MODELS_SENTINEL, NANO, PERIOD_MONTH, PROJECT_USER_SENTINEL, period_start,
    )
    from ...models.usage_counter import UsageCounter  # pylint: disable=C0415
    from ...methods._analytics import fetch_all  # pylint: disable=C0415
    #
    if anchor_period:
        try:
            anchor_year, anchor_month = int(anchor_period[:4]), int(anchor_period[4:6])
        except (TypeError, ValueError, IndexError):
            anchor_period = None
    if not anchor_period:
        now = datetime.datetime.now(datetime.timezone.utc)
        anchor_year, anchor_month = now.year, now.month
    #
    months = []
    for delta in range(n_months, 0, -1):
        year = anchor_year + (anchor_month - delta - 1) // 12
        month = (anchor_month - delta - 1) % 12 + 1
        months.append((f"{year:04d}{month:02d}", period_start(
            datetime.date(year, month, 1), PERIOD_MONTH,
        )))
    #
    counter_user = int(user_id) if user_id is not None else PROJECT_USER_SENTINEL
    period_days = [pday for _, pday in months]
    #
    stmt = (
        select(
            UsageCounter.period_start,
            func.sum(UsageCounter.cost_nano_usd).label("cost_nano"),
        )
        .where(
            UsageCounter.period_kind == PERIOD_MONTH,
            UsageCounter.period_start.in_(period_days),
            UsageCounter.project_id == int(project_id),
            UsageCounter.user_id == counter_user,
            UsageCounter.model_name == ALL_MODELS_SENTINEL,
        )
        .group_by(UsageCounter.period_start)
    )
    rows = fetch_all(stmt)
    nano_by_day = {row["period_start"]: int(row["cost_nano"] or 0) for row in rows}
    #
    return [
        {"period": label, "spend": round(nano_by_day.get(pday, 0) / NANO, 9)}
        for label, pday in months
    ]


def _model_display_names(project_id: int):
    """Configured model labels for the usage-by-model table.

    The analytics lookup itself, so one model reads identically in both.
    Empty labels are a safe outcome: callers keep the raw model name.
    """
    from ...methods import _analytics as an  # pylint: disable=C0415
    #
    return an.model_labels(project_id)


def _attach_display_names(models: list, display_names: dict):
    """Add display_name to each usage row that resolves to a configured model.

    Tries the reported name first so an exact registration always wins, then the
    normalised form. Rows that resolve to nothing are left alone rather than given
    the raw id, so the client can fall back to its own formatting.
    """
    if not display_names:
        return models
    #
    for row in models:
        raw = row.get("model") or ""
        display = display_names.get(raw) or display_names.get(_strip_model_prefixes(raw))
        #
        if display:
            row["display_name"] = display
    #
    return models


def _period_reset(period: str):
    """Start of the next monthly period, when the budget tag rolls over."""
    try:
        year, month = int(period[:4]), int(period[4:6])
    except (TypeError, ValueError, IndexError):
        now = datetime.datetime.now(datetime.timezone.utc)
        year, month = now.year, now.month
    #
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    #
    return datetime.datetime(year, month, 1, tzinfo=datetime.timezone.utc).isoformat()


def _period_bounds(period: str):
    """First and last day of the period, so the UI can plot a full month."""
    try:
        year, month = int(period[:4]), int(period[4:6])
    except (TypeError, ValueError, IndexError):
        now = datetime.datetime.now(datetime.timezone.utc)
        year, month = now.year, now.month
    #
    last_day = calendar.monthrange(year, month)[1]
    #
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


def _is_personal_project(project_id: int, user_id: int):
    """True when this project is the caller's own personal project."""
    try:
        personal_id = rpc_tools.RpcMixin().rpc.timeout(5).projects_get_personal_project_id(
            user_id=user_id,
        )
    except Exception:  # pylint: disable=W0703
        return False
    #
    return personal_id is not None and int(personal_id) == int(project_id)


def _can_see_amounts(project_id: int, user_id: int, is_personal: bool):
    """Members see percentages only; project admins and personal-project owners see cost.

    A personal project's spend is the owner's own, and it is where token-based
    integrations land, so amounts are always shown there.
    """
    if is_personal:
        return True
    #
    try:
        return bool(rpc_tools.RpcMixin().rpc.timeout(5).admin_check_user_is_admin(
            project_id, user_id,
        ))
    except Exception:  # pylint: disable=W0703
        return False


def _redact(payload: dict):
    """Drop cost figures, keeping percentages and token counts."""
    for field in AMOUNT_FIELDS:
        payload.pop(field, None)
    #
    for row in payload.get("models") or []:
        row.pop("spend", None)
    #
    for row in payload.get("daily") or []:
        row.pop("spend", None)
        row.pop("by_model", None)
        row.pop("by_source", None)
    #
    for row in payload.get("tool_spend") or []:
        for field in AMOUNT_FIELDS:
            row.pop(field, None)
    for row in payload.get("by_source") or []:
        row.pop("spend", None)
    #
    for row in payload.get("top_agents") or []:
        row.pop("spend", None)
    #
    for row in payload.get("top_agents_by_runs") or []:
        row.pop("spend", None)
    #
    for row in payload.get("top_skills") or []:
        row.pop("spend", None)
    #
    for row in payload.get("top_skills_by_runs") or []:
        row.pop("spend", None)
    #
    for row in payload.get("monthly_history") or []:
        row.pop("spend", None)
    #
    token_mix = payload.get("token_mix") or {}
    for key in list(token_mix):
        if key.endswith("_cost"):
            token_mix.pop(key, None)
    #
    return payload


def _feature_row(feature: dict, spend: dict, scope: str):
    """One paid feature's Usage row; a failed spend read is marked, never shown as $0."""
    limit = feature.get("limit_usd")
    row = {
        "feature": feature["feature"],
        "label": feature.get("label") or feature["feature"],
        "effective_limit": limit,
        "limit_source": feature.get("limit_source", "unlimited"),
        "enabled": feature.get("enabled", True),
        "currency": "USD",
        "spend_available": bool(spend.get("available")),
    }
    if not row["spend_available"]:
        return row
    member = scope == SCOPE_USER
    spent = int(spend.get("member_spent_nano" if member else "project_spent_nano") or 0) / 1_000_000_000
    row.update({
        "spend": spent,
        "calls": int(spend.get("member_calls" if member else "project_calls") or 0),
        "remaining": None if limit is None else max(0.0, limit - spent),
        "percent_used": None if not limit else round(spent / limit * 100, 2),
    })
    return row


def _tool_spend(module, project_id: int, user_id: int, scope: str, period: str = None):
    """Paid tools (e.g. web search): limits from elitea_core, spend off usage's own counters."""
    member_id = user_id if scope == SCOPE_USER else None
    try:
        features = rpc_tools.RpcMixin().rpc.timeout(10).elitea_core_get_tool_spend_limits(
            project_id=project_id, user_id=member_id,
        ) or []
    except Exception:  # pylint: disable=W0703
        log.warning("usage: tool spend limits unavailable for project %s: %s", project_id, sys.exc_info()[1])
        return []
    # When a historical period is requested, pass a moment at its start so the counter
    # lookup reads that month's data rather than the current month.
    moment = None
    if period:
        from ...methods.reconcile import period_bounds as _pb  # pylint: disable=C0415
        moment = _pb(period)[0]
    return [
        _feature_row(feature, module.usage_read_feature_spend(project_id, member_id, feature["feature"], moment=moment), scope)
        for feature in features
    ]


def _warning_pct(scope: str, is_personal: bool):
    """Configured percent-of-limit at which this scope warns."""
    threshold_scope = "user" if scope == SCOPE_USER else (
        "personal_project" if is_personal else "project"
    )
    #
    try:
        return rpc_tools.RpcMixin().rpc.timeout(5).usage_get_warning_threshold(
            scope=threshold_scope,
        )
    except Exception:  # pylint: disable=W0703
        return DEFAULT_WARNING_PCT


def _member_default(rpc, project_id: int):
    """The project's member default, for the path where the resolver is unreachable."""
    try:
        budget = rpc.timeout(5).elitea_core_get_project_budget(project_id=project_id) or {}
        return budget.get("member_default_limit")
    except Exception:  # pylint: disable=W0703
        return None


def _usage_daily_breakdown(project_id: int, start, end, user_id=None):
    """Per-day spend and tokens split by model and source bucket.

    Runs two GROUP BY queries (day × model, day × source) and returns a flat list
    of breakdown rows that _attach_daily_breakdown folds into the daily array.
    """
    from ...models.usage_event import UsageEvent  # pylint: disable=C0415
    from ...methods._analytics import (  # pylint: disable=C0415
        cost_usd, fetch_all, pipeline_root_refs, source_bucket_expr, total_tokens_expr,
    )
    #
    clauses = _period_event_where(project_id, start, end, user_id)
    day = func.date_trunc("day", UsageEvent.ts)
    source = source_bucket_expr(pipeline_root_refs(project_id, clauses))
    breakdown = []
    for dimension, column in (
        ("model", func.coalesce(UsageEvent.model_name, "")),
        ("source", source),
    ):
        stmt = (
            select(
                day.label("day"),
                column.label("key"),
                func.sum(func.coalesce(UsageEvent.cost_nano_usd, 0)).label("cost_nano"),
                func.sum(total_tokens_expr()).label("tokens"),
            )
            .where(*clauses)
            .group_by(day, column)
        )
        breakdown.extend(
            {
                "date": row["day"].date().isoformat(),
                "dimension": dimension,
                "key": row["key"],
                "spend": cost_usd(row["cost_nano"]),
                "total_tokens": int(row["tokens"] or 0),
            }
            for row in fetch_all(stmt)
        )
    return breakdown


def _attach_daily_breakdown(daily: list, breakdown: list):
    """Fold breakdown rows into each daily entry as by_<dimension> spend/token dicts."""
    for day_row in daily:
        day_row["by_model"] = {}
        day_row["by_model_tokens"] = {}
        day_row["by_source"] = {}
        day_row["by_source_tokens"] = {}
    #
    rows_by_date = {day_row["date"]: day_row for day_row in daily}
    for row in breakdown:
        day_row = rows_by_date.get(row["date"])
        if day_row is None:
            continue
        dim = row["dimension"]
        day_row[f"by_{dim}"][row["key"]] = row["spend"]
        day_row[f"by_{dim}_tokens"][row["key"]] = row["total_tokens"]
    return daily


def _is_current_period(period, now=None):
    """True for this UTC month; no period means the current one."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    #
    return not period or str(period) == f"{now:%Y%m}"


def _limit_source(budget, limit):
    """Where the applied limit comes from; a temporary budget counts as set for this project."""
    if limit is None:
        return "unlimited"
    #
    # An exempt row's stored limit does not apply, so it must not read as explicit
    is_set = budget.get("monthly_limit") is not None or budget.get("temporary_limit") == limit
    #
    return "explicit" if is_set and budget.get("enabled", True) else "default"


def _usage_state(project_id: int, user_id: int, scope: str, is_personal: bool, period: str = None):
    """Budget state plus the per-model and per-day breakdown for one scope."""
    rpc = rpc_tools.RpcMixin().rpc
    #
    if scope == SCOPE_USER:
        budget = rpc.timeout(5).elitea_core_get_user_budget(
            project_id=project_id, user_id=user_id,
        ) or {}
        #
        try:
            # RPC serialization can stringify the key; a missed hit reads as unlimited
            limits = rpc.timeout(10).elitea_core_get_effective_member_limits(
                project_id=project_id, user_ids=[user_id],
            ) or {}
            limit = limits.get(user_id, limits.get(str(user_id)))
        except Exception:  # pylint: disable=W0703
            stored = budget.get("monthly_limit") if budget.get("enabled", True) else None
            limit = stored if stored is not None else _member_default(rpc, project_id)
        #
        try:
            detail = rpc.timeout(30).usage_get_user_usage_detail(
                project_id=project_id, user_id=user_id, period=period,
            ) or {}
        except Exception:  # pylint: disable=W0703
            log.warning("usage: user detail unavailable for project %s user %s: %s",
                        project_id, user_id, sys.exc_info()[1])
            detail = {}
    else:
        budget = rpc.timeout(5).elitea_core_get_project_budget(project_id=project_id) or {}
        #
        try:
            # A temporary budget is for this month only, so a past month is not measured against it
            limit = rpc.timeout(5).elitea_core_get_effective_project_limit(
                project_id=project_id, include_temporary=_is_current_period(period),
            )
        except Exception:  # pylint: disable=W0703
            limit = budget.get("monthly_limit") if budget.get("enabled", True) else None
        #
        try:
            detail = rpc.timeout(30).usage_get_project_usage_detail(
                project_id=project_id, period=period,
            ) or {}
        except Exception:  # pylint: disable=W0703
            log.warning("usage: project detail unavailable for project %s: %s",
                        project_id, sys.exc_info()[1])
            detail = {}
    #
    spent = float(detail.get("spend", 0) or 0)
    period = detail.get("period") or f"{datetime.datetime.now(datetime.timezone.utc):%Y%m}"
    period_start, period_end = _period_bounds(period)
    #
    from ...methods.reconcile import period_bounds as _event_period_bounds  # pylint: disable=C0415
    ev_start, ev_end = _event_period_bounds(period)
    uid_for_query = user_id if scope == SCOPE_USER else None
    #
    # New analytics fields — each query degrades gracefully on exception
    try:
        top_agents = _usage_top_agents(project_id, ev_start, ev_end, uid_for_query, sort_by="spend")
    except Exception:  # pylint: disable=W0703
        log.warning("usage: top_agents unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
        top_agents = []
    #
    try:
        top_agents_by_runs = _usage_top_agents(project_id, ev_start, ev_end, uid_for_query, sort_by="runs")
    except Exception:  # pylint: disable=W0703
        log.warning("usage: top_agents_by_runs unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
        top_agents_by_runs = []
    #
    try:
        top_skills = _usage_top_skills(project_id, ev_start, ev_end, uid_for_query, sort_by="spend")
    except Exception:  # pylint: disable=W0703
        log.warning("usage: top_skills unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
        top_skills = []
    #
    try:
        top_skills_by_runs = _usage_top_skills(project_id, ev_start, ev_end, uid_for_query, sort_by="runs")
    except Exception:  # pylint: disable=W0703
        log.warning("usage: top_skills_by_runs unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
        top_skills_by_runs = []
    #
    try:
        monthly_history = _usage_monthly_history(
            project_id, uid_for_query, anchor_period=period,
        )
    except Exception:  # pylint: disable=W0703
        log.warning("usage: monthly_history unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
        monthly_history = []
    #
    try:
        available_periods = _available_periods(project_id, uid_for_query)
    except Exception:  # pylint: disable=W0703
        log.warning("usage: available_periods unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
        available_periods = []
    #
    # Token counts from event detail
    input_tokens = int(detail.get("input_tokens", 0) or 0)
    output_tokens = int(detail.get("output_tokens", 0) or 0)
    cache_read_tokens = int(detail.get("cache_read_tokens", 0) or 0)
    cache_creation_tokens = int(detail.get("cache_creation_tokens", 0) or 0)
    #
    # Per-component costs: stored per event, so they are exact regardless of token-type prices.
    # detail may carry these when usage_event_detail is updated to include cost_split_sums();
    # until then they are absent and fall back to 0.
    token_mix = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cache_read_tokens,
        "input_tokens_cost": detail.get("input_cost", 0) or 0,
        "output_tokens_cost": detail.get("output_cost", 0) or 0,
        "cached_tokens_cost": detail.get("cache_read_cost", 0) or 0,
    }
    cache_hit_rate = _cache_hit_rate(
        detail.get("billable_input_tokens"), cache_read_tokens, cache_creation_tokens,
    )
    #
    # by_source comes from usage_event_detail (via spend.py) and is already in detail
    by_source = detail.get("by_source") or []
    #
    # Per-day model and source breakdown — attach in-place to each daily row
    daily = detail.get("daily") or []
    try:
        breakdown = _usage_daily_breakdown(project_id, ev_start, ev_end, uid_for_query)
        _attach_daily_breakdown(daily, breakdown)
    except Exception:  # pylint: disable=W0702
        log.warning("usage: daily breakdown unavailable for project %s: %s",
                    project_id, sys.exc_info()[1])
    #
    return {
        "project_id": project_id,
        "user_id": user_id if scope == SCOPE_USER else None,
        "scope": scope,
        "monthly_limit": budget.get("monthly_limit"),
        "effective_limit": limit,
        "limit_source": _limit_source(budget, limit),
        "currency": budget.get("currency", "USD"),
        "spend": spent,
        "remaining": None if limit is None else max(0.0, limit - spent),
        "percent_used": None if not limit else round(spent / limit * 100, 2),
        "warning_pct": _warning_pct(scope, is_personal),
        "total_tokens": detail.get("total_tokens", 0),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_creation_tokens": cache_creation_tokens,
        "api_requests": detail.get("api_requests", 0),
        "models": _attach_display_names(
            detail.get("models") or [], _model_display_names(project_id),
        ),
        "daily": daily,
        "period": period,
        "period_start": period_start,
        "period_end": period_end,
        "resets_at": _period_reset(period),
        "spend_available": detail.get("available", False),
        # New v2 fields
        "by_source": by_source,
        "top_agents": top_agents,
        "top_agents_by_runs": top_agents_by_runs,
        "top_skills": top_skills,
        "top_skills_by_runs": top_skills_by_runs,
        "token_mix": token_mix,
        "cache_hit_rate": cache_hit_rate,
        "monthly_history": monthly_history,
        "available_periods": available_periods,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def _field(kind, description, **extra):
    return {"type": kind, "description": description, **extra}


_NULLABLE_NUMBER = ["number", "null"]

USAGE_PROPERTIES = {
    "project_id": _field("integer", "Project reported on."),
    "user_id": _field(["integer", "null"], "The caller for scope=user, null for scope=project."),
    "scope": _field("string", "Scope reported on.", enum=[SCOPE_PROJECT, SCOPE_USER]),
    "monthly_limit": _field(
        _NULLABLE_NUMBER,
        "Limit stored for this project or member, in USD. Use effective_limit to compare with "
        "spend. Absent when can_see_amounts is false.",
    ),
    "effective_limit": _field(
        _NULLABLE_NUMBER,
        "Limit that applies, in USD, defaults included; null when unlimited. Absent when "
        "can_see_amounts is false.",
    ),
    "limit_source": _field(
        "string", "Where effective_limit comes from.", enum=["explicit", "default", "unlimited"],
    ),
    "currency": _field("string", "Absent when can_see_amounts is false."),
    "spend": _field(
        "number", "Spend in the period, in USD. Absent when can_see_amounts is false.",
    ),
    "remaining": _field(
        _NULLABLE_NUMBER,
        "effective_limit minus spend, never below 0; null when unlimited. Absent when "
        "can_see_amounts is false.",
    ),
    "percent_used": _field(
        _NULLABLE_NUMBER,
        "Spend as a percentage of effective_limit, can exceed 100; null when there is no limit "
        "or it is 0.",
    ),
    "warning_pct": _field("number", "percent_used from which the platform warns, when it enforces budgets."),
    "spend_available": _field(
        "boolean", "False when usage could not be read: zeros are then not real values.",
    ),
    "can_see_amounts": _field("boolean", "Whether the caller receives USD amounts."),
    "period": _field("string", "Month reported, YYYYMM."),
    "period_start": _field("string", "First day of the period.", format="date"),
    "period_end": _field("string", "Last day of the period.", format="date"),
    "resets_at": _field("string", "When the next period starts, UTC.", format="date-time"),
    "generated_at": _field("string", "When this response was built, UTC.", format="date-time"),
    "total_tokens": _field("integer", "Tokens used in the period."),
    "input_tokens": _field("integer", "Input tokens."),
    "output_tokens": _field("integer", "Output tokens."),
    "cache_read_tokens": _field("integer", "Tokens read from the prompt cache."),
    "cache_creation_tokens": _field("integer", "Tokens written to the prompt cache."),
    "cache_hit_rate": _field(
        _NULLABLE_NUMBER, "Percentage of prompt tokens read from the cache; null without any.",
    ),
    "api_requests": _field("integer", "Model calls in the period."),
    "token_mix": _field("object", "Tokens and cost by token type."),
    "models": _field("array", "Usage per model.", items={"type": "object"}),
    "daily": _field("array", "Usage per day.", items={"type": "object"}),
    "by_source": _field(
        "array", "Usage per source; direct API calls are 'external'.", items={"type": "object"},
    ),
    "top_agents": _field("array", "Agents and pipelines by spend.", items={"type": "object"}),
    "top_agents_by_runs": _field(
        "array", "Agents and pipelines by runs.", items={"type": "object"},
    ),
    "top_skills": _field("array", "Skills by spend.", items={"type": "object"}),
    "top_skills_by_runs": _field("array", "Skills by runs.", items={"type": "object"}),
    "monthly_history": _field(
        "array", "Spend of the months before the period.", items={"type": "object"},
    ),
    "available_periods": _field(
        "array", "Months with data, newest first.", items={"type": "string"},
    ),
    "tool_spend": _field(
        "array", "Paid tools with their own limits, not part of spend.", items={"type": "object"},
    ),
}

USAGE_SCHEMA = {
    "type": "object",
    "properties": USAGE_PROPERTIES,
    "required": [name for name in USAGE_PROPERTIES if name not in AMOUNT_FIELDS],
}

USAGE_EXAMPLE = {
    "project_id": 1,
    "user_id": None,
    "scope": SCOPE_PROJECT,
    "monthly_limit": 100.0,
    "effective_limit": 100.0,
    "limit_source": "explicit",
    "currency": "USD",
    "spend": 42.5,
    "remaining": 57.5,
    "percent_used": 42.5,
    "warning_pct": 80,
    "spend_available": True,
    "can_see_amounts": True,
    "period": "202612",
    "period_start": "2026-12-01",
    "period_end": "2026-12-31",
    "resets_at": "2027-01-01T00:00:00+00:00",
    "generated_at": "2026-12-15T10:00:00+00:00",
    "total_tokens": 1200000,
    "input_tokens": 1000000,
    "output_tokens": 200000,
    "cache_read_tokens": 0,
    "cache_creation_tokens": 0,
    "cache_hit_rate": 0.0,
    "api_requests": 120,
    "token_mix": {
        "input_tokens": 1000000,
        "output_tokens": 200000,
        "cached_tokens": 0,
        "input_tokens_cost": 30.0,
        "output_tokens_cost": 12.5,
        "cached_tokens_cost": 0.0,
    },
    "models": [
        {"model": "example-model", "spend": 42.5, "total_tokens": 1200000, "api_requests": 120},
    ],
    "daily": [
        {
            "date": "2026-12-14",
            "spend": 42.5,
            "total_tokens": 1200000,
            "api_requests": 120,
            "by_model": {"example-model": 42.5},
            "by_model_tokens": {"example-model": 1200000},
            "by_source": {"external": 42.5},
            "by_source_tokens": {"external": 1200000},
        },
    ],
    "by_source": [{"source": "external", "spend": 42.5, "total_tokens": 1200000}],
    "top_agents": [],
    "top_agents_by_runs": [],
    "top_skills": [],
    "top_skills_by_runs": [],
    "monthly_history": [{"period": "202611", "spend": 61.2}],
    "available_periods": ["202612", "202611"],
    "tool_spend": [],
}

# Built by the redaction itself, so the documented member response cannot drift from the real one
USAGE_EXAMPLE_REDACTED = {**_redact(copy.deepcopy(USAGE_EXAMPLE)), "can_see_amounts": False}


class PromptLibAPI(api_tools.APIModeHandler):
    """A project member reads usage for the project or for themselves."""

    @register_openapi(
        name="Get Project Usage",
        description=(
            "Spend against the monthly budget for a project or for the caller, with the "
            "breakdown behind Settings -> Usage. Only calls to platform-shared models count; "
            "models configured with a project's own credentials do not.\n\n"
            "Authenticate with a Bearer personal access token. The project is taken from the "
            "path, so no X-Project-Id header is needed.\n\n"
            "A project limit and a member limit can both apply. Where the deployment enforces "
            "budgets, a model call is refused with 429 when either is reached; otherwise limits "
            "are informational, and with usage metering off no new spend is recorded. "
            "scope=project reads the project limit (error code "
            "project_budget_exceeded), scope=user the caller's member limit "
            "(member_budget_exceeded); check both to know what is left. A personal project has "
            "only the project limit.\n\n"
            "USD amounts are returned to project admins and to the owner of a personal project. "
            "Other members get the same response without them and with can_see_amounts set to "
            "false; percent_used and token counts are always present.\n\n"
            "The response is an aggregation over the whole period: when polling, cache it for "
            "at least 60 seconds."
        ),
        tags=[OPENAPI_TAG],
        parameters=[
            {
                "name": "project_id",
                "in": "path",
                "required": True,
                "schema": {"type": "integer"},
                "description": "Project to report on.",
                "example": 1,
            },
            SCOPE_PARAM,
            PERIOD_PARAM,
        ],
        responses={
            "200": {
                "description": "Usage and budget state for the requested scope.",
                "content": {
                    "application/json": {
                        "schema": USAGE_SCHEMA,
                        "examples": {
                            "with_amounts": {
                                "summary": "Project admin or personal project owner",
                                "value": USAGE_EXAMPLE,
                            },
                            "without_amounts": {
                                "summary": "Other project members",
                                "value": USAGE_EXAMPLE_REDACTED,
                            },
                        },
                    },
                },
            },
            "400": {"description": "Unknown scope, or period is malformed or in the future."},
            "401": {
                "description": (
                    "Invalid or expired token. A request without an Authorization header is "
                    "redirected to the login page instead."
                ),
            },
            "403": {"description": "No access to this project, or the project is suspended."},
        },
        available_to_users=True,
    )
    @auth.decorators.check_api(
        {
            "permissions": ["models.project_context.view"],
            "recommended_roles": {
                c.DEFAULT_MODE: {"admin": True, "editor": True, "viewer": True},
            },
        }
    )
    @api_tools.endpoint_metrics
    def get(self, project_id: int, **kwargs):
        user_id = auth.current_user().get("id")
        #
        scope = request.args.get("scope", SCOPE_PROJECT)
        #
        if scope not in (SCOPE_PROJECT, SCOPE_USER):
            return {"error": "scope must be 'project' or 'user'"}, 400
        #
        period = request.args.get("period") or None
        if period:
            if not re.match(r"^\d{6}$", period):
                return {"error": "period must be in YYYYMM format"}, 400
            month = int(period[4:6])
            if not 1 <= month <= 12:
                return {"error": "period month must be 01–12"}, 400
            current = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m")
            if period > current:
                return {"error": "period must not be in the future"}, 400
        #
        is_personal = _is_personal_project(project_id, user_id)
        #
        payload = _usage_state(project_id, user_id, scope, is_personal, period=period)
        payload["tool_spend"] = _tool_spend(self.module, project_id, user_id, scope, period=period)
        #
        visible = _can_see_amounts(project_id, user_id, is_personal)
        payload["can_see_amounts"] = visible
        #
        return (payload if visible else _redact(payload)), 200


class API(api_tools.APIBase):
    url_params = api_tools.with_modes(
        [
            "<int:project_id>/usage",
        ]
    )

    mode_handlers = {
        PROMPT_LIB_MODE: PromptLibAPI,
    }
