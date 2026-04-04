# opentelemetry-instrumentation-imapclient

OpenTelemetry instrumentation for [IMAPClient](https://imapclient.readthedocs.io/) — adds distributed tracing to IMAP operations via runtime monkey-patching without modifying IMAPClient source code.

## Install

Install from a public GitHub Release asset (no git required):

```bash
pip install https://github.com/abartrim/imapyotel/releases/download/<tag>/opentelemetry_instrumentation_imapclient-<version>-py3-none-any.whl
```

Replace `<tag>` and `<version>` with a published release (for example,
`v0.1.0` and `0.1.0`). Browse available assets at:
`https://github.com/abartrim/imapyotel/releases`.

Or install directly from GitHub source:

```bash
pip install git+https://github.com/abartrim/imapyotel.git@main
```

PyPI publishing is not available yet.

Or for development (editable install from this repository):

```bash
pip install -e ".[dev]"
```

## Quick Start

```python
from imapclient import IMAPClient
from opentelemetry.instrumentation.imapclient import IMAPClientInstrumentor

# Instrument once at application startup
IMAPClientInstrumentor().instrument()

# Use IMAPClient normally — every call now emits a span
client = IMAPClient("imap.example.com", port=993, ssl=True)
client.login("user@example.com", "password")
client.select_folder("INBOX")
uids = client.search(["NOT", "DELETED"])
data  = client.fetch(uids, ["RFC822"])
client.logout()
```

### With a custom TracerProvider

```python
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.export import ConsoleSpanExporter

provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

IMAPClientInstrumentor().instrument(tracer_provider=provider)
```

### Request / Response Hooks

Hooks let you add custom attributes to spans without forking the instrumentation.

```python
def request_hook(span, instance, args, kwargs):
    """Called before the IMAP method executes."""
    span.set_attribute("app.user", "alice")

def response_hook(span, instance, return_value):
    """Called after the IMAP method returns successfully."""
    span.set_attribute("app.result_type", type(return_value).__name__)

IMAPClientInstrumentor().instrument(
    request_hook=request_hook,
    response_hook=response_hook,
)
```

### Uninstrument

```python
IMAPClientInstrumentor().uninstrument()
```

The original IMAPClient methods are restored exactly as they were before `instrument()` was called.

---

## Configuration

Pass an `IMAPInstrumentationConfig` instance as the `config` keyword argument to `instrument()` to control which categories are traced and how much detail is captured.

```python
from opentelemetry.instrumentation.imapclient import (
    IMAPClientInstrumentor,
    IMAPInstrumentationConfig,
)

IMAPClientInstrumentor().instrument(
    tracer_provider=provider,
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
```

All parameters are optional — the defaults shown above are used when `config` is omitted entirely.

### Categories

| Category | Methods |
|---|---|
| `session` | `login`, `logout`, `starttls`, `noop`, `capabilities`, `has_capability` |
| `folders` | `list_folders`, `create_folder`, `delete_folder`, `folder_exists`, `folder_status`, `select_folder`, `unselect_folder`, `subscribe_folder`, `unsubscribe_folder`, `find_special_folder`, `namespace` |
| `search` | `search`, `sort`, `thread` |
| `fetch` | `fetch` |
| `message_ops` | `append`, `copy`, `move`, `delete_messages`, `expunge` |
| `flags` | `add_flags`, `remove_flags`, `set_flags`, `get_flags` |
| `idle` | `idle`, `idle_check`, `idle_done` |
| `vendor_extensions` | `add_gmail_labels`, `remove_gmail_labels`, `get_gmail_labels`, `gmail_search` |

Set a category to `False` to skip wrapping all methods in that group. The instrumentation silently skips any method that is absent from the installed `IMAPClient` version (e.g. vendor-specific methods).

### Detail Levels

| Level | Attributes included |
|---|---|
| `"minimal"` | Base connection attributes only (`messaging.system`, `server.address`, `server.port`, `imap.command`) plus error/exception recording |
| `"standard"` (default) | Minimal + safe folder names (`imap.folder`, `imap.destination_folder`) and result counts (`imap.uid_count`, `imap.message_count`, etc.) |
| `"verbose"` | Standard + bounded/sanitized summaries for search criteria, fetch items, flags, and IDLE responses; IDLE span events |

### Configuration Options

| Option | Type | Default | Description |
|---|---|---|---|
| `categories` | `dict[str, bool]` | all `True` | Enable/disable entire method categories |
| `detail_level` | `str` | `"standard"` | Attribute richness: `"minimal"`, `"standard"`, or `"verbose"` |
| `capture_folders` | `bool` | `True` | Record folder names as `imap.folder` / `imap.destination_folder` |
| `capture_counts` | `bool` | `True` | Record result-size counts (`imap.uid_count`, etc.) |
| `capture_capabilities` | `bool` | `False` | Record `imap.capability_count` from `capabilities()` |
| `capture_search_keys` | `bool` | `True` | Record sanitized search criteria summary (verbose only) |
| `capture_flag_values` | `bool` | `True` | Record bounded flags/label summary (verbose only) |

---

## Span Attributes

Every instrumented span carries these base attributes:

| Attribute | Value |
|---|---|
| `messaging.system` | `"imap"` |
| `server.address` | Hostname from `IMAPClient.host` |
| `server.port` | Port from `IMAPClient.port` |
| `imap.command` | Uppercased method name (e.g. `LOGIN`) |

### Standard-level attributes

| Attribute | Methods | Description |
|---|---|---|
| `imap.folder` | `select_folder`, `create_folder`, `delete_folder`, `folder_exists`, `folder_status`, `append`, `move`, `subscribe_folder`, `unsubscribe_folder` | Mailbox name |
| `imap.destination_folder` | `copy` | Destination mailbox name |
| `imap.uid_count` | `search`, `sort`, `thread`, `gmail_search` | Number of UIDs returned |
| `imap.message_count` | `fetch`, `get_flags`, `get_gmail_labels` | Number of messages returned |
| `imap.flag_count` | `add_flags`, `remove_flags`, `set_flags`, `add_gmail_labels`, `remove_gmail_labels` | Number of flags/labels in the call |
| `imap.response_count` | `idle_check`, `idle_done` | Number of IDLE response lines |
| `imap.capability_count` | `capabilities` | Server capability count (requires `capture_capabilities=True`) |
| `imap.status.item_count` | `folder_status` | Number of status items requested |
| `imap.idle.timeout_sec` | `idle` | Timeout in seconds if provided |

### Verbose-level attributes

| Attribute | Methods | Description |
|---|---|---|
| `imap.search.criteria_count` | `search` | Number of criteria tokens |
| `imap.search.criteria_summary` | `search` | Bounded summary of criteria *tokens* (no values) |
| `imap.search.has_modseq` | `search` | `True` if `MODSEQ` token present |
| `imap.search.has_header_clause` | `search` | `True` if `HEADER` token present |
| `imap.fetch.item_count` | `fetch` | Number of fetch spec items |
| `imap.fetch.items_summary` | `fetch` | Bounded summary of fetch spec items |
| `imap.flags_summary` | `add_flags`, `remove_flags`, `set_flags`, `add_gmail_labels`, `remove_gmail_labels` | Bounded summary of flag/label names |
| `imap.status.items_summary` | `folder_status` | Bounded summary of requested status items |

### IDLE span events (verbose only)

| Event | Span | Description |
|---|---|---|
| `imap.idle.enter` | `idle` | Recorded at the start of the IDLE call |
| `imap.idle.responses` | `idle_check`, `idle_done` | Recorded with `response_count` attribute |
| `imap.idle.exit` | `idle_done` | Recorded when IDLE is terminated |

---

## Method Coverage

| Method | Category | Instrumented | Notes |
|---|---|---|---|
| `login` | session | ✅ | Credentials are **never** captured |
| `logout` | session | ✅ | |
| `starttls` | session | ✅ | |
| `noop` | session | ✅ | |
| `capabilities` | session | ✅ | Capability count opt-in (`capture_capabilities=True`) |
| `has_capability` | session | ✅ | |
| `list_folders` | folders | ✅ | |
| `create_folder` | folders | ✅ | Sets `imap.folder` |
| `delete_folder` | folders | ✅ | Sets `imap.folder` |
| `folder_exists` | folders | ✅ | Sets `imap.folder` |
| `folder_status` | folders | ✅ | Sets `imap.folder`, `imap.status.item_count` |
| `select_folder` | folders | ✅ | Sets `imap.folder` |
| `unselect_folder` | folders | ✅ | |
| `subscribe_folder` | folders | ✅ | Sets `imap.folder` |
| `unsubscribe_folder` | folders | ✅ | Sets `imap.folder` |
| `find_special_folder` | folders | ✅ | |
| `namespace` | folders | ✅ | |
| `search` | search | ✅ | Sets `imap.uid_count`; verbose adds criteria analysis |
| `sort` | search | ✅ | Sets `imap.uid_count` |
| `thread` | search | ✅ | Sets `imap.uid_count` |
| `fetch` | fetch | ✅ | Sets `imap.message_count`; verbose adds items analysis |
| `append` | message_ops | ✅ | Sets `imap.folder` |
| `copy` | message_ops | ✅ | Sets `imap.destination_folder` |
| `move` | message_ops | ✅ | Sets `imap.folder` (destination) |
| `delete_messages` | message_ops | ✅ | |
| `expunge` | message_ops | ✅ | |
| `add_flags` | flags | ✅ | Sets `imap.flag_count` |
| `remove_flags` | flags | ✅ | Sets `imap.flag_count` |
| `set_flags` | flags | ✅ | Sets `imap.flag_count` |
| `get_flags` | flags | ✅ | Sets `imap.message_count` |
| `idle` | idle | ✅ | Sets `imap.idle.timeout_sec` if provided |
| `idle_check` | idle | ✅ | Sets `imap.response_count` |
| `idle_done` | idle | ✅ | Sets `imap.response_count` |
| `add_gmail_labels` | vendor_extensions | ✅ | Sets `imap.flag_count` |
| `remove_gmail_labels` | vendor_extensions | ✅ | Sets `imap.flag_count` |
| `get_gmail_labels` | vendor_extensions | ✅ | Sets `imap.message_count` |
| `gmail_search` | vendor_extensions | ✅ | Sets `imap.uid_count` |

---

## Privacy and Safety

The instrumentation is designed to be privacy-safe by default:

- **Credentials are never captured.** `login` arguments are not recorded.
- **Message bodies are never captured.** `fetch` result payloads are not recorded.
- **Search values are never captured.** Only the structural tokens of search criteria (e.g. `NOT`, `DELETED`, `MODSEQ`) appear in summaries — not the accompanying value operands.
- **Capability strings are opt-out.** Capability count is disabled by default (`capture_capabilities=False`) because capability strings can reveal server identity.
- **All summaries are length-bounded.** Summary strings are truncated to at most 200 characters; lists are capped at 10 items.
- **Unknown bytes are safely decoded.** Folder name bytes are decoded with IMAP modified UTF-7 and fall back to UTF-8 replacement decoding — telemetry never alters application control flow.

---

## Error Handling

When an instrumented method raises an exception the span:
- records the exception via `span.record_exception(exc)`
- sets status to `ERROR` with the exception message as the description

The exception is always re-raised so existing error-handling code is unaffected.

---

## Folder Name Decoding

For methods that include mailbox names (`select_folder`, `append`, `move`, etc.),
the instrumentation resolves folder arguments as follows:

- `str` values are used directly.
- `bytes` values are decoded using IMAP modified UTF-7 (RFC 3501 convention).
- If modified UTF-7 decoding fails, a safe UTF-8 replacement decode is used.

This fail-open behavior ensures telemetry never changes application control flow
for unusual mailbox bytes while still emitting a useful `imap.folder` value.

---

## Running the Example

```bash
python examples/console_example.py
```

This prints JSON-formatted spans to stdout using the `ConsoleSpanExporter`. No live IMAP server is required — all methods are mocked.

## Running Tests

```bash
pytest
```

## Known Limitations

- `oauth2_login`, `oauthbearer_login`, `sasl_login`, and `plain_login` are not wrapped (use `login` as the entry point in most applications).
- Methods absent from the installed `IMAPClient` version (e.g. some vendor-specific methods) are skipped cleanly without failing the overall setup.
- `IMAPClientInstrumentor` is a singleton; calling `instrument()` a second time emits a warning and is a no-op.

## License

This project is licensed under Apache License 2.0. See [LICENSE](LICENSE).
