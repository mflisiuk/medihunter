#!/usr/bin/env python3
"""Jedno sprawdzenie terminów z crona: szukaj, opcjonalnie zarezerwuj pierwszy pasujący, powiadom na Telegram.

Każde uruchomienie to osobny proces, więc limit zapytań klienta API (MAX_REQUESTS) dotyczy jednego sprawdzenia.
Jedno uruchomienie wysyła 1 zapytanie o sloty, a po znalezieniu terminu jeszcze rezerwację i odczyt "Moich wizyt".
Po rezerwacji albo po ostatnim dniu skrypt zapisuje stan "done" i usuwa swoją linię z crontaba (znacznik --tag).

Przykład:
  python3 hunt_once.py --tag igor-derm --patient igor --specialty-id 1188 \
      --days 2026-12-11,2026-12-14,2026-12-15,2026-12-16 \
      --doctors "Małkiewicz,Mączyńska-Karcz,Skrok,Makowska-Dudek,Stroynowska" --book --jitter 600
"""

import argparse
import json
import random
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, "/home/ubuntu/agency-os/core/python")

WARSAW = ZoneInfo("Europe/Warsaw")
STATE_DIR = Path.home() / ".config/medicover/hunts"


def log(msg: str) -> None:
    print(f"[{datetime.now(WARSAW):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def notify(text: str) -> None:
    try:
        from telegram_notify import send_telegram

        res = send_telegram(text, parse_mode=None, check=False)
        log(f"Telegram: success={res.get('success')} message_id={res.get('message_id')}")
    except Exception as e:  # powiadomienie nie może przerwać rezerwacji
        log(f"Telegram błąd: {e}")


def remove_cron_line(tag: str) -> None:
    marker = f"# medicover-hunt:{tag}"
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if cur.returncode != 0:
        return
    lines = cur.stdout.splitlines()
    kept = [l for l in lines if marker not in l]
    if len(lines) - len(kept) != 1:
        log(f"Crontab: znaleziono {len(lines) - len(kept)} linii ze znacznikiem, nic nie zmieniam")
        return
    subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n", text=True, check=True)
    log("Crontab: usunięto linię polowania")


def finish(state_file: Path, state: dict, tag: str) -> None:
    state["done"] = True
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    remove_cron_line(tag)


def extract_items(raw) -> list:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return raw.get("items", [])
    return []


def fmt(slot: dict) -> str:
    dt = datetime.fromisoformat(slot["appointmentDate"])
    doc = (slot.get("doctor") or {}).get("name", "?")
    clinic = (slot.get("clinic") or {}).get("name", "?")
    dzien = ["pon", "wt", "śr", "czw", "pt", "sob", "nd"][dt.weekday()]
    return f"{dt:%d.%m} ({dzien}) {dt:%H:%M} | {doc} | {clinic}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--tag", required=True)
    p.add_argument("--account", default=None)
    p.add_argument("--patient", default=None)
    p.add_argument("--specialty-id", type=int, required=True)
    p.add_argument("--region", type=int, default=204)
    p.add_argument("--days", required=True, help="Dozwolone dni YYYY-MM-DD, po przecinku")
    p.add_argument("--doctors", default="", help="Fragmenty nazwisk po przecinku; puste = każdy lekarz")
    p.add_argument("--book", action="store_true")
    p.add_argument("--jitter", type=int, default=0, help="Losowe opóźnienie startu w sekundach")
    p.add_argument("--hours", default="6-23", help="Godziny pracy (czas warszawski), np. 6-23")
    p.add_argument("--min-lead-min", type=int, default=90, help="Nie bierz terminu wcześniej niż za N minut")
    args = p.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file = STATE_DIR / f"{args.tag}.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {"notified": [], "checks": 0}
    if state.get("done"):
        log("Polowanie zakończone wcześniej, wychodzę")
        return 0

    days = sorted(args.days.split(","))
    now = datetime.now(WARSAW)
    if now.date() > datetime.strptime(days[-1], "%Y-%m-%d").date():
        notify(f"Medicover ({args.tag}): nie znalazłem terminu do {days[-1]}. Kończę sprawdzanie.")
        finish(state_file, state, args.tag)
        return 0

    h_from, h_to = (int(x) for x in args.hours.split("-"))
    if not (h_from <= now.hour < h_to):
        return 0

    if args.jitter:
        time.sleep(random.randint(0, args.jitter))

    import auth
    from api import MedicoverAPI

    start = max(now.date(), datetime.strptime(days[0], "%Y-%m-%d").date())
    end = datetime.strptime(days[-1], "%Y-%m-%d").date() + timedelta(days=1)
    try:
        if args.account:
            auth.set_account(args.account)
        if args.patient:
            auth.set_patient(args.patient)
        api = MedicoverAPI()
        raw = api.search_slots(
            region_id=args.region,
            specialty_id=args.specialty_id,
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            page_size=100,
        )
    except Exception as e:
        log(f"Błąd logowania albo wyszukiwania: {e}")
        today = now.date().isoformat()
        state["errors_in_row"] = state.get("errors_in_row", 0) + 1
        if state["errors_in_row"] >= 3 and state.get("error_notified") != today:
            notify(
                f"Medicover ({args.tag}): sprawdzanie terminów nie działa ({str(e)[:150]}). "
                "Możliwe, że Medicover chce kodu SMS. Zaloguj się albo napisz do Claude."
            )
            state["error_notified"] = today
        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        return 1
    items = extract_items(raw)
    state["errors_in_row"] = 0
    state["checks"] = state.get("checks", 0) + 1

    doctors = [d.strip().lower() for d in args.doctors.split(",") if d.strip()]
    min_start = datetime.now(WARSAW).replace(tzinfo=None) + timedelta(minutes=args.min_lead_min)
    matching = []
    for s in items:
        dt = datetime.fromisoformat(s["appointmentDate"])
        name = ((s.get("doctor") or {}).get("name") or "").lower()
        if dt.date().isoformat() not in days or dt < min_start:
            continue
        if doctors and not any(d in name for d in doctors):
            continue
        matching.append(s)
    matching.sort(key=lambda s: s["appointmentDate"])
    log(f"Sprawdzenie #{state['checks']}: {len(items)} slotów, {len(matching)} pasujących")
    for s in sorted(items, key=lambda s: s["appointmentDate"])[:10]:
        if s not in matching:
            log(f"  niepasujący: {fmt(s)}")

    if not matching:
        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        return 0

    if not args.book:
        new = [s for s in matching if s["bookingString"] not in state["notified"]]
        if new:
            notify(f"Medicover ({args.tag}): wolne terminy\n" + "\n".join(fmt(s) for s in new[:10]))
            state["notified"].extend(s["bookingString"] for s in new)
        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1))
        return 0

    for slot in matching:
        log(f"Rezerwuję: {fmt(slot)}")
        try:
            result = api.book_appointment(slot["bookingString"])
        except Exception as e:
            log(f"Błąd rezerwacji: {e}")
            continue
        log(f"Odpowiedź rezerwacji: {json.dumps(result, ensure_ascii=False)[:300]}")
        visits = extract_items(api.get_my_visits())
        when = slot["appointmentDate"][:16]
        surname = ((slot.get("doctor") or {}).get("name") or "").split()[0].lower()
        confirmed = [
            v for v in visits
            if when in json.dumps(v, ensure_ascii=False) and surname in json.dumps(v, ensure_ascii=False).lower()
        ]
        if confirmed:
            v = confirmed[0]
            state["booked"] = {"slot": fmt(slot), "visit_id": v.get("id", v.get("appointmentId")), "result": result}
            notify(
                f"Medicover ({args.tag}): ZAREZERWOWANO {fmt(slot)}.\n"
                f"Wizyta widoczna w Moich wizytach (id {v.get('id', v.get('appointmentId'))}). Odwołasz ją w aplikacji Medicover."
            )
            finish(state_file, state, args.tag)
            return 0
        log("Rezerwacji nie widać w Moich wizytach, próbuję następny termin")
        state.setdefault("failed", []).append({"slot": fmt(slot), "result": result, "visits": len(visits)})

    notify(
        f"Medicover ({args.tag}): znalazłem terminy, ale rezerwacja się nie potwierdziła.\n"
        + "\n".join(fmt(s) for s in matching[:5])
        + "\nSprawdź aplikację."
    )
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1, default=str))
    return 1


if __name__ == "__main__":
    sys.exit(main())
