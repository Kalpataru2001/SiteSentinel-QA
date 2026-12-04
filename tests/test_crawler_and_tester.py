"""Tests for Stage 1 crawler and Stage 2 testing engine against live demo_site."""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.async_api import async_playwright

from app.crawler import crawl_site, is_valid_http_url, normalize_url, should_crawl_link
from app.tester import merge_failed_checks_into_issues, run_testing_engine
from demo_site.server import demo_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def demo_server_url():
    port = _find_free_port()
    config = uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    yield url
    server.should_exit = True


def test_url_helpers():
    assert normalize_url("HTTP://127.0.0.1:8001/about/#team") == "http://127.0.0.1:8001/about"
    assert normalize_url("http://127.0.0.1:8001") == "http://127.0.0.1:8001/"
    assert is_valid_http_url("https://example.com")
    assert not is_valid_http_url("ftp://example.com")
    assert not is_valid_http_url("not-a-url")
    assert should_crawl_link("/about", "http://127.0.0.1:8001/about", "http://127.0.0.1:8001/")
    assert not should_crawl_link("#section", "http://127.0.0.1:8001/#section", "http://127.0.0.1:8001/")
    assert not should_crawl_link("https://other.com", "https://other.com/", "http://127.0.0.1:8001/")


@pytest.mark.asyncio
async def test_crawl_and_test_demo_site(tmp_path: Path, demo_server_url: str):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            pages = await crawl_site(browser, demo_server_url, tmp_path, max_pages=8, max_depth=2)
            urls = {pg.url for pg in pages}
            assert f"{demo_server_url}/" in urls
            assert f"{demo_server_url}/services" in urls
            assert f"{demo_server_url}/about" in urls
            assert f"{demo_server_url}/contact" in urls
            assert len(pages) == 5 or len(pages) == 4  # /pricing-legacy is 404 if crawled from /services

            # Verify 3 viewport screenshots captured on home & about
            home = next(pg for pg in pages if pg.url == f"{demo_server_url}/")
            assert set(home.screenshots.keys()) == {"1440x900", "768x1024", "375x812"}
            for rel in home.screenshots.values():
                assert (tmp_path / rel).exists()

            checks = await run_testing_engine(browser, pages, tmp_path, allow_form_submission=True)
            issues = merge_failed_checks_into_issues(checks)
            titles = " | ".join(i.title.lower() for i in issues)

            # Verify all intentional demo bugs are detected
            assert "broken or missing image" in titles
            assert "alt attribute" in titles
            assert "dead or unresponsive button" in titles
            assert "console" in titles
            assert "overflow" in titles
            assert "overlapping" in titles
            assert "broken link" in titles or "failed to load" in titles
            assert "form submission failed" in titles

            # Verify clean /about page has ZERO failed checks!
            about_url = f"{demo_server_url}/about"
            about_fails = [c for c in checks if c.page_url == about_url and c.status == "fail"]
            assert about_fails == [], f"Unexpected failures on clean /about page: {about_fails}"
        finally:
            await browser.close()
