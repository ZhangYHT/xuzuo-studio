"""Check the frozen HTTPS stack with an in-memory response, never a real token.

Build this entry point separately; it is not part of the product release bundle.
The default SSL context and proxy handlers are constructed before substituting
only the network I/O, so missing frozen runtime resources still fail this check.
"""

import io
import json
from pathlib import Path
import ssl
import sys
import traceback
import urllib.error
import urllib.request

from workbench.errors import DomainError
from workbench.integration import NoRedirect, request_bridge


def verify_network_stack():
    context = ssl.create_default_context()
    if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
        raise RuntimeError("Default HTTPS verification is not enabled")
    original = urllib.request.build_opener
    opener = original(NoRedirect())
    if not any(isinstance(handler, urllib.request.HTTPSHandler) for handler in opener.handlers):
        raise RuntimeError("Default HTTPS handler is missing")

    calls = []

    def fixture_open(request, timeout):
        if request.full_url != "https://sync.invalid/v1/accounts" or timeout != 15:
            raise RuntimeError("Unexpected fixture destination")
        # This value exists only in memory and is never saved in the result.
        if request.get_header("Authorization") != "Bearer fictional-smoke-value":
            raise RuntimeError("Request authorization assembly failed")
        calls.append(request.get_method())
        return io.BytesIO(b'{"accounts":[]}')

    def fixture_opener(*handlers):
        result = original(*handlers)
        result.open = fixture_open
        return result

    try:
        urllib.request.build_opener = fixture_opener
        if request_bridge("https://sync.invalid", "fictional-smoke-value", "/v1/accounts") != {"accounts": []}:
            raise RuntimeError("Fixture response did not pass the production transport")

        def failed_open(request, timeout):
            raise urllib.error.URLError(ssl.SSLCertVerificationError("fictional certificate rejection"))

        def failed_opener(*handlers):
            result = original(*handlers)
            result.open = failed_open
            return result

        urllib.request.build_opener = failed_opener
        try:
            request_bridge("https://sync.invalid", "fictional-smoke-value", "/v1/accounts")
        except DomainError as exc:
            if exc.code != "bridge_unavailable" or exc.status != 503:
                raise RuntimeError("Certificate failures are not handled safely") from None
        else:
            raise RuntimeError("Certificate failure was accepted")
    finally:
        urllib.request.build_opener = original
    return {"default_ssl_verification": True, "default_opener": True,
            "bridge_fixture": calls == ["GET"], "certificate_failure_handled": True}


if __name__ == "__main__":
    target = Path(sys.argv[1]).resolve()
    try:
        result = verify_network_stack()
    except Exception as exc:
        result = {"error": type(exc).__name__, "locations": [
            f"{Path(frame.filename).name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)
        ]}
    target.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    raise SystemExit(1 if "error" in result else 0)
