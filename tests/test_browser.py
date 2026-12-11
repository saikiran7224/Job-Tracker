"""core.browser launch / sign-in helpers and main.py's greenlet cleanup (no real browser started)."""
import asyncio
import subprocess

import pytest

import main
from core import browser


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ launch_context

class FakeContext:
    def __init__(self):
        self.pages, self.timeout = [], None

    def set_default_navigation_timeout(self, ms):
        self.timeout = ms

    async def new_page(self):
        return "page"


class FakeChromium:
    def __init__(self, fail_channels=(), fail_strict_bundled=False):
        self.fail_channels, self.fail_strict_bundled = set(fail_channels), fail_strict_bundled
        self.calls = []

    async def launch_persistent_context(self, **options):
        self.calls.append(options)
        channel = options.get("channel")
        if channel in self.fail_channels:
            raise RuntimeError(f"{channel} is not installed")
        if channel is None and self.fail_strict_bundled and "--no-sandbox" in options["ignore_default_args"]:
            raise RuntimeError("needs --no-sandbox")
        return FakeContext()


class FakePlaywright:
    def __init__(self, chromium):
        self.chromium = chromium


def test_launch_prefers_signed_chrome_without_automation_flags():
    chromium = FakeChromium()
    context, page = run(browser.launch_context(FakePlaywright(chromium)))
    (options,) = chromium.calls
    assert options["channel"] == "chrome"
    assert set(options["ignore_default_args"]) == {"--enable-automation", "--no-sandbox"}
    assert "--disable-blink-features=AutomationControlled" in options["args"]
    assert options["user_data_dir"] == str(browser.PROFILE_DIR)
    assert context.timeout == 60000 and page == "page"


def test_launch_falls_back_chrome_then_edge_then_bundled():
    chromium = FakeChromium(fail_channels={"chrome"})
    run(browser.launch_context(FakePlaywright(chromium)))
    assert [c.get("channel") for c in chromium.calls] == ["chrome", "msedge"]

    chromium = FakeChromium(fail_channels={"chrome", "msedge"})
    context, _ = run(browser.launch_context(FakePlaywright(chromium), headless=True))
    assert [c.get("channel") for c in chromium.calls] == ["chrome", "msedge", None]
    assert chromium.calls[-1]["headless"] is True and "--no-sandbox" in chromium.calls[-1]["ignore_default_args"]
    assert context.timeout == 60000


def test_launch_keeps_sandbox_flag_only_as_last_resort():
    chromium = FakeChromium(fail_channels={"chrome", "msedge"}, fail_strict_bundled=True)
    run(browser.launch_context(FakePlaywright(chromium)))
    last = chromium.calls[-1]
    assert "channel" not in last and last["ignore_default_args"] == ["--enable-automation"]


def test_launch_raises_when_no_browser_works():
    chromium = FakeChromium(fail_channels={"chrome", "msedge", None})
    with pytest.raises(RuntimeError):
        run(browser.launch_context(FakePlaywright(chromium)))
    assert len(chromium.calls) == 4


# ------------------------------------------------------------------ open_url

class SlowPage:
    def __init__(self, timeouts=0, load_timeout=False):
        self.timeouts, self.load_timeout = timeouts, load_timeout
        self.waits, self.url = [], "about:blank"

    async def goto(self, url, wait_until=None):
        self.waits.append(wait_until)
        if self.timeouts:
            self.timeouts -= 1
            raise browser.PlaywrightTimeoutError("Timeout 60000ms exceeded")
        self.url = url

    async def wait_for_load_state(self, state, timeout=None):
        if self.load_timeout:
            raise browser.PlaywrightTimeoutError("slow trackers")


def test_open_url_continues_when_dom_is_slow():
    page = SlowPage(timeouts=1, load_timeout=True)
    run(browser.open_url(page, "https://example.org/"))
    assert page.url == "https://example.org/" and page.waits == ["commit", "commit"]


# ------------------------------------------------------------------ open_sign_in_browser

class FakeProcess:
    pid = 4242

    def __init__(self, hang=False):
        self.hang, self.terminated, self.killed, self.waited = hang, False, False, []

    def wait(self, timeout=None):
        self.waited.append(timeout)
        if self.hang and not self.terminated:
            raise subprocess.TimeoutExpired("chrome", timeout)
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def test_find_system_browser_prefers_chrome(tmp_path):
    chrome, edge = tmp_path / "chrome.exe", tmp_path / "msedge.exe"
    edge.write_text("")
    assert browser.find_system_browser([str(chrome), str(edge)]) == str(edge)
    chrome.write_text("")
    assert browser.find_system_browser([str(chrome), str(edge)]) == str(chrome)
    assert browser.find_system_browser([str(tmp_path / "none.exe")]) is None


def test_sign_in_opens_plain_chrome_and_waits_for_it_to_close(monkeypatch, tmp_path):
    monkeypatch.setattr(browser, "PROFILE_DIR", tmp_path / "browser_profile")
    launched, events, process = [], [], FakeProcess()

    def popen(cmd, **kwargs):
        launched.append(cmd)
        return process

    run(browser.open_sign_in_browser(on_status=lambda e, m: events.append(e), timeout_s=5,
                                     find_browser=lambda: "C:/Chrome/chrome.exe", popen=popen))
    (cmd,) = launched
    assert cmd[0] == "C:/Chrome/chrome.exe"
    assert f"--user-data-dir={tmp_path / 'browser_profile'}" in cmd
    assert cmd[-2:] == list(browser.SIGN_IN_PAGES.values())
    assert not any(flag in arg for arg in cmd for flag in
                   ("--enable-automation", "--no-sandbox", "--remote-debugging", "AutomationControlled"))
    assert process.waited == [5] and not process.terminated
    assert events == ["browser_opened", "browser_closed"]


def test_sign_in_closes_plain_browser_gracefully_after_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(browser, "PROFILE_DIR", tmp_path / "browser_profile")
    process, closes = FakeProcess(hang=True), []

    def fake_run(cmd, **kwargs):            # Windows: taskkill without /F = a normal window close
        closes.append(cmd)
        process.terminated = True

    monkeypatch.setattr(browser.subprocess, "run", fake_run)
    run(browser.open_sign_in_browser(timeout_s=1, find_browser=lambda: "chrome",
                                     popen=lambda cmd, **kw: process))
    assert process.terminated and not process.killed and process.waited == [1, 15]
    if browser.sys.platform.startswith("win"):
        assert closes == [["taskkill", "/PID", "4242"]]


def test_graceful_close_kills_a_browser_that_will_not_exit(monkeypatch):
    class Stuck(FakeProcess):
        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("chrome", timeout)

    monkeypatch.setattr(browser.subprocess, "run", lambda *a, **k: None)
    process = Stuck()
    run(browser._close_gracefully(process, grace_s=0))
    assert process.killed


def test_sign_in_falls_back_to_playwright_without_chrome_or_edge(monkeypatch):
    used = []

    async def fallback(on_status, timeout_s, launch):
        used.append(timeout_s)

    monkeypatch.setattr(browser, "_run_playwright_browser", fallback)

    def no_popen(*args, **kwargs):
        raise AssertionError("must not start a native browser")

    run(browser.open_sign_in_browser(timeout_s=7, find_browser=lambda: None, popen=no_popen))
    assert used == [7]


# ------------------------------------------------------------------ main.py greenlet cleanup

def test_remove_greenlet_test_binaries(tmp_path):
    tests_dir = tmp_path / "Lib" / "site-packages" / "greenlet" / "tests"
    tests_dir.mkdir(parents=True)
    for name in ("_test_extension.cp312-win_amd64.pyd", "_test_extension_cpp.cp312-win_amd64.pyd"):
        (tests_dir / name).write_bytes(b"x")
    (tests_dir / "test_greenlet.py").write_text("")
    removed = main.remove_greenlet_test_binaries([tmp_path])
    assert len(removed) == 2 and not list(tests_dir.glob("*.pyd"))
    assert (tests_dir / "test_greenlet.py").exists()
    assert main.remove_greenlet_test_binaries([tmp_path / "missing"]) == []


def test_remove_greenlet_test_binaries_ignores_permission_errors(tmp_path, monkeypatch):
    tests_dir = tmp_path / "Lib" / "site-packages" / "greenlet" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "_locked.pyd").write_bytes(b"x")

    def deny(self, *args, **kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(main.Path, "unlink", deny)
    assert main.remove_greenlet_test_binaries([tmp_path]) == []
