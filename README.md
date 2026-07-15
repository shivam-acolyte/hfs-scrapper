# Chapter Living & HFS Property Scraper

A robust Python scraper designed to extract student accommodation pricing, contract terms, availability, and individual room inventory from **Chapter Living** (or **Homes for Students**) websites and booking portals.

## Features

- **Public Marketing Site Crawl:** Crawls cities, properties, and room types. Extracts metadata (prices, contract length, deposit, dates, layout sizes, amenities, cashbacks) from the website's embedded `__NUXT__` state payloads.
- **Booking Portal Automation:** Authenticates into the booking portal using headless browsers to extract live, real-time individual room lists (room number/ID, floor, booking availability, status, and precise pricing).
- **Session Caching:** Saves session cookies and local storage state as `auth_<email>.json` to bypass logins on subsequent runs and prevent repeated authentication bans.
- **Credential Rotation:** Rotates through a pool of credentials (`HFS_USER_POOL`) to prevent account lockouts.
- **VPN Rotation support:** Optional cross-platform NordVPN CLI connection handling to automatically rotate IP locations during crawls.
- **Incremental Scraping & Resuming:** Avoids scraping room URLs that have already been collected in the output CSV, allowing safe pausing and resuming.

---

## Setup & Installation

### 1. Prerequisites
- **Python 3.8+**
- **Google Chrome** (required for `nodriver`)
- **NordVPN Desktop App** (optional, only if using `--vpn` rotation features)

### 2. Install Dependencies
Install all required libraries using `pip`:
```bash
pip install -r requirements.txt
```

If you wish to use the Playwright fallback engine, install Playwright and its browser binaries:
```bash
pip install playwright
playwright install chromium
```

---

## Authentication Configuration

To scrape individual rooms from the booking portal, the scraper requires valid login credentials. You can configure them in two ways:

### A. Environment Variables (Recommended)
Create a `.env` file in the root folder of the project:

```env
# Single User Authentication
HFS_USER_ID="your_email@example.com"
HFS_PASSWORD="your_secure_password"

# OR Multiple User Accounts for automatic rotation (comma-separated email:password pairs)
HFS_USER_POOL="user1@gmail.com:pass123,user2@gmail.com:pass456"
```

### B. CLI Flags
Pass your credentials directly when starting the scraper:
```bash
python scrapper.py --user-id "email@example.com" --password "yourpassword"
```

---

## How to Use

### 1. Basic Public Scrape (No Login Required)
Scrapes only the public marketing pages for all cities/properties. This runs fast and does not touch the booking portal:
```bash
python scrapper.py --no-booking
```

### 2. Full Scrape (Public Pages + Booking Portal)
Runs the full crawl, automatically logging in to the booking portal to scrape detailed individual room numbers/availabilities:
```bash
python scrapper.py
```

### 3. Scope Scrape to Specific Cities or Properties
Instead of crawling all cities, you can target specific ones to speed up testing:
```bash
# Scrape only London
python scrapper.py --only-cities london

# Scrape only London and scope to a specific property (e.g. old-street)
python scrapper.py --only-cities london --only-property old-street
```

### 4. Scrape a Single Room URL Directly
Bypasses city and property lists to crawl/extract data for one page immediately:
```bash
python scrapper.py --only-room-url "https://www.chapter-living.com/properties/east/old-street/bronze-studio"
```

### 5. Debug / Test Extraction on a Page
Dumps the extracted Nuxt structure and acf fields for a specific page without writing to the output CSV:
```bash
python scrapper.py --debug-room "https://www.chapter-living.com/properties/east/old-street/bronze-studio"
```

### 6. Scheduled Hourly Scrapes
Runs the scraper, sleeps for 1 hour, and automatically repeats:
```bash
python scrapper.py --hourly
```

### 7. VPN Rotation
Connects to random NordVPN countries or rotates regions during the scraping run:
```bash
# Connect to a random VPN country
python scrapper.py --vpn random

# Connect to a specific VPN country
python scrapper.py --vpn "United Kingdom"
```

---

## Outputs

All output data is saved incrementally:
1. **`chapter_rooms.csv`**: Contains scraped property/room details including price, tenancy lengths, cashback codes, description, check-in dates, and booking-portal room allocations.
2. **`scraper.log`**: Standard output and error log, written automatically with timestamps.
3. **`auth_<email>.json`**: Stored browser session cookies and local storage tokens.
