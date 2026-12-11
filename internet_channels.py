"""Optional search and public-social APIs; credentials never enter report rows."""
import json
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from internet_sources import CONTACTS, brand_mentions, canonical, iso_date


def get_json(url, label, *, api_key=None):
    request = Request(url, headers={"Accept": "application/json"})
    if api_key:
        request.add_unredirected_header("apikey", api_key)
    try:
        with urlopen(request, timeout=35) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("size")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("object expected")
        return value
    except HTTPError as error:
        error.close()
        if api_key:
            hints = {401: "проверьте ключ", 403: "проверьте ключ и доступ к поисковику на вашем тарифе",
                     429: "достигнут лимит запросов"}
            if error.code in hints:
                raise ValueError(f"{label} — HTTP {error.code}, {hints[error.code]}") from None
        raise ValueError(f"{label} — HTTP {error.code}") from None
    except (OSError, ValueError, UnicodeError):
        # URLs may contain API keys. Do not expose provider errors or request URLs.
        raise ValueError(f"{label} — ошибка сети или формата ответа") from None


def zenserp_results(query, key, engine, country, city, google_location=None):
    if engine not in {"google", "yandex"}:
        raise ValueError("Неизвестный поисковик")
    label = "Google / Zenserp" if engine == "google" else "Яндекс / Zenserp"
    params = {"q": query, "search_engine": engine + ".com"}
    if engine == "google":
        params.update(hl="ru", gl=country.lower(), location=google_location or f"{city}, {country}", num=10)
    value = get_json("https://app.zenserp.com/api/v2/search?" + urlencode(params), label, api_key=key)
    if value.get("error") or value.get("errors") or value.get("success") is False:
        raise ValueError(f"{label} отклонил запрос. Проверьте ключ, тариф и квоту.")
    raw = value.get("organic")
    if not isinstance(raw, list):
        raise ValueError(f"{label} вернул ответ без списка organic")
    ranked, seen_urls, seen_ranks = [], set(), set()
    # Yandex can omit position. Count original slots before filtering duplicate URLs or widgets.
    page = raw[:10]
    zero_based = any(isinstance(item, dict) and type(item.get("position")) is int
                     and item["position"] == 0 for item in page)
    for slot, item in enumerate(page, 1):
        if not isinstance(item, dict):
            continue
        rank = item.get("position")
        if rank is None:
            rank = slot
        elif type(rank) is int and zero_based:
            rank += 1
        if type(rank) is not int or not 1 <= rank <= 100 or rank in seen_ranks:
            continue
        try:
            link = canonical(item.get("url"))
        except (TypeError, ValueError):
            continue
        if link in seen_urls:
            continue
        seen_urls.add(link)
        seen_ranks.add(rank)
        ranked.append({"url": link, "title": str(item.get("title", ""))[:350], "position": rank})
    depth = max([len(raw[:10]), *(item["position"] for item in ranked)])
    for item in ranked:
        item["depth"] = depth
    return ranked, depth


def threads_results(query, token, limit=20):
    params = {"q": query, "search_type": "RECENT", "search_mode": "KEYWORD", "limit": limit,
              "fields": "id,text,permalink,timestamp", "access_token": token}
    value = get_json("https://graph.threads.com/v1.0/keyword_search?" + urlencode(params), "Threads API")
    if value.get("error") or not isinstance(value.get("data"), list):
        raise ValueError("Threads API не вернул посты; проверьте токен и разрешение threads_keyword_search")
    rows, seen = [], set()
    for item in value["data"][:limit]:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        try:
            link = canonical(item.get("permalink"))
        except (TypeError, ValueError):
            continue
        host = urlsplit(link).hostname.removeprefix("www.")
        if host not in {"threads.com", "threads.net"} or "/post/" not in urlsplit(link).path or link in seen:
            continue
        seen.add(link)
        rows.append({"url": link, "text": item["text"][:40000], "published": iso_date(item.get("timestamp"))})
    return rows


def social_page(row, brands):
    body = CONTACTS.sub("[скрыто]", " ".join(row["text"].split()))
    names = brand_mentions(body, brands)
    if not names or len(body) < 5:
        raise ValueError("Упоминание бренда в посте Threads не подтверждено")
    questions = [part.strip() + "?" for part in body.split("?")[:-1]
                 if 10 <= len(part.strip()) <= 299][:6]
    return {"url": row["url"], "title": body[:180], "body": body, "brands": names,
            "published": row["published"], "questions": questions, "advertisements": [], "products": [],
            "kind": "Пост Threads", "origin": "Threads API"}


def source_category(url, channels):
    host = urlsplit(url).hostname or ""
    for channel in channels:
        if any(host == domain or host.endswith("." + domain) for domain in channel["domains"]):
            return channel["category"], channel["name"]
    return "Другие источники", host
