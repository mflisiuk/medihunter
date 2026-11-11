"""Medicover Online24 API client — pure requests-based."""

import random
import time
from datetime import datetime, timedelta

import requests

import auth
from auth import get_valid_token

API_BASE = "https://api-gateway-online24.medicover.pl"
PORTAL_URL = "https://online24.medicover.pl"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


MIN_INTERVAL = 3.0       # minimum sekund między zapytaniami do API (z lekkim jitterem)
MAX_REQUESTS = 40        # twardy limit zapytań na jedno uruchomienie procesu
MAX_RETRIES = 2          # ponowienia po 429/5xx, z rosnącą przerwą


class RequestBudgetExceeded(RuntimeError):
    pass


class MedicoverAPI:
    _last_request = 0.0
    _request_count = 0

    @classmethod
    def _throttle(cls):
        """Zachowuj się jak człowiek w portalu: odstępy, jitter i limit zapytań."""
        if cls._request_count >= MAX_REQUESTS:
            raise RequestBudgetExceeded(
                f"Limit {MAX_REQUESTS} zapytań na uruchomienie wyczerpany — zawęź zapytanie zamiast pętli po lekarzach."
            )
        wait = MIN_INTERVAL + random.uniform(0, 1.0) - (time.monotonic() - cls._last_request)
        if wait > 0 and cls._request_count:
            time.sleep(wait)
        cls._last_request = time.monotonic()
        cls._request_count += 1

    def _send(self, method: str, url: str, **kwargs):
        """Zapytanie z throttlingiem; na 429/5xx czeka (Retry-After) i ponawia ograniczoną liczbę razy."""
        for attempt in range(MAX_RETRIES + 1):
            self._throttle()
            resp = self.session.request(method, url, timeout=30, **kwargs)
            if resp.status_code != 429 and resp.status_code < 500:
                return resp
            if attempt == MAX_RETRIES:
                return resp
            retry_after = resp.headers.get("Retry-After")
            time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 10 * (attempt + 1))
        return resp

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json, text/plain, */*",
            "Origin": PORTAL_URL,
            "Referer": f"{PORTAL_URL}/home",
            "User-Agent": USER_AGENT,
        })

    def _headers(self) -> dict:
        token = get_valid_token()
        return {**self.session.headers, "Authorization": f"Bearer {token}"}

    def _get(self, endpoint: str, params: dict | None = None) -> dict | list:
        url = f"{API_BASE}{endpoint}"
        resp = self._send("GET", url, params=params, headers=self._headers())
        if resp.status_code == 401:
            # Token expired mid-session, force refresh
            from auth import _load_tokens, refresh_access_token, _save_tokens
            tokens = _load_tokens()
            if tokens and tokens.get("refresh_token"):
                new = refresh_access_token(tokens["refresh_token"])
                _save_tokens(new)
                if auth.PATIENT:
                    auth.account_path(f"tokens_patient_{auth.PATIENT}.json").unlink(missing_ok=True)
                resp = self._send("GET", url, params=params, headers=self._headers())

        resp.raise_for_status()
        try:
            return resp.json()
        except Exception:
            return {"status": resp.status_code, "raw": resp.text[:500]}

    def _post(self, endpoint: str, params: dict | None = None, json: dict | None = None) -> dict | list:
        url = f"{API_BASE}{endpoint}"
        resp = self._send("POST", url, params=params, json=json, headers=self._headers())
        resp.raise_for_status()
        try:
            return resp.json()
        except Exception:
            return {"status": resp.status_code, "raw": resp.text[:500]}

    def search_slots(
        self,
        region_id: int = 204,
        specialty_id: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page: int = 1,
        page_size: int = 100,
        slot_search_type: str = "Standard",
    ) -> dict:
        """Search available appointment slots.

        Returns {"items": [...], "totalItems": N, ...} or raw list.
        """
        params = {
            "RegionIds": region_id,
            "SlotSearchType": slot_search_type,
            "Page": page,
            "PageSize": page_size,
        }
        if specialty_id is not None:
            params["SpecialtyIds"] = specialty_id
        if start_date:
            params["StartTime"] = start_date
        if end_date:
            if start_date and end_date <= start_date:
                end_date = (
                    datetime.strptime(start_date, "%Y-%m-%d") + timedelta(days=1)
                ).strftime("%Y-%m-%d")
            params["EndTime"] = end_date
        params["isOverbookingSearchDisabled"] = "false"

        return self._get("/appointments/api/v2/search-appointments/slots", params=params)

    def book_appointment(self, booking_string: str) -> dict:
        """Book an appointment using the bookingString from a slot."""
        return self._post(
            "/appointments/api/v2/search-appointments/book-appointment",
            json={
                "bookingString": booking_string,
                "source": "direct",
                "searchTypeToUse": "Standard",
            },
        )

    def get_my_visits(self, state: str = "Planned", page: int = 1, page_size: int = 20) -> dict:
        """Get your appointments."""
        return self._get(
            "/appointments/api/v2/person-appointments/appointments",
            params={"AppointmentState": state, "Page": page, "PageSize": page_size},
        )

    def get_personal_data(self) -> dict:
        """Get personal data."""
        return self._get("/personal-data/api/personal")

    def get_keywords(self) -> dict:
        """Get all specializations/keywords."""
        return self._get("/service-selector-configurator-os/api/keywords")

    def get_filters(self, region_id: int = 204, specialty_id: int = 9) -> dict:
        """Get filters (doctors, clinics, languages) for a specialty in a region."""
        return self._get(
            "/appointments/api/v2/search-appointments/filters",
            params={"RegionIds": region_id, "SlotSearchType": "Standard", "SpecialtyIds": specialty_id},
        )

    def get_prescriptions(self, page_size: int = 10) -> dict:
        return self._get("/prescriptions/api/e-prescription", params={"PageSize": page_size})

    def get_referrals(self, page_size: int = 10) -> dict:
        return self._get("/referrals/api/referrals", params={"PageSize": page_size})

    def get_examination_results(self, page_size: int = 10) -> dict:
        return self._get("/medical-documents/api/v3/examinations-results", params={"PageSize": page_size})


def filter_slots(
    slots: list[dict],
    doctor_name: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    time_from: str | None = None,
    time_to: str | None = None,
) -> list[dict]:
    """Filter slot results by doctor name, date range, and time range.

    All parameters are optional — only applied if provided.
    doctor_name: case-insensitive substring match
    date_from/date_to: YYYY-MM-DD
    time_from/time_to: HH:MM
    """
    results = []
    for s in slots:
        appt_date = s.get("appointmentDate", "")
        if not appt_date:
            continue

        dt = datetime.fromisoformat(appt_date)

        # Doctor filter
        if doctor_name:
            doc_name = (s.get("doctor") or {}).get("name", "")
            if doctor_name.lower() not in doc_name.lower():
                continue

        # Date range filter
        if date_from:
            df = datetime.strptime(date_from, "%Y-%m-%d")
            if dt.date() < df.date():
                continue
        if date_to:
            dt_to = datetime.strptime(date_to, "%Y-%m-%d")
            if dt.date() > dt_to.date():
                continue

        # Time range filter
        if time_from:
            tf = datetime.strptime(time_from, "%H:%M")
            if dt.hour < tf.hour or (dt.hour == tf.hour and dt.minute < tf.minute):
                continue
        if time_to:
            tt = datetime.strptime(time_to, "%H:%M")
            if dt.hour > tt.hour or (dt.hour == tt.hour and dt.minute > tt.minute):
                continue

        results.append(s)

    return results
