import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import pandas as pd
from openpyxl import load_workbook
from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agent
import market_research
import uteka
from dashboard_summary import build_payload


class UtekaTests(unittest.TestCase):
    def setUp(self):
        self.catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8"))
        self.cards = [c for c in self.catalog["cards"] if c["source"] == "Ютека"]
        self.card = self.cards[0]
        self.spec = self.catalog["products"][self.card["sku"]]
        self.url = self.card["url"]
        self.day = date(2026, 12, 8)
        self.heading = "Галавит, 100 мг, суппозитории ректальные, 10 шт."
        self.html = f"""<title>Купить в Москве</title><link rel="canonical" href="{self.url}">
        <h1>Купить {self.heading}</h1><span>4.5</span><a>9 отзывов</a>
        <div>Средняя цена в аптеках</div><b>1  899  ₽</b>
        <div>В наличии в</div><span>3 100 аптеках</span>
        <div>Цена от</div><b>1  500,50 ₽</b>
        <h2>Оплата и способы получения</h2><p>из 12 аптек</p><p>Цена от 10 ₽</p>
        <h2>Цены в аптеках на Галавит</h2>
        <div>Сеть 1</div><div>от 1 555 ₽</div><span>4.9</span>
        <div>Сеть 2</div><div>1 600 ₽</div><span>4.7</span>
        <h2>Цены Галавит и наличие в аптеках в Москве</h2>
        <h2>Отзывы</h2><p>16 сентября 2025 10:42</p><a href="{self.url}">{self.heading} от 1 500 ₽</a>
        <p>Удобная упаковка</p><button>Ответить</button>
        <p>17 сентября 2025 11:10</p><a href="/product/galavit-9207/">Другая форма</a>
        <p>Чужой отзыв</p><button>Ответить</button>"""

    def collect(self, page):
        with patch.object(agent, "fetch_html", return_value=page), patch.dict(os.environ, {"ZENROWS_API_KEY": ""}):
            return agent.collect(dict(self.catalog, cards=[self.card]))[0]

    def test_catalogue(self):
        self.assertEqual(len(self.cards), 5)
        for card in self.cards:
            spec = self.catalog["products"][card["sku"]]
            dose = "" if spec["form"] == "капсулы" else spec["dose"] + ", "
            heading = f'{spec["brand"]}, {dose}{spec["form"]}, {spec["pack"]} шт.'
            page = self.html.replace(self.url, card["url"]).replace(self.heading, heading)
            self.assertEqual(uteka.extract(page, card, spec, "Москва")[0], 150050)
            if not dose:
                with self.assertRaises(ValueError):
                    uteka.extract(page.replace("капсулы", "капсулы 123 мг"), card, spec, "Москва")

    def test_zenrows_and_sku_specific_reviews(self):
        catalog = dict(self.catalog, cards=[self.card])
        pages = {}
        with patch.dict(os.environ, {"ZENROWS_API_KEY": "test-key"}), \
                patch.object(agent, "fetch_html", side_effect=HTTPError(self.url, 403, "", {}, None)), \
                patch.object(agent, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(self.html.encode())
            row, = agent.collect(catalog, pages)
            opener.return_value.open.assert_called_once()
        self.assertEqual((row["kind"], row["channel"], row["kopecks"]), ("from", "zenrows", 150050))
        self.assertEqual(row["uteka"], {"average": 189900, "pharmacies": 3100, "rating": 4.5, "reviews": 9,
                                        "networks": [{"name": "Сеть 1", "kind": "От", "kopecks": 155500},
                                                     {"name": "Сеть 2", "kind": "Цена", "kopecks": 160000}]})
        reviews, *_ = market_research.read_retail_cards(catalog, pages, self.day, 10, None)
        self.assertEqual([r["body"] for r in reviews.values()], ["Удобная упаковка"])
        self.assertNotIn("test-key", str(row))
        with self.assertRaises(ValueError):
            agent.zenrows_html("https://uteka.ru.evil.example/product/galavit-297445/", "fake")

    def test_shared_review_link_uses_caption_and_rejects_untracked_packs(self):
        path = "/lekarstvennye-sredstva/immunitet/galavit/reviews/"
        page = self.html.replace(f'<a href="{self.url}">{self.heading}',
                                 f'<a href="{path}"><b>Галавит</b> 100 мг, суппозитории ректальные, 10 шт.')
        page += f"""<div>11 ноября 2026 12:05</div>
            <a href="{path}">Галавит 100 мг, суппозитории ректальные, 15 шт.</a>
            <div>Лишняя упаковка</div><a>Ответить</a>
            <div>12 ноября 2026 11:10</div>
            <a href="https://example.org/reviews/">{self.heading}</a>
            <div>Посторонняя ссылка</div><a>Ответить</a>"""
        rows, *_ = market_research.read_retail_cards(self.catalog, {self.url: page}, self.day, 40, None)
        self.assertEqual([(r["sku"], r["body"]) for r in rows.values()],
                         [(self.card["sku"], "Удобная упаковка")])

    def test_mixed_instigo_previews_assigned_once_by_variant(self):
        men, women = [c for c in self.cards if c["sku"].startswith("instigo")]
        path = "https://uteka.ru/vitaminy/vitaminy-bad/instigo-dlya-nee/reviews/"
        preview = f"""<h2>Отзывы</h2><p>24 апреля 2026 23:33</p><p>5</p>
            <a href="{path}">Инстиго для нее капсулы, 30 шт. от 1 136 ₽</a>
            <p>Удобная упаковка</p><a>Ответить</a>
            <p>16 июля 2026 00:44</p><p>5</p>
            <a href="{path}">Инстиго для него капсулы, 30 шт. от 1 513 ₽</a>
            <span>Достоинства:</span> <span>Цена</span><a>Ответить</a>"""
        pages = {c["url"]: "<title>Купить в Москве</title><h1>" +
                 self.catalog["products"][c["sku"]]["brand"] + ", капсулы, 30 шт.</h1>" + preview
                 for c in (men, women)}
        for selected in (pages, {women["url"]: pages[women["url"]]}):
            reviews, *_ = market_research.read_retail_cards(self.catalog, selected, self.day, 40, None)
            self.assertEqual(len(reviews), 2)
            self.assertEqual({r["sku"]: r["body"] for r in reviews.values()},
                             {men["sku"]: "Достоинства: Цена", women["sku"]: "Удобная упаковка"})
            self.assertTrue(all(r["url"] in selected for r in reviews.values()))

    def test_invalid_missing_and_out_of_stock(self):
        for page in [self.html.replace("Москве", "Казани"), self.html.replace("100 мг", "50 мг"),
                     self.html.replace("10 шт.", "20 шт."), self.html.replace("297445", "9207"),
                     '<title>DDoS-Guard</title>', self.html.replace("Цена от", "").replace("В наличии в", "")]:
            row = self.collect(page)
            self.assertEqual(row["state"], "error")
            self.assertIsNone(row["kopecks"])
        empty = self.collect(self.html.replace("В наличии в", "Нет в наличии").replace("Цена от", ""))
        self.assertEqual((empty["state"], empty["uteka"]["pharmacies"]), ("out_of_stock", 0))
        self.assertIsNone(empty["kopecks"])
        partial = self.collect(self.html.replace("В наличии в", ""))
        self.assertIsNone(partial["uteka"]["pharmacies"])
        self.assertEqual(partial["kopecks"], 150050)

    def test_sqlite_excel_dashboard_and_ai(self):
        first = dict(self.collect(self.html), observed_at="2026-12-06T09:00:00+00:00", channel="zenrows")
        failed = dict(self.collect("<title>DDoS-Guard</title>"), observed_at="2026-12-07T09:00:00+00:00")
        current = [dict(self.collect(self.html.replace("3 100", "3 145").replace("500,50", "400,50")),
                        observed_at="2026-12-08T09:00:00+00:00")]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"PHARMA_DATA_DIR": tmp}):
            db = Path(tmp) / "prices.sqlite3"
            legacy = dict(first, channel="feed", seller="Сеть", observed_at="2026-12-05T09:00:00+00:00")
            legacy.pop("uteka")
            agent.save_run(db, "0", [legacy])
            with sqlite3.connect(db) as con:
                con.execute("DROP TABLE uteka_metrics")
            agent.save_run(db, "1", [first])
            agent.save_run(db, "2", [failed])
            history = agent.save_run(db, "3", current)
            self.assertEqual(len(history), 4)
            overview, changes = agent.summarize(self.catalog, current, history, self.day)
            self.assertEqual(overview[0]["offers"], 0)
            path = Path(tmp) / "prices_test.xlsx"
            setup = market_research.prepare_visibility(ROOT / "research_config.json", self.catalog, self.day,
                                                       None, None, agent.datetime.now(agent.MSK))
            research = market_research.run_research(self.catalog, {self.url: self.html.replace('<a href="' + self.url, '<a href="/galavit/reviews/')},
                                                    Path(tmp) / "research.sqlite3",
                                                    self.day, True, setup, None)
            agent.write_report(path, self.catalog, current, history, overview, changes, "", self.day, research)
            book = load_workbook(path)
            header, *rows = book["Аптечное покрытие"].values
            self.assertEqual(book["История покрытия"].max_row, 3)
            self.assertEqual(book["Цены сетей Ютека"].max_row, 3)
            book.close()
            frames = {"Аптечное покрытие": pd.DataFrame(rows, columns=header)}
            payload = json.loads(build_payload("test", [], "Москва", frames))
            record = payload["ютека"][0]
            self.assertEqual((record["Изменение аптек"], record["Изменение цены от"]), (45, -100))
            self.assertNotIn("Карточка", record)
            app = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=30).run()
            self.assertFalse(app.exception, list(app.exception))
            tabs = {t.label: t for t in app.tabs}
            self.assertEqual(tabs["Аптечное покрытие"].dataframe[0].value["Аптек в наличии"].iloc[0], 3145)
            self.assertIn("Ютека", tabs["Отзывы"].multiselect[0].options)
            ratings = tabs["Отзывы"].dataframe[1].value
            self.assertEqual(ratings["Текстов в отчёте"].iloc[0], 1)
            self.assertEqual(ratings["Отзывов на сайте"].iloc[0], 9)
            self.assertEqual(tabs["Цены"].dataframe[0].value["Тип цены"].iloc[0], "От")
            app.sidebar.multiselect[0].set_value(["amulapro-powder-5g-30"]).run()
            self.assertFalse(app.exception, list(app.exception))
