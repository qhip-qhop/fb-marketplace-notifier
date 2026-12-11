import os
import re
import json
import asyncio
from datetime import datetime, timezone, timedelta
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from apify_client import ApifyClient

# 1. Load environment variables (works both locally with .env and in GitHub Actions)
env_path = Path(__file__).resolve().parent / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
APIFY_TOKEN = os.getenv("APIFY_TOKEN")
raw_channel_id = os.getenv("CHANNEL_ID")

# Set RUN_ONCE=true on GitHub Actions; false when running continuously on your PC
RUN_ONCE = os.getenv("RUN_ONCE", "true").lower() == "true"
LOOP_SECONDS = int(os.getenv("LOOP_SECONDS", "300"))

if not all([DISCORD_TOKEN, APIFY_TOKEN, raw_channel_id]):
    raise ValueError("Missing DISCORD_TOKEN, APIFY_TOKEN, or CHANNEL_ID environment variables!")

FORUM_CHANNEL_ID = int(raw_channel_id)
PH_TZ = timezone(timedelta(hours=8))  # Philippine Standard Time (UTC+8)

# Default configuration (used if no config post exists yet)
DEFAULT_CONFIG = {
    "keywords": ["macbook"],
    "location": "Cebu City, Philippines",
    "radius_km": 10,
    "max_age_hours": 3,
    "min_price": 0,
    "max_price": 0,  # 0 = no upper limit
    "max_results": 15,
    "paused": False,
}

CONFIG_HEADER = "⚙️ **MONITOR_CONFIG**"


# --- Discord Config & Heartbeat Storage ---

def format_config_message(config: dict, heartbeat_status: str = "Waiting for first scan...") -> str:
    """Formats the JSON config block plus the live heartbeat footer."""
    return (
        f"{CONFIG_HEADER}\n"
        f"```json\n{json.dumps(config, indent=2)}\n```\n"
        f"💓 **Heartbeat:** {heartbeat_status}"
    )


async def get_or_create_config(forum: discord.ForumChannel) -> tuple[dict, discord.Message]:
    """Reads parameters from the config post in the forum, or creates one."""
    all_threads = list(forum.threads)
    async for archived in forum.archived_threads(limit=20):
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
    """Updates the stored JSON config and heartbeat line in Discord."""
    if heartbeat_status is None:
        # Preserve existing heartbeat line if only config parameters were edited
        existing_match = re.search(r"💓 \*\*Heartbeat:\*\* (.+)", config_msg.content)
        heartbeat_status = existing_match.group(1) if existing_match else "Ready"

    await config_msg.edit(content=format_config_message(config, heartbeat_status))


# --- Helpers ---

def extract_listing_id(text: str) -> str | None:
    if not text:
        return None
    match = re.search(r"/marketplace/item/(\d+)", text)
    return match.group(1) if match else None


async def get_seen_listing_ids(forum: discord.ForumChannel, limit: int = 50) -> set[str]:
    seen_ids = set()
    threads = list(forum.threads)
    async for archived in forum.archived_threads(limit=limit):
        threads.append(archived)

    for thread in threads[:limit]:
        if thread.name == CONFIG_HEADER:
            continue
        item_id = extract_listing_id(thread.name)
        if item_id:
            seen_ids.add(item_id)

        try:
            starter_msg = thread.starter_message or await thread.fetch_message(thread.id)
            for embed in starter_msg.embeds:
                for candidate in (embed.url, embed.footer.text if embed.footer else ""):
                    item_id = extract_listing_id(candidate)
                    if item_id:
                        seen_ids.add(item_id)
        except discord.NotFound:
            continue

    return seen_ids


def fetch_marketplace_listings(config: dict) -> list[dict]:
    """Safely fetches listings from Apify, always returning a list even if 0 items are found."""
    client = ApifyClient(APIFY_TOKEN)
    run_input = {
        "searchQueries": config["keywords"],
        "locations": [config["location"]],
        "radius": config["radius_km"],
        "daysSinceListed": 1,
        "maxItems": config["max_results"],
        "sortBy": "newest",
    }
    run = client.actor("apimy/facebook-marketplace-scraper").call(run_input=run_input)
    if not run or not getattr(run, "default_dataset_id", None):
        return []

    dataset_page = client.dataset(run.default_dataset_id).list_items()
    return dataset_page.items if (dataset_page and dataset_page.items) else []


def parse_numeric_price(item: dict) -> int | None:
    price_info = item.get("listing_price")
    raw = (
        price_info.get("amount")
        if isinstance(price_info, dict)
        else item.get("price") or item.get("formattedPrice")
    )
    if raw is None:
        return None
    digits = re.sub(r"[^\d]", "", str(raw))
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
                if ts > 1e12:
                    ts /= 1000.0
                listed_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            else:
                listed_dt = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                if listed_dt.tzinfo is None:
                    listed_dt = listed_dt.replace(tzinfo=timezone.utc)

            age_hours = (now - listed_dt).total_seconds() / 3600.0
            label = f"{max(1, int(age_hours * 60))}m ago" if age_hours < 1 else f"{age_hours:.1f}h ago"
            return age_hours <= max_hours, label
        except (ValueError, TypeError):
            pass

    rel_text = str(
        item.get("listedTime") or item.get("timeAgo") or item.get("dateListed") or ""
    ).lower()
    if rel_text:
        if any(w in rel_text for w in ("just now", "second", "min", "sec")):
            return True, rel_text
        hour_match = re.search(r"(\d+)\s*(?:hour|hr)", rel_text)
        if hour_match:
            return int(hour_match.group(1)) <= max_hours, rel_text
        if any(w in rel_text for w in ("day", "week", "month", "year")):
            return False, rel_text

    return True, "Recently listed"


def get_raw_title(item: dict) -> str:
    return str(
        item.get("marketplace_listing_title") or item.get("title") or item.get("name") or ""
    ).strip()


def get_url(item: dict) -> str:
    url = item.get("url") or item.get("listingUrl") or item.get("link") or ""
    if not url and item.get("id"):
        url = f"https://www.facebook.com/marketplace/item/{item['id']}/"
    return str(url)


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
    raw_title = get_raw_title(item)
    headline, extra_notes = format_title_and_notes(raw_title)
    url = get_url(item)
    price = format_price(item)

    location_info = item.get("location")
    if isinstance(location_info, dict):
        location = (
            location_info.get("reverse_geocode", {}).get("city_page", {}).get("display_name")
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
    embed.add_field(name="📍 Location", value=f"{location} (≤{radius_km}km)", inline=True)
    embed.add_field(name="🕒 Listed", value=listed_age, inline=True)

    photo = item.get("primary_listing_photo")
    image_url = photo.get("image", {}).get("uri") if isinstance(photo, dict) else None
    if not image_url:
        image_url = item.get("imageUrl") or item.get("image") or item.get("primaryPhoto")
    if image_url:
        embed.set_image(url=str(image_url))

    embed.set_footer(text=f"ID: {extract_listing_id(url)} • {url}")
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

    async def run_check(self) -> str:
        config_msg = None
        config = None
        now_pht = datetime.now(PH_TZ).strftime("%b %d, %Y %I:%M %p PHT")

        try:
            channel = self.get_channel(FORUM_CHANNEL_ID) or await self.fetch_channel(FORUM_CHANNEL_ID)

            if not isinstance(channel, discord.ForumChannel):
                raise TypeError(
                    f"Channel {FORUM_CHANNEL_ID} is a {type(channel).__name__}, not a ForumChannel!"
                )

            config, config_msg = await get_or_create_config(channel)

            if config.get("paused"):
                msg = f"Paused (checked at {now_pht})"
                await save_config(config_msg, config, heartbeat_status=msg)
                print(msg)
                return f"⏸️ {msg}"

            seen_ids = await get_seen_listing_ids(channel, limit=50)
            print(f"[{now_pht}] Checking {config['keywords']} in {config['location']}...")

            listings = await asyncio.to_thread(fetch_marketplace_listings, config)
            if not listings:
                heartbeat = f"Last checked **{now_pht}** — 0 listings returned by Marketplace."
                await save_config(config_msg, config, heartbeat_status=heartbeat)
                print(heartbeat)
                return f"🔍 {heartbeat}"

            print(f"Retrieved {len(listings)} listings from Apify.")

            new_posts = 0
            keywords = [k.lower() for k in config["keywords"]]
            min_p = config.get("min_price", 0)
            max_p = config.get("max_price", 0)

            for item in listings:
                if not isinstance(item, dict):
                    continue

                url = get_url(item)
                listing_id = str(item.get("id") or extract_listing_id(url) or "")
                raw_title = get_raw_title(item)

                if not listing_id or listing_id in seen_ids:
                    continue

                if not any(kw in raw_title.lower() for kw in keywords):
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
                new_posts += 1
                await asyncio.sleep(1.5)

            heartbeat = f"Last checked **{now_pht}** — scanned {len(listings)} item(s), posted **{new_posts}** new match(es)."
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


# --- Slash Commands ---

@client.tree.command(name="config", description="Update Facebook Marketplace monitor parameters")
@app_commands.describe(
    keywords="Comma-separated keywords (e.g., 'macbook, ipad pro')",
    location="City/area (e.g., 'Cebu City, Philippines')",
    radius_km="Search radius in km (e.g., 10)",
    max_age_hours="Only notify for items listed within X hours",
    min_price="Minimum price in PHP (0 to disable)",
    max_price="Maximum price in PHP (0 to disable)",
    paused="Pause or resume scraping",
)
async def update_config(
    interaction: discord.Interaction,
    keywords: str | None = None,
    location: str | None = None,
    radius_km: int | None = None,
    max_age_hours: int | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    paused: bool | None = None,
):
    await interaction.response.defer(ephemeral=True)
    forum = client.get_channel(FORUM_CHANNEL_ID) or await client.fetch_channel(FORUM_CHANNEL_ID)
    config, config_msg = await get_or_create_config(forum)

    if keywords is not None:
        config["keywords"] = [k.strip() for k in keywords.split(",") if k.strip()]
    if location is not None:
        config["location"] = location.strip()
    if radius_km is not None:
        config["radius_km"] = radius_km
    if max_age_hours is not None:
        config["max_age_hours"] = max_age_hours
    if min_price is not None:
        config["min_price"] = min_price
    if max_price is not None:
        config["max_price"] = max_price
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
    result_summary = await client.run_check()
    await interaction.followup.send(result_summary, ephemeral=True)


if __name__ == "__main__":
    client.run(DISCORD_TOKEN)