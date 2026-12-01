import argparse
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlparse

from apify_client import ApifyClient
from psycopg.types.json import Jsonb

from ai.cost_tracker import cost_tracker
from config import get_env
from db.connection import get_conn

ACTOR_ID = "vortex_data/google-maps"

TSL_CATEGORIES = [
    "freight_forwarding_service",
    "trucking_company",
    "logistics_service",
    "transportation_service",
]

COURIER_GIANT_DOMAINS = {
    "fedex.com", "dhl.com", "dhl.com.pl", "dpd.com.pl", "dpd.com",
    "inpost.pl", "ups.com", "gls-poland.com", "gls-group.eu", "poczta-polska.pl",
}


def ensure_settings_table() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )


def get_apify_last_limit() -> int | None:
    ensure_settings_table()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT value_json FROM system_settings WHERE key = 'apify_last_limit'"
        ).fetchone()
    if row and isinstance(row["value_json"], dict):
        val = row["value_json"].get("limit_per_search")
        return int(val) if val else None
    return None


def set_apify_last_limit(limit_per_search: int) -> None:
    ensure_settings_table()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO system_settings (key, value_json, updated_at)
            VALUES ('apify_last_limit', %s, NOW())
            ON CONFLICT (key) DO UPDATE SET
                value_json = EXCLUDED.value_json,
                updated_at = NOW()
            """,
            (Jsonb({"limit_per_search": limit_per_search}),),
        )


def extract_domain(url: str | None) -> str | None:
    if not url:
        return None
    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    host = (urlparse(raw).netloc or "").lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host or None


def is_courier_giant(domain: str | None) -> bool:
    if not domain:
        return False
    return any(domain == g or domain.endswith("." + g) for g in COURIER_GIANT_DOMAINS)


def parse_scraped_at(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)


def run_apify_scrape(limit_per_search: int = 50, max_charge_usd: str = "1.50") -> int:
    if limit_per_search < 10:
        raise ValueError("Minimalny limit dla tego aktora to 10.")

    client = ApifyClient(get_env("APIFY_API_TOKEN"))
    run_input = {
        "categoryIds": TSL_CATEGORIES,
        "locationQueries": ["Poland"],
        "maxCrawledPlacesPerSearch": limit_per_search,
        "skipClosedPlaces": True,
        "skipPlacesNotMatchingSearch": True,
        "geoStrictMatch": False,
        "keepUnverifiedLocations": False,
        "extractContactsFromWebsite": False,
        "extractPlaceDetails": False,
        "maxReviewsPerPlace": 0,
        "maxPhotosPerPlace": 0,
        "languages": ["pl"],
    }

    print(f"Start Apify ({ACTOR_ID}): limit={limit_per_search}/kategoria (~{limit_per_search * len(TSL_CATEGORIES)} miejsc), max=${max_charge_usd}...")
    run = client.actor(ACTOR_ID).call(
        run_input=run_input,
        max_total_charge_usd=Decimal(max_charge_usd),
    )
    if run is None:
        raise RuntimeError("Aktor Apify nie zwrócił obiektu uruchomienia.")

    dataset_id = run["defaultDatasetId"] if isinstance(run, dict) else run.default_dataset_id
    items = client.dataset(dataset_id).list_items().items

    diagnostics = [i for i in items if i.get("recordType") == "run-diagnostic"]
    if diagnostics:
        print("Diagnostyka Apify:", diagnostics)

    places = [i for i in items if i.get("recordType") != "run-diagnostic" and i.get("placeId")]
    usage_usd = (
        float(run.get("usageTotalUsd") or 0.0)
        if isinstance(run, dict)
        else float(getattr(run, "usage_total_usd", 0.0) or 0.0)
    )
    cost_tracker.log_external_cost("apify_maps", ACTOR_ID, usage_usd, meta={"places": len(places), "limit": limit_per_search})
    set_apify_last_limit(limit_per_search)
    print(f"Pobrano {len(places)} rekordów z Apify (koszt=${usage_usd:.4f}). Sprawdzam duplikaty i zapisuję do Neon...")

    with get_conn() as conn:
        existing_rows = conn.execute(
            "SELECT place_id, LOWER(domain) AS domain FROM companies WHERE domain IS NOT NULL"
        ).fetchall()

    domain_to_place_ids: dict[str, set[str]] = {}
    for er in existing_rows:
        domain_to_place_ids.setdefault(er["domain"], set()).add(er["place_id"])

    upsert_sql = """
        INSERT INTO companies (
            place_id, title, website, domain, maps_url, address,
            country_code, category_id, categories, phone_maps,
            scraped_at, pipeline_status, reject_reason
        ) VALUES (
            %(place_id)s, %(title)s, %(website)s, %(domain)s, %(maps_url)s, %(address)s,
            %(country_code)s, %(category_id)s, %(categories)s, %(phone_maps)s,
            %(scraped_at)s, %(pipeline_status)s, %(reject_reason)s
        )
        ON CONFLICT (place_id) DO UPDATE SET
            title = EXCLUDED.title,
            website = COALESCE(EXCLUDED.website, companies.website),
            domain = COALESCE(EXCLUDED.domain, companies.domain),
            phone_maps = COALESCE(EXCLUDED.phone_maps, companies.phone_maps),
            scraped_at = EXCLUDED.scraped_at,
            updated_at = NOW();
    """

    rows = []
    skipped_dups = 0
    for p in places:
        website = (p.get("website") or "").strip() or None
        domain = extract_domain(website)

        if domain and domain in domain_to_place_ids and p["placeId"] not in domain_to_place_ids[domain]:
            skipped_dups += 1
            continue

        if not domain:
            status = "REJECTED_RULE"
            reason = "Brak własnej strony WWW"
        elif is_courier_giant(domain):
            status = "REJECTED_RULE"
            reason = "Sieć kurierska"
        else:
            status = "RAW"
            reason = None

        if domain:
            domain_to_place_ids.setdefault(domain, set()).add(p["placeId"])

        rows.append({
            "place_id": p["placeId"],
            "title": (p.get("title") or "Bez nazwy").strip(),
            "website": website,
            "domain": domain,
            "maps_url": p.get("url"),
            "address": p.get("address"),
            "country_code": p.get("countryCode"),
            "category_id": p.get("categoryId"),
            "categories": p.get("categories") or [],
            "phone_maps": p.get("phoneUnformatted") or p.get("phone"),
            "scraped_at": parse_scraped_at(p.get("scrapedAt")),
            "pipeline_status": status,
            "reject_reason": reason,
        })

    if rows:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(upsert_sql, rows)

    print(f"Zapisano/zaktualizowano {len(rows)} firm w Neon (pominięto duplikatów domeny: {skipped_dups}).")
    return len(rows)


def run_apify_scrape_doubled(default_start_limit: int = 50, max_limit: int = 1600) -> dict:
    last_limit = get_apify_last_limit()
    next_limit = min(max_limit, last_limit * 2) if last_limit else default_start_limit
    max_usd = f"{min(10.0, max(2.0, round(next_limit * len(TSL_CATEGORIES) * 0.0012, 2))):.2f}"
    total = run_apify_scrape(limit_per_search=next_limit, max_charge_usd=max_usd)
    return {"used_limit_per_category": next_limit, "approx_target_places": next_limit * len(TSL_CATEGORIES), "upserted": total}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=50, help="Limit wyników na kategorię (min 10)")
    parser.add_argument("--max-usd", type=str, default="2.00", help="Maksymalny koszt runu w USD")
    parser.add_argument("--doubled", action="store_true", help="Uruchom z 2x większym limitem niż poprzednio")
    args = parser.parse_args()
    if args.doubled:
        run_apify_scrape_doubled()
    else:
        run_apify_scrape(limit_per_search=args.limit, max_charge_usd=args.max_usd)