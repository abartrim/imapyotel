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

## Span Attributes

Every instrumented span carries these attributes:

| Attribute | Value |
|---|---|
| `messaging.system` | `"imap"` |
| `server.address` | Hostname from `IMAPClient.host` |
| `server.port` | Port from `IMAPClient.port` |
| `imap.command` | Uppercased method name (e.g. `LOGIN`) |

Method-specific attributes:

| Method | Extra Attribute | Description |
|---|---|---|
| `select_folder` | `imap.folder` | The mailbox name |
| `append` | `imap.folder` | The destination mailbox |
| `move` | `imap.folder` | The destination mailbox |
| `search` | `imap.uid_count` | Number of UIDs returned |
| `fetch` | `imap.message_count` | Number of messages returned |

## Method Coverage

| Method | Instrumented | Notes |
|---|---|---|
| `login` | ✅ | Credentials are **not** captured |
| `logout` | ✅ | |
| `noop` | ✅ | |
| `select_folder` | ✅ | Sets `imap.folder` |
| `search` | ✅ | Sets `imap.uid_count` |
| `fetch` | ✅ | Sets `imap.message_count` |
| `append` | ✅ | Sets `imap.folder` |
| `copy` | ✅ | |
| `move` | ✅ | Sets `imap.folder` (destination) |
| `delete_messages` | ✅ | |
| `expunge` | ✅ | |

## Error Handling

When an instrumented method raises an exception the span:
- records the exception via `span.record_exception(exc)`
- sets status to `ERROR` with the exception message as the description

The exception is always re-raised so existing error-handling code is unaffected.

## Folder Name Decoding

For methods that include mailbox names (`select_folder`, `append`, `move`),
the instrumentation resolves folder arguments as follows:

- `str` values are used directly.
- `bytes` values are decoded using IMAP modified UTF-7 (RFC 3501 convention).
- If modified UTF-7 decoding fails, a safe UTF-8 replacement decode is used.

This fail-open behavior ensures telemetry never changes application control flow
for unusual mailbox bytes while still emitting a useful `imap.folder` value.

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

- Only the 11 methods listed in the coverage table are instrumented. Other `IMAPClient` methods (`idle`, `sort`, `thread`, etc.) are not wrapped.
- `oauth2_login`, `oauthbearer_login`, `sasl_login`, and `plain_login` are not wrapped (use `login` as the entry point in most applications).
- `imap.folder` is not set on `copy` because the destination is the second positional argument and IMAPClient's `copy` signature does not use a single `dest_folder` keyword.
- Message body content is intentionally never captured in span attributes to avoid sensitive data leakage.
- `IMAPClientInstrumentor` is a singleton; calling `instrument()` a second time emits a warning and is a no-op.

## License

This project is licensed under Apache License 2.0. See [LICENSE](LICENSE).
