"""The browser layer against a REAL headless Chromium on local pages. No website is contacted and no real profile is used."""
from pathlib import Path

import pytest

from actions import browser_control as bc

pw = pytest.importorskip("playwright.async_api")

LOGIN = '<title>Sign in</title><form><input type="password"></form><p>Please sign in</p>'
CAPTCHA = '<title>Check</title><p>Verify you are human</p><div class="g-recaptcha"></div>'
NORMAL = '''<title>Shop</title><h1>Shop</h1><a href="about:blank">Help page</a><button onclick="document.title='clicked'">Add to basket</button>
<input type="file" id="f"><input placeholder="Search products" id="q">
<a id="dl" href="data:text/plain;base64,aGVsbG8=" download="note.txt">Get file</a>
<script>setTimeout(()=>{const p=document.createElement('p');p.textContent='Results are ready';document.body.append(p)},300)</script>'''


@pytest.fixture(scope="module")
def session():
    s = bc._BrowserSession("chrome")
    s.start()

    async def launch():
        browser = await s._pw.chromium.launch(headless=True)
        s._context = await browser.new_context(accept_downloads=True)
        s._page = await s._context.new_page()
        s._browser = browser
    try:
        s.run(launch(), timeout=40)
    except Exception as e:
        pytest.skip(f"headless Chromium not available: {e}")
    yield s

    async def stop():
        await s._browser.close()
        await s._pw.stop()
    s.run(stop(), timeout=20)


def show(session, html, tmp_path, name="p.html"):
    f = tmp_path / name
    f.write_text(html, encoding="utf-8")
    assert session.run(session.go_to(f.as_uri())).startswith("Opened")


def test_login_page_hands_over_to_the_person(session, tmp_path):
    show(session, LOGIN, tmp_path)
    out = session.run(session.page_state())
    assert "LOGIN_REQUIRED" in out and "[ASK_USER]" in out


def test_captcha_hands_over_to_the_person(session, tmp_path):
    show(session, CAPTCHA, tmp_path)
    out = session.run(session.page_state())
    assert "CAPTCHA_REQUIRED" in out and "[ASK_USER]" in out


def test_ordinary_page_is_ready(session, tmp_path):
    show(session, NORMAL, tmp_path)
    assert "State: READY" in session.run(session.page_state())


def test_waits_for_the_thing_not_a_guessed_time(session, tmp_path):
    show(session, NORMAL, tmp_path)
    assert "Found on the page" in session.run(session.wait_for(text="Results are ready", timeout_ms=4000))
    assert "Not found" in session.run(session.wait_for(text="never appears", timeout_ms=300))


def test_semantic_click_really_changes_the_page(session, tmp_path):
    show(session, NORMAL, tmp_path)
    assert "button" in session.run(session.smart_click("Add to basket"))
    assert session.run(session._page.title()) == "clicked"


def test_tabs_list_and_switch(session, tmp_path):
    show(session, NORMAL, tmp_path)
    session.run(session.new_tab())
    assert session.run(session.tabs()).count("\n") >= 2
    assert "Shop" in session.run(session.switch_tab(match="p.html"))


def test_links_extracted(session, tmp_path):
    show(session, NORMAL, tmp_path)
    assert "Help page" in session.run(session.extract_links())


def test_download_is_checked_on_disk(session, tmp_path):
    show(session, NORMAL, tmp_path)
    out = session.run(session.download(selector="#dl", save_dir=str(tmp_path / "dl")), timeout=40)
    assert out.startswith("Downloaded and verified") and (tmp_path / "dl" / "note.txt").read_bytes() == b"hello"


def test_upload_is_checked_on_the_page_and_not_submitted(session, tmp_path):
    show(session, NORMAL, tmp_path)
    f = tmp_path / "up.txt"
    f.write_text("x", encoding="utf-8")
    assert "verified" in session.run(session.upload(str(f), "#f")) and "not been submitted" in session.run(session.upload(str(f), "#f"))
    assert "not found" in session.run(session.upload(str(tmp_path / "missing.txt"), "#f"))


def test_automation_flag_masking_is_gone():
    src = Path(bc.__file__).read_text(encoding="utf-8")
    assert "AutomationControlled" not in src
