"""
Monthly review of the data sources: the catalog entries, the regions and the terms of the providers.

The review
1. fetches every active catalog entry from its provider for the last few
   periods and reports entries without data, failing keys, regions or levels
   without data and series whose newest period is older than expected for
   their frequency; for an entry without data or with a failing key it
   probes the dataset (dimensions and available codes for Germany), so that
   the key can be corrected;
2. reads the table of contents of Eurostat: datasets of the catalog that are
   no longer listed (discontinued or renamed, with possible successors) and
   new or restructured datasets on the topics of the catalog (candidates);
3. compares the German NUTS codes that Eurostat publishes with the region
   registry and lists codes that are not registered (a new version of the
   NUTS classification);
4. reads the state and the run log: catalog entries without stored series,
   stale stored series and entries that failed in recent runs;
5. fetches every active snapshot source of ``config/snapshots.toml`` (GENESIS
   tables and files): unavailable items, refused credentials, file addresses
   and content that changed since the last observation, items without rows,
   items whose content did not change for longer than ``update_days`` and items
   that were never stored; lists the other tables of the observed GENESIS
   statistics as candidates (if a token is set) and the excluded sources that
   are due for a new check;
6. fetches the terms of use of every provider and compares the hash of their
   text with ``terms_hash`` in ``config/providers.toml``;
7. reviews the news outlets and press sources of ``config/sources.toml``
   (``press_review.py``): feeds, health and yield of every source, gaps, a
   recheck of the excluded candidates and, with a key of the Claude API, a search for
   new sources.

The review writes a Markdown report, the new hash of a changed terms page
into ``config/providers.toml`` and the proposed changes of the news and press
sources into ``config/sources.toml``. The workflow ``source_review.yml``
stores the report as ``reviews/YYYY-MM.md`` and opens a pull request with
it. Changes of the catalog and the region registry are proposed in the report
only, because they need a verified key and a measurement log entry (CLAUDE.md,
section 9). Every request goes through ``WebClient`` and its fetch rules; the
terms pages, feeds and homepages are website requests that respect robots.txt.

Usage:
    uv run python src/source_review.py --report PATH [--concepts NAME,...] [--snapshots ID,...]
                                       [--press-sources ID,...] [--no-press] [--no-press-search] [--no-terms]
                                       [--providers PATH] [--sources-config PATH] [--output-dir PATH]
    uv run python src/source_review.py --report PATH --probe "URL URL ..." [--link-filter REGEX] [--text-filter REGEX]
"""
import argparse
import hashlib
import json
import logging
import re
import sys
import zipfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

from catalog import CatalogEntry, CatalogError, active_entries
from collectors.sdmx import (
    PROVIDERS,
    REQUEST_TIMEOUT_S,
    SdmxProvider,
    TocEntry,
    csv_dimensions,
    fetch_entry,
    fetch_eurostat_toc,
)
from collectors.series import DATASET as SERIES_DATASET
from collectors.series import SeriesKey
from collectors.snapshots import DATASET as SNAPSHOT_DATASET
from collectors.snapshots import (
    GENESIS_DATABASES,
    GenesisError,
    PublishedContent,
    fetch_file,
    fetch_genesis,
    genesis_tables,
    snapshot_hash,
)
from press_review import SearchModel, build_press_section, press_summary, run_press_review
from probe import probe_url
from providers import CONFIG_PATH as PROVIDERS_PATH
from providers import Provider, ProvidersError, load_providers, set_terms_hash
from regions import Region, RegistryError, active_regions, load_regions
from settings import Settings
from snapshots import CONFIG_PATH as SNAPSHOTS_PATH
from snapshots import ExcludedSource, SnapshotConfigError, SnapshotSource, load_snapshot_config
from sources import CONFIG_PATH as SOURCES_PATH
from sources import load_config as load_sources
from state import RUN_LOG_FILE, SeenEntry, SeenStore
from web import FetchError, NotFoundError, Response, WebClient

logger = logging.getLogger(__name__)

REVIEW_WINDOW_DAYS = 35
# Years before the current one that the live check fetches
CHECK_YEARS = 3
# A series whose newest period ended longer ago than this many days is stale
STALE_DAYS: dict[str, int] = {"W": 180, "M": 120, "Q": 270, "A": 1100}
# Prefixes of Eurostat dataset codes on the topics of the catalog; new datasets with them are candidates
WATCHED_PREFIXES = ("demo_", "migr_", "edat_", "educ_", "trng_", "ilc_", "lfst_r_", "lfst_hh", "hlth_", "yth_",
                    "nama_10r_", "cens_", "proj_", "hbs_", "icw_", "tus_", "urt_", "met_", "crim_")
MAX_CANDIDATES = 30
MAX_SUCCESSORS = 3
MAX_CODES_SHOWN = 30
MAX_REPORT_NOTES = 40
# An excluded source is checked again after this many days
EXCLUDED_RECHECK_DAYS = 365
# A snapshot entry added longer ago than this many days and never stored needs attention
UNSTORED_GRACE_DAYS = 7
MAX_GENESIS_CANDIDATES = 400
MAX_CELLS_SHOWN = 8
EUROSTAT_DSD_URL = "https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/datastructure/ESTAT/{flow}"
_DIMENSION_TAG = re.compile(r"<(?:[\w-]+:)?Dimension\b([^>]*)>")
_ATTRIBUTE = re.compile(r'\b(id|position)="([^"]*)"')
_WORD = re.compile(r"[a-z0-9]+")


@dataclass
class EntryCheck:
    """Result of the live check of one catalog entry.

    Attributes:
        concept (str): The catalog entry.
        provider (str): Its provider.
        flow (str): Its dataset or dataflow.
        status (str): ok, attention (data with gaps or stale), no_data or failed.
        series (int): Series with values in the checked periods.
        expected (int): Series the entry can have.
        coverage (dict[str, tuple[int, int]]): Areas with data and requested areas per level.
        newest (Optional[str]): Newest period of all series.
        example (Optional[str]): Newest value of the first series with values, as a check of the magnitude.
        problems (list[str]): Descriptions of the problems.
        probe (list[str]): Dimensions and codes of the dataset for an entry without data or with a failing key.
    """
    concept: str
    provider: str
    flow: str
    status: str = "ok"
    series: int = 0
    expected: int = 0
    coverage: dict[str, tuple[int, int]] = field(default_factory=dict)
    newest: Optional[str] = None
    example: Optional[str] = None
    problems: list[str] = field(default_factory=list)
    probe: list[str] = field(default_factory=list)


@dataclass
class TermsCheck:
    """Result of the check of the terms page of a provider.

    Attributes:
        provider (str): Provider id.
        url (str): The terms page.
        status (str): unchanged, changed, recorded (first hash) or unavailable.
        new_hash (Optional[str]): Hash of the current text.
        detail (str): Error or remark.
    """
    provider: str
    url: str
    status: str
    new_hash: Optional[str] = None
    detail: str = ""


@dataclass
class SnapshotCheck:
    """Result of the live check of one snapshot entry.

    Attributes:
        snapshot_id (str): The snapshot entry.
        format (str): Its format.
        status (str): ok, attention (changed address, no rows, old or never stored content), no_access or failed.
        rows (int): Rows of the published content.
        title (Optional[str]): Title of the item at the source (table title, file name and sheet).
        url (Optional[str]): Address that was fetched.
        changed (Optional[str]): Day of the last stored change of the content.
        columns (list[str]): Column names of the content.
        first_row (list[Optional[str]]): First row of the content, as a check of the parsing.
        problems (list[str]): Descriptions of the problems.
        notes (list[str]): Remarks that need no action, e.g. content that the next run stores.
    """
    snapshot_id: str
    format: str
    status: str = "ok"
    rows: int = 0
    title: Optional[str] = None
    url: Optional[str] = None
    changed: Optional[str] = None
    columns: list[str] = field(default_factory=list)
    first_row: list[Optional[str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class ReviewResult:
    """Everything the review found.

    Attributes:
        checks (list[EntryCheck]): Live checks of the catalog entries.
        toc_available (bool): Whether the Eurostat table of contents could be read.
        not_listed (list[tuple[str, str, list[str]]]): Concept, dataset and possible successors of catalog
            datasets missing from the table of contents.
        candidates (list[TocEntry]): New or restructured datasets on the topics of the catalog.
        unregistered_regions (list[str]): German NUTS codes at Eurostat that are not in the registry.
        regions_checked_with (Optional[str]): Dataset used for the region check.
        unstored_entries (list[str]): Catalog entries without stored series.
        stale_series (list[str]): Entries with stored series whose newest period is old.
        run_failures (Counter): Failures per concept in the runs of the review window.
        terms (list[TermsCheck]): Checks of the terms pages.
        snapshots (list[SnapshotCheck]): Live checks of the snapshot entries.
        genesis_candidates (list[tuple[str, str, str]]): Provider, code and title of tables of the observed
            GENESIS statistics that are not configured.
        excluded (list[ExcludedSource]): Sources that were checked and not admitted.
        notes (list[str]): Further remarks.
    """
    checks: list[EntryCheck] = field(default_factory=list)
    toc_available: bool = False
    not_listed: list[tuple[str, str, list[str]]] = field(default_factory=list)
    candidates: list[TocEntry] = field(default_factory=list)
    unregistered_regions: list[str] = field(default_factory=list)
    regions_checked_with: Optional[str] = None
    unstored_entries: list[str] = field(default_factory=list)
    stale_series: list[str] = field(default_factory=list)
    run_failures: Counter[str] = field(default_factory=Counter)
    terms: list[TermsCheck] = field(default_factory=list)
    snapshots: list[SnapshotCheck] = field(default_factory=list)
    genesis_candidates: list[tuple[str, str, str]] = field(default_factory=list)
    excluded: list[ExcludedSource] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------

def period_end(period: str, frequency: str) -> Optional[date]:
    """Returns the last day of a stored period.

    Args:
        period: The period, e.g. 2026-09, 2026-Q3, 2026-W38 or 2026.
        frequency: Its frequency (W, M, Q, A).

    Returns:
        Optional[date]: The last day; None if the period cannot be read.
    """
    try:
        year = int(period[:4])
        if frequency == "W":
            return date.fromisocalendar(year, int(period[6:]), 7)
        if frequency == "M":
            month = int(period[5:7])
            return date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        if frequency == "Q":
            quarter = int(period[6])
            return date(year + quarter // 4, (quarter * 3) % 12 + 1, 1) - timedelta(days=1)
        return date(year, 12, 31)
    except (ValueError, IndexError):
        return None


def is_stale(period: Optional[str], frequency: str, today: date) -> bool:
    """Tells whether the newest period of a series is older than expected for its frequency.

    Args:
        period: The newest period; None counts as stale.
        frequency: Frequency of the series.
        today: Day of the review.

    Returns:
        bool: True if the period ended more than STALE_DAYS ago.
    """
    end = period_end(period, frequency) if period else None
    return end is None or (today - end).days > STALE_DAYS[frequency]


# ---------------------------------------------------------------------------
# Live checks of the catalog entries
# ---------------------------------------------------------------------------

def csv_codes(text: str) -> tuple[list[str], dict[str, set[str]]]:
    """Reads the dimension columns of an SDMX-CSV response and the codes that occur in them.

    Args:
        text: The CSV text.

    Returns:
        tuple: The dimension columns in order, and the codes per column.

    Raises:
        ValueError: If the response is not an SDMX-CSV.
    """
    dimensions, rows = csv_dimensions(text)
    codes: dict[str, set[str]] = {name: set() for name in dimensions}
    for row in rows:
        for name in dimensions:
            codes[name].add(row.get(name) or "")
    return dimensions, codes


def eurostat_dimensions(web: WebClient, flow: str) -> list[str]:
    """Reads the dimensions of a Eurostat dataset from its data structure definition.

    Args:
        web: The HTTP client.
        flow: The dataset code.

    Returns:
        list[str]: Dimension ids in key order, without the time dimension.

    Raises:
        FetchError: If the request fails.
        ValueError: If the response has no dimensions.
    """
    response = web.get(EUROSTAT_DSD_URL.format(flow=flow.upper()), respect_robots=False, timeout_s=REQUEST_TIMEOUT_S)
    found: list[tuple[int, str]] = []
    for number, match in enumerate(_DIMENSION_TAG.finditer(response.text)):
        attributes = dict(_ATTRIBUTE.findall(match.group(1)))
        if "id" in attributes:
            position = attributes.get("position", "")
            found.append((int(position) if position.isdigit() else number, attributes["id"]))
    if not found:
        raise ValueError(f"no dimensions in the structure of {flow}")
    return [dimension for _position, dimension in sorted(found)]


def _code_list(values: Sequence[str]) -> str:
    """Formats codes for the report, at most MAX_CODES_SHOWN of them."""
    shown = ", ".join(values[:MAX_CODES_SHOWN])
    return shown + (f" and {len(values) - MAX_CODES_SHOWN} more" if len(values) > MAX_CODES_SHOWN else "")


def _probe_get(web: WebClient, provider: SdmxProvider, flow: str, key: str, today: date) -> tuple[list[str], dict[str, set[str]]]:
    """Requests the recent periods of a key of a dataset and returns its dimension columns and codes."""
    params = {**dict(provider.params), "startPeriod": str(today.year - CHECK_YEARS)}
    response = web.get(provider.url(flow, key), params=params, headers=dict(provider.headers) or None,
                       respect_robots=False, timeout_s=REQUEST_TIMEOUT_S)
    return csv_codes(response.text)


def probe_entry(web: WebClient, provider: SdmxProvider, entry: CatalogEntry, geo: str, today: date) -> list[str]:
    """Describes the dataset of an entry so that a failing key can be corrected.

    If the number of dimensions of the dataset equals the number of parts of the key template,
    one request per dimension leaves that dimension open and keeps the requested codes of the
    others; the report lists the codes of the dimension and the requested codes the dataset
    lacks. Otherwise one request with every dimension open except the area lists the codes of
    all dimensions.

    Args:
        web: The HTTP client.
        provider: The SDMX interface.
        entry: The catalog entry.
        geo: Area of the probe requests, e.g. DE.
        today: Day of the review.

    Returns:
        list[str]: Lines for the report.
    """
    lines: list[str] = []
    dimensions: Optional[list[str]] = None
    if provider.name == "eurostat":
        try:
            dimensions = eurostat_dimensions(web, entry.flow)
            lines.append(f"structure: {len(dimensions)} dimensions ({', '.join(dimensions)}); "
                         f"the key template {entry.key} has {len(entry.key_parts)} parts")
        except (FetchError, ValueError) as e:
            lines.append(f"structure not available: {e}")
    positions = entry.placeholder_positions()
    breakdown = dict(entry.breakdown)
    if dimensions is not None and len(dimensions) != len(entry.key_parts):
        geo_position = dimensions.index("geo") if "geo" in dimensions else len(dimensions) - 1
        key = ".".join(geo if position == geo_position else "" for position in range(len(dimensions)))
        try:
            columns, codes = _probe_get(web, provider, entry.flow, key, today)
        except (FetchError, ValueError) as e:
            lines.append(f"no data for {geo} with the key {key}: {e}")
            return lines
        lines.extend(f"{column}: {_code_list(sorted(codes[column]))}" for column in columns)
        return lines
    placeholders = {position: name for name, position in positions.items()}
    requested: list[list[str]] = []
    for position, part in enumerate(entry.key_parts):
        name = placeholders.get(position)
        requested.append([geo] if name == "geo" else list(breakdown[name]) if name else [part])
    for position, wanted in enumerate(requested):
        if position == positions["geo"]:
            continue
        label = dimensions[position] if dimensions else f"part {position + 1}"
        key = ".".join("" if index == position else "+".join(codes) for index, codes in enumerate(requested))
        try:
            columns, codes = _probe_get(web, provider, entry.flow, key, today)
        except (FetchError, ValueError) as e:
            lines.append(f"{label}: no data with the other parts as requested ({str(e)[:120]})")
            continue
        found = sorted(codes[columns[position]]) if position < len(columns) else []
        missing = [code for code in wanted if code not in found]
        lines.append(f"{label}: requested {_code_list(wanted)}; missing {_code_list(missing) or 'none'}; "
                     f"available {_code_list(found)}")
    return lines


def check_entry(web: WebClient, entry: CatalogEntry, regions: Sequence[Region], today: date) -> EntryCheck:
    """Fetches the recent periods of a catalog entry and describes its coverage.

    Args:
        web: The HTTP client.
        entry: The catalog entry.
        regions: The active regions.
        today: Day of the review.

    Returns:
        EntryCheck: The result.
    """
    provider = PROVIDERS[entry.provider]
    geos = entry.geos(regions)
    probe_geo = "DE" if "DE" in geos else geos[0]
    result = EntryCheck(concept=entry.concept, provider=entry.provider, flow=entry.flow,
                        expected=entry.expected_series(regions))
    try:
        data = fetch_entry(web, provider, entry, geos, start_period=str(today.year - CHECK_YEARS))
    except NotFoundError as e:
        result.status = "no_data"
        result.problems.append(f"no data for the key: {e.reason}")
        result.probe = probe_entry(web, provider, entry, probe_geo, today)
        return result
    except (FetchError, ValueError) as e:
        result.status = "failed"
        result.problems.append(str(e)[:300])
        result.probe = probe_entry(web, provider, entry, probe_geo, today)
        return result
    result.series = len(data.series)
    levels = {region.geo: region.level for region in regions}
    found_geos = {key.geo for key in data.series}
    for geo in geos:
        level = levels.get(geo, "eu")
        found, requested = result.coverage.get(level, (0, 0))
        result.coverage[level] = (found + (geo in found_geos), requested + 1)
    empty_levels = [level for level, (found, _requested) in result.coverage.items() if not found]
    if empty_levels:
        result.problems.append(f"no data for the levels {', '.join(empty_levels)}")
    periods = [period for series in data.series.values() for period in series.values]
    result.newest = max(periods) if periods else None
    for key in sorted(data.series, key=lambda item: item.series_id):
        values = data.series[key].values
        if values:
            period = max(values)
            result.example = f"{key.series_id} {period}: {values[period]:,}"
            break
    if is_stale(result.newest, entry.frequency, today):
        result.problems.append(f"newest period {result.newest or 'none'} is older than expected")
    if result.series < result.expected:
        missing = result.expected - result.series
        result.problems.append(f"{missing} of {result.expected} series without values since {today.year - CHECK_YEARS}")
    if data.unknown_geos:
        result.problems.append(f"the dataset does not know {len(data.unknown_geos)} areas: "
                               + ", ".join(data.unknown_geos[:MAX_CODES_SHOWN]))
    if result.problems:
        result.status = "attention"
    return result


def unregistered_regions(web: WebClient, catalog: Sequence[CatalogEntry], registered: set[str],
                         today: date) -> tuple[Optional[str], list[str]]:
    """Lists the German NUTS codes that Eurostat publishes in a district dataset and the registry lacks.

    Args:
        web: The HTTP client.
        catalog: The active catalog entries.
        registered: All codes of the registry, including removed ones.
        today: Day of the review.

    Returns:
        tuple: The concept used for the check (None if no entry has districts), and the unregistered codes.

    Raises:
        FetchError: If the request fails.
        ValueError: If the response is not an SDMX-CSV.
    """
    entry = next((item for item in catalog if item.provider == "eurostat" and "nuts3" in item.geo_levels), None)
    if entry is None:
        return None, []
    key = entry.fill_key("", {name: codes[0] for name, codes in entry.breakdown})
    params = {**dict(PROVIDERS["eurostat"].params), "startPeriod": str(today.year - CHECK_YEARS)}
    response = web.get(PROVIDERS["eurostat"].url(entry.flow, key), params=params, respect_robots=False,
                       timeout_s=REQUEST_TIMEOUT_S)
    columns, codes = csv_codes(response.text)
    geo_column = columns[entry.placeholder_positions()["geo"]] if len(columns) == len(entry.key_parts) else "geo"
    german = {code for code in codes.get(geo_column, set()) if code.startswith("DE") and not code.endswith("Z")}
    return entry.concept, sorted(german - registered)


# ---------------------------------------------------------------------------
# Table of contents
# ---------------------------------------------------------------------------

def _words(text: str) -> set[str]:
    """Returns the lower-case words of a text."""
    return set(_WORD.findall(text.lower()))


def possible_successors(entry: CatalogEntry, toc: dict[str, TocEntry]) -> list[str]:
    """Finds datasets of the table of contents that may have replaced a dataset of the catalog.

    Candidates share the first part of the code (e.g. ``demo``) and are ranked by the overlap of
    their title with the name of the catalog entry.

    Args:
        entry: The catalog entry whose dataset is not listed.
        toc: The table of contents.

    Returns:
        list[str]: Up to MAX_SUCCESSORS descriptions ``code (title)``.
    """
    stem = entry.flow.split("_", 1)[0] + "_"
    name_words = _words(entry.name)
    scored = []
    for item in toc.values():
        if not item.code.startswith(stem):
            continue
        title_words = _words(item.title)
        overlap = len(name_words & title_words) / max(1, len(name_words | title_words))
        if overlap > 0:
            scored.append((overlap, item.code, item.title))
    scored.sort(key=lambda value: (-value[0], value[1]))
    return [f"{code} ({title})" for _overlap, code, title in scored[:MAX_SUCCESSORS]]


def candidate_datasets(toc: dict[str, TocEntry], catalog_flows: set[str], today: date) -> list[TocEntry]:
    """Lists datasets on the topics of the catalog that are new or were restructured recently.

    Args:
        toc: The table of contents.
        catalog_flows: Datasets of the catalog.
        today: Day of the review.

    Returns:
        list[TocEntry]: Up to MAX_CANDIDATES datasets, regional datasets first, newest change first.
    """
    cutoff = today - timedelta(days=REVIEW_WINDOW_DAYS)
    found = [item for item in toc.values()
             if item.code.startswith(WATCHED_PREFIXES) and item.code not in catalog_flows
             and item.structure_change is not None and item.structure_change >= cutoff]
    found.sort(key=lambda item: ("nuts" not in item.title.lower() and "region" not in item.title.lower(),
                                 -item.structure_change.toordinal() if item.structure_change else 0, item.code))
    return found[:MAX_CANDIDATES]


# ---------------------------------------------------------------------------
# State and run log
# ---------------------------------------------------------------------------

def stored_coverage(state_dir: Path, catalog: Sequence[CatalogEntry], regions: Sequence[Region],
                    today: date) -> tuple[list[str], list[str]]:
    """Finds catalog entries without stored series and entries whose stored series are stale.

    Args:
        state_dir: Folder of the state files.
        catalog: The active entries.
        regions: The active regions.
        today: Day of the review.

    Returns:
        tuple: Entries without stored series, and descriptions of entries with stale series.
    """
    unstored: list[str] = []
    stale: list[str] = []
    for entry in catalog:
        shards = {SeriesKey(entry, geo).shard for geo in entry.geos(regions)}
        newest: dict[str, str] = {}
        for shard in shards:
            store = SeenStore.load(state_dir, SERIES_DATASET, shard)
            for series_id in store.keys():
                stored = store.get(series_id)
                periods = sorted((stored.data.get("values") or {}) if stored else {})
                if periods:
                    newest[series_id] = periods[-1]
        if not newest:
            unstored.append(entry.concept)
            continue
        old = sorted(series_id for series_id, period in newest.items() if is_stale(period, entry.frequency, today))
        if old:
            stale.append(f"`{entry.concept}`: {len(old)} of {len(newest)} series end before the expected period, "
                         f"e.g. `{old[0]}` ({newest[old[0]]})")
    return unstored, stale


def recent_run_failures(state_dir: Path, since: datetime) -> Counter[str]:
    """Counts the runs in which a catalog entry had no data or failed.

    Args:
        state_dir: Folder of the state files.
        since: Runs that started earlier are ignored.

    Returns:
        Counter: Number of runs per concept.
    """
    path = state_dir / RUN_LOG_FILE
    failures: Counter[str] = Counter()
    if not path.exists():
        return failures
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            started = datetime.fromisoformat(entry["started"])
        except (ValueError, KeyError):
            continue
        if started < since:
            continue
        for outcome in entry.get("collectors", {}).values():
            counters = outcome.get("counters", {})
            failures.update(counters.get("not_found_entries", []))
            failures.update(text.split(":", 1)[0] for text in counters.get("failed_entries", []))
    return failures


# ---------------------------------------------------------------------------
# Snapshot sources
# ---------------------------------------------------------------------------

def check_snapshot(web: WebClient, source: SnapshotSource, stored: Optional[SeenEntry], today: date,
                   cache: Optional[dict[str, Response]] = None) -> SnapshotCheck:
    """Fetches a snapshot entry live and compares it with the last stored observation.

    Args:
        web: The HTTP client.
        source: The snapshot entry.
        stored: The state of its last observation; None if it was never stored.
        today: Day of the review.
        cache: Responses fetched in this review, so that a file that several entries read is downloaded once.

    Returns:
        SnapshotCheck: The result.
    """
    check = SnapshotCheck(source.id, source.format, changed=stored.data.get("changed") if stored else None)
    content: Optional[PublishedContent]
    try:
        content = fetch_genesis(web, source) if source.format == "genesis" else fetch_file(web, source, {}, cache)
    except GenesisError as e:
        database = GENESIS_DATABASES[source.provider]
        if e.access_denied:
            check.status = "no_access"
            check.problems.append(f"the database refused the credentials of {database.token_env}: {e.content}"
                                  if database.credentials() else
                                  f"no access without an account; set the secret {database.token_env}")
        else:
            check.status = "failed"
            check.problems.append(str(e)[:300])
        return check
    except (FetchError, ValueError, zipfile.BadZipFile) as e:
        check.status = "failed"
        check.problems.append(str(e)[:300])
        return check
    if content is None:
        check.status = "failed"
        check.problems.append("the server answered an unconditional request with 304")
        return check
    check.rows, check.title, check.url = len(content.rows), content.title, content.url
    check.columns, check.first_row = content.columns, content.rows[0] if content.rows else []
    first_labels = first_row_labels(content.columns, check.first_row, content.labels)
    if first_labels:
        check.notes.append("labels of the first row: " + "; ".join(first_labels))
    if source.format != "pdf" and not content.rows:
        check.problems.append("the published content has no rows")
    if stored is None:
        if (today - source.added).days > UNSTORED_GRACE_DAYS:
            check.problems.append(f"never stored since {source.added}; see the run log")
        else:
            check.notes.append("not stored yet")
    else:
        if stored.data.get("url") and stored.data["url"] != content.url:
            check.problems.append(f"the file address changed (was {stored.data['url']}); the next run stores the "
                                  "new file")
        if stored.hash != snapshot_hash(source, content):
            check.notes.append("the content changed since the last observation; the next run stores it")
        changed = stored.data.get("changed")
        if source.update_days and changed and (today - date.fromisoformat(changed)).days > source.update_days:
            check.problems.append(f"the content did not change since {changed}, longer than the expected "
                                  f"{source.update_days} days; the source may have moved or stopped")
    if check.problems:
        check.status = "attention"
    return check


def first_row_labels(columns: Sequence[str], row: Sequence[Optional[str]], labels: dict[str, str]) -> list[str]:
    """Returns the labels of the variables and attributes in the first row of a GENESIS table.

    Args:
        columns: Column names of the flat table.
        row: The first row.
        labels: The labels of the codes (see ``parse_genesis_flat``).

    Returns:
        list[str]: ``<variable label>: <attribute label>`` per classifying variable; empty for other tables.
    """
    values = dict(zip(columns, row))
    result: list[str] = []
    for column in columns:
        if not column.endswith("_variable_code"):
            continue
        variable = values.get(column) or ""
        attribute = values.get(column.replace("_variable_code", "_variable_attribute_code")) or ""
        if variable:
            result.append(f"{labels.get(variable, variable)}: {labels.get(f'{variable}:{attribute}', attribute or 'total')}")
    return result


def genesis_candidates(web: WebClient, sources: Sequence[SnapshotSource]) -> tuple[list[tuple[str, str, str]],
                                                                                  list[str]]:
    """Lists the tables of the observed GENESIS statistics that are not configured.

    The statistic of a table is the part of its code before the hyphen (e.g. ``12612`` of ``12612-0104``).

    Args:
        web: The HTTP client.
        sources: All snapshot entries, including removed ones.

    Returns:
        tuple: Provider, code and title of the tables, and notes on databases that could not be listed.
    """
    configured = {(source.provider, source.table) for source in sources if source.format == "genesis"}
    candidates: list[tuple[str, str, str]] = []
    notes: list[str] = []
    for provider in sorted({provider for provider, _table in configured}):
        database = GENESIS_DATABASES[provider]
        if not database.credentials():
            notes.append(f"{provider}: no candidate tables listed; the secret {database.token_env} is not set")
            continue
        statistics = sorted({(table or "").split("-", 1)[0] for source_provider, table in configured
                             if source_provider == provider})
        for statistic in statistics:
            try:
                tables = genesis_tables(web, database, f"{statistic}*")
            except (GenesisError, FetchError, ValueError) as e:
                notes.append(f"{provider}: tables of statistic {statistic} not listed: {e}")
                continue
            candidates.extend((provider, code, title) for code, title in tables if (provider, code) not in configured)
    return candidates, notes


# ---------------------------------------------------------------------------
# Terms of use
# ---------------------------------------------------------------------------

class _TextExtractor(HTMLParser):
    """Collects the visible text of an HTML page, without scripts and styles."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag in ("script", "style", "noscript", "template"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript", "template") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def page_text(html: str) -> str:
    """Returns the visible text of an HTML page with normalized whitespace.

    Args:
        html: The page.

    Returns:
        str: The text.
    """
    extractor = _TextExtractor()
    extractor.feed(html)
    return " ".join(" ".join(extractor.parts).split())


def check_terms(web: WebClient, provider: Provider) -> TermsCheck:
    """Fetches the terms page of a provider and compares the hash of its text with the configuration.

    Args:
        web: The HTTP client.
        provider: The provider.

    Returns:
        TermsCheck: The result.
    """
    try:
        response = web.get(provider.terms_url)
    except FetchError as e:
        return TermsCheck(provider.id, provider.terms_url, "unavailable", detail=str(e)[:200])
    text = page_text(response.text)
    if not text:
        return TermsCheck(provider.id, provider.terms_url, "unavailable", detail="the page has no text")
    new_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    if provider.terms_hash is None:
        return TermsCheck(provider.id, provider.terms_url, "recorded", new_hash, f"{len(text):,} characters")
    if new_hash == provider.terms_hash:
        return TermsCheck(provider.id, provider.terms_url, "unchanged", new_hash)
    return TermsCheck(provider.id, provider.terms_url, "changed", new_hash,
                      f"the text differs from the version of {provider.terms_hash_since or 'the last review'}")


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def run_review(settings: Settings, web: WebClient, now: datetime, concepts: Optional[set[str]] = None,
               providers: Optional[list[Provider]] = None, snapshot_ids: Optional[set[str]] = None,
               snapshots_path: Path = SNAPSHOTS_PATH, provider_ids: Optional[set[str]] = None) -> ReviewResult:
    """Runs all checks of the review.

    Args:
        settings: The settings (output folder with the state).
        web: The HTTP client.
        now: Time of the review (UTC).
        concepts: Catalog entries to check; None checks all active entries, an empty set none (and skips the
            table of contents and the region check).
        providers: Providers whose terms are checked; None skips the terms.
        snapshot_ids: Snapshot entries to check; None checks all active entries, an empty set none.
        snapshots_path: The snapshot configuration.
        provider_ids: Provider ids of the snapshot entries; None reads them from ``config/providers.toml``.

    Returns:
        ReviewResult: The findings.
    """
    today = now.date()
    result = ReviewResult()
    catalog = active_entries()
    regions = active_regions()
    selected = [entry for entry in catalog if concepts is None or entry.concept in concepts]
    unknown = sorted((concepts or set()) - {entry.concept for entry in catalog})
    if unknown:
        result.notes.append(f"unknown concepts: {', '.join(unknown)}")
    check_snapshots(settings, web, today, result, snapshot_ids, snapshots_path, provider_ids)
    if concepts is not None and not concepts:
        result.run_failures = recent_run_failures(settings.state_dir, now - timedelta(days=REVIEW_WINDOW_DAYS))
        for provider in providers or []:
            result.terms.append(check_terms(web, provider))
        return result
    toc: dict[str, TocEntry] = {}
    try:
        toc = fetch_eurostat_toc(web)
        result.toc_available = True
    except (FetchError, ValueError) as e:
        result.notes.append(f"Eurostat table of contents not available: {e}")
    for entry in selected:
        logger.info("Checking %s (%s %s).", entry.concept, entry.provider, entry.flow)
        check = check_entry(web, entry, regions, today)
        result.checks.append(check)
        if toc and entry.provider == "eurostat" and entry.flow not in toc:
            result.not_listed.append((entry.concept, entry.flow, possible_successors(entry, toc)))
    if toc:
        result.candidates = candidate_datasets(toc, {entry.flow for entry in catalog}, today)
    try:
        registered = {region.geo for region in load_regions()}
        result.regions_checked_with, result.unregistered_regions = unregistered_regions(web, catalog, registered,
                                                                                       today)
    except (FetchError, ValueError) as e:
        result.notes.append(f"region check failed: {e}")
    result.unstored_entries, result.stale_series = stored_coverage(settings.state_dir, selected, regions, today)
    result.run_failures = recent_run_failures(settings.state_dir, now - timedelta(days=REVIEW_WINDOW_DAYS))
    for provider in providers or []:
        result.terms.append(check_terms(web, provider))
    return result


def check_snapshots(settings: Settings, web: WebClient, today: date, result: ReviewResult,
                    snapshot_ids: Optional[set[str]], path: Path, providers: Optional[set[str]]) -> None:
    """Checks the snapshot entries, lists GENESIS candidates and the excluded sources.

    Args:
        settings: The settings (output folder with the state).
        web: The HTTP client.
        today: Day of the review.
        result: The review result to extend.
        snapshot_ids: Entries to check; None checks all active entries, an empty set none.
        path: The snapshot configuration.
        providers: Provider ids; None reads them from ``config/providers.toml``.
    """
    if snapshot_ids is not None and not snapshot_ids:
        return
    try:
        sources, result.excluded = load_snapshot_config(path, providers)
    except (SnapshotConfigError, ProvidersError) as e:
        result.notes.append(f"snapshot configuration invalid: {e}")
        return
    unknown = sorted((snapshot_ids or set()) - {source.id for source in sources})
    if unknown:
        result.notes.append(f"unknown snapshot entries: {', '.join(unknown)}")
    stored = SeenStore.load(settings.state_dir, SNAPSHOT_DATASET)
    cache: dict[str, Response] = {}
    for source in sources:
        if not source.active or (snapshot_ids is not None and source.id not in snapshot_ids):
            continue
        logger.info("Checking snapshot %s.", source.id)
        result.snapshots.append(check_snapshot(web, source, stored.get(source.id), today, cache))
    result.genesis_candidates, notes = genesis_candidates(
        web, [source for source in sources if snapshot_ids is None or source.id in snapshot_ids])
    result.notes.extend(notes)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _cell(text: Any) -> str:
    """Escapes a value for a Markdown table cell."""
    return " ".join(str(text).split()).replace("|", "\\|")


def _shorten(cells: Sequence[Optional[str]]) -> str:
    """Joins the first cells of a header or row for the report."""
    text = " ; ".join("" if cell is None else cell for cell in cells[:MAX_CELLS_SHOWN])
    return text + (f" ; ... ({len(cells)} cells)" if len(cells) > MAX_CELLS_SHOWN else "")


def snapshot_section(result: ReviewResult, today: date) -> list[str]:
    """Builds the report section on the snapshot sources.

    Args:
        result: The review result.
        today: Day of the review.

    Returns:
        list[str]: The Markdown lines.
    """
    lines = ["", "## Snapshot sources", ""]
    attention = [check for check in result.snapshots if check.status != "ok"]
    if attention:
        lines.extend(["| Entry | Format | Status | Problems |", "|---|---|---|---|"])
        lines.extend(f"| `{check.snapshot_id}` | {check.format} | {check.status} | {_cell('; '.join(check.problems))} |"
                     for check in attention)
    elif result.snapshots:
        lines.append("All checked entries are available.")
    else:
        lines.append("No snapshot entries checked.")
    if result.snapshots:
        lines.extend(["", "<details><summary>Published content of the snapshot entries</summary>", "",
                      "| Entry | Status | Rows | Title at the source | Columns | First row | Last change stored | Notes |",
                      "|---|---|---|---|---|---|---|---|"])
        lines.extend(f"| `{check.snapshot_id}` | {check.status} | {check.rows:,} | {_cell(check.title or 'none')} | "
                     f"{_cell(_shorten(check.columns))} | {_cell(_shorten(check.first_row))} | "
                     f"{check.changed or 'none'} | {_cell('; '.join(check.notes))} |" for check in result.snapshots)
        lines.extend(["", "</details>"])
    if result.genesis_candidates:
        lines.extend(["", f"<details><summary>Other tables of the observed GENESIS statistics "
                          f"({len(result.genesis_candidates)}; candidates for new entries)</summary>", "",
                      "| Database | Table | Title |", "|---|---|---|"])
        lines.extend(f"| {provider} | `{code}` | {_cell(title)} |"
                     for provider, code, title in result.genesis_candidates[:MAX_GENESIS_CANDIDATES])
        lines.extend(["", "</details>"])
    if result.excluded:
        lines.extend(["", "**Excluded sources** (checked and not collected; a source checked more than "
                          f"{EXCLUDED_RECHECK_DAYS} days ago is due for a new check):", "",
                      "| Source | Checked | Reason |", "|---|---|---|"])
        lines.extend(f"| {_cell(item.name)} (`{item.id}`) | {item.checked}"
                     f"{' (due)' if (today - item.checked).days > EXCLUDED_RECHECK_DAYS else ''} | "
                     f"{_cell(item.reason)} |" for item in result.excluded)
    return lines


def build_report(result: ReviewResult, now: datetime, catalog_size: int, press_lines: Sequence[str] = (),
                 press_line: Optional[str] = None) -> str:
    """Builds the Markdown report of a review, used as review file and pull request description.

    Args:
        result: The review result.
        now: Time of the review (UTC).
        catalog_size: Number of active catalog entries.
        press_lines: The section of the press review (``press_review.build_press_section``); empty if the
            news and press sources were not reviewed.
        press_line: The summary line of the press review.

    Returns:
        str: The Markdown text.
    """
    statuses = Counter(check.status for check in result.checks)
    attention = [check for check in result.checks if check.status != "ok"]
    changed_terms = [check for check in result.terms if check.status in ("changed", "recorded")]
    snapshot_statuses = Counter(check.status for check in result.snapshots)
    due = [item for item in result.excluded if (now.date() - item.checked).days > EXCLUDED_RECHECK_DAYS]
    lines = [
        f"# Source review {now:%Y-%m}",
        "",
        f"Review of {now:%Y-%m-%d %H:%M} UTC. Checked {len(result.checks)} of {catalog_size} catalog entries live "
        f"(periods since {now.year - CHECK_YEARS}), the Eurostat table of contents "
        f"({'read' if result.toc_available else 'not available'}), the German NUTS codes, "
        f"{len(result.snapshots)} snapshot entries"
        + (", the news and press sources" if press_lines else "")
        + f" and the terms of {len(result.terms)} providers.",
        "",
        "## Table of Contents",
        "- [Summary](#summary)",
        "- [Entries that need attention](#entries-that-need-attention)",
        "- [Coverage of the catalog entries](#coverage-of-the-catalog-entries)",
        "- [Datasets and regions](#datasets-and-regions)",
        "- [Stored series and recent runs](#stored-series-and-recent-runs)",
        "- [Snapshot sources](#snapshot-sources)",
        *(["- [News and press sources](#news-and-press-sources)"] if press_lines else []),
        "- [Terms of use](#terms-of-use)",
        "- [Next steps](#next-steps)",
        "",
        "## Summary",
        "",
        f"- **Catalog entries:** {statuses.get('ok', 0)} ok, {statuses.get('attention', 0)} with gaps or old "
        f"periods, {statuses.get('no_data', 0)} without data, {statuses.get('failed', 0)} failed",
        f"- **Datasets no longer listed by Eurostat:** {len(result.not_listed)}",
        f"- **Candidate datasets:** {len(result.candidates)}",
        f"- **Unregistered German NUTS codes:** {len(result.unregistered_regions)}",
        f"- **Snapshot entries:** {snapshot_statuses.get('ok', 0)} ok, {snapshot_statuses.get('attention', 0)} need "
        f"attention, {snapshot_statuses.get('no_access', 0)} without access, {snapshot_statuses.get('failed', 0)} "
        f"failed",
        f"- **Excluded sources due for a new check:** {len(due)}",
        *([press_line] if press_line else []),
        f"- **Terms pages changed or recorded:** {len(changed_terms)}",
        "",
        "## Entries that need attention",
        "",
    ]
    if attention:
        lines.extend(["| Concept | Dataset | Status | Problems |", "|---|---|---|---|"])
        lines.extend(f"| `{check.concept}` | {check.provider} `{check.flow}` | {check.status} | "
                     f"{_cell('; '.join(check.problems))} |" for check in attention)
        probes = [check for check in attention if check.probe]
        if probes:
            lines.extend(["", "Structure and codes of the datasets of entries without data or with a failing key "
                              "(codes for DE in the checked periods):", ""])
            for check in probes:
                lines.extend([f"<details><summary><code>{check.concept}</code> ({check.flow})</summary>", "", "```text",
                              *check.probe, "```", "", "</details>", ""])
    else:
        lines.append("None.")
    lines.extend(["", "## Coverage of the catalog entries", "",
                  "<details><summary>Series with values and areas with data per level</summary>", "",
                  "| Concept | Status | Series | Newest period | Areas with data | Example value |",
                  "|---|---|---|---|---|---|"])
    for check in result.checks:
        coverage = ", ".join(f"{level} {found}/{requested}" for level, (found, requested) in check.coverage.items())
        lines.append(f"| `{check.concept}` | {check.status} | {check.series:,} of {check.expected:,} | "
                     f"{check.newest or 'none'} | {coverage or 'none'} | {_cell(check.example or 'none')} |")
    lines.extend(["", "</details>", "", "## Datasets and regions", ""])
    if result.not_listed:
        lines.extend(["**Catalog datasets that the table of contents of Eurostat no longer lists** (discontinued or "
                      "renamed):", "", "| Concept | Dataset | Possible successors |", "|---|---|---|"])
        lines.extend(f"| `{concept}` | `{flow}` | {_cell('; '.join(successors) or 'none found')} |"
                     for concept, flow, successors in result.not_listed)
        lines.append("")
    if result.candidates:
        lines.extend([f"**Candidate datasets:** datasets on the topics of the catalog that are new or whose structure "
                      f"changed in the last {REVIEW_WINDOW_DAYS} days.", "",
                      "| Dataset | Title | Structure changed | Data |", "|---|---|---|---|"])
        lines.extend(f"| `{item.code}` | {_cell(item.title)} | {item.structure_change} | "
                     f"{_cell(item.data_start)} to {_cell(item.data_end)} |" for item in result.candidates)
        lines.append("")
    if result.regions_checked_with:
        if result.unregistered_regions:
            lines.append(f"**German NUTS codes not in `config/regions.toml`** (dataset of `{result.regions_checked_with}`): "
                         + ", ".join(f"`{code}`" for code in result.unregistered_regions)
                         + ". A new version of the NUTS classification may be in use; add the codes with their "
                           "names and versions.")
        else:
            lines.append(f"All German NUTS codes of the dataset of `{result.regions_checked_with}` are registered.")
    if not (result.not_listed or result.candidates or result.regions_checked_with):
        lines.append("Nothing to report.")
    lines.extend(["", "## Stored series and recent runs", ""])
    if result.unstored_entries:
        lines.append("- **Entries without stored series:** " + ", ".join(f"`{name}`" for name in result.unstored_entries))
    lines.extend(f"- {note}" for note in result.stale_series[:MAX_REPORT_NOTES])
    if result.run_failures:
        lines.append(f"- **Entries without data or failed in runs of the last {REVIEW_WINDOW_DAYS} days:** "
                     + ", ".join(f"`{name}` ({count})" for name, count in result.run_failures.most_common()))
    if not (result.unstored_entries or result.stale_series or result.run_failures):
        lines.append("Nothing to report.")
    lines.extend(snapshot_section(result, now.date()))
    lines.extend(press_lines)
    lines.extend(["", "## Terms of use", "", "| Provider | Page | Status | Detail |", "|---|---|---|---|"])
    lines.extend(f"| {check.provider} | {check.url} | {check.status} | {_cell(check.detail)} |" for check in result.terms)
    if not result.terms:
        lines.append("| none checked | | | |")
    if result.notes:
        lines.extend(["", "**Notes**", ""])
        lines.extend(f"- {_cell(note)}" for note in result.notes[:MAX_REPORT_NOTES])
    lines.extend([
        "", "## Next steps", "",
        "- Correct or remove catalog entries without data in `config/series.toml`; verify a new key against the live "
        "provider, keep removed entries with `removed` and `removed_reason`, and record every change in the "
        "measurement log of `project_architecture.md`.",
        "- Add candidate datasets that extend the catalog, with verified keys.",
        "- Add unregistered NUTS codes to `config/regions.toml`.",
        "- Correct the address, link pattern or table of failing snapshot entries in `config/snapshots.toml`, or "
        "remove them with `removed` and `removed_reason`; set the secrets of databases without access; check the "
        "excluded sources that are due again with the probe of this workflow.",
        "- Read the terms pages marked as changed; the pull request records their new hash in "
        "`config/providers.toml`.",
        "- Check the proposed changes of the news and press sources in `config/sources.toml`; to keep a source "
        "that is proposed for removal because of low yield, set `keep = true` in its entry.",
        "- Merge this pull request to keep the report in `reviews/`. The next review replaces the branch, so merge "
        "or close the pull request before then.",
    ])
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run_probes(urls: Sequence[str], link_filter: Optional[str], report: Path, web: Optional[WebClient] = None,
               text_filter: Optional[str] = None) -> int:
    """Checks URLs with the fetch rules and writes their description as a Markdown report.

    Args:
        urls: The URLs.
        link_filter: Regular expression for the links of HTML pages to list.
        report: Path of the report.
        web: HTTP client; created if omitted.
        text_filter: Regular expression for the passages of the text of HTML pages to list.

    Returns:
        int: 0.
    """
    now = datetime.now(timezone.utc).replace(microsecond=0)
    lines = [f"# Source probe {now:%Y-%m-%d %H:%M} UTC", "",
             f"Checked {len(urls)} URLs with the fetch rules of the pipeline"
             + (f"; links filtered with `{link_filter}`" if link_filter else "")
             + (f"; passages of the text matching `{text_filter}`" if text_filter else "") + ".", ""]
    client = web or WebClient()
    try:
        for url in urls:
            logger.info("Probing %s.", url)
            lines.extend([f"## {url}", "", "```text", *probe_url(client, url, link_filter, text_filter), "```", ""])
    finally:
        if web is None:
            client.close()
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return 0


def _selection(value: Optional[str]) -> Optional[set[str]]:
    """Parses a comma-separated selection of ids; None if nothing is selected."""
    return {name.strip() for name in value.split(",") if name.strip()} if value else None


def parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    """Parses the command-line arguments.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        argparse.Namespace: The parsed arguments.
    """
    parser = argparse.ArgumentParser(description="Reviews the data sources and writes a report.")
    parser.add_argument("--report", type=Path, required=True, help="path of the Markdown report to write")
    parser.add_argument("--concepts", help="comma-separated catalog entries to check (default: all active entries; "
                                           "with --snapshots only, none)")
    parser.add_argument("--snapshots", help="comma-separated snapshot entries to check (default: all active entries; "
                                            "with --concepts only, none)")
    parser.add_argument("--press-sources", help="comma-separated news and press sources of config/sources.toml to "
                                                "check, without gaps, rechecks and search (default: all active "
                                                "sources; with --concepts or --snapshots only, none)")
    parser.add_argument("--press", action=argparse.BooleanOptionalAction, default=True,
                        help="review the news and press sources (default: on)")
    parser.add_argument("--press-search", action=argparse.BooleanOptionalAction, default=True,
                        help="search for new news and press sources with Claude and web search, if ANTHROPIC_API_KEY "
                             "is set (default: on)")
    parser.add_argument("--terms", action=argparse.BooleanOptionalAction, default=True,
                        help="check the terms pages of the providers (default: on)")
    parser.add_argument("--providers", type=Path, default=PROVIDERS_PATH, help="the provider configuration")
    parser.add_argument("--snapshot-config", type=Path, default=SNAPSHOTS_PATH, help="the snapshot configuration")
    parser.add_argument("--sources-config", type=Path, default=SOURCES_PATH,
                        help="the configuration of the news and press sources")
    parser.add_argument("--probe", help="URLs separated by spaces: check them with the fetch rules and describe "
                                         "their content instead of running the review")
    parser.add_argument("--link-filter", help="regular expression for the links of probed HTML pages to list")
    parser.add_argument("--text-filter", help="regular expression for the passages of the text of probed HTML pages "
                                              "to list, e.g. the terms of reuse")
    parser.add_argument("--output-dir", type=Path,
                        help="folder with the datasets and state (default: data/ in GitHub Actions, "
                             "~/Downloads/german_sociodemographics_dataset locally)")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    """Runs the review and writes the report and changed terms hashes.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        int: 0 on success, 1 if the settings or the configuration are invalid.
    """
    args = parse_args(argv)
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.probe:
        return run_probes(args.probe.split(), args.link_filter, args.report, text_filter=args.text_filter)
    try:
        settings = Settings.from_env()
        if args.output_dir is not None:
            settings = replace(settings, output_dir=args.output_dir)
        providers = load_providers(args.providers)
        catalog_size = len(active_entries())
    except (ValueError, CatalogError, RegistryError, ProvidersError) as e:
        logger.error("The review cannot start: %s", e)
        return 1
    concepts = _selection(args.concepts)
    snapshot_ids = _selection(args.snapshots)
    press_ids = _selection(args.press_sources)
    review_press = args.press and (press_ids is not None or (concepts is None and snapshot_ids is None))
    if press_ids is not None or concepts is not None or snapshot_ids is not None:
        concepts = set() if concepts is None else concepts
        snapshot_ids = set() if snapshot_ids is None else snapshot_ids
    try:
        sources_config = load_sources(args.sources_config) if review_press else None
    except (ValueError, FileNotFoundError) as e:
        logger.error("The review cannot start: %s", e)
        return 1
    model: Optional[SearchModel] = None
    if review_press and args.press_search and press_ids is None:
        if settings.anthropic_api_key:
            model = SearchModel(settings)
        else:
            logger.warning("ANTHROPIC_API_KEY is not set; the review runs without the search for new press sources.")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    press_lines: list[str] = []
    press_line: Optional[str] = None
    with WebClient() as web:
        result = run_review(settings, web, now, concepts, providers if args.terms else None, snapshot_ids,
                            args.snapshot_config, {provider.id for provider in providers})
        if sources_config is not None:
            try:
                sources_text, press_result = run_press_review(settings, args.sources_config, web, model, now,
                                                              source_ids=press_ids)
            except ValueError as e:
                logger.error("The review of the news and press sources failed: %s", e)
                return 1
            if press_result.changes:
                args.sources_config.write_text(sources_text, encoding="utf-8", newline="\n")
            press_lines = build_press_section(press_result, sources_config, now, model is not None)
            press_line = press_summary(press_result, sources_config)
            for note in press_result.notes:
                logger.info("Note on the press sources: %s", note)
    text = args.providers.read_text(encoding="utf-8")
    for check in result.terms:
        if check.status in ("changed", "recorded") and check.new_hash:
            text = set_terms_hash(text, check.provider, check.new_hash, now.date())
    if text != args.providers.read_text(encoding="utf-8"):
        args.providers.write_text(text, encoding="utf-8", newline="\n")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(build_report(result, now, catalog_size, press_lines, press_line), encoding="utf-8",
                           newline="\n")
    statuses = Counter(check.status for check in result.checks)
    snapshot_statuses = Counter(check.status for check in result.snapshots)
    logger.info("Source review: %s; snapshots: %s; %d candidates, %d unregistered regions; report written to %s.",
                ", ".join(f"{count} {status}" for status, count in sorted(statuses.items())) or "no entries",
                ", ".join(f"{count} {status}" for status, count in sorted(snapshot_statuses.items())) or "none",
                len(result.candidates), len(result.unregistered_regions), args.report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
