"""Regression tests: WooCommerce accuracy, variant alignment, resume, redirects, AI routing."""
import json
import threading
from unittest.mock import patch

import pytest

import config
from scraper import ai_processor, browser_manager, utils
from scraper.adapters.generic import GenericAdapter
from scraper.adapters.shopify import ShopifyAdapter
from scraper.adapters.woocommerce import WooCommerceAdapter
from scraper.cleaners import detect_currency, normalize_price
from scraper.engine import UniversalScrapingEngine
from scraper.exporter import export_to_csv
from scraper.job_store import JobStatusStore
from scraper.pagination import PaginationEngine
from scraper.parser import parse_product_data

WC = "scraper.adapters.woocommerce.fetch_json"


@pytest.fixture(autouse=True)
def isolated_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(config, "REQUEST_DELAY", 0)


# --- prices and currency ---------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("1.299,00 €", 1299), ("12,99 €", 12.99), ("$1,299.50", 1299.5), ("Rs. 1,23,456", 123456),
    ("1.234.567", 1234567), ("1\u00a0299,00 €", 1299), ("Rs.2,990", 2990), ("4397", 4397), ("n/a", None),
])
def test_normalize_price_separators(text, expected):
    assert normalize_price(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("5 dollars", ""), ("Special offers", ""), ("CA$10", "CAD"), ("A$10", "AUD"), ("$10", "USD"),
    ("Rs.4,397", "PKR"), ("RS4397", "PKR"), ("PKR 10", "PKR"), ("US$10", "USD"), ("USD10", "USD"),
])
def test_detect_currency(text, expected):
    assert detect_currency(text) == expected


# --- WooCommerce -----------------------------------------------------------

@pytest.mark.parametrize("raw,minor,expected", [("999", 2, 9.99), ("1999", 2, 19.99), ("5999", 0, 5999), ("50", 2, 0.5)])
def test_wc_price_uses_minor_unit(raw, minor, expected):
    parsed = WooCommerceAdapter().extract_product({
        "id": 1, "name": "Tom &amp; Co", "permalink": "https://shop.example/product/x",
        "prices": {"price": raw, "regular_price": raw, "currency_code": "XYZ", "currency_minor_unit": minor},
        "variations": [{"id": 5, "attributes": [{"name": "Size", "value": "M"}]}],
    })
    assert parsed["price"] == expected
    assert parsed["product_name"] == "Tom & Co"
    assert parsed["availability"] == ""
    variant = json.loads(parsed["variants"])[0]
    assert variant["variant_name"] == "M" and variant["variant_availability"] == ""


def test_wc_store_api_is_paginated():
    pages = {1: [{"id": i} for i in range(100)], 2: [{"id": i} for i in range(100, 130)]}
    with patch(WC, side_effect=lambda url, params=None: {"items": pages[params["page"]]}):
        assert len(WooCommerceAdapter().discover_products("https://shop.example/shop/")) == 130


def test_wc_category_url_only_returns_that_category():
    calls = []

    def fake(url, params=None):
        calls.append((url, params))
        if url.endswith("/categories"):
            return {"items": [{"id": 3, "slug": "men"}, {"id": 7, "slug": "shoes"}]}
        return {"items": [{"id": 1}]}

    with patch(WC, side_effect=fake):
        WooCommerceAdapter().discover_products("https://shop.example/product-category/men/shoes/page/2/")
    assert calls[-1][1]["category"] == 7


def test_wc_html_sale_price_beats_struck_out_price():
    html = """<h1 class="product_title">Bag</h1><p class="price">
      <del><span class="woocommerce-Price-amount">$50.00</span></del>
      <ins><span class="woocommerce-Price-amount">$35.00</span></ins></p>"""
    parsed = WooCommerceAdapter()._parse_wc_html(html, "https://shop.example/product/bag")
    assert (parsed["price"], parsed["original_price"], parsed["availability"]) == (35, 50, "")


def test_jsonld_price_specification():
    parsed = GenericAdapter()._parse_jsonld_product({"@type": "Product", "name": "A", "offers": [{
        "@type": "Offer", "priceSpecification": [
            {"price": "50.00", "priceCurrency": "GBP", "priceType": "https://schema.org/ListPrice"},
            {"price": "35.00", "priceCurrency": "GBP"}]}]}, "https://shop.example/product/a")
    assert (parsed["price"], parsed["currency"]) == (35, "GBP")


# --- Shopify ---------------------------------------------------------------

def _shopify(variants):
    raw = {"id": 1, "title": "T", "handle": "t", "vendor": None, "price_currency": "PKR", "variants": variants}
    return ShopifyAdapter()._parse_shopify_raw(raw, source_url="https://s.example/collections/all")


def test_shopify_never_borrows_another_variants_data():
    parsed = _shopify([
        {"id": 1, "sku": None, "price": "100", "compare_at_price": "900", "available": False},
        {"id": 2, "sku": "B", "price": "200", "compare_at_price": None, "available": True},
    ])
    assert (parsed["sku"], parsed["price"], parsed["original_price"]) == ("B", 200, "")
    assert json.loads(parsed["variants"])[0]["variant_sku"] == ""


def test_shopify_unknown_stock_is_left_empty():
    assert _shopify([{"id": 1, "sku": "A", "price": "100"}])["availability"] == ""


def test_legacy_parser_null_sku_and_collections():
    parsed = parse_product_data(
        {"id": 1, "handle": "red-kurta", "title": "Red", "tags": ["Summer Sale"],
         "variants": [{"sku": None, "price": "10", "available": True}]},
        {"summer-sale": "Summer Sale", "winter": "Winter"},
    )
    assert parsed["collection"] == "Summer Sale"


# --- pagination, export ----------------------------------------------------

def test_numeric_category_id_is_not_treated_as_a_page():
    engine = PaginationEngine()
    assert engine._try_path_pagination("https://x.example/category/123") is None
    assert engine._try_path_pagination("https://x.example/shop/page/2/").endswith("/shop/page/3")


def test_csv_formula_cells_are_neutralised(tmp_path):
    path = tmp_path / "o.csv"
    export_to_csv([{"title": "=HYPERLINK(1)", "description": "- Cotton", "price": -5}], path)
    text = path.read_text(encoding="utf-8-sig")
    assert "'=HYPERLINK(1)" in text and "- Cotton" in text and "'- Cotton" not in text


# --- redirects, browser ----------------------------------------------------

class _Resp:
    encoding = "utf-8"

    def __init__(self, status, body=b"", headers=None, url=""):
        self.status_code, self._body, self.headers, self.url = status, body, headers or {}, url

    def iter_content(self, chunk_size=1):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_redirect_to_internal_address_is_blocked():
    with patch.object(utils.socket, "gethostbyname", side_effect=lambda h: h if h[0].isdigit() else "93.184.216.34"), \
         patch.object(utils.requests, "get", return_value=_Resp(302, headers={"Location": "http://169.254.169.254/x"})) as get:
        assert utils.fetch_html("https://redirect-a.example/") is None
    assert get.call_count == 1


def test_relative_redirect_is_followed():
    replies = [_Resp(301, headers={"Location": "/new"}, url="https://redirect-b.example/old"), _Resp(200, b"<p>ok</p>")]
    with patch.object(utils.socket, "gethostbyname", return_value="93.184.216.34"), \
         patch.object(utils.requests, "get", side_effect=replies) as get:
        assert utils.fetch_html("https://redirect-b.example/old") == "<p>ok</p>"
    assert get.call_args_list[1].args[0] == "https://redirect-b.example/new"


def test_browser_refuses_internal_urls():
    with patch.object(browser_manager, "browser_session", side_effect=AssertionError("browser opened")):
        assert browser_manager.render_page("http://127.0.0.1/") is None
        assert browser_manager.extract_with_playwright("http://127.0.0.1/", lambda p: 1) is None


def test_each_thread_gets_its_own_browser_manager():
    seen = []
    threads = [threading.Thread(target=lambda: seen.append(browser_manager.get_manager())) for _ in range(2)]
    for t in threads:
        t.start()
        t.join()
    assert seen[0] is not seen[1]


# --- engine: resume, job log, published paths ------------------------------

class _FakeAdapter:
    name = "Fake"

    def __init__(self, stop_after=None):
        self.stop_after, self.extracted = stop_after, []

    def analyze_url(self, url, html=None):
        return {"page_type": "x"}

    def discover_products(self, url, **kwargs):
        self.stop_event = kwargs["stop_event"]
        return [{"id": str(i)} for i in range(1, 8)]

    def extract_product(self, item, **kwargs):
        self.extracted.append(item["id"])
        if len(self.extracted) == self.stop_after:
            self.stop_event.set()
        return {"product_id": item["id"], "product_name": "P", "price": 1}


def _run(adapter, **kwargs):
    with patch("scraper.engine.validate_safe_url", return_value=(True, "")), \
         patch("scraper.engine.fetch_html", return_value=""), \
         patch("scraper.engine.get_adapter", return_value=adapter):
        return UniversalScrapingEngine().scrape_url("https://fake.example/", request_delay=0, **kwargs)


def test_resume_continues_a_cancelled_run_in_a_new_job():
    assert _run(_FakeAdapter(stop_after=3), job_id="first")["cancelled"] is True
    second = _FakeAdapter()
    result = _run(second, job_id="second", resume=True)
    assert second.extracted == ["4", "5", "6", "7"]
    assert len(result["products"]) == 7


def test_job_log_and_paths_are_available_to_the_ui():
    result = _run(_FakeAdapter(), job_id="logjob")
    assert "Total items discovered: 7" in result["job_paths"]["logs"].read_text(encoding="utf-8")
    status = JobStatusStore.get("logjob")
    assert status["job_paths"] == result["job_paths"] and status["stats"]["scraped"] == 7


# --- AI routing ------------------------------------------------------------

class _AI:
    status_code = 200

    def json(self):
        return {"choices": [{"message": {"content": '{"title": "ok"}'}}]}


@pytest.mark.parametrize("key,model,host,sent", [
    ("sk-or-test", "openai/gpt-3.5-turbo", "openrouter.ai", "openai/gpt-3.5-turbo"),
    ("sk-or-test", "anthropic/claude-3-haiku", "openrouter.ai", "anthropic/claude-3-haiku"),
    ("sk-test", "openai/gpt-3.5-turbo", "api.openai.com", "gpt-3.5-turbo"),
])
def test_ai_key_goes_to_its_own_provider(key, model, host, sent):
    with patch.object(ai_processor.requests, "post", return_value=_AI()) as post:
        assert ai_processor.summarize_scraped_data_with_ai("x", api_key=key, model=model)["success"]
    assert host in post.call_args.args[0] and post.call_args.kwargs["json"]["model"] == sent


def test_openai_key_is_not_sent_for_non_openai_models():
    with patch.object(ai_processor.requests, "post") as post:
        res = ai_processor.summarize_scraped_data_with_ai("x", api_key="sk-test", model="anthropic/claude-3-haiku")
    assert not res["success"] and not post.called
