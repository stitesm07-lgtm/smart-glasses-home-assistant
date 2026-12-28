"""HTTP views for the Smart Glasses integration.

Three audiences, three auth modes:

1. **Glasses Web App pairing-bootstrap** (``requires_auth = False``).
   Static HTML/JS plus the short-lived pairing handshake. None of these
   paths call Home Assistant services:
   - ``GET  /smart-glasses-app``                          — fetch the HTML
   - ``GET  /smart_glasses_static/favicon-192x192.png``
   - ``GET  /.well-known/meta-wearables-manifest.json`` — public launcher metadata
   - ``GET  /smart_glasses_static/stitchell-glass-meta-icon.svg``
   - ``GET  /smart_glasses_static/stitchell-glass-icon-192.png``
   - ``GET  /api/smart_glasses/panel.js``
   - ``POST /api/smart_glasses/pair/start``               — request a code
   - ``GET  /api/smart_glasses/pair/{session_id}/token``  — poll for approval

2. **Glasses Web App day-to-day** (``requires_auth = False`` + custom Bearer).
   Meta Ray-Ban Web Apps cannot complete Home Assistant's login / LLAT flow,
   so these views intentionally bypass HA auth middleware and authenticate
   with an opaque pairing token instead. Every handler below MUST call
   ``_require_glasses_pairing`` (or the websocket equivalent) before doing
   any work — there is no service-executing path that skips that check.
   The glasses never call HA's native ``/api/*``; token scope is exactly
   "the entities and actions currently on a card":
   - ``GET  /api/smart_glasses/glance/cards``
   - ``GET  /api/smart_glasses/glance/states``       — only entities on cards
   - ``POST /api/smart_glasses/glance/call_service`` — only services on cards
   - ``POST /api/smart_glasses/glance/music_action`` — fixed Music Assistant room controls
   - ``POST /api/smart_glasses/glance/music_catalog`` — scoped catalog and explicit selection
   - ``POST /api/smart_glasses/glance/vector_note`` — fixed private backlog only
   - ``WS   /api/smart_glasses/glance/ws``            — filtered state_changed

3. **Phone / desktop browser** (``requires_auth = True``, admin user).
   - ``GET  /api/smart_glasses/pairings``
   - ``POST /api/smart_glasses/pair/approve``     — bound to (code, session_id)
   - ``DELETE /api/smart_glasses/pair/{session_id}``
   - ``GET/PUT /api/smart_glasses/cards``
   - ``GET/PUT /api/smart_glasses/cards/yaml``
   - ``GET  /api/smart_glasses/audit``

See ``SECURITY.md`` for the full token model (entropy, storage, scope,
revocation) that reviewers should evaluate instead of HA LLATs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import urlparse

import yaml
from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.camera import async_get_image
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    API_PREFIX,
    CALL_SERVICE_PER_TOKEN_PER_MIN,
    DOMAIN,
    FAVICON_PATH,
    FRONTEND_DIR,
    GLASSES_APP_URL,
    GLASSES_HTML_PATH,
    GLASSES_TOKEN_MIN_LENGTH,
    MAX_ENTITIES,
    MAX_PENDING_PAIRINGS,
    PAIR_START_PER_IP_PER_MIN,
    PAIRING_CODE_LENGTH,
    PAIRING_INACTIVE_SECONDS,
    PAIRING_TTL_SECONDS,
    PANEL_JS_PATH,
    PANEL_JS_ROUTE,
)
from .store import SmartGlassesStore, _redact

_LOGGER = logging.getLogger(__name__)

# Excludes ambiguous characters that look alike on small displays (O/0, I/1).
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# Hard upper bound on incoming JSON/YAML bodies, applied per mutating
# endpoint before we read anything into memory. 64 KiB is comfortably
# larger than the worst plausible cards.yaml (8 cards × 8 items × ~200 chars).
MAX_BODY_BYTES = 64 * 1024

# Services we refuse to proxy from the glasses regardless of card config.
# These are system-control operations whose blast radius is the whole HA
# install — putting them on a card by mistake is something we should refuse
# to honour, even though the proxy is otherwise scope-limited.
_BLOCKED_SERVICES: frozenset[str] = frozenset(
    {
        "homeassistant.restart",
        "homeassistant.stop",
        "homeassistant.reload_all",
        "homeassistant.reload_core_config",
        "recorder.purge",
        "recorder.purge_entities",
        "system_log.clear",
    }
)
_BLOCKED_DOMAINS: frozenset[str] = frozenset(
    {
        "hassio",  # supervisor reboot/shutdown/update
        "shell_command",  # arbitrary shell on the host
    }
)


def _service_blocked(domain: str, service: str) -> bool:
    return domain in _BLOCKED_DOMAINS or f"{domain}.{service}" in _BLOCKED_SERVICES


# Per-domain "natural action" services that an entity item on a card
# implicitly authorizes. Tapping an entity cell on the glasses dispatches
# the right service for that entity's domain — scenes get turn_on,
# buttons get press, etc. The generic ``homeassistant.toggle`` is also
# allowed everywhere for legacy compatibility.
_DOMAIN_TOGGLE_SERVICES: dict[str, frozenset[str]] = {
    "light": frozenset({"toggle", "turn_on", "turn_off"}),
    "switch": frozenset({"toggle", "turn_on", "turn_off"}),
    "fan": frozenset({"toggle", "turn_on", "turn_off"}),
    "input_boolean": frozenset({"toggle", "turn_on", "turn_off"}),
    "climate": frozenset({"toggle", "turn_on", "turn_off"}),
    "media_player": frozenset({"toggle", "turn_on", "turn_off", "media_play_pause"}),
    "cover": frozenset({"toggle", "open_cover", "close_cover"}),
    "scene": frozenset({"turn_on"}),
    "script": frozenset({"turn_on", "toggle"}),
    "automation": frozenset({"trigger", "toggle", "turn_on", "turn_off"}),
    "button": frozenset({"press"}),
    "input_button": frozenset({"press"}),
    "lock": frozenset({"lock", "unlock"}),
    "group": frozenset({"toggle", "turn_on", "turn_off"}),
}


def _csrf_guard(request: web.Request) -> bool:
    """Return True iff the request is plausibly same-origin (safe to honour).

    Modern browsers attach ``Sec-Fetch-Site`` to every fetch/XHR; we honour
    same-origin/same-site and reject cross-site. Older browsers (no
    Sec-Fetch-Site) fall back to comparing ``Origin`` against ``Host``.
    Requests with neither header (curl, scripts, integrations) are allowed
    — they're not subject to browser-driven CSRF.
    """
    site = request.headers.get("Sec-Fetch-Site", "")
    if site:
        return site in ("same-origin", "same-site", "none")
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    host = (request.headers.get("Host") or "").lower()
    try:
        origin_host = urlparse(origin).netloc.lower()
    except Exception:  # noqa: BLE001
        return False
    return bool(host) and origin_host == host


async def _read_body_capped(request: web.Request, max_bytes: int = MAX_BODY_BYTES) -> bytes | None:
    """Read the request body up to ``max_bytes``. Returns the bytes on
    success, or None if the body exceeds the cap (caller should 413).
    Honours the declared Content-Length when present so we never start
    reading a multi-megabyte body just to reject it."""
    declared = request.content_length
    if declared is not None and declared > max_bytes:
        return None
    body = await request.content.read(max_bytes + 1)
    if len(body) > max_bytes:
        return None
    return body


def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(PAIRING_CODE_LENGTH))


def _store(hass: HomeAssistant) -> SmartGlassesStore:
    return hass.data[DOMAIN]["store"]


def _panel_admin_error(request: web.Request) -> tuple[str, int] | None:
    """Return a client-facing error when a panel route lacks an admin user."""
    user = request.get("hass_user")
    if user is None:
        return ("no user", 401)
    if not getattr(user, "is_admin", False):
        return ("admin required", 403)
    return None


# Sliding-window per-IP rate limit on /pair/start. In-memory; resets on HA
# restart. Sized for legitimate users (a few starts per minute at most) while
# making spam unprofitable.
_RATE_LIMIT_WINDOW_SEC = 60.0


def _pair_start_rate_limit(hass: HomeAssistant) -> dict[str, list[float]]:
    """Per-hass in-memory rate limit buckets for /pair/start."""
    return hass.data[DOMAIN].setdefault("pair_start_rate_limit", {})


def _call_service_rate_limit(hass: HomeAssistant) -> dict[str, list[float]]:
    """Per-hass in-memory rate limit buckets for /glance/call_service."""
    return hass.data[DOMAIN].setdefault("call_service_rate_limit", {})


def _last_poll_times(hass: HomeAssistant) -> dict[str, float]:
    """Per-hass in-memory token poll timestamps keyed by session id."""
    return hass.data[DOMAIN].setdefault("last_poll", {})


async def _prune_inactive_pairings(hass: HomeAssistant, store) -> int:
    """Remove pending pairings that have gone quiet — either never polled
    within the inactivity window, or hit the hard TTL backstop. Returns the
    number removed (mostly for tests + logging)."""
    now = time.time()
    removed = 0
    last_poll_times = _last_poll_times(hass)
    for sid, p in list(store.pairings.items()):
        if p.get("approved_at") is not None:
            continue
        created = p.get("created_at", 0)
        last_poll = last_poll_times.get(sid, created)
        # A live tab polls every couple of seconds. If we haven't heard from
        # it in PAIRING_INACTIVE_SECONDS, treat the pairing as dead.
        if now - last_poll > PAIRING_INACTIVE_SECONDS:
            await store.async_delete_pairing(sid)
            last_poll_times.pop(sid, None)
            removed += 1
            continue
        # Backstop: very old pairings get pruned even if something is
        # weirdly still polling. Stops a malicious/bugged client from
        # holding a slot forever.
        if now - created > PAIRING_TTL_SECONDS:
            await store.async_delete_pairing(sid)
            last_poll_times.pop(sid, None)
            removed += 1
    return removed


def _sliding_window_allow(
    buckets: dict[str, list[float]],
    key: str,
    limit: int,
) -> bool:
    """Return True if ``key`` is still under ``limit`` hits in the window.

    Mutates ``buckets`` in place. Only timestamps inside the current window
    are retained, so memory stays bounded for a finite set of keys.
    """
    now = time.time()
    recent = [t for t in buckets.get(key, []) if now - t < _RATE_LIMIT_WINDOW_SEC]
    if len(recent) >= limit:
        buckets[key] = recent
        return False
    recent.append(now)
    buckets[key] = recent
    if len(buckets) > 256:
        for stale in [k for k, v in buckets.items() if not v]:
            buckets.pop(stale, None)
    return True


def _rate_limit_check(hass: HomeAssistant, ip: str) -> bool:
    """Return True if the /pair/start request from this IP is in budget."""
    return _sliding_window_allow(_pair_start_rate_limit(hass), ip, PAIR_START_PER_IP_PER_MIN)


def _call_service_rate_limit_check(hass: HomeAssistant, token_hash: str) -> bool:
    """Return True if this glasses token may fire another call_service."""
    return _sliding_window_allow(
        _call_service_rate_limit(hass), token_hash, CALL_SERVICE_PER_TOKEN_PER_MIN
    )


_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _validate_confirm(value: Any) -> str | None:
    """Validate an item's optional ``confirm`` field. Returns None on success
    or an error string. Allowed forms:

    - ``True``                              — always require arm-then-fire
    - ``False`` (or omitted)                — never
    - ``{"after": "HH:MM"}``                — require after the given time
    - ``{"before": "HH:MM"}``               — require until the given time
    - ``{"after": "HH:MM", "before": ...}`` — window (wraps across midnight
                                              if after > before)
    """
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, dict):
        return "confirm must be a boolean or {after?, before?} object"
    if not value:
        return "confirm: {} is ambiguous — use true or set after/before"
    for k, v in value.items():
        if k not in ("after", "before"):
            return f"confirm: unknown key '{k}'"
        if not isinstance(v, str) or not _TIME_RE.match(v):
            return f"confirm.{k} must be 'HH:MM' (24-hour)"
    return None


def _validate_cards(hass: HomeAssistant, cards: Any) -> str | None:
    """Validate a parsed cards list. Returns None on success, or an error
    string ready to surface to the user. Shared between the JSON and YAML
    endpoints so both reject the same way."""
    if not isinstance(cards, list):
        return "cards must be a list"
    for card in cards:
        if not isinstance(card, dict):
            return "each card must be an object"
        if "id" not in card or "name" not in card or "items" not in card:
            return "card must have id, name, items"
        items = card["items"]
        if not isinstance(items, list):
            return "card items must be a list"
        if len(items) > MAX_ENTITIES:
            return f"max {MAX_ENTITIES} items per card"
        for item in items:
            if not isinstance(item, dict) or "type" not in item:
                return "item must be an object with a type"
            if item["type"] == "entity":
                eid = item.get("entity_id")
                if not eid or not isinstance(eid, str):
                    return "entity item requires entity_id string"
                if hass.states.get(eid) is None:
                    return f"unknown entity_id: {eid}"
            elif item["type"] == "action":
                if not item.get("action") or not isinstance(item["action"], str):
                    return "action item requires action string"
                if not item.get("name") or not isinstance(item["name"], str):
                    return "action item requires name string"
                if "target" in item and not isinstance(item["target"], str):
                    return "action target must be a string"
            else:
                return f"unknown item type: {item['type']}"
            err = _validate_confirm(item.get("confirm"))
            if err is not None:
                return err
    return None


# ---------------------------------------------------------------------------
# Glasses-facing views (no HA auth)
# ---------------------------------------------------------------------------


class GlassesAppView(HomeAssistantView):
    """Serve the glasses-side Web App HTML. This is the URL you register with
    Meta as your Web App. The page itself handles pairing + grid render."""

    url = GLASSES_APP_URL
    name = f"{DOMAIN}:app"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            GLASSES_HTML_PATH,
            headers={"cache-control": "no-store, no-cache, must-revalidate"},
        )


class StitchellIconView(HomeAssistantView):
    """Public app icon; contains no private information."""

    url = "/smart_glasses_static/stitchell-glass-icon.svg"
    name = f"{DOMAIN}:stitchell_icon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        from pathlib import Path
        icon = Path(__file__).parent / "frontend" / "stitchell-glass-icon.svg"
        return web.Response(
            text=icon.read_text(encoding="utf-8"),
            content_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=3600"},
        )


class MetaWearablesManifestView(HomeAssistantView):
    """Public Meta-specific launcher identity; never includes pairing data."""

    url = "/.well-known/meta-wearables-manifest.json"
    extra_urls = [f"{GLASSES_APP_URL}/.well-known/meta-wearables-manifest.json"]
    name = f"{DOMAIN}:meta_manifest"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            FRONTEND_DIR / "meta-wearables-manifest.json",
            headers={"content-type": "application/json", "cache-control": "no-store"},
        )


class MetaWearablesIconView(HomeAssistantView):
    """Transparent monochrome glyph; Meta applies the manifest's theme color."""

    url = "/smart_glasses_static/stitchell-glass-meta-icon.svg"
    name = f"{DOMAIN}:meta_icon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            FRONTEND_DIR / "stitchell-glass-meta-icon.svg",
            headers={"content-type": "image/svg+xml", "cache-control": "no-cache"},
        )


class StitchellPngIconView(HomeAssistantView):
    """Branded PNG fallback for older icon readers."""

    url = "/smart_glasses_static/stitchell-glass-icon-192.png"
    name = f"{DOMAIN}:stitchell_png_icon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            FRONTEND_DIR / "stitchell-glass-icon-192.png",
            headers={"content-type": "image/png", "cache-control": "no-cache"},
        )


class FaviconView(HomeAssistantView):
    """Serve the integration's 192x192 favicon for the glasses Web App.
    Long-cached because the file rarely changes; version bumps would
    propagate via a new release path if we ever needed cache-busting."""

    url = "/smart_glasses_static/favicon-192x192.png"
    name = f"{DOMAIN}:favicon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            FAVICON_PATH,
            headers={
                "content-type": "image/png",
                "cache-control": "public, max-age=86400",
            },
        )


class PanelJsView(HomeAssistantView):
    """Serve the management-panel JS bundle.

    We can't use StaticPathConfig for this file because StaticPathConfig
    doesn't let us set Cache-Control. With a CDN (Cloudflare Tunnel etc.)
    in front of HA, the CDN's default Edge Cache TTL caches panel.js for
    hours — making integration updates invisible to the browser until the
    edge cache expires. Serving via a view lets us send no-store, which
    Cloudflare honors. We also accept a ?v=<version> cache-buster on the
    URL for belt-and-suspenders.
    """

    url = PANEL_JS_ROUTE
    name = f"{DOMAIN}:panel_js"
    requires_auth = False

    async def get(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            PANEL_JS_PATH,
            headers={
                "cache-control": "no-store, no-cache, must-revalidate",
                "pragma": "no-cache",
                "content-type": "application/javascript",
            },
        )


class PairStartView(HomeAssistantView):
    """Glasses request a pairing session. Returns sessionId + short code."""

    url = f"{API_PREFIX}/pair/start"
    name = f"{DOMAIN}:pair_start"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        store = _store(hass)

        # Rate-limit before doing any work. Endpoint is unauthenticated and
        # internet-reachable, so a bored attacker could otherwise spam it.
        ip = request.remote or "unknown"
        if not _rate_limit_check(hass, ip):
            return self.json_message(
                "too many pairing attempts; try again in a minute",
                status_code=429,
            )

        # Prune any abandoned-or-expired pending sessions before adding a
        # new one. This is what keeps the panel's pending list from
        # accumulating stale codes — a tab that stops polling drops off
        # within PAIRING_INACTIVE_SECONDS even if no one calls /pair/start.
        await _prune_inactive_pairings(hass, store)

        # Hard cap on pending sessions across the whole install. Stops a
        # spammer from running us out of disk by hammering /pair/start with
        # spoofed IPs (each individually under the rate limit).
        pending = sum(1 for p in store.pairings.values() if p["approved_at"] is None)
        if pending >= MAX_PENDING_PAIRINGS:
            return self.json_message(
                "too many pending pairings; ask an admin to revoke unused ones",
                status_code=503,
            )

        session_id = secrets.token_urlsafe(18)
        code = _new_code()
        await store.async_create_pairing(session_id, code)
        return self.json(
            {
                "session_id": session_id,
                "code": code,
                "expires_in": PAIRING_TTL_SECONDS,
            }
        )


class PairTokenView(HomeAssistantView):
    """Glasses poll this until the pairing is approved.

    Returns 202 while pending, 200 with the plaintext token on the FIRST
    poll after approval (and wipes the pickup), 410 Gone if the pickup has
    already been collected (caller should re-pair), and 404 if the session
    is unknown.
    """

    url = f"{API_PREFIX}/pair/{{session_id}}/token"
    name = f"{DOMAIN}:pair_token"
    requires_auth = False

    async def get(self, request: web.Request, session_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        store = _store(hass)
        p = store.get_pairing(session_id)
        if not p:
            return self.json_message("unknown session", status_code=404)
        # Liveness ping: any successful poll records the client as active
        # so _prune_inactive_pairings won't kick the pairing while a tab
        # is still alive.
        _last_poll_times(hass)[session_id] = time.time()
        if not p.get("token_hash"):
            # Still waiting on approval. Include the code so a re-launched
            # glasses app can recover and keep displaying the SAME code
            # instead of churning /pair/start every page load.
            return self.json({"status": "pending", "code": p["code"]}, status_code=202)
        pickup = p.get("token_pickup")
        if not pickup:
            return self.json_message(
                "token already collected — re-pair to get a fresh one",
                status_code=410,
            )
        # Hand it over exactly once.
        await store.async_clear_pickup(session_id)
        return self.json(
            {
                "status": "approved",
                "token": pickup,
                "user_id": p["user_id"],
                "approved_at": p["approved_at"],
            }
        )


# ---------------------------------------------------------------------------
# Panel-facing views (HA admin required)
# ---------------------------------------------------------------------------


class PairingsListView(HomeAssistantView):
    """List pairings — both pending (no token) and approved."""

    url = f"{API_PREFIX}/pairings"
    name = f"{DOMAIN}:pairings_list"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        store = _store(hass)
        # Drop pending pairings whose clients have stopped polling, so the
        # panel only ever shows live ones (plus all approved).
        await _prune_inactive_pairings(hass, store)
        # Strip the token before returning. The phone-side UI only needs to
        # see WHICH pairings exist + their approval state, never the secret.
        sanitized = []
        for p in store.pairings.values():
            sanitized.append(
                {
                    "session_id": p["session_id"],
                    "code": p["code"],
                    "approved": bool(p.get("token_hash")),
                    "user_id": p.get("user_id"),
                    "created_at": p["created_at"],
                    "approved_at": p.get("approved_at"),
                }
            )
        return self.json({"pairings": sanitized})


class PairApproveView(HomeAssistantView):
    """Approve a pending pairing by its short code.

    Mints an opaque 256-bit session token for the glasses, stores only its
    SHA-256 hash on the pairing record, and returns success. The glasses
    pick the plaintext up once via PairTokenView on their next poll.
    """

    url = f"{API_PREFIX}/pair/approve"
    name = f"{DOMAIN}:pair_approve"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        if not _csrf_guard(request):
            return self.json_message("cross-site request rejected", status_code=403)
        raw = await _read_body_capped(request, max_bytes=4096)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            body = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return self.json_message("invalid json", status_code=400)
        code = (body.get("code") or "").upper().strip()
        session_id = (body.get("session_id") or "").strip()
        if not code:
            return self.json_message("missing code", status_code=400)
        if not session_id:
            return self.json_message("missing session_id", status_code=400)

        store = _store(hass)
        pairing = store.get_pairing(session_id)
        # Bind approval to (session_id, code) — both must come from the same
        # pairing record. Stops a stolen code alone from being claimed.
        if not pairing or pairing.get("code") != code:
            return self.json_message("no pairing matches code+session_id", status_code=404)
        if pairing.get("token_hash"):
            return self.json_message("pairing already approved", status_code=409)

        # The approving user is the one HA's auth middleware attached.
        user = request["hass_user"]

        # Random opaque session token — ~256 bits. Hashed at rest, kept only
        # on the glasses' localStorage in plaintext after the one-shot pickup.
        try:
            token = secrets.token_urlsafe(32)
            await store.async_approve_pairing(
                session_id=pairing["session_id"],
                user_id=user.id,
                token=token,
            )
            await store.async_audit(
                "pair_approved",
                user_id=user.id,
                user_name=user.name,
                session_id=pairing["session_id"],
                code=pairing["code"],
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "pair_approve failed for session %s",
                _redact(pairing["session_id"]),
            )
            return self.json_message("approve failed", status_code=500)
        return self.json({"ok": True, "session_id": pairing["session_id"]})


class PairRevokeView(HomeAssistantView):
    """Revoke a pairing: drop our local record. Because the session token
    only exists in our store (as a hash) and on the glasses' localStorage,
    deleting our record invalidates the token immediately — no separate
    auth-manager dance like in the legacy LLAT design."""

    url = f"{API_PREFIX}/pair/{{session_id}}"
    name = f"{DOMAIN}:pair_revoke"
    requires_auth = True

    async def delete(self, request: web.Request, session_id: str) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        if not _csrf_guard(request):
            return self.json_message("cross-site request rejected", status_code=403)
        hass: HomeAssistant = request.app["hass"]
        store = _store(hass)
        p = store.get_pairing(session_id)
        if not p:
            return self.json_message("unknown session", status_code=404)
        had_token = bool(p.get("token_hash"))
        await store.async_delete_pairing(session_id)
        _last_poll_times(hass).pop(session_id, None)
        user = request["hass_user"]
        await store.async_audit(
            "pair_revoked",
            user_id=getattr(user, "id", None),
            user_name=getattr(user, "name", None),
            session_id=session_id,
            code=p.get("code"),
            had_token=had_token,
        )
        return self.json({"ok": True})


class CardsView(HomeAssistantView):
    """Get or replace the list of cards the glasses should glance.

    GET → returns ``{cards: [...]}``
    PUT body ``{cards: [...]}`` → replaces; validates size.
    """

    url = f"{API_PREFIX}/cards"
    name = f"{DOMAIN}:cards"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        return self.json({"cards": _store(hass).cards})

    async def put(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        if not _csrf_guard(request):
            return self.json_message("cross-site request rejected", status_code=403)
        raw = await _read_body_capped(request)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            body: dict[str, Any] = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return self.json_message("invalid json", status_code=400)
        cards = body.get("cards")
        err = _validate_cards(hass, cards)
        if err is not None:
            return self.json_message(err, status_code=400)
        store = _store(hass)
        await store.async_set_cards(cards)
        user = request["hass_user"]
        await store.async_audit(
            "cards_saved",
            user_id=getattr(user, "id", None),
            user_name=getattr(user, "name", None),
            card_count=len(cards),
            total_items=sum(len(c.get("items", [])) for c in cards),
            source="json",
        )
        return self.json({"ok": True, "cards": cards})


class CardsYamlView(HomeAssistantView):
    """YAML interface to the card list — lets a user (or an AI assistant)
    edit the dashboard as a single text blob.

    GET → returns ``text/yaml`` of ``{cards: [...]}``.
    PUT body (any content-type, parsed as YAML) → replaces cards. Accepts
    either ``{cards: [...]}`` at the top level or just a bare ``[...]``.
    Validation is identical to :class:`CardsView` so behaviour stays consistent.
    """

    url = f"{API_PREFIX}/cards/yaml"
    name = f"{DOMAIN}:cards_yaml"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        cards = _store(hass).cards
        text = yaml.safe_dump(
            {"cards": cards},
            sort_keys=False,
            default_flow_style=False,
            allow_unicode=True,
        )
        return web.Response(text=text, content_type="text/yaml")

    async def put(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        if not _csrf_guard(request):
            return self.json_message("cross-site request rejected", status_code=403)
        raw = await _read_body_capped(request)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return self.json_message("body must be utf-8", status_code=400)
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError:
            return self.json_message("invalid yaml", status_code=400)
        # Accept either {cards: [...]} or a bare [...] for convenience.
        cards = parsed.get("cards") if isinstance(parsed, dict) else parsed
        err_msg = _validate_cards(hass, cards)
        if err_msg is not None:
            return self.json_message(err_msg, status_code=400)
        store = _store(hass)
        await store.async_set_cards(cards)
        user = request["hass_user"]
        await store.async_audit(
            "cards_saved",
            user_id=getattr(user, "id", None),
            user_name=getattr(user, "name", None),
            card_count=len(cards),
            total_items=sum(len(c.get("items", [])) for c in cards),
            source="yaml",
        )
        return self.json({"ok": True, "cards": cards})


# ---------------------------------------------------------------------------
# Glasses-facing proxy views — authenticated via the session token issued at
# approval. The glasses never call HA's native /api/* directly any more, so
# the token's blast radius is limited to what these endpoints expose.
# ---------------------------------------------------------------------------


def _extract_glasses_token(auth_header: str) -> str | None:
    """Pull a plausible glasses Bearer token out of an Authorization header.

    Rejects missing/non-Bearer schemes and values shorter than the fixed
    ``secrets.token_urlsafe(32)`` length so truncated scraps never hash-match.
    """
    if not auth_header.startswith("Bearer "):
        return None
    token = auth_header[7:].strip()
    if len(token) < GLASSES_TOKEN_MIN_LENGTH:
        return None
    # token_urlsafe alphabet is URL-safe base64 without padding; reject
    # anything else early so we don't hash attacker-controlled blobs of
    # arbitrary shape.
    if any(c in token for c in " \t\r\n"):
        return None
    return token


def _glasses_pairing(request: web.Request, hass: HomeAssistant) -> dict[str, Any] | None:
    """Authenticate a glasses request. Returns the pairing dict on success,
    None on failure. Caller is responsible for sending 401 if None."""
    token = _extract_glasses_token(request.headers.get("Authorization", ""))
    if not token:
        return None
    return _store(hass).find_pairing_by_token(token)


def _require_glasses_pairing(
    view: HomeAssistantView, request: web.Request, hass: HomeAssistant
) -> tuple[dict[str, Any] | None, web.Response | None]:
    """Shared gate for every glasses proxy view.

    Returns ``(pairing, None)`` on success or ``(None, 401 response)`` on
    failure. Callers must return the error response immediately — this is
    the single place service-executing paths authenticate, so skipping it
    is an obvious review red flag.
    """
    pairing = _glasses_pairing(request, hass)
    if pairing is None:
        return None, view.json_message("invalid token", status_code=401)
    return pairing, None


def _lookup_glasses_token(hass: HomeAssistant, token: Any) -> dict[str, Any] | None:
    """Authenticate a token from a websocket first-frame payload."""
    if not isinstance(token, str) or len(token) < GLASSES_TOKEN_MIN_LENGTH:
        return None
    if any(c in token for c in " \t\r\n"):
        return None
    return _store(hass).find_pairing_by_token(token)


# Room shortcuts displayed by the Stitchell glasses UI. Only these exact
# entity IDs are added, and only when the matching room card is configured.
_ROOM_SHORTCUT_ENTITIES = {
    "living": {"switch.living_room_switch_switch_1", "light.living_room", "light.tv_lights", "light.fireplace_drawer"},
    "kitchen": {"switch.kitchen_switch_switch_1", "light.stitchell_kitchen_lights"},
    "dining": {"switch.island_lights_switch_1", "light.stitchell_island_lights"},
    "master": {"light.stitchell_master_bedroom_lights", "light.stitchell_master_closet_lights"},
    "outdoor": {"switch.tp_link_smart_plug_9ce3_patio_lights", "light.stitchell_front_outdoor_lights", "light.stitchell_back_outdoor_lights", "light.front_patio_1", "light.front_patio_2", "light.front_patio_3"},
    "garage": {"light.stitchell_garage_lights", "sensor.outdoor_front_ram_1500_fuel_remaining", "sensor.outdoor_front_ram_1500_driving_range", "sensor.outdoor_front_ram_1500_12v_battery", "sensor.outdoor_front_ram_1500_odometer", "sensor.outdoor_front_ram_1500_front_left_tire_pressure", "sensor.outdoor_front_ram_1500_front_right_tire_pressure", "sensor.outdoor_front_ram_1500_rear_left_tire_pressure", "sensor.outdoor_front_ram_1500_rear_right_tire_pressure", "sensor.outdoor_front_ram_1500_oil_life", "device_tracker.outdoor_front_ram_1500_location"},
}

# The Home landing page calls the same narrowly scoped lighting scripts as SH-01.
# The shared script accepts a server-selected fixture list, never a caller-supplied
# list or arbitrary script variables. Room controls only exist for configured cards.
_GLASS_HOME_POWER_SCRIPTS = {
    "living": "script.stitchell_hold_living_room",
    "kitchen": "script.stitchell_hold_kitchen",
    "dining": "script.stitchell_hold_dining_room",
    "master": "script.stitchell_hold_room_lights",
    "outdoor": "script.stitchell_hold_room_lights",
    "garage": "script.stitchell_hold_room_lights",
}
_GLASS_HOME_POWER_LIGHTS = {
    "master": ("light.master_1", "light.master_2"),
    "outdoor": (
        "light.permanent_outdoor_lights", "light.front_patio",
        "light.outdoor_wall_light", "light.outdoor_wall_light_2",
        "light.permanent_outdoor_lights_2",
    ),
    "garage": (
        "light.ledvance_rt_rgbw", "light.ledvance_rt_rgbw_6",
        "light.ledvance_rt_rgbw_3", "light.ledvance_rt_rgbw_4",
        "light.ledvance_rt_rgbw_5", "light.ledvance_rt_rgbw_2",
    ),
}
_GLASS_HOME_POWER_TARGETS = frozenset(_GLASS_HOME_POWER_SCRIPTS.values())
_GLASS_HOME_PRESET_ROOMS = {
    "living": "living_room", "kitchen": "kitchen", "dining": "island",
    "master": "master_bedroom_fixtures",
}
_GLASS_HOME_PRESET_LEVELS = {
    "living": {"bright", "relax", "night"},
    "kitchen": {"bright", "relax", "night", "cooking"},
    "dining": {"bright", "relax", "night", "dining_bright", "dinner"},
    "master": {"bright", "relax", "night"},
}
_GLASS_GARAGE_PRESET_TARGETS = frozenset({
    "script.stitchell_garage_workout_mode",
    "script.stitchell_garage_posing_mode",
    "script.stitchell_garage_project_mode",
})
_GLASS_HOME_PRESET_TARGETS = frozenset({
    "script.stitchell_apply_room_preset", "script.stitchell_resume_room_automatic",
}) | _GLASS_GARAGE_PRESET_TARGETS


def _configured_glass_rooms(cards: list[dict[str, Any]]) -> set[str]:
    names = {
        "living": "living room", "kitchen": "kitchen", "dining": "dining room",
        "master": "master bedroom", "outdoor": "outdoor", "garage": "garage",
    }
    return {
        room for card in cards for room, name in names.items()
        if str(card.get("id", "")).lower() == room
        or name in str(card.get("name", "")).lower()
    }


def _glass_home_power_data(
    cards: list[dict[str, Any]], target_eid: str | None, raw_data: dict[str, Any]
) -> dict[str, Any] | None:
    """Validate a room-power request and construct its fixed service payload."""
    for room in _configured_glass_rooms(cards):
        if _GLASS_HOME_POWER_SCRIPTS[room] != target_eid:
            continue
        if room in _GLASS_HOME_POWER_LIGHTS:
            if raw_data == {"room": room}:
                return {"variables": {"lights": list(_GLASS_HOME_POWER_LIGHTS[room])}}
        elif not raw_data:
            return {}
    return None


def _glass_home_preset_data(
    cards: list[dict[str, Any]], target_eid: str | None, raw_data: dict[str, Any]
) -> dict[str, Any] | None:
    configured = _configured_glass_rooms(cards)
    if target_eid in _GLASS_GARAGE_PRESET_TARGETS:
        return {} if "garage" in configured and not raw_data else None
    room = raw_data.get("room")
    if not isinstance(room, str) or room not in configured or room not in _GLASS_HOME_PRESET_ROOMS:
        return None
    actual = _GLASS_HOME_PRESET_ROOMS[room]
    if target_eid == "script.stitchell_resume_room_automatic":
        return {"variables": {"room": actual}} if room != "master" and set(raw_data) == {"room"} else None
    preset = raw_data.get("preset")
    if target_eid == "script.stitchell_apply_room_preset" and isinstance(preset, str) and preset in _GLASS_HOME_PRESET_LEVELS[room] and set(raw_data) == {"room", "preset"}:
        return {"variables": {"room_requested": actual, "preset_requested": preset}}
    return None



def _room_shortcut_ids(cards: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for card in cards:
        name = str(card.get("name", "")).lower()
        card_id = str(card.get("id", "")).lower()
        for room, entities in _ROOM_SHORTCUT_ENTITIES.items():
            if card_id == room or (room == "living" and "living room" in name) or (room == "dining" and "dining room" in name) or (room in ("kitchen", "outdoor", "garage", "master") and room in name):
                out.update(entities)
    return out


def _card_entity_ids(hass: HomeAssistant, cards: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for c in cards:
        for item in c.get("items", []):
            if item.get("type") == "entity" and isinstance(item.get("entity_id"), str):
                out.add(item["entity_id"])
    out.update({"sensor.outdoor_front_ram_1500_fuel_remaining", "sensor.outdoor_front_ram_1500_driving_range", "sensor.outdoor_front_ram_1500_12v_battery", "sensor.outdoor_front_ram_1500_odometer", "sensor.outdoor_front_ram_1500_front_left_tire_pressure", "sensor.outdoor_front_ram_1500_front_right_tire_pressure", "sensor.outdoor_front_ram_1500_rear_left_tire_pressure", "sensor.outdoor_front_ram_1500_rear_right_tire_pressure", "sensor.outdoor_front_ram_1500_oil_life", "device_tracker.outdoor_front_ram_1500_location"})
    # Explicit read-only Home Overview telemetry for paired glasses.
    out.update({"person.matt_stites", "person.lacey_stites", "person.karson_stites", "person.kira_stites", "person.weston", "lock.schlage_connect_smart_deadbolt", "sensor.hallway_hallway_temperature"})
    out.update({"input_number.stitchell_climate_target", "input_boolean.stitchell_movie_mode_active",
                "switch.outdoor_front_ram_1500_engine", "lock.outdoor_front_ram_1500_doors_lock"})
    out.update(s.entity_id for s in hass.states.async_all("light"))
    # Read-only music state for the compact Spotify/speaker page.
    return out | _room_shortcut_ids(cards) | _GLASS_MUSIC_PLAYERS | set(_GLASS_MUSIC_ROOMS.values()) | _GLASS_TVS


def _augment_with_group_meta(hass: HomeAssistant, raw: dict[str, Any]) -> dict[str, Any]:
    """Attach a ``_smart_glasses`` block describing computed group state.

    HA's Light Group helper reports ``unknown`` when any member is
    unreachable, even if the rest are clearly on. The glasses can't fetch
    the member states (they're not on the card, so the scoped /states
    endpoint won't return them), so we precompute here:

      * count reachable members that are on vs off
      * derive ``"on"`` if on_count ≥ off_count among the reachable set
        (a tie leans on — what most users mean by 'the room is on')
      * ``None`` only when *zero* members are reachable

    The block is namespaced under ``_smart_glasses`` so it can't be
    confused with anything HA might add to its own state dict.
    """
    attrs = raw.get("attributes") or {}
    members = attrs.get("entity_id")
    if not (raw["entity_id"].startswith("light.") and isinstance(members, list)):
        return raw

    on_count = off_count = unreachable = 0
    for m in members:
        ms = hass.states.get(m)
        if ms is None or ms.state in ("unavailable", "unknown", "none"):
            unreachable += 1
        elif ms.state == "on":
            on_count += 1
        elif ms.state == "off":
            off_count += 1
        elif ms.attributes.get("brightness"):
            # Some integrations leave state in a weird value but expose
            # brightness; treat non-zero brightness as on.
            on_count += 1
        else:
            off_count += 1

    reachable = on_count + off_count
    derived = None if reachable == 0 else ("on" if on_count >= off_count else "off")
    augmented = dict(raw)
    augmented["_smart_glasses"] = {
        "is_group": True,
        "members": len(members),
        "on": on_count,
        "off": off_count,
        "unreachable": unreachable,
        "derived_state": derived,
    }
    return augmented


def _glance_state_payloads_for_change(
    hass: HomeAssistant,
    cards: list[dict[str, Any]],
    entity_id: str | None,
    new_state: Any,
) -> list[dict[str, Any]]:
    """Build glance websocket payloads for one HA state_changed event.

    A changed entity can require more than one outbound update: if a member
    light changes and a light-group helper that contains it is also pinned to
    a card, the glasses need both the member's new state and the group's
    freshly-derived aggregate state.
    """
    if not entity_id:
        return []

    wanted = _card_entity_ids(hass, cards)
    payloads: list[dict[str, Any]] = []

    if entity_id in wanted:
        payloads.append(
            {
                "type": "state_changed",
                "entity_id": entity_id,
                "new_state": _augment_with_group_meta(hass, new_state.as_dict())
                if new_state
                else None,
            }
        )

    for group_eid in wanted:
        if not group_eid.startswith("light."):
            continue
        group = hass.states.get(group_eid)
        if not group:
            continue
        members = group.attributes.get("entity_id")
        if isinstance(members, list) and entity_id in members:
            payloads.append(
                {
                    "type": "state_changed",
                    "entity_id": group_eid,
                    "new_state": _augment_with_group_meta(hass, group.as_dict()),
                }
            )

    return payloads


# Fixed LG commands mirrored from Stitchell Home's working webOS dashboard.
_GLASS_TVS = frozenset({
    "media_player.lg_webos_tv_oled65c1pub_2",
    "media_player.lg_webos_tv_55qned80uqa",
})
_GLASS_REMOTE_BUTTONS = frozenset({"UP", "DOWN", "LEFT", "RIGHT", "ENTER", "BACK", "HOME", "VOLUMEUP", "VOLUMEDOWN", "MUTE"})
_GLASS_TV_QUICK_SCRIPTS = {
    "script.stitchell_living_room_tv_power": "living",
    "script.stitchell_living_tv_return_to_streaming": "living",
    "script.stitchell_master_bedroom_tv_power": "master",
    "script.stitchell_master_tv_return_to_streaming": "master",
    "script.stitchell_master_bedroom_cbs_news_test": "master",
}
_GLASS_LIVING_NEWS = "automation.stitchell_morning_news_paramount"
_GLASS_INDOOR_LIGHTS = tuple(
    [f"light.living_room_{i}" for i in range(1, 5)]
    + [f"light.island_{i}" for i in range(1, 6)]
    + [f"light.kitchen_{i}" for i in range(1, 7)]
)
_GLASS_ROOM_LIGHTS = {
    "living": tuple(f"light.living_room_{i}" for i in range(1, 5)),
    "kitchen": tuple(f"light.kitchen_{i}" for i in range(1, 7)),
    "dining": tuple(f"light.island_{i}" for i in range(1, 6)),
    "master": ("light.master_1", "light.master_2"),
}
_GLASS_SCENE_LEVELS = {
    "bright": {"color_temp_kelvin": 6500, "brightness_pct": 100},
    "relax": {"color_temp_kelvin": 3000, "brightness_pct": 50},
    "night": {"color_temp_kelvin": 2700, "brightness_pct": 15},
}
_GLASS_INDOOR_PRESETS = {
    "normal": {"color_temp_kelvin": 4000, "brightness_pct": 100},
    "bright": {"color_temp_kelvin": 6500, "brightness_pct": 100},
    "warm": {"color_temp_kelvin": 3000, "brightness_pct": 85},
    "party": {"effect": "Party"},
    "master_bright": {"color_temp_kelvin": 6500, "brightness_pct": 100},
    "master_relax": {"color_temp_kelvin": 3000, "brightness_pct": 50},
    "master_night": {"color_temp_kelvin": 2700, "brightness_pct": 15},
    **{f"{room}_{level}": dict(settings) for room in ("living", "kitchen", "dining", "sync") for level, settings in _GLASS_SCENE_LEVELS.items()},
}
_GLASS_SCENE_ACTIONS = {
    ("script", "turn_on", "script.stitchell_spooky_loop"),
    ("script", "turn_on", "script.stitchell_spooky_stop"),
    ("automation", "trigger", "automation.stitchell_movie_mode_paused"),
    ("automation", "trigger", "automation.stitchell_movie_mode_off"),
}
_GLASS_MUSIC_PLAYERS = frozenset({
    "media_player.spotify_matt", "media_player.kitchen_display",
    "media_player.whole_house", "media_player.master_bedroom_speaker_2",
    "media_player.kiras_room_speaker_2", "media_player.karsons_room_speaker_2",
    "media_player.kids_bedroom_2",
})
# Exact Music Assistant outputs used by Stitchell Music and SH-05.  Read
# scope is separate from the old generic media proxy's command scope.
_GLASS_MUSIC_ROOMS = {
    "living": "media_player.living_room_stitchell_music",
    "bedroom": "media_player.master_bedroom_stitchell_music",
    "kitchen": "media_player.kitchen_display_2",
    "master-speaker": "media_player.master_bedroom_speaker_2",
    "karson": "media_player.karsons_room_speaker_2",
    "kira": "media_player.kiras_room_speaker_2",
    "kids": "media_player.kids_bedroom_2",
    "secondary": "media_player.secondary_bedroom_2",
    "whole-house": "media_player.whole_house_2",
    "compatibility": "media_player.stitchell_music_compatibility",
    "spotify": "media_player.spotify_matt",
}
# Only the two known LG TVs with installed Stitchell Music apps.
_GLASS_MUSIC_TVS = {
    "living": "media_player.lg_webos_tv_oled65c1pub_2",
    "bedroom": "media_player.lg_webos_tv_55qned80uqa",
}
_GLASS_MUSIC_TV_SOURCE = "Stitchell Music"
_GLASS_MUSIC_TV_ACTIONS = frozenset({"open-tv", "wake-tv", "open-link-tv", "wake-link-tv"})
_GLASS_MUSIC_INDIVIDUALS = frozenset(
    eid for key, eid in _GLASS_MUSIC_ROOMS.items()
    if key not in ("whole-house", "compatibility", "spotify")
)
_GLASS_MUSIC_TRANSPORT = {
    "play": ("media_play", 16384),
    "pause": ("media_pause", 1),
    "previous": ("media_previous_track", 16),
    "next": ("media_next_track", 32),
}
_GLASS_MUSIC_VOLUME = {"volume-down": -0.05, "volume-up": 0.05}
_GLASS_MUSIC_IDLE = frozenset({"idle", "on"})
_GLASS_MUSIC_LINK_SOURCE = frozenset({"idle", "on", "playing", "paused"})


def _glass_music_available(state: Any) -> bool:
    return bool(state and state.state not in ("unknown", "unavailable", "off", "standby"))


def _glass_music_supports(state: Any, flag: int) -> bool:
    feat = state.attributes.get("supported_features", 0) if state else 0
    # HA's in-memory media player states use MediaPlayerEntityFeature
    # (an IntFlag/int subclass). JSON turns it into an ordinary integer,
    # but the server reads the original enum. Exclude bool/non-integers.
    return isinstance(feat, int) and not isinstance(feat, bool) and bool(feat & flag)


def _glass_music_members(hass: HomeAssistant, eid: str) -> list[str] | None:
    """Trust only a reciprocal, source-first group of known individual outputs."""
    local = hass.states.get(eid)
    if not _glass_music_available(local):
        return None
    raw = local.attributes.get("group_members") or []
    if not isinstance(raw, (list, tuple)):
        return None
    members = list(raw) or [eid]
    if any(not isinstance(x, str) or x not in _GLASS_MUSIC_INDIVIDUALS for x in members):
        return None
    if eid not in members or len(set(members)) != len(members):
        return None
    for member in members:
        state = hass.states.get(member)
        if not _glass_music_available(state):
            return None
        reported = state.attributes.get("group_members") or []
        if not isinstance(reported, (list, tuple)) or (list(reported) or [member]) != members:
            return None
        if state.attributes.get("group_leader") not in (None, "", members[0]):
            return None
    return members


def _glass_music_plan(hass: HomeAssistant, room: str, action: str, other: str | None = None):
    """Resolve a narrowly allowed operation against current HA state, or reject."""
    eid = _GLASS_MUSIC_ROOMS.get(room)
    state = hass.states.get(eid) if eid else None
    if not eid or not _glass_music_available(state):
        raise ValueError("Music room unavailable")
    if action in _GLASS_MUSIC_VOLUME:
        level = state.attributes.get("volume_level")
        if (not _glass_music_supports(state, 4) or type(level) not in (int, float)
                or not 0 <= level <= 1):
            raise ValueError("Room volume unavailable")
        return ("volume_set", eid, {"volume_level": round(max(0, min(1, level + _GLASS_MUSIC_VOLUME[action])), 2)})
    # A virtual group is a separately configured HA player, never an inferred
    # group leader. Only direct transport, not changing its memberships.
    if room in ("whole-house", "compatibility", "spotify"):
        members = [eid]
        # Avoid controlling a Spotify account when Music Assistant owns playback.
        if room == "spotify" and str(state.attributes.get("source", "")).lower() == "music assistant playback":
            raise ValueError("Select the playing Music Assistant room")
    else:
        members = _glass_music_members(hass, eid)
        if not members:
            raise ValueError("Group not verified; use Stitchell Music")
    leader = hass.states.get(members[0])
    if action in _GLASS_MUSIC_TRANSPORT:
        service, flag = _GLASS_MUSIC_TRANSPORT[action]
        if not _glass_music_supports(leader, flag):
            raise ValueError("Playback control unavailable")
        if action == "play" and leader.state not in ("paused", "idle", "on"):
            raise ValueError("No resumable playback")
        if action in ("pause", "previous", "next") and leader.state not in ("playing", "paused", "buffering"):
            raise ValueError("No active playback")
        return (service, leader.entity_id, {})
    if action not in ("link", "disconnect") or eid not in _GLASS_MUSIC_INDIVIDUALS or members[0] != eid:
        raise ValueError("Select the active group leader")
    dest = _GLASS_MUSIC_ROOMS.get(other) if other else None
    if dest not in _GLASS_MUSIC_INDIVIDUALS or dest == eid:
        raise ValueError("Invalid room")
    dest_state = hass.states.get(dest)
    if not _glass_music_supports(state, 524288) or not _glass_music_supports(dest_state, 524288):
        raise ValueError("Room linking unsupported")
    if action == "disconnect":
        if dest not in members[1:]:
            raise ValueError("Room not linked")
        return ("unjoin", dest, {})
    if (state.state not in _GLASS_MUSIC_LINK_SOURCE or not _glass_music_available(dest_state)
            or dest_state.state not in _GLASS_MUSIC_IDLE or _glass_music_members(hass, dest) != [dest]):
        raise ValueError("Room is busy, offline, or not independently available")
    # Music Assistant allows temporary sync groups before and during playback.
    # Only explicit online idle destinations may be linked; a selected TV must be ready first.
    return ("join", eid, {"group_members": members[1:] + [dest]})


async def _glass_prepare_music_tv(hass: HomeAssistant, room: str, wake: bool) -> None:
    """Open only the selected TV app; never toggle power or start playback."""
    tv = _GLASS_MUSIC_TVS.get(room)
    if not tv:
        raise ValueError("No Stitchell Music TV for this room")
    player = _GLASS_MUSIC_ROOMS[room]
    live = hass.states.get(tv)
    if not _glass_music_available(live):
        if not wake:
            raise ValueError("TV is off; choose Wake TV & open")
        ent = er.async_get(hass).async_get(tv)
        device = dr.async_get(hass).async_get(ent.device_id) if ent and ent.platform == "webostv" and ent.device_id else None
        macs = []
        for kind, address in (device.connections if device else []):
            if kind != "mac" or not isinstance(address, str):
                continue
            mac = address.replace(":", "").replace("-", "").lower()
            if re.fullmatch(r"[0-9a-f]{12}", mac) and mac not in ("0" * 12, "f" * 12):
                macs.append(":".join(mac[i:i+2] for i in range(0, 12, 2)))
        if not macs or not hass.services.has_service("wake_on_lan", "send_magic_packet"):
            raise ValueError("TV wake unavailable; turn it on manually")
        for mac in sorted(set(macs))[:2]:
            await hass.services.async_call("wake_on_lan", "send_magic_packet", {"mac": mac}, blocking=True)
        for _ in range(20):
            await asyncio.sleep(1)
            live = hass.states.get(tv)
            if _glass_music_available(live):
                break
        if not _glass_music_available(live):
            raise ValueError("TV did not reconnect; try again when it is on")
    if live.attributes.get("source") != _GLASS_MUSIC_TV_SOURCE:
        sources = live.attributes.get("source_list") or []
        if not isinstance(sources, (list, tuple)) or _GLASS_MUSIC_TV_SOURCE not in sources:
            raise ValueError("Stitchell Music is not installed or ready on this TV")
        await hass.services.async_call("media_player", "select_source", {"source": _GLASS_MUSIC_TV_SOURCE},
                                       target={"entity_id": tv}, blocking=True)
    for _ in range(16):
        live = hass.states.get(tv)
        if (_glass_music_available(live) and live.attributes.get("source") == _GLASS_MUSIC_TV_SOURCE
                and _glass_music_available(hass.states.get(player))):
            return
        await asyncio.sleep(1)
    raise ValueError("TV app requested; music output not connected yet")


_GLASS_MUSIC_SERVICES = frozenset({"media_play_pause", "media_play", "media_pause", "media_next_track", "media_previous_track", "volume_up", "volume_down", "select_source"})
_GLASS_TV_SOURCES = frozenset({"Netflix", "Disney+", "Prime Video", "Hulu", "Paramount+"})
_GLASS_TV_SERVICES = frozenset({"toggle", "turn_on", "turn_off", "volume_up", "volume_down", "volume_mute", "media_play", "media_pause", "select_source"})


_GLASS_TRUCK_CONTROLS = frozenset({
    ("switch", "turn_on", "switch.outdoor_front_ram_1500_engine"),
    ("switch", "turn_off", "switch.outdoor_front_ram_1500_engine"),
    ("lock", "lock", "lock.outdoor_front_ram_1500_doors_lock"),
    ("lock", "unlock", "lock.outdoor_front_ram_1500_doors_lock"),
    ("button", "press", "button.outdoor_front_ram_1500_lights_horn"),
    ("button", "press", "button.outdoor_front_ram_1500_update_data"),
})


def _service_call_allowed(
    cards: list[dict[str, Any]], domain: str, service: str, target_eid: str | None
) -> bool:
    """A service call is only permitted if it matches something currently
    on a card. Two cases:

    - ``homeassistant.toggle`` against an ``entity`` item with the same
      ``entity_id`` (the implicit "tap the cell" action).
    - A ``call_service`` whose ``domain.service`` and ``target`` exactly
      match an ``action`` item on some card.

    Anything else is rejected — the token can't be used to fire arbitrary
    HA services even if it's leaked from the glasses.
    """
    if not domain or not service:
        return False
    # Hard blocklist: even if an admin added a system-control service to a
    # card, refuse to fire it from the glasses. Cards are vetted, but a
    # leaked token + a one-time misconfig shouldn't be able to reboot HA.
    if _service_blocked(domain, service):
        return False
    # TV commands are limited to the two explicitly configured LG televisions.
    # The command payload itself is validated separately below.
    if (domain, service, target_eid) in _GLASS_TRUCK_CONTROLS:
        return True
    if domain == "script" and service == "turn_on" and target_eid in _GLASS_HOME_POWER_TARGETS:
        return any(_GLASS_HOME_POWER_SCRIPTS[room] == target_eid for room in _configured_glass_rooms(cards))
    if domain == "script" and service == "turn_on" and target_eid in _GLASS_HOME_PRESET_TARGETS:
        configured = _configured_glass_rooms(cards)
        return ("garage" in configured if target_eid in _GLASS_GARAGE_PRESET_TARGETS
                else bool(configured & _GLASS_HOME_PRESET_ROOMS.keys()))
    if domain == "script" and service == "turn_on" and target_eid in _GLASS_TV_QUICK_SCRIPTS:
        return _GLASS_TV_QUICK_SCRIPTS[target_eid] in _configured_glass_rooms(cards)
    if domain == "automation" and service == "trigger" and target_eid == _GLASS_LIVING_NEWS:
        return "living" in _configured_glass_rooms(cards)
    if domain == "light" and service == "turn_on" and target_eid == "light.stitchell_indoor_preset":
        return True
    if (domain, service, target_eid) in _GLASS_SCENE_ACTIONS:
        return True
    if target_eid in _GLASS_MUSIC_PLAYERS and domain == "media_player" and service in _GLASS_MUSIC_SERVICES:
        return True
    if domain == "wake_on_lan" and service == "send_magic_packet" and target_eid == "media_player.lg_webos_tv_oled65c1pub_2":
        return True
    if target_eid in _GLASS_TVS and ((domain == "webostv" and service == "button") or (domain == "media_player" and service in _GLASS_TV_SERVICES)):
        return True
    service_str = f"{domain}.{service}"
    # Room-specific physical switches shown as UI shortcuts are permitted to
    # toggle, but no arbitrary service or entity is exposed to glasses tokens.
    if (service_str == "homeassistant.toggle" and target_eid in _room_shortcut_ids(cards)):
        return True
    for card in cards:
        for item in card.get("items", []):
            t = item.get("type")
            if t == "action" and item.get("action") == service_str:
                # `None == None` covers the "no-target action, no-target call".
                if item.get("target") == target_eid:
                    return True
            elif t == "entity" and item.get("entity_id") == target_eid:
                # Tapping an entity cell allows either the universal
                # ``homeassistant.toggle`` (still works for many domains)
                # OR a natural service from the entity's own domain
                # (scene.turn_on, button.press, cover.toggle, etc.).
                if service_str == "homeassistant.toggle":
                    return True
                entity_domain = target_eid.split(".")[0] if target_eid else ""
                if domain == entity_domain and service in _DOMAIN_TOGGLE_SERVICES.get(
                    entity_domain, frozenset()
                ):
                    return True
    return False


class GlanceCardsView(HomeAssistantView):
    """Cards endpoint for the glasses — same payload as the panel's /cards
    but auth is the glasses session token, not HA login."""

    url = f"{API_PREFIX}/glance/cards"
    name = f"{DOMAIN}:glance_cards"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        _pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        return self.json({"cards": _store(hass).cards})


class GlanceStatesView(HomeAssistantView):
    """States for the entities that appear on cards. Anything not on a card
    is unreachable through this endpoint — the glasses token cannot enumerate
    the rest of HA."""

    url = f"{API_PREFIX}/glance/states"
    name = f"{DOMAIN}:glance_states"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        _pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        wanted = _card_entity_ids(hass, _store(hass).cards)
        out = []
        for eid in wanted:
            s = hass.states.get(eid)
            if s:
                out.append(_augment_with_group_meta(hass, s.as_dict()))
        return self.json(out)


class GlanceCameraSnapshotView(HomeAssistantView):
    """Paired-glasses-only snapshots of two explicitly allowed cameras."""

    url = f"{API_PREFIX}/glance/camera/{{camera_name}}"
    name = f"{DOMAIN}:glance_camera_snapshot"
    requires_auth = False

    _CAMERAS = {
        "front": "camera.front_yard_front_yard_doorbell",
        "living": "camera.living_room_living_room_camera",
    }

    async def get(self, request: web.Request, camera_name: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        _pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        entity_id = self._CAMERAS.get(camera_name)
        if not entity_id:
            return self.json_message("unknown camera", status_code=404)
        state = hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown"):
            return self.json_message("camera unavailable", status_code=503)
        try:
            picture = await async_get_image(hass, entity_id, timeout=10)
        except Exception:
            _LOGGER.exception("Stitchell Glass camera snapshot failed")
            return self.json_message("camera snapshot unavailable", status_code=503)
        return web.Response(
            body=picture.content,
            content_type=picture.content_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )


class GlanceCallServiceView(HomeAssistantView):
    """Scoped service-call proxy. Only services + targets present on a card
    are accepted. Implements both the implicit toggle (when the glasses tap
    an entity cell) and explicit action items.

    Auth is mandatory via ``_require_glasses_pairing`` — this view never
    reaches ``hass.services.async_call`` without a validated pairing token,
    a successful card-scope check, and a per-token rate-limit slot.
    """

    url = f"{API_PREFIX}/glance/call_service"
    name = f"{DOMAIN}:glance_call_service"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        assert pairing is not None  # for type checkers; err path returned above

        token_hash = pairing.get("token_hash")
        if not isinstance(token_hash, str) or not token_hash:
            # Approved pairings always have a hash; treat a corrupt record as
            # unauthenticated rather than proceeding.
            return self.json_message("invalid token", status_code=401)
        if not _call_service_rate_limit_check(hass, token_hash):
            return self.json_message(
                "too many service calls; try again in a minute",
                status_code=429,
            )

        raw = await _read_body_capped(request, max_bytes=4096)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            body: dict[str, Any] = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return self.json_message("invalid json", status_code=400)
        if not isinstance(body, dict):
            return self.json_message("invalid json", status_code=400)

        domain = body.get("domain")
        service = body.get("service")
        if not isinstance(domain, str) or not isinstance(service, str):
            return self.json_message("domain and service must be strings", status_code=400)
        # Only permit a single fixed button field for webOS navigation.
        # All other calls ignore caller-supplied data.
        raw_data = body.get("data") or {}
        if not isinstance(raw_data, dict):
            return self.json_message("invalid service data", status_code=400)
        target = body.get("target") or {}
        if target is not None and not isinstance(target, dict):
            return self.json_message("target must be an object", status_code=400)
        target_eid = target.get("entity_id") if isinstance(target, dict) else None
        if target_eid is not None and not isinstance(target_eid, str):
            return self.json_message("target.entity_id must be a string", status_code=400)

        service_data = {}
        if domain == "script" and service == "turn_on" and target_eid in _GLASS_HOME_POWER_TARGETS:
            power_data = _glass_home_power_data(_store(hass).cards, target_eid, raw_data)
            if power_data is None:
                return self.json_message("invalid room power request", status_code=403)
            service_data = power_data
        elif domain == "script" and service == "turn_on" and target_eid in _GLASS_HOME_PRESET_TARGETS:
            preset_data = _glass_home_preset_data(_store(hass).cards, target_eid, raw_data)
            if preset_data is None:
                return self.json_message("invalid room preset request", status_code=403)
            service_data = preset_data
        elif domain == "script" and service == "turn_on" and target_eid in _GLASS_TV_QUICK_SCRIPTS:
            if raw_data:
                return self.json_message("TV shortcuts accept no parameters", status_code=403)
        elif domain == "automation" and service == "trigger" and target_eid == _GLASS_LIVING_NEWS:
            # Explicit manual CBS News shortcut; the scheduled automation keeps
            # its normal weekday condition. Only this exact target may bypass it.
            if raw_data != {"skip_condition": True}:
                return self.json_message("invalid news shortcut", status_code=403)
            service_data = {"skip_condition": True}
        elif domain == "wake_on_lan" and service == "send_magic_packet":
            if target_eid != "media_player.lg_webos_tv_oled65c1pub_2" or raw_data:
                return self.json_message("invalid TV wake request", status_code=403)
            service_data = {"mac": "64:CB:E9:05:54:36"}
        elif domain == "webostv" and service == "button":
            button = raw_data.get("button")
            if (target_eid not in _GLASS_TVS or button not in _GLASS_REMOTE_BUTTONS
                    or set(raw_data) != {"button"}):
                return self.json_message("invalid TV button", status_code=403)
            service_data = {"button": button}
        elif domain == "media_player" and service == "volume_mute":
            if target_eid not in _GLASS_TVS or raw_data:
                return self.json_message("invalid TV mute", status_code=403)
            current = hass.states.get(target_eid)
            if current is None or current.state in ("unavailable", "unknown"):
                return self.json_message("TV unavailable", status_code=409)
            service_data = {"is_volume_muted": not bool(current.attributes.get("is_volume_muted", False))}
        elif domain == "media_player" and service == "select_source" and target_eid == "media_player.spotify_matt":
            destination = raw_data.get("destination")
            choices = {
                "kitchen": ("kitchen display", "kitchen"),
                "whole_house": ("whole house", "whole_house"),
                "master_bedroom": ("master bedroom speaker", "master bedroom"),
            }
            if destination not in choices or set(raw_data) != {"destination"}:
                return self.json_message("invalid Spotify destination", status_code=403)
            spotify_state = hass.states.get(target_eid)
            available = spotify_state.attributes.get("source_list", []) if spotify_state else []
            if not isinstance(available, list):
                available = []
            wanted = choices[destination]
            matching = next((source for source in available
                             if isinstance(source, str) and source.casefold().strip() in wanted), None)
            if matching is None:
                return self.json_message("Spotify destination not available in source list", status_code=409)
            service_data = {"source": matching}
        elif domain == "media_player" and service == "select_source":
            source = raw_data.get("source")
            if (target_eid not in _GLASS_TVS or not isinstance(source, str)
                    or source not in _GLASS_TV_SOURCES or set(raw_data) != {"source"}):
                return self.json_message("invalid TV source", status_code=403)
            service_data = {"source": source}
        elif domain == "light" and service == "turn_on" and target_eid == "light.stitchell_indoor_preset":
            preset = raw_data.get("preset")
            if not isinstance(preset, str) or preset not in _GLASS_INDOOR_PRESETS or set(raw_data) != {"preset"}:
                return self.json_message("invalid indoor preset", status_code=403)
            service_data = dict(_GLASS_INDOOR_PRESETS[preset])
            target_eid = "light.stitchell_indoor_preset"
        elif domain == "automation" and service == "trigger" and (domain, service, target_eid) in _GLASS_SCENE_ACTIONS:
            if raw_data and raw_data != {"skip_condition": False}:
                return self.json_message("invalid automation options", status_code=403)
            service_data = {"skip_condition": False}
        if (domain, service, target_eid) in _GLASS_TRUCK_CONTROLS and raw_data:
            return self.json_message("vehicle commands accept no parameters", status_code=403)
        if raw_data and not service_data and (domain, service, target_eid) not in _GLASS_SCENE_ACTIONS:
            return self.json_message("unsupported service data", status_code=403)
        if not _service_call_allowed(_store(hass).cards, domain, service, target_eid):
            return self.json_message("service call not permitted by card config", status_code=403)
        # Never send a multi-light preset to disconnected lights; on many HA
        # integrations one unavailable target can fail the entire call.
        if domain == "light" and service == "turn_on" and target_eid == "light.stitchell_indoor_preset":
            preset_targets = (_GLASS_INDOOR_LIGHTS if preset.startswith("sync_") else _GLASS_ROOM_LIGHTS.get(preset.split("_")[0], _GLASS_INDOOR_LIGHTS))
            preset_lights = [eid for eid in preset_targets
                             if (state := hass.states.get(eid)) is not None
                             and state.state not in ("unavailable", "unknown")
                             and (not service_data.get("effect") or
                                  service_data["effect"] in (state.attributes.get("effect_list") or []))]
            if not preset_lights:
                return self.json_message("no compatible indoor lights available", status_code=409)
            service_target = {"entity_id": preset_lights}
        elif domain == "wake_on_lan" and service == "send_magic_packet":
            service_target = {}
        else:
            service_target = {"entity_id": target_eid} if target_eid else {}
        try:
            await hass.services.async_call(
                domain=domain,
                service=service,
                target=service_target,
                service_data=service_data,
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("glance call_service failed")
            return self.json_message("call_service failed", status_code=500)
        return self.json({"ok": True})


# This one-way exception to card scope accepts observations, not commands.
_VECTOR_BACKLOG = "todo.vector_engineering_backlog"
_VECTOR_NOTE_MAX_ITEMS = 200
_VECTOR_NOTE_ID = re.compile(r"[0-9a-f]{32}")


class GlanceMusicActionView(HomeAssistantView):
    """Paired-only fixed Stitchell Music room controls, no arbitrary HA calls."""

    url = f"{API_PREFIX}/glance/music_action"
    name = f"{DOMAIN}:glance_music_action"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        assert pairing is not None
        token_hash = pairing.get("token_hash")
        if not isinstance(token_hash, str) or not token_hash:
            return self.json_message("invalid token", status_code=401)
        if not _csrf_guard(request):
            return self.json_message("cross-origin request", status_code=403)
        if not _call_service_rate_limit_check(hass, token_hash):
            return self.json_message("too many commands", status_code=429)
        raw = await _read_body_capped(request, max_bytes=512)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            return self.json_message("invalid json", status_code=400)
        if not isinstance(body, dict):
            return self.json_message("invalid fields", status_code=400)
        room, action, other = body.get("room"), body.get("action"), body.get("other")
        if (not isinstance(room, str) or room not in _GLASS_MUSIC_ROOMS
                or not isinstance(action, str) or action not in
                (*_GLASS_MUSIC_TRANSPORT, *_GLASS_MUSIC_VOLUME, *_GLASS_MUSIC_TV_ACTIONS, "link", "disconnect")):
            return self.json_message("invalid music command", status_code=400)
        if action in ("link", "disconnect", "open-link-tv", "wake-link-tv"):
            if (set(body) != {"room", "action", "other"} or not isinstance(other, str)
                    or other not in _GLASS_MUSIC_ROOMS):
                return self.json_message("invalid link command", status_code=400)
        elif set(body) != {"room", "action"}:
            return self.json_message("invalid music command fields", status_code=400)
        lock = hass.data[DOMAIN].setdefault("glass_music_lock", asyncio.Lock())
        async with lock:
            _, err = _require_glasses_pairing(self, request, hass)
            if err is not None:
                return err
            # Wait for group state to settle before accepting another operation.
            if time.monotonic() < hass.data[DOMAIN].get("glass_music_group_until", 0):
                return self.json_message("Room connection updating", status_code=409)
            try:
                if action in _GLASS_MUSIC_TV_ACTIONS:
                    linking = action in ("open-link-tv", "wake-link-tv")
                    tv_room = other if linking else room
                    if linking:
                        eid = _GLASS_MUSIC_ROOMS[room]
                        source = hass.states.get(eid)
                        roster = _glass_music_members(hass, eid)
                        if (room == other or eid not in _GLASS_MUSIC_INDIVIDUALS or not roster or roster[0] != eid
                                or source.state not in _GLASS_MUSIC_LINK_SOURCE or not _glass_music_supports(source, 524288)):
                            raise ValueError("Select a ready group leader before opening another TV")
                    await _glass_prepare_music_tv(hass, tv_room, action.startswith("wake"))
                    _, err = _require_glasses_pairing(self, request, hass)
                    if err is not None:
                        return err
                    if not linking:
                        return self.json({"ok": True})
                    if _glass_music_members(hass, eid) != roster:
                        raise ValueError("TV ready; source group changed. Link again.")
                    action = "link"
                service, target, data = _glass_music_plan(hass, room, action, other)
            except ValueError as exc:
                return self.json_message(str(exc), status_code=409)
            except Exception:  # noqa: BLE001
                return self.json_message("TV app connection failed; check the TV before retrying", status_code=503)
            try:
                await hass.services.async_call(
                    "media_player", service, data, target={"entity_id": target}, blocking=True
                )
            except Exception:  # noqa: BLE001
                return self.json_message("Music action failed", status_code=503)
            if action in ("link", "disconnect"):
                hass.data[DOMAIN]["glass_music_group_until"] = time.monotonic() + 3
        return self.json({"ok": True})


# Catalog metadata comes only from the existing Music Assistant connection.
# Opaque, short-lived, pairing/room-bound tickets prevent clients from passing
# arbitrary media URLs or provider identifiers to the playback service.
_GLASS_CATALOG_TYPES = frozenset({"track", "playlist"})
_GLASS_CATALOG_URI = re.compile(r"[a-zA-Z0-9_.-]+://(?:track|playlist)/[a-zA-Z0-9_./:%+\-]+")
_GLASS_CATALOG_PAGE = 20
_GLASS_CATALOG_TTL = 600
_GLASS_CATALOG_MAX_TICKETS = 500


def _glass_catalog_entry(hass: HomeAssistant) -> str:
    entries = hass.config_entries.async_entries("music_assistant")
    loaded = [e.entry_id for e in entries if getattr(e.state, "value", e.state) == "loaded"]
    if len(loaded) != 1:
        raise ValueError("Music Assistant is not connected")
    return loaded[0]


def _glass_catalog_target(hass: HomeAssistant, room: str, entry_id: str) -> tuple[str, tuple[str, ...]] | None:
    eid = _GLASS_MUSIC_ROOMS.get(room)
    state = hass.states.get(eid) if eid else None
    if room == "spotify" or not eid or not _glass_music_available(state):
        return None
    if room in ("whole-house", "compatibility"):
        raw = state.attributes.get("group_members") or []
        if (not isinstance(raw, (list, tuple)) or not raw
                or any(not isinstance(member, str) or member not in _GLASS_MUSIC_INDIVIDUALS for member in raw)
                or len(set(raw)) != len(raw)):
            return None
        members = (eid, *raw)
    else:
        roster = _glass_music_members(hass, eid)
        if not roster:
            return None
        members = tuple(roster)
    registry = er.async_get(hass)
    for member in members:
        ent = registry.async_get(member)
        if not ent or ent.platform != "music_assistant" or ent.config_entry_id != entry_id or ent.disabled_by:
            return None
    target = members[0]
    if not _glass_music_supports(hass.states.get(target), 512):
        return None
    return target, members


def _glass_catalog_item(raw: Any, expected_kind: str) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    kind, uri, name = raw.get("media_type"), raw.get("uri"), raw.get("name")
    if (not isinstance(kind, str) or kind not in _GLASS_CATALOG_TYPES or kind != expected_kind
            or not isinstance(uri, str) or len(uri) > 512
            or not _GLASS_CATALOG_URI.fullmatch(uri) or f"://{kind}/" not in uri
            or not isinstance(name, str) or not name.strip()):
        return None
    artists = raw.get("artists")
    artist = ", ".join(a["name"][:90] for a in artists[:3]
                       if isinstance(a, dict) and isinstance(a.get("name"), str)) if isinstance(artists, list) else ""
    return {"uri": uri, "kind": kind, "name": name[:160], "artist": artist[:160]}


class GlanceMusicCatalogView(HomeAssistantView):
    """Search private catalog metadata and play only a server-issued choice."""

    url = f"{API_PREFIX}/glance/music_catalog"
    name = f"{DOMAIN}:glance_music_catalog"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        assert pairing is not None
        token_hash = pairing.get("token_hash")
        if not isinstance(token_hash, str) or not token_hash:
            return self.json_message("invalid token", status_code=401)
        if not _csrf_guard(request):
            return self.json_message("cross-origin request", status_code=403)
        rates = hass.data[DOMAIN].setdefault("glass_catalog_rates", {})
        if not _sliding_window_allow(rates, token_hash, 15):
            return self.json_message("Too many catalog requests; try again shortly", status_code=429)
        raw = await _read_body_capped(request, max_bytes=1024)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            return self.json_message("invalid json", status_code=400)
        if not isinstance(body, dict):
            return self.json_message("invalid fields", status_code=400)
        op, room = body.get("op"), body.get("room")
        if not isinstance(room, str) or room not in _GLASS_MUSIC_ROOMS or op not in ("search", "library", "select", "refresh"):
            return self.json_message("invalid catalog operation", status_code=400)
        try:
            entry = _glass_catalog_entry(hass)
        except ValueError:
            return self.json_message("Music Assistant is not connected", status_code=503)
        tickets = hass.data[DOMAIN].setdefault("glass_catalog_tickets", {})
        now = time.monotonic()
        for key in list(tickets):
            if tickets[key]["expires"] <= now:
                del tickets[key]
        if op == "refresh":
            # Rebind only the exact item the paired user selected. This does
            # not play music or accept an arbitrary media URI from the client.
            ticket = body.get("ticket")
            if set(body) != {"op", "room", "ticket"} or not isinstance(ticket, str) or len(ticket) > 64:
                return self.json_message("invalid refresh fields", status_code=400)
            item = tickets.get(ticket)
            if (not item or item["pairing"] != token_hash or item["room"] != room or item["entry"] != entry):
                return self.json_message("Selection expired; search again", status_code=409)
            target = _glass_catalog_target(hass, room, entry)
            if target is None:
                return self.json({"playable": False, "queue": False,
                                  "message": "Choose an online Music Assistant output; Spotify is browse-only."})
            if time.monotonic() < hass.data[DOMAIN].get("glass_music_group_until", 0):
                return self.json({"playable": False, "queue": False, "message": "Room connection updating; refresh again."})
            new_ticket = secrets.token_urlsafe(24)
            # Keep original expiry (refreshing cannot extend the selection indefinitely).
            del tickets[ticket]
            tickets[new_ticket] = {**item, "target": target}
            return self.json({"ticket": new_ticket, "playable": True,
                              "queue": hass.states.get(target[0]).state in ("playing", "paused")})
        if op == "select":
            if set(body) != {"op", "room", "ticket", "enqueue"}:
                return self.json_message("invalid selection fields", status_code=400)
            ticket, enqueue = body.get("ticket"), body.get("enqueue")
            if not isinstance(ticket, str) or len(ticket) > 64 or enqueue not in ("play", "add"):
                return self.json_message("invalid selection", status_code=400)
            lock = hass.data[DOMAIN].setdefault("glass_music_lock", asyncio.Lock())
            async with lock:
                _, err = _require_glasses_pairing(self, request, hass)
                if err is not None:
                    return err
                if time.monotonic() < hass.data[DOMAIN].get("glass_music_group_until", 0):
                    return self.json_message("Room connection updating", status_code=409)
                item = tickets.get(ticket)
                if (not item or item["expires"] <= time.monotonic() or item["pairing"] != token_hash
                        or item["room"] != room or item["entry"] != entry):
                    return self.json_message("Selection expired; search again", status_code=409)
                target = _glass_catalog_target(hass, room, entry)
                if target is None or target != item["target"]:
                    return self.json_message("Room or group changed; search again after choosing your output", status_code=409)
                if enqueue == "add" and hass.states.get(target[0]).state not in ("playing", "paused"):
                    return self.json_message("Start playback before adding to the queue", status_code=409)
                # Consume before service execution: a lost response must not
                # replay an action or append the same selection twice.
                del tickets[ticket]
                try:
                    await hass.services.async_call(
                        "music_assistant", "play_media",
                        {"media_id": item["uri"], "media_type": item["kind"], "enqueue": enqueue},
                        target={"entity_id": target[0]}, blocking=True,
                    )
                except Exception:  # noqa: BLE001
                    return self.json_message("Playback not confirmed; check the room and search again", status_code=503)
            return self.json({"ok": True})
        kind = body.get("kind")
        if not isinstance(kind, str) or kind not in _GLASS_CATALOG_TYPES:
            return self.json_message("invalid media type", status_code=400)
        if op == "search":
            query = body.get("q")
            if (set(body) != {"op", "room", "kind", "q"} or not isinstance(query, str)
                    or not 2 <= len(query.strip()) <= 100
                    or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in query)):
                return self.json_message("Enter 2–100 characters", status_code=400)
            service, data, key = "search", {"config_entry_id": entry, "name": query.strip(),
                                            "media_type": [kind], "limit": _GLASS_CATALOG_PAGE}, kind + "s"
        else:
            offset = body.get("offset")
            if (set(body) != {"op", "room", "kind", "offset"} or kind != "playlist"
                    or type(offset) is not int or not 0 <= offset <= 20000):
                return self.json_message("invalid playlist request", status_code=400)
            service, data, key = "get_library", {"config_entry_id": entry, "media_type": "playlist",
                                                 "limit": _GLASS_CATALOG_PAGE, "offset": offset}, "items"
        try:
            result = await hass.services.async_call("music_assistant", service, data, blocking=True, return_response=True)
            rows = result.get(key, [])
            if not isinstance(rows, list):
                raise ValueError("invalid result")
        except Exception:  # noqa: BLE001
            return self.json_message("Music Assistant catalog unavailable", status_code=503)
        _, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        target = _glass_catalog_target(hass, room, entry)
        output = []
        for row in rows[:_GLASS_CATALOG_PAGE]:
            item = _glass_catalog_item(row, kind)
            if not item:
                continue
            while len(tickets) >= _GLASS_CATALOG_MAX_TICKETS:
                tickets.pop(next(iter(tickets)))
            ticket = secrets.token_urlsafe(24)
            tickets[ticket] = {"uri": item["uri"], "kind": item["kind"], "room": room, "entry": entry,
                               "pairing": token_hash, "target": target, "expires": time.monotonic() + _GLASS_CATALOG_TTL}
            output.append({"ticket": ticket, "kind": item["kind"], "name": item["name"], "artist": item["artist"]})
        return self.json({"items": output, "more": op == "library" and len(rows) == _GLASS_CATALOG_PAGE,
                          "playable": target is not None,
                          "queue": bool(target and hass.states.get(target[0]).state in ("playing", "paused"))})


class GlanceVectorNoteView(HomeAssistantView):
    """Submit an observation to the fixed local VECTOR engineering backlog.

    No note listing, arbitrary target, device action, or agent execution is
    exposed. Use a persisted client ID to make a retry safe after a timeout.
    """

    url = f"{API_PREFIX}/glance/vector_note"
    name = f"{DOMAIN}:glance_vector_note"
    requires_auth = False

    async def post(self, request: web.Request) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        pairing, err = _require_glasses_pairing(self, request, hass)
        if err is not None:
            return err
        assert pairing is not None
        token_hash = pairing.get("token_hash")
        if not isinstance(token_hash, str) or not token_hash:
            return self.json_message("invalid token", status_code=401)
        if not _csrf_guard(request):
            return self.json_message("cross-origin request", status_code=403)
        buckets = hass.data[DOMAIN].setdefault("vector_note_rates", {})
        if not _sliding_window_allow(buckets, token_hash, 30):
            return self.json_message("try again in a minute", status_code=429)
        raw = await _read_body_capped(request, max_bytes=2048)
        if raw is None:
            return self.json_message("body too large", status_code=413)
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeError):
            return self.json_message("invalid json", status_code=400)
        if not isinstance(body, dict) or set(body) != {"id", "note"}:
            return self.json_message("invalid note fields", status_code=400)
        note_id, note = body["id"], body["note"]
        if not isinstance(note_id, str) or not _VECTOR_NOTE_ID.fullmatch(note_id):
            return self.json_message("invalid note id", status_code=400)
        if not isinstance(note, str) or not note.strip() or len(note) > 240:
            return self.json_message("invalid note", status_code=400)
        note = note.strip()
        if any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in note):
            return self.json_message("invalid note characters", status_code=400)

        # Serialize duplicate detection and insertion, including concurrent
        # retries from different browser contexts. Do not return note content.
        marker = "VECTOR glasses observation id: " + note_id
        target = {"entity_id": _VECTOR_BACKLOG}
        lock = hass.data[DOMAIN].setdefault("vector_note_lock", asyncio.Lock())
        async with lock:
            _, err = _require_glasses_pairing(self, request, hass)
            if err is not None:
                return err
            state = hass.states.get(_VECTOR_BACKLOG)
            if state is None or state.state in ("unknown", "unavailable"):
                return self.json_message("backlog unavailable", status_code=503)
            try:
                result = await hass.services.async_call(
                    "todo", "get_items", {"status": ["needs_action", "completed"]},
                    target=target, blocking=True, return_response=True,
                )
                items = result[_VECTOR_BACKLOG]["items"]
                if not isinstance(items, list):
                    raise ValueError("invalid todo response")
                for item in items:
                    if item.get("description") == marker:
                        if item.get("summary") != note:
                            return self.json_message("note id conflict", status_code=409)
                        return self.json({"saved": True, "duplicate": True})
                if len(items) >= _VECTOR_NOTE_MAX_ITEMS:
                    return self.json_message("backlog full", status_code=409)
                _, err = _require_glasses_pairing(self, request, hass)
                if err is not None:
                    return err
                await hass.services.async_call(
                    "todo", "add_item", {"item": note, "description": marker},
                    target=target, blocking=True,
                )
            except Exception:  # noqa: BLE001
                # Exception context can include private observation text.
                return self.json_message("backlog unavailable", status_code=503)
        return self.json({"saved": True, "duplicate": False})


class GlanceWebSocketView(HomeAssistantView):
    """Real-time state stream for the glasses.

    Protocol (browser WebSocket API can't set headers, so auth rides on the
    first message — same shape HA's own websocket uses):

        →  {"type": "auth", "access_token": "..."}
        ←  {"type": "auth_ok"} | {"type": "auth_invalid"}

        ←  {"type": "state_changed", "entity_id": ..., "new_state": {...}}
        ←  {"type": "state_changed", "entity_id": ..., "new_state": null}   # removed
        ←  {"type": "ping"}                                                  # keepalive

    Only state_changed events for entity_ids on cards are forwarded.
    """

    url = f"{API_PREFIX}/glance/ws"
    name = f"{DOMAIN}:glance_ws"
    requires_auth = False

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        hass: HomeAssistant = request.app["hass"]
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)

        # First message is auth.
        try:
            first = await ws.receive(timeout=10)
        except Exception:  # noqa: BLE001
            await ws.close()
            return ws
        if first.type != web.WSMsgType.TEXT:
            await ws.close()
            return ws
        try:
            msg = json.loads(first.data)
        except (json.JSONDecodeError, ValueError):
            await ws.send_json({"type": "auth_invalid"})
            await ws.close()
            return ws
        token = msg.get("access_token") or msg.get("token")
        pairing = _lookup_glasses_token(hass, token)
        if not pairing:
            await ws.send_json({"type": "auth_invalid"})
            await ws.close()
            return ws
        await ws.send_json({"type": "auth_ok"})

        @callback
        def state_listener(event):
            payloads = _glance_state_payloads_for_change(
                hass,
                _store(hass).cards,
                event.data.get("entity_id"),
                event.data.get("new_state"),
            )
            for payload in payloads:
                hass.async_create_task(ws.send_json(payload))

        remove = hass.bus.async_listen("state_changed", state_listener)
        try:
            async for incoming in ws:
                if incoming.type == web.WSMsgType.ERROR:
                    break
                # We don't expect any messages after auth, but tolerate pings.
                if incoming.type == web.WSMsgType.TEXT and incoming.data == "ping":
                    await ws.send_str("pong")
        finally:
            remove()
        return ws


class AuditView(HomeAssistantView):
    """Latest audit log entries (newest first). Used by the panel to show
    recent approvals, revocations, and config changes."""

    url = f"{API_PREFIX}/audit"
    name = f"{DOMAIN}:audit"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if err := _panel_admin_error(request):
            return self.json_message(err[0], status_code=err[1])
        hass: HomeAssistant = request.app["hass"]
        return self.json({"audit": _store(hass).audit})


ALL_VIEWS: list[type[HomeAssistantView]] = [
    GlassesAppView,
    FaviconView,
    StitchellIconView,
    MetaWearablesManifestView,
    MetaWearablesIconView,
    StitchellPngIconView,
    PanelJsView,
    PairStartView,
    PairTokenView,
    PairingsListView,
    PairApproveView,
    PairRevokeView,
    CardsView,
    CardsYamlView,
    AuditView,
    # Glasses-token-authenticated proxies — replace the glasses' old direct
    # access to HA's native /api/* with scope-limited equivalents.
    GlanceCardsView,
    GlanceStatesView,
    GlanceCameraSnapshotView,
    GlanceCallServiceView,
    GlanceMusicActionView,
    GlanceMusicCatalogView,
    GlanceVectorNoteView,
    GlanceWebSocketView,
]

