#!/usr/bin/env python3
"""Collect public Google Maps listing details sequentially into a CSV.

This script intentionally uses one visible browser and never attempts to defeat
CAPTCHA or other access controls.  It has no fabricated fallback values:
unavailable fields remain blank and are logged.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit, urlunsplit

from playwright.async_api import Browser, Error as PlaywrightError, Page, TimeoutError as PlaywrightTimeout, async_playwright


CSV_COLUMNS = [
    "Nama", "Kategori pencarian", "Kategori Google Maps", "Alamat", "Kecamatan",
    "Nomor telepon", "Website", "Rating", "Jumlah ulasan", "Status",
    "Jam operasional", "Jam buka", "Jam tutup", "URL Google Maps", "Diambil pada",
]
LEGACY_CSV_COLUMNS = {
    "name": "Nama",
    "category": "Kategori Google Maps",
    "address": "Alamat",
    "kecamatan": "Kecamatan",
    "phone": "Nomor telepon",
    "website": "Website",
    "rating": "Rating",
    "rating_count": "Jumlah ulasan",
    "status": "Status",
    "opening_hours": "Jam operasional",
    "opens_at": "Jam buka",
    "closes_at": "Jam tutup",
    "google_maps_url": "URL Google Maps",
    "fetched_at": "Diambil pada",
}
BLOCK_MARKERS = (
    "unusual traffic", "our systems have detected unusual traffic", "recaptcha",
    "captcha", "automated queries", "traffic tidak biasa", "lalu lintas tidak biasa",
)


class AccessBlocked(RuntimeError):
    """Raised when a CAPTCHA or Google access block is visible."""


class PlaceDetailsUnavailable(RuntimeError):
    """Raised when a clicked Maps result has not rendered its detail panel."""


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def write_json_atomic(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
    temporary.replace(path)


def configure_logging(log_path: Path) -> logging.Logger:
    logger = logging.getLogger("umkm_maps")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(log_path, encoding="utf-8")):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def normalized_text(value: str) -> str:
    return " ".join(value.lower().split())


def normalized_url(value: str) -> str:
    """Drops volatile query text so the same Maps place URL deduplicates safely."""
    try:
        parts = urlsplit(value)
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))
    except ValueError:
        return value.strip()


def listing_key(row: dict[str, str]) -> tuple[str, str]:
    return (normalized_text(row.get("Nama", "")), normalized_text(row.get("Alamat", "")))


def existing_deduplication(csv_path: Path, logger: logging.Logger) -> tuple[set[str], set[tuple[str, str]]]:
    urls: set[str] = set()
    names_addresses: set[tuple[str, str]] = set()
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return urls, names_addresses
    try:
        with csv_path.open("r", newline="", encoding="utf-8-sig") as file:
            for row in csv.DictReader(file):
                if row.get("URL Google Maps"):
                    urls.add(normalized_url(row["URL Google Maps"]))
                key = listing_key(row)
                if all(key):
                    names_addresses.add(key)
    except (OSError, csv.Error) as exc:
        logger.warning("Tidak dapat membaca CSV yang sudah ada untuk deduplikasi: %s", exc)
    return urls, names_addresses


def ensure_csv_header(csv_path: Path) -> None:
    if csv_path.exists() and csv_path.stat().st_size > 0:
        return
    with csv_path.open("w", newline="", encoding="utf-8-sig") as file:
        csv.DictWriter(file, fieldnames=CSV_COLUMNS).writeheader()


def migrate_csv_schema(csv_path: Path, logger: logging.Logger) -> set[str]:
    """Upgrade an older CSV and return kecamatan with a proven-invalid old title."""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return set()
    with csv_path.open("r", newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        old_columns = reader.fieldnames or []
        rows = list(reader)
    if old_columns == CSV_COLUMNS:
        return set()

    backup_path = csv_path.with_name(csv_path.stem + ".pre_schema_change.bak.csv")
    if backup_path.exists():
        backup_path = csv_path.with_name(
            csv_path.stem + ".pre_schema_change." + datetime.now().strftime("%Y%m%d%H%M%S") + ".bak.csv"
        )
    csv_path.replace(backup_path)

    invalid_kecamatan: set[str] = set()
    kept_rows: list[dict[str, str]] = []
    for old_row in rows:
        # "Hasil" / "Results" is a Maps interface heading, not a place name.
        old_name = old_row.get("Nama", old_row.get("name", ""))
        if normalized_text(old_name) in {"hasil", "results"}:
            kecamatan = old_row.get("Kecamatan", old_row.get("kecamatan", "")).strip()
            if kecamatan:
                invalid_kecamatan.add(kecamatan)
            continue
        converted = {column: old_row.get(column, "") for column in CSV_COLUMNS}
        for old_column, new_column in LEGACY_CSV_COLUMNS.items():
            if not converted[new_column]:
                converted[new_column] = old_row.get(old_column, "")
        kept_rows.append(converted)

    with csv_path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(kept_rows)
    logger.warning(
        "Skema CSV diperbarui. %d baris nama UI tidak valid dibuang; salinan lama: %s",
        len(rows) - len(kept_rows), backup_path.name,
    )
    return invalid_kecamatan


def append_row(csv_path: Path, row: dict[str, str]) -> None:
    # Opening and closing the file for each listing deliberately preserves data on a crash.
    with csv_path.open("a", newline="", encoding="utf-8-sig") as file:
        csv.DictWriter(file, fieldnames=CSV_COLUMNS).writerow(row)
        file.flush()


def upsert_row(csv_path: Path, new_row: dict[str, str]) -> str:
    """Persist one place, enriching an existing matching row when available.

    Only non-empty values just extracted from Maps replace old values.  This
    lets a resumed run repair previously blank fields without inventing data.
    """
    with csv_path.open("r", newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))

    new_url = normalized_url(new_row["URL Google Maps"])
    new_key = listing_key(new_row)
    match_index = next((
        index for index, existing in enumerate(rows)
        if (
            existing.get("URL Google Maps")
            and normalized_url(existing["URL Google Maps"]) == new_url
        ) or (all(new_key) and listing_key(existing) == new_key)
    ), None)
    if match_index is None:
        append_row(csv_path, new_row)
        return "ditambahkan"

    merged = rows[match_index].copy()
    changed = False
    for column in CSV_COLUMNS:
        value = new_row.get(column, "")
        if value and merged.get(column, "") != value:
            merged[column] = value
            changed = True
    if not changed:
        return "sudah ada"

    rows[match_index] = merged
    temporary = csv_path.with_suffix(csv_path.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
        file.flush()
    temporary.replace(csv_path)
    return "diperbarui"


def format_phone(raw: str) -> str:
    """Normalize confidently Indonesian numbers; leave ambiguous values untouched."""
    raw = raw.strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") and digits.startswith("62"):
        return "+" + digits
    if digits.startswith("62"):
        return "+" + digits
    if digits.startswith("0"):
        return "+62" + digits[1:]
    return raw


def parse_rating(label: str) -> tuple[str, str]:
    # Read only the rating element; never scan the whole page for a number.
    rating_match = re.search(r"(?m)^\s*([0-5](?:[,.]\d+)?)\s*$", label)
    if not rating_match:
        rating_match = re.search(r"([0-5](?:[,.]\d+)?)\s*(?:bintang|star)", label, re.IGNORECASE)
    count_match = re.search(r"(?m)^\s*\(([\d.,]+)\)\s*$", label)
    if not count_match:
        count_match = re.search(r"([\d.,]+)\s*(?:ulasan|reviews?)\b", label, re.IGNORECASE)
    rating = rating_match.group(1).replace(",", ".") if rating_match else ""
    rating_count = re.sub(r"\D", "", count_match.group(1)) if count_match else ""
    return rating, rating_count


async def pause(config: dict[str, Any], kind: str = "action") -> None:
    low, high = config[f"{kind}_delay_seconds"]
    await asyncio.sleep(random.uniform(float(low), float(high)))


async def assert_not_blocked(page: Page) -> None:
    body = (await page.locator("body").inner_text(timeout=5_000)).lower()
    if "/sorry/" in page.url.lower() or any(marker in body for marker in BLOCK_MARKERS):
        raise AccessBlocked("CAPTCHA, halaman unusual traffic, atau blokir Google terdeteksi")


async def first_text(scope: Any, selectors: list[str]) -> str:
    for selector in selectors:
        try:
            locator = scope.locator(selector).first
            if await locator.count() and await locator.is_visible(timeout=1_000):
                value = (await locator.inner_text(timeout=1_000)).strip()
                if value:
                    return value
        except (PlaywrightTimeout, PlaywrightError):
            continue
    return ""


async def first_attribute(scope: Any, selectors: list[str], attribute: str) -> str:
    for selector in selectors:
        try:
            locator = scope.locator(selector).first
            if await locator.count():
                value = await locator.get_attribute(attribute, timeout=1_000)
                if value:
                    return value.strip()
        except (PlaywrightTimeout, PlaywrightError):
            continue
    return ""


async def collect_result_urls(page: Page, maximum: int, config: dict[str, Any], logger: logging.Logger) -> tuple[list[str], bool]:
    feed = page.locator('div[role="feed"]').first
    try:
        await feed.wait_for(state="visible", timeout=15_000)
    except PlaywrightTimeout:
        logger.warning("Panel hasil (role=feed) tidak ditemukan.")
        return [], False

    seen: list[str] = []
    unchanged_rounds = 0
    while len(seen) < maximum:
        await assert_not_blocked(page)
        anchors = page.locator('div[role="feed"] a[href*="/maps/place/"]')
        try:
            hrefs = await anchors.evaluate_all("els => els.map(e => e.href).filter(Boolean)")
        except PlaywrightError:
            hrefs = []
        before = len(seen)
        for href in hrefs:
            if href not in seen:
                seen.append(href)
                if len(seen) == maximum:
                    break
        if len(seen) >= maximum:
            logger.info("Terkumpul %d URL hasil (batas %d).", len(seen), maximum)
            return seen, True
        try:
            scroll_state = await feed.evaluate("""el => {
                el.scrollBy(0, Math.max(900, el.clientHeight));
                return { top: el.scrollTop, max: el.scrollHeight - el.clientHeight };
            }""")
        except PlaywrightError:
            logger.warning("Panel hasil tidak dapat di-scroll.")
            return seen, False
        await pause(config)
        panel_text = (await feed.inner_text()).lower()
        at_end_label = any(phrase in panel_text for phrase in (
            "you've reached the end of the list", "reached the end of the list",
            "anda telah mencapai akhir daftar", "akhir daftar",
        ))
        no_results_label = any(phrase in panel_text for phrase in (
            "tidak menemukan hasil", "no results found", "no results",
        ))
        at_bottom = scroll_state["top"] >= max(0, scroll_state["max"] - 2)
        if len(seen) == before and at_bottom and (at_end_label or no_results_label):
            logger.info("Akhir daftar hasil terdeteksi (%d URL).", len(seen))
            return seen, True
        if len(seen) == before and at_bottom:
            unchanged_rounds += 1
        else:
            unchanged_rounds = 0
        if unchanged_rounds >= 5:
            logger.warning("Daftar hasil tidak lagi bertambah, tetapi akhir daftar tidak dapat dipastikan. Query tidak akan ditandai selesai agar aman untuk resume.")
            return seen, False


async def click_result(
    page: Page, target_url: str, config: dict[str, Any], logger: logging.Logger, reset_to_top: bool = False
) -> bool:
    """Find and click a result even when Maps virtualizes older list items."""
    feed = page.locator('div[role="feed"]').first
    anchors = page.locator('div[role="feed"] a[href*="/maps/place/"]')
    target = normalized_url(target_url)
    try:
        await feed.wait_for(state="visible", timeout=10_000)
        # Maps removes off-screen links from its DOM. The first result starts
        # at the top; later calls keep the current panel position so results
        # are followed in order instead of re-scanning from the top each time.
        if reset_to_top:
            await feed.evaluate("el => { el.scrollTop = 0; }")
            await pause(config)
        for _ in range(60):
            await assert_not_blocked(page)
            hrefs = await anchors.evaluate_all("els => els.map(e => e.href)")
            index = next((i for i, href in enumerate(hrefs) if normalized_url(href) == target), None)
            if index is not None:
                await anchors.nth(index).click(timeout=10_000)
                await page.wait_for_timeout(750)
                return True
            scroll_state = await feed.evaluate("""el => {
                el.scrollBy(0, Math.max(900, el.clientHeight));
                return { top: el.scrollTop, max: el.scrollHeight - el.clientHeight };
            }""")
            await pause(config)
            if scroll_state["top"] >= max(0, scroll_state["max"] - 2):
                # One last read after lazy-loaded items have had a chance to render.
                hrefs = await anchors.evaluate_all("els => els.map(e => e.href)")
                index = next((i for i, href in enumerate(hrefs) if normalized_url(href) == target), None)
                if index is not None:
                    await anchors.nth(index).click(timeout=10_000)
                    await page.wait_for_timeout(750)
                    return True
                break
        logger.warning("Hasil tidak ditemukan lagi setelah panel ditelusuri ulang: %s", target_url)
        return False
    except (PlaywrightTimeout, PlaywrightError) as exc:
        logger.warning("Gagal klik hasil %s: %s", target_url, exc)
        return False


async def extract_place(
    page: Page, category_query: str, kecamatan: str, source_url: str, logger: logging.Logger
) -> dict[str, str] | None:
    await assert_not_blocked(page)
    try:
        await page.locator("h1.DUwDvf").first.wait_for(state="visible", timeout=12_000)
        place_panel = page.locator("h1.DUwDvf").locator("xpath=ancestor::*[@role='main']").first
        body = await place_panel.inner_text(timeout=10_000)
    except (PlaywrightTimeout, PlaywrightError) as exc:
        logger.warning("Panel detail tempat belum tersedia untuk URL %s: %s", source_url, exc)
        raise PlaceDetailsUnavailable(source_url) from exc
    await assert_not_blocked(page)

    if re.search(r"tutup\s+permanen", body, re.IGNORECASE):
        logger.info("Dilewati karena tutup permanen: %s", source_url)
        return None

    # Generic h1 is the Maps panel heading "Hasil". Never use it as a name.
    name = await first_text(place_panel, ["h1.DUwDvf", "h1[class*='DUwDvf']"])
    if not name:
        logger.warning("Nama detail tempat belum tersedia untuk URL %s.", source_url)
        raise PlaceDetailsUnavailable(source_url)
    category_selectors = [
        'button[jsaction*="pane.rating.category"]',
        'button[aria-label][jsaction*="category"]',
        'button[jsaction*="category"]',
    ]
    header_panel = place_panel.locator("h1.DUwDvf").locator("xpath=../..").first
    maps_category = await first_attribute(header_panel, category_selectors, "aria-label")
    # Some Maps layouts render the category as visible button text without an aria-label.
    if not maps_category:
        maps_category = await first_text(header_panel, category_selectors)
    address = await first_attribute(place_panel, [
        'button[data-item-id^="address"]', 'button[aria-label^="Alamat:"]', 'button[aria-label^="Address:"]',
    ], "aria-label")
    address = re.sub(r"^(Alamat|Address):\s*", "", address, flags=re.IGNORECASE)
    phone = await first_attribute(place_panel, [
        'button[data-item-id^="phone:tel:"]', 'button[aria-label^="Telepon:"]', 'button[aria-label^="Phone:"]',
    ], "aria-label")
    phone = re.sub(r"^(Telepon|Phone):\s*", "", phone, flags=re.IGNORECASE)
    website = await first_attribute(place_panel, [
        'a[data-item-id="authority"]', 'a[aria-label^="Situs web:"]', 'a[aria-label^="Website:"]',
    ], "href")
    rating_label = await first_text(header_panel, [".F7nice", ".LBgpqf"])
    if not rating_label:
        rating_label = await first_attribute(place_panel, [
        'button[jsaction*="pane.rating.moreReviews"]',
        'button[aria-label*="ulasan"]', 'button[aria-label*="review"]',
        'span[aria-label*="bintang"]', 'span[aria-label*="star"]',
    ], "aria-label")
    rating, rating_count = parse_rating(rating_label)
    hours_button = place_panel.locator('div[role="button"][jsaction*="openhours"]').first
    hours_row = hours_button.locator("xpath=..")
    # Google Maps already exposes today's complete time range in this table.
    hours_label = await first_attribute(hours_row, ['td[role="text"]'], "aria-label")
    if not hours_label:
        hours_label = await first_attribute(place_panel, [
            'button[data-item-id="oh"]', 'button[aria-label^="Jam:"]', 'button[aria-label^="Hours:"]',
        ], "aria-label")
    if not hours_label:
        hours_label = await first_text(place_panel, ['button[data-item-id="oh"]'])
    if not hours_label:
        # The current Maps layout renders the active schedule as plain text in
        # the place panel, e.g. "Buka · Tutup pukul 21.30".
        hours_label = next((
            line.strip() for line in body.splitlines()
            if re.match(r"^(?:buka|tutup|open|closed)\b", line.strip(), re.IGNORECASE)
            and ("pukul" in line.lower() or "jam" in line.lower())
        ), "")
    opening_hours = re.sub(r"^(Jam|Hours):\s*", "", hours_label, flags=re.IGNORECASE).strip()
    time_range = re.search(r"(\d{1,2}(?:[.:]\d{2})?)\s*(?:–|—|-|hingga|sampai|to)\s*(\d{1,2}(?:[.:]\d{2})?)", opening_hours, re.IGNORECASE)
    opens_at = time_range.group(1) if time_range else ""
    closes_at = time_range.group(2) if time_range else ""
    if not opens_at:
        open_match = re.search(r"(?:buka|open)\s*(?:pukul|at)?\s*(\d{1,2}(?:[.:]\d{2})?)", opening_hours, re.IGNORECASE)
        opens_at = open_match.group(1) if open_match else ""
    if not closes_at:
        close_match = re.search(r"(?:tutup|closes?)\s*(?:pukul|at)?\s*(\d{1,2}(?:[.:]\d{2})?)", opening_hours, re.IGNORECASE)
        closes_at = close_match.group(1) if close_match else ""
    if re.search(r"(?mi)^(?:buka|open)(?:\s*[⋅·]|\s*$)", body):
        status = "buka"
    elif re.search(r"(?mi)^(?:tutup|closed)(?:\s*[⋅·]|\s*$)", body):
        status = "tutup"
    else:
        status = ""
    if re.match(r"^(?:buka|open)\b", opening_hours, re.IGNORECASE):
        status = "buka"
    elif re.match(r"^(?:tutup|closed)\b", opening_hours, re.IGNORECASE):
        status = "tutup"
    maps_url = page.url if "/maps/place/" in page.url else source_url

    fields = {
        "Nama": name, "Kategori Google Maps": maps_category, "Alamat": address,
        "Nomor telepon": phone, "Website": website, "Rating": rating,
        "Jumlah ulasan": rating_count, "Jam operasional": opening_hours,
    }
    for field, value in fields.items():
        if not value:
            logger.warning("Field '%s' tidak ditemukan untuk URL %s; dibiarkan kosong.", field, maps_url)

    return {
        "Nama": name, "Kategori pencarian": category_query, "Kategori Google Maps": maps_category,
        "Alamat": address, "Kecamatan": kecamatan, "Nomor telepon": format_phone(phone) if phone else "",
        "Website": website, "Rating": rating, "Jumlah ulasan": rating_count, "Status": status,
        "Jam operasional": opening_hours, "Jam buka": opens_at, "Jam tutup": closes_at,
        # WIB is a fixed UTC+07:00 offset.  Using a fixed offset avoids a
        # Windows-only dependency on the optional IANA tzdata package.
        "URL Google Maps": maps_url,
        "Diambil pada": datetime.now(timezone(timedelta(hours=7))).isoformat(timespec="seconds"),
    }


async def return_to_results(page: Page, search_url: str, config: dict[str, Any], logger: logging.Logger) -> bool:
    try:
        await page.go_back(wait_until="domcontentloaded", timeout=20_000)
        await pause(config)
        await assert_not_blocked(page)
        await page.locator('div[role="feed"]').first.wait_for(state="visible", timeout=10_000)
        return True
    except (PlaywrightTimeout, PlaywrightError):
        logger.warning("Tidak dapat kembali ke panel hasil; memuat ulang query saat ini.")
        await page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
        await pause(config)
        await assert_not_blocked(page)
        return await page.locator('div[role="feed"]').first.is_visible(timeout=10_000)


async def enrich_existing_csv(
    page: Page, csv_path: Path, config: dict[str, Any], logger: logging.Logger
) -> int:
    """Fill blank detail fields in existing CSV rows using their saved Maps URLs."""
    targets = (
        "Kategori Google Maps", "Rating", "Jumlah ulasan", "Jam operasional", "Jam buka", "Jam tutup",
    )
    with csv_path.open("r", newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    pending = [
        row for row in rows
        if row.get("URL Google Maps") and any(not row.get(column, "").strip() for column in targets)
    ]
    logger.info("Mode lengkapi CSV: %d dari %d baris perlu diperiksa.", len(pending), len(rows))
    updated = 0
    for index, existing in enumerate(pending, start=1):
        url = existing["URL Google Maps"]
        logger.info("Melengkapi %d/%d: %s", index, len(pending), existing.get("Nama") or url)
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        await pause(config)
        await assert_not_blocked(page)
        try:
            extracted = await extract_place(
                page, existing.get("Kategori pencarian", ""), existing.get("Kecamatan", ""), url, logger
            )
        except PlaceDetailsUnavailable:
            logger.warning("Baris belum dapat dilengkapi dan akan dicoba pada menjalankan mode ini berikutnya: %s", url)
            continue
        if extracted is not None:
            result = upsert_row(csv_path, extracted)
            if result == "diperbarui":
                updated += 1
                logger.info("Diperbarui: %s", extracted["Nama"] or url)
        await pause(config)
    logger.info("Mode lengkapi CSV selesai: %d baris diperbarui.", updated)
    return 0


def validate_config(config: dict[str, Any]) -> None:
    for key in ("categories", "kecamatan"):
        if not isinstance(config.get(key), list) or not all(isinstance(item, str) and item.strip() for item in config[key]):
            raise ValueError(f"config '{key}' harus berupa daftar teks yang tidak kosong.")
    if not config["categories"]:
        raise ValueError("config 'categories' masih kosong. Isi dengan kategori UMKM yang ingin Anda cari.")
    if not config["kecamatan"]:
        raise ValueError("config 'kecamatan' masih kosong.")
    if int(config.get("max_results_per_query", 0)) < 1:
        raise ValueError("max_results_per_query harus minimal 1.")
    for key in ("action_delay_seconds", "query_delay_seconds"):
        value = config.get(key)
        if not isinstance(value, list) or len(value) != 2 or float(value[0]) > float(value[1]) or float(value[0]) < 0:
            raise ValueError(f"config '{key}' harus [minimum, maksimum] dalam detik.")


async def main() -> int:
    root = Path(__file__).resolve().parent
    config_path = root / "config.json"
    if not config_path.exists():
        print("config.json tidak ditemukan.", file=sys.stderr)
        return 2
    try:
        config = read_json(config_path, {})
        validate_config(config)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Konfigurasi tidak valid: {exc}", file=sys.stderr)
        return 2

    csv_path = root / config["output_csv"]
    progress_path = root / config["progress_file"]
    logger = configure_logging(root / config["log_file"])
    invalid_kecamatan = migrate_csv_schema(csv_path, logger)
    ensure_csv_header(csv_path)
    known_urls, known_names_addresses = existing_deduplication(csv_path, logger)
    progress = read_json(progress_path, {"completed_queries": [], "incomplete_queries": [], "stop_reason": ""})
    completed = set(progress.get("completed_queries", []))
    if invalid_kecamatan:
        retried_queries = {
            query for query in completed
            if query.rsplit(" | ", 1)[-1] in invalid_kecamatan
        }
        completed.difference_update(retried_queries)
        if retried_queries:
            logger.warning("%d query dikembalikan ke antrean karena memiliki baris nama tidak valid.", len(retried_queries))
    incomplete: set[str] = set()
    progress["stop_reason"] = ""
    progress["incomplete_queries"] = []
    write_json_atomic(progress_path, progress)

    async with async_playwright() as playwright:
        browser: Browser = await playwright.chromium.launch(headless=False, slow_mo=150)
        page = await browser.new_page(locale="id-ID", viewport={"width": 1440, "height": 1000})
        try:
            if "--lengkapi-csv" in sys.argv:
                return await enrich_existing_csv(page, csv_path, config, logger)
            for category in config["categories"]:
                for kecamatan in config["kecamatan"]:
                    query_id = f"{category.strip()} | {kecamatan.strip()}"
                    if query_id in completed:
                        logger.info("Resume: query sudah selesai, dilewati: %s", query_id)
                        continue
                    search_url = "https://www.google.com/maps/search/" + quote_plus(f"{category} {kecamatan} Jakarta") + "?hl=id"
                    logger.info("Memulai query: %s", query_id)
                    await page.goto(search_url, wait_until="domcontentloaded", timeout=30_000)
                    await pause(config)
                    await assert_not_blocked(page)
                    urls, query_exhausted = await collect_result_urls(page, int(config["max_results_per_query"]), config, logger)
                    unopened_results = 0
                    unavailable_details = 0
                    for result_index, source_url in enumerate(urls):
                        if not await click_result(page, source_url, config, logger, reset_to_top=(result_index == 0)):
                            unopened_results += 1
                            continue
                        await pause(config)
                        try:
                            row = await extract_place(page, category, kecamatan, source_url, logger)
                        except PlaceDetailsUnavailable:
                            unavailable_details += 1
                            logger.warning("Tempat akan dicoba lagi saat resume: %s", source_url)
                            await return_to_results(page, search_url, config, logger)
                            continue
                        if row is not None:
                            url_key = normalized_url(row["URL Google Maps"])
                            place_key = listing_key(row)
                            save_status = upsert_row(csv_path, row)
                            if save_status != "sudah ada":
                                known_urls.add(url_key)
                                if all(place_key):
                                    known_names_addresses.add(place_key)
                                logger.info("%s: %s", save_status.capitalize(), row["Nama"] or row["URL Google Maps"])
                            else:
                                logger.info("Data sama, tidak berubah: %s", row["Nama"] or row["URL Google Maps"])
                        await return_to_results(page, search_url, config, logger)
                    if query_exhausted and unopened_results == 0 and unavailable_details == 0:
                        completed.add(query_id)
                        incomplete.discard(query_id)
                        progress["completed_queries"] = sorted(completed)
                        progress["incomplete_queries"] = sorted(incomplete)
                        write_json_atomic(progress_path, progress)
                        logger.info("Query selesai: %s", query_id)
                    else:
                        incomplete.add(query_id)
                        progress["incomplete_queries"] = sorted(incomplete)
                        write_json_atomic(progress_path, progress)
                        logger.warning(
                            "Query belum ditandai selesai (%d hasil tidak dapat dibuka, %d panel detail belum siap, atau daftar belum habis): %s",
                            unopened_results, unavailable_details, query_id,
                        )
                    await pause(config, "query")
        except AccessBlocked as exc:
            progress["completed_queries"] = sorted(completed)
            progress["incomplete_queries"] = sorted(incomplete)
            progress["stop_reason"] = str(exc)
            write_json_atomic(progress_path, progress)
            logger.error("BERHENTI AMAN: %s. Progres telah disimpan di %s", exc, progress_path.name)
            return 3
        except KeyboardInterrupt:
            progress["completed_queries"] = sorted(completed)
            progress["incomplete_queries"] = sorted(incomplete)
            progress["stop_reason"] = "Dihentikan pengguna (Ctrl+C)"
            write_json_atomic(progress_path, progress)
            logger.warning("Dihentikan pengguna. Progres telah disimpan.")
            return 130
        finally:
            await browser.close()
    if incomplete:
        logger.warning("Selesai dengan %d query belum tuntas. Jalankan kembali untuk resume. CSV: %s", len(incomplete), csv_path)
        return 1
    logger.info("Semua query selesai. CSV: %s", csv_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
