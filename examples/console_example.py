#!/usr/bin/env python
"""
Minimal example: IMAP operations with OpenTelemetry traces emitted to the
console (stdout) via the ConsoleSpanExporter.

This script does NOT connect to a real IMAP server. It monkey-patches the
IMAPClient methods so you can see the span output without a live mailbox.

Usage:
    python examples/console_example.py
"""

from __future__ import annotations

from unittest.mock import patch

from imapclient import IMAPClient

# ── OpenTelemetry SDK setup ────────────────────────────────────────────────
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.export import ConsoleSpanExporter

provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
trace.set_tracer_provider(provider)

# ── Instrumentation ────────────────────────────────────────────────────────
from opentelemetry.instrumentation.imapclient import IMAPClientInstrumentor

# ── Fake IMAP responses (no real server needed) ────────────────────────────
FAKE_FOLDER_STATUS = {
    b"MESSAGES": 42,
    b"RECENT": 0,
    b"UIDNEXT": 100,
    b"UIDVALIDITY": 1,
    b"UNSEEN": 5,
}
FAKE_UIDS = [1, 2, 3, 4, 5]
FAKE_MESSAGES = {
    uid: {b"RFC822.SIZE": 1024, b"FLAGS": (b"\\Seen",)} for uid in FAKE_UIDS
}

# Patch the real network methods BEFORE instrumenting so the wrappers
# capture the mocks as their "original" implementations.
with (
    patch.object(IMAPClient, "login", return_value="OK logged in"),
    patch.object(IMAPClient, "select_folder", return_value=FAKE_FOLDER_STATUS),
    patch.object(IMAPClient, "search", return_value=FAKE_UIDS),
    patch.object(IMAPClient, "fetch", return_value=FAKE_MESSAGES),
    patch.object(IMAPClient, "logout", return_value=b"BYE"),
):
    IMAPClientInstrumentor().instrument(tracer_provider=provider)

    # ── Simulated flow ─────────────────────────────────────────────────────
    client = IMAPClient.__new__(IMAPClient)
    client.host = "imap.example.com"
    client.port = 993

    print("\n=== Connecting and logging in ===")
    result = client.login("user@example.com", "s3cr3t")
    print(f"  login → {result}")

    print("\n=== Selecting INBOX ===")
    status = client.select_folder("INBOX")
    print(f"  select_folder → {status}")

    print("\n=== Searching for messages ===")
    uids = client.search(["NOT", "DELETED"])
    print(f"  search → {uids}")

    print("\n=== Fetching metadata ===")
    messages = client.fetch(uids, [b"RFC822.SIZE", b"FLAGS"])
    print(f"  fetch → {len(messages)} messages")

    print("\n=== Logging out ===")
    client.logout()
    print("  Done.\n")

    IMAPClientInstrumentor().uninstrument()

# Flush remaining spans
provider.force_flush()
print("\nAll spans emitted above ↑")
