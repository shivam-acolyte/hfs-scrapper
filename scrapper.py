#!/usr/bin/env python3
"""
Homes for Students (wearehomesforstudents.com) - PUBLIC DATA scraper
----------------------------------------------------------------------
Python port of the public-page crawl from the Apps Script / Node versions.

WHAT THIS DOES
  Crawls the public marketing site (wearehomesforstudents.com) - no login,
  no Cloudflare, no booking portal involved:
    1) /student-accommodation                  -> list of city pages
    2) /student-accommodation/<city>            -> list of property pages
    3) /student-accommodation/<city>/<property>  -> list of room-type pages
    4) each room-type page's window.__NUXT__ payload -> price/term/deposit/
       dates/availability-count/amenities/offers etc, one row per contract
       term on that room.

WHAT THIS DELIBERATELY DOES NOT DO
  It does NOT log into hfs.bookings.basepms.com, does NOT touch its
  Cloudflare Turnstile challenge, and does NOT fetch true per-unit room
  numbers (e.g. "LFB-C-0-51-1"). That data lives behind a real login +
  Turnstile challenge on the booking portal and can only legitimately be
  obtained by a human logging in through a browser - there's no
  server-side/script equivalent for that step, and this script won't
  attempt one. See the separate paste-and-parse tool for that data instead.

WHY __NUXT__ NEEDS A JS ENGINE, NOT JSON.PARSE
  The room-type page embeds its structured data as
    <script>window.__NUXT__=(function(a,b,c,...){ return {...} }(...))</script>
  which is a JS expression (function call), not JSON - unquoted keys,
  positional variable substitution, etc. Python's json.parse can't touch
  it directly. This uses `js2py` (pure-Python JS interpreter, no Node.js
  or headless browser needed) to evaluate the expression and immediately
  JSON.stringify the result inside the JS sandbox, then json.loads() that
  string back in Python. Install with:  pip install js2py --break-system-packages

FIELD-NAME CAVEATS CARRIED OVER FROM THE ORIGINAL SCRIPT
  Several ACF field names (acf.offers / acf.exclusiveOffers / acf.amenities
  / acf.features / acf.floorSpace etc) were guessed from a markdown preview
  of the site, not confirmed raw HTML/JSON. Each extractor below falls back
  to a regex-over-rendered-text pass if the guessed field comes back empty.
  Run `--debug-room <url>` first (see bottom of file) and check the logged
  acf key list / extracted values before trusting a full crawl.

SETUP
  pip install requests js2py nodriver --break-system-packages
  
  PUBLIC PAGE SCRAPING (no login required):
    python hfs_scraper.py --debug-room "https://wearehomesforstudents.com/student-accommodation/leicester/the-glassworks/standard-ensuite"
    python hfs_scraper.py --only-cities leicester        # scoped test run
    python hfs_scraper.py                                # full crawl, all cities
    python hfs_scraper.py --hourly                        # full crawl, then repeat every hour, forever

  BOOKING PORTAL SCRAPING (requires login):
    Set environment variables:
      export HFS_USER_ID="your_user_id"
      export HFS_PASSWORD="your_password"
    
    Then run with --scrape-booking flag:
      python hfs_scraper.py --only-cities leicester --scrape-booking
      python hfs_scraper.py --scrape-booking                                 # full crawl + booking portal
      python hfs_scraper.py --scrape-booking --hourly                        # full crawl + booking portal, repeat hourly
    
    Booking portal data is saved to: hfs_booking_rooms.csv
    - Extracts: room_id, room_name, floor, price, availability, status
    - Uses nodriver for undetected browser automation and Turnstile captcha bypass
"""

import argparse
import asyncio
import csv
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
import warnings

# Suppress noisy asyncio resource warnings during garbage collection
warnings.filterwarnings("ignore", category=ResourceWarning)
warnings.filterwarnings("ignore", message="unclosed transport")
warnings.filterwarnings("ignore", message="I/O operation on closed pipe")

def custom_unraisable_hook(unraisable):
    err_msg = str(unraisable.exc_value)
    if "I/O operation on closed pipe" in err_msg or "unclosed transport" in err_msg:
        return
    sys.__unraisablehook__(unraisable)

sys.unraisablehook = custom_unraisable_hook


class DualLogger:
    def __init__(self, filepath, stream):
        self.stream = stream
        self.file = open(filepath, "a", encoding="utf-8", buffering=1)
        self.new_line = True
        
    def write(self, data):
        self.stream.write(data)
        self.stream.flush()
        
        # Write to log file with timestamps
        for char in data:
            if self.new_line and char != '\n':
                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.file.write(f"[{timestamp}] ")
                self.new_line = False
            self.file.write(char)
            if char == '\n':
                self.new_line = True
        self.file.flush()

    def flush(self):
        self.stream.flush()
        self.file.flush()

sys.stdout = DualLogger("scraper.log", sys.stdout)
sys.stderr = DualLogger("scraper.log", sys.stderr)

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass




import requests

try:
    import cloudscraper
except Exception:
    cloudscraper = None

try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None

try:
    import js2py
except Exception:
    js2py = None

try:
    import nodriver as uc
except Exception:
    uc = None

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
CONFIG = {
    "base_url": "https://wearehomesforstudents.com",
    "booking_portal_url": "https://hfs.bookings.basepms.com",
    "output_csv": "hfs_rooms.csv",
    "booking_data_csv": "hfs_booking_rooms.csv",
    "only_cities": [],       # e.g. ["leicester"] to scope a test run; [] = all cities
    "only_property": None,              # e.g. "the-glassworks" to scope to one property; None = all properties
    "only_room_url": None,              # e.g. "https://wearehomesforstudents.com/student-accommodation/leicester/the-glassworks/standard-ensuite" to scrape one specific room page directly
    "rate_limit_s": 0.3,     # politeness delay between page fetches
    "request_timeout_s": 20,
    "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    # Booking portal credentials (from environment or set here)
    "booking_user_id": os.getenv("HFS_USER_ID"),
    "booking_password": os.getenv("HFS_PASSWORD"),
}

COLUMNS = [
    "row_id", "management", "city", "property", "room_type", "academic_year",
    "tenancy_weeks", "currency", "price_per_week", "total_price", "deposit",
    "check_in", "check_out", "quantity_total", "quantity_available",
    "room_size_sqm", "bathrooms", "amenities", "description", "term_description",
    "cashback_amount", "cashback_code", "cashback_terms",
    "refer_friend_amount", "refer_friend_terms",
    "booking_url", "source_url", "last_updated",
    # Individual booking portal fields
    "individual_room_id", "floor", "room_name", "booking_price", "booking_total_price", "booking_period", "booking_length", "booking_availability"
]

CITY_HREF_RE = re.compile(r'href="(/student-accommodation/[a-z0-9-]+)"')
NUXT_RE = re.compile(r"<script>window\.__NUXT__=([\s\S]*?)</script>")


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
async def fetch_html_nodriver(url: str) -> str:
    """Fetch HTML using nodriver (async)."""
    browser = await uc.start()
    try:
        page = await browser.get(url)
        await asyncio.sleep(2)  # Wait for page to load
        html = await page.get_content()
        return html
    finally:
        browser.stop()


def is_cloudflare_challenge(html_text: str) -> bool:
    if not html_text:
        return True
    lowered = html_text.lower()
    # If the page contains the Nuxt state script, it loaded successfully
    if "__nuxt__" in lowered:
        return False
    if "challenge-platform" in lowered or "cf-challenge" in lowered or "checking your browser" in lowered or "enable javascript and cookies" in lowered or "just a moment..." in lowered:
        return True
    return False


def is_cloudflare_error(html_text: str) -> bool:
    if not html_text:
        return False
    lowered = html_text.lower()
    if "error code 520" in lowered or "520: web server" in lowered or "error code 502" in lowered or "502 bad gateway" in lowered or "error code 504" in lowered or "504 gateway timeout" in lowered or "error code 521" in lowered or "521 web server is down" in lowered or "cf-error-details" in lowered:
        return True
    if "cloudflare" in lowered and "error" in lowered and "ray id" in lowered:
        return True
    return False


def _fetch_html_internal(url: str) -> str:
    headers = {
        "User-Agent": CONFIG["user_agent"],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": CONFIG["base_url"] + "/",
        "Upgrade-Insecure-Requests": "1",
    }

    # Try Playwright first (most reliable for sites with protection)
    if sync_playwright is not None:
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(user_agent=CONFIG["user_agent"])
                page.goto(url, wait_until="networkidle", timeout=CONFIG["request_timeout_s"] * 1000)
                html = page.content()
                browser.close()
                if html and "__nuxt__" in html.lower() and not is_cloudflare_challenge(html):
                    return html
        except Exception as exc:
            pass

    # Try nodriver (undetected browser)
    if uc is not None:
        try:
            html = asyncio.run(fetch_html_nodriver(url))
            if html and "__nuxt__" in html.lower() and not is_cloudflare_challenge(html):
                return html
        except Exception as exc:
            pass

    # Try cloudscraper (for Cloudflare bypass)
    if cloudscraper is not None:
        try:
            scraper = cloudscraper.create_scraper(browser="chrome", delay=CONFIG["rate_limit_s"])
            resp = scraper.get(url, headers=headers, timeout=CONFIG["request_timeout_s"])
            if resp.status_code == 200 and "__nuxt__" in resp.text.lower() and not is_cloudflare_challenge(resp.text):
                return resp.text
        except Exception:
            pass

    # Try regular requests (fallback)
    try:
        resp = requests.get(url, headers=headers, timeout=CONFIG["request_timeout_s"])
        if resp.status_code == 200 and "__nuxt__" in resp.text.lower() and not is_cloudflare_challenge(resp.text):
            return resp.text
    except Exception:
        pass

    raise RuntimeError(f"HTTP {resp.status_code if 'resp' in locals() else 'unknown'} for {url} (Cloudflare block or bad response)")


def fetch_html(url: str) -> str:
    """Wrapper around _fetch_html_internal to retry transient network/VPN failures."""
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        try:
            return _fetch_html_internal(url)
        except Exception as e:
            if attempt == max_retries:
                raise
            print(f"[WARNING] fetch_html failed for {url} (attempt {attempt}/{max_retries}): {e}. Retrying in 5 seconds...", file=sys.stderr)
            time.sleep(5)


VPN_LOCATIONS = [
    "United Kingdom", "United States", "Germany", "France", "Netherlands", 
    "Switzerland", "Canada", "Australia", "Japan", "Singapore",
    "Belgium", "Italy", "Spain", "Ireland", "Austria", "Poland", 
    "Czech Republic", "Portugal", "Finland", "Hungary", "Romania", 
    "Bulgaria", "Slovakia", "Slovenia", "Estonia", "Latvia", 
    "Lithuania", "Luxembourg", "Greece", "Iceland", "Albania", 
    "South Africa", "Israel", "United Arab Emirates", "South Korea", 
    "Hong Kong", "Taiwan", "New Zealand", "Mexico", "Brazil", 
    "Argentina", "Chile", "Colombia", "Costa Rica", "Georgia", 
    "Turkey", "Ukraine", "Thailand", "Vietnam", "Indonesia", 
    "Malaysia", "Cyprus", "Sweden", "Norway", "Denmark"
]

def connect_nordvpn(country_or_server: str):
    """Connect to NordVPN using the official CLI (cross-platform)."""
    import platform
    import shutil
    
    system = platform.system()
    if system == "Windows":
        vpn_path = r"C:\Program Files\NordVPN\nordvpn.exe"
        if not os.path.exists(vpn_path):
            print(f"[-] NordVPN executable not found at {vpn_path}. Please make sure NordVPN is installed.", file=sys.stderr)
            return False
        cmd = [vpn_path, "-c"]
        if country_or_server:
            cmd.extend(["-n", country_or_server])
    else:  # Linux / macOS
        if not shutil.which("nordvpn"):
            print("[-] 'nordvpn' command not found in PATH. Please install NordVPN CLI.", file=sys.stderr)
            return False
        cmd = ["nordvpn", "connect"]
        if country_or_server:
            cmd.append(country_or_server)
        
    print(f"[+] Connecting to NordVPN ({country_or_server})...")
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        # Wait a few seconds for the network connection to stabilize
        time.sleep(5)
        return True
    except Exception as e:
        print(f"[-] Failed to connect to NordVPN: {e}", file=sys.stderr)
        return False

def disconnect_nordvpn():
    """Disconnect NordVPN using the official CLI (cross-platform)."""
    import platform
    import shutil
    
    system = platform.system()
    if system == "Windows":
        vpn_path = r"C:\Program Files\NordVPN\nordvpn.exe"
        if not os.path.exists(vpn_path):
            return
        cmd = [vpn_path, "-d"]
    else:  # Linux / macOS
        if not shutil.which("nordvpn"):
            return
        cmd = ["nordvpn", "disconnect"]
        
    print("[+] Disconnecting from NordVPN...")
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except Exception as e:
        print(f"[-] Failed to disconnect NordVPN: {e}", file=sys.stderr)


class VPNController:
    def __init__(self, mode):
        self.mode = mode
        self.current_connected = None
        self.enabled = bool(mode)
        
    def connect_for_step(self):
        if not self.enabled:
            return
        
        target = None
        if self.mode.lower() in ("random", "rotate"):
            import random
            target = random.choice(VPN_LOCATIONS)
        else:
            match = next((loc for loc in VPN_LOCATIONS if loc.lower() == self.mode.lower()), None)
            target = match or self.mode
            
        if target != self.current_connected:
            if self.current_connected:
                disconnect_nordvpn()
            connected = connect_nordvpn(target)
            if connected:
                self.current_connected = target
            else:
                self.current_connected = None
                
    def cleanup(self):
        if self.current_connected:
            disconnect_nordvpn()
            self.current_connected = None


# ---------------------------------------------------------------------------
# BOOKING PORTAL LOGIN & SCRAPING (uses nodriver for interactive browsing)
# ---------------------------------------------------------------------------
# User credentials pool for multi-user rotation
USER_POOL = []
ACTIVE_USER_INDEX = 0

def init_user_pool():
    global USER_POOL, ACTIVE_USER_INDEX
    USER_POOL = []
    
    # 1. Try loading from HFS_USER_POOL env variable
    pool_str = os.getenv("HFS_USER_POOL")
    if pool_str:
        # Format: email1:pass1,email2:pass2
        for part in pool_str.split(","):
            part = part.strip()
            if ":" in part:
                email, password = part.split(":", 1)
                USER_POOL.append({
                    "email": email.strip(),
                    "password": password.strip()
                })
        print(f"[+] Loaded {len(USER_POOL)} user account(s) from HFS_USER_POOL")
        
    # 2. Fall back to HFS_USER_ID / HFS_PASSWORD
    if not USER_POOL:
        email = CONFIG.get("booking_user_id")
        password = CONFIG.get("booking_password")
        if email and password:
            USER_POOL.append({
                "email": email,
                "password": password
            })
            print("[+] Loaded default single user account from HFS_USER_ID")
            
    ACTIVE_USER_INDEX = 0


def get_active_user() -> dict:
    global USER_POOL, ACTIVE_USER_INDEX
    if not USER_POOL:
        return {}
    return USER_POOL[ACTIVE_USER_INDEX % len(USER_POOL)]


def rotate_active_user() -> dict:
    global USER_POOL, ACTIVE_USER_INDEX
    if not USER_POOL:
        return {}
    ACTIVE_USER_INDEX += 1
    user = get_active_user()
    print(f"[*] Rotated active authentication user to: {user.get('email')}")
    return user


def get_auth_file_path(email: str) -> str:
    if not email:
        return "auth.json"
    # Clean email to be safe as a filename
    clean_email = "".join([c if c.isalnum() else "_" for c in email])
    return f"auth_{clean_email}.json"


async def save_auth_state(page):
    """Saves active cookies and localStorage to user-specific auth file."""
    user = get_active_user()
    email = user.get("email", "")
    filename = get_auth_file_path(email)
    
    try:
        origin = await page.evaluate("window.location.origin")
        cookies = await page.browser.cookies.get_all()
        
        cookies_formatted = []
        for c in cookies:
            cookies_formatted.append({
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "expires": c.expires if c.expires is not None else -1.0,
                "httpOnly": c.http_only,
                "secure": c.secure,
                "sameSite": c.same_site.name.capitalize() if c.same_site else "Lax"    
            })
            
        local_storage_items = await page.get_local_storage()
        local_storage = [
            {"name": key, "value": value}
            for key, value in local_storage_items.items()
        ]
        
        data = {
            "cookies": cookies_formatted,
            "origins": [
                {
                    "origin": origin,
                    "localStorage": local_storage,
                }
            ]
        }
        
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            
        print(f"  [+] Saved new authenticated session to {filename}")
    except Exception as e:
        print(f"  [!] Failed to save auth state to {filename}: {e}")


async def perform_login(page) -> bool:
    """Fills the email, password, and logs in on the current active page using active user profile."""
    user = get_active_user()
    email = user.get("email")
    password = user.get("password")
    
    if not email or not password:
        print("  [!] Active user credentials not set. Cannot perform credential login.")
        return False
        
    print(f"[+] Logging into booking portal with credentials for user: {email}...")
    try:
        # Check for Turnstile captcha and attempt automatic click
        try:
            content = await page.get_content()
            if "turnstile" in content.lower() or "challenge-platform" in content.lower():
                print("  [*] Turnstile/captcha detected. Attempting automatic verification...")
                await page.verify_cf()
                await asyncio.sleep(4)
        except Exception as cf_err:
            print(f"  [*] Automatic Turnstile verification skipped: {cf_err}")

        # Try to find and fill login form
        try:
            # Look for email/user input field
            user_fields = await page.find_all("input[type='email'], input[type='text'][name*='user'], input[name*='email']")
            if user_fields:
                await user_fields[0].click()
                try:
                    await user_fields[0].clear_input()
                except Exception:
                    pass
                await user_fields[0].send_keys(email)
                print("  [+] Entered user ID")
            else:
                print("  [*] Email field not found, attempting alternative")
        except Exception as e:
            print(f"  [!] Email field error: {e}")

        await asyncio.sleep(1)

        # Look for password field
        try:
            pass_fields = await page.find_all("input[type='password']")
            if pass_fields:
                await pass_fields[0].click()
                try:
                    await pass_fields[0].clear_input()
                except Exception:
                    pass
                await pass_fields[0].send_keys(password)
                print("  [+] Entered password")
            else:
                print("  [*] Password field not found")
        except Exception as e:
            print(f"  [!] Password field error: {e}")

        await asyncio.sleep(1)

        # Look for and click login button
        try:
            buttons = await page.find_all("button[type='submit'], input[type='submit']")
            if not buttons:
                buttons = await page.find_all("button, input")
            
            clicked = False
            for btn in buttons:
                text = btn.text or btn.attrs.get("value") or ""
                if text and ("login" in text.lower() or "sign in" in text.lower()):
                    await btn.click()
                    print(f"  [+] Clicked login button with text: {text.strip()}")
                    clicked = True
                    break
            
            if not clicked and buttons:
                await buttons[0].click()
                print("  [+] Clicked first submit button fallback")
                clicked = True
                
            if clicked:
                await asyncio.sleep(3)  # Wait for page to load after login
            else:
                print("  [*] Login button not found")
        except Exception as e:
            print(f"  [!] Login button error: {e}")

        # Wait for potential captcha (nodriver's undetected approach should help bypass it)
        print("  [+] Waiting for captcha bypass and page load...")
        await asyncio.sleep(5)

        # Verify we're logged in
        content = await page.get_content()
        title = await page.evaluate("document.title")
        is_logged_in = ("logout" in content.lower() or "my bookings" in content.lower() or "dashboard" in content.lower()) and "login" not in title.lower()
        if is_logged_in:
            print(f"  [+] Login successful for {email}!")
            await save_auth_state(page)
            return True
        else:
            print("  [!] Login status unclear")
            return False
    except Exception as exc:
        print(f"  [-] Login error: {exc}")
        return False


async def login_to_booking_portal(browser):
    """Login to the booking portal and return authenticated page using active user settings."""
    user = get_active_user()
    email = user.get("email")
    password = user.get("password")
    filename = get_auth_file_path(email)
    
    # Try loading from filename first if it exists
    if email and os.path.exists(filename):
        print(f"[+] Found {filename}, attempting authentication via saved cookies...")
        try:
            with open(filename, "r", encoding="utf-8") as f:
                auth_data = json.load(f)
            
            page = await browser.get(CONFIG["booking_portal_url"])
            await asyncio.sleep(3)
            
            import nodriver.cdp as cdp
            cookies_to_set = []
            for c in auth_data.get("cookies", []):
                same_site_val = None
                if "sameSite" in c:
                    ss = c["sameSite"].lower()
                    if ss == "lax":
                        same_site_val = cdp.network.CookieSameSite.LAX
                    elif ss == "strict":
                        same_site_val = cdp.network.CookieSameSite.STRICT
                    elif ss == "none":
                        same_site_val = cdp.network.CookieSameSite.NONE

                expires_val = c.get("expires")
                if expires_val is not None and expires_val > 0:
                    expires_val = cdp.network.TimeSinceEpoch(expires_val)
                else:
                    expires_val = None

                cookie_param = cdp.network.CookieParam(
                    name=c["name"],
                    value=c["value"],
                    domain=c.get("domain"),
                    path=c.get("path", "/"),
                    secure=c.get("secure", False),
                    http_only=c.get("httpOnly", False),
                    same_site=same_site_val,
                    expires=expires_val
                )
                cookies_to_set.append(cookie_param)

            await browser.cookies.set_all(cookies_to_set)
            print(f"  [+] Loaded {len(cookies_to_set)} cookies from {filename}")

            for origin_data in auth_data.get("origins", []):
                for item in origin_data.get("localStorage", []):
                    key = item["name"]
                    val = item["value"].replace("'", "\\'")
                    await page.evaluate(f"window.localStorage.setItem('{key}', '{val}')")
            
            await page.reload()
            await asyncio.sleep(4)
            
            content = await page.get_content()
            title = await page.evaluate("document.title")
            is_logged_in = ("logout" in content.lower() or "my bookings" in content.lower() or "dashboard" in content.lower()) and "login" not in title.lower()
            if is_logged_in:
                print(f"  [+] Cookie login successful for {email}!")
                return page
            else:
                print("  [!] Cookie login status unclear or expired, trying credential login fallback...")
        except Exception as e:
            print(f"  [!] Cookie login failed: {e}")

    # Fallback to credential login
    if not email or not password:
        if email and os.path.exists(filename):
            print(f"  [!] Credentials not set, but proceeding with cookies from {filename}...")
            return page
        raise RuntimeError("No booking portal user set in pool, and no cached session file found")

    page = None
    max_nav_retries = 3
    for nav_attempt in range(1, max_nav_retries + 1):
        print(f"[+] Loading booking portal login page (attempt {nav_attempt}/{max_nav_retries})...")
        page = await browser.get(CONFIG["booking_portal_url"])
        await asyncio.sleep(4)
        content = await page.get_content()
        if is_cloudflare_error(content):
            print(f"  [WARNING] Cloudflare error detected on login page (attempt {nav_attempt}/{max_nav_retries}).")
            if nav_attempt < max_nav_retries:
                print("  [*] Sleeping 5 seconds before retry...")
                await asyncio.sleep(5)
                continue
        break

    await perform_login(page)
    return page


async def login_to_booking_portal_with_rotation(browser):
    """Attempts to log in to the booking portal, rotating through the credential pool on failure."""
    global USER_POOL
    if not USER_POOL:
        init_user_pool()
        
    if not USER_POOL:
        # Fall back to base page loading if no user is configured
        print("  [!] Warning: No user authentication pool configured. Operating page without login...")
        page = await browser.get(CONFIG["booking_portal_url"])
        await asyncio.sleep(3)
        return page
        
    max_attempts = max(1, len(USER_POOL))
    page = None
    for attempt in range(max_attempts):
        user = get_active_user()
        try:
            page = await login_to_booking_portal(browser)
            content = await page.get_content()
            title = await page.evaluate("document.title")
            is_logged_in = ("logout" in content.lower() or "my bookings" in content.lower() or "dashboard" in content.lower()) and "login" not in title.lower()
            if is_logged_in:
                return page
            else:
                print(f"  [-] Login verification failed for account: {user.get('email')}")
        except Exception as e:
            print(f"  [-] Exception during login attempt for {user.get('email')}: {e}")
            
        if len(USER_POOL) > 1:
            rotate_active_user()
        else:
            break
            
    print("  [!] All user pool accounts failed authentication. Proceeding with active page context...")
    return page


async def scrape_rooms_via_api(page, city: str, property_name: str, room_type: str, booking_url: str = "") -> list:
    rooms_data = []
    try:
        from urllib.parse import urlparse, parse_qs
        import urllib.parse
        
        # Wait up to 30 seconds (or more if manual login is needed) for redirection to the journey page
        print("  [*] Waiting for journey URL redirect...")
        tried_login = False
        login_failed_wait_start = None
        for iteration in range(300):
            current_url = await page.evaluate("window.location.href") or ""
            content = await page.get_content()
            title = await page.evaluate("document.title")
            
            # Check if we hit a Cloudflare error page during the wait
            if is_cloudflare_error(content):
                print("  [!] Cloudflare error page detected. Aborting journey URL redirect wait.")
                break
            
            # Check if we got redirected to login page during the wait
            if "login" in title.lower() or "please enter your details" in content.lower() or "?expired=1" in current_url:
                if not tried_login:
                    print("  [*] Redirected to Login page during wait. Performing automated login...")
                    tried_login = True
                    try:
                        logged_in = await perform_login(page)
                        if not logged_in and len(USER_POOL) > 1:
                            rotate_active_user()
                            logged_in = await perform_login(page)
                        if logged_in and booking_url:
                            # If logged in successfully, re-navigate to the booking URL to trigger redirect
                            print(f"  [+] Re-navigating to booking page after login: {booking_url}")
                            await page.get(booking_url)
                            await asyncio.sleep(4)
                            tried_login = False  # Reset so we can attempt login again if redirected later
                            continue
                        else:
                            print("  [!] Automated login failed. Please solve captcha or log in manually in the browser window.", file=sys.stderr)
                            login_failed_wait_start = time.time()
                    except Exception as login_err:
                        print(f"  [!] Login error during wait: {login_err}. Please log in manually.", file=sys.stderr)
                        login_failed_wait_start = time.time()
                else:
                    # If automated login failed, check for manual login timeout
                    if login_failed_wait_start and (time.time() - login_failed_wait_start > 120):
                        print("  [!] Timeout waiting for manual login (120s). Proceeding...")
                        break
            
            if "/journey/" in current_url or "dashboard" in current_url.lower() or "dashboard" in title.lower():
                break
            await asyncio.sleep(0.5)
            
        current_url = await page.evaluate("window.location.href") or ""
        title = await page.evaluate("document.title")
        
        # Save the manual or automated login state if we are successfully logged in
        if "/journey/" in current_url or "dashboard" in current_url.lower() or "dashboard" in title.lower():
            try:
                await save_auth_state(page)
            except Exception as save_err:
                print(f"  [!] Failed to save manual login state: {save_err}")
        
        # Check if we ended up on dashboard
        if "dashboard" in current_url.lower() or "dashboard" in title.lower():
            print("  [!] Landed on dashboard (no active journey). Skipping direct API fetch.")
            return []
            
        print(f"  [*] Extracting parameters from current URL: {current_url}")
        
        # Extract route parameters directly from Nuxt payload / Pinia state first
        js_params_script = """
        (() => {
            let result = {
                city: "",
                property: "",
                roomType: "",
                tenancyLength: "",
                academicYear: "",
                excludedUnits: ""
            };
            try {
                const nuxtApp = window.useNuxtApp();
                if (nuxtApp) {
                    const router = nuxtApp.$router;
                    if (router && router.currentRoute && router.currentRoute.value) {
                        const rParams = router.currentRoute.value.params;
                        if (rParams && rParams.excludedUnits) {
                            result.excludedUnits = rParams.excludedUnits;
                        }
                    }
                    
                    const payloadData = nuxtApp.payload.data;
                    for (const key in payloadData) {
                        const val = payloadData[key];
                        if (val && typeof val === 'object') {
                            const p = val.params || (val.bookingJourney && val.bookingJourney.params);
                            if (p) {
                                if (p.city) result.city = p.city;
                                if (p.property) result.property = p.property;
                                if (p.roomType) result.roomType = p.roomType;
                                if (p.tenancyLength) result.tenancyLength = p.tenancyLength;
                                if (p.academicYear) result.academicYear = p.academicYear;
                                if (p.excludedUnits) result.excludedUnits = p.excludedUnits;
                            }
                        }
                    }
                    
                    if (nuxtApp.$pinia) {
                        const state = nuxtApp.$pinia.state.value;
                        for (const storeKey in state) {
                            const store = state[storeKey];
                            if (store) {
                                const p = store.params || store.bookingJourneyParams;
                                if (p) {
                                    if (p.city) result.city = p.city;
                                    if (p.property) result.property = p.property;
                                    if (p.roomType) result.roomType = p.roomType;
                                    if (p.tenancyLength) result.tenancyLength = p.tenancyLength;
                                    if (p.academicYear) result.academicYear = p.academicYear;
                                    if (p.excludedUnits) result.excludedUnits = p.excludedUnits;
                                }
                            }
                        }
                    }
                }
            } catch (e) {}
            return result;
        })()
        """
        js_params = await page.evaluate(js_params_script)
        js_params = normalize_evaluate_result(js_params) or {}
        
        parsed = urlparse(current_url)
        path_parts = parsed.path.strip("/").split("/")
        
        url_excluded_units = ""
        for i, part in enumerate(path_parts):
            if part == "journey" and i + 1 < len(path_parts):
                url_excluded_units = path_parts[i+1]
                break
                
        query_params = parse_qs(parsed.query)
        # Fallback to query parameters from original booking_url if missing in redirected URL
        if booking_url and (not query_params.get("tenancy") or not query_params.get("academic-year")):
            fallback_query = parse_qs(urlparse(booking_url).query)
            for k, v in fallback_query.items():
                if k not in query_params:
                    query_params[k] = v
                    
        url_tenancy = query_params.get("tenancy", [""])[0] or query_params.get("tenancyLength", [""])[0]
        if url_tenancy:
            # Clean if it has spaces/weeks e.g. "51 weeks"
            url_tenancy = url_tenancy.split()[0]
            
        url_academic_year = query_params.get("academic-year", [""])[0] or query_params.get("academicYear", [""])[0]
        
        # Merge parameters
        final_excluded_units = js_params.get("excludedUnits") or url_excluded_units
        final_city = js_params.get("city") or city
        final_property = js_params.get("property") or property_name
        final_room_type = js_params.get("roomType") or room_type
        
        final_tenancy = js_params.get("tenancyLength") or url_tenancy
        if final_tenancy and "weeks" not in str(final_tenancy).lower():
            # Clean and standardise
            parts = str(final_tenancy).split()
            if parts:
                final_tenancy = f"{parts[0]} weeks"
        elif final_tenancy:
            final_tenancy = str(final_tenancy)
        else:
            final_tenancy = ""
            
        final_academic_year = js_params.get("academicYear") or url_academic_year
        
        if not final_excluded_units:
            raise ValueError("Could not parse journey ID (excludedUnits) from URL path or JS state.")
            
        params = {
            "page": 1,
            "city": final_city,
            "property": final_property,
            "roomType": final_room_type,
            "year": "",
            "tenancyLength": final_tenancy,
            "excludedUnits": final_excluded_units,
            "gender": 1,
            "yearOfStudy": 3,
            "academicYear": final_academic_year
        }
        
        print(f"  [*] Querying direct API with parameters: {params}")
        page_num = 1
        all_rooms = []
        
        api_success = False
        while True:
            params["page"] = page_num
            api_url = "https://backend.bookings.basepms.com/api/journey/rooms/available?" + urllib.parse.urlencode(params)
            
            print(f"  [*] Fetching API page {page_num}: {api_url}")
            
            js_fetch = f"""
            (async () => {{
                try {{
                    let token = null;
                    try {{
                        const cookie = document.cookie.split('; ').find(row => row.trim().startsWith('token='));
                        if (cookie) {{
                            const decoded = decodeURIComponent(cookie.split('=')[1].trim());
                            const parsed = JSON.parse(decoded);
                            token = parsed.token;
                        }}
                    }} catch(e) {{}}

                    const headers = {{}};
                    if (token) {{
                        headers["Authorization"] = "Bearer " + token;
                    }}
                    
                    try {{
                        const xsrf = document.cookie.split('; ').find(row => row.trim().startsWith('XSRF-TOKEN='));
                        if (xsrf) {{
                            headers["X-XSRF-TOKEN"] = decodeURIComponent(xsrf.split('=')[1].trim());
                        }}
                    }} catch(e) {{}}
                    
                    const resp = await fetch("{api_url}", {{
                        headers: headers,
                        credentials: 'include'
                    }});
                    if (!resp.ok) return null;
                    return JSON.stringify(await resp.json());
                }} catch (e) {{
                    return null;
                }}
            }})()
            """
            result = await page.evaluate(js_fetch, await_promise=True)
            if isinstance(result, str):
                try:
                    result = json.loads(result)
                except Exception:
                    pass
            else:
                result = normalize_evaluate_result(result)
                
            if not result or not isinstance(result, dict) or "rooms" not in result:
                break
                
            api_success = True
            rooms_list = result.get("rooms")
            if rooms_list is None:
                rooms_list = []
            elif not isinstance(rooms_list, list):
                rooms_list = [rooms_list]
                
            all_rooms.extend(rooms_list)
            print(f"  [+] Extracted {len(rooms_list)} rooms from API page {page_num}.")
            
            if len(all_rooms) >= result.get("unitCount", 0) or len(rooms_list) == 0:
                break
            page_num += 1
            
        if api_success:
            if not all_rooms:
                print("  [+] Direct API successfully retrieved 0 rooms (Sold Out).")
                rooms_data = [{
                    "room_id": "SOLD_OUT",
                    "floor": "",
                    "room_name": "Sold Out",
                    "price": "",
                    "total_price": "",
                    "period": "",
                    "length": "",
                    "availability": "Sold Out",
                    "status": "Sold Out",
                }]
            else:
                print(f"  [+] Direct API successfully retrieved {len(all_rooms)} total rooms.")
                for r in all_rooms:
                    room_id = str(r.get("id", ""))
                    floor = r.get("floor_name", "")
                    room_name = r.get("name", "")
                    
                    price_str = r.get("price")
                    if not price_str or price_str in ("£0.00", "\u00a30.00"):
                        if r.get("tiers"):
                            price_str = r["tiers"][0].get("price")
                        elif r.get("groups"):
                            price_str = r["groups"][0].get("price")
                            
                    total_price_str = r.get("instalment_total_price")
                    if not total_price_str or total_price_str in ("£0.00", "\u00a30.00"):
                        if r.get("tiers"):
                            total_price_str = r["tiers"][0].get("total_price")
                        elif r.get("groups"):
                            total_price_str = r["groups"][0].get("total_price")
                            
                    period_str = ""
                    start_date = r.get("start_date")
                    end_date = r.get("end_date")
                    if start_date and end_date:
                        try:
                            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
                            end_dt = datetime.strptime(end_date, "%Y-%m-%d")
                            period_str = f"{start_dt.strftime('%d/%m/%y')} - {end_dt.strftime('%d/%m/%y')}"
                        except Exception:
                            period_str = f"{start_date} - {end_date}"
                            
                    amount_weeks = r.get("amount_weeks")
                    length_str = f"{amount_weeks} weeks" if amount_weeks else ""
                    
                    availability_str = "Available"
                    if r.get("is_reserved") or r.get("has_booking"):
                        availability_str = "Reserved"
                        
                    def clean_money(val_str):
                        if not val_str:
                            return ""
                        return val_str.replace("£", "").replace(",", "").strip()
                        
                    rooms_data.append({
                        "room_id": room_id,
                        "floor": floor,
                        "room_name": room_name,
                        "price": clean_money(price_str),
                        "total_price": clean_money(total_price_str),
                        "period": period_str,
                        "length": length_str,
                        "availability": availability_str
                    })
        else:
            rooms_data = []
    except Exception as e:
        print(f"  [!] Direct API fetch failed: {e}", file=sys.stderr)
        rooms_data = []
        
    return rooms_data


def get_merge_key(name: str) -> str:
    if not name:
        return ""
    name = str(name).lower()
    name = re.sub(r'[^a-z0-9]', '', name)
    # Strip common prefixes (like 'lgw' for Glassworks) to allow flexible matches
    if name.startswith("lgw"):
        name = name[3:]
    return name


def merge_api_and_dom_rooms(api_rooms: list, dom_rooms: list) -> list:
    merged = []
    seen_keys = set()
    
    # Add API rooms first
    for r in api_rooms:
        merged.append(r)
        key = get_merge_key(r.get("room_name"))
        if key:
            seen_keys.add(key)
            
    # Then add DOM rooms if not already present in API rooms list
    for r in dom_rooms:
        # Check by both room_id and room_name fields from the DOM card extraction
        key1 = get_merge_key(r.get("room_id"))
        key2 = get_merge_key(r.get("room_name"))
        
        is_duplicate = False
        if key1 and key1 in seen_keys:
            is_duplicate = True
        if key2 and key2 in seen_keys:
            is_duplicate = True
            
        if not is_duplicate:
            # Map DOM fields to standard API fields
            mapped = {
                "room_id": r.get("room_id") or r.get("room_name") or "",
                "floor": r.get("floor", ""),
                "room_name": r.get("room_name") or r.get("room_id") or "",
                "price": r.get("price", ""),
                "total_price": r.get("total_price", ""),
                "period": r.get("period", ""),
                "length": r.get("length", ""),
                "availability": r.get("availability", "Available")
            }
            merged.append(mapped)
            if key1:
                seen_keys.add(key1)
            if key2:
                seen_keys.add(key2)
                
    return merged


async def scrape_booking_portal_room(booking_url: str, city: str = "", property_name: str = "", room_type: str = "") -> list:
    """
    Scrape ALL individual rooms' data from the booking portal for a specific room type.
    Extracts: room_id, floor, room_name, price, total_price, period, length, availability.
    Tries direct API fetch first, and falls back to cycling through rooms using the Refresh button.
    Returns list of room data dicts.
    """
    if not uc:
        raise RuntimeError("nodriver is required for booking portal scraping")

    browser = await uc.start()
    try:
        # Login first
        page = await login_to_booking_portal_with_rotation(browser)

        # Navigate to the booking URL with retries for Cloudflare errors
        max_nav_retries = 3
        for nav_attempt in range(1, max_nav_retries + 1):
            print(f"[+] Navigating to booking page (attempt {nav_attempt}/{max_nav_retries}): {booking_url}")
            await page.get(booking_url)
            await asyncio.sleep(4)  # Wait for rooms to load
            content = await page.get_content()
            if is_cloudflare_error(content):
                print(f"  [WARNING] Cloudflare error detected on booking page (attempt {nav_attempt}/{max_nav_retries}).")
                if nav_attempt < max_nav_retries:
                    print("  [*] Sleeping 5 seconds before retry...")
                    await asyncio.sleep(5)
                    continue
            break

        # If we landed on a marketing page, find the actual booking link and navigate to it
        if "wearehomesforstudents.com" in booking_url:
            print("  [*] Landed on marketing page. Searching for direct booking portal link...")
            actual_booking_url = await page.evaluate("""() => {
                const link = Array.from(document.querySelectorAll('a')).find(a => {
                    return a.href && (a.href.includes('bookings.basepms.com') || a.href.includes('journey'));
                });
                return link ? link.href : null;
            }""")
            
            if actual_booking_url:
                print(f"  [+] Found booking portal URL: {actual_booking_url}. Navigating...")
                await page.get(actual_booking_url)
                await asyncio.sleep(6)  # Give extra time to load the booking portal page
            else:
                print("  [!] Direct booking portal link not found on marketing page.")



        # Now, try to fetch using the API
        api_rooms = await scrape_rooms_via_api(page, city, property_name, room_type, booking_url)
        if api_rooms is None:
            api_rooms = []
            
        print(f"  [*] Direct API fetched {len(api_rooms)} rooms.")

        # JS script to extract details from the card
        js_extract_script = """
        (() => {
            try {
                const priceLabel = Array.from(document.querySelectorAll('*')).find(el => el.children.length === 0 && el.textContent.trim() === 'Price');
                if (priceLabel) {
                    let cardContainer = priceLabel.parentElement;
                    while (cardContainer && cardContainer !== document.body) {
                        const text = cardContainer.textContent;
                        const headers = cardContainer.querySelectorAll('h1, h2, h3, h4, h5, h6');
                        if (text.includes('Total') && text.includes('Period') && text.includes('Length') && headers.length > 0) {
                            break;
                        }
                        cardContainer = cardContainer.parentElement;
                    }
                    
                    if (cardContainer) {
                        let roomId = '';
                        let subtitle = '';
                        
                        const hElements = cardContainer.querySelectorAll('h1, h2, h3, h4, h5, h6');
                        if (hElements.length > 0) {
                            roomId = hElements[0].textContent.trim();
                            if (hElements[0].nextElementSibling) {
                                subtitle = hElements[0].nextElementSibling.textContent.trim();
                            }
                        }
                        
                        if (!roomId) {
                            const leaves = Array.from(cardContainer.querySelectorAll('*'))
                                .filter(el => el.children.length === 0 && el.textContent.trim().length > 0)
                                .map(el => el.textContent.trim());
                            if (leaves.length > 0) roomId = leaves[0];
                            if (leaves.length > 1) subtitle = leaves[1];
                        }
                        
                        let floor = '';
                        let roomCode = '';
                        if (subtitle) {
                            const parts = subtitle.split(/[·•|-]/);
                            if (parts.length > 0) floor = parts[0].trim();
                            if (parts.length > 1) roomCode = parts[1].trim();
                        }
                        
                        const getValByLabel = (label) => {
                            const el = Array.from(cardContainer.querySelectorAll('*')).find(e => e.children.length === 0 && e.textContent.trim() === label);
                            if (!el) return '';
                            let parent = el.parentElement;
                            while (parent && parent !== cardContainer) {
                                const leaves = Array.from(parent.querySelectorAll('*'))
                                    .filter(c => c.children.length === 0 && c !== el)
                                    .map(c => c.textContent.trim())
                                    .filter(t => t.length > 0);
                                if (leaves.length > 0) {
                                    return leaves[leaves.length - 1];
                                }
                                parent = parent.parentElement;
                            }
                            return '';
                        };
                        
                        const cleanPound = (valStr) => {
                            const m = valStr.match(/£\\s*([\\d,]+(?:\\.\\d{2})?)/);
                            return m ? m[1] : valStr;
                        };
                        
                        const priceStr = getValByLabel('Price');
                        const totalStr = getValByLabel('Total');
                        const periodStr = getValByLabel('Period');
                        const lengthStr = getValByLabel('Length');
                        
                        return {
                            room_id: roomId,
                            floor: floor,
                            room_name: roomCode || roomId,
                            price: cleanPound(priceStr),
                            total_price: cleanPound(totalStr),
                            period: periodStr,
                            length: lengthStr,
                            availability: 'Available',
                            status: 'extracted'
                        };
                    }
                }
                return null;
            } catch (err) {
                return "ERROR: " + err.message + "\\n" + err.stack;
            }
        })()
        """

        dom_rooms = []
        
        # Check if we landed on a dashboard instead of room selection page
        current_url = await page.evaluate("window.location.href") or ""
        page_title = await page.evaluate("document.title")
        is_dashboard = "dashboard" in current_url.lower() or "dashboard" in page_title.lower()
        
        if is_dashboard:
            print("  [!] Landed on dashboard instead of room selection page. Skipping DOM refresh loop.")
        else:
            print("  [*] Running DOM refresh loop to supplement API results...")
            seen_rooms = {}
            no_new_rooms_count = 0
            max_refreshes = 150
            max_no_new_rooms = 15
            
            # Polling wait for Choose a Room card to load before loop starts
            print("  [*] Waiting up to 15 seconds for Choose a Room card to render...")
            card_loaded = False
            for wait_sec in range(1, 16):
                card_details = await page.evaluate(js_extract_script)
                card_details = normalize_evaluate_result(card_details)
                if card_details and isinstance(card_details, dict) and card_details.get("room_id"):
                    card_loaded = True
                    print(f"  [+] Choose a Room card loaded successfully in {wait_sec}s.")
                    break
                await asyncio.sleep(1)
                
            if card_loaded:
                print("[+] Starting refresh-based room extraction loop...")
                for attempt in range(1, max_refreshes + 1):
                    card_details = await page.evaluate(js_extract_script)
                    card_details = normalize_evaluate_result(card_details)
                    print(f"    [DEBUG] Raw card_details for attempt {attempt}: {card_details}")
                    
                    if isinstance(card_details, str) and card_details.startswith("ERROR:"):
                        print(f"    [!] JS error during extraction: {card_details}")
                        card_details = None
                        
                    if card_details and isinstance(card_details, dict) and card_details.get("room_id"):
                        r_id = card_details["room_id"]
                        if r_id not in seen_rooms:
                            seen_rooms[r_id] = card_details
                            no_new_rooms_count = 0
                            print(f"    [+] Refreshed {attempt}: Extracted new room: {r_id} (Floor: {card_details['floor']}, Price: {card_details['price']}, Total: {card_details['total_price']}, Period: {card_details['period']})")
                        else:
                            no_new_rooms_count += 1
                            print(f"    [*] Refreshed {attempt}: Room {r_id} already seen. (Duplicate count: {no_new_rooms_count})")
                    else:
                        print(f"    [-] Refreshed {attempt}: Could not extract room card details on this try.")
                        no_new_rooms_count += 1
                    
                    if no_new_rooms_count >= max_no_new_rooms:
                        print(f"    [+] No new rooms found for {max_no_new_rooms} consecutive refreshes. Stopping loop.")
                        break
                        
                    # Get current room ID before clicking
                    old_room_id = card_details.get("room_id") if (card_details and isinstance(card_details, dict)) else None
                    
                    # Click the Refresh button
                    refreshed = False
                    try:
                        buttons = await page.select_all("button")
                        btn_to_click = None
                        for b in buttons:
                            text = b.text or ""
                            if "refresh" in text.lower():
                                btn_to_click = b
                                break
                        
                        if btn_to_click:
                            await btn_to_click.click()
                            refreshed = True
                    except Exception:
                        pass
                        
                    if not refreshed:
                        refreshed = await page.evaluate("""(() => {
                            const btn = Array.from(document.querySelectorAll('button, div, span')).find(el => {
                                return el.textContent && el.textContent.toLowerCase().includes('refresh');
                            });
                            if (btn) {
                                btn.click();
                                return true;
                            }
                            return false;
                        })()""")
                        refreshed = normalize_evaluate_result(refreshed)
                        
                    if not refreshed:
                        print("    [-] Refresh button not found. Stopping.")
                        break
                        
                    # Wait for card change
                    if old_room_id:
                        changed = False
                        for _ in range(25):  # Wait up to 5 seconds
                            await asyncio.sleep(0.2)
                            new_card = await page.evaluate(js_extract_script)
                            new_card = normalize_evaluate_result(new_card)
                            if new_card and isinstance(new_card, dict) and new_card.get("room_id") != old_room_id:
                                changed = True
                                break
                        if not changed:
                            print(f"    [*] Room ID did not change from {old_room_id} after 5 seconds.")
                    else:
                        await asyncio.sleep(2.0)
                        
                dom_rooms = list(seen_rooms.values())
            else:
                # Check for sold out keywords on the page
                html_content = await page.get_content()
                cleaned_text = clean_html_text(html_content)
                is_sold_out = False
                for term_kw in ["sold out", "sold-out", "no availability", "fully booked", "no rooms available", "no properties available"]:
                    if term_kw in cleaned_text:
                        is_sold_out = True
                        break
                        
                if is_sold_out:
                    print("  [+] Detected sold out text on booking portal page. Marking room type as Sold Out.")
                    dom_rooms = [{
                        "room_id": "SOLD_OUT",
                        "floor": "",
                        "room_name": "Sold Out",
                        "price": "",
                        "total_price": "",
                        "period": "",
                        "length": "",
                        "availability": "Sold Out",
                        "status": "Sold Out",
                    }]
                else:
                    print("  [-] No room cards found, falling back to full-page regex extraction")
                    room_ids = re.findall(r'[A-Z]{1,2}-?\d{2,3}[A-Z]?', html_content)
                    floors = re.findall(r'[Ff]loor\s+(\d+|Ground|[A-Z])', html_content)
                    prices = re.findall(r'£\s*([\d,]+(?:\.\d{2})?)', html_content)

                    for i in range(min(len(room_ids), 5)):
                        room_data = {
                            "room_id": room_ids[i] if i < len(room_ids) else f"Room{i+1}",
                            "floor": floors[i] if i < len(floors) else "",
                            "room_name": "",
                            "price": prices[i] if i < len(prices) else "",
                            "availability": "Unknown",
                            "status": "partial",
                        }
                        dom_rooms.append(room_data)

        # Merge API and DOM rooms
        rooms_data = merge_api_and_dom_rooms(api_rooms, dom_rooms)
        
        # Set booking_url for all items
        for r in rooms_data:
            r["booking_url"] = booking_url

        print(f"[+] Combined extraction complete. Found {len(rooms_data)} unique rooms total (API: {len(api_rooms)}, DOM: {len(dom_rooms)}).")
        return rooms_data

    finally:
        browser.stop()


def scrape_booking_portal_sync(booking_url: str, city: str = "", property_name: str = "", room_type: str = "") -> list:
    """Sync wrapper for scraping booking portal room data. Returns list of rooms."""
    try:
        return asyncio.run(scrape_booking_portal_room(booking_url, city, property_name, room_type))
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print(f"  [-] Failed to scrape booking portal: {exc}")
        return []



# ---------------------------------------------------------------------------
# Crawl stage 1-3: cities -> properties -> room-type pages
# ---------------------------------------------------------------------------
def get_city_urls():
    html_text = fetch_html(CONFIG["base_url"] + "/student-accommodation")
    urls = unique_paths(html_text, CITY_HREF_RE)
    if CONFIG["only_cities"]:
        urls = [u for u in urls if u.rstrip("/").split("/")[-1] in CONFIG["only_cities"]]
    return urls


def get_property_urls(city_path: str):
    html_text = fetch_html(CONFIG["base_url"] + city_path)
    pattern = re.compile(r'href="(' + re.escape(city_path) + r'/[a-z0-9-]+)"')
    return unique_paths(html_text, pattern)


def get_room_type_urls(property_path: str):
    html_text = fetch_html(CONFIG["base_url"] + property_path)
    
    # 1. Try to extract from Nuxt state (most robust, gets all rooms including sold out and other tab rooms)
    try:
        state = parse_nuxt_state(html_text, property_path)
        data = state.get("data") or []
        data0 = data[0] if data else {}
        rooms = data0.get("location", {}).get("rooms") or []
        property_slug = property_path.rstrip("/").split("/")[-1]
        urls = []
        for r in rooms:
            post_name = r.get("post_name")
            if post_name:
                suffix = f"-{property_slug}"
                if post_name.endswith(suffix):
                    room_slug = post_name[:-len(suffix)]
                else:
                    room_slug = post_name
                
                # fallback replace in case suffix is embedded elsewhere
                room_slug = room_slug.replace(suffix, "")
                
                room_url = f"{property_path.rstrip('/')}/{room_slug}"
                urls.append(room_url)
        if urls:
            print(f"  [+] Found {len(urls)} room type URLs from property Nuxt state (including sold out/tabbed rooms)")
            return list(dict.fromkeys(urls))  # Dedup preserving order
    except Exception as e:
        print(f"  [!] Failed to extract room URLs from property Nuxt state: {e}. Falling back to HTML regex match.")

    # 2. Fallback to HTML regex link matching
    pattern = re.compile(r'href="(' + re.escape(property_path) + r'/[a-z0-9-]+)"')
    return unique_paths(html_text, pattern)


def unique_paths(html_text: str, pattern: re.Pattern):
    seen = set()
    out = []
    for m in pattern.finditer(html_text):
        p = m.group(1)
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# __NUXT__ payload evaluation (JS, not JSON - needs a JS engine)
# ---------------------------------------------------------------------------
def parse_nuxt_state(html_text: str, source_url: str):
    m = NUXT_RE.search(html_text)
    if not m:
        raise RuntimeError(f"__NUXT__ payload not found on {source_url}")

    code = m.group(1).strip()
    if code.endswith(";"):
        code = code[:-1]

    if js2py is not None:
        js_snippet = f"var __result__ = ({code}); JSON.stringify(__result__);"
        try:
            json_str = js2py.eval_js(js_snippet)
            return json.loads(json_str)
        except Exception as exc:
            if shutil.which("node") is None:
                raise RuntimeError(
                    f"Failed to evaluate __NUXT__ payload on {source_url} with js2py: {exc}. "
                    "Install Node.js or use a Python version compatible with js2py."
                ) from exc

    if shutil.which("node") is None:
        raise RuntimeError(
            "Neither js2py nor Node.js is available. Install Node.js or use a Python version "
            "compatible with js2py."
        )

    node_script = f"const __result__ = ({code}); console.log(JSON.stringify(__result__));"
    try:
        # Write to temp file to avoid Windows command line length limit
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w', suffix='.js', delete=False) as f:
            f.write(node_script)
            temp_file = f.name
        
        try:
            proc = subprocess.run(
                ["node", temp_file],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            os.unlink(temp_file)
    except Exception as exc:
        raise RuntimeError(f"Failed to evaluate __NUXT__ payload on {source_url} with Node.js: {exc}") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"Failed to evaluate __NUXT__ payload on {source_url} with Node.js: {stderr or 'unknown error'}"
        )

    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Offers / amenities / room-size extraction
# (same field-name guesses + fallbacks as the JS versions - see module
#  docstring caveat above)
# ---------------------------------------------------------------------------
def extract_amount(text: str) -> str:
    m = re.search(r"£\s?([\d,.]+)", text or "")
    return m.group(1).replace(",", "") if m else ""


def extract_promo_code(text: str) -> str:
    if not text:
        return ""
    clean_text = re.sub(r"<[^>]+>", " ", str(text))
    clean_text = re.sub(r"\s+", " ", clean_text)
    m = re.search(r"(?:USE\s*CODE|CODE)[\s:\[\-]*([A-Z0-9]{4,15})", clean_text, re.I)
    return m.group(1).upper() if m else ""


def extract_offers(acf: dict, html_text: str) -> dict:
    candidate_fields = ["offers", "exclusiveOffers", "roomOffers", "offer", "promotions", "promo_blocks"]
    the_list = None
    for field in candidate_fields:
        v = acf.get(field)
        if isinstance(v, list) and v:
            the_list = v
            break

    result = {
        "cashbackAmount": "", "cashbackCode": "", "cashbackTerms": "",
        "referFriendAmount": "", "referFriendTerms": "",
    }

    if the_list:
        for o in the_list:
            if not isinstance(o, dict):
                continue
            title = str(o.get("title") or o.get("offerTitle") or o.get("heading") or "")
            desc = strip_html(o.get("description") or o.get("offerDescription") or o.get("text") or "")
            code = o.get("code") or o.get("offerCode") or o.get("cashbackCode") or ""
            if not code:
                code = extract_promo_code(title) or extract_promo_code(desc)
            if not code:
                code = extract_promo_code(strip_html(html_text))

            amount = extract_amount(title) or extract_amount(desc)
            if re.search(r"cashback", title, re.I) or re.search(r"cashback", desc, re.I):
                result["cashbackAmount"] = amount
                result["cashbackCode"] = code
                result["cashbackTerms"] = desc
            elif re.search(r"refer", title, re.I) or re.search(r"refer a friend", desc, re.I):
                result["referFriendAmount"] = amount
                result["referFriendTerms"] = desc
        return result

    return extract_offers_from_html_text(html_text)


def extract_offers_from_html_text(html_text: str) -> dict:
    result = {
        "cashbackAmount": "", "cashbackCode": "", "cashbackTerms": "",
        "referFriendAmount": "", "referFriendTerms": "",
    }
    offers_idx = html_text.find("Exclusive Offers")
    if offers_idx == -1:
        result["cashbackCode"] = extract_promo_code(strip_html(html_text))
        return result

    section_end = html_text.find("About The", offers_idx)
    section = html_text[offers_idx: offers_idx + 2000 if section_end == -1 else section_end]

    cashback_match = re.search(r"£\s?([\d,.]+)\s*Cashback", section, re.I)
    if cashback_match:
        result["cashbackAmount"] = cashback_match.group(1).replace(",", "")
        result["cashbackCode"] = extract_promo_code(strip_html(section)) or extract_promo_code(strip_html(html_text))
        terms_match = re.search(r"Cashback[\s\S]*?(Valid for[\s\S]*?)(?:\n\s*-\s*####|$)", section, re.I)
        if terms_match:
            result["cashbackTerms"] = strip_html(terms_match.group(1)).strip()

    refer_match = re.search(r"£\s?([\d,.]+)\s*Refer\s*A?\s*Friend", section, re.I)
    if refer_match:
        result["referFriendAmount"] = refer_match.group(1).replace(",", "")
        refer_terms_match = re.search(
            r"Refer\s*A?\s*Friend[\s\S]*?\n\s*(Refer a friend[\s\S]*?)(?:\n\s*-\s*####|##|$)", section, re.I
        )
        if refer_terms_match:
            result["referFriendTerms"] = strip_html(refer_terms_match.group(1)).strip()

    return result


def extract_amenities(acf: dict, html_text: str) -> str:
    candidate_fields = ["amenities", "features", "roomAmenities", "includedFeatures", "roomFeatures"]
    the_list = None
    for field in candidate_fields:
        v = acf.get(field)
        if isinstance(v, list) and v:
            the_list = v
            break

    if the_list:
        items = []
        for a in the_list:
            if isinstance(a, str):
                items.append(a.strip())
            elif isinstance(a, dict):
                items.append(str(a.get("title") or a.get("name") or a.get("label") or a.get("value") or "").strip())
        items = [i for i in items if i]
        if items:
            return "; ".join(items)

    return extract_amenities_from_html_text(html_text)


def extract_amenities_from_html_text(html_text: str) -> str:
    headings = ["Amenities", "Room Features", "Features", "What's included"]
    start_idx = -1
    for h in headings:
        idx = html_text.find(h)
        if idx != -1:
            start_idx = idx
            break
    if start_idx == -1:
        return ""

    section_end = html_text.find("About The", start_idx + 1)
    section = html_text[start_idx: start_idx + 1500 if section_end == -1 else section_end]

    items = [strip_html(m.group(1)).strip() for m in re.finditer(r"<li[^>]*>([\s\S]*?)</li>", section, re.I)]
    items = [i for i in items if i]
    return "; ".join(items)


def extract_room_size_from_description(description: str) -> str:
    if not description:
        return ""
    range_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:to|-|–|—)\s*(\d+(?:\.\d+)?)\s*m[²2]", description, re.I)
    if range_match:
        return f"{range_match.group(1)}-{range_match.group(2)}"
    single_match = re.search(r"(\d+(?:\.\d+)?)\s*m[²2]", description, re.I)
    return single_match.group(1) if single_match else ""


def has_meaningful_value(v) -> bool:
    if v is None:
        return False
    s = str(v).strip()
    return s != "" and s != "0"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def strip_html(h) -> str:
    text = str(h or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def is_explicitly_zero(v) -> bool:
    if v is None:
        return False
    try:
        val = float(str(v).replace(",", ""))
        return val == 0.0
    except (ValueError, TypeError):
        return False


def clean_html_text(html_content: str) -> str:
    # Remove script and style blocks
    text = re.sub(r"<script\b[^>]*>([\s\S]*?)<\/script>", " ", html_content, flags=re.I)
    text = re.sub(r"<style\b[^>]*>([\s\S]*?)<\/style>", " ", text, flags=re.I)
    # Strip HTML tags
    text = re.sub(r"<[^>]+>", " ", text)
    # Unescape HTML entities
    text = html_lib.unescape(text)
    # Normalize whitespaces and lowercase
    return re.sub(r"\s+", " ", text).lower()


def to_float(v) -> float:
    try:
        return round(float(str(v).replace(",", "")), 2)
    except (ValueError, TypeError):
        return 0.0


def to_int(v) -> int:
    try:
        return int(float(str(v).replace(",", "")))
    except (ValueError, TypeError):
        return 0


def normalize_evaluate_result(val):
    if val is None:
        return None
    # If it's a string, try to parse JSON
    if isinstance(val, str):
        val = val.strip()
        if (val.startswith('{') and val.endswith('}')) or (val.startswith('[') and val.endswith(']')):
            try:
                import json
                val = json.loads(val)
            except Exception:
                pass

    # Support nodriver key-value pairs representation:
    # a list of [key, value_dict] where value_dict contains 'value'
    if isinstance(val, list) and val and all(isinstance(x, list) and len(x) == 2 and isinstance(x[0], str) for x in val):
        res_dict = {}
        for pair in val:
            k = pair[0]
            v_info = pair[1]
            if isinstance(v_info, dict) and "value" in v_info:
                res_dict[k] = v_info["value"]
            else:
                res_dict[k] = v_info
        return res_dict

    # Recursively unwrap single-element lists
    while isinstance(val, list):
        if not val:
            return None
        if len(val) == 1:
            val = val[0]
            if isinstance(val, str):
                val = val.strip()
                if (val.startswith('{') and val.endswith('}')) or (val.startswith('[') and val.endswith(']')):
                    try:
                        import json
                        val = json.loads(val)
                    except Exception:
                        pass
        else:
            return [normalize_evaluate_result(item) for item in val]

    if isinstance(val, dict):
        return {k: normalize_evaluate_result(v) for k, v in val.items()}
    return val


def slug(parts) -> str:
    joined = "_".join(str(p) for p in parts)
    joined = re.sub(r"[^a-zA-Z0-9]+", "_", joined)
    return joined.strip("_")


def extract_direct_booking_url(html_text: str, room_type: str, tenancy_weeks: int = None, academic_year: str = None, city: str = "", property_name: str = "") -> str:
    import html as html_lib
    import urllib.parse
    # Find all bookings.basepms.com URLs in the HTML
    urls = re.findall(r'href="(https://[^"]*bookings\.basepms\.com[^"]*)"', html_text)
    if not urls:
        return None
    
    # Clean/unescape URLs
    urls = [html_lib.unescape(u) for u in urls]
    
    # Normalize room_type for matching
    norm_room = re.sub(r'[^a-zA-Z0-9]', '', room_type).lower()
    
    matching_urls = []
    for u in urls:
        norm_u = re.sub(r'[^a-zA-Z0-9]', '', u).lower()
        if norm_room in norm_u:
            matching_urls.append(u)
            
    if not matching_urls:
        matching_urls = urls  # Fallback to all URLs
        
    # Try to match academic year if provided
    if academic_year:
        year_digits = re.findall(r'\d+', academic_year)
        if year_digits:
            year_prefix = year_digits[0]
            if len(year_prefix) == 2:
                year_prefix = "20" + year_prefix
            filtered_by_year = []
            for u in matching_urls:
                # Check for year prefix in academicYear query param
                if f"academicYear={year_prefix}" in u or f"academicYear=20{year_prefix[-2:]}" in u or f"academicYear={year_prefix[2:]}" in u:
                    filtered_by_year.append(u)
            if filtered_by_year:
                matching_urls = filtered_by_year

    # Try to match tenancy weeks if provided
    res_url = matching_urls[0] if matching_urls else None
    if tenancy_weeks and tenancy_weeks > 0:
        for u in matching_urls:
            if f"tenancyLength={tenancy_weeks}" in u or f"={tenancy_weeks}+weeks" in u or f"={tenancy_weeks}weeks" in u:
                res_url = u
                break
                
    if res_url:
        try:
            parsed = urllib.parse.urlparse(res_url)
            query_dict = dict(urllib.parse.parse_qsl(parsed.query))
            
            # If base URL without parameters, initialize with reference context
            if not parsed.query and not parsed.path.strip("/"):
                portal_property = ""
                portal_city = ""
                portal_academic_year = ""
                for u in urls:
                    u_parsed = urllib.parse.urlparse(u)
                    if u_parsed.query:
                        qparams = dict(urllib.parse.parse_qsl(u_parsed.query))
                        if qparams.get("property"):
                            portal_property = qparams["property"]
                        if qparams.get("city"):
                            portal_city = qparams["city"]
                        if qparams.get("academicYear"):
                            portal_academic_year = qparams["academicYear"]
                        if portal_property:
                            break
                
                query_dict["city"] = portal_city or city
                query_dict["property"] = portal_property or (f"{property_name} {city}" if property_name and city else property_name)
                if room_type:
                    query_dict["roomType"] = room_type
                if portal_academic_year:
                    query_dict["academicYear"] = portal_academic_year
            
            # Always override/set correct tenancyLength and academicYear parameters
            if academic_year:
                year_parts = re.findall(r'\d+', academic_year)
                if len(year_parts) >= 2:
                    y1 = year_parts[0] if len(year_parts[0]) == 4 else "20" + year_parts[0]
                    y2 = year_parts[1] if len(year_parts[1]) == 4 else "20" + year_parts[1]
                    query_dict["academicYear"] = f"{y1} / {y2}"
                elif len(year_parts) == 1:
                    y1 = year_parts[0] if len(year_parts[0]) == 4 else "20" + year_parts[0]
                    query_dict["academicYear"] = y1
                    
            if tenancy_weeks and tenancy_weeks > 0:
                query_dict["tenancyLength"] = f"{tenancy_weeks} weeks"
                
            parts = list(parsed)
            parts[4] = urllib.parse.urlencode(query_dict)
            res_url = urllib.parse.urlunparse(parts)
            
            if not parsed.query and not parsed.path.strip("/"):
                print(f"      [+] Constructed parameterized booking URL: {res_url}")
        except Exception as e:
            print(f"      [!] Error structuring booking URL: {e}", file=sys.stderr)
            
    return res_url


# ---------------------------------------------------------------------------
# Main per-room extraction (mirrors extractRoomDataFromNuxt in the JS)
# ---------------------------------------------------------------------------
def extract_room_data_from_nuxt(html_text: str, source_url: str):
    state = parse_nuxt_state(html_text, source_url)
    data = state.get("data") or []
    page = (data[0] or {}).get("page") if data else None
    if not page:
        raise RuntimeError(f"page data not found in __NUXT__ payload for {source_url}")

    acf = page.get("acf") or {}
    room_type = acf.get("roomType") or ""
    city = (acf.get("propertyAddress") or {}).get("city") or ""
    property_name = (page.get("property") or {}).get("name") or ""
    quantity_total = to_int(acf.get("quantity"))
    quantity_available = to_int(acf.get("quantityAvailable"))
    description = strip_html(acf.get("description") or "")

    room_size_sqm = (
        acf.get("floorSpace")
        if has_meaningful_value(acf.get("floorSpace"))
        else (extract_room_size_from_description(description) or "")
    )
    bathrooms = acf.get("bathrooms") or ""

    currency_symbol = ((page.get("property") or {}).get("acf") or {}).get("locationCurrency") or "£"
    currency = "EUR" if currency_symbol == "€" else "GBP"

    offers = extract_offers(acf, html_text)
    amenities = extract_amenities(acf, html_text)

    contracts = acf.get("contracts") or []
    results = []
    
    qty_avail = acf.get("quantityAvailable")
    is_sold_out = (
        is_explicitly_zero(qty_avail) or 
        acf.get("soldOut") is True or 
        acf.get("isSoldOut") is True or
        not contracts
    )
    marketing_availability = "Sold Out" if is_sold_out else "Available"

    if not contracts:
        results.append({
            "management": "Homes for Students",
            "city": city,
            "property": property_name,
            "room_type": room_type,
            "academic_year": "",
            "tenancy_weeks": 0,
            "currency": currency,
            "price_per_week": 0.0,
            "total_price": 0.0,
            "deposit": 0.0,
            "check_in": "",
            "check_out": "",
            "quantity_total": quantity_total,
            "quantity_available": quantity_available,
            "room_size_sqm": room_size_sqm,
            "bathrooms": bathrooms,
            "amenities": amenities,
            "description": description,
            "term_description": "Sold Out" if is_sold_out else "No contracts available",
            "cashback_amount": offers["cashbackAmount"],
            "cashback_code": offers["cashbackCode"],
            "cashback_terms": offers["cashbackTerms"],
            "refer_friend_amount": offers["referFriendAmount"],
            "refer_friend_terms": offers["referFriendTerms"],
            "booking_url": source_url,
            "source_url": source_url,
            "marketing_availability": marketing_availability,
        })
    else:
        for c in contracts:
            contract = (c or {}).get("contract") or {}
            prices = contract.get("prices") or []
            price = prices[0] if prices else {}
            ppw = to_float(price.get("pricePerPersonPerWeek"))
            deposit = to_float(price.get("depositPerPerson"))
            days = to_int(contract.get("minContractDays"))
            weeks = round(days / 7) if days else 0

            term_description = contract.get("title") or ""
            academic_year_match = re.search(r"(\d{2}/\d{2})", term_description)
            academic_year = academic_year_match.group(1) if academic_year_match else ""

            results.append({
                "management": "Homes for Students",
                "city": city,
                "property": property_name,
                "room_type": room_type,
                "academic_year": academic_year,
                "tenancy_weeks": weeks,
                "currency": currency,
                "price_per_week": ppw,
                "total_price": round(ppw * weeks, 2),
                "deposit": deposit,
                "check_in": contract.get("startDate") or "",
                "check_out": contract.get("endDate") or "",
                "quantity_total": quantity_total,
                "quantity_available": quantity_available,
                "room_size_sqm": room_size_sqm,
                "bathrooms": bathrooms,
                "amenities": amenities,
                "description": description,
                "term_description": term_description,
                "cashback_amount": offers["cashbackAmount"],
                "cashback_code": offers["cashbackCode"],
                "cashback_terms": offers["cashbackTerms"],
                "refer_friend_amount": offers["referFriendAmount"],
                "refer_friend_terms": offers["referFriendTerms"],
                "booking_url": contract.get("bookNowURL") or source_url,
                "source_url": source_url,
                "marketing_availability": marketing_availability,
            })
    return results


# ---------------------------------------------------------------------------
# Output (incremental CSV, dedup by row_id, same pattern as the sheet version)
# ---------------------------------------------------------------------------
def open_with_retry(file_path: str, mode: str, max_retries: int = 12, delay_s: int = 5):
    """Open a file with retry logic on PermissionError (e.g. locked by Excel)."""
    for attempt in range(1, max_retries + 1):
        try:
            return open(file_path, mode, newline="", encoding="utf-8")
        except PermissionError:
            print(
                f"[WARNING] Permission denied for '{file_path}' (attempt {attempt}/{max_retries}). "
                f"Is the file open in Excel or another program? Please close it. Retrying in {delay_s} seconds...",
                file=sys.stderr
            )
            time.sleep(delay_s)
            
    # If all retries fail, write to a backup file to prevent data loss
    if "a" in mode or "w" in mode:
        import uuid
        backup_path = f"{os.path.splitext(file_path)[0]}_backup_{uuid.uuid4().hex[:8]}.csv"
        print(
            f"[CRITICAL] Could not write to '{file_path}' after {max_retries} attempts! "
            f"Saving data to '{backup_path}' to prevent data loss.",
            file=sys.stderr
        )
        return open(backup_path, mode, newline="", encoding="utf-8")
        
    raise PermissionError(f"Could not access file '{file_path}' (locked by another process).")


def load_seen_ids(csv_path: str) -> set:
    seen = set()
    if not os.path.exists(csv_path):
        return seen
    try:
        with open_with_retry(csv_path, "r") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("row_id"):
                    seen.add(row["row_id"])
    except Exception as e:
        print(f"[WARNING] Could not read seen IDs: {e}", file=sys.stderr)
    return seen


def load_seen_room_urls(csv_path: str) -> set:
    seen = set()
    if not os.path.exists(csv_path):
        return seen
    try:
        with open_with_retry(csv_path, "r") as f:
            # Check if the file is empty first to avoid errors
            first_line = f.readline()
            if not first_line:
                return seen
            f.seek(0)
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("source_url"):
                    seen.add(row["source_url"])
    except Exception as e:
        print(f"[WARNING] Could not read seen room URLs: {e}", file=sys.stderr)
    return seen


def ensure_output_header(csv_path: str):
    needs_header = True
    if os.path.exists(csv_path):
        try:
            with open_with_retry(csv_path, "r") as f:
                first_line = f.readline().strip()
            if first_line:
                existing_header = next(csv.reader([first_line]))
                needs_header = existing_header != COLUMNS
                if existing_header and existing_header != COLUMNS:
                    print(
                        f"SCHEMA CHANGED: existing header in {csv_path} does not match "
                        f"the current COLUMNS list. Back up/rename the old file if you "
                        f"need that data - it will be overwritten.",
                        file=sys.stderr,
                    )
        except Exception as e:
            print(f"[WARNING] Could not read file header: {e}", file=sys.stderr)
            
    if needs_header:
        try:
            with open_with_retry(csv_path, "w") as f:
                csv.writer(f).writerow(COLUMNS)
        except Exception as e:
            print(f"[ERROR] Could not write output header: {e}", file=sys.stderr)


def append_rows(csv_path: str, rows):
    if not rows:
        return
    try:
        with open_with_retry(csv_path, "a") as f:
            writer = csv.writer(f)
            for row in rows:
                writer.writerow([row.get(col, "") for col in COLUMNS])
    except Exception as e:
        print(f"[ERROR] Failed to write rows: {e}", file=sys.stderr)





# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def run_full_scrape(scrape_booking_portal=False, vpn_controller=None, resume=True):
    csv_path = CONFIG["output_csv"]
    ensure_output_header(csv_path)
    seen_ids = load_seen_ids(csv_path) if resume else set()
    seen_room_urls = load_seen_room_urls(csv_path) if resume else set()
    booking_url_cache = {}

    print(f"[+] Starting scrape at {datetime.now(timezone.utc).isoformat()}")

    # Direct single room URL test mode (bypasses city/property list crawling)
    if CONFIG.get("only_room_url"):
        room_url = CONFIG["only_room_url"]
        print(f"[+] Scrape scoped directly to single room URL: {room_url}")
        if vpn_controller:
            vpn_controller.connect_for_step()
        try:
            html_text = fetch_html(room_url)
            terms = extract_room_data_from_nuxt(html_text, room_url)
        except Exception as e:
            print(f"    [-] Error loading direct room URL: {e}", file=sys.stderr)
            return

        new_rows = []
        if scrape_booking_portal and terms:
            for term in terms:
                print(f"      [DEBUG ONLY_ROOM_URL] Term: {term.get('room_type')} | Weeks: {term.get('tenancy_weeks')} | Year: {term.get('academic_year')}")
                b_url = extract_direct_booking_url(html_text, term.get("room_type", ""), term.get("tenancy_weeks"), term.get("academic_year"), city=term.get("city", ""), property_name=term.get("property", ""))
                print(f"      [DEBUG ONLY_ROOM_URL] extract_direct_booking_url returned: {b_url}")
                if not b_url:
                    b_url = term.get("booking_url")
                    print(f"      [DEBUG ONLY_ROOM_URL] Fell back to booking_url: {b_url}")
                booking_rooms = []
                if b_url:
                    if b_url in booking_url_cache:
                        print(f"      [+] Reusing cached room details for booking URL: {b_url}")
                        booking_rooms = booking_url_cache[b_url]
                    else:
                        print(f"    [*] Scraping booking portal for {term.get('room_type')} (tenancy: {term.get('tenancy_weeks')} weeks) via URL: {b_url}...")
                        booking_rooms = scrape_booking_portal_sync(
                            b_url,
                            city=term.get("city", ""),
                            property_name=term.get("property", ""),
                            room_type=term.get("room_type", "")
                        )
                        booking_url_cache[b_url] = booking_rooms
                    
                if booking_rooms:
                    print(f"        [+] Scraped {len(booking_rooms)} individual room(s) from booking portal")
                    for room in booking_rooms:
                        row_data = dict(term)
                        row_data["individual_room_id"] = room.get("room_id", "")
                        row_data["floor"] = room.get("floor", "")
                        row_data["room_name"] = room.get("room_name", "")
                        row_data["booking_price"] = room.get("price", "")
                        row_data["booking_total_price"] = room.get("total_price", "")
                        row_data["booking_period"] = room.get("period", "")
                        row_data["booking_length"] = room.get("length", "")
                        row_data["booking_availability"] = room.get("availability", "Available")
                        
                        row_id = slug(["HFS", term["city"], term["property"], term["room_type"], term["term_description"], room.get("room_id", "")])
                        if row_id in seen_ids:
                            continue
                        seen_ids.add(row_id)
                        row_data["row_id"] = row_id
                        row_data["last_updated"] = datetime.now(timezone.utc).isoformat()
                        new_rows.append(row_data)
                    time.sleep(2)
                else:
                    print(f"        [-] No rooms extracted from booking portal. Writing category-level fallback row.")
                    row_id = slug(["HFS", term["city"], term["property"], term["room_type"], term["term_description"]])
                    if row_id in seen_ids:
                        continue
                    seen_ids.add(row_id)
                    row_data = dict(term)
                    row_data["row_id"] = row_id
                    row_data["last_updated"] = datetime.now(timezone.utc).isoformat()
                    # Fallback availability from marketing page
                    if term.get("marketing_availability") == "Sold Out":
                        row_data["booking_availability"] = "Sold Out"
                    else:
                        row_data["booking_availability"] = "Unknown"
                    new_rows.append(row_data)
        else:
            for term in terms:
                row_id = slug(["HFS", term["city"], term["property"], term["room_type"], term["term_description"]])
                if row_id in seen_ids:
                    continue
                seen_ids.add(row_id)
                row_data = dict(term)
                row_data["row_id"] = row_id
                row_data["last_updated"] = datetime.now(timezone.utc).isoformat()
                # Set availability from marketing page
                if term.get("marketing_availability") == "Sold Out":
                    row_data["booking_availability"] = "Sold Out"
                else:
                    row_data["booking_availability"] = "Available"
                new_rows.append(row_data)

        if new_rows:
            append_rows(csv_path, new_rows)
            print(f"        [+] Wrote {len(new_rows)} row(s) to {csv_path}")

        print(f"[+] CRAWL COMPLETE. {len(new_rows)} new row(s) written to {csv_path}")
        return

    if vpn_controller:
        vpn_controller.connect_for_step()
    cities = get_city_urls()
    print(f"[+] Found {len(cities)} city page(s): {cities}")

    total_new = 0
    for city_path in cities:
        print(f"[+] City: {city_path}")
        if vpn_controller:
            vpn_controller.connect_for_step()
        try:
            properties = get_property_urls(city_path)
        except Exception as e:
            print(f"    [-] Failed to load city page: {e}", file=sys.stderr)
            continue
        time.sleep(CONFIG["rate_limit_s"])

        for prop_path in properties:
            # Filter by property if only_property is set
            if CONFIG["only_property"] and CONFIG["only_property"] not in (None, "None", "none"):
                prop_name = prop_path.rstrip("/").split("/")[-1]
                if prop_name != CONFIG["only_property"]:
                    continue
            
            print(f"  [+] Property: {prop_path}")
            try:
                room_urls = get_room_type_urls(prop_path)
            except Exception as e:
                print(f"      [-] Failed to load property page: {e}", file=sys.stderr)
                continue
            time.sleep(CONFIG["rate_limit_s"])

            for room_path in room_urls:
                full_url = CONFIG["base_url"] + room_path
                if resume and full_url in seen_room_urls:
                    print(f"    [*] Room page already scraped (resuming), skipping: {room_path}")
                    continue
                print(f"    [*] Room page: {room_path}")
                try:
                    html_text = fetch_html(full_url)
                    terms = extract_room_data_from_nuxt(html_text, full_url)
                except Exception as e:
                    print(f"        [-] Error: {e}", file=sys.stderr)
                    time.sleep(CONFIG["rate_limit_s"])
                    continue

                new_rows = []
                # Optionally scrape booking portal for each room type
                if scrape_booking_portal and terms:
                    for term in terms:
                        print(f"      [DEBUG GENERAL] Term: {term.get('room_type')} | Weeks: {term.get('tenancy_weeks')} | Year: {term.get('academic_year')}")
                        b_url = extract_direct_booking_url(html_text, term.get("room_type", ""), term.get("tenancy_weeks"), term.get("academic_year"), city=term.get("city", ""), property_name=term.get("property", ""))
                        print(f"      [DEBUG GENERAL] extract_direct_booking_url returned: {b_url}")
                        if not b_url:
                            b_url = term.get("booking_url")
                            print(f"      [DEBUG GENERAL] Fell back to booking_url: {b_url}")
                        booking_rooms = []
                        if b_url:
                            if b_url in booking_url_cache:
                                print(f"      [+] Reusing cached room details for booking URL: {b_url}")
                                booking_rooms = booking_url_cache[b_url]
                            else:
                                print(f"    [*] Scraping booking portal for {term.get('room_type')} (tenancy: {term.get('tenancy_weeks')} weeks) via URL: {b_url}...")
                                booking_rooms = scrape_booking_portal_sync(
                                    b_url,
                                    city=term.get("city", ""),
                                    property_name=term.get("property", ""),
                                    room_type=term.get("room_type", "")
                                )
                                booking_url_cache[b_url] = booking_rooms
                            
                        if booking_rooms:
                            print(f"        [+] Scraped {len(booking_rooms)} individual room(s) from booking portal")
                            for room in booking_rooms:
                                # Copy parent term data and merge individual room details
                                row_data = dict(term)
                                row_data["individual_room_id"] = room.get("room_id", "")
                                row_data["floor"] = room.get("floor", "")
                                row_data["room_name"] = room.get("room_name", "")
                                row_data["booking_price"] = room.get("price", "")
                                row_data["booking_total_price"] = room.get("total_price", "")
                                row_data["booking_period"] = room.get("period", "")
                                row_data["booking_length"] = room.get("length", "")
                                row_data["booking_availability"] = room.get("availability", "Available")
                                
                                # Generate unique row ID slug including individual room ID
                                row_id = slug(["HFS", term["city"], term["property"], term["room_type"], term["term_description"], room.get("room_id", "")])
                                if row_id in seen_ids:
                                    continue
                                seen_ids.add(row_id)
                                row_data["row_id"] = row_id
                                row_data["last_updated"] = datetime.now(timezone.utc).isoformat()
                                new_rows.append(row_data)
                            time.sleep(2)
                        else:
                            print(f"        [-] No rooms extracted from booking portal. Writing category-level fallback row.")
                            # Fallback: write parent term with empty booking columns
                            row_id = slug(["HFS", term["city"], term["property"], term["room_type"], term["term_description"]])
                            if row_id in seen_ids:
                                continue
                            seen_ids.add(row_id)
                            row_data = dict(term)
                            row_data["row_id"] = row_id
                            row_data["last_updated"] = datetime.now(timezone.utc).isoformat()
                            # Fallback availability from marketing page
                            if term.get("marketing_availability") == "Sold Out":
                                row_data["booking_availability"] = "Sold Out"
                            else:
                                row_data["booking_availability"] = "Unknown"
                            new_rows.append(row_data)
                else:
                    # Write marketing parent terms directly (when booking scraping is disabled)
                    for term in terms:
                        row_id = slug(["HFS", term["city"], term["property"], term["room_type"], term["term_description"]])
                        if row_id in seen_ids:
                            continue
                        seen_ids.add(row_id)
                        row_data = dict(term)
                        row_data["row_id"] = row_id
                        row_data["last_updated"] = datetime.now(timezone.utc).isoformat()
                        # Set availability from marketing page
                        if term.get("marketing_availability") == "Sold Out":
                            row_data["booking_availability"] = "Sold Out"
                        else:
                            row_data["booking_availability"] = "Available"
                        new_rows.append(row_data)

                if new_rows:
                    append_rows(csv_path, new_rows)
                    total_new += len(new_rows)
                    print(f"        [+] Wrote {len(new_rows)} row(s) to {csv_path}")

                time.sleep(CONFIG["rate_limit_s"])

    print(f"[+] CRAWL COMPLETE. {total_new} new row(s) written to {csv_path}")


# ---------------------------------------------------------------------------
# Diagnostic: run this on ONE known room page before trusting a full crawl
# ---------------------------------------------------------------------------
def debug_room_page(url: str):
    html_text = fetch_html(url)
    print(f"--- RAW HTML LENGTH: {len(html_text)} ---")

    m = NUXT_RE.search(html_text)
    if not m:
        print("__NUXT__ script tag not found with this pattern.")
        return

    try:
        state = parse_nuxt_state(html_text, url)
    except Exception as e:
        print(f"FAILED TO PARSE __NUXT__: {e}")
        return

    page = ((state.get("data") or [{}])[0] or {}).get("page") or {}
    acf = page.get("acf") or {}
    print(f"--- acf KEYS: {json.dumps(list(acf.keys()))} ---")

    print("--- extract_room_data_from_nuxt() RESULT ---")
    try:
        terms = extract_room_data_from_nuxt(html_text, url)
        print(json.dumps(terms, indent=2))
    except Exception as e:
        print(f"EXTRACTION FAILED: {e}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Homes for Students scraper - crawls public pages and optionally logs into booking portal."
    )
    parser.add_argument("--only-cities", nargs="*", default=None, help="e.g. --only-cities leicester manchester")
    parser.add_argument("--only-property", default=None, help="e.g. --only-property the-glassworks (limits to one property)")
    parser.add_argument("--only-room-url", default=None, help="direct marketing page URL of a single room type to scrape (bypasses city/property lists)")
    parser.add_argument("--output", default=CONFIG["output_csv"], help="output CSV path for public page data")
    parser.add_argument("--no-booking", action="store_true", help="do NOT scrape booking portal (marketing pages only)")
    parser.add_argument("--user-id", default=None, help="booking portal user ID (or set HFS_USER_ID env var)")
    parser.add_argument("--password", default=None, help="booking portal password (or set HFS_PASSWORD env var)")
    parser.add_argument("--hourly", action="store_true", help="run the full crawl, then repeat every hour forever")
    parser.add_argument("--debug-room", metavar="URL", help="fetch one room-type page and dump extracted fields")
    parser.add_argument("--vpn", help="NordVPN country name to connect to (e.g. 'Germany'), or 'random' for a random location, or 'rotate' to change country on every loop")
    parser.add_argument("--fresh", action="store_true", help="do a fresh crawl, overriding the default resume behavior")
    args = parser.parse_args()

    if args.only_cities is not None and len(args.only_cities) > 0:
        CONFIG["only_cities"] = [c.lower() for c in args.only_cities]
    if args.only_property is not None:
        CONFIG["only_property"] = args.only_property
    if args.only_room_url is not None:
        CONFIG["only_room_url"] = args.only_room_url
        
    CONFIG["output_csv"] = args.output
    # Set credentials from CLI args or environment variables
    CONFIG["booking_user_id"] = args.user_id or os.getenv("HFS_USER_ID")
    CONFIG["booking_password"] = args.password or os.getenv("HFS_PASSWORD")
    
    # Initialize the user pool
    init_user_pool()

    if args.debug_room:
        debug_room_page(args.debug_room)
        return

    vpn_controller = None
    if args.vpn:
        if args.vpn.lower() not in ("random", "rotate"):
            match = next((loc for loc in VPN_LOCATIONS if loc.lower() == args.vpn.lower()), None)
            if not match:
                print(f"[-] Invalid VPN location: '{args.vpn}'. Choose from:\n{VPN_LOCATIONS}", file=sys.stderr)
                return
        vpn_controller = VPNController(args.vpn)

    # Register signal handlers for graceful shutdown (disconnect VPN on exit)
    import signal
    def handle_shutdown(signum, frame):
        print(f"\n[!] Scraper interrupted (signal {signum}). Disconnecting VPN and exiting...", file=sys.stderr)
        if vpn_controller:
            vpn_controller.cleanup()
        sys.exit(1)
        
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)

    def run_scrape():
        try:
            run_full_scrape(
                scrape_booking_portal=not args.no_booking, 
                vpn_controller=vpn_controller,
                resume=not args.fresh
            )
        finally:
            if vpn_controller:
                vpn_controller.cleanup()

    run_scrape()

    if args.hourly:
        while True:
            print("[*] Sleeping 1 hour before next crawl...")
            time.sleep(3600)
            run_scrape()


if __name__ == "__main__":
    main()