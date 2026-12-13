"""Offline UI regression test. Requires Playwright and its Chromium browser."""
import os
import tempfile
import threading
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from playwright.sync_api import expect, sync_playwright

from web_app import Dashboard, DashboardServer, SmartStreamReader, TaiwanCCTVFetcher, TrafficDatabase


SOURCE = "https://trafficvideo.tainan.gov.tw/7e8d489e"
KEY = sha256(SOURCE.encode()).hexdigest()


def exercise(page, server):
    requests = []
    pixels = np.zeros((48, 64, 3), dtype=np.uint8)
    jpeg = cv2.imencode(".jpg", pixels)[1].tobytes()

    def intercept(route):
        if route.request.url.startswith((server.origin + "/", "blob:" + server.origin + "/")):
            route.continue_()
            return
        requests.append(route.request)
        if len(requests) == 1:
            route.abort()
        else:
            # A single still must never be interpreted as a healthy stream.
            route.fulfill(content_type="image/jpeg", body=jpeg, headers={"Cache-Control": "no-store"})

    page.route("**/*", intercept)
    response = page.goto(server.origin)
    assert f"img-src 'self' blob: {SOURCE};" in response.headers["content-security-policy"]
    camera = page.locator("#camera")
    button = page.locator("#direct-toggle")
    frame = page.locator("#direct-frame")
    camera.select_option(value=KEY)
    page.locator("#preview").click()
    expect(button).to_be_visible()
    expect(page.locator("#direct-preview")).to_contain_text("影格時間無法驗證")
    assert not requests
    button.click()
    expect(page.locator("#direct-status")).to_contain_text("重試")
    assert frame.get_attribute("src") is None
    button.click()
    expect(frame).to_be_visible()
    assert server.dashboard.status()["age"] is None
    assert server.dashboard.status()["stream"] != "connected"
    expect(page.locator("#frame")).to_be_hidden()
    another = camera.locator("option").evaluate_all(
        "(options, key) => options.find(o => o.value && o.value !== key).value", KEY
    )
    camera.select_option(value=another)
    page.locator("#preview").click()
    expect(button).to_be_hidden()
    assert frame.get_attribute("src") is None
    assert server.dashboard.status()["direct_preview"] is None
    camera.select_option(value=KEY)
    page.locator("#preview").click()
    expect(button).to_be_visible()
    assert len(requests) == 2
    button.click()
    expect(frame).to_be_visible()
    server.dashboard.reader._set_frame(pixels)
    expect(page.locator("#frame")).to_be_visible()
    expect(button).to_be_hidden()
    assert frame.get_attribute("src") is None
    # Browsers may reuse the same still within a document.
    assert len(requests) in (2, 3)
    for request in requests:
        assert request.url == SOURCE
        assert not {"authorization", "cookie", "referer"}.intersection(request.all_headers())


def main():
    with tempfile.TemporaryDirectory() as folder, patch.object(SmartStreamReader, "start"):
        fetcher = TaiwanCCTVFetcher(str(Path(folder) / "taiwan_cctv_cache.json"))
        dashboard = Dashboard(fetcher, TrafficDatabase(str(Path(folder) / "data.db")), "")
        with DashboardServer(0, dashboard) as server, sync_playwright() as playwright:
            threaded = threading.Thread(target=server.serve_forever, daemon=True)
            threaded.start()
            try:
                browser = playwright.chromium.launch(executable_path=os.getenv("TEST_CHROMIUM"))
                exercise(browser.new_page(), server)
                browser.close()
            finally:
                server.shutdown()
                threaded.join()
                dashboard.close()


if __name__ == "__main__":
    main()
