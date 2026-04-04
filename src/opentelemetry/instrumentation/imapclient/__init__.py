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
from typing import Any, Callable, Collection, Optional

from imapclient import IMAPClient
from imapclient.imap_utf7 import decode as decode_imap_utf7
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.trace import SpanKind, StatusCode

from opentelemetry import trace

from .version import __version__

_LOG = logging.getLogger(__name__)

_INSTRUMENTATION_LIB_NAME = "opentelemetry.instrumentation.imapclient"

# Methods to instrument and optional folder-arg extraction config.
# Tuple format: (method_name, has_folder_arg, folder_arg_index, folder_kwarg_name)
_METHODS_TO_WRAP: list[tuple[str, bool, Optional[int], Optional[str]]] = [
    # (method_name, extracts_folder, positional_index, keyword_name)
    ("login", False, None, None),
    ("logout", False, None, None),
    ("noop", False, None, None),
    ("select_folder", True, 0, "folder"),
    ("search", False, None, None),
    ("fetch", False, None, None),
    ("append", True, 0, "folder"),
    ("copy", False, None, None),
    ("move", True, 1, "folder"),
    ("delete_messages", False, None, None),
    ("expunge", False, None, None),
]


def _get_folder(
    args: tuple,
    kwargs: dict,
    positional_index: Optional[int],
    kwarg_name: Optional[str],
) -> Optional[str]:
    """Extract folder name from positional or keyword arguments."""

    def _to_folder_str(value: Any) -> Optional[str]:
        if isinstance(value, str):
            return value
        if isinstance(value, bytes):
            # IMAP folder names are conventionally modified UTF-7.
            try:
                return decode_imap_utf7(value)
            except Exception:  # noqa: BLE001
                # Never let telemetry alter runtime behavior.
                return value.decode("utf-8", errors="replace")
        return str(value)

    if kwarg_name and kwarg_name in kwargs:
        return _to_folder_str(kwargs[kwarg_name])
    if positional_index is not None and len(args) > positional_index:
        return _to_folder_str(args[positional_index])
    return None


def _make_wrapper(
    method_name: str,
    originals: dict,
    tracer: trace.Tracer,
    has_folder: bool,
    folder_arg_index: Optional[int],
    folder_kwarg_name: Optional[str],
    request_hook: Optional[Callable],
    response_hook: Optional[Callable],
) -> Callable:
    """Return a wrapper function that creates a span around the original method.

    *originals* is the shared ``_original_methods`` dict so that the stored
    callable can be swapped out (e.g. during testing) without rebuilding the
    wrapper.
    """

    def wrapper(self: IMAPClient, *args: Any, **kwargs: Any) -> Any:
        span_name = f"imap.{method_name}"
        with tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT) as span:
            if span.is_recording():
                # Common attributes
                span.set_attribute("messaging.system", "imap")
                host = getattr(self, "host", None)
                if isinstance(host, str):
                    span.set_attribute("server.address", host)
                port = getattr(self, "port", None)
                if port is not None:
                    span.set_attribute("server.port", int(port))
                span.set_attribute("imap.command", method_name.upper())

                # Folder attribute
                if has_folder:
                    folder = _get_folder(
                        args, kwargs, folder_arg_index, folder_kwarg_name
                    )
                    if folder:
                        span.set_attribute("imap.folder", folder)

                if request_hook:
                    try:
                        request_hook(span, self, args, kwargs)
                    except Exception:  # noqa: BLE001
                        _LOG.warning("request_hook raised an exception", exc_info=True)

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
                # Record result size where meaningful
                if method_name == "search" and isinstance(result, (list, tuple)):
                    span.set_attribute("imap.uid_count", len(result))
                elif method_name == "fetch" and isinstance(result, dict):
                    span.set_attribute("imap.message_count", len(result))

                if response_hook:
                    try:
                        response_hook(span, self, result)
                    except Exception:  # noqa: BLE001
                        _LOG.warning("response_hook raised an exception", exc_info=True)

            return result

    wrapper.__name__ = f"imap_{method_name}_wrapper"
    wrapper.__qualname__ = f"imap_{method_name}_wrapper"
    return wrapper


class IMAPClientInstrumentor(BaseInstrumentor):
    """Instrumentor for IMAPClient.

    Wraps the key public methods of :class:`imapclient.IMAPClient` with
    OpenTelemetry spans at runtime without modifying IMAPClient source code.

    Attributes added to every span:

    - ``messaging.system`` – always ``"imap"``
    - ``server.address`` – IMAP server hostname
    - ``server.port`` – IMAP server port
    - ``imap.command`` – uppercased IMAP command name

    Additional attributes for specific methods:

    - ``imap.folder`` – for ``select_folder``, ``append``, ``move``
    - ``imap.uid_count`` – number of UIDs returned by ``search``
    - ``imap.message_count`` – number of messages returned by ``fetch``
    """

    # Map method_name -> original unbound function for uninstrument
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

        self._original_methods = {}
        for (
            method_name,
            has_folder,
            folder_arg_index,
            folder_kwarg_name,
        ) in _METHODS_TO_WRAP:
            original = getattr(IMAPClient, method_name, None)
            if original is None:
                _LOG.debug("IMAPClient has no method %r; skipping", method_name)
                continue
            self._original_methods[method_name] = original
            wrapper = _make_wrapper(
                method_name=method_name,
                originals=self._original_methods,
                tracer=tracer,
                has_folder=has_folder,
                folder_arg_index=folder_arg_index,
                folder_kwarg_name=folder_kwarg_name,
                request_hook=request_hook,
                response_hook=response_hook,
            )
            setattr(IMAPClient, method_name, wrapper)

    def _uninstrument(self, **kwargs: Any) -> None:
        for method_name, original in self._original_methods.items():
            setattr(IMAPClient, method_name, original)
        self._original_methods = {}


__all__ = ["IMAPClientInstrumentor"]
