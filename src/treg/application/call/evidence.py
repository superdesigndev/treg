"""Redaction and bounded failure evidence for proxied calls."""

from __future__ import annotations

import base64
import json
import logging
import re
import zlib
from types import SimpleNamespace
from urllib.parse import quote, quote_plus, unquote

from ... import oauth_providers
from ...infra import credential_cipher
from ...config import get_settings
from ...infra.upstream import injectors
from ...models import Secret, Tool


# Sized to hold a real provider error whole — a typical 400 body is 80-300 characters and a verbose
# JSON one about 800 — while still capping a ~14KB CDN error page and a caller stuck in a retry loop.
_ERROR_RESPONSE_MAX = 2000
_ERROR_REQUEST_MAX = 1000
# Unmetered calls keep streaming unless the caller explicitly declared a small body. Starlette's
# request cache then lets relay replay those exact bytes without a second read from the socket.
_ERROR_CALLER_BODY_MAX = 64 * 1024
# Sliced off the FRONT before any decode, so an 8MB single-line HTML error page never gets decoded or
# regex-scanned on the request path. Every limit above is characters; this one is bytes.
_ERROR_BODY_SLICE = 8192
_ERROR_MASKING_FAILED = "<redacted: could not render credentials for masking>"

# Third-party secret shapes. `_EVIDENCE_SECRET_RE` below covers values that LOOK like a key; these
# two cover the places a value hides by its NAME instead — in a URL or a JSON body — which
# `_CRED_FLAG_EQ_RE` misses because it requires a leading dash (it was written for argv, where
# `--token=x` is the only shape).
_QUERY_CRED_RE = re.compile(
    r"(?i)((?:api[-_]?key|apikey|key|token|secret|password|passwd|pwd|auth|access[-_]?token"
    r"|sig|signature)\"?\s*[=:]\s*\"?)[^&\s\"',}]+")
_URL_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")

# `_ARGV_SECRET_RE`'s catch-all masks ANY 24+ run of [A-Za-z0-9_-], which is right for an argv log and
# wrong here: it deletes every provider correlation identifier - UUIDs, ULIDs, 32-char trace ids,
# request ids - which are exactly what you quote to a provider's support desk. So for evidence we keep
# the TARGETED half (known key prefixes, JWTs) and drop the catch-all. Platform credentials do not
# depend on it - they have exact masking plus the fail-closed backstop below - and a third-party
# secret may occasionally survive here by accepted design.
_EVIDENCE_SECRET_RE = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|glpat|AKIA|ASIA|AIza|xox[baprs])[A-Za-z0-9_\-]{6,}\b"
    # Anchored + possessive for the same reason as the argv rule above, and it matters MORE here:
    # this one runs on a PROVIDER's response body, which is uncontrolled input on the request path.
    r"|\beyJ[A-Za-z0-9_\-]++\.[A-Za-z0-9_.\-]{8,}")

# Response headers worth keeping on a FAILED platform call. An empty-bodied 401 or 429 is otherwise
# undiagnosable, and these say which of "bad credential" / "wrong scheme" / "quota gone" / "retry in
# N" it was. Allowlisted, never the whole bag: `authorization` and `set-cookie` live in there too.
_EVIDENCE_HEADERS = (
    "retry-after", "www-authenticate",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
    "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset",
    "x-request-id", "x-requestid", "request-id", "x-correlation-id", "x-amzn-requestid",
    "cf-ray", "x-trace-id",
)


_SENSITIVE_JSON_SECRET_KEYS = {
    "access_token", "refresh_token", "id_token", "token", "client_secret", "api_key", "secret",
    "password", "private_key",
}


def _secret_renderings(tool: Tool, secrets: dict[int, Secret]) -> list[str]:
    """Every spelling of every injected credential for this tool, longest first.

    This is the primary defence and the only deterministic one: platform credentials come from a
    named setting and org credentials from an encrypted Secret, so both can be matched exactly instead
    of guessed at. Providers routinely quote the offending request back inside a 400/401 body — the
    header they received, or the full URL including the query — and a key can survive
    `_EVIDENCE_SECRET_RE` by simply not looking like a known key shape. Exact substring masking is why
    the deterministic layer carries the weight here and the pattern layer is only a net.

    treg injects the value verbatim, but a PROVIDER may hand it back transformed, and a transform it
    can reverse is one we have to anticipate. Four families, all observed shapes rather than guesses:

    * the raw value, and the value after the binding's `format` (`Bearer {secret}`, `Basic {secret}`);
    * percent-encoded — twelve providers authenticate by query param, so the key comes back inside an
      echoed URL. Both cases: `quote()` emits UPPERCASE hex (`%2F`) and plenty of servers echo lower;
    * JSON-escaped, because a body quoting a URL usually writes `\\/` for `/`;
    * **the DECODED halves of a Basic credential.** `config.py` states that dataforseo's platform
      value is already the base64 of `login:password`. A provider that decodes Basic auth and reports
      `{"received_username": …, "received_password": …}` echoes treg's credential in a form where
      neither the base64 blob nor `Basic <blob>` appears. dataforseo is the largest provider by
      spend, so this is the opposite of theoretical.
    """
    out: set[str] = set()

    def add(value: str) -> None:
        """One secret and every spelling of it a provider might echo back."""
        if not value or len(value) < 4:
            return  # too short to mask without redacting half the message
        enc = quote(value, safe="")
        out.update({value, enc, enc.lower(), quote_plus(value), value.replace("/", "\\/"),
                    json.dumps(value, ensure_ascii=False)[1:-1]})

    def add_credential(value: str) -> None:
        add(value)
        for part in _basic_credential_parts(value):  # mask what a provider can DECODE
            add(part)

    for binding in tool.bindings or []:
        fmt = str(binding.get("format") or "{secret}")
        # A constant provider header can share the binding's credential reference so the normal
        # injector owns the whole protocol shape, but it does not inject that credential. Treating
        # its literal format as a secret spelling would mask ordinary dates such as Crustdata's API
        # version from every failure-evidence snippet.
        if "{secret}" not in fmt:
            continue
        setting = binding.get("platform_setting")
        if setting:
            # Every account's value, not only the injected one: a provider that echoes a key it
            # was not sent this time (a cached error page, another account's request) is still
            # echoing treg's credential.
            for value in get_settings().platform_credential_values(setting):
                add_credential(value)
                add(fmt.format(secret=value))
            if team_account := binding.get("team_account"):
                if value := credential_cipher.team_key(str(team_account)):
                    add_credential(value)
                    add(fmt.format(secret=value))
            continue

        sid = binding.get("secret_id")
        if sid is None:
            continue
        plain = credential_cipher.opened(secrets[sid])
        add_credential(plain)
        injector = binding.get("injector", "env")
        if injector not in ("oauth", "secret_file"):
            add(fmt.format(secret=plain.strip()))
            continue

        field = str(binding.get("secret_field") or "access_token")
        token = injectors._token_from_json(plain, field)
        add_credential(token)
        add(f"Bearer {token}")
        add(fmt.format(secret=token.strip()))
        data = json.loads(plain)
        if not isinstance(data, dict):
            raise ValueError("JSON credential is not an object")
        sensitive = _SENSITIVE_JSON_SECRET_KEYS | {field.lower()}
        for key, value in data.items():
            if isinstance(key, str) and key.lower() in sensitive and isinstance(value, str):
                add_credential(value)
    # Longest first so `Bearer abc` is masked as a unit before the bare `abc` inside it turns the
    # line into `Bearer ***` — same result here, but the ordering stops a shorter secret that is a
    # substring of a longer one from fragmenting it into an unmatchable remainder.
    return sorted((s for s in out if len(s) >= 4), key=len, reverse=True)


def _safe_secret_renderings(tool: Tool, secrets: dict[int, Secret]) -> list[str] | None:
    """Render credentials for masking, or signal that evidence must be replaced wholesale."""
    try:
        return _secret_renderings(tool, secrets)
    except Exception as exc:  # noqa: BLE001 — malformed/encrypted credentials must fail closed
        logging.getLogger("treg").warning("could not render credentials for masking: %s", exc)
        return None


def _basic_credential_parts(value: str) -> list[str]:
    """`login:password` and its two halves, when `value` is the base64 of a Basic credential.

    Returns [] for anything that is not — an ordinary API key rarely base64-decodes to printable text
    containing a colon, and a false positive here only costs an extra (harmless) mask.
    """
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except Exception:  # noqa: BLE001 — not base64, or not text: simply not a Basic credential
        return []
    if ":" not in decoded or not decoded.isprintable():
        return []
    login, _, password = decoded.partition(":")
    return [p for p in (decoded, login, password) if p]


def _decode_error_body(raw: bytes, content_encoding: str = "", content_type: str = "") -> str:
    """Bytes off the wire → something a human can read, or an honest marker saying why not.

    `force_identity` asks the provider not to compress a metered response, but a CDN or WAF error page
    is generated at the edge and answers however it likes — and those 403s are exactly the responses
    this feature exists to explain. `relay` streams `aiter_raw()`, so nothing has decoded them.
    """
    if not raw:
        return ""
    enc = (content_encoding or "").strip().lower()
    if enc and enc != "identity":
        if enc not in ("gzip", "deflate"):  # br, zstd — no stdlib decoder we can rely on
            return f"<{enc}-encoded, {len(raw)} bytes, not decoded>"
        try:
            # INCREMENTAL and capped just past the evidence limit. `gzip.decompress` is unbounded, so
            # slicing the INPUT to 8KiB does not bound the OUTPUT: 20MB of one repeated byte
            # compresses to under 20KB, and a bomb would expand to megabytes that four regexes then
            # walk synchronously on the request path.
            d = zlib.decompressobj(16 + zlib.MAX_WBITS if enc == "gzip" else -zlib.MAX_WBITS)
            raw = d.decompress(raw, _ERROR_RESPONSE_MAX * 4)
        except Exception:  # noqa: BLE001 — a truncated slice of a gzip stream is expected to fail
            return f"<{enc}-encoded, {len(raw)} bytes, undecodable>"
    text = raw.decode("utf-8", "replace")
    # A binary payload decoded with errors="replace" is a wall of U+FFFD that says nothing. Report the
    # shape instead, keeping a short hex head so the content type is still identifiable.
    if text.count("�") > len(text) // 5 or ("\x00" in text[:512]):
        return f"<binary {content_type or 'response'}, {len(raw)} bytes, head={raw[:32].hex()}>"
    return text


def _caller_request_snippet(
    query_items: tuple[tuple[str, str], ...], content_type: str, tool: Tool,
    caller_body: bytes, secrets: list[str],
) -> str:
    """What the CALLER actually sent, redacted — the half of a failure treg otherwise forgets.

    `CallRecord.path` stores the catalog's upstream URL with only `{placeholder}` path params filled,
    so the caller's real query and body survive nowhere else (`params_hash` is one-way). Without this
    a 400 cannot be explained even when the provider says exactly what was wrong with it.

    Query params are read from the INBOUND request, which never carries an injected credential:
    injection builds a separate outbound list (see proxy.relay). The binding's own query names are
    dropped anyway, for the caller who passed a value into the slot the injector overwrites.
    """
    drop = {b.get("name", "Authorization") for b in (tool.bindings or [])
            if b.get("location", "header") == "query"}
    parts = []
    pairs = [f"{k}={v}" for k, v in query_items if k not in drop]
    if pairs:
        parts.append("?" + "&".join(pairs))
    if caller_body:
        parts.append(_decode_error_body(caller_body[:_ERROR_BODY_SLICE], "",
                                        content_type))
    return _redact_snippet(" ".join(parts), secrets, _ERROR_REQUEST_MAX)


def _redact_snippet(text: str, secrets: list[str], limit: int) -> str:
    """Mask, THEN truncate — never the other way round.

    Truncating first can cut a 40-character token down to a 12-character survivor that no longer
    matches the 24+ rule, which is how a "redacted" field ends up holding half a key. `_redact_argv`
    already gets this order right; this follows it.
    """
    if not text:
        return ""
    for secret in secrets:  # exact and deterministic, before any pattern guessing
        text = text.replace(secret, "***")
    text = _URL_USERINFO_RE.sub("://***:***@", text)
    text = _QUERY_CRED_RE.sub(r"\1***", text)
    text = _EVIDENCE_SECRET_RE.sub("***", text)
    text = " ".join(text.split())  # collapse newlines/indentation; these are read in a table
    # Fail closed. Everything above is a list of transforms we thought of; this asks whether a secret
    # survived one we did not, by re-checking a NORMALISED copy (percent-decoded, JSON-unescaped,
    # lowercased). If one is still there, drop the whole snippet: losing a debugging message is a bad
    # day, leaking the credential every tenant shares is a much worse one.
    if secrets:
        probe = unquote(text.replace("\\/", "/")).lower()
        if any(s.lower() in probe for s in secrets):
            return "<redacted: a credential survived masking>"
    if len(text) <= limit:
        return text
    # Truncation can expose a partial token at the seam that was safe only while whole.
    return re.sub(r"[A-Za-z0-9_\-+/=.]{8,}$", "***", text[:limit]) + "…"

def _error_response_evidence(
    raw_headers: tuple[tuple[bytes, bytes], ...], body: bytes, secrets: list[str],
) -> str:
    """Build the redacted provider half of a failed-call evidence row."""
    # Headers first: a 401 or 429 often has an empty or generic body, and `Retry-After` /
    # `WWW-Authenticate` / the rate-limit trio are then the entire diagnosis.
    headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in raw_headers
    }
    hdrs = " ".join(f"{h}={headers[h]}" for h in _EVIDENCE_HEADERS if headers.get(h))
    evidence = _redact_snippet(
        (f"[{hdrs}] " if hdrs else "") +
        _decode_error_body(body[:_ERROR_BODY_SLICE],
                           headers.get("content-encoding", ""),
                           headers.get("content-type", "")),
        secrets, _ERROR_RESPONSE_MAX)
    return evidence or "<no response body or headers>"


# Masks injected credentials out of an error body BEFORE it reaches the caller. The admin evidence
# redaction above reads an 8 KiB slice; this reads every byte the caller is about to receive.
#
# Exact masking only. The pattern nets above (`_QUERY_CRED_RE`, `_EVIDENCE_SECRET_RE`) are right for an
# admin log and wrong here: they rewrite ordinary fields (`"key": "uniqueId"`, `"monkey": …`) in an
# answer that is otherwise relayed faithfully. treg protects what it injected, and that it knows
# exactly; the case-insensitive, decoded re-check below is the backstop for a transform we missed.

# Largest (decompressed) error body this scans. A bigger one, or one in an encoding the stdlib cannot
# decode (br, zstd), cannot be proven clean, so on a credentialed call it is replaced, not relayed.
_ERROR_SCAN_MAX = 8 * 1024 * 1024
_REDACTED_BODY = (b'{"error":"response_redacted",'
                  b'"message":"upstream response may have contained credentials and was redacted"}')
UNSCANNABLE_ERROR_BODY = (b'{"error":"response_redacted",'
                          b'"message":"upstream error response could not be scanned for credentials"}')


# The content codings `_decompress_for_scan` reads, so the only ones a body to be searched may use.
READABLE_ENCODINGS = frozenset({"gzip", "x-gzip", "deflate"})


def _decompress_for_scan(raw: bytes, content_encoding: str) -> bytes | None:
    """The identity bytes of `raw`, or None when they cannot be had whole within `_ERROR_SCAN_MAX`.

    An own-key call can carry the caller's `Accept-Encoding` (proxy-model relay rule 3), so a
    caller asking for gzip gets the provider's error gzipped, and a credential inside it is
    invisible until decoded.
    """
    enc = content_encoding.strip().lower()
    if enc in ("", "identity"):
        return raw
    if enc not in READABLE_ENCODINGS:
        return None
    # 32+MAX_WBITS auto-detects a gzip or zlib header; raw deflate is the other "deflate" in the wild.
    for wbits in (32 + zlib.MAX_WBITS, -zlib.MAX_WBITS):
        d = zlib.decompressobj(wbits)
        try:
            out = d.decompress(raw, _ERROR_SCAN_MAX + 1)
        except zlib.error:
            continue
        # Bounded output (a bomb stops here), and the WHOLE input: a second gzip member is unscanned.
        if len(out) > _ERROR_SCAN_MAX or d.unconsumed_tail or d.unused_data or not d.eof:
            return None
        return out
    return None


def _redact_caller_response(body: bytes, secrets: list[str]) -> tuple[bytes, bool]:
    """Mask every spelling of an injected credential in `body`. Returns (body, was_redacted).

    `surrogateescape` round-trips any byte that is not UTF-8, so masking never rewrites the bytes
    around a credential. If a credential still survives in a normalised (percent-decoded,
    JSON-unescaped, lowercased) copy, the whole body is replaced: fail closed rather than leak.
    """
    if not body or not secrets:
        return body, False
    text = body.decode("utf-8", "surrogateescape")
    masked = text
    for secret in secrets:  # longest first (see `_secret_renderings`)
        masked = masked.replace(secret, "***")
    probe = unquote(masked.replace("\\/", "/")).lower()
    if any(s.lower() in probe for s in secrets):
        return _REDACTED_BODY, True
    if masked == text:
        return body, False
    return masked.encode("utf-8", "surrogateescape"), True


# An answer is data the caller asked for, so a spelling shorter than this (the decoded half of a
# Basic credential, a numeric login), or one made of digits only (an id inside a JSON number), is
# too likely to be an ordinary value to rewrite in one.
_ANSWER_SPELLING_MIN = 8
# What splits a spelling into the runs that percent-encoding, JSON escaping and `\/` never change.
_SPELLING_BREAKS = re.compile(rb"%[0-9A-Fa-f]{2}|[^A-Za-z0-9._~-]")


def _first_spellings(needles: list[bytes]) -> list[bytes]:
    """The spellings no shorter one is part of. When none of these occurs, no spelling does."""
    first: list[bytes] = []
    for needle in sorted(needles, key=len):
        if not any(part in needle for part in first):
            first.append(needle)
    return first


def _probe(needle: bytes) -> bytes:
    """What `needle` is searched by: its longest run that quoting and escaping leave alone (the
    last of equal ones, the password of `login:password`), which every spelling of the same value
    shares; the needle itself when no run is that long."""
    runs = [run for run in _SPELLING_BREAKS.split(needle) if run]
    run = max(reversed(runs), key=len, default=b"")
    return run if len(run) >= _ANSWER_SPELLING_MIN else needle


class AnswerMask:
    """Masks the spellings of a call's injected credentials in an answer that is not an error.

    Meta's Graph API, for one, writes the request's `access_token` into the `paging.next` and
    `paging.previous` links of a successful page. A bytes search with no decode of the body, no
    regex over it and never a whole-body replacement. Each spelling is found through its probe
    (`_probe`); when no probe occurs no spelling does, which is the path almost every answer takes,
    and an answer quoting one is rewritten with only the spellings that can occur in it. Built once
    per call; the last answer is remembered, so the archive's copy and the caller's are searched
    once. A credential that cannot be rendered gives an empty mask: the relay could inject it, so
    the warning names a binding `_secret_renderings` has not learnt to spell.
    """

    def __init__(self, spellings) -> None:
        needles = {s.encode("utf-8", "replace") for s in spellings or ()
                   if len(s) >= _ANSWER_SPELLING_MIN and not s.isdigit()}
        self._needles = sorted(needles, key=len, reverse=True)  # longest first (`_secret_renderings`)
        self._probe = {needle: _probe(needle) for needle in self._needles}
        self._probes = _first_spellings(list(set(self._probe.values())))
        self._last: tuple[bytes, bytes] | None = None

    def __bool__(self) -> bool:
        return bool(self._needles)

    @property
    def max_needle_bytes(self) -> int:
        return len(self._needles[0]) if self._needles else 0

    def has_probe(self, body: bytes) -> bool:
        return any(probe in body for probe in self._probes)

    def mask(self, body: bytes) -> bytes:
        """Identity bytes with every spelling replaced by `***`; `body` itself when none occurs."""
        found = [probe for probe in self._probes if probe in body]
        if not found:
            return body
        for needle in self._needles:
            if any(probe in self._probe[needle] for probe in found):
                body = body.replace(needle, b"***")
        return body

    def answer(self, body: bytes, content_encoding: str = "") -> bytes:
        """`body` masked. Returns `body` itself when nothing was masked, still in its original
        encoding; a masked answer is identity-encoded, so the caller must drop `Content-Encoding`
        and recompute `Content-Length`. A gzip/deflate answer is decoded (bounded) only to be
        searched; one that cannot be decoded is returned as it came."""
        last = self._last
        if last is not None and (last[0] is body or last[1] is body):
            return last[1]
        out = body
        if body and self._needles:
            plain = _decompress_for_scan(body, content_encoding)
            if plain is not None and (masked := self.mask(plain)) is not plain:
                out = masked
        self._last = (body, out)
        return out


def answer_mask(tool: Tool, secrets: dict[int, Secret], *, provider: str | None = None) -> AnswerMask:
    """The mask for what `tool` injects; with `provider`, treg's own credentials for it too."""
    spellings = list(_safe_secret_renderings(tool, secrets) or ())
    return AnswerMask(spellings + (_platform_spellings(provider) if provider else []))


def platform_answer_mask(provider: str | None) -> AnswerMask:
    """treg's own credentials for `provider`, every account's: for an answer kept or read outside
    the call that fetched it (terminal task evidence, `GET /calls/{id}/result`)."""
    return AnswerMask(_platform_spellings(provider) if provider else ())


def _platform_spellings(provider: str) -> list[str]:
    entry = oauth_providers.get(provider)
    if entry is None:
        return []
    tool = SimpleNamespace(bindings=oauth_providers.platform_bindings(entry))
    return list(_safe_secret_renderings(tool, {}) or ())


_TOKEN_FIELD = re.compile(rb'(\\*"access_token\\*"\s*:\s*\\*")[^"\\]+')


def hide_issued_tokens(body: bytes, shape: str, *, content_encoding: str = "") -> bytes | None:
    """`body` without the access tokens the platform wrote into it; None when it cannot be read."""
    plain = _decompress_for_scan(body, content_encoding)
    if plain is None:
        return None
    # A token may follow `=` written as `%3D` or `\\u003d`, whose last character is a letter.
    start = rb"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{2})|(?<=\\u[0-9A-Fa-f]{4}))"
    hidden = re.sub(start + shape.encode(), b"***", _TOKEN_FIELD.sub(rb"\1***", plain))
    return body if hidden == plain else hidden


def redact_answer(
    body: bytes, tool: Tool, secrets: dict[int, Secret], *, content_encoding: str = "",
) -> bytes:
    """`body` masked with what `tool` injects (`AnswerMask.answer`), for a single answer."""
    return answer_mask(tool, secrets).answer(body, content_encoding)


def redact_error_response(
    body: bytes, tool: Tool, secrets: dict[int, Secret], *, content_encoding: str = "",
) -> tuple[bytes, bool]:
    """Redact injected credentials from a whole error body before it reaches the caller.

    Returns (body, was_redacted). An unchanged body comes back as the original bytes, still in
    its original encoding. A redacted one is always identity-encoded: the caller must drop
    `Content-Encoding` and recompute `Content-Length`.
    """
    if not body:
        return body, False
    renderings = _safe_secret_renderings(tool, secrets)
    if renderings is None:
        return UNSCANNABLE_ERROR_BODY, True
    plain = _decompress_for_scan(body, content_encoding)
    if plain is None:
        return (UNSCANNABLE_ERROR_BODY, True) if renderings else (body, False)
    redacted, masked = _redact_caller_response(plain, renderings)
    return (redacted, True) if masked else (body, False)
