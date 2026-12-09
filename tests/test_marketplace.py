import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook
import pandas as pd
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent
import dashboard_collection
import marketplace as mp
import dashboard_summary
from research_ai import Luna

CATALOG = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
SKU = "hepiklim-forte-645-30"
SPEC = CATALOG["products"][SKU]
OFFER = mp.validate_links({})[mp.OZ + "|" + SKU][0]
WB = "https://www.wildberries.ru/catalog/999999999/detail.aspx"
NAME = "Хепиклим Форте источник фитоэстрогенов капсулы №30"
OZ_PAGE = f"""<title>Купить</title><div>Москва</div><p>Артикул: 152369555</p>
<h1>{NAME}</h1><a>4.8 • 319 отзывов</a><a>7 вопросов</a>
<div data-widget="webPrice"><span>1 415 ₽</span> С банками <span>1 459 ₽</span> С другими банками
<del>2 000 ₽</del> 48 ₽ за 1 шт</div><button>В корзину</button>
<a href="/seller/test/">Продавец А</a>"""
WB_PAGE = f"""<link rel="canonical" href="{WB}"><h1>Хепиклим форте 30 капсул</h1>
<div class="price-block"><span class="price-block__wallet-price">1 100 ₽</span>
<span class="price-block__final-price">1 200 ₽</span><del>1 500 ₽</del></div>
<p>Купить сейчас</p><a href="/seller/12345">Магазин Б</a>"""
QUESTIONS = f"""<p>1 июля 2026</p><a href="{OFFER}question/abc/">Какой срок годности?</a>
<a href="/product/drug-777777/question/abc/">Чужой вопрос?</a><p>Ответ продавца</p>"""
REVIEWS = f"""<link rel="canonical" href="{OFFER}reviews/"><p>10 мая 2026</p>
<a href="{OFFER}">Количество в упаковке, шт: 30</a>Хорошая упаковка test@example.com
<div>Вам помог этот отзыв?</div><p>12 мая 2026</p><a href="/product/test-1234567/">Чужой товар</a>
Нельзя брать<div>Вам помог этот отзыв?</div>"""


def fake(url):
    if "search" in url:
        if url == mp.search_url(mp.WB, SKU):
            return f'<article><a href="{WB}"><img alt="{NAME}"></a></article>'
        if url == mp.search_url(mp.OZ, SKU):
            return f'<a href="/product/test-555555/">Другой</a><a href="/product/test-555555/">Другой</a><a href="{OFFER}?foo=2">{NAME}</a>'
        return "<div>нет результатов</div>"
    if url == WB:
        return WB_PAGE
    if url == OFFER:
        return OZ_PAGE
    if url == OFFER + "reviews/":
        return REVIEWS
    if url == OFFER + "questions/":
        return QUESTIONS
    if url.endswith("/feedbacks"):
        return '<article data-nm-id="999999999"><span>999999999</span><time>2 июня 2026</time><div class="feedback__text">Нет инструкции</div></article>'
    if url.endswith("/questions"):
        return '<h1>Хепиклим форте 30 капсул</h1><li><span class="question__text">Когда доставка?</span></li>'
    raise HTTPError("fake-secret", 403, "", {}, None)


class MarketplaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def test_ozon_prices_and_identity(self):
        r = mp.parse_card(OZ_PAGE, mp.OZ, SKU, SPEC, OFFER, 2)
        self.assertEqual([r[k] for k in ("Цена", "Цена по условию", "Условие", "Регион", "Вопросов", "Отзывов",
                                           "Рейтинг", "Позиция")], [1459, 1415, "С банками", "Москва", 7, 319, 4.8, 2])
        for page in [OZ_PAGE.replace("№30", "№60"), OZ_PAGE.replace("152369555", "2222222"),
                     OZ_PAGE.replace(NAME, "Хепиклим форте 600 мг 30 капсул"), "<title>captcha</title>"]:
            with self.assertRaises(ValueError):
                mp.parse_card(page, mp.OZ, SKU, SPEC, OFFER, None)
        page = OZ_PAGE.replace("В корзину", "Нет в наличии")
        r = mp.parse_card(page, mp.OZ, SKU, SPEC, OFFER, 2)
        self.assertIsNone(r["Цена"])
        self.assertIsNone(r["Цена по условию"])

    def test_wb_conditions_and_sku(self):
        r = mp.parse_card(WB_PAGE, mp.WB, SKU, SPEC, WB, 1)
        self.assertEqual((r["Цена"], r["Цена по условию"], r["Скидка"], r["Продавец"]), (1200,1100,0.2,"Магазин Б"))
        self.assertEqual(r["Регион"], "Не подтверждён")
        for sku, title in zip(list(mp.QUERIES)[1:], ["Тестостерон Инстиго для него, 30 капсул",
                    "Instigo для неё, капсулы 675 мг, 30 штук", "Амула Про 30 саше по 5 г"]):
            self.assertTrue(mp.matches(title, sku, CATALOG["products"][sku]))
        self.assertFalse(mp.matches("Инстиго для него 30 капсул", "instigo-women-675-30", CATALOG["products"]["instigo-women-675-30"]))

    def test_restricted_targets_and_parameters(self):
        for url in [WB, OFFER, mp.search_url(mp.OZ, SKU), mp.extra_url(mp.WB, WB, "Вопросы")]:
            with patch.object(agent, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(b"ok")
                self.assertEqual(agent.zenrows_html(url, "test-secret"), "ok")
                params = parse_qs(urlsplit(opener.return_value.open.call_args.args[0].full_url).query)
                self.assertEqual(params["mode"], ["auto"])
                self.assertNotIn("wait", params)
                self.assertNotIn("js_render", params)
                self.assertNotIn("premium_proxy", params)
                self.assertEqual(params["url"], [url])
        for url in ["https://www.ozon.ru.evil.org/product/123456/", OFFER + "?a=1", WB + "/../../", "https://127.0.0.1/"]:
            with self.assertRaises(ValueError):
                agent.zenrows_html(url, "test-secret")
        with self.assertRaises(ValueError):
            mp.validate_links({"Wildberries|" + SKU: ["https://example.org"]})

    def test_limits_and_auth_failure(self):
        calls = []
        def fail(url):
            calls.append(url)
            raise HTTPError("private-secret", 401, "private-secret", {}, None)
        for limit in [1, 25]:
            calls.clear()
            report = mp.collect(CATALOG, self.directory, fail, limit)
            self.assertLessEqual(len(calls), min(limit,2))
            self.assertEqual(len(calls),sum(row[4] for row in report[mp.LOG]))
            self.assertNotIn("private-secret", str(report))
            self.assertFalse(report[mp.MAIN])

    @staticmethod
    def denied(url):
        data = {"code": "RESP001", "detail": "url=https://api.zenrows.com/?apikey=secret-value"}
        raise HTTPError("secret-value", 422, "secret-value", {}, io.BytesIO(json.dumps(data).encode()))

    def test_auto_then_explicit_render_recovery_and_budget(self):
        for limit in [1, 4]:
            report = mp.collect(CATALOG, self.directory, self.denied, limit=limit, sites=(mp.OZ,),
                                probe=(SKU, mp.OZ), fallback=fake)
            self.assertNotIn("secret-value", str(report))
            self.assertIn("RESP001", str(report[mp.LOG]))
            count = sum(row[4] for row in report[mp.LOG])
            self.assertLessEqual(count, limit)
            if limit == 1:
                self.assertEqual(report[mp.MAIN], [])
            else:
                self.assertEqual(report[mp.MAIN][0][5], 1459)
                self.assertEqual(len(report[mp.TEXTS]), 1)
                self.assertEqual(count, 3)
        self.assertFalse((self.directory / "marketplaces.sqlite3").exists())
        with patch.object(agent, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b"ok")
            agent.zenrows_html(OFFER, "secret", render=True)
            params = parse_qs(urlsplit(opener.return_value.open.call_args.args[0].full_url).query)
            self.assertNotIn("mode", params)
            self.assertNotIn("wait", params)
            self.assertEqual(params["js_render"], ["true"])
            self.assertEqual(params["premium_proxy"], ["true"])

    def test_independent_reviews_when_price_is_unavailable(self):
        for title, expected in [(NAME, 1), (NAME.replace("30", "60"), 0)]:
            def pages(url):
                if url == OFFER + "reviews/":
                    return "<h1>Отзывы " + title + "</h1>" + REVIEWS
                return self.denied(url)
            report = mp.collect(CATALOG, self.directory, pages, limit=4, sites=(mp.OZ,),
                                probe=(SKU, mp.OZ), fallback=pages)
            self.assertEqual(len(report[mp.TEXTS]), expected)
            self.assertFalse(report[mp.MAIN])
            self.assertIn("Отзывы", str(report[mp.LOG]))

    def test_public_page_after_422_and_embedded_review(self):
        def public(url):
            if url == OFFER:
                return OZ_PAGE + REVIEWS
            return self.denied(url)
        report = mp.collect(CATALOG, self.directory, self.denied, limit=4, sites=(mp.OZ,),
                            probe=(SKU, mp.OZ), fallback=self.denied, direct=public)
        self.assertEqual(len(report[mp.MAIN]), 1)
        self.assertEqual(len(report[mp.TEXTS]), 1)
        self.assertEqual(report[mp.TEXTS][0][-1], OFFER)
        self.assertEqual(sum(r[4] for r in report[mp.LOG]), 4)
        self.assertNotIn("secret-value", str(report))

    def test_persistent_422_and_forbidden_domain(self):
        def blocked(url):
            raise HTTPError("secret", 400, "", {}, io.BytesIO(b'{"code":"REQS001"}'))
        with patch("marketplace.time.monotonic", return_value=0):
            report = mp.collect(CATALOG, self.directory, self.denied, limit=13,
                                fallback=self.denied, direct=self.denied)
        self.assertLessEqual(sum(row[4] for row in report[mp.LOG]), 13)
        self.assertFalse(report[mp.MAIN] or report[mp.TEXTS])
        self.assertIn("RESP001", str(report[mp.LOG]))
        with patch("agent.fetch_html") as direct, patch("agent.zenrows_html") as retry:
            mp.collect(CATALOG, self.directory, blocked, sites=(mp.OZ,), probe=(SKU, mp.OZ),
                       fallback=retry, direct=direct)
            direct.assert_not_called()
            retry.assert_not_called()

    def test_quick_check_in_streamlit(self):
        def provider(url, key, *, render=False):
            if not render:
                return self.denied(url)
            return fake(url)
        with patch.dict(os.environ, {"PHARMA_DATA_DIR": str(self.directory), "ZENROWS_API_KEY": "test-key"}), \
                patch.object(agent, "zenrows_html", side_effect=provider) as send, patch.object(agent, "fetch_html") as direct:
            app = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=30).run()
            next(b for b in app.button if b.label == "Проверить цену и отзывы").click().run()
            self.assertFalse(app.exception, list(app.exception))
            self.assertTrue(any("Текстов отзывов — 1" in m.value for m in app.markdown))
            self.assertEqual(send.call_count, 3)
            app.run()
            self.assertEqual(send.call_count, 3)
            self.assertFalse(list(self.directory.glob("prices_*")))
            direct.assert_not_called()

    def test_luna_question_class_and_cache(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        body = {"status":"completed","output":[{"type":"message","content":[{"type":"output_text",
                "text":json.dumps({"items":[{"id":"0","labels":[{"code":"contents","quote":""}]}]})}]}]}
        with patch.dict(os.environ, {"OPENAI_API_KEY":"test-secret"}), patch("research_ai.urlopen") as post:
            post.return_value = io.BytesIO(json.dumps(body).encode())
            ai = Luna(conn)
            classified = ai.classify("question", {"q":"Состав? user@example.com"})
            self.assertEqual(classified["q"][0]["code"], "contents")
            self.assertNotIn("user@example.com", json.loads(post.call_args.args[0].data)["input"])
            self.assertEqual(Luna(conn, disabled=True).classify("question", {"q":"Состав?"}), classified)
            post.assert_called_once()

    def test_e2e_report_and_filters(self):
        for _ in range(2):
            report = mp.collect(CATALOG, self.directory, fake)
        self.assertEqual(len(report[mp.MAIN]), 2)
        self.assertEqual(len(report[mp.HISTORY]), 4)
        self.assertEqual(len(report[mp.TEXTS]), 4, report[mp.TEXTS])
        self.assertNotIn("Чужой вопрос", str(report))
        self.assertNotIn("Нельзя брать", str(report))
        self.assertNotIn("test@example.com", str(report))
        self.assertEqual(sorted(r[15] for r in report[mp.MAIN]), [1,2])
        day = date.today()
        overview, _ = agent.summarize(CATALOG, [], [], day)
        path = self.directory / "prices_pilot.xlsx"
        agent.write_report(path, CATALOG, [], [], overview, [], "", day, markets=report)
        book = load_workbook(path)
        frames = {}
        for name in mp.HEADERS:
            header, *rows = book[name].values
            frames[name] = pd.DataFrame(rows, columns=header)
        book.close()
        payload = dashboard_summary.build_payload("test", [SKU], "Москва", frames)
        self.assertIn("маркетплейсы", payload)
        self.assertNotIn("Какой срок годности", payload)
        self.assertNotIn("https:", payload)
        with patch.dict(os.environ, {"PHARMA_DATA_DIR": str(self.directory), "ZENROWS_API_KEY": "test-key"}):
            app = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=30).run()
            self.assertFalse(app.exception, list(app.exception))
            tab = next(t for t in app.tabs if t.label == "Маркетплейсы")
            self.assertEqual(tab.metric[0].value, "2")
            tab.multiselect[0].set_value(["Wildberries"]).run()
            self.assertFalse(app.exception, list(app.exception))
            tab = next(t for t in app.tabs if t.label == "Маркетплейсы")
            self.assertEqual(tab.metric[0].value, "1")
            tab.radio[0].set_value("Скидка").run()
            self.assertFalse(app.exception, list(app.exception))

    def test_controls_keep_credentials_separate(self):
        def run(command, **kw):
            Path(command[command.index("--output")+1]).write_bytes(b"ok")
            return subprocess.CompletedProcess(command, 0)
        with patch.dict(os.environ, {"ZENROWS_API_KEY": "test-key"}), patch("dashboard_collection.subprocess.run", side_effect=run) as fake_run:
            dashboard_collection.run_collection(self.directory, markets=["Ozon"], market_limit=12, market_texts=False)
            cmd = fake_run.call_args.args[0]
            self.assertIn("--market-prices-only", cmd)
            self.assertIn("--skip-pharmacy-zenrows", cmd)
            self.assertNotIn("test-key", str(cmd))
            self.assertEqual(fake_run.call_args.kwargs["env"]["ZENROWS_API_KEY"], "test-key")

    def test_ozon_ingredient_amount_and_review_header(self):
        title = "Хепиклим Форте, изофлавоны сои 80 мг, магний, капсулы 30 шт"
        self.assertTrue(mp.matches(title, SKU, SPEC))
        for bad in [title + " 600 мг", title.replace("30 шт", "60 шт"), title.replace("изофлавоны сои", "")]:
            self.assertFalse(mp.matches(bad, SKU, SPEC))
        page = (f'<p>Москва</p><a href="{OFFER}">{title}</a>1 415 ₽ С банками 1 459 ₽ С другими банками '
                f'48 ₽ за 1 шт В корзину <h2>Краткие характеристики</h2><h1>Отзывы о товаре 407 {title}</h1>' + REVIEWS)
        def provider(url):
            if url.endswith("/reviews/"):
                return page
            return self.denied(url)
        result = mp.collect(CATALOG, self.directory, provider, probe=(SKU, mp.OZ), fallback=provider)
        self.assertEqual(result[mp.MAIN][0][5:7], [1459, 1415])
        self.assertEqual(len(result[mp.TEXTS]), 1)
        self.assertIn("цена со страницы отзывов", str(result[mp.LOG]))
        saved = mp.saved_reviews(page, SKU, SPEC, OFFER)
        self.assertEqual(saved[mp.MAIN][0][5:7], [1459, 1415])
        self.assertEqual(saved[mp.TEXTS], result[mp.TEXTS])
        self.assertEqual(saved[mp.LOG][0][4], 0)
        self.assertFalse((self.directory / "marketplaces.sqlite3").exists())
        with self.assertRaises(ValueError):
            mp.saved_reviews(page.replace("152369555", "152369556"), SKU, SPEC, OFFER)
        no_price = page.replace("1 415 ₽ С банками 1 459 ₽ С другими банками", "").replace(
            "Хорошая упаковка", "Купил за 999 ₽ С другими банками В корзину")
        self.assertFalse(mp.saved_reviews(no_price, SKU, SPEC, OFFER)[mp.MAIN])
        self.assertFalse(mp.saved_reviews(page.replace("шт: 30", "шт: 60"), SKU, SPEC, OFFER)[mp.TEXTS])

    def test_guest_cookie_redirect_guard(self):
        from urllib.request import Request, HTTPCookieProcessor
        handler = agent.MarketRedirect()
        for bad in ["https://example.org/product/152369555/", OFFER.replace("https:", "http:"),
                    OFFER.replace("152369555", "152369556"), OFFER + "reviews/", "https://www.ozon.ru/login"]:
            self.assertIsNone(handler.redirect_request(Request(OFFER), None, 307, "", {}, bad))
        target = "https://www.ozon.ru/product/152369555/?ref=listing"
        self.assertEqual(handler.redirect_request(Request(OFFER), None, 307, "", {}, target).full_url, target)
        with patch.object(agent, "build_opener") as opener:
            data = io.BytesIO(b"ok")
            data.url = target
            opener.return_value.open.return_value = data
            self.assertEqual(agent.fetch_html(OFFER), "ok")
            self.assertTrue(any(isinstance(h, HTTPCookieProcessor) for h in opener.call_args.args))

    def test_regional_routing_on_ozon_retry_only(self):
        for url, render, country in [(OFFER, False, ["ru"]), (OFFER, True, None), (WB, True, ["ru"])]:
            with patch.object(agent, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(b"ok")
                agent.zenrows_html(url, "key", render=render)
                query = parse_qs(urlsplit(opener.return_value.open.call_args.args[0].full_url).query)
                self.assertEqual(query.get("proxy_country"), country)

    def test_import_ui_without_zenrows(self):
        page = (f'<a href="{OFFER}">{NAME}</a>1 459 ₽ С другими банками В корзину '
                f'<h2>Краткие характеристики</h2><h1>Отзывы о товаре {NAME}</h1>' + REVIEWS)
        uploaded = io.BytesIO(page.encode())
        uploaded.size = len(uploaded.getvalue())
        with patch.dict(os.environ, {"PHARMA_DATA_DIR": str(self.directory), "ZENROWS_API_KEY": ""}), \
                patch("streamlit.file_uploader", return_value=uploaded), patch.object(agent, "zenrows_html") as send:
            app = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=30).run()
            self.assertFalse(app.exception, list(app.exception))
            self.assertTrue(any("Скачать данные из файла" in b.label for b in app.get("download_button")))
            send.assert_not_called()
            self.assertFalse((self.directory / "marketplaces.sqlite3").exists())
