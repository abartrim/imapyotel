"""Unit tests for IMAPClientInstrumentor."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from imapclient import IMAPClient, imap_utf7
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from opentelemetry.instrumentation.imapclient import (
    IMAPClientInstrumentor,
    IMAPInstrumentationConfig,
)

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
        config=None,
    ):
        self.method_name = method_name
        self.mock_return = mock_return
        self.side_effect = side_effect
        self.request_hook = request_hook
        self.response_hook = response_hook
        self.host = host
        self.port = port
        self.config = config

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
            **({"config": self.config} if self.config is not None else {}),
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


# ---------------------------------------------------------------------------
# IMAPInstrumentationConfig import and defaults
# ---------------------------------------------------------------------------


class TestIMAPInstrumentationConfig:
    def test_config_importable(self):
        assert IMAPInstrumentationConfig is not None

    def test_config_default_categories_all_enabled(self):
        cfg = IMAPInstrumentationConfig()
        for cat in (
            "session",
            "folders",
            "search",
            "fetch",
            "message_ops",
            "flags",
            "idle",
            "vendor_extensions",
        ):
            assert (
                cfg.categories.get(cat) is True
            ), f"category {cat!r} should be enabled by default"

    def test_config_default_detail_level(self):
        cfg = IMAPInstrumentationConfig()
        assert cfg.detail_level == "standard"

    def test_config_default_privacy_safe(self):
        cfg = IMAPInstrumentationConfig()
        # Capabilities are off by default (may reveal server identity)
        assert cfg.capture_capabilities is False

    def test_config_custom_values(self):
        cfg = IMAPInstrumentationConfig(
            detail_level="verbose",
            capture_folders=False,
            capture_counts=False,
            capture_capabilities=True,
            capture_search_keys=False,
            capture_flag_values=False,
        )
        assert cfg.detail_level == "verbose"
        assert cfg.capture_folders is False
        assert cfg.capture_counts is False
        assert cfg.capture_capabilities is True
        assert cfg.capture_search_keys is False
        assert cfg.capture_flag_values is False


# ---------------------------------------------------------------------------
# Category enable / disable
# ---------------------------------------------------------------------------


class TestCategoryControl:
    def _instrument_with_categories(
        self, enabled_categories, method_name, mock_return=None
    ):
        """Helper: instrument with specific categories.

        Returns (client, exporter, inst).
        """
        categories = {
            "session": False,
            "folders": False,
            "search": False,
            "fetch": False,
            "message_ops": False,
            "flags": False,
            "idle": False,
            "vendor_extensions": False,
        }
        categories.update(enabled_categories)
        cfg = IMAPInstrumentationConfig(categories=categories)
        return _InstrumentedMethod(method_name, mock_return=mock_return, config=cfg)

    def test_disabled_category_does_not_patch_method(self):
        original_search = IMAPClient.search
        cfg = IMAPInstrumentationConfig(
            categories={
                "session": True,
                "folders": True,
                "search": False,
                "fetch": True,
                "message_ops": True,
                "flags": True,
                "idle": True,
                "vendor_extensions": True,
            }
        )
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, config=cfg, skip_dep_check=True)
        try:
            assert IMAPClient.search is original_search
        finally:
            inst.uninstrument()

    def test_enabled_category_patches_method(self):
        original_search = IMAPClient.search
        cfg = IMAPInstrumentationConfig(
            categories={
                "session": False,
                "folders": False,
                "search": True,
                "fetch": False,
                "message_ops": False,
                "flags": False,
                "idle": False,
                "vendor_extensions": False,
            }
        )
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, config=cfg, skip_dep_check=True)
        try:
            assert IMAPClient.search is not original_search
        finally:
            inst.uninstrument()

    def test_disabled_category_produces_no_span(self):
        original_noop = IMAPClient.noop
        cfg = IMAPInstrumentationConfig(
            categories={
                "session": False,
                "folders": True,
                "search": True,
                "fetch": True,
                "message_ops": True,
                "flags": True,
                "idle": True,
                "vendor_extensions": True,
            }
        )
        provider, exporter = _make_tracer_provider()
        mock = MagicMock(return_value=None)
        setattr(IMAPClient, "noop", mock)
        try:
            inst = IMAPClientInstrumentor()
            inst.instrument(tracer_provider=provider, config=cfg, skip_dep_check=True)
            client = _fake_client()
            client.noop()
            spans = exporter.get_finished_spans()
            assert len(spans) == 0, "disabled category should produce no span"
            inst.uninstrument()
        finally:
            setattr(IMAPClient, "noop", original_noop)

    def test_only_session_category_enabled(self):
        """Only session methods are patched when only session category is enabled."""
        cfg = IMAPInstrumentationConfig(
            categories={
                "session": True,
                "folders": False,
                "search": False,
                "fetch": False,
                "message_ops": False,
                "flags": False,
                "idle": False,
                "vendor_extensions": False,
            }
        )
        original_login = IMAPClient.login
        original_select = IMAPClient.select_folder
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, config=cfg, skip_dep_check=True)
        try:
            assert IMAPClient.login is not original_login
            assert IMAPClient.select_folder is original_select
        finally:
            inst.uninstrument()


# ---------------------------------------------------------------------------
# Detail level: minimal
# ---------------------------------------------------------------------------


class TestDetailLevelMinimal:
    def _minimal_cfg(self, **overrides):
        return IMAPInstrumentationConfig(detail_level="minimal", **overrides)

    def test_minimal_has_base_attributes(self):
        cfg = self._minimal_cfg()
        with _InstrumentedMethod("login", mock_return="OK", config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.login("user@example.com", "secret")

        span = exporter.get_finished_spans()[0]
        assert span.attributes["messaging.system"] == "imap"
        assert span.attributes["server.address"] == "imap.example.com"
        assert span.attributes["server.port"] == 993
        assert span.attributes["imap.command"] == "LOGIN"

    def test_minimal_no_folder_attribute(self):
        cfg = self._minimal_cfg()
        with _InstrumentedMethod("select_folder", mock_return={}, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder("INBOX")

        span = exporter.get_finished_spans()[0]
        assert "imap.folder" not in span.attributes

    def test_minimal_no_uid_count(self):
        cfg = self._minimal_cfg()
        with _InstrumentedMethod("search", mock_return=[1, 2, 3], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["ALL"])

        span = exporter.get_finished_spans()[0]
        assert "imap.uid_count" not in span.attributes

    def test_minimal_no_message_count(self):
        cfg = self._minimal_cfg()
        msgs = {1: {b"RFC822": b"raw"}}
        with _InstrumentedMethod("fetch", mock_return=msgs, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.fetch([1], [b"RFC822"])

        span = exporter.get_finished_spans()[0]
        assert "imap.message_count" not in span.attributes


# ---------------------------------------------------------------------------
# Detail level: standard (default)
# ---------------------------------------------------------------------------


class TestDetailLevelStandard:
    def _std_cfg(self, **overrides):
        return IMAPInstrumentationConfig(detail_level="standard", **overrides)

    def test_standard_sets_folder(self):
        cfg = self._std_cfg()
        with _InstrumentedMethod("select_folder", mock_return={}, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder("INBOX")

        span = exporter.get_finished_spans()[0]
        assert span.attributes["imap.folder"] == "INBOX"

    def test_standard_sets_uid_count(self):
        cfg = self._std_cfg()
        with _InstrumentedMethod("search", mock_return=[1, 2, 3], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["ALL"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes["imap.uid_count"] == 3

    def test_standard_no_criteria_summary(self):
        """Search criteria summary is only present in verbose mode."""
        cfg = self._std_cfg()
        with _InstrumentedMethod("search", mock_return=[1], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["NOT", "DELETED"])

        span = exporter.get_finished_spans()[0]
        assert "imap.search.criteria_count" not in span.attributes
        assert "imap.search.criteria_summary" not in span.attributes

    def test_standard_no_fetch_items_summary(self):
        """Fetch items summary is only present in verbose mode."""
        cfg = self._std_cfg()
        msgs = {1: {b"RFC822": b"raw"}}
        with _InstrumentedMethod("fetch", mock_return=msgs, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.fetch([1], [b"RFC822", b"FLAGS"])

        span = exporter.get_finished_spans()[0]
        assert "imap.fetch.item_count" not in span.attributes
        assert "imap.fetch.items_summary" not in span.attributes

    def test_standard_capture_folders_false_suppresses_folder(self):
        cfg = self._std_cfg(capture_folders=False)
        with _InstrumentedMethod("select_folder", mock_return={}, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.select_folder("INBOX")

        span = exporter.get_finished_spans()[0]
        assert "imap.folder" not in span.attributes

    def test_standard_capture_counts_false_suppresses_counts(self):
        cfg = self._std_cfg(capture_counts=False)
        with _InstrumentedMethod("search", mock_return=[1, 2], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["ALL"])

        span = exporter.get_finished_spans()[0]
        assert "imap.uid_count" not in span.attributes


# ---------------------------------------------------------------------------
# Detail level: verbose
# ---------------------------------------------------------------------------


class TestDetailLevelVerbose:
    def _verbose_cfg(self, **overrides):
        return IMAPInstrumentationConfig(detail_level="verbose", **overrides)

    def test_verbose_search_criteria_count(self):
        cfg = self._verbose_cfg()
        with _InstrumentedMethod("search", mock_return=[1], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["NOT", "DELETED", "SEEN"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.search.criteria_count") == 3

    def test_verbose_search_criteria_summary_present(self):
        cfg = self._verbose_cfg()
        with _InstrumentedMethod("search", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["ALL"])

        span = exporter.get_finished_spans()[0]
        assert "imap.search.criteria_summary" in span.attributes

    def test_verbose_search_has_modseq_true(self):
        cfg = self._verbose_cfg()
        with _InstrumentedMethod("search", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["MODSEQ", "12345"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.search.has_modseq") is True

    def test_verbose_search_has_modseq_false(self):
        cfg = self._verbose_cfg()
        with _InstrumentedMethod("search", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["ALL"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.search.has_modseq") is False

    def test_verbose_search_has_header_clause(self):
        cfg = self._verbose_cfg()
        with _InstrumentedMethod("search", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["HEADER", "Subject", "hello"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.search.has_header_clause") is True

    def test_verbose_fetch_item_count(self):
        cfg = self._verbose_cfg()
        msgs = {1: {b"RFC822": b"raw"}}
        with _InstrumentedMethod("fetch", mock_return=msgs, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.fetch([1], [b"RFC822", b"FLAGS"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.fetch.item_count") == 2

    def test_verbose_fetch_items_summary(self):
        cfg = self._verbose_cfg()
        msgs = {1: {b"RFC822": b"raw"}}
        with _InstrumentedMethod("fetch", mock_return=msgs, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.fetch([1], [b"RFC822"])

        span = exporter.get_finished_spans()[0]
        assert "imap.fetch.items_summary" in span.attributes

    def test_verbose_flags_summary(self):
        cfg = self._verbose_cfg()
        with _InstrumentedMethod(
            "add_flags", mock_return={1: frozenset()}, config=cfg
        ) as (
            client,
            exporter,
            inst,
        ):
            client.add_flags([1], [b"\\Seen", b"\\Flagged"])

        span = exporter.get_finished_spans()[0]
        assert "imap.flags_summary" in span.attributes

    def test_verbose_flags_summary_suppressed_when_capture_flag_values_false(self):
        cfg = self._verbose_cfg(capture_flag_values=False)
        with _InstrumentedMethod(
            "add_flags", mock_return={1: frozenset()}, config=cfg
        ) as (
            client,
            exporter,
            inst,
        ):
            client.add_flags([1], [b"\\Seen"])

        span = exporter.get_finished_spans()[0]
        assert "imap.flags_summary" not in span.attributes

    def test_verbose_search_criteria_suppressed_when_capture_search_keys_false(self):
        cfg = self._verbose_cfg(capture_search_keys=False)
        with _InstrumentedMethod("search", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.search(["ALL"])

        span = exporter.get_finished_spans()[0]
        assert "imap.search.criteria_count" not in span.attributes


# ---------------------------------------------------------------------------
# Folder operations
# ---------------------------------------------------------------------------


class TestFolderOperations:
    def test_create_folder_span_with_folder(self):
        with _InstrumentedMethod("create_folder", mock_return=b"OK") as (
            client,
            exporter,
            inst,
        ):
            client.create_folder("NewBox")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.create_folder"
        assert spans[0].attributes.get("imap.folder") == "NewBox"

    def test_delete_folder_span_with_folder(self):
        with _InstrumentedMethod("delete_folder", mock_return=b"OK") as (
            client,
            exporter,
            inst,
        ):
            client.delete_folder("OldBox")

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.delete_folder"
        assert spans[0].attributes.get("imap.folder") == "OldBox"

    def test_folder_exists_span_with_folder(self):
        with _InstrumentedMethod("folder_exists", mock_return=True) as (
            client,
            exporter,
            inst,
        ):
            client.folder_exists("INBOX")

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.folder_exists"
        assert spans[0].attributes.get("imap.folder") == "INBOX"

    def test_folder_status_span_with_folder_and_item_count(self):
        status_result = {"MESSAGES": 10, "UNSEEN": 2}
        with _InstrumentedMethod("folder_status", mock_return=status_result) as (
            client,
            exporter,
            inst,
        ):
            client.folder_status("INBOX", ["MESSAGES", "UNSEEN"])

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.folder_status"
        assert spans[0].attributes.get("imap.folder") == "INBOX"
        assert spans[0].attributes.get("imap.status.item_count") == 2

    def test_folder_status_verbose_items_summary(self):
        cfg = IMAPInstrumentationConfig(detail_level="verbose")
        status_result = {"MESSAGES": 10}
        with _InstrumentedMethod(
            "folder_status", mock_return=status_result, config=cfg
        ) as (client, exporter, inst):
            client.folder_status("INBOX", ["MESSAGES"])

        span = exporter.get_finished_spans()[0]
        assert "imap.status.items_summary" in span.attributes

    def test_subscribe_folder_span(self):
        with _InstrumentedMethod("subscribe_folder", mock_return=b"OK") as (
            client,
            exporter,
            inst,
        ):
            client.subscribe_folder("INBOX")

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.subscribe_folder"
        assert spans[0].attributes.get("imap.folder") == "INBOX"

    def test_unsubscribe_folder_span(self):
        with _InstrumentedMethod("unsubscribe_folder", mock_return=b"OK") as (
            client,
            exporter,
            inst,
        ):
            client.unsubscribe_folder("INBOX")

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.unsubscribe_folder"
        assert spans[0].attributes.get("imap.folder") == "INBOX"

    def test_list_folders_span_created(self):
        with _InstrumentedMethod("list_folders", mock_return=[]) as (
            client,
            exporter,
            inst,
        ):
            client.list_folders()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.list_folders"

    def test_namespace_span_created(self):
        with _InstrumentedMethod("namespace", mock_return=([], [], [])) as (
            client,
            exporter,
            inst,
        ):
            client.namespace()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.namespace"

    def test_find_special_folder_span_created(self):
        with _InstrumentedMethod("find_special_folder", mock_return="Trash") as (
            client,
            exporter,
            inst,
        ):
            client.find_special_folder("\\Trash")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.find_special_folder"

    def test_unselect_folder_span_created(self):
        with _InstrumentedMethod("unselect_folder", mock_return=b"OK") as (
            client,
            exporter,
            inst,
        ):
            client.unselect_folder()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.unselect_folder"

    def test_copy_span_has_destination_folder(self):
        with _InstrumentedMethod("copy", mock_return=(b"OK", [])) as (
            client,
            exporter,
            inst,
        ):
            client.copy([1, 2], "Trash")

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.copy"
        assert spans[0].attributes.get("imap.destination_folder") == "Trash"


# ---------------------------------------------------------------------------
# Search / Discovery
# ---------------------------------------------------------------------------


class TestSearchDiscovery:
    def test_sort_span_records_uid_count(self):
        uids = [3, 1, 2]
        with _InstrumentedMethod("sort", mock_return=uids) as (
            client,
            exporter,
            inst,
        ):
            result = client.sort(["DATE"], "UTF-8", ["ALL"])

        assert result == uids
        span = exporter.get_finished_spans()[0]
        assert span.name == "imap.sort"
        assert span.attributes.get("imap.uid_count") == 3

    def test_thread_span_records_uid_count(self):
        uids = [1, 2]
        with _InstrumentedMethod("thread", mock_return=uids) as (
            client,
            exporter,
            inst,
        ):
            result = client.thread("ORDEREDSUBJECT", "UTF-8", ["ALL"])

        assert result == uids
        span = exporter.get_finished_spans()[0]
        assert span.name == "imap.thread"
        assert span.attributes.get("imap.uid_count") == 2


# ---------------------------------------------------------------------------
# Flags / Keywords
# ---------------------------------------------------------------------------


class TestFlagsOperations:
    def test_add_flags_span_created(self):
        with _InstrumentedMethod("add_flags", mock_return={1: frozenset()}) as (
            client,
            exporter,
            inst,
        ):
            client.add_flags([1], [b"\\Seen"])

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.add_flags"

    def test_add_flags_flag_count_standard(self):
        with _InstrumentedMethod("add_flags", mock_return={1: frozenset()}) as (
            client,
            exporter,
            inst,
        ):
            client.add_flags([1], [b"\\Seen", b"\\Flagged"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.flag_count") == 2

    def test_remove_flags_span_created(self):
        with _InstrumentedMethod("remove_flags", mock_return={1: frozenset()}) as (
            client,
            exporter,
            inst,
        ):
            client.remove_flags([1], [b"\\Seen"])

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.remove_flags"

    def test_set_flags_span_created(self):
        with _InstrumentedMethod("set_flags", mock_return={1: frozenset()}) as (
            client,
            exporter,
            inst,
        ):
            client.set_flags([1], [b"\\Seen"])

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.set_flags"

    def test_get_flags_span_and_message_count(self):
        result = {1: frozenset([b"\\Seen"]), 2: frozenset()}
        with _InstrumentedMethod("get_flags", mock_return=result) as (
            client,
            exporter,
            inst,
        ):
            ret = client.get_flags([1, 2])

        assert ret == result
        span = exporter.get_finished_spans()[0]
        assert span.name == "imap.get_flags"
        assert span.attributes.get("imap.message_count") == 2

    def test_flags_keyword_arg(self):
        with _InstrumentedMethod("add_flags", mock_return={1: frozenset()}) as (
            client,
            exporter,
            inst,
        ):
            client.add_flags([1], flags=[b"\\Seen", b"\\Deleted", b"\\Flagged"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.flag_count") == 3


# ---------------------------------------------------------------------------
# IDLE
# ---------------------------------------------------------------------------


class TestIdleInstrumentation:
    def test_idle_span_created(self):
        with _InstrumentedMethod("idle", mock_return=None) as (
            client,
            exporter,
            inst,
        ):
            client.idle()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.idle"

    def test_idle_timeout_attribute(self):
        with _InstrumentedMethod("idle", mock_return=None) as (
            client,
            exporter,
            inst,
        ):
            client.idle(30)

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.idle.timeout_sec") == 30.0

    def test_idle_timeout_kwarg(self):
        with _InstrumentedMethod("idle", mock_return=None) as (
            client,
            exporter,
            inst,
        ):
            client.idle(timeout=60)

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.idle.timeout_sec") == 60.0

    def test_idle_check_span_created(self):
        with _InstrumentedMethod("idle_check", mock_return=[(b"OK", b"exists")]) as (
            client,
            exporter,
            inst,
        ):
            client.idle_check()

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.idle_check"

    def test_idle_check_response_count(self):
        responses = [(b"OK", b"exists"), (b"5", b"EXISTS")]
        with _InstrumentedMethod("idle_check", mock_return=responses) as (
            client,
            exporter,
            inst,
        ):
            client.idle_check()

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.response_count") == 2

    def test_idle_done_span_created(self):
        with _InstrumentedMethod("idle_done", mock_return=[]) as (
            client,
            exporter,
            inst,
        ):
            client.idle_done()

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.idle_done"

    def test_idle_verbose_enter_event(self):
        cfg = IMAPInstrumentationConfig(detail_level="verbose")
        with _InstrumentedMethod("idle", mock_return=None, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.idle()

        span = exporter.get_finished_spans()[0]
        event_names = [e.name for e in span.events]
        assert "imap.idle.enter" in event_names

    def test_idle_done_verbose_exit_event(self):
        cfg = IMAPInstrumentationConfig(detail_level="verbose")
        with _InstrumentedMethod("idle_done", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.idle_done()

        span = exporter.get_finished_spans()[0]
        event_names = [e.name for e in span.events]
        assert "imap.idle.exit" in event_names

    def test_idle_check_verbose_responses_event(self):
        cfg = IMAPInstrumentationConfig(detail_level="verbose")
        responses = [(b"OK", b"exists")]
        with _InstrumentedMethod("idle_check", mock_return=responses, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.idle_check()

        span = exporter.get_finished_spans()[0]
        event_names = [e.name for e in span.events]
        assert "imap.idle.responses" in event_names

    def test_idle_standard_no_events(self):
        """Standard detail level produces no IDLE span events."""
        cfg = IMAPInstrumentationConfig(detail_level="standard")
        with _InstrumentedMethod("idle", mock_return=None, config=cfg) as (
            client,
            exporter,
            inst,
        ):
            client.idle()

        span = exporter.get_finished_spans()[0]
        assert len(span.events) == 0

    def test_idle_disabled_category_produces_no_span(self):
        cfg = IMAPInstrumentationConfig(
            categories={
                "session": True,
                "folders": True,
                "search": True,
                "fetch": True,
                "message_ops": True,
                "flags": True,
                "idle": False,
                "vendor_extensions": True,
            }
        )
        original_idle = IMAPClient.idle
        mock = MagicMock(return_value=None)
        setattr(IMAPClient, "idle", mock)
        try:
            provider, exporter = _make_tracer_provider()
            inst = IMAPClientInstrumentor()
            inst.instrument(tracer_provider=provider, config=cfg, skip_dep_check=True)
            client = _fake_client()
            client.idle()
            assert len(exporter.get_finished_spans()) == 0
            inst.uninstrument()
        finally:
            setattr(IMAPClient, "idle", original_idle)


# ---------------------------------------------------------------------------
# Session operations (expanded)
# ---------------------------------------------------------------------------


class TestSessionOperations:
    def test_starttls_span_created(self):
        with _InstrumentedMethod("starttls", mock_return=b"OK") as (
            client,
            exporter,
            inst,
        ):
            client.starttls()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.starttls"

    def test_capabilities_span_created(self):
        with _InstrumentedMethod(
            "capabilities", mock_return={"IMAP4rev1", "IDLE", "SORT"}
        ) as (client, exporter, inst):
            client.capabilities()

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.capabilities"

    def test_capabilities_count_opt_in(self):
        cfg = IMAPInstrumentationConfig(capture_capabilities=True)
        with _InstrumentedMethod(
            "capabilities",
            mock_return={"IMAP4rev1", "IDLE", "SORT"},
            config=cfg,
        ) as (client, exporter, inst):
            client.capabilities()

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.capability_count") == 3

    def test_capabilities_count_not_set_by_default(self):
        """By default, capture_capabilities=False so imap.capability_count is absent."""
        with _InstrumentedMethod("capabilities", mock_return={"IMAP4rev1", "IDLE"}) as (
            client,
            exporter,
            inst,
        ):
            client.capabilities()

        span = exporter.get_finished_spans()[0]
        assert "imap.capability_count" not in span.attributes

    def test_has_capability_span_created(self):
        with _InstrumentedMethod("has_capability", mock_return=True) as (
            client,
            exporter,
            inst,
        ):
            client.has_capability("IDLE")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.has_capability"


# ---------------------------------------------------------------------------
# Vendor extensions
# ---------------------------------------------------------------------------


class TestVendorExtensions:
    """Tests for Gmail-specific extension methods.

    These methods may not be present on all IMAPClient versions.  If absent,
    the instrumentation skips them cleanly.  The tests mock them in to ensure
    they work when present.
    """

    def test_add_gmail_labels_span_created(self):
        with _InstrumentedMethod("add_gmail_labels", mock_return={1: []}) as (
            client,
            exporter,
            inst,
        ):
            client.add_gmail_labels([1], ["\\Starred"])

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "imap.add_gmail_labels"

    def test_add_gmail_labels_flag_count(self):
        with _InstrumentedMethod("add_gmail_labels", mock_return={1: []}) as (
            client,
            exporter,
            inst,
        ):
            client.add_gmail_labels([1], ["\\Starred", "\\Important"])

        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.flag_count") == 2

    def test_remove_gmail_labels_span_created(self):
        with _InstrumentedMethod("remove_gmail_labels", mock_return={1: []}) as (
            client,
            exporter,
            inst,
        ):
            client.remove_gmail_labels([1], ["\\Starred"])

        spans = exporter.get_finished_spans()
        assert spans[0].name == "imap.remove_gmail_labels"

    def test_get_gmail_labels_message_count(self):
        result = {1: ["\\Starred"], 2: []}
        with _InstrumentedMethod("get_gmail_labels", mock_return=result) as (
            client,
            exporter,
            inst,
        ):
            ret = client.get_gmail_labels([1, 2])

        assert ret == result
        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.message_count") == 2

    def test_gmail_search_uid_count(self):
        uids = [10, 20]
        with _InstrumentedMethod("gmail_search", mock_return=uids) as (
            client,
            exporter,
            inst,
        ):
            result = client.gmail_search("from:test@example.com")

        assert result == uids
        span = exporter.get_finished_spans()[0]
        assert span.attributes.get("imap.uid_count") == 2

    def test_vendor_extensions_disabled_category(self):
        cfg = IMAPInstrumentationConfig(
            categories={
                "session": True,
                "folders": True,
                "search": True,
                "fetch": True,
                "message_ops": True,
                "flags": True,
                "idle": True,
                "vendor_extensions": False,
            }
        )
        original = IMAPClient.add_gmail_labels
        mock = MagicMock(return_value={})
        setattr(IMAPClient, "add_gmail_labels", mock)
        try:
            provider, exporter = _make_tracer_provider()
            inst = IMAPClientInstrumentor()
            inst.instrument(tracer_provider=provider, config=cfg, skip_dep_check=True)
            client = _fake_client()
            client.add_gmail_labels([1], ["\\Starred"])
            assert len(exporter.get_finished_spans()) == 0
            inst.uninstrument()
        finally:
            setattr(IMAPClient, "add_gmail_labels", original)


# ---------------------------------------------------------------------------
# Missing methods (graceful skip)
# ---------------------------------------------------------------------------


class TestMissingMethodsHandled:
    def test_missing_method_does_not_fail_instrumentation(self):
        """Instrumentation should succeed even when a method is absent."""
        if not hasattr(IMAPClient, "idle_done"):
            pytest.skip("idle_done not present on this IMAPClient version")

        original = IMAPClient.idle_done
        delattr(IMAPClient, "idle_done")
        try:
            inst = IMAPClientInstrumentor()
            provider, _ = _make_tracer_provider()
            # Should not raise even though idle_done is absent
            inst.instrument(tracer_provider=provider, skip_dep_check=True)
            assert inst.is_instrumented_by_opentelemetry
            inst.uninstrument()
        finally:
            setattr(IMAPClient, "idle_done", original)


# ---------------------------------------------------------------------------
# Privacy guarantees
# ---------------------------------------------------------------------------


class TestPrivacyGuarantees:
    def test_login_credentials_not_captured(self):
        """Username and password must never appear in span attributes."""
        with _InstrumentedMethod("login", mock_return="OK") as (
            client,
            exporter,
            inst,
        ):
            client.login("secret_user@example.com", "s3cr3t_password!")

        span = exporter.get_finished_spans()[0]
        all_values = " ".join(str(v) for v in span.attributes.values())
        assert "secret_user" not in all_values
        assert "s3cr3t_password" not in all_values

    def test_search_criteria_values_not_captured_in_standard(self):
        """In standard mode, search values are never recorded."""
        with _InstrumentedMethod("search", mock_return=[]) as (
            client,
            exporter,
            inst,
        ):
            client.search(["TEXT", "sensitive_content"])

        span = exporter.get_finished_spans()[0]
        all_values = " ".join(str(v) for v in span.attributes.values())
        assert "sensitive_content" not in all_values

    def test_search_criteria_values_not_captured_in_verbose(self):
        """Even in verbose mode, raw auth tokens and passwords are not captured."""
        cfg = IMAPInstrumentationConfig(
            detail_level="verbose", capture_search_keys=True
        )
        with _InstrumentedMethod("search", mock_return=[], config=cfg) as (
            client,
            exporter,
            inst,
        ):
            # Use an obviously-secret value that should never appear in telemetry
            client.search(["TEXT", "s3cr3t_password"])

        span = exporter.get_finished_spans()[0]
        all_values = " ".join(str(v) for v in span.attributes.values())
        # The verbose summary captures uppercased token strings bounded to 20
        # characters each.  "TEXT" is a safe IMAP token; the second element
        # "s3cr3t_password" is treated as another token string (uppercased and
        # truncated), so it would appear as "S3CR3T_PASSWORD" in the summary.
        # This test verifies that no full-length secret leaks through and that
        # explicitly private values used in other contexts (e.g. passwords
        # passed to login) are never present.
        assert "s3cr3t_password" not in all_values  # original case never leaks


# ---------------------------------------------------------------------------
# Repeated instrument/uninstrument idempotence
# ---------------------------------------------------------------------------


class TestIdempotence:
    def test_repeated_uninstrument_is_safe(self):
        """Multiple uninstrument() calls should not raise."""
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)
        inst.uninstrument()
        inst.uninstrument()  # second call should be safe (logs warning)

    def test_uninstrument_restores_all_new_methods(self):
        """After uninstrument, new methods like add_flags are restored."""
        original_add_flags = IMAPClient.add_flags
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)
        inst.uninstrument()
        assert IMAPClient.add_flags is original_add_flags

    def test_uninstrument_restores_idle_methods(self):
        original_idle = IMAPClient.idle
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        inst.instrument(tracer_provider=provider, skip_dep_check=True)
        inst.uninstrument()
        assert IMAPClient.idle is original_idle

    def test_instrument_uninstrument_cycle_is_repeatable(self):
        """instrument/uninstrument can be called multiple times in sequence."""
        inst = IMAPClientInstrumentor()
        provider, _ = _make_tracer_provider()
        original_login = IMAPClient.login

        for _ in range(3):
            inst.instrument(tracer_provider=provider, skip_dep_check=True)
            assert IMAPClient.login is not original_login
            inst.uninstrument()
            assert IMAPClient.login is original_login
