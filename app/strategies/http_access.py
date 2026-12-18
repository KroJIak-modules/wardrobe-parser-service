from __future__ import annotations


_CAPTCHA_MARKERS = (
    "just a moment",
    "cf-challenge",
    "challenge-platform",
    "cf-mitigated",
    "attention required! | cloudflare",
    "verify you are human",
    "captcha",
    "капча",
    "проверка безопасности",
)
_IP_BLOCK_MARKERS = (
    "error code: 1009",
    "error code: 1015",
    "error code: 1020",
    "you have been blocked",
    "sorry, you have been blocked",
    "blocked by cloudflare",
    "ip blocked",
    "access denied",
)
_LOGIN_MARKERS = (
    "sign in to continue",
    "log in to continue",
    "please sign in",
    "please log in",
    "login required",
    "authentication required",
    "войдите в аккаунт",
    "требуется вход",
    "требуется авторизация",
)
_RATE_LIMIT_MARKERS = (
    "too many requests",
    "rate limit",
    "rate limited",
)


def _response_text(response: object) -> str:
    try:
        return str(getattr(response, "text", "") or "")[:50000]
    except Exception:
        return ""


def classify_response_failure(response: object) -> str | None:
    status = int(getattr(response, "status_code", 0) or 0)
    headers = getattr(response, "headers", None) or {}
    try:
        cf_mitigated = str(headers.get("cf-mitigated") or headers.get("CF-Mitigated") or "").strip().lower()
    except Exception:
        cf_mitigated = ""
    text = _response_text(response).lower()

    if status < 400:
        if cf_mitigated == "challenge" or any(marker in text for marker in _CAPTCHA_MARKERS):
            return "source_captcha"
        if any(marker in text for marker in _LOGIN_MARKERS):
            return "source_login_required"
        return None

    if cf_mitigated == "challenge" or any(marker in text for marker in _CAPTCHA_MARKERS):
        return "source_captcha"
    if any(marker in text for marker in _IP_BLOCK_MARKERS):
        return "source_ip_blocked"
    if status == 401 or any(marker in text for marker in _LOGIN_MARKERS):
        return "source_login_required"
    if status in {404, 410}:
        return "product_not_found"
    if status == 429 or any(marker in text for marker in _RATE_LIMIT_MARKERS):
        return "source_rate_limited"
    if status in {403, 451}:
        return "source_blocked"
    if status >= 500:
        return "source_unavailable"
    if 400 <= status < 500:
        return "source_blocked"
    return None


def raise_for_access_failure(response: object) -> None:
    code = classify_response_failure(response)
    if code:
        raise RuntimeError(code)


def raise_if_html_access_blocked(html: str) -> None:
    text = str(html or "").lower()
    if any(marker in text for marker in _CAPTCHA_MARKERS):
        raise RuntimeError("source_captcha")
    if any(marker in text for marker in _IP_BLOCK_MARKERS):
        raise RuntimeError("source_ip_blocked")
    if any(marker in text for marker in _LOGIN_MARKERS):
        raise RuntimeError("source_login_required")
