"""Unit tests for IMAPClientInstrumentor."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from imapclient import IMAPClient, imap_utf7
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from opentelemetry.instrumentation.imapclient import IMAPClientInstrumentor

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tracer_provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _fake_client(host: str = "imap.example.com", port: int = 993) -> IMAPClient:
    """Return a minimal fake IMAPClient that never opens a real socket."""
    client = IMAPClient.__new__(IMAPClient)
    client.host = host
    client.port = port
    return client


class _InstrumentedMethod:
    """Context manager that:
    1. Replaces IMAPClient.method_name with a mock (so instrumentation captures it).
    2. Instruments IMAPClientInstrumentor.
    3. On exit, uninstruments and restores the original method.

    This ensures the wrapper's ``originals`` dict entry points to the mock,
    not to real IMAPClient code that requires a live socket.
    """

    def __init__(
        self,
        method_name: str,
        mock_return=None,
        side_effect=None,
        request_hook=None,
        response_hook=None,
        host: str = "imap.example.com",
        port: int = 993,
    ):
        self.method_name = method_name
        self.mock_return = mock_return
        self.side_effect = side_effect
        self.request_hook = request_hook
        self.response_hook = response_hook
        self.host = host
        self.port = port

    def __enter__(self):
        provider, exporter = _make_tracer_provider()
        self.exporter = exporter
        self.inst = IMAPClientInstrumentor()

        # Save real method
        self._real = getattr(IMAPClient, self.method_name)

        # Install mock BEFORE instrumenting so the wrapper captures it
        mock = MagicMock(return_value=self.mock_return, side_effect=self.side_effect)
        setattr(IMAPClient, self.method_name, mock)

        self.inst.instrument(
            tracer_provider=provider,
            request_hook=self.request_hook,
            response_hook=self.response_hook,
        )
        # Now the wrapper is on the class and originals[method_name] == mock

        self.client = _fake_client(host=self.host, port=self.port)
        return self.client, self.exporter, self.inst

    def __exit__(self, *exc_info):
        self.inst.uninstrument()
        # Restore the real method (uninstrument put the mock back)
        setattr(IMAPClient, self.method_name, self._real)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def reset_instrumentor():
    """Ensure the instrumentor singleton is reset between tests."""
    inst = IMAPClientInstrumentor()
    inst.reset()
    yield
    if inst.is_instrumented_by_opentelemetry:
        inst.uninstrument()


# ---------------------------------------------------------------------------
# Instrumentation lifecycle tests
# ---------------------------------------------------------------------------


class TestInstrumentationLifecycle:
    def test_instrument_patches_methods(self):
        original_login = IMAPClient.login
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)

        assert IMAPClient.login is not original_login
        inst.uninstrument()

    def test_uninstrument_restores_originals(self):
        original_login = IMAPClient.login
        original_search = IMAPClient.search
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)
        inst.uninstrument()

        assert IMAPClient.login is original_login
        assert IMAPClient.search is original_search

    def test_double_instrument_is_safe(self, caplog):
        """A second instrument() call while already instrumented logs a warning."""
        import logging

        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)

        with caplog.at_level(logging.WARNING):
            inst.instrument(tracer_provider=provider, skip_dep_check=True)

        assert inst.is_instrumented_by_opentelemetry
        inst.uninstrument()

    def test_uninstrument_while_not_instrumented_is_safe(self, caplog):
        """uninstrument() while not instrumented logs a warning, no exception."""
        import logging

        inst = IMAPClientInstrumentor()
        with caplog.at_level(logging.WARNING):
            inst.uninstrument()  # should not raise

    def test_instrumentation_dependencies(self):
        inst = IMAPClientInstrumentor()
        deps = inst.instrumentation_dependencies()
        assert any("imapclient" in d for d in deps)

    def test_is_instrumented_flag_lifecycle(self):
        inst = IMAPClientInstrumentor()
        assert not inst.is_instrumented_by_opentelemetry
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)
        assert inst.is_instrumented_by_opentelemetry
        inst.uninstrument()
        assert not inst.is_instrumented_by_opentelemetry


# ---------------------------------------------------------------------------
# Span creation — success paths
# ---------------------------------------------------------------------------


class TestSpanCreationSuccess:
    def test_login_span_created(self):
        with _InstrumentedMethod("login", mock_return="OK") as (
            client,
            exporter,
            inst,
        ):
            client.login("user@example.com", "secret")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.name == "imap.login"
        assert span.attributes["messaging.system"] == "imap"
        assert span.attributes["server.address"] == "imap.example.com"
        assert span.attributes["server.port"] == 993
        assert span.attributes["imap.command"] == "LOGIN"

    def test_select_folder_span_has_folder_attribute(self):
        with _InstrumentedMethod("select_folder", mock_return={}) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder("INBOX")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.select_folder"
        assert spans[0].attributes.get("imap.folder") == "INBOX"

    def test_search_span_records_uid_count(self):
        uids = [1, 2, 3, 4, 5]
        with _InstrumentedMethod("search", mock_return=uids) as (
            client,
            exporter,
            inst,
        ):
            result = client.search(["NOT", "DELETED"])

        assert result == uids
        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.search"
        assert spans[0].attributes.get("imap.uid_count") == 5

    def test_fetch_span_records_message_count(self):
        messages = {1: {b"RFC822": b"raw"}, 2: {b"RFC822": b"raw2"}}
        with _InstrumentedMethod("fetch", mock_return=messages) as (
            client,
            exporter,
            inst,
        ):
            result = client.fetch([1, 2], [b"RFC822"])

        assert result == messages
        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.fetch"
        assert spans[0].attributes.get("imap.message_count") == 2

    def test_append_span_has_folder_attribute(self):
        with _InstrumentedMethod("append", mock_return=(b"APPENDUID", b"1 1")) as (
            client,
            exporter,
            inst,
        ):
            client.append("Sent", b"raw message content")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.append"
        assert spans[0].attributes.get("imap.folder") == "Sent"

    def test_move_span_has_dest_folder(self):
        with _InstrumentedMethod("move", mock_return=None) as (
            client,
            exporter,
            inst,
        ):
            client.move([1, 2, 3], "Archive")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.move"
        assert spans[0].attributes.get("imap.folder") == "Archive"

    def test_move_span_has_dest_folder_via_keyword(self):
        with _InstrumentedMethod("move", mock_return=None) as (
            client,
            exporter,
            inst,
        ):
            client.move([1, 2, 3], folder="Archive")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.move"
        assert spans[0].attributes.get("imap.folder") == "Archive"

    def test_logout_span_created(self):
        with _InstrumentedMethod("logout", mock_return=b"BYE") as (
            client,
            exporter,
            inst,
        ):
            client.logout()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.logout"

    def test_noop_span_created(self):
        with _InstrumentedMethod(
            "noop", mock_return=(b"OK", [b"Nothing happened"])
        ) as (client, exporter, inst):
            client.noop()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.noop"

    def test_delete_messages_span_created(self):
        with _InstrumentedMethod("delete_messages", mock_return={1, 2}) as (
            client,
            exporter,
            inst,
        ):
            result = client.delete_messages([1, 2])

        assert result == {1, 2}
        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.delete_messages"

    def test_expunge_span_created(self):
        with _InstrumentedMethod("expunge", mock_return=[1, 2]) as (
            client,
            exporter,
            inst,
        ):
            result = client.expunge()

        assert result == [1, 2]
        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.expunge"

    def test_copy_span_created(self):
        with _InstrumentedMethod("copy", mock_return=(b"OK", [b"1 messages"])) as (
            client,
            exporter,
            inst,
        ):
            client.copy([1], "Trash")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.copy"

    def test_return_value_preserved(self):
        expected = [10, 20, 30]
        with _InstrumentedMethod("search", mock_return=expected) as (
            client,
            exporter,
            inst,
        ):
            result = client.search()

        assert result is expected

    def test_span_kind_is_client(self):
        with _InstrumentedMethod("noop", mock_return=None) as (
            client,
            exporter,
            inst,
        ):
            client.noop()

        span = exporter.get_finished_spans()[0]
        assert span.kind == SpanKind.CLIENT


# ---------------------------------------------------------------------------
# Exception path tests
# ---------------------------------------------------------------------------


class TestExceptionHandling:
    def test_exception_records_exception_on_span(self):
        err = RuntimeError("IMAP error")
        with _InstrumentedMethod("login", side_effect=err) as (
            client,
            exporter,
            inst,
        ):
            with pytest.raises(RuntimeError, match="IMAP error"):
                client.login("user", "pass")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.status.status_code == StatusCode.ERROR
        event_names = [e.name for e in span.events]
        assert "exception" in event_names

    def test_exception_sets_error_status(self):
        err = ValueError("No such mailbox")
        with _InstrumentedMethod("select_folder", side_effect=err) as (
            client,
            exporter,
            inst,
        ):
            with pytest.raises(ValueError):
                client.select_folder("MISSING")

        span = exporter.get_finished_spans()[0]
        assert span.status.status_code == StatusCode.ERROR
        assert "No such mailbox" in span.status.description

    def test_exception_is_reraised(self):
        err = ConnectionError("lost connection")
        with _InstrumentedMethod("fetch", side_effect=err) as (
            client,
            exporter,
            inst,
        ):
            with pytest.raises(ConnectionError, match="lost connection"):
                client.fetch([1], [b"RFC822"])


# ---------------------------------------------------------------------------
# Hook tests
# ---------------------------------------------------------------------------


class TestHooks:
    def test_request_hook_called(self):
        hook_calls: list = []

        def request_hook(span, instance, args, kwargs):
            hook_calls.append((span, instance, args, kwargs))
            span.set_attribute("custom.request", "yes")

        with _InstrumentedMethod(
            "noop", mock_return=None, request_hook=request_hook
        ) as (client, exporter, inst):
            client.noop()

        assert len(hook_calls) == 1
        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("custom.request") == "yes"

    def test_response_hook_called(self):
        hook_calls: list = []

        def response_hook(span, instance, return_value):
            hook_calls.append((span, instance, return_value))
            span.set_attribute("custom.response", "yes")

        with _InstrumentedMethod(
            "noop", mock_return="done", response_hook=response_hook
        ) as (client, exporter, inst):
            result = client.noop()

        assert result == "done"
        assert len(hook_calls) == 1
        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("custom.response") == "yes"

    def test_failing_request_hook_does_not_break_call(self):
        def bad_hook(span, instance, args, kwargs):
            raise RuntimeError("hook failure")

        with _InstrumentedMethod("noop", mock_return="ok", request_hook=bad_hook) as (
            client,
            exporter,
            inst,
        ):
            result = client.noop()

        assert result == "ok"
        spans = exporter.get_finished_spans()
        assert len(spans) == 1

    def test_failing_response_hook_does_not_break_call(self):
        def bad_hook(span, instance, return_value):
            raise RuntimeError("response hook failure")

        with _InstrumentedMethod("noop", mock_return="ok", response_hook=bad_hook) as (
            client,
            exporter,
            inst,
        ):
            result = client.noop()

        assert result == "ok"


# ---------------------------------------------------------------------------
# Idempotency / edge-case tests
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_select_folder_with_bytes_folder(self):
        with _InstrumentedMethod("select_folder", mock_return={}) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder(b"INBOX")

        spans = exporter.get_finished_spans()
        assert spans[0].attributes.get("imap.folder") == "INBOX"

    def test_select_folder_via_keyword(self):
        with _InstrumentedMethod("select_folder", mock_return={}) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder(folder="Sent")

        spans = exporter.get_finished_spans()
        assert spans[0].attributes.get("imap.folder") == "Sent"

    def test_select_folder_with_modified_utf7_bytes(self):
        folder = "旅行"
        encoded_folder = imap_utf7.encode(folder)

        with _InstrumentedMethod("select_folder", mock_return={}) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder(encoded_folder)

        spans = exporter.get_finished_spans()
        assert spans[0].attributes.get("imap.folder") == folder

    def test_select_folder_with_non_utf8_bytes_does_not_break(self):
        with _InstrumentedMethod("select_folder", mock_return={}) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder(b"\xff")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.select_folder"
        assert "imap.folder" in spans[0].attributes
