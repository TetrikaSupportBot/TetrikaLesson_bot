from __future__ import annotations

import base64
import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


class TetrikaError(RuntimeError):
    pass


DEFAULT_ORIGIN = "https://tetrika-school.ru"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
TOKENS_KIND = "tetrika_tokens_v1"

# Ошибки API авторизации Тетрики -> понятные пояснения.
SMS_ERROR_TEXTS: dict[str, str] = {
    "code_error": "Неверный код. Проверь последние цифры из SMS и пришли код ещё раз.",
    "limit_error": "Слишком много попыток. Подожди немного и попробуй снова или войди по cookie.",
    "code_already_send": "Код уже отправлен. Подожди около минуты и запроси новый.",
    "too_many_attempts": "Слишком много попыток. Попробуй позже или войди по cookie из браузера.",
    "captcha_error": "Тетрика попросила подтвердить, что ты не робот (капча), и не приняла вход без неё. Попробуй позже или войди по cookie из браузера.",
    "captcha_limit": "Тетрика временно ограничила вход из-за капчи. Попробуй позже или войди по cookie из браузера.",
    "captcha_token_expired": "Проверка капчи устарела. Попробуй ещё раз или войди по cookie из браузера.",
    "invalid_phone": "Тетрика считает номер неверным. Проверь номер и пришли ещё раз.",
    "weak_password": "Тетрика не приняла данные входа. Попробуй ещё раз или войди по cookie.",
    "network_error": "Ошибка связи с Тетрикой. Попробуй ещё раз чуть позже.",
    "bad_response": "Тетрика вернула неожиданный ответ. Попробуй ещё раз или войди по cookie из браузера.",
    "redirect": "Тетрика не нашла аккаунт с этим номером и предлагает регистрацию. Проверь номер или войди по cookie из браузера.",
}


def _origin(url: str) -> str:
    parts = urllib.parse.urlsplit(url or "")
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return DEFAULT_ORIGIN


def _base_headers(origin: str, *, referer_path: str = "/") -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Origin": origin,
        "Referer": origin + referer_path,
        "User-Agent": USER_AGENT,
    }


def _parse_json(raw: bytes) -> Optional[dict[str, Any]]:
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _error_key(payload: Optional[dict[str, Any]], status: int) -> str:
    if payload:
        err = payload.get("error")
        if isinstance(err, str) and err.strip():
            return err.strip()
    return f"http_{status}"


def sms_error_text(error: str, fallback: str = "") -> str:
    if error in SMS_ERROR_TEXTS:
        return SMS_ERROR_TEXTS[error]
    if fallback:
        return fallback
    return f"Тетрика вернула ошибку входа ({error}). Попробуй ещё раз или войди по cookie из браузера."


def normalize_tetrika_phone(raw: str) -> str:
    """Нормализует российский номер к виду +7XXXXXXXXXX. Пустая строка — номер неверный."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits[0] in ("7", "8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    else:
        return ""
    if len(digits) != 11 or not digits.startswith("7"):
        return ""
    return "+" + digits


def normalize_cookie(raw: str) -> str:
    """Приводит cookie из DevTools / cookie.txt / строки Cookie к виду name=value; ..."""
    raw = (raw or "").strip()
    if not raw:
        return ""

    pairs: list[str] = []
    for original in raw.replace("\r", "").split("\n"):
        line = original.strip()
        if not line:
            continue
        # Netscape cookie.txt: domain, flag, path, secure, expiry, name, value
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        if "\t" in line:
            cols = line.split("\t")
            if len(cols) >= 7:
                pairs.append(f"{cols[5].strip()}={cols[6].strip()}")
            continue
        if line.lower().startswith("cookie:"):
            line = line.split(":", 1)[1].strip()
        for item in line.split(";"):
            item = item.strip()
            if item and "=" in item:
                pairs.append(item)

    seen: dict[str, str] = {}
    order: list[str] = []
    for pair in pairs:
        name = pair.split("=", 1)[0].strip()
        if not name:
            continue
        if name not in seen:
            order.append(name)
        seen[name] = pair
    return "; ".join(seen[name] for name in order)


def _calendar_url(url: str) -> str:
    now = int(time.time())
    query = urllib.parse.urlencode(
        {"start_time": now - 86400, "end_time": now + 60 * 86400}
    )
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{query}"


def _calendar_get(headers: dict[str, str], url: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(_calendar_url(url), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


def _calendar_check(
    status: int, body: bytes
) -> tuple[bool, str, bool, Optional[dict[str, Any]]]:
    """Возвращает (успех, текст статуса, похоже_ли_на_протухшую_авторизацию, payload)."""
    if status in (401, 403):
        return False, f"доступ не принят: Тетрика ответила HTTP {status}", True, None
    if status != 200:
        return False, f"Тетрика ответила HTTP {status}", False, None

    payload = _parse_json(body)
    if payload is None:
        return False, "Тетрика вернула не JSON (возможно, страницу входа)", False, None

    status_code = payload.get("statusCode")
    if status_code is not None and str(status_code) != "200":
        return False, f"Тетрика вернула statusCode={status_code}", False, None

    data = payload.get("payload", payload)
    if not isinstance(data, dict):
        return False, "неожиданный формат ответа Тетрики", False, None

    opens = len(data.get("free_slot_occurrences") or [])
    lessons = len(data.get("lesson_occurrences") or [])
    minigroups = len(data.get("minigroup_occurrences") or [])
    overbookings = len(data.get("overbooking_occurrences") or [])
    if opens == 0 and lessons == 0 and minigroups == 0 and overbookings == 0:
        return (
            False,
            "доступ принят, но в календаре нет данных — проверь, что это аккаунт преподавателя",
            False,
            data,
        )

    return True, (
        f"доступ рабочий: свободных окон {opens}, уроков {lessons}, "
        f"минигрупп {minigroups}, переброней {overbookings}"
    ), False, data


def _calendar_summary(status: int, body: bytes) -> tuple[bool, str, bool]:
    """Возвращает (успех, текст статуса, похоже_ли_на_протухшую_авторизацию)."""
    ok, message, unauthorized, _data = _calendar_check(status, body)
    return ok, message, unauthorized


def validate_cookie(cookie: str, *, url: str, timeout: float = 20.0) -> tuple[bool, str]:
    """Проверяет cookie запросом к календарю Тетрики. Ничего не сохраняет."""
    cookie = normalize_cookie(cookie)
    if not cookie or "=" not in cookie:
        return False, "cookie пустой или неверного формата"

    try:
        status, body = _calendar_get({"Cookie": cookie}, url, timeout)
    except urllib.error.URLError as exc:
        return False, f"нет связи с Тетрикой: {exc.reason}"
    except Exception as exc:  # noqa: BLE001
        return False, f"ошибка запроса к Тетрике: {type(exc).__name__}: {exc}"

    ok, message, _ = _calendar_summary(status, body)
    return ok, message


# ---------------------------------------------------------------------------
# Вход по номеру телефона и SMS-коду
# ---------------------------------------------------------------------------


def tokens_to_storage(payload: dict[str, Any], phone: str = "") -> str:
    data = {
        "kind": TOKENS_KIND,
        "accessToken": payload.get("accessToken") or "",
        "refreshToken": payload.get("refreshToken") or "",
        "state": payload.get("state") or "",
        "phone": phone,
    }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def parse_tokens(raw: str) -> Optional[dict[str, Any]]:
    text = (raw or "").strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("kind") != TOKENS_KIND
        or not isinstance(data.get("accessToken"), str)
        or not data["accessToken"]
    ):
        return None
    return data


def _jwt_expired(token: str) -> bool:
    parts = (token or "").split(".")
    if len(parts) < 2:
        return False
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        exp = payload.get("exp")
        return isinstance(exp, (int, float)) and exp <= time.time() + 15
    except Exception:  # noqa: BLE001
        return False


def request_sms(
    phone: str, *, url: str, timeout: float = 20.0, origin: str | None = None
) -> dict[str, Any]:
    """Просит Тетрику отправить SMS-код на номер. Возвращает cookie сессии (spid)."""
    base = origin or _origin(url)
    endpoint = (
        f"{base}/api/v1/auth/sms_confirmation/"
        f"{urllib.parse.quote(phone, safe='+')}"
    )
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    request = urllib.request.Request(
        endpoint,
        method="GET",
        headers=_base_headers(base, referer_path="/auth/confirm-phone"),
    )
    status = 0
    body = b""
    try:
        with opener.open(request, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read() or b""
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": "network_error",
            "error_text": f"Нет связи с Тетрикой: {exc.reason}",
            "cookie": "",
            "redirect_url": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": "network_error",
            "error_text": f"Ошибка запроса к Тетрике: {type(exc).__name__}: {exc}",
            "cookie": "",
            "redirect_url": None,
        }

    cookie = "; ".join(f"{c.name}={c.value}" for c in jar)
    payload = _parse_json(body)
    status_code = payload.get("statusCode") if payload else None
    if status == 200 and payload is not None and (status_code is None or str(status_code) == "200"):
        data = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        redirect_url = data.get("redirectUrl")
        if redirect_url:
            return {
                "ok": False,
                "error": "redirect",
                "error_text": SMS_ERROR_TEXTS["redirect"],
                "cookie": cookie,
                "redirect_url": str(redirect_url),
            }
        return {
            "ok": True,
            "error": "",
            "error_text": "",
            "message": str(data.get("message") or "code_send"),
            "cookie": cookie,
            "redirect_url": None,
        }

    error = _error_key(payload, status)
    return {
        "ok": False,
        "error": error,
        "error_text": sms_error_text(error),
        "cookie": cookie,
        "redirect_url": None,
    }


def confirm_sms(
    phone: str,
    code: str,
    *,
    cookie: str = "",
    url: str,
    timeout: float = 20.0,
    origin: str | None = None,
) -> dict[str, Any]:
    """Подтверждает SMS-код. При успехе возвращает зашифрованно-готовое хранилище токенов."""
    base = origin or _origin(url)
    endpoint = (
        f"{base}/api/v1/auth/sms_confirmation/"
        f"{urllib.parse.quote(phone, safe='+')}"
    )
    headers = _base_headers(base, referer_path="/auth/confirm-phone")
    headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    request = urllib.request.Request(
        endpoint,
        data=json.dumps({"code": code}).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    status = 0
    body = b""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read() or b""
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "error": "network_error",
            "error_text": f"Нет связи с Тетрикой: {exc.reason}",
            "storage": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": "network_error",
            "error_text": f"Ошибка запроса к Тетрике: {type(exc).__name__}: {exc}",
            "storage": None,
        }

    payload = _parse_json(body)
    status_code = payload.get("statusCode") if payload else None
    if status == 200 and payload is not None and (status_code is None or str(status_code) == "200"):
        data = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        access = data.get("accessToken")
        refresh = data.get("refreshToken")
        if isinstance(access, str) and access and isinstance(refresh, str) and refresh:
            storage = tokens_to_storage(
                {
                    "accessToken": access,
                    "refreshToken": refresh,
                    "state": data.get("state") or "",
                },
                phone,
            )
            return {"ok": True, "error": "", "error_text": "", "storage": storage}
        return {
            "ok": False,
            "error": "bad_response",
            "error_text": SMS_ERROR_TEXTS["bad_response"],
            "storage": None,
        }

    error = _error_key(payload, status)
    return {
        "ok": False,
        "error": error,
        "error_text": sms_error_text(error),
        "storage": None,
    }


def refresh_tokens(
    refresh_token: str,
    *,
    origin: str = DEFAULT_ORIGIN,
    timeout: float = 20.0,
) -> tuple[Optional[dict[str, Any]], str]:
    """Обновляет access/refresh токены. Возвращает (payload, текст ошибки)."""
    if not refresh_token:
        return None, "нет refresh-токена"
    endpoint = f"{origin}/api/v1/auth/refresh"
    headers = _base_headers(origin)
    headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        endpoint,
        data=json.dumps({"refresh_token": refresh_token}).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read() or b""
    except Exception as exc:  # noqa: BLE001
        return None, f"ошибка обновления сессии: {type(exc).__name__}: {exc}"

    payload = _parse_json(body)
    if status == 200 and payload is not None:
        data = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
        access = data.get("accessToken")
        refresh = data.get("refreshToken")
        if isinstance(access, str) and access:
            return {
                "accessToken": access,
                "refreshToken": refresh if isinstance(refresh, str) and refresh else refresh_token,
                "state": data.get("state") or "",
            }, ""
    error = _error_key(payload, status)
    if error == "invalid_refresh_token":
        return None, "сессия истекла (refresh-токен недействителен)"
    return None, sms_error_text(error)


def _merge_tokens(data: dict[str, Any], fresh: dict[str, Any]) -> dict[str, Any]:
    merged = dict(data)
    merged["accessToken"] = fresh["accessToken"]
    merged["refreshToken"] = fresh.get("refreshToken") or data.get("refreshToken") or ""
    if fresh.get("state"):
        merged["state"] = fresh["state"]
    return merged


def _tokens_calendar(
    data: dict[str, Any], *, url: str, timeout: float
) -> tuple[bool, str, Optional[str], Optional[dict[str, Any]]]:
    """Запрос календаря по токенам с автообновлением.

    Возвращает (успех, статус, обновлённое_хранилище_или_None, payload_календаря).
    """
    origin = _origin(url)
    phone = str(data.get("phone") or "")
    access = str(data.get("accessToken") or "")
    refresh = str(data.get("refreshToken") or "")
    updated: Optional[str] = None

    if (not access or _jwt_expired(access)) and refresh:
        fresh, error = refresh_tokens(refresh, origin=origin, timeout=timeout)
        if not fresh:
            return False, f"сессия Тетрики истекла, обновить не удалось: {error}", None, None
        data = _merge_tokens(data, fresh)
        access = str(data.get("accessToken") or "")
        updated = tokens_to_storage(data, phone)

    if not access:
        return False, "нет access-токена — войди в Тетрику заново", None, None

    try:
        status, body = _calendar_get(
            {"Authorization": f"Bearer {access}"}, url, timeout
        )
    except urllib.error.URLError as exc:
        return False, f"нет связи с Тетрикой: {exc.reason}", updated, None
    except Exception as exc:  # noqa: BLE001
        return False, f"ошибка запроса к Тетрике: {type(exc).__name__}: {exc}", updated, None

    ok, message, unauthorized, payload = _calendar_check(status, body)
    if ok:
        return True, message, updated, payload

    if unauthorized and refresh:
        fresh, error = refresh_tokens(refresh, origin=origin, timeout=timeout)
        if not fresh:
            return False, f"сессия Тетрики истекла — войди заново: {error}", None, None
        data = _merge_tokens(data, fresh)
        updated = tokens_to_storage(data, phone)
        access = str(data.get("accessToken") or "")
        try:
            status, body = _calendar_get(
                {"Authorization": f"Bearer {access}"}, url, timeout
            )
        except urllib.error.URLError as exc:
            return False, f"нет связи с Тетрикой: {exc.reason}", updated, None
        except Exception as exc:  # noqa: BLE001
            return False, f"ошибка запроса к Тетрике: {type(exc).__name__}: {exc}", updated, None
        ok, message, _unauth, payload = _calendar_check(status, body)
        return ok, message, updated, (payload if ok else None)

    return False, message, updated, None


def _validate_tokens(
    data: dict[str, Any], *, url: str, timeout: float
) -> tuple[bool, str, Optional[str]]:
    ok, message, updated, _payload = _tokens_calendar(data, url=url, timeout=timeout)
    return ok, message, updated


def fetch_calendar_payload(
    raw: str, *, url: str, timeout: float = 20.0
) -> tuple[bool, str, Optional[dict[str, Any]], Optional[str]]:
    """Забирает payload календаря Тетрики (для свободных окон пользователя).

    Возвращает (успех, текст статуса, payload_или_None, обновлённое_хранилище_или_None).
    Секреты не логируются.
    """
    text = (raw or "").strip()
    if not text:
        return False, "доступ к Тетрике пустой", None, None
    if text.startswith("{"):
        data = parse_tokens(text)
        if data is None:
            return False, "сохранённые данные входа в Тетрику повреждены — войди заново", None, None
        ok, message, updated, payload = _tokens_calendar(data, url=url, timeout=timeout)
        return ok, message, (payload if ok else None), updated

    cookie = normalize_cookie(text)
    if not cookie or "=" not in cookie:
        return False, "cookie пустой или неверного формата", None, None
    try:
        status, body = _calendar_get({"Cookie": cookie}, url, timeout)
    except urllib.error.URLError as exc:
        return False, f"нет связи с Тетрикой: {exc.reason}", None, None
    except Exception as exc:  # noqa: BLE001
        return False, f"ошибка запроса к Тетрике: {type(exc).__name__}: {exc}", None, None
    ok, message, _unauthorized, payload = _calendar_check(status, body)
    return ok, message, (payload if ok else None), None


def validate_tetrika(
    raw: str, *, url: str, timeout: float = 20.0
) -> tuple[bool, str, Optional[str]]:
    """Проверяет сохранённый доступ к Тетрике: cookie или JSON с токенами.

    Возвращает (успех, текст статуса, обновлённое_хранилище_или_None).
    Сырые cookie проверяются без изменений; токены при необходимости обновляются.
    """
    text = (raw or "").strip()
    if not text:
        return False, "доступ к Тетрике пустой", None
    if text.startswith("{"):
        data = parse_tokens(text)
        if data is None:
            return False, "сохранённые данные входа в Тетрику повреждены — войди заново", None
        return _validate_tokens(data, url=url, timeout=timeout)

    ok, message = validate_cookie(text, url=url, timeout=timeout)
    return ok, message, None
