# -*- coding: utf-8 -*-
"""Ordered failover between the main Anthropic key and reserve keys.

Never store or log API key values in state, notifications or logs.
"""
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from markupsafe import escape

_logger = logging.getLogger(__name__)


NOTIFY_EMAIL_PARAM = "daadit_ai_claude.cost_cap_notify_email"
COOLDOWN_MINUTES = 30
_LOCK_ID = 8675320

_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")
_BILLING_RE = re.compile(
    r"credit balance|insufficient.{0,20}credit|not enough credit|"
    r"out of credit|purchase credits|billing[_ ]error|billing problem|"
    r"billing issue|issue with your billing|plans? (?:&|and) billing|"
    r"payment (?:required|failed)|"
    r"reached your specified (?:api |workspace )*usage limit|"
    r"usage limits? (?:has been |have been )?reached",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(
    r"invalid x-api-key|invalid api key|api key.{0,30}"
    r"(?:disabled|revoked|expired|invalid|not.{0,15}scoped|unauthorized|not authorized)|"
    r"(?:disabled|revoked|expired) api key|"
    r"(?:api )?key.{0,20}not scoped to (?:a |this |the )?workspace|"
    r"not scoped to (?:a |this |the )?workspace|"
    r"workspace.{0,25}(?:not authorized|access denied|disabled|mismatch)",
    re.IGNORECASE,
)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _parse(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def redact(text, secrets=()):
    if not text:
        return text
    text = str(text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return _KEY_RE.sub("[REDACTED]", text)


def fallback_reason(resp):
    """Return a safe, fixed reason when another key may succeed."""
    status = resp.status_code
    if status == 401:
        return "HTTP 401, sleutel ongeldig of uitgeschakeld"
    if status == 402:
        return "HTTP 402, betalingsprobleem"
    if status == 403:
        return "HTTP 403, toegang geweigerd"
    if status != 400:
        return None
    try:
        data = resp.json() or {}
    except ValueError:
        data = {}
    err_type = ""
    message = ""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            err_type = str(err.get("type") or "")
            message = str(err.get("message") or "")
        elif err:
            message = str(err)
        if not message:
            message = str(data.get("message") or data.get("detail") or "")
    if err_type == "billing_error" or _BILLING_RE.search(message):
        if "credit" in message.lower():
            return "HTTP 400, onvoldoende tegoed"
        return "HTTP 400, facturatie- of gebruikslimiet"
    if err_type in ("authentication_error", "permission_error") or _AUTH_RE.search(message):
        if "workspace" in message.lower() or "scoped" in message.lower():
            return "HTTP 400, sleutel niet gekoppeld aan workspace"
        return "HTTP 400, sleutel ongeldig of uitgeschakeld"
    return None


def _keys(env):
    return env["daadit.ai.claude.key"].sudo().with_context(active_test=False)


def load(env):
    records = _keys(env).search([], order="sequence, id")
    records.invalidate_recordset([
        "name", "owner_id", "sequence", "active", "is_main", "api_key",
        "cooldown_until", "last_used", "notified_on",
    ])
    result = []
    for rec in records:
        if not rec.is_main and not rec.active:
            continue
        result.append({
            "id": rec.id,
            "main": rec.is_main,
            "active": rec.active,
            "sequence": rec.sequence,
            "name": rec.name or "",
            "owner": rec.owner_id.name or "",
            "key": "" if rec.is_main else (rec.api_key or "").strip(),
            "cooldown_until": _parse(rec.cooldown_until),
            "last_used": _parse(rec.last_used),
            "notified_on": rec.notified_on or "",
        })
    return result


@contextmanager
def _transaction(env):
    from odoo import SUPERUSER_ID, api
    from odoo.modules import module

    if module.current_test:
        with env.cr.savepoint():
            yield api.Environment(env.cr, SUPERUSER_ID, {})
        return
    with env.registry.cursor() as cr:
        cr.execute("SET LOCAL lock_timeout = '3s'")
        yield api.Environment(cr, SUPERUSER_ID, {})


def _today():
    return datetime.now(ZoneInfo("Europe/Amsterdam")).strftime("%Y-%m-%d")


def _label(entry):
    if entry["main"]:
        owner = " van %s" % entry["owner"] if entry["owner"] else ""
        return "Hoofdsleutel Anthropic%s" % owner
    return "Reservesleutel Anthropic van %s (%s)" % (
        entry["owner"] or "onbekend", entry["name"])


def _notify(env, rec, failed, reason, used, success, secrets):
    today = _today()
    if rec.notified_on == today:
        return
    message = "%s werkt niet (%s)" % (_label(failed), reason)
    if failed["main"]:
        message = "Hoofdsleutel Anthropic geweigerd (%s)" % reason
        if failed["owner"]:
            message += " [eigenaar: %s]" % failed["owner"]
    if success and used is not None:
        message += ", overgeschakeld op %s" % (_label(used)[0].lower() + _label(used)[1:])
    else:
        message += "; het verzoek is met geen enkele andere sleutel gelukt"
    message = redact(message, secrets)
    _logger.warning("daadit_ai_claude: %s", message)

    icp = env["ir.config_parameter"].sudo()
    recipient = (icp.get_param(NOTIFY_EMAIL_PARAM) or "").strip()
    if not recipient:
        admin = env.ref("base.user_admin", raise_if_not_found=False)
        recipient = (
            (admin and admin.partner_id.email)
            or (env.company.email or "")
        ).strip()
    if recipient:
        mail = env["mail.mail"].sudo().create({
            "subject": message,
            "body_html": (
                "<p>%s</p><p>De geweigerde sleutel wordt 30 minuten "
                "overgeslagen. Daarna probeert Odoo hem opnieuw volgens "
                "de ingestelde prioriteit.</p>" % escape(message)
            ),
            "email_to": recipient,
            "auto_delete": True,
        })
        try:
            with env.cr.savepoint():
                mail.send(raise_exception=False)
        except Exception as exc:  # noqa: BLE001
            _logger.warning(
                "daadit_ai_claude: key notification e-mail failed (%s)",
                type(exc).__name__,
            )
    rec.write({"notified_on": today})


def save(env, failures, used, success, secrets):
    now = _now()
    track_success = bool(
        success and used is not None and used.get("id") and (
            used.get("cooldown_until")
            or not used.get("last_used")
            or now - used["last_used"] >= timedelta(minutes=1)
        )
    )
    if not failures and not track_success:
        return
    with _transaction(env) as tx:
        tx.cr.execute("SELECT pg_advisory_xact_lock(%s)", [_LOCK_ID])
        Key = _keys(tx)
        until = now + timedelta(minutes=COOLDOWN_MINUTES)
        for entry, reason in failures:
            if not entry.get("id"):
                continue
            rec = Key.browse(entry["id"]).exists()
            if rec:
                rec.write({
                    "last_error": reason,
                    "last_error_at": now,
                    "cooldown_until": until,
                })
                _notify(tx, rec, entry, reason, used, success, secrets)
        if track_success:
            rec = Key.browse(used["id"]).exists()
            if rec:
                rec.write({"last_used": now, "cooldown_until": False})
        tx.flush_all()


def cooling(until, now):
    parsed = _parse(until)
    return bool(parsed and parsed > now)


def _refresh_state(env, configured):
    """Read the latest cooldown state, also during a long agent transaction."""
    from odoo.modules import module

    if module.current_test or not configured:
        return
    with env.registry.cursor() as cr:
        cr.execute(
            "SELECT id, cooldown_until, last_used FROM daadit_ai_claude_key "
            "WHERE id IN %s",
            [tuple(entry["id"] for entry in configured)],
        )
        state = {row[0]: row[1:] for row in cr.fetchall()}
    for entry in configured:
        if entry["id"] in state:
            cooldown, last_used = state[entry["id"]]
            entry["cooldown_until"] = _parse(cooldown)
            entry["last_used"] = _parse(last_used)


def request(env, main_key, send):
    """Send one request, moving to the next key only on key-related errors."""
    from odoo.exceptions import UserError

    try:
        with env.cr.savepoint():
            configured = load(env)
    except Exception as exc:  # noqa: BLE001
        _logger.warning(
            "daadit_ai_claude: could not read configured keys (%s); using main key",
            type(exc).__name__,
        )
        return send(main_key), [main_key]

    try:
        _refresh_state(env, configured)
    except Exception as exc:  # noqa: BLE001
        _logger.warning(
            "daadit_ai_claude: could not refresh key state (%s)",
            type(exc).__name__,
        )
    main = next((c for c in configured if c["main"]), None)
    if main is None:
        main = {
            "id": None, "main": True, "active": True, "sequence": -10**9,
            "name": "Hoofdsleutel", "owner": "", "key": "",
            "cooldown_until": None, "last_used": None, "notified_on": "",
        }
        configured = [main] + configured
    main["key"] = main_key

    candidates = []
    seen = {main_key}
    for entry in sorted(configured, key=lambda c: (
            c["sequence"], 0 if c["main"] else 1, c["id"] or 0)):
        if not entry["active"] or not entry["key"]:
            continue
        if not entry["main"]:
            if entry["key"] in seen:
                continue
            seen.add(entry["key"])
        candidates.append(entry)

    secrets = [c["key"] for c in configured if c["key"]]
    if main_key not in secrets:
        secrets.append(main_key)
    if not candidates:
        raise UserError(
            "Geen actieve Anthropic-sleutel. Activeer een sleutel onder "
            "Instellingen → Claude-sleutels."
        )

    now = _now()
    available = [c for c in candidates if not cooling(c["cooldown_until"], now)]
    if not available:
        # All keys are cooling down: try them once in order so the service
        # can recover if the provider accepts a key again.
        available = candidates

    failures = []
    resp = None
    used = None
    for entry in available:
        used = entry
        try:
            resp = send(entry["key"])
        except Exception:
            if failures:
                _save_safely(env, failures, None, False, secrets)
            raise
        reason = fallback_reason(resp)
        if not reason:
            break
        failures.append((entry, reason))
        _logger.warning(
            "daadit_ai_claude: Anthropic key %s rejected (%s)",
            "main" if entry["main"] else "reserve #%s" % entry["id"],
            reason,
        )

    success = resp is not None and 200 <= resp.status_code < 300
    _save_safely(env, failures, used, success, secrets)
    return resp, secrets


def _save_safely(env, failures, used, success, secrets):
    try:
        with env.cr.savepoint():
            save(env, failures, used, success, secrets)
    except Exception as exc:  # noqa: BLE001
        _logger.warning(
            "daadit_ai_claude: could not save key state (%s)",
            type(exc).__name__,
        )
