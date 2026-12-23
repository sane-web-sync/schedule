#!/usr/bin/env python3
"""
IEICE SANE Schedule Fetcher
Fetches the latest technical meeting schedule from ken.ieice.org,
resolves co-sponsoring committee homepage URLs, and writes data/schedule.json.
Uses Python standard library only and respects robots.txt Crawl-delay: 7.
"""

import html
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta

SOURCE_URL = "https://ken.ieice.org/ken/program/index.php?instsoc=IEICE-B&tgid=IEICE-SANE"
SOURCE_URL_EN = "https://ken.ieice.org/ken/program/index.php?instsoc=IEICE-B&tgid=IEICE-SANE&lang=eng"
JST = timezone(timedelta(hours=9))
CRAWL_DELAY_SEC = 7

_COMMITTEE_HP_CACHE = {}
_LAST_REQUEST_TIME = 0.0


def strip_tags(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def fetch_html(url: str) -> str:
    global _LAST_REQUEST_TIME
    elapsed = time.monotonic() - _LAST_REQUEST_TIME
    if _LAST_REQUEST_TIME > 0 and elapsed < CRAWL_DELAY_SEC:
        time.sleep(CRAWL_DELAY_SEC - elapsed)

    req = urllib.request.Request(
        url,
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
        },
    )
    _LAST_REQUEST_TIME = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        print(f"HTTPError {e.code} for {url}")
        raise


def preload_committee_cache(json_path: str) -> None:
    """Reuse already-resolved committee HP URLs to minimize requests to ken.ieice.org."""
    if not os.path.exists(json_path):
        return
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            prev = json.load(f)
        for ev in prev.get("events", []):
            for cs in ev.get("cosponsors", []):
                ken_url = cs.get("kenUrl", "")
                hp_url = cs.get("hpUrl", "")
                if ken_url and hp_url and hp_url != ken_url:
                    _COMMITTEE_HP_CACHE[ken_url] = hp_url
    except Exception:
        pass


def resolve_committee_hp(ken_url: str) -> str:
    if not ken_url:
        return ""
    if ken_url in _COMMITTEE_HP_CACHE:
        return _COMMITTEE_HP_CACHE[ken_url]

    hp_url = ken_url
    try:
        sub_html = fetch_html(ken_url)
        m = re.search(
            r'<a\s+href="([^"]+)"[^>]*>\s*<b>\[[^\]]*ホームページへ\]</b>\s*</a>',
            sub_html,
            flags=re.IGNORECASE,
        )
        if m:
            hp_url = html.unescape(m.group(1)).strip()
    except Exception:
        hp_url = ken_url

    _COMMITTEE_HP_CACHE[ken_url] = hp_url
    return hp_url


def parse_cosponsors(cell_html: str) -> tuple[str, str, list[dict]]:
    plain = strip_tags(cell_html)
    if not plain:
        return "", "", []

    rel_type = ""
    type_match = re.search(r"\((併催|共催|協賛|連催)\)", plain)
    if type_match:
        rel_type = type_match.group(1)

    items = []
    for tag_match in re.finditer(
        r"<a\b([^>]*)>(.*?)</a>", cell_html, flags=re.DOTALL | re.IGNORECASE
    ):
        attrs = tag_match.group(1)
        code = strip_tags(tag_match.group(2))
        href_m = re.search(r'href="([^"]+)"', attrs, flags=re.IGNORECASE)
        title_m = re.search(r'title="([^"]+)"', attrs, flags=re.IGNORECASE)
        ken_url = html.unescape(href_m.group(1)).strip() if href_m else ""
        if ken_url.startswith("/"):
            ken_url = "https://ken.ieice.org" + ken_url
        full_name = html.unescape(title_m.group(1)).strip() if title_m else code
        hp_url = resolve_committee_hp(ken_url)
        items.append(
            {
                "code": code,
                "fullName": full_name,
                "hpUrl": hp_url,
                "kenUrl": ken_url,
            }
        )

    return plain, rel_type, items


def parse_fiscal_year(raw_html: str) -> str:
    m = re.search(r"\((\d{4}年度)[^)]*\)", raw_html)
    return m.group(1) if m else ""


def parse_schedule(raw_html: str, lang: str = "jpn") -> dict:
    header_marker = "Date" if lang == "eng" else "開催日"
    table_match = re.search(
        rf'<table[^>]*border="1"[^>]*>.*?{header_marker}.*?</table>',
        raw_html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if not table_match:
        raise RuntimeError(f"Schedule table not found in source HTML ({lang}).")

    table_html = table_match.group(0)
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, flags=re.DOTALL | re.IGNORECASE)

    events = []
    for row in rows[1:]:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.DOTALL | re.IGNORECASE)
        if len(cells) < 6:
            continue

        date_text = strip_tags(cells[0])

        venue_link_match = re.search(
            r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', cells[1], flags=re.DOTALL | re.IGNORECASE
        )
        venue_url = html.unescape(venue_link_match.group(1)) if venue_link_match else ""
        venue_name = strip_tags(venue_link_match.group(2)) if venue_link_match else ""
        venue_full = strip_tags(cells[1])

        theme = strip_tags(cells[2])
        cosponsor_text, cosponsor_type, cosponsors = parse_cosponsors(cells[3])

        deadline_closed = bool(re.search(r"<strike>", cells[4], flags=re.IGNORECASE))
        deadline_text = strip_tags(cells[4]).strip("[] ")

        links = []
        status = "closed" if deadline_closed else "open"
        for href, label in re.findall(
            r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', cells[5], flags=re.DOTALL | re.IGNORECASE
        ):
            clean_label = strip_tags(label)
            clean_href = html.unescape(href)
            clean_href = re.sub(r"&now=\d+", "", clean_href)
            if "発表申込" in clean_label or "Regist." in clean_label or "Registration" in clean_label:
                if "Closed" not in clean_label and "Fee" not in clean_label:
                    status = "open"
            links.append({"label": clean_label, "url": clean_href})

        if lang == "eng":
            # 例: Wed, Jun 17, 2026 -> 2026-06-17
            month_map = {
                "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
                "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
            }
            em = re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2}),\s*(\d{4})", date_text)
            start_date_iso = (
                f"{int(em.group(3)):04d}-{month_map[em.group(1)]:02d}-{int(em.group(2)):02d}"
                if em
                else ""
            )
        else:
            ym_match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", date_text)
            start_date_iso = (
                f"{int(ym_match.group(1)):04d}-{int(ym_match.group(2)):02d}-{int(ym_match.group(3)):02d}"
                if ym_match
                else ""
            )

        events.append(
            {
                "date": date_text,
                "startDate": start_date_iso,
                "venueName": venue_name or venue_full,
                "venueFull": venue_full,
                "venueUrl": venue_url,
                "theme": theme,
                "cosponsor": cosponsor_text,
                "cosponsorType": cosponsor_type,
                "cosponsors": cosponsors,
                "deadline": deadline_text,
                "isDeadlineClosed": deadline_closed,
                "status": status,
                "links": links,
            }
        )

    now_jst = datetime.now(JST)
    if lang == "eng":
        fy_m = re.search(r"FY\s*(\d{4})", raw_html, flags=re.IGNORECASE)
        fiscal_year = f"FY{fy_m.group(1)}" if fy_m else f"FY{now_jst.year}"
        src_url = SOURCE_URL_EN
    else:
        fiscal_year = parse_fiscal_year(raw_html) or f"{now_jst.year}年度"
        src_url = SOURCE_URL

    return {
        "sourceUrl": src_url,
        "updatedAt": now_jst.strftime("%Y-%m-%d %H:%M JST"),
        "fiscalYear": fiscal_year,
        "events": events,
    }


def save_if_changed(json_path: str, payload: dict) -> bool:
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                prev = json.load(f)
            if (
                prev.get("events") == payload.get("events")
                and prev.get("fiscalYear") == payload.get("fiscalYear")
            ):
                return False
        except Exception:
            pass

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return True


def main():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data_dir = os.path.join(base_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    json_jp = os.path.join(data_dir, "schedule.json")
    json_en = os.path.join(data_dir, "schedule_en.json")

    preload_committee_cache(json_jp)
    preload_committee_cache(json_en)

    raw_jp = fetch_html(SOURCE_URL)
    payload_jp = parse_schedule(raw_jp, lang="jpn")
    changed_jp = save_if_changed(json_jp, payload_jp)
    print(f"JP: {'updated' if changed_jp else 'no change'} ({len(payload_jp['events'])} events)")

    raw_en = fetch_html(SOURCE_URL_EN)
    payload_en = parse_schedule(raw_en, lang="eng")
    changed_en = save_if_changed(json_en, payload_en)
    print(f"EN: {'updated' if changed_en else 'no change'} ({len(payload_en['events'])} events)")


if __name__ == "__main__":
    main()
