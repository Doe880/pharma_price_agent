import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pandas as pd
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent
from dashboard_collection import run_collection
from dashboard_summary import build_payload


class ZenRowsTests(unittest.TestCase):
    def setUp(self):
        catalog = json.loads((agent.ROOT / "catalog.json").read_text(encoding="utf-8"))
        self.card = next(c for c in catalog["cards"] if c["source"] == "Здравсити" and c["sku"] == "hepiklim-forte-645-30")
        self.catalog = dict(catalog, cards=[self.card])
        self.url = self.card["url"]
        self.item = {"@type": "Product", "sku": self.card["id"], "name": "Хепиклим Форте капсулы 0,645г 30шт",
                     "offers": {"@type": "Offer", "url": self.url, "price": "1200.50",
                                "priceCurrency": "RUB", "availability": "https://schema.org/InStock"}}
        self.html = '<title>Купить в Москве</title><script type="application/ld+json">' + json.dumps(self.item) + '</script>'
        self.env = patch.dict(os.environ, {"ZENROWS_API_KEY": "test-key", "ZDRAVCITY_FEED_URL": ""})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_denial_recovers_html_for_research_and_reports(self):
        snapshots = {}
        with patch.object(agent, "fetch_html", side_effect=HTTPError(self.url, 403, "", {}, None)), \
                patch.object(agent, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(self.html.encode())
            rows = agent.collect(self.catalog, snapshots)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(urlsplit(request.full_url).hostname, "api.zenrows.com")
            self.assertEqual(parse_qs(urlsplit(request.full_url).query),
                             {"url": [self.url], "apikey": ["test-key"], "mode": ["auto"], "proxy_country": ["ru"]})
        self.assertEqual(snapshots, {self.url: self.html})
        self.assertEqual(rows[0]["kopecks"], 120050)
        self.assertEqual(rows[0]["channel"], "zenrows")
        self.assertEqual(rows[0]["error"], "")
        self.assertNotIn("test-key", str(rows))
        day = datetime.now(agent.MSK).date()
        overview, changes = agent.summarize(self.catalog, rows, [], day)
        self.assertEqual(overview[-1]["min_rub"], 1200.50)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.xlsx"
            agent.write_report(path, self.catalog, rows, rows, overview, changes, "", day)
            book = load_workbook(path)
            header, *values = book["Проверки"].values
            book.close()
            frame = pd.DataFrame(values, columns=header)
            payload = json.loads(build_payload("test", [], "Москва", {"Проверки": frame}))
            self.assertEqual(payload["цены"]["предложения"][0]["Канал"], "ZenRows")

    def test_no_call_for_other_pharmacy_success_or_missing_key(self):
        other = dict(self.card, source="Apteka.ru")
        with patch.object(agent, "zenrows_html") as get, patch.object(agent, "fetch_html", return_value=self.html) as direct:
            agent.collect(self.catalog)
            direct.side_effect = HTTPError(self.url, 403, "", {}, None)
            agent.collect(dict(self.catalog, cards=[other]))
            with patch.dict(os.environ, {"ZENROWS_API_KEY": ""}):
                agent.collect(self.catalog)
            get.assert_not_called()

    def test_bad_city_rejected_and_csv_remains_available(self):
        snapshots = {}
        with patch.object(agent, "fetch_html", side_effect=HTTPError(self.url, 403, "", {}, None)), \
                patch.object(agent, "zenrows_html", return_value=self.html.replace("Москве", "Казани")):
            rows = agent.collect(self.catalog, snapshots)
        self.assertFalse(snapshots)
        self.assertTrue(rows[0]["error"].startswith("HTTP 403"))
        self.assertIsNone(rows[0]["kopecks"])
        csv_row = dict(rows[0], channel="partner", kopecks=12345, state="in_stock")
        self.assertEqual(agent.apply_feed(rows, [csv_row])[0]["kopecks"], 12345)

    def test_invalid_key_stops_retries_without_logging_secrets(self):
        denied = {"source": "Здравсити", "state": "error", "error": "HTTP 403", "url": self.url}
        rows = [denied.copy(), denied.copy()]
        with patch.object(agent, "zenrows_html", side_effect=HTTPError("test-key", 401, "test-key", {}, None)) as get:
            agent.recover_zenrows(self.catalog, rows, None)
        get.assert_called_once()
        self.assertIn("401", rows[0]["error"])
        self.assertNotIn("test-key", str(rows))

    def test_dashboard_switch_independent_of_ai(self):
        def fake_run(command, **kwargs):
            Path(command[command.index("--output") + 1]).write_bytes(b"report")
            return subprocess.CompletedProcess(command, 0)
        with tempfile.TemporaryDirectory() as tmp, patch("dashboard_collection.subprocess.run", side_effect=fake_run) as run:
            for enabled in (True, False):
                run_collection(tmp, use_api=False, include_internet=False, use_zenrows=enabled)
                self.assertIn("--no-ai", run.call_args.args[0])
                self.assertNotIn("test-key", str(run.call_args.args))
                self.assertEqual(run.call_args.kwargs["env"]["ZENROWS_API_KEY"], "test-key" if enabled else "")
