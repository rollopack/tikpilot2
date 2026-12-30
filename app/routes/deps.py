"""
Shared route dependencies: templates, Jinja2 filters, and helper functions.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from markupsafe import Markup, escape

from .. import i18n
from ..config import BASE_DIR
from ..database import query_one
from ..inventory import poe_state

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# The extension wraps source-language template text in `_()` automatically.
# Register it here, before any template is compiled.
templates.env.add_extension(i18n.TranslateExtension)
i18n.load_catalogs()


# ------------------------------------------------------------------- filters
def dt_local(value: str | None) -> str:
    """Format a UTC database timestamp as local date and time."""
    if not value:
        return "—"
    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return str(value)
    return dt.astimezone().strftime("%d/%m/%Y %H:%M:%S")


@pass_context
def dt_short(ctx: Any, value: str | None) -> str:
    """Format a local date and time without seconds."""
    if not value:
        return "—"
    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return str(value)
    local = dt.astimezone()
    lang = ctx.get("lang", i18n.SOURCE_LANG)
    if local.date() == datetime.now().astimezone().date():
        return i18n.translate("today %(p0)s", lang, p0=local.strftime("%H:%M"))
    return local.strftime("%d/%m/%Y %H:%M")


def log_time(value: str | None) -> str:
    """
    Format a log timestamp with seconds, and include the date when not today.

    Router events can arrive within the same minute, so seconds are needed
    to determine their order. Omitting today's date avoids repeating the
    same value in every row.
    """
    if not value:
        return ""
    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return str(value)
    local = dt.astimezone()
    if local.date() == datetime.now().astimezone().date():
        return local.strftime("%H:%M:%S")
    return local.strftime("%d/%m/%Y %H:%M:%S")


@pass_context
def human_size(ctx: Any, value: Any) -> str:
    """Format a byte count as KiB, MiB, or a larger unit."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    lang = ctx.get("lang", i18n.SOURCE_LANG)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if num < 1024:
            return f"{num:.1f} {i18n.translate(unit, lang)}"
        num /= 1024
    return f"{num:.1f} {i18n.translate('TiB', lang)}"


@pass_context
def since(ctx: Any, value: str | None) -> str:
    """Format the time elapsed since a database timestamp."""
    if not value:
        return "—"
    try:
        moment = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return "—"
    seconds = int((datetime.now(timezone.utc) - moment).total_seconds())
    return _duration(seconds, ctx.get("lang", i18n.SOURCE_LANG))


def _duration(seconds: Any, lang: str = i18n.SOURCE_LANG) -> str:
    """
    Format seconds as a readable duration.

    Unit abbreviations are translated separately (for example, "d", "h",
    "min", and "s" in English), so templates must not concatenate them.
    """
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        return "—"

    def unit(text: str) -> str:
        return i18n.translate(text, lang)

    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} {unit('d')} {hours} {unit('h')}"
    if hours:
        return f"{hours} {unit('h')} {minutes} {unit('min')}"
    if minutes:
        return f"{minutes} {unit('min')}"
    return f"{sec} {unit('s')}"


@pass_context
def duration(ctx: Any, seconds: Any) -> str:
    """Format a duration using the current page language."""
    return _duration(seconds, ctx.get("lang", i18n.SOURCE_LANG))


def sort_version(value: Any) -> int:
    """
    Build a numeric sort key for a RouterOS version.

    Text sorting puts "7.9" after "7.21". Convert the parts into one number:
    7.21.5 → 7·10⁶ + 21·10³ + 5.
    """
    from ..mikrotik import parse_version

    parts = (parse_version(value) + (0, 0, 0))[:3]
    return parts[0] * 1_000_000 + parts[1] * 1_000 + parts[2]


def uptime_seconds(value: Any) -> int:
    """
    Convert RouterOS uptime (for example, "3w2d10:15:42") to seconds.
    """
    text = str(value or "").strip()
    if not text:
        return 0

    total = 0
    units = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    for number, unit in re.findall(r"(\d+)([wdhms])", text):
        total += int(number) * units[unit]

    # RouterOS may encode the remainder as hours, minutes, and seconds.
    clock = re.search(r"(\d+):(\d+):(\d+)$", text)
    if clock:
        h, m, s = (int(g) for g in clock.groups())
        total += h * 3600 + m * 60 + s
    return total


def _uptime_unit(count: int, singular: str, plural: str, lang: str) -> str:
    unit = i18n.plural(count, (singular, plural), lang)
    return f"{count} {unit}"


def _join_uptime_parts(parts: list[str], lang: str) -> str:
    if len(parts) < 2:
        return " ".join(parts)
    leading = ", ".join(parts[:-1])
    return i18n.translate(
        "%(p0)s and %(p1)s", lang, p0=leading, p1=parts[-1]
    )


def format_uptime(value: Any, lang: str = i18n.SOURCE_LANG) -> str:
    """Format RouterOS uptime with precision based on the total duration."""
    text = str(value or "").strip()
    if not text:
        return "—"

    total = uptime_seconds(text)
    if total == 0 and not re.fullmatch(r"(?:\d+[wdhms])*(?:\d+:\d+:\d+)?", text):
        return text

    parts = []
    if total >= 7 * 86400:
        days = total // 86400
        parts.append(_uptime_unit(days, "day", "days", lang))
    elif total >= 86400:
        days, remainder = divmod(total, 86400)
        hours = remainder // 3600
        parts.append(_uptime_unit(days, "day", "days", lang))
        if hours:
            parts.append(_uptime_unit(hours, "hour", "hours", lang))
    else:
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            parts.append(_uptime_unit(hours, "hour", "hours", lang))
        if minutes:
            parts.append(_uptime_unit(minutes, "minute", "minutes", lang))
        if total < 60:
            parts.append(_uptime_unit(seconds, "second", "seconds", lang))

    return _join_uptime_parts(parts, lang)


@pass_context
def uptime_display(ctx: Any, value: Any) -> str:
    """Format uptime for a template using the current page language."""
    return format_uptime(value, ctx.get("lang", i18n.SOURCE_LANG))


def status_rank(value: Any) -> int:
    """Return a sort rank that places problematic statuses first."""
    return {"offline": 0, "unknown": 1, "online": 2}.get(str(value or ""), 3)


@pass_context
def plural(ctx: Any, count: Any, one: str, few: str, many: str) -> str:
    """
    Choose the word form for a number, such as 1, 2, or 5 measurements.

    The page language comes from the template context. English uses two forms
    rather than three.
    """
    return i18n.plural(count, (one, few, many), ctx.get("lang", i18n.SOURCE_LANG))


@pass_context
def gettext(ctx: Any, msgid: str, **params: Any) -> Any:
    """
    Translate a template string. `i18n.TranslateExtension` inserts the calls,
    so templates do not need to write `_()` manually.

    Formatting tags such as `<code>` and `<strong>` are part of the message
    key. The result is trusted markup, so interpolated values (device names or
    addresses) must be escaped to prevent input such as `<script>` from
    becoming executable.
    """
    lang = ctx.get("lang", i18n.SOURCE_LANG)
    if "<" in msgid:
        safe = {key: escape(value) for key, value in params.items()}
        return Markup(i18n.translate(msgid, lang, **safe))
    return i18n.translate(msgid, lang, **params)


@pass_context
def translate_value(ctx: Any, value: Any) -> str:
    """
    The `| t` filter translates strings supplied by Python, such as action
    names, error messages, and task results.

    Automatic marking cannot see these strings because templates contain an
    expression rather than the text itself. Error messages are also stored in
    the database in Russian, so translating on display keeps older history
    readable in other languages.
    """
    if not isinstance(value, str) or not value:
        return value
    return i18n.translate_text(value, ctx.get("lang", i18n.SOURCE_LANG))


@pass_context
def translate_audit_details(ctx: Any, value: Any, action_name: Any) -> str:
    """
    Translate saved parameter summaries without translating user-entered values.

    Job audit details are stored as `label: value · label: value`. Their labels
    are translatable, but free-text values such as script names must stay intact.
    """
    if not isinstance(value, str) or not value:
        return value

    lang = ctx.get("lang", i18n.SOURCE_LANG)
    prefixes = ("Started: ", "Запуск: ")
    prefix = next(
        (value for value in prefixes
         if isinstance(action_name, str) and action_name.startswith(value)),
        None,
    )
    if prefix is None:
        return i18n.translate_text(value, lang)

    from ..actions import list_actions

    label = action_name[len(prefix):]
    label_en = i18n.translate_text(label, "en")
    action = next(
        (item for item in list_actions() if item.label in (label, label_en)),
        None,
    )
    if action is None:
        return i18n.translate_text(value, lang)

    params = {param.label: param for param in action.params}
    translated_parts = []
    for part in value.split(" · "):
        translated = i18n.translate(part, lang)
        if translated != part:
            translated_parts.append(translated)
            continue

        source_label, separator, raw_value = part.partition(": ")
        if not separator:
            translated_parts.append(part)
            continue

        # Existing audit rows may have Russian labels even though current
        # action definitions use English. Resolve through the compatibility
        # map, but only translate values for parameters we can identify.
        source_label_en = i18n.translate_text(source_label, "en")
        param = params.get(source_label) or params.get(source_label_en)
        if param is None:
            translated_label = i18n.translate_text(source_label, lang)
            translated_parts.append(
                f"{translated_label}: {raw_value}"
                if translated_label != source_label else part
            )
            continue

        field_label = i18n.translate_text(source_label, lang)
        if param.type == "checkbox":
            checkbox_value = raw_value.strip().lower()
            if checkbox_value in {"yes", "да", "sì", "si", "1", "true", "on"}:
                raw_value = i18n.translate_text("yes", lang)
            elif checkbox_value in {"no", "нет", "0", "false", "off"}:
                raw_value = i18n.translate_text("no", lang)
        elif param.options:
            for option_value, option_label in param.options:
                raw_value_en = i18n.translate_text(raw_value, "en")
                matches_label = (
                    raw_value == option_label or raw_value_en == option_label
                )
                matches_value = raw_value in (option_value, raw_value_en)
                if matches_label or (
                    matches_value and len(option_label) <= 24
                ):
                    raw_value = i18n.translate_text(option_label, lang)
                    break

        translated_parts.append(f"{field_label}: {raw_value}")

    return " · ".join(translated_parts)


@pass_context
def can(ctx: Any, permission: str) -> bool:
    """
    Check permissions in templates, for example `{% if can("devices.edit") %}`.

    This only hides buttons the user cannot use. The route still performs the
    actual server-side permission check.
    """
    from .. import permissions

    return permissions.has(ctx.get("user"), permission)


templates.env.globals["can"] = can
templates.env.globals["_"] = gettext
templates.env.filters["t"] = translate_value
templates.env.filters["audit_details"] = translate_audit_details
templates.env.filters["plural"] = plural
templates.env.filters["sort_version"] = sort_version
templates.env.filters["uptime_seconds"] = uptime_seconds
templates.env.filters["uptime_display"] = uptime_display
templates.env.filters["status_rank"] = status_rank
templates.env.filters["dt"] = dt_local
def operator_color(name: str) -> str:
    """Return an operator badge color, or an empty value for unknown names."""
    from .. import operator

    return operator.color_of(str(name or ""))


templates.env.filters["operator_color"] = operator_color
templates.env.filters["dt_short"] = dt_short
templates.env.filters["log_time"] = log_time
templates.env.filters["size"] = human_size
templates.env.filters["since"] = since
templates.env.filters["duration"] = duration
templates.env.filters["poe_state"] = poe_state


def model_alias(model: str) -> str:
    """Human-friendly model label for device templates."""
    from .. import model_aliases

    return model_aliases.display_name(str(model or ""))


templates.env.filters["model_alias"] = model_alias


# ------------------------------------------------------------------ language
LANG_COOKIE = "tikpilot_lang"


def resolve_lang(request: Request | None, user: dict[str, Any] | None = None) -> str:
    """
    Resolve the page language.

    Order: the administrator's saved choice, then the cookie (needed on the
    login page before a user exists), then `DEFAULT_LANG` from `.env`.

    The browser language is intentionally ignored: the panel is usually opened
    on a workstation whose system language does not reflect work preferences.
    """
    if user and user.get("id"):
        row = query_one("SELECT lang FROM users WHERE id = ?", (user["id"],))
        if row and row["lang"]:
            return i18n.normalize_lang(row["lang"])

    if request is not None:
        cookie = request.cookies.get(LANG_COOKIE)
        if cookie:
            return i18n.normalize_lang(cookie)

    from ..config import settings

    return i18n.normalize_lang(settings.default_lang)


# ------------------------------------------------------------------ context
def base_context(
    user: dict[str, Any],
    request: Request | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build context shared by all pages (header, counters, active section)."""
    from .. import __version__, demo
    from ..config import settings

    lang = resolve_lang(request, user)
    running = query_one("SELECT COUNT(*) AS c FROM jobs WHERE status IN ('pending','running')")
    from .. import permissions

    where, scope_params = permissions.scope_sql(user)
    offline = query_one(
        f"SELECT COUNT(*) AS c FROM devices d WHERE enabled=1 AND status='offline'{where}",
        tuple(scope_params),
    )
    # Do not add an alert counter to the menu: beside the offline count, the
    # two numbers looked like one value. On sites with a single reachability
    # rule, it also duplicated the offline count from the previous interval.
    # Active alerts are already shown at the top of the monitoring page, so
    # there is no need to query them on every panel page.

    ctx: dict[str, Any] = {
        "user": user,
        "running_jobs": running["c"] if running else 0,
        "offline_count": offline["c"] if offline else 0,
        "app_version": __version__,
        "monitor_on": settings.monitor_enabled,
        "ui_refresh_interval": settings.ui_refresh_interval,
        "lang": lang,
        "languages": i18n.available_languages(),
        "js_i18n": i18n.js_catalog(lang),
        # Make demo mode visible in the menu so unexpected names are explained.
        "demo_on": demo.enabled(request) if request is not None else False,
        "demo_hours": demo.HOURS,
        "active": "",
    }
    ctx.update(extra)
    return ctx


def render(name: str, request: Request, user: dict[str, Any],
           status_code: int = 200, **extra: Any):
    """Small wrapper around TemplateResponse."""
    return templates.TemplateResponse(
        request, name, base_context(user, request, **extra), status_code=status_code
    )


def render_partial(name: str, request: Request, user: dict[str, Any] | None = None, **extra: Any):
    """
    Render a page fragment, such as a table section, map, or event feed.

    A fragment does not need the full context, but it must receive the
    language; otherwise the page and its asynchronously loaded text may differ.
    """
    ctx: dict[str, Any] = {"lang": resolve_lang(request, user)}
    ctx.update(extra)
    return templates.TemplateResponse(request, name, ctx)


def form_bool(value: Any) -> int:
    """Convert a form checkbox value to 0 or 1."""
    return 1 if str(value).strip().lower() in ("1", "true", "yes", "on", "да") else 0


#: Rows per page. Fifty is about one laptop screen and normally less than the
#: device fleet size, so the page does not grow with history.
PAGE_SIZE = 50


def pager(request: Request, total: int, page: int, per_page: int = PAGE_SIZE) -> dict[str, Any]:
    """
    Paginate a long list.

    Return the SQL offset, page numbers for links, and the remaining URL
    parameters required by the query and template.

    Preserve filter parameters when moving between pages; otherwise the
    second page would reset the search and show unrelated results.

    Clamp page numbers from the URL so `page=99999` shows the last page rather
    than an empty result.
    """
    from urllib.parse import urlencode

    per_page = max(1, per_page)
    pages = max(1, -(-total // per_page))     # Ceiling division.
    page = min(max(1, page), pages)

    rest = [(key, value) for key, value in request.query_params.multi_items()
            if key != "page"]
    base = urlencode(rest)

    # Show the edges and a window around the current page, with gaps between.
    # Listing dozens of consecutive page numbers is not useful.
    numbers: list[int | None] = []
    for number in range(1, pages + 1):
        if number <= 2 or number > pages - 2 or abs(number - page) <= 2:
            numbers.append(number)
        elif numbers and numbers[-1] is not None:
            numbers.append(None)

    return {
        "page": page,
        "pages": pages,
        "total": total,
        "per_page": per_page,
        "offset": (page - 1) * per_page,
        "base": (base + "&") if base else "",
        "numbers": numbers,
        "first": (page - 1) * per_page + 1 if total else 0,
        "last": min(page * per_page, total),
    }
