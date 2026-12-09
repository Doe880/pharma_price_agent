"""Moscow Uteka product pages. Prices in storage are integer kopecks."""
import json
import re
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from lxml import etree, html

from product_utils import has_amount, has_brand, has_form, normalized
from research_cards import money

SOURCE = "Ютека"
AMOUNT = r"(?:\d{1,3}(?:\s+\d{3})*|\d+)(?:[.,]\d{1,2})?\s*₽"
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
DATE = re.compile(r"(\d{1,2}) (" + "|".join(MONTHS) + r") (20\d\d)\s+\d{1,2}:\d{2}")


def same_page(link, card):
    target = urlsplit(urljoin(card["url"], link))
    return (target.hostname == "uteka.ru" and
            target.path.rstrip("/") == urlsplit(card["url"]).path.rstrip("/"))


def matches(title, spec):
    name = re.sub(r"^купить\s+", "", normalized(title)).replace(", ", " ")
    dose = re.search(r"\d\s*(?:мкг|мг|г)\b", name)
    # Capsule headings can omit mass. The catalogue pins each of these pages by ID.
    return (has_brand(name, spec) and has_form(name, spec)
            and re.search(rf"(?<!\d){spec['pack']}\s*шт\b", name)
            and (has_amount(name, spec["dose"]) or (not dose and spec["form"] == "капсулы")))


def text(node):
    return " ".join(" ".join(node.itertext()).split())


def product_data(doc, card, spec):
    for raw in doc.xpath('//script[@type="application/ld+json"]/text()'):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        queue = data if isinstance(data, list) else [data]
        for item in queue:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("@graph"), list):
                queue.extend(item["@graph"])
            if item.get("@type") != "Product" or not matches(item.get("name", ""), spec):
                continue
            if item.get("url") and not same_page(str(item["url"]), card):
                continue
            if str(item.get("sku", "")) == card["id"] or item.get("url"):
                return item
    return {}


def network_prices(lines):
    block = re.split(r"Цены\s+в\s+аптеках\s+на\b", lines, maxsplit=1, flags=re.I)
    if len(block) < 2:
        return []
    part = re.split(r"\n(?:Цены [^\n]* и наличие|Отзывы|Самовывоз|Показать все|Наличие в аптеках)", block[1], 1)[0]
    offers = {}
    pattern = r"^([^\n]{2,80})\n(от\s+)?(" + AMOUNT + r")(?=\s|$)"
    for match in re.finditer(pattern, part, re.M | re.I):
        name, prefix, value = match.group(1, 2, 3)
        if not re.search("[А-Яа-яA-Za-z]", name) or "₽" in name or name.lower() == "от":
            continue
        price = money(value)
        if price and name not in offers:
            offers[name] = {"name": name, "kind": "От" if prefix else "Цена", "kopecks": price}
    return list(offers.values())


def visible_reviews(doc, card, candidates):
    # Uteka links the pack caption to a shared /reviews/ page. Match its text,
    # never the surrounding page alone: even the two Instigo variants are mixed.
    root = doc.find("body")
    if root is None:
        return {}
    targets = []
    for link in root.xpath(".//a[@href]"):
        href = link.get("href")
        try:
            target = urlsplit(urljoin(card["url"], href))
        except ValueError:
            continue
        direct = target.path.startswith("/product/")
        if not direct and not target.path.rstrip("/").endswith("/reviews"):
            continue
        caption = text(link)
        if not direct and not re.search(r"\d+\s*шт\b", caption, re.I):
            continue
        matches_for_link = [
            c["sku"] for c, product in candidates
            if target.hostname == "uteka.ru" and (not direct or same_page(href, c))
            and matches(caption, product)
        ]
        targets.append(matches_for_link[0] if len(matches_for_link) == 1 else None)
        link.clear(keep_tail=True)
        link.text = f" \ue000{len(targets) - 1}\ue001 "
    rows = {}
    for block in re.split(r"\bОтветить\b", text(root))[:-1]:
        dates = list(DATE.finditer(block))
        if not dates:
            continue
        date = dates[-1]
        chunk = block[date.end():]
        markers = list(re.finditer(r"\ue000(\d{1,7})\ue001", chunk))
        if len(markers) != 1:
            continue
        marker = markers[0]
        index = int(marker[1])
        if index >= len(targets) or not targets[index]:
            continue
        body = chunk[marker.end():].strip()
        if body and len(body) <= 10000:
            rows.setdefault(targets[index], []).append({
                "datePublished": f"{date[3]}-{MONTHS.index(date[2])+1:02}-{int(date[1]):02}",
                "reviewBody": body,
            })
    return rows


def extract(raw, card, spec, city, *, reviews=False, candidates=None):
    try:
        doc = html.document_fromstring(raw)
    except etree.ParserError as exc:
        raise ValueError("Пустая карточка Ютеки") from exc
    title = normalized(doc.findtext(".//title", ""))
    if "ddos-guard" in title or "just a moment" in title:
        raise ValueError("Страница проверки доступа Ютеки")
    if city != "Москва" or "в москве" not in title:
        raise ValueError("Город Ютеки не подтверждён")
    for link in doc.xpath('//link[@rel="canonical"]/@href | //meta[@property="og:url"]/@content'):
        if not same_page(link, card):
            raise ValueError("Адрес карточки Ютеки не совпал")
    product = product_data(doc, card, spec)
    etree.strip_elements(doc, "script", "style", "noscript", "svg", with_tail=False)
    headings = doc.xpath("//h1")
    if not (card["url"].rstrip("/").endswith("-" + card["id"]) and headings and matches(text(headings[0]), spec)):
        raise ValueError("Не подтверждены товар, форма или упаковка Ютеки")
    lines = "\n".join(s for v in headings[0].xpath("following::text()") if (s := " ".join(v.split())))
    main = re.split(r"Оплата и способы получения|Информация о товаре|С этим берут|Аналоги|Инструкция|Цены в аптеках на",
                    lines.replace("\n", " "), maxsplit=1, flags=re.I)[0][:1800]
    score = re.search(r"(?:(?<!\d)([0-5][.,]\d)\s+)?(\d+)\s+отзыв(?:а|ов)?\b", main, re.I)
    aggregate = product.get("aggregateRating")
    if not isinstance(aggregate, dict):
        aggregate = {}
    rating = score[1] if score and score[1] else str(aggregate.get("ratingValue"))
    count = score[2] if score else str(aggregate.get("reviewCount"))
    rating = float(rating.replace(",", ".")) if re.fullmatch(r"[0-5](?:[.,]\d{1,2})?", rating) else None
    if reviews:
        raw_rows = product.get("review") or []
        raw_rows = raw_rows if isinstance(raw_rows, list) else [raw_rows]
        verified = []
        for review in raw_rows:
            if not isinstance(review, dict):
                continue
            target = review.get("itemReviewed")
            if isinstance(target, dict):
                if target.get("url") and not same_page(str(target["url"]), card):
                    continue
                if target.get("sku") and str(target["sku"]) != card["id"]:
                    continue
                if target.get("name") and not matches(target["name"], spec):
                    continue
            verified.append(review)
        by_sku = visible_reviews(doc, card, candidates or [(card, spec)])
        return {"review": [*verified, *by_sku.pop(card["sku"], [])], "related": by_sku,
                "aggregateRating": {"reviewCount": count if count.isdecimal() else "н/д"}}

    def price_after(label):
        found = re.search(label + r"\s*:?\s*(" + AMOUNT + ")", main, re.I)
        return money(found[1]) if found else None

    low = price_after("Цена от")
    average = price_after("Средняя цена в аптеках")
    available = re.search(r"В наличии в\s+([\d\s]+)\s+аптек\w*", main, re.I)
    digits = "".join(available[1].split()) if available else ""
    pharmacies = int(digits) if 0 < len(digits) <= 7 else None
    offer = product.get("offers")
    if isinstance(offer, dict) and offer.get("priceCurrency") == "RUB":
        low = low or money(offer.get("lowPrice"))
    empty = pharmacies == 0 or re.search(r"\b(?:Нет в наличии|Нет в продаже|Товар отсутствует)\b", main, re.I)
    if empty and not pharmacies:
        low, average, pharmacies, state = None, None, 0, "out_of_stock"
    elif low or pharmacies:
        state = "in_stock"
    else:
        raise ValueError("На Ютеке не подтверждены цена или наличие")
    return low, state, {"average": average, "pharmacies": pharmacies,
                        "rating": rating if rating and rating <= 5 else None,
                        "reviews": int(count) if re.fullmatch(r"\d{1,8}", count) else None,
                        "networks": network_prices(lines) if state == "in_stock" else []}


def coverage(current, history, msk):
    def public(row):
        return row["source"] == SOURCE and row["channel"] in {"site", "zenrows"}

    def rub(value):
        return value / 100 if value is not None else None

    def when(row):
        return datetime.fromisoformat(row["observed_at"]).astimezone(msk).replace(tzinfo=None)

    previous, timeline, latest, networks = {}, [], [], []
    for row in sorted(filter(public, history), key=when):
        info = row.get("uteka", {})
        if info.get("pharmacies") is None:
            continue
        key = (row["sku"], row["city"], row["url"])
        previous.setdefault(key, []).append(row)
        timeline.append([row["sku"], row["city"], when(row), info["pharmacies"], rub(row["kopecks"]), rub(info["average"])])
    for row in filter(public, current):
        info = row.get("uteka", {})
        key = (row["sku"], row["city"], row["url"])
        old = next((r for r in reversed(previous.get(key, [])) if when(r) < when(row)), None)
        pharmacies = info.get("pharmacies")
        delta = pharmacies - old["uteka"]["pharmacies"] if old and pharmacies is not None else None
        change = rub(row["kopecks"] - old["kopecks"]) if old and row["kopecks"] and old["kopecks"] else None
        latest.append({"SKU": row["sku"], "Город": row["city"], "Время МСК": when(row),
                       "Цена от": rub(row["kopecks"]), "Средняя цена": rub(info.get("average")),
                       "Аптек в наличии": pharmacies, "Изменение аптек": delta, "Изменение цены от": change,
                       "База сравнения МСК": when(old) if old else None, "Рейтинг": info.get("rating"),
                       "Отзывов на сайте": info.get("reviews"), "Карточка": row["url"]})
        for item in info.get("networks", []):
            networks.append([row["sku"], row["city"], item["name"], item["kind"], rub(item["kopecks"]),
                             when(row), row["url"]])
    return latest, timeline, networks
