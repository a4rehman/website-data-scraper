"""
Centralized Playwright Browser Manager

Provides proper lifecycle management for headless browser instances
to prevent resource leaks and ensure clean shutdown.
Includes an explicit availability diagnostic so the UI can warn when
Chromium is missing instead of silently claiming JS extraction works.
"""

import os
import subprocess
import sys
import threading
import logging
import config
from scraper.utils import validate_safe_url
from typing import Optional, Dict, Any, Callable
from contextlib import contextmanager
from dataclasses import dataclass

logger = logging.getLogger("scraper")

# Cached browser availability probe so we don't launch Chromium repeatedly.
_browser_diag_lock = threading.Lock()
_browser_diagnostic: Optional[Dict[str, Any]] = None


def check_browser_available(force_recheck: bool = False) -> Dict[str, Any]:
    """
    Probes whether Playwright and a Chromium executable are available.
    Returns {"available": bool, "playwright_installed": bool, "message": str}.
    Result is cached process-wide; pass force_recheck=True to probe again.
    """
    global _browser_diagnostic
    with _browser_diag_lock:
        if _browser_diagnostic is not None and not force_recheck:
            return dict(_browser_diagnostic)

    diagnostic: Dict[str, Any] = {
        "available": False,
        "playwright_installed": False,
        "executable_path": "",
        "message": "",
    }

    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        diagnostic["playwright_installed"] = True
    except ImportError:
        diagnostic["message"] = (
            "Playwright is not installed. JavaScript browser extraction is unavailable; "
            "static HTML/JSON extraction will still run."
        )
        logger.warning(diagnostic["message"])
        with _browser_diag_lock:
            _browser_diagnostic = diagnostic
        return dict(diagnostic)

    # Locate the Chromium executable without launching a full browser.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--dry-run", "chromium"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = (result.stdout or "") + (result.stderr or "")
        # Playwright >=1.30 prints install location lines; older versions may not
        # support --dry-run, which is fine — fall through to a launch probe.
        if "Install location" in output or "install location" in output.lower():
            diagnostic["executable_path"] = output.strip().splitlines()[-1]
    except Exception:
        pass

    # Lightweight launch probe (cached after first success).
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            browser.close()
        diagnostic["available"] = True
        diagnostic["message"] = "Playwright Chromium is available."
    except Exception as e:
        diagnostic["available"] = False
        diagnostic["message"] = (
            f"Playwright is installed but Chromium could not launch: {type(e).__name__}: {e}. "
            "Run 'python -m playwright install chromium' (done automatically in the deployment "
            "postBuild script). Falling back to non-browser extraction."
        )
        logger.warning(diagnostic["message"])

    with _browser_diag_lock:
        _browser_diagnostic = diagnostic
    return dict(diagnostic)


def ensure_chromium_installed(timeout: int = 300) -> bool:
    """
    Installs the Chromium browser binary via the Playwright CLI if missing.
    Safe to call multiple times (no-op when already installed).
    """
    try:
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode == 0:
            logger.info("Playwright Chromium installed successfully.")
            return True
        logger.warning(
            f"playwright install chromium failed (rc={result.returncode}): "
            f"{(result.stderr or result.stdout or '')[:500]}"
        )
        return False
    except Exception as e:
        logger.warning(f"Could not run playwright install chromium: {e}")
        return False


# Auto-install Chromium at import time only when explicitly requested
# (the Streamlit Cloud postBuild script handles deployment installs).
if os.getenv("PLAYWRIGHT_AUTO_INSTALL", "false").lower() == "true":
    threading.Thread(target=ensure_chromium_installed, daemon=True).start()


@dataclass
class BrowserConfig:
    """Configuration for browser instance."""
    headless: bool = True
    viewport: Dict[str, int] = None
    user_agent: str = None
    timeout: int = 45000
    extra_args: list = None
    
    def __post_init__(self):
        if self.viewport is None:
            self.viewport = {"width": 1920, "height": 1080}
        if self.user_agent is None:
            self.user_agent = config.USER_AGENT
        if self.extra_args is None:
            self.extra_args = [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"
            ]


class PlaywrightManager:
    """
    Playwright browser manager, one per thread (see get_manager()).
    Playwright's sync API is bound to the thread that started it, so sharing one
    browser between jobs made every browser scrape after the first one fail.
    """
    
    def __init__(self):
        self._browser = None
        self._playwright = None
        self._contexts = set()
        self._pages = set()

    def _ensure_browser(self) -> bool:
        """Initialize Playwright and browser if not already done."""
        if self._browser is not None:
            return True
            
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.warning("Playwright not installed")
            return False
        
        try:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled"
                ]
            )
            logger.info("Playwright browser launched successfully")
            return True
        except Exception as e:
            logger.error(f"Failed to launch Playwright browser: {e}")
            self._cleanup()
            return False
    
    def new_context(self, config: Optional[BrowserConfig] = None):
        """Create a new browser context."""
        if not self._ensure_browser():
            return None
        
        if config is None:
            config = BrowserConfig()
        
        try:
            context = self._browser.new_context(
                user_agent=config.user_agent,
                viewport=config.viewport,
                extra_http_headers={"Accept-Language": "en-US,en;q=0.9"}
            )
            self._contexts.add(context)
            return context
        except Exception as e:
            logger.error(f"Failed to create browser context: {e}")
            return None
    
    def new_page(self, context=None, config: Optional[BrowserConfig] = None):
        """Create a new page in the given context (or default)."""
        if context is None:
            context = self.new_context(config)
            if context is None:
                return None
            # Track that we own this context
            context._owned_by_manager = True
        
        try:
            page = context.new_page()
            self._pages.add(page)
            
            # Set default timeout
            if config and config.timeout:
                page.set_default_timeout(config.timeout)
                page.set_default_navigation_timeout(config.timeout)
            
            return page
        except Exception as e:
            logger.error(f"Failed to create page: {e}")
            return None
    
    def close_context(self, context):
        """Close a specific context."""
        if context and context in self._contexts:
            try:
                # Close all pages in this context first
                for page in context.pages:
                    try:
                        page.close()
                    except Exception:
                        pass
                context.close()
                self._contexts.discard(context)
            except Exception as e:
                logger.warning(f"Error closing context: {e}")
    
    def close_page(self, page):
        """Close a specific page."""
        if page and page in self._pages:
            try:
                page.close()
                self._pages.discard(page)
            except Exception as e:
                logger.warning(f"Error closing page: {e}")
    
    def _cleanup(self):
        """Clean up all resources."""
        # Close all pages
        for page in list(self._pages):
            try:
                page.close()
            except Exception:
                pass
        self._pages.clear()
        
        # Close all contexts
        for context in list(self._contexts):
            try:
                context.close()
            except Exception:
                pass
        self._contexts.clear()
        
        # Close browser
        if self._browser:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        
        # Stop playwright
        if self._playwright:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        
    
    def shutdown(self):
        """Explicit shutdown."""
        self._cleanup()
    
    def __del__(self):
        """Destructor ensures cleanup."""
        self._cleanup()


_thread_state = threading.local()


def get_manager() -> PlaywrightManager:
    """Returns the calling thread's browser manager, creating it on first use."""
    if getattr(_thread_state, "manager", None) is None:
        _thread_state.manager = PlaywrightManager()
    return _thread_state.manager


def shutdown_thread_browser() -> None:
    """Closes the calling thread's browser, if one was started. Call when a job ends."""
    manager = getattr(_thread_state, "manager", None)
    if manager is not None:
        manager.shutdown()
        _thread_state.manager = None


def _is_safe_to_render(url: str) -> bool:
    """The browser must obey the same SSRF rules as the HTTP client."""
    is_safe, reason = validate_safe_url(url)
    if not is_safe:
        logger.warning(f"Blocked browser navigation for security/validation: {reason}")
    return is_safe


@contextmanager
def browser_session(config: Optional[BrowserConfig] = None):
    """
    Context manager for a complete browser session.
    Ensures proper cleanup even on exceptions.
    
    Usage:
        with browser_session() as page:
            page.goto(url)
            content = page.content()
    """
    manager = get_manager()
    context = None
    page = None
    
    try:
        context = manager.new_context(config)
        if context is None:
            yield None
            return
        
        page = manager.new_page(context, config)
        if page is None:
            yield None
            return
        
        yield page
    finally:
        if page:
            manager.close_page(page)
        if context:
            manager.close_context(context)


def render_page(
    url: str,
    wait_until: str = "domcontentloaded",
    wait_for_selector: Optional[str] = None,
    scroll: bool = False,
    scroll_count: int = 3,
    scroll_delay: float = 1.5,
    config: Optional[BrowserConfig] = None,
) -> Optional[str]:
    """
    Render a page with Playwright and return HTML content.
    
    Args:
        url: URL to render
        wait_until: When to consider navigation complete
        wait_for_selector: Optional CSS selector to wait for
        scroll: Whether to scroll down to trigger lazy loading
        scroll_count: Number of scroll iterations
        scroll_delay: Delay between scrolls (seconds)
        config: Browser configuration
        
    Returns:
        Rendered HTML content or None on failure
    """
    if not _is_safe_to_render(url):
        return None
    with browser_session(config) as page:
        if page is None:
            return None
        
        try:
            page.goto(url, wait_until=wait_until, timeout=config.timeout if config else 45000)
        except Exception as e:
            logger.warning(f"Playwright navigation warning for {url}: {e}")
        
        if wait_for_selector:
            try:
                page.wait_for_selector(wait_for_selector, timeout=10000)
            except Exception:
                pass
        
        if scroll:
            for _ in range(scroll_count):
                try:
                    page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
                    import time
                    time.sleep(scroll_delay)
                except Exception:
                    pass
        
        return page.content()


def extract_with_playwright(
    url: str,
    extract_fn: Callable[[Any], Any],
    config: Optional[BrowserConfig] = None,
    wait_until: str = "domcontentloaded",
    wait_for_selector: Optional[str] = None,
) -> Any:
    """
    Extract data from a rendered page using a custom extraction function.
    
    Args:
        url: URL to render
        extract_fn: Function that takes a page object and returns extracted data
        config: Browser configuration
        wait_until: Navigation wait condition
        wait_for_selector: Optional selector to wait for
        
    Returns:
        Result of extract_fn or None on failure
    """
    if not _is_safe_to_render(url):
        return None
    with browser_session(config) as page:
        if page is None:
            return None
        
        try:
            page.goto(url, wait_until=wait_until, timeout=config.timeout if config else 45000)
        except Exception as e:
            logger.warning(f"Playwright navigation warning for {url}: {e}")
        
        if wait_for_selector:
            try:
                page.wait_for_selector(wait_for_selector, timeout=10000)
            except Exception:
                pass
        
        try:
            return extract_fn(page)
        except Exception as e:
            logger.error(f"Extraction function failed: {e}")
            return None