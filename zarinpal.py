"""Zarinpal REST API v4 client.

Only the HTTP/config layer lives here; payment records and state transitions
belong to the Flask application.
"""

from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import json
import os
import re
import socket
import ssl

try:
    import certifi
except ImportError:  # pragma: no cover - fallback to system CA store
    certifi = None

SANDBOX_BASE_URL = "https://sandbox.zarinpal.com"
LIVE_BASE_URL = "https://payment.zarinpal.com"

REQUEST_PATH = "/pg/v4/payment/request.json"
VERIFY_PATH = "/pg/v4/payment/verify.json"
START_PAY_PATH = "/pg/StartPay/"

DEFAULT_TIMEOUT_SECONDS = 15.0
MERCHANT_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
PLACEHOLDER_MERCHANT_IDS = {
    "00000000-0000-0000-0000-000000000000",
    "11111111-1111-1111-1111-111111111111",
    "12345678-1234-1234-1234-123456789012",
}
# Gateway errors that mean "try again later", not a final rejection.
TEMPORARY_VERIFY_CODES = {-12, -52}


class ZarinpalError(Exception):
    """Base class for Zarinpal client errors."""


class ZarinpalConfigError(ZarinpalError):
    """Invalid or incomplete Zarinpal configuration."""


class GatewayRejected(ZarinpalError):
    """The gateway gave a definitive negative answer."""

    def __init__(self, code, message=""):
        self.code = code
        self.message = message
        super().__init__(f"Zarinpal rejected the request (code={code})")


class GatewayTemporaryError(ZarinpalError):
    """Network error, timeout, invalid response or temporary gateway failure.

    The caller cannot know whether the gateway processed the operation.
    """

    def __init__(self, reason, code=None):
        self.reason = reason
        self.code = code
        super().__init__(f"Zarinpal temporary error ({reason})")


@dataclass(frozen=True)
class ZarinpalConfig:
    mode: str
    merchant_id: str
    callback_url: str
    timeout: float
    request_url: str
    verify_url: str

    @property
    def start_pay_base_url(self):
        return start_pay_base_url(self.mode)


def _base_url(mode):
    if mode == "sandbox":
        return SANDBOX_BASE_URL
    if mode == "live":
        return LIVE_BASE_URL
    raise ZarinpalConfigError("invalid ZARINPAL_MODE")


def request_url(mode):
    return _base_url(mode) + REQUEST_PATH


def verify_url(mode):
    return _base_url(mode) + VERIFY_PATH


def start_pay_base_url(mode):
    return _base_url(mode) + START_PAY_PATH


def start_pay_url(mode, authority):
    return start_pay_base_url(mode) + authority


def _is_placeholder_merchant_id(merchant_id):
    value = merchant_id.lower()
    compact = value.replace("-", "")
    return (
        value in PLACEHOLDER_MERCHANT_IDS
        or "xxxx" in value
        or "example" in value
        or "sample" in value
        or len(set(compact)) <= 2
    )


def _parse_timeout(raw):
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TIMEOUT_SECONDS
    try:
        timeout = float(raw)
    except (TypeError, ValueError):
        raise ZarinpalConfigError("invalid ZARINPAL_TIMEOUT_SECONDS")
    if not (1.0 <= timeout <= 60.0):
        raise ZarinpalConfigError("invalid ZARINPAL_TIMEOUT_SECONDS")
    return timeout


def get_timeout(environ=None):
    env = os.environ if environ is None else environ
    return _parse_timeout(env.get("ZARINPAL_TIMEOUT_SECONDS"))


def load_config(environ=None):
    env = os.environ if environ is None else environ

    mode = (env.get("ZARINPAL_MODE") or "sandbox").strip().lower()
    if mode not in ("sandbox", "live"):
        raise ZarinpalConfigError("invalid ZARINPAL_MODE")

    merchant_id = (env.get("ZARINPAL_MERCHANT_ID") or "").strip()
    if not merchant_id:
        raise ZarinpalConfigError("missing ZARINPAL_MERCHANT_ID")
    if not MERCHANT_ID_RE.fullmatch(merchant_id):
        raise ZarinpalConfigError("invalid ZARINPAL_MERCHANT_ID")

    callback_url = (env.get("ZARINPAL_CALLBACK_URL") or "").strip()
    parsed = urlparse(callback_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ZarinpalConfigError("invalid ZARINPAL_CALLBACK_URL")
    if parsed.username or parsed.password:
        raise ZarinpalConfigError("invalid ZARINPAL_CALLBACK_URL")

    if mode == "live":
        if _is_placeholder_merchant_id(merchant_id):
            raise ZarinpalConfigError("placeholder merchant id is not allowed in live mode")
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme != "https":
            raise ZarinpalConfigError("live callback must use HTTPS")
        if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or hostname.endswith(".local"):
            raise ZarinpalConfigError("live callback host is not valid")

    timeout = _parse_timeout(env.get("ZARINPAL_TIMEOUT_SECONDS"))

    return ZarinpalConfig(
        mode=mode,
        merchant_id=merchant_id,
        callback_url=callback_url,
        timeout=timeout,
        request_url=request_url(mode),
        verify_url=verify_url(mode),
    )


def _ssl_context():
    if certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def _post_json(url, payload, timeout, opener=None):
    body = json.dumps(payload).encode("utf-8")
    req = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        if opener is None:
            response_ctx = urlopen(req, timeout=timeout, context=_ssl_context())
        else:
            response_ctx = opener(req, timeout=timeout)
        with response_ctx as response:
            status = getattr(response, "status", None) or response.getcode()
            raw = response.read()
    except HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read()
        except Exception:
            raw = b""
    except (socket.timeout, TimeoutError):
        raise GatewayTemporaryError("timeout")
    except URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise GatewayTemporaryError("timeout")
        raise GatewayTemporaryError("network")
    except OSError:
        raise GatewayTemporaryError("network")

    parsed = None
    if raw:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None

    return status, parsed


def _error_code_from_response(parsed):
    """Extract an integer error code without exposing response details."""
    if not isinstance(parsed, dict):
        return None
    errors = parsed.get("errors")
    if isinstance(errors, dict):
        code = errors.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, dict) and isinstance(item.get("code"), int):
                return item["code"]
    data = parsed.get("data")
    if isinstance(data, dict):
        code = data.get("code")
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


def _has_errors_field(parsed):
    if not isinstance(parsed, dict):
        return False
    errors = parsed.get("errors")
    if isinstance(errors, dict) and errors:
        return True
    if isinstance(errors, list) and errors:
        return True
    return False


def _parse_ref_id(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        ref_id = int(value)
    except (TypeError, ValueError):
        return None
    return ref_id if ref_id > 0 else None


def request_payment(
    config,
    amount_rial,
    description,
    mobile=None,
    order_id=None,
    opener=None,
):
    payload = {
        "merchant_id": config.merchant_id,
        "amount": int(amount_rial),
        "currency": "IRR",
        "callback_url": config.callback_url,
        "description": description,
    }
    metadata = {}
    if mobile:
        metadata["mobile"] = mobile
    if order_id is not None:
        metadata["order_id"] = str(order_id)
    if metadata:
        payload["metadata"] = metadata

    status_code, parsed = _post_json(
        config.request_url, payload, config.timeout, opener=opener
    )

    if status_code is not None and status_code >= 500:
        raise GatewayTemporaryError("http_5xx", code=status_code)
    if parsed is None:
        raise GatewayTemporaryError("invalid_response", code=status_code)

    data = parsed.get("data") if isinstance(parsed, dict) else None
    if isinstance(data, dict) and data.get("code") == 100:
        authority = data.get("authority")
        if isinstance(authority, str) and authority.strip():
            return {"code": 100, "authority": authority.strip()}
        raise GatewayTemporaryError("invalid_response", code=status_code)

    code = _error_code_from_response(parsed)
    if code is not None or _has_errors_field(parsed):
        raise GatewayRejected(code, "gateway rejected request")

    raise GatewayTemporaryError("invalid_response", code=status_code)


def verify_payment(mode, merchant_id, amount_rial, authority, timeout=None, opener=None):
    timeout_value = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
    payload = {
        "merchant_id": merchant_id,
        "amount": int(amount_rial),
        "authority": authority,
    }
    status_code, parsed = _post_json(
        verify_url(mode), payload, timeout_value, opener=opener
    )

    if status_code is not None and status_code >= 500:
        raise GatewayTemporaryError("http_5xx", code=status_code)
    if parsed is None:
        raise GatewayTemporaryError("invalid_response", code=status_code)

    data = parsed.get("data") if isinstance(parsed, dict) else None
    if isinstance(data, dict):
        code = data.get("code")
        if code in (100, 101):
            # Do not read, store or log card_pan / card_hash.
            return {"code": code, "ref_id": _parse_ref_id(data.get("ref_id"))}
        if isinstance(code, int) and not isinstance(code, bool) and code < 0:
            if code in TEMPORARY_VERIFY_CODES:
                raise GatewayTemporaryError("gateway_temporary", code=code)
            raise GatewayRejected(code, "gateway rejected verify")

    code = _error_code_from_response(parsed)
    if code is not None:
        if code in TEMPORARY_VERIFY_CODES:
            raise GatewayTemporaryError("gateway_temporary", code=code)
        raise GatewayRejected(code, "gateway rejected verify")

    if _has_errors_field(parsed):
        raise GatewayTemporaryError("invalid_response", code=status_code)

    raise GatewayTemporaryError("invalid_response", code=status_code)
