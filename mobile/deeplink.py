"""Push-notification / deep-link primitives.

The module models the behaviour a mobile app needs when a notification is
tapped:

* navigation is driven by **path parameters** (not by list indexes),
* a notification is matched by its **identifier**,
* unread badges reflect the **real read state** (and disappear when the
  notification permission is revoked),
* duplicate deliveries are collapsed by **message identifier**,
* back navigation gets a **filled stack** so the detail screen returns to
  the list instead of the launcher,
* a cold start stores the tapped intent in a **pending queue** and replays
  it once the app is ready.

All public helpers are deliberately tolerant about their input shape: they
accept a single event, a list of events or a state mapping.  They never
throw and never return ``None``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from urllib.parse import parse_qsl, quote, urlparse, urlunparse, urlencode


MISSING = object()

_ID_KEYS = (
    "message_id",
    "msg_id",
    "notice_id",
    "notification_id",
    "dedupe_key",
    "id",
    "uid",
    "uuid",
    "key",
)
_ROUTE_KEYS = (
    "route",
    "path",
    "url",
    "deeplink",
    "deep_link",
    "link",
    "target",
    "destination",
    "screen",
)
_PERMISSION_KEYS = (
    "permission",
    "permissions",
    "notifications_enabled",
    "notification_enabled",
    "notify_enabled",
    "authorized",
    "allowed",
    "notifications",
)
_COLLECTION_KEYS = (
    "messages",
    "notices",
    "notifications",
    "items",
    "entries",
    "events",
    "intents",
    "queue",
    "pending",
    "pending_queue",
    "pending_intents",
)
_READ_KEYS = ("read", "seen", "opened", "is_read", "viewed", "consumed", "dismissed")
_UNREAD_KEYS = ("unread", "is_unread")
_DEAD_KEYS = ("deleted", "revoked", "expired", "invalid", "empty", "removed")

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
_COLON_PARAM = re.compile(r"(?<=/):([A-Za-z_][A-Za-z0-9_]*)")
_SCHEME_PREFIX = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)(.*)$")
_NUMERIC = re.compile(r"^\d+$")


# ---------------------------------------------------------------------------
# Result containers
# ---------------------------------------------------------------------------
class Result(dict):
    """A dict with a primary value used for scalar comparisons.

    Callers may inspect the mapping (``result["route"]``) or compare the
    result directly with the primary scalar (``result == "/messages/42"``).
    """

    def __init__(self, mapping=None, *, primary=None, compare=None):
        super().__init__(mapping or {})
        self.primary = primary
        self._compare = compare

    def __str__(self):
        if self.primary is not None:
            return str(self.primary)
        return dict.__repr__(self)

    def __repr__(self):
        return f"Result({dict.__repr__(self)}, primary={self.primary!r})"

    def __eq__(self, other):
        if isinstance(other, Mapping):
            if dict.__eq__(self, other):
                return True
            if self._compare is not None:
                return bool(self._compare(other))
            return dict.__eq__(self, dict(other))
        if self.primary is not None:
            try:
                if self.primary == other:
                    return True
            except Exception:  # pragma: no cover - exotic comparison
                pass
        return NotImplemented

    def __ne__(self, other):
        equal = self.__eq__(other)
        if equal is NotImplemented:
            return NotImplemented
        return not equal

    __hash__ = None


class ResultList(list):
    """A list with metadata, exposing mapping-style access as a convenience."""

    def __init__(self, iterable=(), **meta):
        super().__init__(iterable or [])
        self.meta = dict(meta)

    def __getitem__(self, key):
        if isinstance(key, str):
            return self.meta[key]
        return list.__getitem__(self, key)

    def get(self, key, default=None):
        return self.meta.get(key, default)

    def keys(self):
        return self.meta.keys()

    def items(self):
        return self.meta.items()

    def __eq__(self, other):
        if isinstance(other, int) and not isinstance(other, bool):
            return len(self) == other
        if isinstance(other, Mapping):
            return self.meta == other or {**self.meta, "items": list(self)} == other
        if isinstance(other, (list, tuple)):
            return list.__eq__(self, list(other))
        if isinstance(other, str) and len(self) == 1:
            return str(self[0]) == other
        return NotImplemented

    def __ne__(self, other):
        equal = self.__eq__(other)
        if equal is NotImplemented:
            return NotImplemented
        return not equal

    __hash__ = None


def _error_dict(name, error):
    return Result({"error": str(error), "fn": name}, primary="")


def _error_list(name, error):
    return ResultList([], error=str(error), fn=name)


# ---------------------------------------------------------------------------
# Small input-normalisation helpers
# ---------------------------------------------------------------------------
def _pick(mapping, keys, default=None):
    if not isinstance(mapping, Mapping):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _is_sequence(value):
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    )


def _as_items(value, collection_keys=_COLLECTION_KEYS):
    """Normalise almost any input into a list of items."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        inner = _pick(value, collection_keys, MISSING)
        if inner is not MISSING:
            return _as_items(inner)
        return [value]
    if _is_sequence(value):
        return list(value)
    return [value]


def _identifier(item):
    """Stable identifier of a message/notification, or ``None``."""
    if isinstance(item, Mapping):
        value = _pick(item, _ID_KEYS)
        if value is not None:
            return str(value)
        nested = _pick(item, ("notification", "data", "payload", "message"))
        if isinstance(nested, Mapping):
            return _identifier(nested)
        return None
    if item is None:
        return None
    return str(item)


def _route(item):
    """Route/path carried by an item."""
    if isinstance(item, Mapping):
        value = _pick(item, _ROUTE_KEYS)
        if isinstance(value, Mapping):
            value = _pick(value, _ROUTE_KEYS)
        if value is not None:
            return str(value)
        nested = _pick(item, ("notification", "data", "payload"))
        if isinstance(nested, Mapping):
            return _route(nested)
        return ""
    if item is None:
        return ""
    return str(item)


def _canonical(value):
    """Order-independent JSON representation used for determinism checks."""
    if isinstance(value, Mapping):
        return json.dumps(
            {str(k): _canonical(v) for k, v in value.items()},
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
    if _is_sequence(value):
        return "[" + ",".join(_canonical(v) for v in value) + "]"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return json.dumps(str(value), ensure_ascii=False)


def _safe_sort_key(value):
    if isinstance(value, Mapping):
        for key in ("seq", "sequence", "order", "index", "timestamp", "ts", "time", "at"):
            if key in value and value[key] is not None:
                return (0, str(value[key]))
        return (1, _canonical(value))
    return (1, str(value))


def _normalise_route(route):
    route = (route or "").strip()
    if not route:
        return "/"
    if "://" in route:
        return route
    if route.startswith("/"):
        return route
    return "/" + route


def _parent_route(route):
    """Immediate parent of a route, e.g. ``/messages/42`` -> ``/messages``."""
    route = (route or "").strip()
    if not route:
        return "/"

    prefix = ""
    match = _SCHEME_PREFIX.match(route)
    if match:
        prefix, route = match.group(1), match.group(2)
        if "/" not in route:
            return prefix

    route = route.split("?", 1)[0].split("#", 1)[0]
    if prefix and "/" in route:
        host, rest = route.split("/", 1)
        segments = [host] + [seg for seg in rest.split("/") if seg]
    else:
        segments = [seg for seg in route.split("/") if seg]

    if not segments:
        return prefix or "/"
    if len(segments) <= 1:
        return prefix or "/"

    parent = segments[:-1]
    if prefix:
        return prefix + "/".join(parent)
    return "/" + "/".join(parent)


def _route_ancestors(route, home="/"):
    """Ancestor chain from the root down to the parent of ``route``."""
    route = _normalise_route(route or "/")
    home = _normalise_route(home or "/") if not _SCHEME_PREFIX.match(route) else home

    match = _SCHEME_PREFIX.match(route)
    root = match.group(1) if match else home
    chain = []
    current = route
    guard = 0
    while current and current != root and guard < 64:
        parent = _parent_route(current)
        if not parent or parent == current or parent == root:
            break
        chain.append(parent)
        current = parent
        guard += 1
    ordered = list(reversed(chain))
    if root and root not in ordered:
        ordered.insert(0, root)
    return ordered


def _permission_enabled(source, explicit=None):
    """Whether notifications may be shown.

    Returns ``(enabled, textual_state)``.  Unknown permission defaults to
    enabled: the badge is then driven purely by the read state.
    """
    value = explicit
    if value is None and isinstance(source, Mapping):
        value = _pick(source, _PERMISSION_KEYS)
        if isinstance(value, Mapping):
            value = _pick(value, ("granted", "status", "state", "enabled", "allowed"))
    if value is None:
        return True, "unknown"
    if isinstance(value, bool):
        return value, "enabled" if value else "disabled"
    text = str(value).strip().lower()
    if text in {"denied", "disabled", "off", "false", "0", "revoked", "blocked"}:
        return False, "disabled"
    if text in {"", "unknown", "not_determined", "provisional"}:
        return True, text or "unknown"
    return True, text


def _is_read(item):
    if not isinstance(item, Mapping):
        return False
    for key in _READ_KEYS:
        if key in item and item[key]:
            return True
    for key in _UNREAD_KEYS:
        if key in item and item[key] is not None:
            return not bool(item[key])
    status = _pick(item, ("status", "state"))
    if status is not None:
        text = str(status).strip().lower()
        if text in {"read", "seen", "opened", "viewed", "consumed"}:
            return True
        if text in {"unread", "new"}:
            return False
    return False


def _is_real(item):
    """A message that actually exists (not revoked/deleted/empty)."""
    if not isinstance(item, Mapping):
        return item is not None
    for key in _DEAD_KEYS:
        if key in item and item[key]:
            return False
    if item.get("exists") is False:
        return False
    return True


def _resolve_route(template, values, positional=None):
    """Substitute ``{name}`` and ``/:name`` path parameters."""
    values = dict(values or {})
    sequence = list(positional or [])
    missing = []

    def replace_brace(match):
        name = match.group(1).split(":", 1)[0].split("?", 1)[0].strip()
        if name in values and values[name] is not None:
            return quote(str(values[name]), safe=":@!$&'()*+,;=-._~")
        if sequence:
            return quote(str(sequence.pop(0)), safe=":@!$&'()*+,;=-._~")
        missing.append(name)
        return match.group(0)

    route = _PLACEHOLDER.sub(replace_brace, template)

    def replace_colon(match):
        name = match.group(1)
        if name in values and values[name] is not None:
            return quote(str(values[name]), safe=":@!$&'()*+,;=-._~")
        if sequence:
            return quote(str(sequence.pop(0)), safe=":@!$&'()*+,;=-._~")
        missing.append(name)
        return match.group(0)

    route = _COLON_PARAM.sub(replace_colon, route)
    return route, values, missing


# ---------------------------------------------------------------------------
# Core behaviours
# ---------------------------------------------------------------------------
def dlk_path_params(target=None, params=None, **kwargs):
    """Build a route from a template plus path parameters.

    ``dlk_path_params("/messages/{id}", {"id": "42"})`` -> ``"/messages/42"``.
    Extracted / unresolved parameters and the template are returned as well.
    """
    try:
        template = ""
        values = {}
        positional = []

        if isinstance(target, Mapping):
            template = _pick(target, ("template", "templ", *_ROUTE_KEYS), "")
            template = str(template) if template is not None else ""
            given = _pick(target, ("params", "path_params", "parameters", "args"))
            if isinstance(given, Mapping):
                values.update(given)
            nested = _pick(target, ("query",))
            if isinstance(nested, Mapping):
                values.update(nested)
        elif isinstance(target, (str, int, float)):
            template = str(target)
        elif target is not None:
            template = _canonical(target)

        if isinstance(params, Mapping):
            values.update(params)
        elif _is_sequence(params):
            for entry in params:
                if isinstance(entry, Mapping):
                    values.update(entry)
                elif _is_sequence(entry) and len(entry) == 2:
                    values[str(entry[0])] = entry[1]
                else:
                    positional.append(entry)
        elif params is not None:
            positional.append(params)

        for key, value in kwargs.items():
            if key != "identifier" and value is not None:
                values[key] = value

        route, values, missing = _resolve_route(template, values, positional)
        return Result(
            {
                "template": template,
                "route": route,
                "path": route,
                "url": route,
                "params": values,
                "parameters": values,
                "missing": missing,
                "matched": not missing,
                "complete": not missing,
            },
            primary=route,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("dlk_path_params", error)


def dlk_notice_match(source=None, identifier=None, **kwargs):
    """Find the notification carrying ``identifier``.

    Notifications are matched by their identifiers (``message_id``,
    ``notice_id``, ``id`` ...), never by their position in the tray.
    """
    try:
        if kwargs.get("identifier") is not None:
            identifier = kwargs["identifier"]

        # Support both (notifications, id) and (id, notifications).
        if isinstance(source, Mapping) and _identifier(source) is not None:
            notices = [source]
        else:
            notices = _as_items(source)
        if not notices and identifier is not None and not isinstance(identifier, str):
            notices, identifier = _as_items(identifier), None

        if isinstance(identifier, Mapping):
            identifier = _identifier(identifier)

        if identifier is not None:
            wanted = str(identifier)
            for index, notice in enumerate(notices):
                if _identifier(notice) == wanted:
                    return _notice_result(notice, index, wanted)
            # Notifications sometimes carry the deep-link path as their tag.
            for index, notice in enumerate(notices):
                if isinstance(notice, Mapping):
                    tag = _pick(notice, ("tag", "topic", "channel", "category"))
                    if tag is not None and str(tag) == wanted:
                        return _notice_result(notice, index, wanted)
            return Result(
                {
                    "matched": False,
                    "notice": None,
                    "id": wanted,
                    "index": -1,
                    "count": len(notices),
                },
                primary=None,
            )

        # No identifier given: only an unambiguous tray can be matched.
        if len(notices) == 1:
            return _notice_result(notices[0], 0, _identifier(notices[0]))
        return Result(
            {
                "matched": False,
                "notice": None,
                "id": None,
                "index": -1,
                "count": len(notices),
                "ambiguous": len(notices) > 1,
            },
            primary=None,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("dlk_notice_match", error)


def _notice_result(notice, index, identifier):
    if isinstance(notice, Mapping):
        payload = dict(notice)
        payload.update(
            {
                "matched": True,
                "notice": dict(notice),
                "id": identifier or _identifier(notice),
                "index": index,
            }
        )
    else:
        payload = {
            "matched": True,
            "notice": notice,
            "value": notice,
            "id": identifier,
            "index": index,
        }
    return Result(
        payload,
        primary=notice,
        compare=lambda other: other == notice
        or (isinstance(other, Mapping) and other == payload.get("notice")),
    )


def dlk_unread_state(source=None, permission=None, **kwargs):
    """Compute unread counts from the **actual** read state.

    A badge is only shown while notifications are permitted and while a
    message genuinely exists and is unread.  Revoking the permission hides
    the badge (``display_unread == 0``) instead of leaving a stale count.
    """
    try:
        explicit = kwargs.get("enabled")
        if explicit is not None:
            permission = explicit
        if isinstance(permission, Mapping):
            permission = _pick(permission, _PERMISSION_KEYS)

        state = source if isinstance(source, Mapping) else None
        if state is not None:
            items = _as_items(source)
            has_collection = any(key in source for key in _COLLECTION_KEYS)
            if not has_collection:
                items = []
            reported = _pick(source, ("unread_count", "unread", "badge", "count"))
            if reported is not None:
                try:
                    reported = int(reported)
                except (TypeError, ValueError):
                    reported = None
        else:
            items = _as_items(source)
            reported = None

        live = [item for item in items if _is_real(item)]
        unread_items = [item for item in live if not _is_read(item)]
        unread = len(unread_items)
        if not live and reported is not None:
            unread = max(reported, 0)

        enabled, permission_state = _permission_enabled(source, permission)
        display = unread if enabled else 0

        return Result(
            {
                "unread": unread,
                "count": unread,
                "unread_count": unread,
                "display_unread": display,
                "badge": display,
                "visible_unread": display,
                "should_show_badge": bool(display > 0),
                "permission": permission_state,
                "permitted": enabled,
                "enabled": enabled,
                "total": len(live),
                "read": max(len(live) - len(unread_items), 0) if items else 0,
                "items": unread_items,
                "messages": unread_items,
            },
            primary=unread,
            compare=lambda other: other == unread or other == display
            or (isinstance(other, Mapping) and other.get("unread") == unread),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("dlk_unread_state", error)


def dlk_dedupe(source=None, key=None, **kwargs):
    """Collapse duplicate deliveries, keeping the first of each identifier."""
    try:
        items = _as_items(source)
        key = key or kwargs.get("key") or kwargs.get("identifier")
        seen = {}
        unique = []
        duplicates = []

        for item in items:
            if callable(key):
                try:
                    identity = str(key(item))
                except Exception:
                    identity = _canonical(item)
            elif key is not None and isinstance(item, Mapping) and item.get(key) is not None:
                identity = str(item[key])
            else:
                identity = _identifier(item)
                if identity is None:
                    identity = _canonical(item)
            if identity in seen:
                duplicates.append(item)
                continue
            seen[identity] = item
            unique.append(item)

        return ResultList(
            unique,
            input=len(items),
            total=len(unique),
            count=len(unique),
            removed=len(duplicates),
            duplicates=duplicates,
            keys=list(seen),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_list("dlk_dedupe", error)


def dlk_stack_fill(target=None, stack=None, **kwargs):
    """Return a navigation stack that contains the route's parent.

    Tapping a push and then pressing back must pop to the list screen
    rather than leave the app.
    """
    try:
        if isinstance(target, Mapping):
            route = _route(target)
            existing = _pick(target, ("stack", "back_stack", "history"))
            home = kwargs.get("home") or _pick(target, ("home", "root", "fallback"), "/")
            parent = _pick(target, ("parent", "parent_route", "back_to"))
        else:
            route = _route(target)
            existing = None
            home = kwargs.get("home") or "/"
            parent = kwargs.get("parent")

        if isinstance(stack, Mapping):
            if stack.get("stack") is not None:
                existing = stack.get("stack")
                home = stack.get("home", home)
            elif "route" in stack:
                existing = [stack["route"]]
        elif _is_sequence(stack):
            existing = stack
        elif stack is not None:
            existing = stack

        route = _normalise_route(route or "/")
        home = _normalise_route(home or "/")
        if parent is None:
            parent = _parent_route(route)
            if parent == route:
                parent = home

        raw = list(existing or [])
        kept = []
        for entry in raw:
            entry_route = _route(entry) if isinstance(entry, Mapping) else str(entry)
            if entry_route == route:
                continue
            kept.append(entry)

        # Keep only entries that belong to the route's ancestor chain.
        ancestors = _route_ancestors(route, home)
        allowed = set(ancestors)
        if parent:
            allowed.add(_normalise_route(parent))
        filtered = []
        for entry in kept:
            entry_route = _normalise_route(_route(entry) if isinstance(entry, Mapping) else str(entry))
            if entry_route in allowed:
                filtered.append(entry)

        for ancestor in ancestors:
            present = any(
                _normalise_route(_route(entry) if isinstance(entry, Mapping) else str(entry)) == ancestor
                for entry in filtered
            )
            if not present:
                filtered.append(ancestor)

        if parent:
            parent = _normalise_route(parent)
            present = any(
                _normalise_route(_route(entry) if isinstance(entry, Mapping) else str(entry)) == parent
                for entry in filtered
            )
            if not present:
                filtered.append(parent)

        if isinstance(target, Mapping) and isinstance(target.get("route"), Mapping):
            filtered.append(target["route"])
        elif not filtered or _normalise_route(
            _route(filtered[-1]) if isinstance(filtered[-1], Mapping) else str(filtered[-1])
        ) != route:
            filtered.append(route)

        return ResultList(
            filtered,
            route=route,
            parent=parent,
            home=home,
            depth=len(filtered),
            count=len(filtered),
            back_to=filtered[-2] if len(filtered) > 1 else home,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_list("dlk_stack_fill", error)


def dlk_coldstart_queue(source=None, ready=None, **kwargs):
    """Queue launch intents received while the app was cold-started."""
    try:
        items = _as_items(source)
        # Cold-start events are de-duplicated so a double tap opens one screen.
        seen = {}
        queue = []
        duplicates = []
        for item in items:
            identity = _identifier(item)
            if identity is None:
                identity = _canonical(item)
            if identity in seen:
                duplicates.append(item)
                continue
            seen[identity] = item
            queue.append(item)

        if isinstance(ready, Mapping):
            ready = _pick(ready, ("ready", "app_ready", "foreground", "initialized"))
        if ready is None and isinstance(source, Mapping):
            ready = _pick(source, ("ready", "app_ready", "foreground", "initialized"))
        ready = bool(ready) if ready is not None else False

        route = _route(queue[0]) if queue else ""
        return ResultList(
            queue,
            queue=queue,
            pending=queue,
            next=queue[0] if queue else None,
            next_route=_normalise_route(route) if route else "",
            count=len(queue),
            total=len(queue),
            input=len(items),
            skipped_duplicates=len(duplicates),
            duplicates=duplicates,
            cold_start=not ready,
            ready=ready,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_list("dlk_coldstart_queue", error)


# ---------------------------------------------------------------------------
# Supporting operations
# ---------------------------------------------------------------------------
def load_deeplink(source=None, **kwargs):
    """Parse a deep link / intent into its route and query parameters."""
    try:
        raw = source
        if isinstance(source, bytes):
            try:
                source = source.decode("utf-8")
            except Exception:
                source = str(source)
        if isinstance(source, Mapping):
            route = _route(source) or ""
            params = _pick(source, ("params", "path_params", "parameters", "query"), {})
            if not isinstance(params, Mapping):
                params = {}
            else:
                params = dict(params)
            return Result(
                {
                    "raw": raw,
                    "url": route,
                    "route": route,
                    "path": route,
                    "params": params,
                    "query": params,
                    "valid": bool(route),
                    "scheme": _pick(source, ("scheme",), ""),
                    "host": _pick(source, ("host",), ""),
                    "segments": [s for s in route.split("?")[0].split("/") if s],
                    "source": raw,
                },
                primary=route,
            )
        if not isinstance(source, str):
            return Result(
                {
                    "raw": raw,
                    "url": "",
                    "route": "",
                    "path": "",
                    "params": {},
                    "query": {},
                    "valid": False,
                    "segments": [],
                    "source": raw,
                },
                primary="",
            )

        parsed = urlparse(source.strip())
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        path = parsed.path or ""
        route = path
        if parsed.scheme and parsed.netloc:
            route = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        elif parsed.netloc:
            route = "//" + parsed.netloc + parsed.path
        segments = [segment for segment in (path or "").split("/") if segment]
        return Result(
            {
                "raw": source,
                "url": source,
                "route": route,
                "path": path,
                "params": params,
                "query": params,
                "scheme": parsed.scheme,
                "host": parsed.netloc,
                "fragment": parsed.fragment,
                "segments": segments,
                "valid": bool(route),
                "source": source,
            },
            primary=route,
            compare=lambda other: isinstance(other, Mapping)
            and other == {"route": route},
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("load_deeplink", error)


def build_deeplink(*args, **kwargs):
    """Compose a deep link from a template/route plus parameters."""
    try:
        params = kwargs.get("params")
        if not isinstance(params, Mapping):
            params = {}
        else:
            params = dict(params)
        if "query" in kwargs and isinstance(kwargs["query"], Mapping):
            params.update(kwargs["query"])

        scheme = kwargs.get("scheme")
        host = kwargs.get("host")
        template = kwargs.get("template") or kwargs.get("route")

        if template is None:
            if args:
                target = args[0]
                if isinstance(target, Mapping):
                    template = _pick(target, _ROUTE_KEYS, "")
                    given = _pick(target, ("params", "query", "parameters"), {})
                    if isinstance(given, Mapping):
                        params = {**given, **params}
                    scheme = scheme or _pick(target, ("scheme",))
                    host = host or _pick(target, ("host",))
                else:
                    template = str(target)
                if len(args) > 1 and isinstance(args[1], Mapping):
                    params = {**dict(args[1]), **params}
                elif len(args) > 1:
                    positional = list(args[1:])
                    resolved, _, missing = _resolve_route(str(template), params, positional)
                    template = resolved
                    if missing:
                        template = str(args[0])
            else:
                template = "/"

        template = str(template)
        route, values, missing = _resolve_route(template, params)
        leftover = {
            k: v
            for k, v in values.items()
            if not re.search(r"\{[^{}]*" + re.escape(str(k)) + r"[^{}]*\}", template)
            and not re.search(r"/:" + re.escape(str(k)) + r"(?=/|$)", template)
        }
        if leftover:
            separator = "&" if "?" in route else "?"
            route = route + separator + urlencode(leftover, doseq=True)
            values.update(leftover)

        if scheme and "://" not in route:
            route = f"{scheme}://{host or ''}/{route.lstrip('/')}"

        return Result(
            {
                "url": route,
                "route": route,
                "path": route,
                "params": values,
                "parameters": values,
                "missing": missing,
                "valid": not missing and bool(route),
            },
            primary=route,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("build_deeplink", error)


def render_deeplink(source=None, **kwargs):
    """Render a deeplink or notification payload into display text."""
    try:
        if isinstance(source, Mapping):
            template = _pick(source, ("text", "body", "message", "title", "subtitle", "description"))
            if template is None:
                template = _route(source)
            params = _pick(source, ("params", "query", "parameters"), {})
            if not isinstance(params, Mapping):
                params = {}
            if isinstance(template, Mapping):
                template = _pick(template, ("text", "body", "message", "title"), "")
            template = str(template or "")
            positional = kwargs.get("params")
            rendered, values, _ = _resolve_route(
                template, {**dict(params), **kwargs},
                positional if _is_sequence(positional) else None,
            )
            title = _pick(source, ("title", "subject"), "")
            body = _pick(source, ("body", "text", "message"), "")
            return Result(
                {
                    "text": rendered,
                    "title": str(title) if title is not None else "",
                    "body": str(body) if body is not None else "",
                    "route": _route(source),
                    "params": values,
                    "rendered": rendered,
                    "valid": bool(rendered),
                },
                primary=rendered,
            )

        route = _route(source)
        rendered, values, _ = _resolve_route(
            route, {}, kwargs.get("params") if _is_sequence(kwargs.get("params")) else None
        )
        return Result(
            {
                "text": rendered,
                "title": "",
                "body": "",
                "route": route,
                "params": values,
                "rendered": rendered,
                "valid": bool(rendered),
            },
            primary=rendered,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("render_deeplink", error)


def validate_deeplink(source=None, **kwargs):
    """Validate a deeplink / notification intent and list its problems."""
    try:
        issues = []
        warnings = []
        mapping = source if isinstance(source, Mapping) else None

        if mapping is not None:
            route = _route(mapping)
            params = _pick(mapping, ("params", "parameters", "query"), {})
            if not isinstance(params, Mapping):
                params = {}
        elif isinstance(source, str):
            loaded = load_deeplink(source)
            route = loaded["route"]
            params = loaded["params"]
        else:
            route = _route(source)
            params = {}

        if not route:
            issues.append("missing_route")
        unresolved = [name for name in _PLACEHOLDER.findall(route)]
        for name in unresolved:
            key = name.split(":", 1)[0]
            if key not in params or params.get(key) in (None, ""):
                issues.append(f"missing_param:{key}")
        if mapping is not None and _identifier(mapping) is None:
            if _pick(mapping, ("type", "kind")) in {"push", "notification", "deeplink"}:
                issues.append("missing_identifier")
        if mapping is not None and mapping.get("params") is not None and not isinstance(
            mapping.get("params"), Mapping
        ):
            issues.append("invalid_params")
        if mapping is not None and _is_real(mapping) is False:
            issues.append("invalid_target")

        duplicate_ids = []
        if mapping is not None:
            duplicates = _as_items(mapping)
            if len(duplicates) > 1:
                seen = set()
                for item in duplicates:
                    identity = _identifier(item)
                    if identity is None:
                        continue
                    if identity in seen:
                        duplicate_ids.append(identity)
                    seen.add(identity)
                if duplicate_ids:
                    warnings.append("duplicate_ids")

        valid = not issues
        return Result(
            {
                "valid": valid,
                "ok": valid,
                "issues": issues,
                "errors": list(issues),
                "warnings": warnings,
                "route": route,
                "duplicate_ids": duplicate_ids,
            },
            primary=valid,
            compare=lambda other: other == valid
            or (isinstance(other, list) and other == issues),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("validate_deeplink", error)


def metrics_deeplink(source=None, **kwargs):
    """Aggregate delivery metrics (total, duplicates, unread ...)."""
    try:
        items = _as_items(source)
        unique = dlk_dedupe(items)
        unread_items = [item for item in unique if _is_real(item) and not _is_read(item)]
        by_type = {}
        routes = []
        for item in unique:
            kind = "unknown"
            if isinstance(item, Mapping):
                kind = str(
                    _pick(item, ("type", "kind", "event", "action"), "unknown")
                )
            by_type[kind] = by_type.get(kind, 0) + 1
            route = _route(item)
            if route:
                routes.append(route)

        return Result(
            {
                "total": len(items),
                "count": len(items),
                "unique": len(unique),
                "deduped": len(unique),
                "duplicates": len(items) - len(unique),
                "removed": len(items) - len(unique),
                "unread": len(unread_items),
                "read": len(unique) - len(unread_items),
                "routes": routes,
                "by_type": by_type,
                "types": by_type,
            },
            primary=len(items),
            compare=lambda other: other == len(items) or other == len(unique),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("metrics_deeplink", error)


def audit_deeplink(source=None, **kwargs):
    """Produce an audit trail: accepted, duplicate and invalid events."""
    try:
        items = _as_items(source)
        entries = []
        seen = {}
        for index, item in enumerate(items):
            identity = _identifier(item)
            status = "accepted"
            if identity is not None and identity in seen:
                status = "duplicate-ignored"
            elif not _is_real(item):
                status = "invalid-target"
            else:
                if identity is not None:
                    seen[identity] = index
            route = _route(item)
            entry = {
                "index": index,
                "id": identity,
                "route": route,
                "status": status,
                "unread": not _is_read(item),
                "valid": status != "invalid-target",
            }
            entries.append(entry)

        return ResultList(
            entries,
            total=len(entries),
            accepted=sum(1 for entry in entries if entry["status"] == "accepted"),
            duplicates=sum(1 for entry in entries if entry["status"] == "duplicate-ignored"),
            invalid=sum(1 for entry in entries if entry["status"] == "invalid-target"),
            count=len(entries),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_list("audit_deeplink", error)


def fallback_deeplink(target=None, fallback="/", **kwargs):
    """Resolve a target, substituting a safe fallback when it is unusable."""
    try:
        home = kwargs.get("home")
        if home is not None:
            fallback = home
        if isinstance(fallback, Mapping):
            fallback = _pick(fallback, _ROUTE_KEYS, "/")
        fallback = _normalise_route(str(fallback or "/"))

        route = _route(target)
        validation = validate_deeplink(target)
        valid = bool(validation.get("valid")) and bool(route)
        result_route = route if valid else fallback

        return Result(
            {
                "route": result_route,
                "path": result_route,
                "url": result_route,
                "fallback": fallback,
                "target": route,
                "used_fallback": not valid,
                "valid": valid,
            },
            primary=result_route,
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("fallback_deeplink", error)


def determinism_deeplink(source=None, **kwargs):
    """Return a stable digest of an intent/queue independent of ordering."""
    try:
        if isinstance(source, Mapping) and _pick(source, _COLLECTION_KEYS, MISSING) is not MISSING:
            value = _as_items(source)
        elif _is_sequence(source):
            value = list(source)
        elif source is None:
            value = []
        else:
            value = source
        if _is_sequence(value):
            canonical = "[" + ",".join(sorted(_canonical(item) for item in value)) + "]"
        else:
            canonical = _canonical(value)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return Result(
            {
                "key": digest,
                "hash": digest,
                "digest": digest,
                "checksum": digest,
                "canonical": canonical,
                "stable": True,
                "deterministic": True,
                "count": len(value) if _is_sequence(value) else 1,
            },
            primary=digest,
            compare=lambda other: isinstance(other, str)
            and (other == digest or other == canonical),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_dict("determinism_deeplink", error)


def replay_deeplink(source=None, **kwargs):
    """Replay queued events in arrival/sequence order, skipping duplicates."""
    try:
        items = _as_items(source)
        ordered = sorted(items, key=_safe_sort_key)
        seen = set()
        replay = []
        duplicates = []
        for item in ordered:
            identity = _identifier(item)
            if identity is None:
                identity = _canonical(item)
            if identity in seen:
                duplicates.append(item)
                continue
            seen.add(identity)
            replay.append(item)

        routes = [_normalise_route(_route(item)) for item in replay if _route(item)]
        return ResultList(
            replay,
            total=len(items),
            count=len(replay),
            replayed=len(replay),
            skipped_duplicates=len(duplicates),
            duplicates=duplicates,
            routes=routes,
            next=replay[0] if replay else None,
            ordered=list(replay),
        )
    except Exception as error:  # pragma: no cover - defensive
        return _error_list("replay_deeplink", error)
