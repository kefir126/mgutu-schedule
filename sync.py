import datetime
import json
import os
import re
import requests
from icalendar import Calendar
from google.oauth2 import service_account
from googleapiclient.discovery import build

LOGIN = os.environ.get("MGUTU_LOGIN")
PASSWORD = os.environ.get("MGUTU_PASSWORD")
CALENDAR_ID = os.environ.get("GOOGLE_CALENDAR_ID")
GOOGLE_CREDS_JSON = os.environ.get("GOOGLE_CREDENTIALS")
STUDENT_ID = "49172"

def get_color_id(summary: str) -> str:
    s = summary.strip().lower()
    if re.match(r"^(лек|лекция)\b", s):
        return "2"   # Мятный
    elif re.match(r"^(лаб|лабораторная)\b", s):
        return "3"   # Фиолетовый
    elif re.match(r"^(пр|практ|практика)\b", s):
        return "5"   # Желтый
    elif re.match(r"^(зач|зчо|зч\.?\s*о|зачет|зачёт|диф\.?\s*зач)\b", s):
        return "7"   # Голубой
    elif re.match(r"^(экз|экзамен)\b", s):
        return "4"   # Коралловый
    return "8"       # Серый

def format_dt(dt_val):
    if isinstance(dt_val, datetime.datetime):
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
        return {"dateTime": dt_val.isoformat()}, dt_val
    else:
        dt_start = datetime.datetime.combine(dt_val, datetime.time.min, tzinfo=datetime.timezone(datetime.timedelta(hours=3)))
        return {"date": dt_val.isoformat()}, dt_start

# 1. Авторизация в МГУТУ
session = requests.Session()
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Referer": "https://dec.mgutm.ru/"
}

print("Авторизуемся в МГУТУ...")
res = session.post("https://dec.mgutm.ru/api/tokenauth", json={"username": LOGIN, "password": PASSWORD}, headers=headers, timeout=20)
resp_json = res.json()

try:
    access_token = resp_json["data"]["data"]["accessToken"]
except Exception:
    print("Ошибка авторизации в МГУТУ:", resp_json)
    exit(1)

headers["Authorization"] = f"Bearer {access_token}"
session.cookies.set("accessToken", access_token)
session.cookies.set("token", access_token)

# 2. Скачивание расписания каждую неделю подряд на 10 недель вперед
msk_tz = datetime.timezone(datetime.timedelta(hours=3))
today_msk = datetime.datetime.now(msk_tz).replace(hour=0, minute=0, second=0, microsecond=0)
this_monday = today_msk - datetime.timedelta(days=today_msk.weekday())
target_dates = [today_msk] + [this_monday + datetime.timedelta(days=7 * w) for w in range(1, 11)]

parsed_events = {}
min_ics_dt = None
got_any_valid = False
first_valid_ics = None

for target_dt in target_dates:
    target_date = target_dt.strftime("%Y-%m-%d")
    url = f"https://dec.mgutm.ru/api/Rasp?idStudent={STUDENT_ID}&iCal=true&sdate={target_date}"
    print(f"Запрашиваем расписание от {target_date}...")
    try:
        cal_resp = session.get(url, headers=headers, timeout=20)
        cal_resp.raise_for_status()
    except Exception as e:
        print(f"Ошибка сети при запросе {target_date}: {e}")
        exit(1)

    if "BEGIN:VCALENDAR" not in cal_resp.text:
        print(f"  -> Пропуск {target_date} (нет данных)")
        continue

    got_any_valid = True
    if first_valid_ics is None:
        first_valid_ics = cal_resp.text

    cal = Calendar.from_ical(cal_resp.text)
    for component in cal.walk():
        if component.name == "VEVENT":
            uid = str(component.get("uid"))
            summary = str(component.get("summary", "")).strip()
            location = str(component.get("location", "")).strip()
            description = str(component.get("description", "")).strip()

            dtstart_raw = component.get("dtstart").dt
            dtend_raw = component.get("dtend").dt if component.get("dtend") else None

            start_obj, start_dt = format_dt(dtstart_raw)
            if dtend_raw:
                end_obj, end_dt = format_dt(dtend_raw)
            else:
                end_dt = start_dt + datetime.timedelta(hours=1, minutes=30)
                end_obj = {"dateTime": end_dt.isoformat()}

            if min_ics_dt is None or start_dt < min_ics_dt:
                min_ics_dt = start_dt

            parsed_events[uid] = {
                "summary": summary,
                "location": location,
                "description": description,
                "start": start_obj,
                "end": end_obj,
                "start_dt": start_dt,
                "end_dt": end_dt,
                "colorId": get_color_id(summary),
            }

if not got_any_valid:
    print("Ошибка: сервер МГУТУ не вернул ни одного валидного календаря!")
    exit(1)

with open("schedule.ics", "w", encoding="utf-8") as f:
    f.write(first_valid_ics)

print(f"Всего распознано уникальных пар (на 10 недель вперед): {len(parsed_events)}")

# 3. Подключение к Google Calendar API
creds_dict = json.loads(GOOGLE_CREDS_JSON)
creds = service_account.Credentials.from_service_account_info(
    creds_dict, scopes=["https://www.googleapis.com/auth/calendar"]
)
service = build("calendar", "v3", credentials=creds)

sync_from = min(today_msk, min_ics_dt) if min_ics_dt else today_msk

existing_by_uid = {}
page_token = None
while True:
    events_result = service.events().list(
        calendarId=CALENDAR_ID,
        timeMin=sync_from.isoformat(),
        singleEvents=False,
        maxResults=2500,
        pageToken=page_token
    ).execute()

    for ev in events_result.get("items", []):
        mgutu_uid = ev.get("extendedProperties", {}).get("private", {}).get("mgutu_uid")
        if mgutu_uid:
            existing_by_uid[mgutu_uid] = ev

    page_token = events_result.get("nextPageToken")
    if not page_token:
        break

print(f"Найдено существующих пар в Google Календаре: {len(existing_by_uid)}")

# 4. Синхронизация: Создание и Обновление
created, updated, deleted = 0, 0, 0

for uid, data in parsed_events.items():
    body = {
        "summary": data["summary"],
        "location": data["location"],
        "description": data["description"],
        "start": data["start"],
        "end": data["end"],
        "colorId": data["colorId"],
        "extendedProperties": {
            "private": {"mgutu_uid": uid}
        }
    }

    if uid not in existing_by_uid:
        service.events().insert(calendarId=CALENDAR_ID, body=body).execute()
        created += 1
    else:
        g_ev = existing_by_uid[uid]
        g_start_str = g_ev["start"].get("dateTime") or g_ev["start"].get("date")
        g_end_str = g_ev["end"].get("dateTime") or g_ev["end"].get("date")

        g_start_dt = datetime.datetime.fromisoformat(g_start_str)
        g_end_dt = datetime.datetime.fromisoformat(g_end_str)
        if g_start_dt.tzinfo is None:
            g_start_dt = g_start_dt.replace(tzinfo=msk_tz)
        if g_end_dt.tzinfo is None:
            g_end_dt = g_end_dt.replace(tzinfo=msk_tz)

        changed = (
            g_ev.get("summary", "") != data["summary"] or
            g_ev.get("location", "") != data["location"] or
            g_ev.get("description", "") != data["description"] or
            g_ev.get("colorId") != data["colorId"] or
            g_start_dt != data["start_dt"] or
            g_end_dt != data["end_dt"]
        )

        if changed:
            service.events().patch(calendarId=CALENDAR_ID, eventId=g_ev["id"], body=body).execute()
            updated += 1

# 5. Удаление отмененных пар
for uid, g_ev in existing_by_uid.items():
    if uid not in parsed_events:
        service.events().delete(calendarId=CALENDAR_ID, eventId=g_ev["id"]).execute()
        deleted += 1

print(f"Синхронизация завершена! Создано: {created}, Обновлено: {updated}, Удалено: {deleted}")