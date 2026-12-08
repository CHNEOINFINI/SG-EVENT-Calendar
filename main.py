import asyncio
import json
import re
from pathlib import Path
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from dateutil.parser import isoparse
from playwright.async_api import async_playwright

BASE = "https://www.thekallang.com.sg"
LISTING = BASE + "/en/things-to-do/events.html"

SOURCES = [
    LISTING,
    LISTING + "?event-type=entertainment",
    LISTING + "?event-type=sport",
    LISTING + "?event-type=community",
    LISTING + "?event-type=lifestyle",
]

OUTPUT = Path("data/events.json")


def walk_json(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def clean_date(value):
    if not value:
        return None
    try:
        return isoparse(value).date().isoformat()
    except (ValueError, TypeError):
        return None


def extract_events(html, url):
    soup = BeautifulSoup(html, "html.parser")
    events = []

    for script in soup.select(
        'script[type="application/ld+json"]'
    ):
        try:
            payload = json.loads(script.get_text())
        except (ValueError, TypeError):
            continue

        for item in walk_json(payload):
            types = item.get("@type", [])
            if isinstance(types, str):
                types = [types]

            if not any(
                t.endswith("Event") for t in types
                if isinstance(t, str)
            ):
                continue

            name = item.get("name")
            start = clean_date(item.get("startDate"))
            end = clean_date(item.get("endDate")) or start

            if not name or not start or end < start:
                continue

            location = item.get("location", {})
            if isinstance(location, list):
                location = location[0] if location else {}

            venue = (
                location.get("name", "The Kallang")
                if isinstance(location, dict)
                else str(location)
            )

            events.append({
                "name": name,
                "group": "The Kallang",
                "venue": venue,
                "start_date": start,
                "end_date": end,
                "start_time_raw": item.get("startDate", ""),
                "end_time_raw": item.get("endDate", ""),
                "source": url,
                "status": item.get("eventStatus", ""),
                "color": "11",
            })

    return events


async def collect_links(page, source):
    await page.goto(
        source,
        wait_until="domcontentloaded",
        timeout=60000
    )
    await page.wait_for_timeout(4000)

    links = set()
    visited = set()
    expected = None

    for _ in range(30):
        await page.evaluate(
            "window.scrollTo(0, document.body.scrollHeight)"
        )
        await page.wait_for_timeout(1200)

        soup = BeautifulSoup(
            await page.content(), "html.parser"
        )

        match = re.search(
            r"(\d+)\s+results?\b",
            soup.get_text(" ", strip=True),
            re.I
        )
        if match and expected is None:
            expected = int(match.group(1))

        for anchor in soup.select("a[href]"):
            url = urljoin(BASE, anchor["href"])
            parsed = urlparse(url)

            if (
                parsed.netloc == urlparse(BASE).netloc
                and "/things-to-do/events/" in parsed.path
                and parsed.path.endswith(".html")
            ):
                links.add(
                    parsed._replace(
                        query="", fragment=""
                    ).geturl()
                )

        signature = (page.url, tuple(sorted(links)))
        if signature in visited:
            break
        visited.add(signature)

        advanced = False

        for label in [
            r"load more",
            r"show more",
            r"view more",
            r"^next$",
        ]:
            for role in ["button", "link"]:
                control = page.get_by_role(
                    role, name=re.compile(label, re.I)
                ).first

                if (
                    await control.count()
                    and await control.is_visible()
                    and await control.is_enabled()
                ):
                    try:
                        await control.click(timeout=5000)
                        await page.wait_for_timeout(2500)
                        advanced = True
                        break
                    except Exception:
                        pass

            if advanced:
                break

        if not advanced:
            break

    return links, expected


async def main():
    events = {}
    links = set()
    errors = []
    coverage = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()

        for source in SOURCES:
            try:
                found, expected = await collect_links(
                    page, source
                )
                links.update(found)

                coverage.append({
                    "source": source,
                    "reported_count": expected,
                    "links_found": len(found),
                    "status": (
                        "COUNT_MATCH"
                        if expected is not None
                        and expected == len(found)
                        else "REVIEW_REQUIRED"
                    ),
                })

            except Exception as exc:
                errors.append({
                    "source": source,
                    "error": str(exc),
                })

        for url in sorted(links):
            try:
                await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=60000
                )
                await page.wait_for_timeout(1200)

                records = extract_events(
                    await page.content(), url
                )

                if not records:
                    errors.append({
                        "source": url,
                        "error": "No usable structured event dates"
                    })

                for event in records:
                    key = (
                        event["source"],
                        event["start_date"],
                        event["name"]
                    )
                    events[key] = event

            except Exception as exc:
                errors.append({
                    "source": url,
                    "error": str(exc),
                })

        await browser.close()

    today = datetime.now().date().isoformat()

    result = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "links_found": len(links),
        "events_found": len(events),
        "coverage": coverage,
        "errors": errors,
        "events": sorted(
            [
                e for e in events.values()
                if e["end_date"] >= today
            ],
            key=lambda e: e["start_date"]
        ),
    }

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(
        json.dumps(result, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print("Links found:", len(links))
    print("Events extracted:", len(events))
    print("Extraction errors:", len(errors))

    if not links or not events:
        raise RuntimeError(
            "Extraction unsuccessful. Inspect the workflow log."
        )


if __name__ == "__main__":
    asyncio.run(main())
