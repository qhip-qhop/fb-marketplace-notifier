import os
import re
import json
import random
import asyncio
import importlib
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote_plus
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv


def async_playwright():
    """Load Patchright/Playwright only when scraping, with a clear setup error."""
    for pkg in ("patchright.async_api", "playwright.async_api"):
        try:
            module = importlib.import_module(pkg)
            return module.async_playwright()
        except ImportError:
            continue
    raise RuntimeError(
        "Neither Patchright nor Playwright is installed. Install with "
        "'pip install patchright' and run 'patchright install chromium'."
    )


# 1. Load environment variables
env_path = Path(__file__).resolve().parent / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
raw_channel_id = os.getenv("CHANNEL_ID")
RUN_ONCE = os.getenv("RUN_ONCE", "false").lower() == "true"
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "900"))

if not all([DISCORD_TOKEN, raw_channel_id]):
    raise ValueError("Missing DISCORD_TOKEN or CHANNEL_ID environment variables!")

FORUM_CHANNEL_ID = int(raw_channel_id)
PH_TZ = timezone(timedelta(hours=8))

DEFAULT_CONFIG = {
    "keywords": ["keyboard", "mouse", "headset", "mic", "logitech", "razer", "hyperx"],
    "location_slug": "cebu",
    "radius_km": 10,
    "max_age_hours": 3,
    "min_price": 0,
    "max_price": 0,
    "quiet_start_hour": 0,      # 12:00 AM PHT
    "quiet_end_hour": 6,        # 6:00 AM PHT
    "post_retention_hours": 48, # Delete listing posts older than 48 hours (2 days)
    "paused": False,
}

CONFIG_HEADER = "⚙️ **MONITOR_CONFIG**"


# --- Cookie Loader ---

def load_fb_cookies() -> list[dict]:
    """Loads Facebook session cookies from FB_COOKIES env var or local fb_cookies.json."""
    raw = os.getenv("FB_COOKIES")
    if not raw:
        cookie_file = Path(__file__).resolve().parent / "fb_cookies.json"
        if cookie_file.exists():
            raw = cookie_file.read_text(encoding="utf-8")

    if not raw:
        raise ValueError("Missing FB_COOKIES secret or local fb_cookies.json file!")

    cookies = json.loads(raw)
    cleaned = []
    for c in cookies:
        cookie = {
            "name": c["name"],
            "value": c["value"],
            "domain": c.get("domain", ".facebook.com"),
            "path": c.get("path", "/"),
        }
        same_site = str(c.get("sameSite", "")).capitalize()
        if same_site in ("Strict", "Lax", "None"):
            cookie["sameSite"] = same_site
        cleaned.append(cookie)
    return cleaned


# --- Discord Config & Heartbeat Storage ---

def format_config_message(config: dict, heartbeat_status: str = "Waiting for first scan...") -> str:
    return (
        f"{CONFIG_HEADER}\n"
        f"```json\n{json.dumps(config, indent=2)}\n```\n"
        f"💓 **Heartbeat:** {heartbeat_status}"
    )


async def get_or_create_config(forum: discord.ForumChannel) -> tuple[dict, discord.Message]:
    all_threads = list(forum.threads)
    async for archived in forum.archived_threads(limit=50):
        all_threads.append(archived)

    for thread in all_threads:
        if thread.name == CONFIG_HEADER:
            try:
                starter_msg = thread.starter_message or await thread.fetch_message(thread.id)
                match = re.search(r"```json\s*(\{.*?\})\s*```", starter_msg.content, re.DOTALL)
                if match:
                    loaded = json.loads(match.group(1))
                    merged = {**DEFAULT_CONFIG, **loaded}
                    return merged, starter_msg
            except Exception:
                pass

    content = format_config_message(DEFAULT_CONFIG)
    created = await forum.create_thread(name=CONFIG_HEADER, content=content)
    return DEFAULT_CONFIG.copy(), created.message


async def save_config(
    config_msg: discord.Message,
    config: dict,
    heartbeat_status: str | None = None,
) -> None:
    if heartbeat_status is None:
        existing_match = re.search(r"💓 \*\*Heartbeat:\*\* (.+)", config_msg.content)
        heartbeat_status = existing_match.group(1) if existing_match else "Ready"

    await config_msg.edit(content=format_config_message(config, heartbeat_status))


# --- Overnight Throttle ---

def should_skip_overnight(now_dt: datetime, config: dict) -> tuple[bool, str]:
    """Limits scans to once per hour (minutes 0-14) between quiet_start_hour and quiet_end_hour PHT."""
    start_h = int(config.get("quiet_start_hour", 0))
    end_h = int(config.get("quiet_end_hour", 6))

    if start_h == end_h:
        return False, ""

    in_quiet_window = (
        (start_h <= now_dt.hour < end_h)
        if start_h < end_h
        else (now_dt.hour >= start_h or now_dt.hour < end_h)
    )

    if in_quiet_window and now_dt.minute >= 15:
        next_hour = (now_dt + timedelta(hours=1)).strftime("%I:00 %p PHT")
        return True, f"Overnight mode ({start_h:02d}:00–{end_h:02d}:00 PHT): next hourly check around {next_hour}"

    return False, ""


# --- Scraper ---

def _extract_listings_from_json(node, found: list[dict]) -> None:
    """Recursively walks Facebook's GraphQL/Relay JSON to extract Marketplace listing objects."""
    if isinstance(node, dict):
        if "marketplace_listing_title" in node and "id" in node:
            found.append(node)
        for v in node.values():
            _extract_listings_from_json(v, found)
    elif isinstance(node, list):
        for item in node:
            _extract_listings_from_json(item, found)


async def scrape_marketplace_playwright(config: dict) -> list[dict]:
    """Opens Marketplace in Chromium with target geolocation, strips 'for (;;);', and extracts listings."""
    cookies = load_fb_cookies()
    collected_by_id: dict[str, dict] = {}
    location_slug = config.get("location_slug", "cebu").strip("/")
    radius_km = config.get("radius_km", 10)

    raw_kw = config["keywords"]
    keywords = [raw_kw] if isinstance(raw_kw, str) else list(raw_kw)

    async with async_playwright() as p:
        print("  -> Launching Chromium...")
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={"width": 1366, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-PH",
            timezone_id="Asia/Manila",
            geolocation={"latitude": 10.3157, "longitude": 123.8854},
            permissions=["geolocation"],
        )
        await context.add_cookies(cookies)
        page = await context.new_page()

        async def handle_response(response):
            if "/api/graphql" in response.url and response.status == 200:
                try:
                    text = await response.text()
                    if "marketplace_listing_title" not in text:
                        return
                    for line in text.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        if line.startswith("for (;;);"):
                            line = line[len("for (;;);"):].strip()
                        data = json.loads(line)
                        batch: list[dict] = []
                        _extract_listings_from_json(data, batch)
                        for item in batch:
                            lid = str(item.get("id", ""))
                            if lid:
                                collected_by_id[lid] = item
                except Exception:
                    pass

        page.on("response", handle_response)

        for idx, kw in enumerate(keywords, start=1):
            print(f"  -> [{idx}/{len(keywords)}] Searching '{kw}'...")
            encoded_kw = quote_plus(kw)
            url = (
                f"https://www.facebook.com/marketplace/{location_slug}/search/"
                f"?query={encoded_kw}"
                f"&sortBy=creation_time_descend"
                f"&daysSinceListed=1"
                f"&exact=false"
                f"&latitude=10.3157"
                f"&longitude=123.8854"
                f"&radiusKM={radius_km}"
            )
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                await page.wait_for_timeout(random.randint(3000, 5000))
            except Exception as nav_err:
                print(f"     ⚠️ Timeout/error loading '{kw}': {nav_err}")
                continue

            if "login" in page.url.lower() or "checkpoint" in page.url.lower():
                await browser.close()
                raise RuntimeError("Facebook redirected to login/checkpoint — refresh FB_COOKIES!")

            # 1) Parse inline JSON embedded in <script type="application/json"> tags
            script_payloads = await page.eval_on_selector_all(
                'script[type="application/json"]',
                "els => els.map(e => e.textContent)",
            )
            for raw_json in script_payloads:
                if not raw_json or "marketplace_listing_title" not in raw_json:
                    continue
                try:
                    parsed = json.loads(raw_json)
                    batch: list[dict] = []
                    _extract_listings_from_json(parsed, batch)
                    for item in batch:
                        lid = str(item.get("id", ""))
                        if lid:
                            collected_by_id[lid] = item
                except Exception:
                    pass

            # Randomized scroll to trigger lazy-loaded GraphQL items
            await page.mouse.wheel(0, random.randint(1100, 1800))
            await page.wait_for_timeout(random.randint(2000, 3500))

            # 2) DOM Fallback for rendered listing cards
            dom_cards = await page.eval_on_selector_all(
                'a[href*="/marketplace/item/"]',
                """els => els.map(a => {
                    const img = a.querySelector('img');
                    return {
                        href: a.href,
                        text: a.innerText || '',
                        img: img ? img.src : ''
                    };
                })""",
            )
            for card in dom_cards:
                m = re.search(r"/marketplace/item/(\d+)", card.get("href", ""))
                if not m:
                    continue
                lid = m.group(1)
                if lid in collected_by_id:
                    continue
                lines = [ln.strip() for ln in card.get("text", "").splitlines() if ln.strip()]
                if len(lines) < 2:
                    continue
                price_str = lines[0]
                title_str = lines[1]
                loc_str = lines[2] if len(lines) > 2 else "Cebu City"
                collected_by_id[lid] = {
                    "id": lid,
                    "marketplace_listing_title": title_str,
                    "listing_price": {"formatted_amount": price_str, "amount": price_str},
                    "location": {"name": loc_str},
                    "primary_listing_photo": {"image": {"uri": card.get("img")}} if card.get("img") else None,
                }

            print(f"     Total unique listings captured so far: {len(collected_by_id)}")

        await browser.close()

    return list(collected_by_id.values())


# --- Deduplication, Retention Cleanup & Helpers ---

def extract_listing_id(text: str) -> str | None:
    if not text:
        return None
    match = re.search(r"/marketplace/item/(\d+)", text)
    return match.group(1) if match else None


def _normalize_signature(title: str, price: str) -> str:
    """Creates a normalized 'title|price' fingerprint to catch seller reposts with new IDs."""
    clean_title = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    clean_price = re.sub(r"[^\d]", "", price)
    return f"{clean_title}|{clean_price}"


async def cleanup_old_posts(forum: discord.ForumChannel, max_age_hours: float = 48) -> int:
    """Deletes listing threads older than max_age_hours while preserving MONITOR_CONFIG and pinned threads."""
    if max_age_hours <= 0:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    threads = list(forum.threads)
    async for archived in forum.archived_threads(limit=300):
        threads.append(archived)

    deleted_count = 0
    for thread in threads:
        if thread.name == CONFIG_HEADER or getattr(thread, "pinned", False):
            continue

        created_at = thread.created_at or discord.utils.snowflake_time(thread.id)
        if created_at < cutoff:
            try:
                await thread.delete()
                deleted_count += 1
                await asyncio.sleep(0.5)
            except (discord.Forbidden, discord.HTTPException) as err:
                print(f"⚠️ Could not delete old thread '{thread.name}': {err}")

    return deleted_count


async def get_seen_listings(forum: discord.ForumChannel, limit: int = 300) -> tuple[set[str], set[str]]:
    """Returns (seen_ids, seen_signatures) across all active and archived Forum threads."""
    seen_ids: set[str] = set()
    seen_signatures: set[str] = set()

    threads = list(forum.threads)
    async for archived in forum.archived_threads(limit=limit):
        threads.append(archived)

    for thread in threads:
        if thread.name == CONFIG_HEADER:
            continue

        title_match = re.match(r"^\[([^\]]+)\]\s*(.+)$", thread.name)
        if title_match:
            seen_signatures.add(_normalize_signature(title_match.group(2), title_match.group(1)))

        item_id = extract_listing_id(thread.name)
        if item_id:
            seen_ids.add(item_id)

        try:
            starter_msg = thread.starter_message or await thread.fetch_message(thread.id)
            for embed in starter_msg.embeds:
                for candidate in (embed.url, embed.footer.text if embed.footer else ""):
                    found_id = extract_listing_id(candidate)
                    if found_id:
                        seen_ids.add(found_id)

                if embed.title:
                    embed_price = ""
                    for field in embed.fields:
                        if "Price" in field.name:
                            embed_price = field.value
                            break
                    seen_signatures.add(_normalize_signature(embed.title, embed_price))
        except discord.NotFound:
            continue

    return seen_ids, seen_signatures


def parse_numeric_price(item: dict) -> int | None:
    price_info = item.get("listing_price")
    raw = price_info.get("amount") if isinstance(price_info, dict) else item.get("price")
    if raw is None:
        return None
    digits = re.sub(r"[^\d]", "", str(raw).split(".")[0])
    return int(digits) if digits else None


def format_price(item: dict) -> str:
    price_info = item.get("listing_price")
    if isinstance(price_info, dict) and price_info.get("formatted_amount"):
        return str(price_info["formatted_amount"])
    num = parse_numeric_price(item)
    if num is None:
        return "Price not listed"
    return "Free" if num == 0 else f"₱{num:,}"


def is_within_max_age(item: dict, max_hours: float) -> tuple[bool, str]:
    now = datetime.now(timezone.utc)
    raw_time = item.get("creation_time") or item.get("createdAt")
    if raw_time is not None:
        try:
            ts = float(raw_time)
            if ts > 1e12:
                ts /= 1000.0
            listed_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            age_hours = (now - listed_dt).total_seconds() / 3600.0
            label = f"{max(1, int(age_hours * 60))}m ago" if age_hours < 1 else f"{age_hours:.1f}h ago"
            return age_hours <= max_hours, label
        except (ValueError, TypeError):
            pass
    return True, "Recently listed"


def format_title_and_notes(raw_title: str) -> tuple[str, str]:
    lines = [line.strip() for line in raw_title.splitlines() if line.strip()]
    if not lines:
        return "Untitled Listing", ""
    headline = lines[0]
    extra_lines = "\n".join(lines[1:])
    if len(headline) > 70:
        short_head = headline[:67].rsplit(" ", 1)[0] + "..."
        extra_lines = f"{headline}\n{extra_lines}".strip()
        headline = short_head
    if headline.islower():
        headline = headline.title()
    return headline, extra_lines


def build_embed(item: dict, listed_age: str, radius_km: int) -> tuple[str, discord.Embed]:
    raw_title = str(item.get("marketplace_listing_title") or "Untitled Listing").strip()
    headline, extra_notes = format_title_and_notes(raw_title)
    listing_id = str(item["id"])
    url = f"https://www.facebook.com/marketplace/item/{listing_id}/"
    price = format_price(item)

    location_info = item.get("location")
    if isinstance(location_info, dict):
        location = (
            location_info.get("reverse_geocode", {}).get("city_page", {}).get("display_name")
            or location_info.get("name")
            or "Cebu City"
        )
    else:
        location = "Cebu City"

    forum_post_title = f"[{price}] {headline}"[:100]
    description_parts = []
    if extra_notes:
        description_parts.append(f"> {extra_notes.replace(chr(10), chr(10) + '> ')}")
    description_parts.append(f"🔗 **[Open Listing on Facebook]({url})**")

    embed = discord.Embed(
        title=headline[:256],
        url=url,
        description="\n\n".join(description_parts)[:4096],
        color=0x1877F2,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="💰 Price", value=f"**{price}**", inline=True)
    embed.add_field(name="📍 Location", value=f"{location} (≤{radius_km}km)", inline=True)
    embed.add_field(name="🕒 Listed", value=listed_age, inline=True)

    photo = item.get("primary_listing_photo")
    image_url = photo.get("image", {}).get("uri") if isinstance(photo, dict) else None
    if image_url:
        embed.set_image(url=str(image_url))

    embed.set_footer(text=f"ID: {listing_id} • {url}")
    return forum_post_title, embed


# --- Discord Client & Slash Commands ---

class MarketplaceMonitorClient(discord.Client):
    def __init__(self, intents: discord.Intents):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await self.tree.sync()
        if not RUN_ONCE:
            self.monitor_loop.start()

    async def on_ready(self):
        print(f"Logged in as {self.user} (RUN_ONCE={RUN_ONCE})")
        if RUN_ONCE:
            await self.run_check()
            await self.close()

    async def run_check(self, bypass_quiet: bool = False) -> str:
        config_msg = None
        config = None
        now_dt = datetime.now(PH_TZ)
        now_pht = now_dt.strftime("%b %d, %Y %I:%M %p PHT")

        try:
            channel = self.get_channel(FORUM_CHANNEL_ID) or await self.fetch_channel(FORUM_CHANNEL_ID)
            config, config_msg = await get_or_create_config(channel)

            if config.get("paused"):
                msg = f"Paused (checked at {now_pht})"
                await save_config(config_msg, config, heartbeat_status=msg)
                return f"⏸️ {msg}"

            if not bypass_quiet:
                skip_overnight, skip_reason = should_skip_overnight(now_dt, config)
                if skip_overnight:
                    msg = f"{skip_reason} (skipped at {now_pht})"
                    await save_config(config_msg, config, heartbeat_status=msg)
                    print(msg)
                    return f"🌙 {msg}"

            retention_hours = float(config.get("post_retention_hours", 48))
            deleted_old = await cleanup_old_posts(channel, max_age_hours=retention_hours)
            if deleted_old:
                print(f"🧹 Deleted {deleted_old} listing post(s) older than {retention_hours:g}h.")

            seen_ids, seen_signatures = await get_seen_listings(channel, limit=300)
            raw_kw = config["keywords"]
            keywords = [raw_kw.lower()] if isinstance(raw_kw, str) else [k.lower() for k in raw_kw]
            print(f"[{now_pht}] Scraping {len(keywords)} keywords...")

            listings = await scrape_marketplace_playwright(config)
            if not listings:
                heartbeat = f"Last checked **{now_pht}** — 0 listings returned."
                await save_config(config_msg, config, heartbeat_status=heartbeat)
                return f"🔍 {heartbeat}"

            new_posts = 0
            min_p = config.get("min_price", 0)
            max_p = config.get("max_price", 0)

            for item in listings:
                listing_id = str(item.get("id") or "")
                raw_title = str(item.get("marketplace_listing_title") or "")
                formatted_price = format_price(item)
                headline, _ = format_title_and_notes(raw_title)
                sig = _normalize_signature(headline, formatted_price)

                if not listing_id or listing_id in seen_ids or sig in seen_signatures:
                    continue
                if not any(kw in raw_title.lower() for kw in keywords):
                    continue
                if "$" in formatted_price:
                    continue

                num_price = parse_numeric_price(item)
                if num_price is not None:
                    if min_p > 0 and num_price < min_p:
                        continue
                    if max_p > 0 and num_price > max_p:
                        continue

                is_recent, listed_age = is_within_max_age(item, config["max_age_hours"])
                if not is_recent:
                    continue

                post_title, embed = build_embed(item, listed_age, config["radius_km"])
                await channel.create_thread(name=post_title, embed=embed)
                seen_ids.add(listing_id)
                seen_signatures.add(sig)
                new_posts += 1
                await asyncio.sleep(1.5)

            cleanup_note = f", deleted **{deleted_old}** expired" if deleted_old else ""
            heartbeat = (
                f"Last checked **{now_pht}** — scanned {len(listings)} item(s), "
                f"posted **{new_posts}** new match(es){cleanup_note}."
            )
            await save_config(config_msg, config, heartbeat_status=heartbeat)
            print(heartbeat)
            return f"✅ {heartbeat}"
        except Exception as e:
            err_msg = f"Error at **{now_pht}**: `{type(e).__name__}: {e}`"
            print(err_msg)
            if config_msg and config:
                try:
                    await save_config(config_msg, config, heartbeat_status=err_msg)
                except Exception:
                    pass
            return f"❌ {err_msg}"

    @tasks.loop(seconds=LOOP_SECONDS)
    async def monitor_loop(self):
        await self.run_check()

    @monitor_loop.before_loop
    async def before_monitor(self):
        await self.wait_until_ready()


intents = discord.Intents.default()
intents.message_content = True
client = MarketplaceMonitorClient(intents=intents)


@client.tree.command(name="config", description="Update Facebook Marketplace monitor parameters")
@app_commands.describe(
    keywords="Comma-separated keywords (e.g., 'keyboard, mouse, headset')",
    location_slug="Facebook URL city slug (e.g., 'cebu')",
    radius_km="Search radius in km",
    max_age_hours="Only notify for items listed within X hours",
    min_price="Minimum price in PHP (0 to disable)",
    max_price="Maximum price in PHP (0 to disable)",
    quiet_start_hour="Overnight hourly mode start hour (0-23 PHT, e.g., 0 for 12 AM)",
    quiet_end_hour="Overnight hourly mode end hour (0-23 PHT, e.g., 6 for 6 AM)",
    post_retention_hours="Auto-delete Discord posts older than X hours (default 48, 0 to disable)",
    paused="Pause or resume scraping",
)
async def update_config(
    interaction: discord.Interaction,
    keywords: str | None = None,
    location_slug: str | None = None,
    radius_km: int | None = None,
    max_age_hours: int | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    quiet_start_hour: int | None = None,
    quiet_end_hour: int | None = None,
    post_retention_hours: int | None = None,
    paused: bool | None = None,
):
    await interaction.response.defer(ephemeral=True)
    forum = client.get_channel(FORUM_CHANNEL_ID) or await client.fetch_channel(FORUM_CHANNEL_ID)
    config, config_msg = await get_or_create_config(forum)

    if keywords is not None:
        config["keywords"] = [k.strip() for k in keywords.split(",") if k.strip()]
    if location_slug is not None:
        config["location_slug"] = location_slug.strip()
    if radius_km is not None:
        config["radius_km"] = radius_km
    if max_age_hours is not None:
        config["max_age_hours"] = max_age_hours
    if min_price is not None:
        config["min_price"] = min_price
    if max_price is not None:
        config["max_price"] = max_price
    if quiet_start_hour is not None:
        config["quiet_start_hour"] = quiet_start_hour % 24
    if quiet_end_hour is not None:
        config["quiet_end_hour"] = quiet_end_hour % 24
    if post_retention_hours is not None:
        config["post_retention_hours"] = max(0, post_retention_hours)
    if paused is not None:
        config["paused"] = paused

    await save_config(config_msg, config)
    await interaction.followup.send(
        f"✅ Updated monitor settings:\n```json\n{json.dumps(config, indent=2)}\n```",
        ephemeral=True,
    )


@client.tree.command(name="scan", description="Trigger an immediate Marketplace check right now")
async def manual_scan(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    result_summary = await client.run_check(bypass_quiet=True)
    await interaction.followup.send(result_summary, ephemeral=True)


if __name__ == "__main__":
    client.run(DISCORD_TOKEN)