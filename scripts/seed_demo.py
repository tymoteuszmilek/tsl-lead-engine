import argparse
from urllib.parse import urlparse
from psycopg.types.json import Jsonb

from ai.scoring import get_active_script_config
from config import CALLER_NAME, COMPANY_NAME, get_env
from db.connection import get_conn, init_db


def _assert_safe_database(allow_remote: bool) -> None:
    db_url = get_env("DATABASE_URL") or ""
    host = (urlparse(db_url).hostname or "").lower()
    local_hosts = {"", "localhost", "127.0.0.1", "::1", "postgres", "db"}
    if host not in local_hosts and not allow_remote:
        raise SystemExit(
            f"[OCHRONA BAZY] Wykryto zdalny host '{host}'. "
            "Aby nie nadpisać bazy produkcyjnej, uruchom seed na lokalnym PostgreSQL "
            "lub jawnie dodaj flagę --allow-remote."
        )


def seed_demo(allow_remote: bool = False) -> None:
    _assert_safe_database(allow_remote)
    init_db()
    get_active_script_config()

    demo_companies = [
        {
            "place_id": "demo-baltic-cargo",
            "title": "Baltic Cargo Demo Sp. z o.o.",
            "website": "https://balticcargo-demo.example",
            "domain": "balticcargo-demo.example",
            "address": "ul. Portowa 14, 81-350 Gdynia",
            "country_code": "PL",
            "category_id": "freight_forwarding_service",
            "categories": ["freight_forwarding_service", "trucking_company"],
            "phone_maps": "+48600000100",
            "phones_website": ["+48600000101", "+48600000102"],
            "contacts_json": [
                {
                    "phone": "+48600000101",
                    "contact_name": "Jan Kowalski",
                    "role": "Kierownik Spedycji Międzynarodowej",
                    "call_priority": 1,
                    "source_url": "https://balticcargo-demo.example/zespol",
                    "call_hook": (
                        f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy dodzwoniłem się do Pana Jana Kowalskiego?\n"
                        "(po „Tak”:) Widziałem u Państwa **2 aktywne ogłoszenia na spedytora** w Gdyni — czy zlecenia z maili i różnych plików dalej trafiają do TMS ręcznie?"
                    ),
                    "hook_resistance": "Rozumiem — dzwonię krótko, bo przy **2 nowych wakatach** ręczne przepisywanie PDF-ów mocno blokuje zespół. Mogę zadać jedno pytanie o format zleceń?",
                    "after_transfer": "",
                    "value_prop": "Mniej błędów przy ręcznym klepaniu i **szybsze wdrożenie nowych spedytorów** bez dokładania etatów back-office.",
                },
                {
                    "phone": "+48600000102",
                    "contact_name": "Anna Nowak",
                    "role": "Dyspozytor FTL/Chłodnie",
                    "call_priority": 2,
                    "source_url": "https://balticcargo-demo.example/kontakt",
                    "call_hook": (
                        f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy dodzwoniłem się do działu chłodniczego?\n"
                        "(po „Tak”:) Prowadzą Państwo głównie transport **FTL na Skandynawię** — czy zlecenia z maili i PDF-ów przepisujecie ręcznie do systemu?"
                    ),
                    "hook_resistance": "Jasne, nie zajmuję czasu w biegu — chodzi tylko o **automatyczny odczyt zleceń** przed wejściem do TMS.",
                    "after_transfer": "",
                    "value_prop": "**Oszczędność czasu na szukanie aut** zamiast przepisywania kodów pocztowych i okien czasowych.",
                },
            ],
            "pipeline_status": "ENRICHED_2",
            "is_road_tsl": True,
            "estimated_employees": 64,
            "estimated_dispatchers": 11,
            "transport_type": "FTL/chłodnie międzynarodowe (DE, SE, NO)",
            "hiring_signal": "HIRING_DISPATCHER",
            "dispatcher_openings_count": 2,
            "intent_score": 86.0,
            "total_score": 85.42,
            "call_hook": f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy dodzwoniłem się do centrali Baltic Cargo Demo?",
            "ai_notes": (
                "Skala: 11 spedytorów na podstronie /zespol oraz flota ok. 45 zestawów.\n"
                "Rekrutacja (HIRING_DISPATCHER, oferty_sped=2): 2 aktywne ogłoszenia w Gdyni.\n"
                "Notatki: Wysoki wolumen PDF i Excel od stałych klientów z branży spożywczej."
            ),
            "intent_sources": [
                "https://balticcargo-demo.example/zespol",
                "https://balticcargo-demo.example/kariera",
            ],
            "crm_status": "NEW",
        },
        {
            "place_id": "demo-nordic-trans",
            "title": "Nordic Trans Logistics Sp. z o.o.",
            "website": "https://nordictrans-demo.example",
            "domain": "nordictrans-demo.example",
            "address": "ul. Magazynowa 8, 61-001 Poznań",
            "country_code": "PL",
            "category_id": "trucking_company",
            "categories": ["trucking_company"],
            "phone_maps": "+48600000200",
            "phones_website": ["+48600000201"],
            "contacts_json": [
                {
                    "phone": "+48600000201",
                    "contact_name": "",
                    "role": "Sekretariat / Centrala",
                    "call_priority": 3,
                    "source_url": "https://nordictrans-demo.example/kontakt",
                    "call_hook": (
                        f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy dodzwoniłem się do biura Nordic Trans?\n"
                        "(po „Tak”:) Poproszę o przełączenie do osoby zarządzającej **działem spedycji drogowej**."
                    ),
                    "hook_resistance": "Dzwonię w sprawie **automatyzacji wprowadzania zleceń transportowych** z maili do TMS.",
                    "after_transfer": "Dzień dobry, dzwonię krótko — widziałem Państwa **flotę plandekową na trasach PL-DE**; czy zlecenia od klientów wpisujecie jeszcze ręcznie?",
                    "value_prop": "**Większa przepustowość działu** bez dokładania pracy administracyjnej.",
                }
            ],
            "pipeline_status": "ENRICHED_2",
            "is_road_tsl": True,
            "estimated_employees": 42,
            "estimated_dispatchers": 7,
            "transport_type": "Plandeki FTL/LTL Polska–Niemcy",
            "hiring_signal": "HIRING_OTHER",
            "dispatcher_openings_count": 0,
            "intent_score": 74.0,
            "total_score": 69.85,
            "call_hook": f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy dodzwoniłem się do biura Nordic Trans?",
            "ai_notes": (
                "Skala: Oszacowano na podstawie 7 dyspozytorów i 30 ciągników siodłowych.\n"
                "Rekrutacja (HIRING_OTHER, oferty_sped=0): Aktywna rekrutacja do obsługi klienta.\n"
                "Notatki: Oddział w Poznaniu, częsta obsługa zleceń wielopunktowych."
            ),
            "intent_sources": ["https://nordictrans-demo.example/o-nas"],
            "crm_status": "IN_PROGRESS",
        },
        {
            "place_id": "demo-vistula-freight",
            "title": "Vistula Freight Solutions Sp. z o.o.",
            "website": "https://vistulafreight-demo.example",
            "domain": "vistulafreight-demo.example",
            "address": "ul. Logistyczna 22, 90-100 Łódź",
            "country_code": "PL",
            "category_id": "logistics_service",
            "categories": ["logistics_service"],
            "phone_maps": "+48600000300",
            "phones_website": ["+48600000301"],
            "contacts_json": [
                {
                    "phone": "+48600000301",
                    "contact_name": "Marek Wiśniewski",
                    "role": "Dyrektor Operacyjny",
                    "call_priority": 1,
                    "source_url": "https://vistulafreight-demo.example/kontakt",
                    "call_hook": (
                        f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}. Czy rozmawiam z Panem Markiem Wiśniewskim?\n"
                        "(po „Tak”:) Prowadzą Państwo spedycję krajową i **ADR** z Łodzi — czy zlecenia z maili i PDF-ów przepisujecie jeszcze ręcznie?"
                    ),
                    "hook_resistance": "Konkretnie: pokazujemy jak **automatycznie wyłapać braki UN/ADR** przed wrzuceniem zlecenia do TMS.",
                    "after_transfer": "",
                    "value_prop": "**Zero przeoczonych kodów UN** i szybsza obsługa zleceń w godzinach szczytu.",
                }
            ],
            "pipeline_status": "ENRICHED_2",
            "is_road_tsl": True,
            "estimated_employees": 35,
            "estimated_dispatchers": 6,
            "transport_type": "Spedycja krajowa, ładunki paletowe i ADR",
            "hiring_signal": "NO_SIGNAL",
            "dispatcher_openings_count": 0,
            "intent_score": 71.0,
            "total_score": 57.30,
            "call_hook": f"Dzień dobry, {CALLER_NAME} z {COMPANY_NAME}.",
            "ai_notes": (
                "Skala: 6 spedytorów w centrali w Łodzi.\n"
                "Rekrutacja (NO_SIGNAL, oferty_sped=0): Brak aktualnych ogłoszeń.\n"
                "Notatki: Rozmowa w toku — klient prosił o podesłanie krótkiego wideo z walidacji ADR."
            ),
            "intent_sources": ["https://vistulafreight-demo.example/kontakt"],
            "crm_status": "OPEN_DEAL",
        },
        {
            "place_id": "demo-amber-raw",
            "title": "Amber Line Transport Sp. z o.o.",
            "website": "https://amberline-demo.example",
            "domain": "amberline-demo.example",
            "address": "ul. Towarowa 5, 87-100 Toruń",
            "country_code": "PL",
            "category_id": "trucking_company",
            "categories": ["trucking_company"],
            "phone_maps": "+48600000400",
            "phones_website": [],
            "contacts_json": [],
            "pipeline_status": "PASSED_1A",
            "is_road_tsl": None,
            "estimated_employees": None,
            "estimated_dispatchers": None,
            "transport_type": None,
            "hiring_signal": None,
            "dispatcher_openings_count": 0,
            "intent_score": None,
            "total_score": None,
            "call_hook": None,
            "ai_notes": None,
            "intent_sources": [],
            "crm_status": "NEW",
        },
    ]

    with get_conn() as conn:
        conn.execute("DELETE FROM companies WHERE place_id LIKE 'demo-%'")
        conn.execute("DELETE FROM usage_logs WHERE meta_json->>'demo' = 'true'")

        sv = conn.execute(
            "SELECT id FROM script_versions WHERE is_active = TRUE ORDER BY id DESC LIMIT 1"
        ).fetchone()
        sv_id = sv["id"] if sv else None

        inserted_ids: dict[str, int] = {}
        for item in demo_companies:
            row = conn.execute(
                """
                INSERT INTO companies (
                    place_id, title, website, domain, address, country_code,
                    category_id, categories, phone_maps, phones_website, contacts_json,
                    scraped_at, pipeline_status, is_road_tsl, estimated_employees,
                    estimated_dispatchers, transport_type, hiring_signal,
                    dispatcher_openings_count, intent_score, total_score,
                    call_hook, ai_notes, intent_sources, intent_checked_at,
                    intent_expires_at, crm_status
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    NOW(), %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, NOW(),
                    NOW() + INTERVAL '45 days', %s
                )
                RETURNING id
                """,
                (
                    item["place_id"], item["title"], item["website"], item["domain"],
                    item["address"], item["country_code"], item["category_id"],
                    item["categories"], item["phone_maps"], item["phones_website"],
                    Jsonb(item["contacts_json"]), item["pipeline_status"],
                    item["is_road_tsl"], item["estimated_employees"],
                    item["estimated_dispatchers"], item["transport_type"],
                    item["hiring_signal"], item["dispatcher_openings_count"],
                    item["intent_score"], item["total_score"], item["call_hook"],
                    item["ai_notes"], item["intent_sources"], item["crm_status"],
                ),
            ).fetchone()
            inserted_ids[item["place_id"]] = row["id"]

        conn.execute(
            """
            INSERT INTO call_logs (
                company_id, script_version_id, called_at, outcome, contact_persona,
                anonymized_transcript, voice_summary, ai_feedback
            ) VALUES
            (
                %s, %s, NOW() - INTERVAL '2 hours', 'OPEN_DEAL', 'OWNER_CLEVEL',
                %s, 'Konkretny dyrektor, problemem są błędy w zleceniach ADR z PDF.',
                'Dobra reakcja na przykład walidacji ADR przed importem do TMS.'
            ),
            (
                %s, %s, NOW() - INTERVAL '1 day', 'CALLBACK', 'MANAGER',
                %s, 'Kierownik prosił o kontakt jutro przed 11:00.',
                'Zbyt szybkie przejście do szczegółów technicznych przed potwierdzeniem wolumenu.'
            ),
            (
                %s, %s, NOW() - INTERVAL '3 days', 'NO_ANSWER', 'OTHER',
                '', '', 'Brak odpowiedzi — zaplanowano ponowną próbę.'
            )
            """,
            (
                inserted_ids["demo-vistula-freight"],
                sv_id,
                "[JA]: Dzień dobry, czy rozmawiam z Panem Markiem?\n[KLIENT]: Tak, słucham.\n[JA]: Widziałem, że obsługują Państwo ładunki ADR. Czy zlecenia z maili dalej przepisujecie ręcznie?\n[KLIENT]: Niestety tak, proszę podesłać krótkie wideo z działania.",
                inserted_ids["demo-nordic-trans"],
                sv_id,
                "[JA]: Dzień dobry, czy mogę z kierownikiem spedycji?\n[KLIENT]: Teraz mamy szczyt załadunków, proszę o telefon jutro rano.",
                inserted_ids["demo-nordic-trans"],
                sv_id,
            ),
        )

        conn.execute(
            """
            INSERT INTO tasks (company_id, title, due_at, status)
            VALUES
            (%s, 'Wysłać 2-min wideo z walidacją ADR i XML na mail z rozmowy', NOW() + INTERVAL '1 day', 'OPEN'),
            (%s, 'Oddzwonić do kierownika spedycji między 9:00 a 11:00', NOW() - INTERVAL '1 day', 'DONE')
            """,
            (inserted_ids["demo-vistula-freight"], inserted_ids["demo-nordic-trans"]),
        )

        conn.execute(
            """
            INSERT INTO usage_logs (
                source, model, company_id, input_tokens, cached_tokens,
                output_tokens, search_queries, audio_seconds, cost_usd, meta_json
            ) VALUES
            ('step_1a', 'gemini-3.5-flash-lite', %s, 1450, 0, 120, 0, 0, 0.000735, '{"demo": true}'::jsonb),
            ('step_2', 'gemini-4-hydrogen', %s, 8200, 1200, 1450, 4, 0, 0.023265, '{"demo": true}'::jsonb),
            ('transcribe_stt', 'gemini-3.5-transcribe', %s, 0, 0, 420, 0, 54.2, 0.004120, '{"demo": true}'::jsonb),
            ('apify_maps', 'vortex_data/google-maps', NULL, 0, 0, 0, 0, 0, 0.048000, '{"demo": true}'::jsonb)
            """,
            (
                inserted_ids["demo-baltic-cargo"],
                inserted_ids["demo-baltic-cargo"],
                inserted_ids["demo-vistula-freight"],
            ),
        )

    print("OK: Wgrano syntetyczne dane demo (4 firmy, 3 rozmowy, 2 taski, 4 wpisy kosztów).")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Zezwól na zapis na zdalnym hoście (ostrożnie na bazie produkcyjnej!).",
    )
    args = parser.parse_args()
    seed_demo(allow_remote=args.allow_remote)