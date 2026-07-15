import json
import nodriver as uc
import asyncio
import argparse

def get_auth_file_path(email: str) -> str:
    if not email:
        return "auth.json"
    # Clean email to be safe as a filename
    clean_email = "".join([c if c.isalnum() else "_" for c in email])
    return f"auth_{clean_email}.json"

async def main():
    parser = argparse.ArgumentParser(description="Manual session login helper.")
    parser.add_argument("--email", "-e", default=None, help="The email of the account to generate session for")
    args = parser.parse_args()
    
    email = args.email
    if not email:
        email = input("Please enter the email address for this session (to save to the correct pool file): ").strip()
        
    filename = get_auth_file_path(email)
    print(f"[+] Session cookies will be saved to: {filename}")
    
    browser = await uc.start()
    try:
        print("[+] Opening browser to booking portal login page...")
        page = await browser.get('https://hfs.bookings.basepms.com/?expired=1')
        print("[+] Please log in manually and solve the captcha in the opened browser window.")
        print("[+] Waiting up to 180 seconds for you to complete login...")
        await asyncio.sleep(180)  # Wait for the user to log in and solve the captcha

        origin = await page.evaluate("window.location.origin")
        cookies = await browser.cookies.get_all()

        cookies_formatted = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "expires": c.expires if c.expires is not None else -1.0,
                "httpOnly": c.http_only,
                "secure": c.secure,
                "sameSite": c.same_site.name.capitalize() if c.same_site else "Lax"    
            }
            for c in cookies
        ]

        local_storage_items = await page.get_content() # Just reload page content placeholder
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

        with open(filename, "w") as f:
            json.dump(data, f, indent=2)
        print(f"[+] Successfully saved manual session cookies to {filename}!")

        await asyncio.sleep(5)  # Wait for a few seconds before closing the browser
    finally:
        browser.stop()


if __name__ == "__main__":
    uc.loop().run_until_complete(main())