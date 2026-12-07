"""Redact API keys and full RPC URLs in logs, printed JSON, errors, and tracebacks.

Never print or log HELIUS_API_KEY or the full SOLANA_RPC_URL. Call install() once
at import (from config) so uncaught exceptions are also scrubbed.
"""
import logging
import os
import re
import sys
import traceback
from urllib.parse import urlparse

_QUERY_KEY = re.compile(r"(?i)([?&](?:api[_-]?key|api[_-]?token|access[_-]?token|key)=)[^&\s\"']+")
_BEARER = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+")
_XAI_KEY = re.compile(r"xai-[A-Za-z0-9]{20,}")
_ENV_ASSIGN = re.compile(r"(?i)((?:HELIUS_API_KEY|SOLANA_RPC_URL|RPC_URL|RUGCHECK_API_KEY|INSIDER_API_KEY|XAI_API_KEY|X_BEARER_TOKEN|SOCIAL_WEBHOOK_URL|SOCIAL_WEBHOOK_TOKEN)\s*[=:]\s*)\S+")
_HELIUS_HOST = re.compile(r"(?i)(https?://[^\s\"']*helius[^\s\"']*)")


def _secrets():
    vals = []
    for k in ("HELIUS_API_KEY", "SOLANA_RPC_URL", "RPC_URL", "RUGCHECK_API_KEY", "INSIDER_API_KEY",
              "XAI_API_KEY", "X_BEARER_TOKEN", "SOCIAL_WEBHOOK_URL", "SOCIAL_WEBHOOK_TOKEN"):
        v = os.environ.get(k)
        if v:
            vals.append(v)
            if v.startswith("export "):
                vals.append(v[7:])
    return [v for v in vals if len(v) >= 8]


def _rpc_label(url: str) -> str:
    try:
        p = urlparse(url)
        if p.scheme and p.netloc:
            return f"{p.scheme}://{p.netloc}/<redacted>"
    except Exception:
        pass
    return "<redacted-rpc-url>"


def redact(text):
    if text is None:
        return text
    if not isinstance(text, str):
        text = str(text)
    text = _QUERY_KEY.sub(r"\1REDACTED", text)
    text = _BEARER.sub(r"\1REDACTED", text)
    text = _XAI_KEY.sub("REDACTED", text)
    text = _ENV_ASSIGN.sub(r"\1REDACTED", text)
    for v in _secrets():
        if v in text:
            if v.startswith("http"):
                text = text.replace(v, _rpc_label(v))
            else:
                text = text.replace(v, "REDACTED")
    # catch any remaining helius URL that still has a query string
    def _host_only(m):
        return _rpc_label(m.group(1))
    text = _HELIUS_HOST.sub(_host_only, text)
    return text


def redact_obj(obj):
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(v) for v in obj)
    return obj


class RedactFormatter(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


def _excepthook(typ, val, tb):
    sys.stderr.write(redact("".join(traceback.format_exception(typ, val, tb))))
    if not sys.stderr.encoding:
        pass


def install():
    sys.excepthook = _excepthook
    if hasattr(sys, "__stderr__"):
        pass
