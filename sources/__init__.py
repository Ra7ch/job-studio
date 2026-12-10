"""Unified multi-source job discovery package."""

from __future__ import annotations

from sources.ats_boards import (
    COUNTRY_MAJOR_CITIES,
    DEFAULT_ATS_WATCHLIST,
    country_to_iso2,
    discover_ats_from_url,
    fetch_ats_watchlist_jobs,
    fetch_local_market_jobs,
    load_ats_watchlist,
    parse_ashby_payload,
    parse_greenhouse_payload,
    parse_lever_payload,
    save_ats_watchlist,
)
from sources.browser_boards import (
    decode_bing_url,
    fetch_bing_ats_dorks,
    scrape_indeed_safe,
    scrape_linkedin_safe,
    search_bing_jobs,
)
from sources.remote_apis import (
    fetch_arbeitnow,
    fetch_himalayas,
    fetch_jobicy,
    fetch_remoteok,
    fetch_remotive,
    fetch_weworkremotely,
    parse_wwr_rss,
    strip_html,
)
from sources.tech_communities import (
    extract_emails_deobfuscated,
    fetch_hn_who_is_hiring,
    fetch_lobsters_hiring,
)

ALL_FAST_SOURCES = [
    "local_country",
    "ats_boards",
    "himalayas",
    "jobicy",
    "weworkremotely",
    "remoteok",
    "hn_hiring",
    "lobsters",
    "remotive",
    "arbeitnow",
    "bing_ats",
]

__all__ = [
    "COUNTRY_MAJOR_CITIES",
    "ALL_FAST_SOURCES",
    "DEFAULT_ATS_WATCHLIST",
    "country_to_iso2",
    "decode_bing_url",
    "discover_ats_from_url",
    "extract_emails_deobfuscated",
    "fetch_arbeitnow",
    "fetch_ats_watchlist_jobs",
    "fetch_bing_ats_dorks",
    "fetch_himalayas",
    "fetch_hn_who_is_hiring",
    "fetch_jobicy",
    "fetch_lobsters_hiring",
    "fetch_local_market_jobs",
    "fetch_remoteok",
    "fetch_remotive",
    "fetch_weworkremotely",
    "load_ats_watchlist",
    "parse_ashby_payload",
    "parse_greenhouse_payload",
    "parse_lever_payload",
    "parse_wwr_rss",
    "save_ats_watchlist",
    "scrape_indeed_safe",
    "scrape_linkedin_safe",
    "search_bing_jobs",
    "strip_html",
]
