"""Public Wildberries and Ozon listings. No customer accounts or private seller endpoints."""
import json
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote_plus, urljoin, urlsplit

from lxml import etree, html

from product_utils import normalized, has_amount
from research_cards import digest, money
from research_ai import CONTACTS, Luna, QUESTIONS, TOPICS

MSK = timezone(timedelta(hours=3))
OZ, WB = "Ozon", "Wildberries"
ROOTS = {OZ: "https://www.ozon.ru", WB: "https://www.wildberries.ru"}
QUERIES = {
    "hepiklim-forte-645-30": "Хепиклим форте",
    "instigo-men-395-30": "Инстиго для него",
    "instigo-women-675-30": "Инстиго для нее",
    "amulapro-powder-5g-30": "Амула Про фертильность",
}
SEEDS = {
    "hepiklim-forte-645-30": "hepiklim-forte-istochnik-fitoestrogenov-kapsuly-30-152369555",
    "instigo-men-395-30": "testosteron-instigo-dlya-nego-dlya-muzhskogo-zdorovya-erektsii-potentsii-i-libido-30-kapsul-3424811124",
    "instigo-women-675-30": "instigo-dlya-nee-dlya-zhenskogo-zdorovya-i-libido-vozbuditel-kapsuly-30-sht-3424774496",
}
ADDITIONAL = {
    "instigo-men-395-30": "instigo-dlya-nego-kapsuly-s-zhenshenem-massoy-395-mg-30-shtuk-6362988246",
    "instigo-women-675-30": "instigo-dlya-nee-kapsuly-s-zhenshenem-massoy-675-mg-30-shtuk-v-upakovke-6362990241",
}
PATTERNS = {
    OZ: r"/product/(?:[a-z0-9-]+-)?(\d{5,14})/?",
    WB: r"/catalog/(\d{5,14})/detail\.aspx",
}
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
DATE = re.compile(r"(\d{1,2}) (" + "|".join(MONTHS) + r") (20\d\d)")
AMT = r"((?:\d{1,3}(?:\s\d{3})+|\d{1,7})(?:[.,]\d{1,2})?)\s*₽"
BLOCK = "Страница недоступна или требует проверку"
MAIN = "Маркетплейсы"
HISTORY = "История маркетплейсов"
TEXTS = "Отзывы и вопросы МП"
LOG = "Проверки маркетплейсов"
HEADERS = {
    MAIN: ["SKU", "Площадка", "Артикул", "Продавец", "Регион", "Цена", "Цена по условию", "Условие",
           "Старая цена", "Скидка", "Наличие", "Рейтинг", "Отзывов", "Вопросов", "Запрос", "Позиция",
           "Время МСК", "Карточка"],
    HISTORY: ["SKU", "Площадка", "Артикул", "Продавец", "Регион", "Цена", "Цена по условию", "Условие",
              "Скидка", "Запрос", "Позиция", "Время МСК", "Карточка"],
    TEXTS: ["SKU", "Площадка", "Артикул", "Тип", "Дата", "Текст", "Темы", "Первый сбор", "Источник"],
    LOG: ["SKU", "Площадка", "Этап", "Результат", "Запросов", "Источник"],
}


def clean(node):
    return " ".join(" ".join(node.itertext()).split())


def url_card(source, raw):
    target = urlsplit(raw)
    if target.scheme != "https" or target.netloc not in {urlsplit(ROOTS[source]).netloc, urlsplit(ROOTS[source]).netloc[4:]}:
        raise ValueError("Нужна прямая ссылка на товар Ozon или Wildberries.")
    match = re.fullmatch(PATTERNS[source], target.path)
    if not match:
        raise ValueError("Неверная ссылка на карточку " + source)
    return ROOTS[source] + target.path.rstrip("/") + ("/" if source == OZ else ""), match[1]


def search_url(source, sku):
    return ROOTS[source] + ("/search/?text=" if source == OZ else "/catalog/0/search.aspx?search=") + quote_plus(QUERIES[sku])


def extra_url(source, url, kind):
    if source == OZ:
        return url + ("reviews/" if kind == "Отзывы" else "questions/")
    return url.rsplit("/", 1)[0] + ("/feedbacks" if kind == "Отзывы" else "/questions")


def allowed(url):
    if any(url == search_url(s, k) for s in ROOTS for k in QUERIES):
        return True
    for source, root in ROOTS.items():
        if not url.startswith(root + "/"):
            continue
        path = url[len(root):]
        if re.fullmatch(PATTERNS[source], path):
            return True
        if source == OZ:
            return bool(re.fullmatch(r"/product/(?:[a-z0-9-]+-)?\d{5,14}/(?:reviews|questions)/", path))
        return bool(re.fullmatch(r"/catalog/\d{5,14}/(?:feedbacks|questions)", path))
    return False


def settings(data_dir):
    path = Path(data_dir) / "marketplace_links.json"
    values = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(values, dict):
        raise ValueError("Некорректный список ссылок маркетплейсов.")
    return validate_links(values)


def validate_links(values):
    result, seen = {}, {}
    for sku in QUERIES:
        for site in ROOTS:
            key = site + "|" + sku
            default = [ROOTS[OZ] + "/product/" + source[sku] + "/"
                       for source in (SEEDS, ADDITIONAL) if site == OZ and sku in source]
            links = values.get(key, default)
            if not isinstance(links, list) or len(links) > 3 or not all(isinstance(v, str) for v in links):
                raise ValueError("Для одного товара можно указать до трёх ссылок на площадку.")
            result[key] = []
            for link in links:
                url, code = url_card(site, link.strip())
                if (site, code) in seen:
                    raise ValueError("Артикул встречается дважды: " + site + " " + code)
                seen[site, code] = sku
                result[key].append(url)
    return result


def matches(title, sku, spec, *, search=False):
    name = normalized(title).replace("instigo", "инстиго").replace("happyclim forte", "хепиклим форте")
    brand = (r"(?:амула\s*про|amulapro|амула[: ]+фертильность)" if sku.startswith("amula")
             else re.escape(normalized(spec["brand"])).replace(r"\ ", r"\s+"))
    if not re.search(r"(?<!\w)" + brand + r"(?!\w)", name):
        return False
    if re.search(r"\b(?:набор|комплект)\b|(?:[2-9]\s*[хx×]\s*30|30\s*[хx×]\s*[2-9])\b", name):
        return False
    # Ozon lists soy isoflavone content separately from capsule weight.
    weight = name
    if sku == "hepiklim-forte-645-30":
        weight = re.sub(r"\bизофлавоны сои\s*[:–—-]?\s*80\s*мг\b", "", name)
    if re.search(r"\d\s*(?:мг|г|мкг)\b", weight) and not has_amount(weight, spec["dose"]):
        return False
    packs = re.findall(r"(?:№\s*(\d+)|(?<!\d)(\d+)\s*(?:шт\b|штук|капсул|саше|пакет))", name)
    if packs and any(int(a or b) != spec["pack"] for a, b in packs):
        return False
    form = r"саше|порошок" if sku.startswith("amula") else "капсул"
    return search or bool(packs and re.search(form, name))


def document(raw):
    doc = html.document_fromstring(raw)
    title = normalized(doc.findtext(".//title", ""))
    if re.search("доступ ограничен|just a moment|captcha|проверка браузера|antibot|доступ запрещен", title):
        raise ValueError(BLOCK)
    return doc


def discover(raw, site, sku, spec):
    doc = document(raw)
    seen, found = {}, {}
    for link in doc.xpath('//a[@href]'):
        try:
            url, code = url_card(site, urljoin(ROOTS[site], link.get("href")))
        except ValueError:
            continue
        if code not in seen and len(seen) >= 60:
            break
        seen.setdefault(code, len(seen) + 1)
        if code in found:
            continue
        candidates = link.xpath('ancestor::*[self::article or contains(@class,"product-card") or @data-index][1]')
        label = " ".join([clean(link), link.get("aria-label", ""), link.get("title", ""),
                          *link.xpath(".//img/@alt"), clean(candidates[0]) if candidates else ""])
        if matches(label, sku, spec, search=True):
            found[code] = (url, code, seen[code])
    return sorted(found.values(), key=lambda row: row[2]), len(seen)


def structured(doc):
    for raw in doc.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        queue = obj if isinstance(obj, list) else [obj]
        for item in queue:
            if isinstance(item, dict):
                if isinstance(item.get("@graph"), list):
                    queue.extend(item["@graph"])
                yield item


def number(value, rating=False):
    try:
        n = float(str(value).replace(",", ".").replace(" ", ""))
        if rating:
            return n if 0 < n <= 5 else None
        return int(n) if n.is_integer() and 0 <= n < 100000000 else None
    except (ValueError, TypeError, OverflowError):
        return None


def first(doc, xpath):
    return next((clean(n) for n in doc.xpath(xpath) if clean(n)), "")


def verify(doc, site, code):
    for link in doc.xpath('//link[@rel="canonical"]/@href | //meta[@property="og:url"]/@content'):
        target = urlsplit(urljoin(ROOTS[site], link))
        path = re.sub(r"/(?:reviews|questions|feedbacks)/?$", "/" if site == OZ else "/detail.aspx", target.path)
        if url_card(site, target.scheme + "://" + target.netloc + path)[1] != code:
            raise ValueError("Страница другого артикула")


def parse_card(raw, site, sku, spec, url, position):
    doc = document(raw)
    code = url_card(site, url)[1]
    verify(doc, site, code)
    product = next((p for p in structured(doc) if p.get("@type") == "Product" and
                    (str(p.get("sku")) == code or re.search(r"(?<!\d)" + code + r"(?!\d)", str(p.get("url", ""))))), {})
    etree.strip_elements(doc, "script", "style", "noscript", "svg", with_tail=False)
    title = first(doc, "//h1") or product.get("name", "")
    body = clean(doc)
    article = re.search(r"Артикул(?: товара)?\s*:?\s*(\d{5,14})\b", body, re.I)
    if article and article[1] != code:
        raise ValueError("Неверный артикул")
    identity = title
    if site == WB and not matches(title, sku, spec):
        attributes = doc.xpath('//tr | //*[contains(@class,"product-params__row")]')
        details = [clean(n) for n in attributes
                   if re.match("Количество (?:в упаковке|капсул|саше)|Форма выпуска|Комплектация", clean(n), re.I)]
        identity += " " + " ".join(details)
    if not matches(identity, sku, spec):
        raise ValueError("Не подтверждены название, форма или упаковка №30")
    if not (article or product or doc.xpath('//link[@rel="canonical"] | //meta[@property="og:url"]')):
        raise ValueError("Не подтверждён артикул")
    region = first(doc, '//*[contains(@class,"delivery-address") or @data-widget="addressBook" or contains(@class,"address-item")]')
    region = "Москва" if re.search(r"\bМосква\b", region or body[:600]) else (region[:70] if region else "Не подтверждён")
    offer = product.get("offers", {})
    if isinstance(offer, list):
        offer = offer[0] if len(offer) == 1 else {}
    if not isinstance(offer, dict) or offer.get("@type") == "AggregateOffer":
        offer = {}
    stats = product.get("aggregateRating", {})
    stats = stats if isinstance(stats, dict) else {}
    price_block = first(doc, '//*[@data-widget="webPrice" or contains(@class,"price-block") or @data-widget="webSale"]')
    section = body.split(title, 1)[-1][:3000] if title and title in body else body[:3000]
    section = re.split(r"Похожие товары|С этим товаром|Другие предложения|Рекомендуем также", section)[0]
    area = price_block or section
    regular = re.search(AMT + r"\s*(?:с другими банками|без (?:ozon карты|карты ozon|wb кошелька)|обычная цена)", area, re.I)
    special = re.search(AMT + r"\s*((?:с (?:ozon картой|картой ozon|банками|wb кошельком|кошельком wb)|по карте ozon|с wb клубом))\b", area, re.I)
    old = first(doc, '//*[@data-widget="webPrice" or contains(@class,"price-block")]//del[contains(.,"₽")]'
                     ' | //*[contains(@class,"price-block__old")]')
    standard = first(doc, '//*[contains(@class,"price-block__final-price") or @itemprop="price"]')
    wallet = first(doc, '//*[contains(@class,"price-block__wallet-price")]')
    public = money(regular[1]) if regular else money(standard)
    conditional = money(special[1]) if special else money(wallet)
    condition = special[2] if special else ("WB Кошелёк" if conditional else "")
    if not public and not conditional and offer.get("priceCurrency") == "RUB":
        public = money(offer.get("price"))
    if not public and not conditional and price_block:
        standalone = re.findall(AMT + r"(?!\s*(?:за|/|в мес))", price_block)
        if len(standalone) == 1:
            public = money(standalone[0])
    before = money(old)
    status = str(offer.get("availability", "")).rsplit("/", 1)[-1]
    empty = status in {"OutOfStock", "SoldOut"} or re.search("Нет в наличии|Товар закончился|Раскупили", section, re.I)
    available = status == "InStock" or re.search("В корзину|Купить сейчас|Добавить в корзину", section, re.I)
    if empty:
        before = public = conditional = None
    if not (empty or public or conditional or available or stats or re.search(r"\d+\s+отзыв", section, re.I)):
        raise ValueError("Цены и статус не распознаны")
    seller = first(doc, '//a[contains(@href,"/seller/") or contains(@href,"/seller.aspx") or contains(@class,"seller-info__name")]')
    seller_obj = offer.get("seller", {})
    if not seller and isinstance(seller_obj, dict):
        seller = str(seller_obj.get("name") or "")
    if not seller:
        seller = first(doc, '//*[@data-widget="webCurrentSeller"]//a | //*[contains(@class,"seller-info__name")]')
    def count(pattern, key):
        m = re.search(r"(?<!\d)(\d{1,3}(?: \d{3})*|\d+)\s+" + pattern, section, re.I)
        return number(m[1] if m else stats.get(key))
    rating = re.search(r"(?<!\d)([1-5][.,]\d)\s*[•·]?\s*\d[\d ]*\s*(?:отзыв|оцен)", section, re.I)
    value = number(rating[1] if rating else stats.get("ratingValue"), True)
    def rub(n):
        return n / 100 if n else None
    return dict(zip(HEADERS[MAIN], [sku, site, code, seller[:110] or None, region, rub(public), rub(conditional),
        condition, rub(before), round(1 - public / before, 5) if before and public and before > public else None,
        "Нет в наличии" if empty else "В наличии" if available else "Не подтверждено", value,
        count("отзыв", "reviewCount"), count("вопрос", "questionCount"), QUERIES[sku], position,
        datetime.now(MSK).replace(tzinfo=None, microsecond=0).isoformat(" "), url]))


def date_value(value):
    m = DATE.search(value)
    return f"{m[3]}-{MONTHS.index(m[2])+1:02}-{int(m[1]):02}" if m else value[:10]


def feedback(raw, site, sku, spec, url, kind):
    """Use labelled content only. Ozon can mix multiple products on one page."""
    doc = document(raw)
    code = url_card(site, url)[1]
    verify(doc, site, code)
    records = {}
    def add(body, date=""):
        body = CONTACTS.sub("[скрыто]", " ".join(str(body or "").split()))[:4000]
        if len(body) < 3 or not re.search("[а-яА-ЯёЁa-zA-Z]", body):
            return
        published = date_value(str(date or ""))
        key = digest(json.dumps([site, sku, kind, normalized(body), published], ensure_ascii=False))
        records[key] = [sku, site, code, kind, published, body, "", datetime.now(MSK).date().isoformat(),
                        extra_url(site, url, kind)]

    for item in structured(doc):
        if item.get("@type") != "Product" or str(item.get("sku")) != code:
            continue
        entries = item.get("review" if kind == "Отзывы" else "mainEntity", [])
        for entry in entries if isinstance(entries, list) else [entries]:
            if not isinstance(entry, dict):
                continue
            target = entry.get("itemReviewed")
            if isinstance(target, dict) and (str(target.get("sku", code)) != code or
                                             (target.get("name") and not matches(target["name"], sku, spec))):
                continue
            if kind == "Отзывы":
                add(entry.get("reviewBody"), entry.get("datePublished"))
            elif entry.get("@type") == "Question":
                add(entry.get("text") or entry.get("name"), entry.get("dateCreated"))
    etree.strip_elements(doc, "script", "style", "noscript", "svg", with_tail=False)
    if site == OZ:
        # Keep pack links alongside the text. A linked variant can differ from the current page.
        for anchor in doc.xpath('//a[contains(@href,"/product/")]'):
            link = urljoin(ROOTS[site], anchor.get("href"))
            if "/question/" in link and kind == "Вопросы":
                try:
                    base = url_card(site, link.split("/question/")[0] + "/")
                except ValueError:
                    continue
                if base[1] == code:
                    add(clean(anchor), first(anchor, 'preceding::*[normalize-space(text()) and contains(text()," 20")][1]'))
                continue
            try:
                linked = url_card(site, link)[1]
            except ValueError:
                continue
            if linked != code:
                anchor.clear(keep_tail=True)
                anchor.text = " ЧУЖОЙАРТИКУЛ "
        if kind == "Отзывы":
            for block in clean(doc).split("Вам помог этот отзыв?")[:-1]:
                dates = list(DATE.finditer(block))
                if not dates:
                    continue
                body = block[dates[-1].end():].strip()
                if "ЧУЖОЙАРТИКУЛ" in body:
                    continue
                label = re.match(r"Количество в упаковке,?\s*шт\.?\s*:\s*(\d+)\b", body, re.I)
                if label:
                    if int(label[1]) != spec["pack"]:
                        continue
                    body = body[label.end():].strip()
                if body and len(body) < 4000:
                    add(body, dates[-1][0])
    else:
        if not (doc.xpath('//link[@rel="canonical"]') or re.search(r"(?<!\d)" + code + r"(?!\d)", clean(doc))
                or matches(first(doc, "//h1"), sku, spec)):
            return records
        selector = ('//*[contains(@class,"feedback__text") or @itemprop="reviewBody"]' if kind == "Отзывы"
                    else '//*[contains(@class,"question__text") or contains(@class,"question-info__text") or @itemprop="question"]')
        for node in doc.xpath(selector):
            container = node.xpath('ancestor::*[self::article or self::li or @data-nm-id][1]')
            parent = container[0] if container else node.getparent()
            if parent.get("data-nm-id", code) != code:
                continue
            date = first(parent, './/time | .//*[contains(@class,"__date")]')
            add(clean(node), date)
    return records


def zenrows_error(exc):
    """Report only recognised provider codes. Error detail and request URLs can contain secrets."""
    try:
        try:
            body = json.loads(exc.read(16384))
        except (OSError, ValueError, TypeError, RecursionError):
            body = {}
    finally:
        exc.close()
    if not isinstance(body, dict):
        body = {}
    nested = body.get("error")
    code = str(body.get("code") or (nested.get("code") if isinstance(nested, dict) else "") or "")
    codes = {
        "RESP001": "не удалось получить страницу", "RESP002": "страница не найдена",
        "RESP005": "превышен размер ответа", "RESP006": "требуется проверка доступа",
        "RESP007": "домен не найден", "RESP008": "ошибка на стороне сайта",
        "REQS001": "домен запрещён провайдером", "REQS002": "не выполнены требования сайта",
        "REQS004": "несовместимые параметры", "AUTH004": "лимит тарифа",
        "AUTH006": "лимит одновременных запросов", "AUTH008": "лимит частоты запросов",
        "blocked_document": "получена страница проверки", "no_data_extracted": "нет извлечённых данных",
        "domain_not_allowed": "домен недоступен", "invalid_parameter": "проверьте параметры",
    }
    message = f"ZenRows HTTP {exc.code}"
    if code in codes:
        message += f" · {code} · {codes[code]}"
    elif re.fullmatch(r"(?:AUTH|REQS|RESP)\d{3}", code):
        message += " · " + code
    else:
        why = {401: "проверьте ключ", 402: "проверьте баланс", 422: "нет содержимого, уточняющий код не получен",
               429: "лимит запросов"}.get(exc.code)
        if why:
            message += " · " + why
    stop = "all" if exc.code in (401, 402, 429) else "site" if code in ("REQS001", "domain_not_allowed") else ""
    retry = not stop and ((exc.code == 422 and code in ("", "RESP001", "blocked_document")) or
                          (exc.code == 400 and code in ("REQS002", "REQS004")))
    return message, stop, retry


def confirms_feedback_page(raw, site, sku, spec, url):
    """When the main card failed, the feedback page must independently prove the SKU and ID."""
    doc = document(raw)
    code = url_card(site, url)[1]
    verify(doc, site, code)
    for obj in structured(doc):
        if obj.get("@type") == "Product" and str(obj.get("sku")) == code and matches(obj.get("name", ""), sku, spec):
            return True
    title = first(doc, "//h1") + " " + first(doc, "//title")
    if not matches(title, sku, spec):
        return False
    if doc.xpath('//link[@rel="canonical"]/@href | //meta[@property="og:url"]/@content'):
        return True
    if re.search(r"Артикул(?: товара)?\s*:?\s*" + code + r"\b", clean(doc), re.I):
        return True
    for link in doc.xpath('//a[@href]'):
        try:
            if url_card(site, urljoin(ROOTS[site], link.get("href")))[1] == code and matches(clean(link), sku, spec):
                return True
        except ValueError:
            continue
    return False


def review_offer(raw, sku, spec, url):
    """Use only the Ozon product header above the reviews, never amounts in buyer text."""
    doc = document(raw)
    code = url_card(OZ, url)[1]
    verify(doc, OZ, code)
    etree.strip_elements(doc, "script", "style", "noscript", "svg", with_tail=False)
    for anchor in doc.xpath('//a[contains(@href,"/product/")]'):
        try:
            linked = url_card(OZ, urljoin(ROOTS[OZ], anchor.get("href")))[1]
        except ValueError:
            continue
        title = clean(anchor)
        if linked != code or not matches(title, sku, spec):
            continue
        prefix, _, tail = clean(doc).partition(title)
        header = re.split(r"Краткие характеристики|Отзывы о товаре|Вам помог этот отзыв|Похожие товары|Другие предложения",
                          tail[:1300], maxsplit=1, flags=re.I)[0]
        if not re.search(r"В корзину|Купить сейчас", header, re.I) or "₽" not in header:
            return None
        from html import escape
        city = "Москва" if re.search(r"\bМосква\b", prefix[:600]) else ""
        fragment = f"<p>{city} Артикул: {code}</p><h1>{escape(title)}</h1><div>{escape(header)}</div>"
        record = parse_card(fragment, OZ, sku, spec, url, None)
        if record["Цена"] or record["Цена по условию"]:
            return record
        break
    return None


def saved_reviews(raw, sku, spec, url):
    """Parse a saved guest page in memory only, without invoking any network loaders."""
    if not confirms_feedback_page(raw, OZ, sku, spec, url):
        raise ValueError("Не подтверждён товар")
    result = {key: [] for key in HEADERS}
    row = review_offer(raw, sku, spec, url)
    if row:
        result[MAIN].append([row[col] for col in HEADERS[MAIN]])
    result[TEXTS] = list(feedback(raw, OZ, sku, spec, url, "Отзывы").values())
    result[LOG].append([sku, OZ, "Импорт HTML", "Сохранённая страница, время импорта по Москве", 0,
                        extra_url(OZ, url, "Отзывы")])
    return result


def collect(catalog, data_dir, fetch, limit=32, no_ai=True, *, detailed=True, sites=(WB, OZ),
            fallback=None, direct=None, probe=None):
    links = settings(data_dir)
    if not 1 <= limit <= 48 or not sites or not set(sites) <= set(ROOTS):
        raise ValueError("Проверьте площадки и лимит 1–48 запросов")
    started = time.monotonic()
    report = {name: [] for name in HEADERS}
    logs, cards, samples = report[LOG], [], {}
    left = limit
    stop = ""
    blocked, preferred = {}, {}
    inaccessible = set()

    def request(url, loader, paid):
        try:
            if not allowed(url):
                return None, "Недопустимый адрес", "", False
            return loader(url), "", "", False
        except HTTPError as exc:
            if paid:
                return None, *zenrows_error(exc)
            exc.close()
            if exc.code in (301, 302, 303, 307, 308):
                return None, f"HTTP {exc.code} · повторное или недопустимое перенаправление", "", False
            return None, f"HTTP {exc.code}", "", False
        except (TimeoutError, OSError):
            return None, "Ошибка сети или тайм-аут", "", paid
        except Exception:
            return None, "Не удалось загрузить страницу", "", False

    def phase(tasks, consume):
        nonlocal left, stop
        modes = {"Авто": fetch, "JS": fallback, "Сайт": direct}
        with ThreadPoolExecutor(max_workers=2) as pool:
            for index in range(0, len(tasks), 2):
                todo = [(t, preferred.get(t[1], "Авто")) for t in tasks[index:index+2]]
                for attempt in range(3):
                    if not todo:
                        break
                    if time.monotonic() - started > 300:
                        stop = "Истекло время сбора маркетплейсов"
                    pending = []
                    for item, mode in todo:
                        sku, site, stage, target = item[:4]
                        paid = mode != "Сайт"
                        why = stop or blocked.get(site) or ("Лимит запросов исчерпан" if paid and not left else "")
                        if why:
                            logs.append([sku, site, stage, why, 0, target])
                            continue
                        left -= int(paid)
                        pending.append((item, mode, pool.submit(request, target, modes[mode], paid)))
                    todo = []
                    for item, mode, future in pending:
                        sku, site, stage, target = item[:4]
                        raw, message, halt, retry = future.result()
                        if halt == "all":
                            stop = message + " · дальнейшие запросы остановлены"
                        elif halt == "site":
                            blocked[site] = message
                        if raw is not None:
                            try:
                                message = consume(item, raw)
                            except (ValueError, KeyError, TypeError, IndexError, AttributeError, etree.Error, RecursionError):
                                message = "Не удалось подтвердить содержимое страницы"
                            retry = message in (BLOCK, "Выдача не распознана", "Цены и статус не распознаны",
                                                "Не удалось подтвердить содержимое страницы",
                                                "Нет доступных текстов с подтверждённым товаром",
                                                "Карточка подтверждена, цена не распознана")
                            if not retry and attempt == 1 and mode == "JS" and message.startswith(("Получено", "Текстов:", "Просмотрено:")):
                                preferred[site] = mode
                        logs.append([sku, site, stage, mode + " · " + (message or BLOCK), int(mode != "Сайт"), target])
                        if retry and not halt:
                            if stage == "Карточка":
                                inaccessible.add(target)
                            if attempt == 0 and fallback and left:
                                todo.append((item, "JS" if mode == "Авто" else "Авто"))
                            elif direct and mode != "Сайт":
                                todo.append((item, "Сайт"))

    pairs = [(sku, site) for sku in QUERIES for site in sites]
    if probe:
        if probe not in pairs:
            raise ValueError("Неизвестный товар или площадка")
        pairs = [probe]
    found, checked, confirmed = {}, set(), {}

    def search_result(task, raw):
        sku, site = task[:2]
        results, depth = discover(raw, site, sku, catalog["products"][sku])
        found[sku, site] = results
        for _, code, pos in results:
            if (site, code, sku) in confirmed:
                confirmed[site, code, sku]["Позиция"] = pos
        return f"Просмотрено: {depth}. Совпадений: {len(results)}" if depth else "Выдача не распознана"

    def card_result(task, raw):
        sku, site, _, url, pos = task
        spec = catalog["products"][sku]
        try:
            record = parse_card(raw, site, sku, spec, url, pos)
        except ValueError as exc:
            return str(exc) if str(exc) in {BLOCK, "Не подтверждены название, форма или упаковка №30",
                      "Неверный артикул", "Не подтверждён артикул", "Страница другого артикула",
                      "Цены и статус не распознаны"} else "Не удалось проверить карточку"
        key = site, record["Артикул"], sku
        confirmed[key] = record
        if detailed:
            for kind in ("Отзывы", "Вопросы"):
                try:
                    embedded = feedback(raw, site, sku, spec, url, kind)
                except (ValueError, TypeError, etree.Error):
                    continue
                for row in embedded.values():
                    row[-1] = url
                samples.update(embedded)
        if not record["Цена"] and not record["Цена по условию"] and record["Наличие"] != "Нет в наличии":
            return "Карточка подтверждена, цена не распознана"
        return "Получено"

    def text_result(task, raw):
        sku, site, kind, _, url = task
        spec = catalog["products"][sku]
        code = url_card(site, url)[1]
        if (site, code, sku) not in confirmed and not confirms_feedback_page(raw, site, sku, spec, url):
            return "Не подтверждены товар и артикул на странице отзывов"
        recovered = False
        key = site, code, sku
        current = confirmed.get(key)
        if site == OZ and kind == "Отзывы" and (not current or (
                not current["Цена"] and not current["Цена по условию"] and current["Наличие"] != "Нет в наличии")):
            try:
                price = review_offer(raw, sku, spec, url)
            except (ValueError, TypeError, etree.Error):
                price = None
            if price:
                if current:
                    for col in ("Цена", "Цена по условию", "Условие", "Наличие", "Регион"):
                        current[col] = price[col]
                else:
                    confirmed[key] = price
                recovered = True
        rows = feedback(raw, site, sku, spec, url, kind)
        samples.update(rows)
        if recovered:
            return f"Получена цена со страницы отзывов. Текстов: {len(rows)}"
        return f"Текстов: {len(rows)}" if rows else "Нет доступных текстов с подтверждённым товаром"

    def collect_cards(tasks):
        checked.update((site, url_card(site, url)[1], sku) for sku, site, _, url, _ in tasks)
        phase(tasks, card_result)
        if not detailed:
            return
        text_tasks = []
        for kind in (("Отзывы",) if probe else ("Отзывы", "Вопросы")):
            for sku, site, _, url, _ in tasks:
                code = url_card(site, url)[1]
                row = confirmed.get((site, code, sku))
                if row is None and (kind != "Отзывы" or url not in inaccessible):
                    continue
                if row and row["Отзывов" if kind == "Отзывы" else "Вопросов"] == 0:
                    continue
                text_tasks.append((sku, site, kind, extra_url(site, url, kind), url))
        phase(text_tasks, text_result)

    # Start with known URLs, so search failures cannot consume the whole budget.
    pinned = [(k, s, "Карточка", links[s + "|" + k][0], None) for k, s in pairs if links[s + "|" + k]]
    collect_cards(pinned)
    if not (probe and pinned):
        phase([(k, s, "Поиск", search_url(s, k)) for k, s in pairs], search_result)
    queues = []
    for sku, site in pairs:
        matches_found = found.get((sku, site), [])
        positions = {code: pos for _, code, pos in matches_found}
        urls = {url_card(site, u)[1]: u for u in links[site + "|" + sku]}
        for u, code, pos in matches_found:
            if len(urls) >= 2:
                break
            urls.setdefault(code, u)
        if not urls:
            logs.append([sku, site, "Карточка", "Нет подходящей ссылки. Укажите её в настройках.", 0, search_url(site, sku)])
        queues.append([(sku, site, "Карточка", url, positions.get(code)) for code, url in urls.items()
                       if (site, code, sku) not in checked])
    if not (probe and pinned):
        for i in range(1 if probe else 3):
            collect_cards([q[i] for q in queues if len(q) > i])
    cards = list(confirmed.values())
    report[MAIN] = [[row[col] for col in HEADERS[MAIN]] for row in cards]
    if probe:
        report[TEXTS] = list(samples.values())
        return report
    with closing(sqlite3.connect(Path(data_dir) / "marketplaces.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS offers (id INTEGER PRIMARY KEY, payload TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS opinions (id TEXT PRIMARY KEY, payload TEXT)")
        db.executemany("INSERT INTO offers(payload) VALUES (?)", [(json.dumps(r, ensure_ascii=False),) for r in cards])
        db.executemany("INSERT OR IGNORE INTO opinions VALUES (?,?)", [(k, json.dumps(v, ensure_ascii=False)) for k,v in samples.items()])
        db.commit()
        for (payload,) in db.execute("SELECT payload FROM offers ORDER BY id"):
            row = json.loads(payload)
            if row["Площадка"] in sites and row["SKU"] in QUERIES:
                report[HISTORY].append([row.get(col) for col in HEADERS[HISTORY]])
        records = {k: json.loads(v) for k,v in db.execute("SELECT id,payload FROM opinions ORDER BY rowid DESC")}
        luna = Luna(db, disabled=no_ai or not detailed)
        for kind, task, topics in (("Вопросы", "question", QUESTIONS), ("Отзывы", "review", TOPICS)):
            group = {k:r[5] for k,r in records.items() if r[3] == kind and r[1] in sites}
            labels = luna.classify(task, group, 24)
            for k, tags in labels.items():
                records[k][6] = ", ".join(topics[t["code"]] for t in tags) or "Без целевых тем"
        for note in sorted(luna.diagnostics):
            logs.append(["", "Luna", "Разметка", note, 0, ""])
        report[TEXTS] = [r for r in records.values() if r[1] in sites]
    return report


def add_sheets(book, report, format_table, money_format):
    for name, columns in HEADERS.items():
        sheet = book.create_sheet(name)
        sheet.append(columns)
        for index, row in enumerate(report.get(name, []), 2):
            sheet.append(row)
            for column, label in enumerate(columns, 1):
                cell = sheet.cell(index, column)
                if label in ("Цена", "Цена по условию", "Старая цена"):
                    cell.number_format = money_format
                elif label == "Скидка":
                    cell.number_format = "0.0%"
                elif label in ("Карточка", "Источник") and cell.value and allowed(cell.value):
                    cell.hyperlink = cell.value
                    cell.value = "Открыть"
                    cell.style = "Hyperlink"
        format_table(sheet, [62 if h in {"Текст","Результат"} else 27 if h in {"SKU","Время МСК","Запрос","Темы"} else 18 for h in columns])
        for i in range(2, sheet.max_row+1):
            sheet.row_dimensions[i].height = 83 if name == TEXTS else 43

