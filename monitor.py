import os
import re
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import discord
from dotenv import load_dotenv
from apify_client import ApifyClient

# 1. Load .env from the exact same folder as monitor.py
env_path = Path(__file__).resolve().parent / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
APIFY_TOKEN = os.getenv("APIFY_TOKEN")
raw_channel_id = os.getenv("CHANNEL_ID")

if not all([DISCORD_TOKEN, APIFY_TOKEN, raw_channel_id]):
    raise ValueError("Missing DISCORD_TOKEN, APIFY_TOKEN, or CHANNEL_ID environment variables!")

FORUM_CHANNEL_ID = int(raw_channel_id)

# 2. Search Configuration
SEARCH_KEYWORD = "card"
SEARCH_LOCATION = "Cebu City, Philippines"
SEARCH_RADIUS_KM = 10
MAX_AGE_HOURS = 3
MAX_RESULTS = 5


def extract_listing_id(text: str) -> str | None:
    """Extracts the numeric Facebook Marketplace item ID from a URL or string."""
    if not text:
        return None
    match = re.search(r"/marketplace/item/(\d+)", text)
    return match.group(1) if match else None


async def get_seen_listing_ids(forum: discord.ForumChannel, limit: int = 50) -> set[str]:
    """Scans active and recent archived forum posts to find already-posted listing IDs."""
    seen_ids = set()

    threads = list(forum.threads)
    async for archived in forum.archived_threads(limit=limit):
        threads.append(archived)

    for thread in threads[:limit]:
        item_id = extract_listing_id(thread.name)
        if item_id:
            seen_ids.add(item_id)

        try:
            starter_msg = thread.starter_message or await thread.fetch_message(thread.id)
            item_id = extract_listing_id(starter_msg.content)
            if item_id:
                seen_ids.add(item_id)

            for embed in starter_msg.embeds:
                for candidate in (embed.url, embed.footer.text if embed.footer else ""):
                    item_id = extract_listing_id(candidate)
                    if item_id:
                        seen_ids.add(item_id)
        except discord.NotFound:
            continue

    return seen_ids


def fetch_marketplace_listings() -> list[dict]:
    """Calls Apify's Facebook Marketplace Scraper within a 10km radius (last 24h)."""
    client = ApifyClient(APIFY_TOKEN)
    run_input = {
        "searchQueries": [SEARCH_KEYWORD],
        "locations": [SEARCH_LOCATION],
        "radius": SEARCH_RADIUS_KM,
        "daysSinceListed": 1,  # Narrowest filter Facebook supports (last 24 hours)
        "maxItems": MAX_RESULTS,
        "sortBy": "newest",
    }
    run = client.actor("apimy/facebook-marketplace-scraper").call(run_input=run_input)
    dataset_items = client.dataset(run.default_dataset_id).list_items().items
    return dataset_items


def is_within_max_age(item: dict, max_hours: float = MAX_AGE_HOURS) -> tuple[bool, str]:
    """
    Checks if a listing was posted within `max_hours`.
    Returns (is_recent, human_readable_age).
    """
    now = datetime.now(timezone.utc)

    # 1. Check Unix timestamp or ISO date fields if provided by the scraper
    raw_time = (
        item.get("creation_time")
        or item.get("createdAt")
        or item.get("listedAt")
        or item.get("timestamp")
    )
    if raw_time is not None:
        try:
            if isinstance(raw_time, (int, float)) or str(raw_time).isdigit():
                ts = float(raw_time)
                if ts > 1e12:  # Convert milliseconds to seconds if needed
                    ts /= 1000.0
                listed_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            else:
                listed_dt = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                if listed_dt.tzinfo is None:
                    listed_dt = listed_dt.replace(tzinfo=timezone.utc)

            age_hours = (now - listed_dt).total_seconds() / 3600.0
            if age_hours < 1:
                label = f"{max(1, int(age_hours * 60))}m ago"
            else:
                label = f"{age_hours:.1f}h ago"
            return age_hours <= max_hours, label
        except (ValueError, TypeError):
            pass

    # 2. Fallback: parse Facebook's relative text (e.g., "Listed 45 minutes ago", "2 hours ago")
    rel_text = str(
        item.get("listedTime")
        or item.get("timeAgo")
        or item.get("dateListed")
        or item.get("subtitle")
        or ""
    ).lower()

    if rel_text:
        if any(w in rel_text for w in ("just now", "few seconds", "few minutes", "min", "sec")):
            return True, rel_text
        hour_match = re.search(r"(\d+)\s*(?:hour|hr)", rel_text)
        if hour_match:
            hours = int(hour_match.group(1))
            return hours <= max_hours, rel_text
        if any(w in rel_text for w in ("day", "week", "month", "year")):
            return False, rel_text

    # 3. If the scraper returned no timestamp at all, allow it (since sortBy=newest + daysSinceListed=1 is active)
    return True, "Recently listed"


def get_raw_title(item: dict) -> str:
    return str(
        item.get("marketplace_listing_title")
        or item.get("title")
        or item.get("name")
        or ""
    ).strip()


def get_url(item: dict) -> str:
    url = item.get("url") or item.get("listingUrl") or item.get("link") or ""
    if not url and item.get("id"):
        url = f"https://www.facebook.com/marketplace/item/{item['id']}/"
    return str(url)


def format_price(item: dict) -> str:
    """Formats raw numbers like '6500' into '₱6,500'."""
    price_info = item.get("listing_price")
    if isinstance(price_info, dict) and price_info.get("formatted_amount"):
        return str(price_info["formatted_amount"])

    raw_price = item.get("price") or item.get("formattedPrice")
    if raw_price is None:
        return "Price not listed"

    raw_str = str(raw_price).strip()
    if raw_str.isdigit():
        amount = int(raw_str)
        return "Free" if amount == 0 else f"₱{amount:,}"
    return raw_str


def format_title_and_notes(raw_title: str) -> tuple[str, str]:
    """Splits multi-line seller titles into a clean 1-line header + description."""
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


def build_embed(item: dict, listed_age: str) -> tuple[str, discord.Embed]:
    """Returns (forum_post_title, discord_embed) for a Marketplace listing."""
    raw_title = get_raw_title(item)
    headline, extra_notes = format_title_and_notes(raw_title)
    url = get_url(item)
    price = format_price(item)

    location_info = item.get("location")
    if isinstance(location_info, dict):
        location = (
            location_info.get("reverse_geocode", {})
            .get("city_page", {})
            .get("display_name")
            or location_info.get("name")
        )
    else:
        location = location_info or item.get("locationText") or "Cebu City"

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
    embed.add_field(name="📍 Location", value=f"{location} (≤{SEARCH_RADIUS_KM}km)", inline=True)
    embed.add_field(name="🕒 Listed", value=listed_age, inline=True)

    photo = item.get("primary_listing_photo")
    image_url = None
    if isinstance(photo, dict):
        image_url = photo.get("image", {}).get("uri")
    if not image_url:
        image_url = item.get("imageUrl") or item.get("image") or item.get("primaryPhoto")

    if image_url:
        embed.set_image(url=str(image_url))

    embed.set_footer(text=f"ID: {extract_listing_id(url)} • {url}")
    return forum_post_title, embed


class MarketplaceMonitorClient(discord.Client):
    async def on_ready(self):
        print(f"Logged in as {self.user}")
        try:
            channel = self.get_channel(FORUM_CHANNEL_ID) or await self.fetch_channel(FORUM_CHANNEL_ID)

            if not isinstance(channel, discord.ForumChannel):
                raise TypeError(
                    f"Channel {FORUM_CHANNEL_ID} is a {type(channel).__name__}, not a ForumChannel!"
                )

            seen_ids = await get_seen_listing_ids(channel, limit=50)
            print(f"Found {len(seen_ids)} previously posted items in the forum.")

            print(f"Scraping '{SEARCH_KEYWORD}' (last {MAX_AGE_HOURS}h) within {SEARCH_RADIUS_KM}km of {SEARCH_LOCATION}...")
            listings = await asyncio.to_thread(fetch_marketplace_listings)
            print(f"Retrieved {len(listings)} listings from Apify.")

            new_posts = 0
            for item in listings:
                url = get_url(item)
                listing_id = str(item.get("id") or extract_listing_id(url) or "")
                raw_title = get_raw_title(item)

                if not listing_id or listing_id in seen_ids:
                    continue

                if SEARCH_KEYWORD.lower() not in raw_title.lower():
                    continue

                is_recent, listed_age = is_within_max_age(item, MAX_AGE_HOURS)
                if not is_recent:
                    print(f"Skipped '{raw_title[:35]}...' (Listed {listed_age} > {MAX_AGE_HOURS}h)")
                    continue

                post_title, embed = build_embed(item, listed_age)
                await channel.create_thread(name=post_title, embed=embed)
                seen_ids.add(listing_id)
                new_posts += 1
                await asyncio.sleep(1.5)

            print(f"Done. Created {new_posts} new forum post(s).")
        except Exception as e:
            print(f"Error during check: {e}")
        finally:
            await self.close()


if __name__ == "__main__":
    intents = discord.Intents.default()
    intents.message_content = True
    client = MarketplaceMonitorClient(intents=intents)
    client.run(DISCORD_TOKEN)