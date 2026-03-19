import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright


@dataclass
class NoticeStub:
    title: str
    url: str
    publish_date: Optional[str] = None
    department: Optional[str] = None
    notice_id: Optional[str] = None


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def _sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _normalize_url(url: str, base: str) -> str:
    if not url:
        return url
    return urljoin(base, url)


def _maybe_extract_id(url: str) -> Optional[str]:
    # Common patterns: ...?id=12345 or .../12345.jsp or ...&infoid=...
    m = re.search(r"[?&](?:id|infoid|articleid|noticeId)=(\d+)", url, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"/(\d+)\.(?:jsp|html?)", url, re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def _press_enter_to_continue() -> None:
    try:
        input(
            "Login/captcha may require manual action. "
            "After you finish in the opened browser window, press Enter here to continue..."
        )
    except EOFError:
        # Non-interactive environment: just wait a bit.
        time.sleep(10)


def _looks_like_login_page(url: str, html: str) -> bool:
    u = url.lower()
    if any(k in u for k in ["cas", "auth", "login"]):
        return True
    h = html.lower()
    if any(k in h for k in ["统一身份认证", "用户登录", "cas 登录", "password", "username"]):
        return True
    return False


def _try_fill_login_form(page, username: str, password: str) -> bool:
    # Try several common selectors without failing hard.
    candidates = [
        ("#username", "#password"),
        ("input[name='username']", "input[name='password']"),
        ("input[name='uname']", "input[name='pwd']"),
        ("input[type='text']", "input[type='password']"),
    ]
    for u_sel, p_sel in candidates:
        u = page.locator(u_sel).first
        p = page.locator(p_sel).first
        if u.count() == 0 or p.count() == 0:
            continue
        try:
            u.fill(username, timeout=1500)
            p.fill(password, timeout=1500)
            return True
        except Exception:
            continue
    return False


def _try_submit_login(page) -> None:
    # Try clicking common submit buttons; otherwise press Enter in password.
    buttons = [
        "button[type='submit']",
        "input[type='submit']",
        "button:has-text('登录')",
        "input:has-value('登录')",
        "a:has-text('登录')",
    ]
    for sel in buttons:
        loc = page.locator(sel).first
        if loc.count() == 0:
            continue
        try:
            loc.click(timeout=1200)
            return
        except Exception:
            continue
    try:
        page.keyboard.press("Enter")
    except Exception:
        pass


def _detect_captcha(page) -> bool:
    # Heuristics: captcha image / slider / verify widgets
    selectors = [
        "img[src*='captcha' i]",
        "img[id*='captcha' i]",
        "input[name*='captcha' i]",
        "div[class*='slider' i]",
        "div[class*='geetest' i]",
        "div[id*='geetest' i]",
        "iframe[src*='captcha' i]",
    ]
    for sel in selectors:
        try:
            if page.locator(sel).count() > 0:
                return True
        except Exception:
            continue
    return False


def _extract_notice_links_from_page(page, base_url: str, limit: int) -> list[NoticeStub]:
    # Portal pages contain both navigation links and real notice items.
    # Prefer extracting real notices by `wbnewsid` from known list markup.
    #
    # Example patterns observed:
    # - <ul class="listnotice ..."><dd><a href="xntz_content.jsp?...&wbnewsid=137822">标题<span>2026-03-19</span></a>
    # - <a href="content.jsp?...&wbnewsid=...">
    stubs: list[NoticeStub] = []
    seen = set()

    def add_stub(title: str, href: str, publish_date: Optional[str]) -> None:
        abs_url = _normalize_url(href, base_url)
        notice_id = _maybe_extract_id(abs_url) or _sha1(abs_url)
        key = notice_id
        if key in seen:
            return
        seen.add(key)
        stubs.append(
            NoticeStub(
                title=re.sub(r"\s+", " ", (title or "").strip()),
                url=abs_url,
                publish_date=(publish_date or "").strip() or None,
                notice_id=notice_id,
            )
        )

    # 1) Strong signal: list items with wbnewsid
    try:
        items = page.eval_on_selector_all(
            "ul.listnotice dd > a[href*='wbnewsid']",
            """(els) => els.map(a => {
              const href = a.getAttribute('href') || '';
              const span = a.querySelector('span');
              const date = span ? span.textContent : '';
              const clone = a.cloneNode(true);
              clone.querySelectorAll('span').forEach(s => s.remove());
              const title = (clone.textContent || '').replace(/\\s+/g,' ').trim();
              return {href, title, date};
            })""",
        )
        for it in items:
            if len(stubs) >= limit:
                break
            href = (it.get("href") or "").strip()
            title = (it.get("title") or "").strip()
            date = (it.get("date") or "").strip()
            if not href or not title:
                continue
            add_stub(title, href, date)
    except Exception:
        pass

    if len(stubs) >= limit:
        return stubs[:limit]

    # 2) Fallback: any anchor with wbnewsid (batch-extract in page context to avoid hanging on per-element calls)
    try:
        items2 = page.eval_on_selector_all(
            "a[href*='wbnewsid']",
            """(els) => els.slice(0, 800).map(a => {
              const href = a.getAttribute('href') || '';
              // prefer title without nested span (date)
              const span = a.querySelector('span');
              const date = span ? (span.textContent || '').trim() : '';
              const clone = a.cloneNode(true);
              clone.querySelectorAll('span').forEach(s => s.remove());
              const title = (clone.textContent || '').replace(/\\s+/g,' ').trim();
              return {href, title, date};
            })""",
        )
        for it in items2:
            if len(stubs) >= limit:
                break
            href = (it.get("href") or "").strip()
            title = (it.get("title") or "").strip()
            date = (it.get("date") or "").strip()
            if not href or not title:
                continue
            # ignore obvious navigation items
            if title in {"更多", "校内通知"}:
                continue
            add_stub(title, href, date)
    except Exception:
        pass

    return stubs[:limit]


def _goto_notice_list(page, start_url: str) -> None:
    # We observed that the entry page contains a "校内通知" section with a "更多" link:
    # list.jsp?...&wbtreeid=1154
    # Navigate to it before extracting wbnewsid notice items.
    try:
        page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
    except Exception:
        return

    # If already on list.jsp, keep.
    if "list.jsp" in page.url and "wbtreeid=1154" in page.url:
        return

    candidates = [
        "a[href*='list.jsp'][href*='wbtreeid=1154']",
        "a:has-text('校内通知')",
        "a:has-text('更多')",
    ]
    for sel in candidates:
        loc = page.locator(sel).first
        if loc.count() == 0:
            continue
        try:
            href = loc.get_attribute("href")
            if href and "wbtreeid=1154" in href:
                page.goto(_normalize_url(href, page.url), wait_until="domcontentloaded", timeout=60_000)
                return
            # Click as fallback
            loc.click(timeout=1500)
            page.wait_for_load_state("domcontentloaded", timeout=20_000)
            if "list.jsp" in page.url:
                return
        except Exception:
            continue


def main() -> None:
    load_dotenv()

    username = os.getenv("BUPT_USERNAME", "").strip()
    password = os.getenv("BUPT_PASSWORD", "").strip()
    if not username or not password:
        raise SystemExit("Missing BUPT_USERNAME/BUPT_PASSWORD in .env")

    start_url = os.getenv(
        "START_URL",
        "http://my.bupt.edu.cn/xs_index.jsp?urltype=tree.TreeTempUrl&wbtreeid=1541",
    ).strip()
    max_items = int(os.getenv("MAX_ITEMS", "10").strip())
    headless = _env_bool("HEADLESS", default=False)
    slow_mo_ms = int(os.getenv("SLOW_MO_MS", "50").strip())
    force_login = _env_bool("FORCE_LOGIN", default=False)
    browser_channel = os.getenv("BROWSER_CHANNEL", "").strip() or None

    dump_dir = Path("dump")
    details_dir = dump_dir / "details"
    _ensure_dir(details_dir)
    debug_dir = dump_dir / "debug"
    _ensure_dir(debug_dir)

    # Avoid confusion between runs: clear old details html files.
    for old in details_dir.glob("*.html"):
        try:
            old.unlink()
        except Exception:
            pass

    storage_state_path = dump_dir / "storage_state.json"

    with sync_playwright() as p:
        launch_kwargs = {"headless": headless, "slow_mo": slow_mo_ms}

        def launch_browser():
            if browser_channel:
                return p.chromium.launch(**{**launch_kwargs, "channel": browser_channel})
            return p.chromium.launch(**launch_kwargs)

        try:
            browser = launch_browser()
        except PlaywrightError as e:
            # Common local issue: Playwright browsers not installed.
            # Fallback to system Chrome if available, without requiring `playwright install`.
            msg = str(e)
            if "Executable doesn't exist" in msg or "playwright install" in msg:
                browser = p.chromium.launch(**{**launch_kwargs, "channel": "chrome"})
            else:
                raise
        context_kwargs = {}
        if storage_state_path.exists() and not force_login:
            context_kwargs["storage_state"] = str(storage_state_path)
        context = browser.new_context(**context_kwargs)
        page = context.new_page()

        print(f"[start] {start_url}")
        page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
        base_url = f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}/"
        print(f"[landed] {page.url}")

        # If we land on a login page, try to login.
        html = page.content()
        if _looks_like_login_page(page.url, html):
            print("[auth] login page detected, trying to fill credentials")
            ok = _try_fill_login_form(page, username, password)
            if ok:
                _try_submit_login(page)
                # Give it time to redirect
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=20_000)
                except PlaywrightTimeoutError:
                    pass

            # If captcha is present, ask user to solve.
            if _detect_captcha(page) or _looks_like_login_page(page.url, page.content()):
                print("Login/captcha likely required. Please solve it in the opened browser window.")
                _press_enter_to_continue()
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=20_000)
                except PlaywrightTimeoutError:
                    pass
            print(f"[auth] after login: {page.url}")

        # After login (or if no login needed), save the page.
        page.wait_for_timeout(1500)
        # Save entry page HTML
        (dump_dir / "entry.html").write_text(page.content(), encoding="utf-8")

        # Go to 校内通知列表页再抓真正通知条目
        print("[nav] going to 校内通知 list (wbtreeid=1154)")
        _goto_notice_list(page, start_url=start_url)
        page.wait_for_timeout(1000)
        print(f"[nav] list page: {page.url}")
        (dump_dir / "list.html").write_text(page.content(), encoding="utf-8")

        # Save storage state for cookie reuse.
        context.storage_state(path=str(storage_state_path))

        # Extract candidate links and dump details.
        stubs = _extract_notice_links_from_page(page, base_url=page.url, limit=max_items)
        print(f"[extract] got {len(stubs)} notice urls")
        meta = {
            "start_url": start_url,
            "final_url": page.url,
            "dumped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(stubs),
            "items": [asdict(s) for s in stubs],
        }
        (dump_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        for idx, stub in enumerate(stubs, start=1):
            try:
                print(f"[detail {idx}/{len(stubs)}] {stub.notice_id} -> {stub.url}")
                # Use a fresh page per detail to avoid weird tab/target behaviors.
                dpage = context.new_page()
                try:
                    dpage.goto(stub.url, wait_until="domcontentloaded", timeout=30_000)
                except PlaywrightTimeoutError:
                    # still try to save whatever is loaded
                    pass
                dpage.wait_for_timeout(600)
                html = dpage.content()
                safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", stub.notice_id or f"item_{idx}")
                out_path = details_dir / f"{idx:02d}_{safe_id}.html"
                out_path.write_text(html, encoding="utf-8")
                try:
                    dpage.screenshot(path=str(debug_dir / f"{idx:02d}_{safe_id}.png"), full_page=True)
                except Exception:
                    pass
                dpage.close()
            except PlaywrightTimeoutError:
                print(f"[timeout] {stub.url}")
            except Exception as e:
                print(f"[error] {stub.url}: {e}")

        print(f"Done. Outputs in: {dump_dir.resolve()}")
        browser.close()


if __name__ == "__main__":
    main()
