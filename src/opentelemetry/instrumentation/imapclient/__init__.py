# Copyright The OpenTelemetry Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
OpenTelemetry instrumentation for `IMAPClient`_.

.. _IMAPClient: https://imapclient.readthedocs.io/

Usage
-----

.. code-block:: python

    from imapclient import IMAPClient
    from opentelemetry.instrumentation.imapclient import IMAPClientInstrumentor

    IMAPClientInstrumentor().instrument()

    client = IMAPClient("imap.example.com", port=993, ssl=True)
    client.login("user@example.com", "password")
    client.select_folder("INBOX")
    messages = client.search(["NOT", "DELETED"])
    data = client.fetch(messages, ["RFC822"])
    client.logout()

Optional configuration
-----------------------

.. code-block:: python

    from opentelemetry.instrumentation.imapclient import (
        IMAPClientInstrumentor,
        IMAPInstrumentationConfig,
    )

    IMAPClientInstrumentor().instrument(
        config=IMAPInstrumentationConfig(
            categories={
                "session": True,
                "folders": True,
                "search": True,
                "fetch": True,
                "message_ops": True,
                "flags": True,
                "idle": False,
                "vendor_extensions": False,
            },
            detail_level="standard",
            capture_folders=True,
            capture_counts=True,
            capture_capabilities=False,
            capture_search_keys=True,
            capture_flag_values=True,
        ),
    )

Optional request/response hooks
--------------------------------

.. code-block:: python

    def request_hook(span, instance, args, kwargs):
        span.set_attribute("custom.attribute", "value")

    def response_hook(span, instance, return_value):
        span.set_attribute("custom.result", str(return_value))

    IMAPClientInstrumentor().instrument(
        request_hook=request_hook,
        response_hook=response_hook,
    )

API
---
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Dict, List, Optional

from imapclient import IMAPClient
from imapclient.imap_utf7 import decode as decode_imap_utf7
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.trace import SpanKind, StatusCode

from opentelemetry import trace

from .version import __version__

_LOG = logging.getLogger(__name__)

_INSTRUMENTATION_LIB_NAME = "opentelemetry.instrumentation.imapclient"

# Bounds for attribute summaries to prevent excessive telemetry payload size.
_MAX_SUMMARY_ITEMS = 10
_MAX_SUMMARY_LEN = 200


# ---------------------------------------------------------------------------
# Public configuration dataclass
# ---------------------------------------------------------------------------


@dataclass
class IMAPInstrumentationConfig:
    """Configuration for :class:`IMAPClientInstrumentor`.

    Pass an instance as the ``config`` keyword argument to
    :meth:`IMAPClientInstrumentor.instrument`.

    Attributes:
        categories: Mapping of category name to a boolean enabling/disabling
            all methods in that category. Unknown keys are silently ignored.
            Defaults to all categories enabled.
        detail_level: Controls the richness of span attributes.
            ``"minimal"`` records only base connection attributes and
            error status.  ``"standard"`` (default) adds safe folder names
            and counts.  ``"verbose"`` adds bounded/sanitized summaries for
            search criteria, fetch items, flags, and IDLE responses.
        capture_folders: When *True* (default) and ``detail_level`` is at
            least ``"standard"``, folder names are recorded as
            ``imap.folder`` / ``imap.destination_folder``.

            Note: ``move`` records the destination as ``imap.folder`` (not
            ``imap.destination_folder``) to preserve backward compatibility
            with the pre-expansion attribute name.  ``copy`` uses the newer
            ``imap.destination_folder``.
        capture_counts: When *True* (default) and ``detail_level`` is at
            least ``"standard"``, result-size counts such as
            ``imap.uid_count`` and ``imap.message_count`` are recorded.
        capture_capabilities: When *True* and ``detail_level`` is at least
            ``"standard"``, the count of server capabilities returned by
            ``capabilities()`` is recorded.  Defaults to *False* because
            capability strings may reveal server identity information.
        capture_search_keys: When *True* (default) and ``detail_level`` is
            ``"verbose"``, a sanitized summary of search criteria keys is
            recorded.  Individual search *values* are never captured.
        capture_flag_values: When *True* (default) and ``detail_level`` is
            ``"verbose"``, a bounded summary of flag/label names is recorded.
    """

    categories: Dict[str, bool] = field(
        default_factory=lambda: {
            "session": True,
            "folders": True,
            "search": True,
            "fetch": True,
            "message_ops": True,
            "flags": True,
            "idle": True,
            "vendor_extensions": True,
        }
    )
    detail_level: str = "standard"
    capture_folders: bool = True
    capture_counts: bool = True
    capture_capabilities: bool = False
    capture_search_keys: bool = True
    capture_flag_values: bool = True


# ---------------------------------------------------------------------------
# Internal method specification
# ---------------------------------------------------------------------------


@dataclass
class _MethodSpec:
    """Describes a single IMAPClient method to instrument."""

    name: str
    category: str
    # Primary folder arg (→ imap.folder)
    folder_pos: Optional[int] = None
    folder_kw: Optional[str] = None
    # Destination folder arg (→ imap.destination_folder)
    dest_folder_pos: Optional[int] = None
    dest_folder_kw: Optional[str] = None
    # Flags / labels arg
    flags_pos: Optional[int] = None
    flags_kw: Optional[str] = None
    # Timeout arg (idle)
    timeout_pos: Optional[int] = None
    timeout_kw: Optional[str] = None
    # Search criteria arg index (→ search attribute set)
    search_criteria_pos: Optional[int] = None
    # Fetch items arg index (→ fetch attribute set)
    fetch_items_pos: Optional[int] = None
    # Folder-status items arg index (→ status attribute set)
    status_items_pos: Optional[int] = None
    # Result semantics
    result_uid_list: bool = False
    result_message_dict: bool = False
    result_response_list: bool = False
    result_capability_list: bool = False


# All methods that may be instrumented, grouped by category.
_ALL_METHODS: List[_MethodSpec] = [
    # ── session ──────────────────────────────────────────────────────────
    _MethodSpec("login", "session"),
    _MethodSpec("logout", "session"),
    _MethodSpec("starttls", "session"),
    _MethodSpec("noop", "session"),
    _MethodSpec("capabilities", "session", result_capability_list=True),
    _MethodSpec("has_capability", "session"),
    # ── folders ──────────────────────────────────────────────────────────
    _MethodSpec("list_folders", "folders"),
    _MethodSpec(
        "create_folder", "folders", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec(
        "delete_folder", "folders", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec(
        "folder_exists", "folders", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec(
        "folder_status",
        "folders",
        folder_pos=0,
        folder_kw="folder",
        status_items_pos=1,
    ),
    _MethodSpec(
        "select_folder", "folders", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec("unselect_folder", "folders"),
    _MethodSpec(
        "subscribe_folder", "folders", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec(
        "unsubscribe_folder", "folders", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec("find_special_folder", "folders"),
    _MethodSpec("namespace", "folders"),
    # ── search ───────────────────────────────────────────────────────────
    _MethodSpec(
        "search",
        "search",
        result_uid_list=True,
        search_criteria_pos=0,
    ),
    _MethodSpec("sort", "search", result_uid_list=True),
    _MethodSpec("thread", "search", result_uid_list=True),
    # ── fetch ────────────────────────────────────────────────────────────
    _MethodSpec(
        "fetch", "fetch", result_message_dict=True, fetch_items_pos=1
    ),
    # ── message_ops ──────────────────────────────────────────────────────
    _MethodSpec(
        "append", "message_ops", folder_pos=0, folder_kw="folder"
    ),
    _MethodSpec(
        "copy",
        "message_ops",
        dest_folder_pos=1,
        dest_folder_kw="destination",
    ),
    # move: uses imap.folder for the destination to preserve backward
    # compatibility with the pre-expansion attribute name; copy uses the
    # newer imap.destination_folder instead.
    _MethodSpec(
        "move", "message_ops", folder_pos=1, folder_kw="folder"
    ),
    _MethodSpec("delete_messages", "message_ops"),
    _MethodSpec("expunge", "message_ops"),
    # ── flags ────────────────────────────────────────────────────────────
    _MethodSpec(
        "add_flags", "flags", flags_pos=1, flags_kw="flags"
    ),
    _MethodSpec(
        "remove_flags", "flags", flags_pos=1, flags_kw="flags"
    ),
    _MethodSpec(
        "set_flags", "flags", flags_pos=1, flags_kw="flags"
    ),
    _MethodSpec("get_flags", "flags", result_message_dict=True),
    # ── idle ─────────────────────────────────────────────────────────────
    _MethodSpec(
        "idle", "idle", timeout_pos=0, timeout_kw="timeout"
    ),
    _MethodSpec("idle_check", "idle", result_response_list=True),
    _MethodSpec("idle_done", "idle", result_response_list=True),
    # ── vendor_extensions ────────────────────────────────────────────────
    _MethodSpec(
        "add_gmail_labels",
        "vendor_extensions",
        flags_pos=1,
        flags_kw="labels",
    ),
    _MethodSpec(
        "remove_gmail_labels",
        "vendor_extensions",
        flags_pos=1,
        flags_kw="labels",
    ),
    _MethodSpec(
        "get_gmail_labels", "vendor_extensions", result_message_dict=True
    ),
    _MethodSpec(
        "gmail_search", "vendor_extensions", result_uid_list=True
    ),
]


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _decode_folder(value: Any) -> str:
    """Decode a raw folder argument to a plain string."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return decode_imap_utf7(value)
        except Exception:  # noqa: BLE001
            return value.decode("utf-8", errors="replace")
    return str(value)


def _get_folder(
    args: tuple,
    kwargs: dict,
    pos: Optional[int],
    kw: Optional[str],
) -> Optional[str]:
    """Extract and decode a folder name from positional or keyword arguments."""
    if kw and kw in kwargs:
        return _decode_folder(kwargs[kw])
    if pos is not None and len(args) > pos:
        return _decode_folder(args[pos])
    return None


def _get_raw_arg(
    args: tuple,
    kwargs: dict,
    pos: Optional[int],
    kw: Optional[str],
) -> Any:
    """Extract a raw argument value from positional or keyword arguments."""
    if kw and kw in kwargs:
        return kwargs[kw]
    if pos is not None and len(args) > pos:
        return args[pos]
    return None


def _bounded_summary(items: Any, max_items: int = _MAX_SUMMARY_ITEMS) -> str:
    """Return a length-bounded repr of a sequence of items."""
    items_list = list(items) if items is not None else []
    if not items_list:
        return "[]"
    total = len(items_list)
    truncated = items_list[:max_items]
    summary = repr(truncated)
    if len(summary) > _MAX_SUMMARY_LEN:
        summary = summary[:_MAX_SUMMARY_LEN] + "..."
    if total > max_items:
        summary += f" ({total} total)"
    return summary


def _analyze_search_criteria(
    criteria: Any,
) -> tuple:
    """Return (count, summary, has_modseq, has_header) for search criteria.

    Only command *tokens* (not user-supplied values) are included in the
    summary to prevent leaking sensitive search terms.
    """
    if not criteria:
        return 0, "[]", False, False
    criteria_list = list(criteria)
    count = len(criteria_list)
    tokens = []
    for item in criteria_list:
        if isinstance(item, bytes):
            token = item.decode("ascii", errors="replace").upper()[:20]
        elif isinstance(item, str):
            token = item.upper()[:20]
        elif isinstance(item, (list, tuple)):
            token = "[nested]"
        else:
            token = str(item)[:20]
        tokens.append(token)
    has_modseq = any("MODSEQ" in t for t in tokens)
    has_header = any("HEADER" in t for t in tokens)
    summary = _bounded_summary(tokens[:_MAX_SUMMARY_ITEMS])
    return count, summary, has_modseq, has_header


# ---------------------------------------------------------------------------
# Wrapper factory
# ---------------------------------------------------------------------------


def _make_wrapper(
    spec: _MethodSpec,
    originals: dict,
    tracer: trace.Tracer,
    config: IMAPInstrumentationConfig,
    request_hook: Optional[Callable],
    response_hook: Optional[Callable],
) -> Callable:
    """Return a wrapper that creates a span around the original method.

    *originals* is the shared ``_original_methods`` dict so that the stored
    callable can be swapped out (e.g. during testing) without rebuilding the
    wrapper.
    """
    method_name = spec.name
    is_standard = config.detail_level in ("standard", "verbose")
    is_verbose = config.detail_level == "verbose"

    def wrapper(self: IMAPClient, *args: Any, **kwargs: Any) -> Any:
        span_name = f"imap.{method_name}"
        with tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT) as span:
            if span.is_recording():
                # ── base attributes (all detail levels) ──────────────────
                span.set_attribute("messaging.system", "imap")
                host = getattr(self, "host", None)
                if isinstance(host, str):
                    span.set_attribute("server.address", host)
                port = getattr(self, "port", None)
                if port is not None:
                    span.set_attribute("server.port", int(port))
                span.set_attribute("imap.command", method_name.upper())

                if is_standard:
                    # ── folder names (standard+) ──────────────────────────
                    if config.capture_folders:
                        folder = _get_folder(
                            args, kwargs, spec.folder_pos, spec.folder_kw
                        )
                        if folder is not None:
                            span.set_attribute("imap.folder", folder)

                        dest = _get_folder(
                            args,
                            kwargs,
                            spec.dest_folder_pos,
                            spec.dest_folder_kw,
                        )
                        if dest is not None:
                            span.set_attribute(
                                "imap.destination_folder", dest
                            )

                    # ── flag count from args (standard+) ──────────────────
                    if config.capture_counts and spec.flags_pos is not None:
                        flags = _get_raw_arg(
                            args, kwargs, spec.flags_pos, spec.flags_kw
                        )
                        if flags is not None:
                            try:
                                span.set_attribute(
                                    "imap.flag_count", len(list(flags))
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    # ── folder-status item count from args (standard+) ─────
                    if (
                        config.capture_counts
                        and spec.status_items_pos is not None
                    ):
                        status_items = _get_raw_arg(
                            args, kwargs, spec.status_items_pos, None
                        )
                        if status_items is not None:
                            try:
                                span.set_attribute(
                                    "imap.status.item_count",
                                    len(list(status_items)),
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    # ── idle timeout (standard+) ───────────────────────────
                    if (
                        spec.timeout_pos is not None
                        or spec.timeout_kw is not None
                    ):
                        timeout = _get_raw_arg(
                            args, kwargs, spec.timeout_pos, spec.timeout_kw
                        )
                        if timeout is not None:
                            try:
                                span.set_attribute(
                                    "imap.idle.timeout_sec", float(timeout)
                                )
                            except Exception:  # noqa: BLE001
                                pass

                if is_verbose:
                    # ── search criteria analysis (verbose) ────────────────
                    if (
                        config.capture_search_keys
                        and spec.search_criteria_pos is not None
                    ):
                        criteria_pos: int = spec.search_criteria_pos
                        criteria = (
                            args[criteria_pos]
                            if len(args) > criteria_pos
                            else None
                        )
                        if criteria:
                            try:
                                count, summary, has_modseq, has_header = (
                                    _analyze_search_criteria(criteria)
                                )
                                span.set_attribute(
                                    "imap.search.criteria_count", count
                                )
                                span.set_attribute(
                                    "imap.search.criteria_summary", summary
                                )
                                span.set_attribute(
                                    "imap.search.has_modseq", has_modseq
                                )
                                span.set_attribute(
                                    "imap.search.has_header_clause",
                                    has_header,
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    # ── fetch items analysis (verbose) ────────────────────
                    if spec.fetch_items_pos is not None:
                        fetch_pos: int = spec.fetch_items_pos
                        fetch_items = (
                            args[fetch_pos]
                            if len(args) > fetch_pos
                            else None
                        )
                        if fetch_items is not None:
                            try:
                                items_list = list(fetch_items)
                                span.set_attribute(
                                    "imap.fetch.item_count", len(items_list)
                                )
                                # Fetch spec keys (e.g. RFC822, BODY) are not sensitive.
                                span.set_attribute(
                                    "imap.fetch.items_summary",
                                    _bounded_summary(
                                        [str(i) for i in items_list]
                                    ),
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    # ── flags summary (verbose) ───────────────────────────
                    if (
                        config.capture_flag_values
                        and spec.flags_pos is not None
                    ):
                        flags = _get_raw_arg(
                            args, kwargs, spec.flags_pos, spec.flags_kw
                        )
                        if flags is not None:
                            try:
                                span.set_attribute(
                                    "imap.flags_summary",
                                    _bounded_summary(list(flags)),
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    # ── folder-status items summary (verbose) ─────────────
                    if spec.status_items_pos is not None:
                        status_items = _get_raw_arg(
                            args, kwargs, spec.status_items_pos, None
                        )
                        if status_items is not None:
                            try:
                                span.set_attribute(
                                    "imap.status.items_summary",
                                    _bounded_summary(list(status_items)),
                                )
                            except Exception:  # noqa: BLE001
                                pass

                    # ── IDLE enter event (verbose) ────────────────────────
                    if method_name == "idle":
                        span.add_event("imap.idle.enter")

                if request_hook:
                    try:
                        request_hook(span, self, args, kwargs)
                    except Exception:  # noqa: BLE001
                        _LOG.warning(
                            "request_hook raised an exception", exc_info=True
                        )

            try:
                # Look up the original at call time so it can be swapped.
                original = originals[method_name]
                result = original(self, *args, **kwargs)
            except Exception as exc:
                if span.is_recording():
                    span.record_exception(exc)
                    span.set_status(
                        trace.Status(StatusCode.ERROR, description=str(exc))
                    )
                raise

            if span.is_recording():
                if is_standard and config.capture_counts:
                    # ── result-based counts (standard+) ───────────────────
                    if spec.result_uid_list and isinstance(
                        result, (list, tuple)
                    ):
                        span.set_attribute("imap.uid_count", len(result))
                    elif spec.result_message_dict and isinstance(result, dict):
                        span.set_attribute(
                            "imap.message_count", len(result)
                        )
                    elif spec.result_response_list and isinstance(
                        result, (list, tuple)
                    ):
                        span.set_attribute(
                            "imap.response_count", len(result)
                        )

                if (
                    is_standard
                    and config.capture_capabilities
                    and spec.result_capability_list
                ):
                    # ── capability count (standard+ if opted in) ──────────
                    try:
                        span.set_attribute(
                            "imap.capability_count", len(result)
                        )
                    except Exception:  # noqa: BLE001
                        pass

                if is_verbose:
                    # ── IDLE response events (verbose) ────────────────────
                    if method_name in ("idle_check", "idle_done") and isinstance(
                        result, (list, tuple)
                    ):
                        span.add_event(
                            "imap.idle.responses",
                            {"response_count": len(result)},
                        )
                    if method_name == "idle_done":
                        span.add_event("imap.idle.exit")

                if response_hook:
                    try:
                        response_hook(span, self, result)
                    except Exception:  # noqa: BLE001
                        _LOG.warning(
                            "response_hook raised an exception", exc_info=True
                        )

            return result

    wrapper.__name__ = f"imap_{method_name}_wrapper"
    wrapper.__qualname__ = f"imap_{method_name}_wrapper"
    return wrapper


# ---------------------------------------------------------------------------
# Instrumentor
# ---------------------------------------------------------------------------


class IMAPClientInstrumentor(BaseInstrumentor):
    """Instrumentor for IMAPClient.

    Wraps the public methods of :class:`imapclient.IMAPClient` with
    OpenTelemetry spans at runtime without modifying IMAPClient source code.

    Attributes added to every span:

    - ``messaging.system`` – always ``"imap"``
    - ``server.address`` – IMAP server hostname
    - ``server.port`` – IMAP server port
    - ``imap.command`` – uppercased method name (e.g. ``LOGIN``)

    Additional attributes depend on the configured ``detail_level`` and which
    option flags are enabled.  See :class:`IMAPInstrumentationConfig`.
    """

    # Map method_name -> original unbound function for uninstrument.
    # Shared across the wrapper closures so originals can be replaced in tests.
    _original_methods: dict[str, Callable] = {}

    def reset(self) -> None:
        """Reset instrumentation state (useful in tests).

        This is safe to call when the instrumentor is not currently active.
        If it *is* active, call :meth:`uninstrument` first.
        """
        self._is_instrumented_by_opentelemetry = False
        self._original_methods = {}

    def instrumentation_dependencies(self) -> Collection[str]:
        return ("imapclient >= 2.1.0",)

    def _instrument(self, **kwargs: Any) -> None:
        tracer_provider = kwargs.get("tracer_provider")
        tracer = trace.get_tracer(
            _INSTRUMENTATION_LIB_NAME,
            __version__,
            tracer_provider,
        )
        request_hook: Optional[Callable] = kwargs.get("request_hook")
        response_hook: Optional[Callable] = kwargs.get("response_hook")
        config: IMAPInstrumentationConfig = kwargs.get(
            "config", IMAPInstrumentationConfig()
        )

        self._original_methods = {}
        for spec in _ALL_METHODS:
            # Skip entire category if disabled.
            if not config.categories.get(spec.category, True):
                _LOG.debug(
                    "Skipping %r: category %r is disabled",
                    spec.name,
                    spec.category,
                )
                continue

            original = getattr(IMAPClient, spec.name, None)
            if original is None:
                _LOG.debug(
                    "IMAPClient has no method %r; skipping", spec.name
                )
                continue

            self._original_methods[spec.name] = original
            wrapper = _make_wrapper(
                spec=spec,
                originals=self._original_methods,
                tracer=tracer,
                config=config,
                request_hook=request_hook,
                response_hook=response_hook,
            )
            setattr(IMAPClient, spec.name, wrapper)

    def _uninstrument(self, **kwargs: Any) -> None:
        for method_name, original in self._original_methods.items():
            setattr(IMAPClient, method_name, original)
        self._original_methods = {}


__all__ = ["IMAPClientInstrumentor", "IMAPInstrumentationConfig"]
