import concurrent.futures
import re
from contextvars import copy_context
from functools import lru_cache

import requests
from bs4 import BeautifulSoup
from pydantic_ai import RunContext

from ocr_platform.observability import timeline, trace_http
from ocr_platform.observability.logging import get_logger

logger = get_logger(__name__)

DDGS_TIMEOUT = 15

_inn_search_cache: dict[str, str] = {}
_name_search_cache: dict[str, str] = {}


def _extract_inn_from_text(text: str) -> str | None:
    """Извлечь ИНН из произвольного текста."""
    # Сначала ищем явно с меткой ИНН
    match = re.search(r"(?:ИНН|инн)[:\s]*(\d{10}|\d{12})\b", text, re.IGNORECASE)
    if match:
        return match.group(1)
    # Потом просто 10- или 12-значное число
    match = re.search(r"\b(\d{10}|\d{12})\b", text)
    if match:
        return match.group(1)
    return None


def _fetch_page_text(url: str, timeout: int = 8) -> str | None:
    """Загрузить страницу и вернуть её plain-text, None при ошибке."""
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        }
        resp = trace_http.lookup(requests.get, url, headers=headers, timeout=timeout, allow_redirects=True)
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            return soup.get_text(" ", strip=True)
    except Exception as exc:  # noqa: BLE001 - Optional page fetch must tolerate third-party parser failures.
        logger.debug("fetch_page_failed", url=url, error=str(exc))
    return None


def dadata_party_suggestions(creditor_name: str, *, by_inn: bool = False) -> list[dict]:
    """Return structured party suggestions so callers can check the legal name."""
    from ocr_platform.config.settings import get_settings

    api_key = get_settings().dadata_api_key
    if not api_key:
        return []
    method = "findById" if by_inn else "suggest"
    response = trace_http.lookup(requests.post,
        f"https://suggestions.dadata.ru/suggestions/api/4_1/rs/{method}/party",
        json={"query": creditor_name},
        headers={"Accept": "application/json", "Authorization": f"Token {api_key}"},
        timeout=5,
    )
    # Only a successful empty search permits a second query by short name.
    if response.status_code != 200:
        raise requests.HTTPError(f"DaData returned HTTP {response.status_code}")
    body = response.json()
    suggestions = body.get("suggestions") if isinstance(body, dict) else None
    if not isinstance(suggestions, list) or not all(isinstance(item, dict) for item in suggestions):
        raise ValueError("Invalid DaData suggestions")
    return suggestions


def search_creditor_inn(ctx: RunContext[str], creditor_name: str) -> str:
    """Search for the INN of a creditor by their name using zachestnyibiznes.ru and DuckDuckGo fallback."""
    cached = _inn_search_cache.get(creditor_name)
    if cached is not None:
        logger.info("web_search_creditor_inn_cache_hit", creditor_name=creditor_name, inn=cached)
        return cached

    logger.info("web_search_creditor_inn", creditor_name=creditor_name)

    # --- Шаг 1: Параллельный поиск через DuckDuckGo, Yahoo и DaData ---
    try:
        from duckduckgo_search import DDGS

        def _do_ddg_search_inn(q: str) -> list:
            with DDGS() as ddg:
                with timeline.stage("directory_search", private={"query": q}):
                    result = list(ddg.text(q, max_results=5, safesearch="off"))
                    timeline.event("directory_results", private={"results": result})
                    return result

        def _do_yahoo_search_inn(q: str) -> str:
            import requests
            from bs4 import BeautifulSoup
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            resp = trace_http.lookup(requests.get, f"https://search.yahoo.com/search?p={q}", headers=headers, timeout=5)
            return BeautifulSoup(resp.text, "html.parser").get_text(separator=" ")

        def _do_dadata_search_inn(q: str) -> str:
            results = dadata_party_suggestions(q)
            if results:
                return results[0].get("data", {}).get("inn") or ""
            return ""

        query = f"{creditor_name} ИНН"
        pool = concurrent.futures.ThreadPoolExecutor()
        try:
            future_ddg = pool.submit(copy_context().run, _do_ddg_search_inn, query)
            future_yahoo = pool.submit(copy_context().run, _do_yahoo_search_inn, query)
            future_dadata = pool.submit(copy_context().run, _do_dadata_search_inn, creditor_name)
            
            # Быстрая проверка DaData (наиболее точный результат)
            try:
                dadata_inn = future_dadata.result(timeout=5)
                if dadata_inn:
                    logger.info("inn_found_via_dadata", inn=dadata_inn)
                    _inn_search_cache[creditor_name] = f"Found INN: {dadata_inn}"
                    return _inn_search_cache[creditor_name]
            except Exception as e:  # noqa: BLE001 - A failed provider future must not prevent other INN lookups.
                logger.warning("dadata_search_failed", error=str(e))

            # Быстрая проверка Yahoo
            try:
                yahoo_text = future_yahoo.result(timeout=5)
                inn = _extract_inn_from_text(yahoo_text)
                if inn:
                    logger.info("inn_found_via_yahoo", inn=inn)
                    _inn_search_cache[creditor_name] = f"Found INN: {inn}"
                    return _inn_search_cache[creditor_name]
            except Exception as e:  # noqa: BLE001 - A failed provider future must not prevent other INN lookups.
                logger.warning("yahoo_search_failed", error=str(e))

            # Проверка DuckDuckGo
            results = future_ddg.result(timeout=DDGS_TIMEOUT)
        except concurrent.futures.TimeoutError:
            logger.warning("search_pool_timed_out", creditor_name=creditor_name)
            results = []
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        logger.info("ddg_search_results", count=len(results), query=query)

        # Ищем ИНН прямо в сниппетах (быстрый путь)
        for r in results:
            snippet = f"{r.get('title', '')} {r.get('body', '')}"
            inn = _extract_inn_from_text(snippet)
            if inn:
                logger.info("inn_found_in_snippet", inn=inn, url=r.get("href"))
                _inn_search_cache[creditor_name] = f"Found INN: {inn}"
                return _inn_search_cache[creditor_name]

        # Заходим на первые 3 страницы и ищем там
        for r in results[:3]:
            page_url = r.get("href", "")
            if not page_url:
                continue
            page_text = _fetch_page_text(page_url)
            if page_text:
                inn = _extract_inn_from_text(page_text)
                if inn:
                    logger.info("inn_found_on_page", inn=inn, url=page_url)
                    _inn_search_cache[creditor_name] = f"Found INN: {inn}"
                    return _inn_search_cache[creditor_name]

    except concurrent.futures.TimeoutError:
        logger.warning("ddg_search_timed_out", creditor_name=creditor_name)
    except ImportError:
        logger.warning("duckduckgo_search_not_installed")
    except Exception as exc:  # noqa: BLE001 - DDGS may raise provider-specific errors before HTML fallback.
        logger.warning("ddg_search_failed", error=str(exc))

    # --- Шаг 2: Фоллбэк на прямой HTML запрос к DuckDuckGo ---
    logger.info("fallback_to_ddg_html_for_inn", creditor_name=creditor_name)
    try:
        query = f"{creditor_name} ИНН"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        resp = trace_http.lookup(requests.post,
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers=headers,
            timeout=10,
        )
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", class_="result__snippet")[:5]:
                snippet = a.text
                inn = _extract_inn_from_text(snippet)
                if inn:
                    logger.info("inn_found_in_html_snippet", inn=inn)
                    _inn_search_cache[creditor_name] = f"Found INN: {inn}"
                    return _inn_search_cache[creditor_name]
    except Exception as exc:  # noqa: BLE001 - The final HTML fallback must tolerate third-party parser errors.
        logger.warning("ddg_html_fallback_failed", error=str(exc))

    _inn_search_cache[creditor_name] = "INN not found. Could not locate the INN for the given creditor name via web search."
    return _inn_search_cache[creditor_name]


# The model can mix a person's name or free text into an address. Accept only
# labelled components, including numbered streets such as "ул. 8 Марта".
_PLACE_NAME = r"[а-яё]{2,64}(?:-[а-яё]{1,64}){0,3}"
_ADDRESS_SEPARATOR = r"(?:,\s*|\s+)"
_POSTAL_LOCATION = re.compile(
    rf"(?:(?:республика\s+(?P<republic>{_PLACE_NAME})|"
    rf"(?P<region>{_PLACE_NAME})\s+(?P<region_type>область|обл|край)\.?){_ADDRESS_SEPARATOR})?"
    rf"(?P<place_type>город|г|село|с|деревня|дер|пос[её]лок|пос|пгт)\.?\s+(?P<place>{_PLACE_NAME}){_ADDRESS_SEPARATOR}"
    r"(?P<street_type>улица|ул|переулок|пер|проспект|просп|пр-кт|шоссе|проезд|площадь|пл|набережная|наб|бульвар)\.?\s+"
    rf"(?P<street>(?:[0-9]{{1,4}}\s+)?{_PLACE_NAME}){_ADDRESS_SEPARATOR}",
    re.IGNORECASE,
)
# A slash, hyphen or single "к." can separate a private unit from the house.
_BUILDING_NUMBER = r"[0-9]{1,5}[а-яёa-z]?"
_BLOCK_LABEL = r"(?:корпус|корп|строение|стр)"
_POSTAL_BUILDING = re.compile(
    rf"(?<!\w)(?:дом|д)\.?\s*№?\s*(?P<house>{_BUILDING_NUMBER})"
    rf"(?:{_ADDRESS_SEPARATOR}(?P<block_type>{_BLOCK_LABEL})\.?\s*№?\s*(?P<block>{_BUILDING_NUMBER}))?",
    re.IGNORECASE,
)
_POSTAL_UNIT = re.compile(
    r"(?:[\s,;]+(?:(?:кв(?:артира)?|ком(?:ната|н)?|пом(?:ещ(?:ение)?)?|оф(?:ис)?)\.?\s*№?\s*)?"
    r"[0-9]{1,5}[а-яё]?)?",
    re.IGNORECASE,
)
_POSTAL_TYPES = (
    ("республика", "респ"), ("область", "обл"), ("край",),
    ("город", "г"), ("село", "с"), ("деревня", "дер", "д"), ("поселок", "пос", "п"),
    ("пгт", "поселок городского типа"), ("улица", "ул"), ("переулок", "пер"),
    ("проспект", "просп", "пр-кт"), ("шоссе", "ш"), ("проезд", "пр-д"),
    ("площадь", "пл"), ("набережная", "наб"), ("бульвар", "б-р"),
    ("дом", "д"), ("корпус", "корп", "к"), ("строение", "стр"),
)


def _postal_text(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def _matches_postal_component(data: dict, key: str, expected: str | None, label: str | None) -> bool:
    """Compare DaData's name and any supplied short and long type labels."""
    actual = data.get(key)
    types = [data[k] for k in (f"{key}_type", f"{key}_type_full") if data.get(k) is not None]
    if expected is None:
        return actual is None and not types
    if not isinstance(actual, str) or _postal_text(actual) != _postal_text(expected):
        return False
    # A building can have both a corpus and a structure with the same number.
    if key == "block" and not types:
        return False
    expected_type = _postal_text(label or "")
    allowed = next((group for group in _POSTAL_TYPES if expected_type in group), ())
    return all(isinstance(t, str) and _postal_text(t).rstrip(".") in allowed for t in types)


def search_postal_index_by_address(ctx: RunContext[str], address: str) -> str:
    """Look up a Russian building's postal index in DaData without sending unit details."""
    from ocr_platform.config.settings import get_settings

    missing = "Postal index not found."
    # Only the building is needed. Never send an unparsed address, even on failure.
    address = " ".join(address.split())
    location = _POSTAL_LOCATION.match(address)
    if not location:
        return missing
    building = _POSTAL_BUILDING.match(address, location.end())
    if not building or not _POSTAL_UNIT.fullmatch(address, building.end()):
        return missing
    query = location.group() + building.group()
    try:
        api_key = get_settings().dadata_api_key
        if not api_key:
            return missing
        response = trace_http.lookup(requests.post,
            "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/address",
            json={"query": query, "count": 2},
            headers={"Accept": "application/json", "Authorization": f"Token {api_key}"},
            timeout=8,
            allow_redirects=False,
        )
        if response.status_code != 200:
            return missing
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - Never propagate an exception containing the submitted address.
        # A caller logs exceptions verbatim, including transport errors with the submitted address.
        logger.warning("postal_index_lookup_failed", error=type(exc).__name__)
        return missing

    suggestions = payload.get("suggestions") if isinstance(payload, dict) else None
    if not isinstance(suggestions, list) or len(suggestions) != 1 or not isinstance(suggestions[0], dict):
        return missing
    data = suggestions[0].get("data")
    if not isinstance(data, dict):
        return missing
    region = location["region"] or location["republic"]
    if region and not _matches_postal_component(data, "region", region, location["region_type"] or "республика"):
        return missing
    # A settlement can belong to a larger city. The innermost place must match.
    place_key = "settlement" if data.get("settlement") is not None else "city"
    if not _matches_postal_component(data, place_key, location["place"], location["place_type"]):
        return missing
    if not _matches_postal_component(data, "street", location["street"], location["street_type"]):
        return missing
    if not _matches_postal_component(data, "house", building["house"], "дом"):
        return missing
    if not _matches_postal_component(data, "block", building["block"], building["block_type"]):
        return missing
    code = data.get("postal_code")
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
        return missing
    return f"Found postal index: {code}"


def search_creditor_name(ctx: RunContext[str], inn: str) -> str:

    """Tool for LLM: search for company name by its INN using zachestnyibiznes.ru and DuckDuckGo."""
    cached = _name_search_cache.get(inn)
    if cached is not None:
        logger.info("search_creditor_name_cache_hit", inn=inn)
        return cached
    result = _search_by_inn(inn)
    _name_search_cache[inn] = result or "Company name not found"
    return _name_search_cache[inn]


@lru_cache(maxsize=128)
def _search_by_inn(inn: str) -> str | None:
    """Internal: search for company details/name by INN using DaData API."""
    logger.info("search_by_inn", inn=inn, provider="dadata")
    
    from ocr_platform.config.settings import get_settings
    settings = get_settings()
    
    api_key = settings.dadata_api_key
    if not api_key:
        logger.warning("dadata_api_key_missing", inn=inn)
        return None
        
    url = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/findById/party"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Token {api_key}"
    }
    data = {"query": inn}
    
    try:
        resp = trace_http.lookup(requests.post, url, json=data, headers=headers, timeout=10)
        if resp.status_code == 200:
            results = resp.json().get("suggestions", [])
            if not results:
                logger.info("dadata_search_empty", inn=inn)
                return None
                
            # Take the first best match
            best_match = results[0]
            data_fields = best_match.get("data", {})
            name = best_match.get("value", "")
            
            # Use full name if available, fallback to short name or value
            full_name = data_fields.get("name", {}).get("full") or name
            short_name = data_fields.get("name", {}).get("short") or name
            status = data_fields.get("state", {}).get("status", "UNKNOWN")
            
            texts = [
                f"Title: {short_name}",
                f"Full Name: {full_name}",
                f"Status: {status}",
                f"Snippet: Организация с ИНН {inn} найдена через DaData.",
                "Source URL: https://dadata.ru/"
            ]
            return "\n".join(texts)
        else:
            logger.warning("dadata_api_error", status_code=resp.status_code, error=resp.text)
    except Exception as exc:  # noqa: BLE001 - Optional company enrichment must tolerate provider failures.
        logger.warning("dadata_request_failed", error=str(exc))
        
    return None
