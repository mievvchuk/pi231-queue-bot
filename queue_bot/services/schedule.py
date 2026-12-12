import html
import json
import logging
import os
from collections import Counter, defaultdict
from contextlib import suppress
from pathlib import Path
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from queue_bot import config
from queue_bot.services.replacements import exam_time, get_replacements
from queue_bot.storage.database import transaction

log = logging.getLogger(__name__)

UK_TZ = ZoneInfo(config.TIMEZONE)

PAIR_TIMES = {
    1: ('08:30', '09:50'),
    2: ('10:00', '11:20'),
    3: ('11:50', '13:10'),
    4: ('13:20', '14:40'),
    5: ('14:50', '16:10'),
}


def get_day_slots(lessons: list[dict]) -> list[dict]:
    """Display slots are separate from actual lessons; gaps never invent classes."""
    numbers = sorted(set(PAIR_TIMES) | {int(item['number']) for item in lessons})
    exams = {item['number']: item['exam_time'] for item in lessons if item.get('exam_time')}
    return [{'number': number, 'startTime': exams.get(number) or PAIR_TIMES.get(number, ('', ''))[0],
             **({'exam_time': exams[number]} if number in exams else {}),
             'endTime': '' if number in exams else PAIR_TIMES.get(number, ('', ''))[1],
             'lessons': [item for item in lessons if int(item['number']) == number]}
            for number in sorted(numbers, key=lambda n: exams.get(n) or PAIR_TIMES.get(n, ('99:99',))[0])]

DAY_KEYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

DAY_NAMES_UK = {
    "monday": "Понеділок",
    "tuesday": "Вівторок",
    "wednesday": "Середа",
    "thursday": "Четвер",
    "friday": "П'ятниця",
    "saturday": "Субота",
    "sunday": "Неділя",
}


def load_schedule_data(path: str | None = None) -> dict:
    path = path or config.SCHEDULE_PATH
    if not os.path.exists(path):
        return {k: [] for k in DAY_KEYS}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.warning(f"Error loading schedule from {path}: {e}")
        return {k: [] for k in DAY_KEYS}


WEEK_NAMES_UK = {"numerator": "Чисельник", "denominator": "Знаменник"}
EDIT_WEEK_NAMES_UK = {**WEEK_NAMES_UK, "both": "Обидва тижні"}
_SCHEDULE_IMPORT_KEY = "base_schedule_imported"


def _insert_lesson(conn, day_key, week_type, position, lesson):
    cur = conn.execute(
        """INSERT INTO schedule_lessons
           (day_key, week_type, pair, position, subject, teacher, room, lessons, start_time, end_time, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            day_key, week_type, lesson["number"], position, lesson["subject"],
            "" if lesson.get("teachers_raw") else lesson.get("teacher") or "",
            lesson.get("room") or "",
            lesson.get("lessons") or "", lesson.get("startTime") or "", lesson.get("endTime") or "",
            lesson.get("note") or "",
        ),
    )
    for index, teacher in enumerate(lesson.get("teachers_raw") or []):
        conn.execute(
            "INSERT INTO schedule_teachers (lesson_id, position, name, room) VALUES (?, ?, ?, ?)",
            (cur.lastrowid, index, teacher.get("name") or "", teacher.get("room")),
        )


def import_legacy_schedule(conn, path: str) -> None:
    """Одноразово переносить чинний файл у базу разом із позначкою про імпорт."""
    with transaction(conn):
        claimed = conn.execute(
            "INSERT INTO bot_state (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING RETURNING key",
            (_SCHEDULE_IMPORT_KEY, "1"),
        ).fetchone()
        if claimed is None:
            return

        source = Path(path)
        data = json.loads(source.read_text(encoding="utf-8-sig")) if source.exists() else {}
        _import_lessons(conn, data)


def _import_lessons(conn, data):
    for day_key in DAY_KEYS:
        for week_type in WEEK_NAMES_UK:
            for position, lesson in enumerate(get_base_schedule_for_day(data, day_key, week_type)):
                if lesson["number"] > 0 and (lesson["subject"] or "").strip():
                    _insert_lesson(conn, day_key, week_type, position, lesson)


def read_schedule(conn) -> dict:
    if conn is None:
        return load_schedule_data()
    if conn.execute("SELECT 1 FROM bot_state WHERE key = ?", (_SCHEDULE_IMPORT_KEY,)).fetchone() is None:
        import_legacy_schedule(conn, config.SCHEDULE_PATH)

    data = {day: {week: [] for week in WEEK_NAMES_UK} for day in DAY_KEYS}
    lessons = {}
    rows = conn.execute(
        """SELECT l.*, t.position AS teacher_position, t.name AS teacher_name, t.room AS teacher_room
           FROM schedule_lessons l LEFT JOIN schedule_teachers t ON t.lesson_id = l.id
           ORDER BY l.pair, l.position, t.position"""
    )
    for row in rows:
        lesson_id = row["id"]
        if lesson_id not in lessons:
            lessons[lesson_id] = {
                "pair": row["pair"], "subject": row["subject"], "teacher": row["teacher"],
                "room": row["room"], "lessons": row["lessons"], "startTime": row["start_time"],
                "endTime": row["end_time"], "note": row["note"], "teachers": [],
            }
            data[row["day_key"]][row["week_type"]].append(lessons[lesson_id])
        if row["teacher_position"] is not None:
            lessons[lesson_id]["teachers"].append({"name": row["teacher_name"], "room": row["teacher_room"]})
    return data


def set_schedule_pair(conn, day_key: str, week_type: str, number: int, lesson: dict | None) -> None:
    if day_key not in DAY_KEYS or week_type not in EDIT_WEEK_NAMES_UK or number not in PAIR_TIMES:
        raise ValueError("Невірний день, тип тижня або номер пари.")

    import_legacy_schedule(conn, config.SCHEDULE_PATH)
    with transaction(conn):
        # PostgreSQL тримає блокування цього рядка до кінця транзакції, навіть коли пара порожня.
        conn.execute("UPDATE bot_state SET value = value WHERE key = ?", (_SCHEDULE_IMPORT_KEY,))
        weeks = WEEK_NAMES_UK if week_type == "both" else (week_type,)
        for week in weeks:
            params = (day_key, week, number)
            current = conn.execute(
                """SELECT lessons, start_time, end_time, note FROM schedule_lessons
                   WHERE day_key = ? AND week_type = ? AND pair = ?
                   ORDER BY position LIMIT 1""",
                params,
            ).fetchone()
            conn.execute("DELETE FROM schedule_lessons WHERE day_key = ? AND week_type = ? AND pair = ?", params)
            if lesson is not None:
                start, end = PAIR_TIMES[number]
                _insert_lesson(conn, day_key, week, 0, {
                    **lesson,
                    "number": number,
                    "lessons": current["lessons"] if current and current["lessons"] else f"{number * 2 - 1}-{number * 2}",
                    "startTime": current["start_time"] if current else start,
                    "endTime": current["end_time"] if current else end,
                    "note": lesson.get("note", current["note"] if current else ""),
                })


def replace_schedule_from_backup(conn, data: dict) -> None:
    """Restore a legacy backup atomically into the same database used by the editor."""
    import_legacy_schedule(conn, config.SCHEDULE_PATH)
    with transaction(conn):
        conn.execute("UPDATE bot_state SET value = value WHERE key = ?", (_SCHEDULE_IMPORT_KEY,))
        conn.execute("DELETE FROM schedule_lessons")
        _import_lessons(conn, data)


def get_current_date() -> date:
    return datetime.now(UK_TZ).date()


def get_upcoming_lesson(conn, schedule_data, *, now=None, group_name=None, today_lessons=None):
    """Next real lesson group within seven days, including an ongoing pair."""
    now = (now or datetime.now(UK_TZ)).astimezone(UK_TZ)
    for offset in range(7):
        target = now.date() + timedelta(days=offset)
        if target.weekday() == 5:
            from queue_bot.services import working_days
            if (working_days.get_working_saturday(conn, target.isoformat()) and
                    working_days.is_saturday_archived(target.isoformat(), now=now)):
                continue
        if offset == 0 and today_lessons is not None:
            lessons = today_lessons
        else:
            lessons, _ = get_actual_schedule(conn, schedule_data, target, group_name or config.STUDENT_GROUP, now=now)
        for slot in get_day_slots(lessons):
            number, start, end = slot['number'], slot['startTime'], slot['endTime']
            if slot.get('exam_time'):
                if target == now.date() and start < now.strftime('%H:%M'):
                    continue
                return dict(slot, date=target.isoformat(), ongoing=False, endTime='')
            if not start or not end:
                continue
            if target == now.date() and end <= now.strftime('%H:%M'):
                continue
            selected = [item for item in lessons if item['number'] == number and
                        is_scheduled_subject(item.get('subject'))]
            if selected:
                return dict(date=target.isoformat(), number=number, startTime=start, endTime=end,
                            ongoing=target == now.date() and start <= now.strftime('%H:%M') < end,
                            lessons=selected)
    return None


def get_tomorrow_date() -> date:
    return get_current_date() + timedelta(days=1)


def get_week_type(dt: date) -> str:
    """Визначає чисельник чи знаменник за парністю номера тижня року (ISO)."""
    week_num = dt.isocalendar()[1]
    return "denominator" if week_num % 2 == 0 else "numerator"


def get_base_schedule_for_day(schedule_data: dict, day_key: str, w_type: str) -> list[dict]:
    day_content = schedule_data.get(day_key, [])

    if isinstance(day_content, dict):
        raw_list = day_content.get(w_type) or day_content.get("regular") or []
    elif isinstance(day_content, list):
        raw_list = day_content
    else:
        raw_list = []

    filtered = []
    for item in raw_list:
        wt = item.get("week_type", "both")
        if wt not in ("both", w_type):
            continue

        pair_num = int(item.get("pair") or item.get("number") or 0)
        start_time, end_time = PAIR_TIMES.get(pair_num, (item.get('startTime', ''), item.get('endTime', '')))
        teachers_list = item.get("teachers")

        if isinstance(teachers_list, list) and teachers_list:
            teacher_parts = []
            for t in teachers_list:
                name = t.get("name", "")
                room = t.get("room")
                if room:
                    teacher_parts.append(f"{name} ({room})")
                else:
                    teacher_parts.append(name)
            teachers_display = ", ".join(teacher_parts)
            room_display = ""
        else:
            teachers_display = item.get("teacher", "")
            room_display = item.get("room", "")

        filtered.append({
            "number": pair_num,
            "subject": item.get("subject", ""),
            "teacher": teachers_display,
            "teachers_raw": teachers_list if isinstance(teachers_list, list) else None,
            "room": room_display,
            "lessons": item.get("lessons", ""),
            "startTime": start_time,
            "endTime": end_time,
            "note": str(item.get("note") or "").strip(),
        })

    return filtered


def get_base_schedule(schedule_data: dict, dt: date) -> list[dict]:
    day_key = dt.strftime("%A").lower()
    w_type = get_week_type(dt)
    return get_base_schedule_for_day(schedule_data, day_key, w_type)


def get_planned_schedule(conn, schedule_data: dict, dt: date) -> list[dict]:
    date_str = dt.isoformat()
    from queue_bot.services.working_days import get_working_saturday
    ws = get_working_saturday(conn, date_str) if conn else None

    return _planned_lessons(schedule_data, dt, ws)


def _planned_lessons(schedule_data, dt, ws):
    if ws:
        effective_day_key = ws["replaces_day"]
        effective_w_type = ws.get("week_type") or get_week_type(dt)
        base = get_base_schedule_for_day(schedule_data, effective_day_key, effective_w_type)
        if ws.get("pairs_count"):
            kept = sorted({int(l.get("number", 0)) for l in base})[:int(ws["pairs_count"])]
            base = [l for l in base if int(l.get("number", 0)) in kept]
    else:
        base = get_base_schedule(schedule_data, dt)
    return base


def get_actual_schedule(conn, schedule_data: dict, dt: date, group_name: str = "ПІ-231", *, now=None) -> tuple[list[dict], list[dict]]:
    date_str = dt.isoformat()
    replacements = get_replacements(conn, date=date_str, group_name=group_name)

    base = get_planned_schedule(conn, schedule_data, dt)
    lessons = _apply_replacements(base, replacements)
    now = (now or datetime.now(UK_TZ)).astimezone(UK_TZ)
    if dt >= now.date() and lessons:
        from queue_bot.services.lesson_scheduler import subject_name
        # Counting uses the unfiltered timetable, so hiding a completed subject
        # cannot restore its remaining count or erase historical lessons.
        plans = get_remaining_pairs(conn, now=now, project_finish=False)
        completed = {key: plan for key, plan in plans.items() if plan['remaining'] == 0}

        def visible(lesson):
            if lesson.get('exam_time'):
                return True
            plan = completed.get(subject_name(lesson['subject']))
            if plan is None:
                return True
            # The final class consumes its count at the start, but must still
            # run attendance and remain visible until the bell rings.
            try:
                start = datetime.combine(dt, time.fromisoformat(lesson['startTime']), UK_TZ)
                end = datetime.combine(dt, time.fromisoformat(lesson['endTime']), UK_TZ)
            except (ValueError, TypeError, KeyError):
                return False
            return plan['exhausted_at'] == int(start.timestamp()) and start <= now < end

        lessons = [lesson for lesson in lessons if visible(lesson)]
    return lessons, replacements


def _apply_replacements(base, replacements):
    rep_map = {int(r["lesson_number"]): r for r in replacements}
    actual_lessons = []

    for lesson in base:
        num = int(lesson.get("number", 0))
        if num in rep_map:
            rep = rep_map[num]
            actual_lessons.append({
                "number": num,
                "subject": rep["new_subject"],
                "teacher": rep.get("teacher") or lesson.get("teacher"),
                "teachers_raw": None,
                "room": rep.get("room") or lesson.get("room"),
                "lessons": lesson.get("lessons", ""),
                "startTime": lesson.get("startTime", ""),
                "endTime": lesson.get("endTime", ""),
                "is_replacement": True,
                "note": rep.get("source_note") or "",
            })
        else:
            actual_lessons.append({**lesson, "is_replacement": False})

    base_numbers = {int(l.get("number", 0)) for l in base}
    for num, rep in sorted(rep_map.items()):
        if num not in base_numbers:
            actual_lessons.append({
                "number": num,
                "subject": rep["new_subject"],
                "teacher": rep.get("teacher"),
                "teachers_raw": None,
                "room": rep.get("room"),
                "lessons": "",
                "startTime": PAIR_TIMES.get(num, ('', ''))[0],
                "endTime": PAIR_TIMES.get(num, ('', ''))[1],
                "is_replacement": True,
                "note": rep.get("source_note") or "",
            })

    for lesson in actual_lessons:
        rep = rep_map.get(lesson['number'])
        if rep and (clock := exam_time(rep)):
            lesson.update(exam_time=clock, startTime=clock, endTime='')
    actual_lessons.sort(key=lambda x: x.get('exam_time') or PAIR_TIMES.get(x['number'], ('99:99',))[0])
    return actual_lessons


def is_scheduled_subject(subject):
    return str(subject or "").strip().casefold() not in {
        "", "—", "-", "немає пари", "нема пари", "пари немає", "скасовано", "пару скасовано",
        "немає заняття", "заняття немає", "занять немає",
    }


def save_subject_pair_plan(conn, subject: str, base_count: int, *, now=None) -> None:
    from queue_bot.services.lesson_scheduler import subject_name

    now = now or datetime.now(UK_TZ)
    # Keep the legacy column for existing databases and rolling deployments.
    conn.execute(
        """INSERT INTO subject_pair_plans (subject_key, subject_name, base_count, end_date, saved_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (subject_key) DO UPDATE SET subject_name = excluded.subject_name,
             base_count = excluded.base_count, end_date = excluded.end_date, saved_at = excluded.saved_at,
             completed_at = NULL""",
        (subject_name(subject), subject, base_count, "", int(now.timestamp())),
    )


def get_subject_pair_plans(conn) -> dict[str, dict]:
    rows = conn.execute("SELECT * FROM subject_pair_plans ORDER BY subject_name").fetchall()
    return {row["subject_key"]: dict(row) for row in rows}


def _subject_slots(lessons, day):
    from queue_bot.services.lesson_scheduler import subject_name

    slots = {}
    for lesson in lessons:
        subject = lesson["subject"]
        if not lesson.get('exam_time') and is_scheduled_subject(subject):
            start = time.max
            with suppress(ValueError):
                start = time.fromisoformat(lesson["startTime"]).replace(tzinfo=None)
            slot = (lesson["number"], subject_name(subject))
            slots[slot] = datetime.combine(day, start, tzinfo=UK_TZ)
    return slots


def get_remaining_pairs(conn, *, now: datetime | None = None, project_finish: bool = True) -> dict[str, dict]:
    """Consume the saved count when actual lessons start and find the last upcoming slot."""
    from queue_bot.services.lesson_scheduler import subject_name
    from queue_bot.services.working_days import list_working_saturdays

    now = (now or datetime.now(UK_TZ)).astimezone(UK_TZ)
    today = now.date()
    plans = get_subject_pair_plans(conn)
    for plan in plans.values():
        completed_at = plan["completed_at"]
        if completed_at is not None and completed_at <= now.timestamp():
            plan["remaining"] = 0
            plan["finish_date"] = datetime.fromtimestamp(completed_at, UK_TZ).date().isoformat()
            plan["exhausted_at"] = completed_at
        else:
            plan["remaining"] = plan["base_count"]
            plan["finish_date"] = None
            plan["exhausted_at"] = None
    active = {key: plan for key, plan in plans.items() if plan["remaining"]}
    if not active:
        return plans

    saved = {key: datetime.fromtimestamp(plan["saved_at"], UK_TZ) for key, plan in active.items()}
    start = min(instant.date() for instant in saved.values())
    end_by_subject = {
        key: config.SEMESTER_END_DATE if moment.date() <= config.SEMESTER_END_DATE else date.max
        for key, moment in saved.items()
    }
    data = read_schedule(conn)
    saturdays = {}
    for row in list_working_saturdays(conn, start.isoformat()):
        with suppress(ValueError):
            saturdays[date.fromisoformat(row["date"])] = row

    changes = defaultdict(list)
    for item in get_replacements(conn, group_name=config.STUDENT_GROUP, include_archived=True, from_date=start.isoformat()):
        with suppress(ValueError):
            changes[date.fromisoformat(item["date"])].append(item)

    def slots_on(day):
        regular = _planned_lessons(data, day, saturdays.get(day))
        # A later announcement can archive a confirmed replacement even if
        # it has not happened yet. Active edits still take precedence.
        replacements = sorted(changes.get(day, ()), key=lambda row: (not row["is_archived"], row["id"]))
        return _subject_slots(_apply_replacements(regular, replacements), day)

    for offset in range((min(today, max(end_by_subject.values())) - start).days + 1):
        day = start + timedelta(days=offset)
        for (_, key), begins in slots_on(day).items():
            plan = active.get(key)
            if plan and plan["remaining"] and day <= end_by_subject[key] and saved[key] < begins <= now:
                plan["remaining"] -= 1
                if not plan["remaining"]:
                    plan["finish_date"] = day.isoformat()
                    completed_at = int(begins.timestamp())
                    plan["exhausted_at"] = completed_at
                    # A later timetable edit cannot undo completion. A manual
                    # baseline reset wins over a calculation already in flight.
                    conn.execute(
                        """UPDATE subject_pair_plans SET completed_at = ?
                           WHERE subject_key = ? AND saved_at = ? AND base_count = ?
                               AND completed_at IS NULL""",
                        (completed_at, key, plan["saved_at"], plan["base_count"]),
                    )

    if not project_finish:
        return plans

    pending = {key: plan["remaining"] for key, plan in active.items() if plan["remaining"]}
    recurring = {
        subject_name(lesson["subject"])
        for day_key in DAY_KEYS
        for week_type in WEEK_NAMES_UK
        for lesson in get_base_schedule_for_day(data, day_key, week_type)
        if is_scheduled_subject(lesson["subject"])
    }
    special_days = sorted(saturdays.keys() | changes.keys(), reverse=True)
    day = today
    while pending:
        pending = {key: count for key, count in pending.items() if day <= end_by_subject[key]}
        if not pending:
            break
        if pending.keys().isdisjoint(recurring):
            # Without a weekly slot, only a dated exception can provide a lesson.
            while special_days and special_days[-1] < day:
                special_days.pop()
            if not special_days:
                break
            day = special_days.pop()

        for (_, key), begins in slots_on(day).items():
            if key in pending and day <= end_by_subject[key] and begins > max(now, saved[key]):
                pending[key] -= 1
                if not pending[key]:
                    plans[key]["finish_date"] = day.isoformat()
                    del pending[key]
        if day == date.max:
            break
        day += timedelta(days=1)

    return plans


def read_queue_pair_plans(conn) -> dict[str, dict]:
    try:
        return get_remaining_pairs(conn)
    except (ValueError, TypeError, KeyError, AttributeError):
        log.warning("Queue pair plans unavailable: invalid schedule format", exc_info=True)
        return {}


def queue_pair_plan(session, subject: str, plans: dict) -> dict | None:
    from queue_bot.services.lesson_scheduler import subject_name

    if session["status"] == "archived" or ("queue_type" in session.keys() and session["queue_type"] != "lesson"):
        return None
    plan = plans.get(subject_name(subject))
    if plan and plan["remaining"] > 0:
        return {key: plan[key] for key in ("remaining", "finish_date")}
    return None


def format_schedule_for_date(conn, schedule_data: dict, dt: date, group_name: str = "ПІ-231") -> str:
    day_key = dt.strftime("%A").lower()
    day_uk = DAY_NAMES_UK.get(day_key, day_key.capitalize())
    w_type = get_week_type(dt)
    w_type_uk = "Знаменник" if w_type == "denominator" else "Чисельник"

    date_formatted = dt.strftime("%d.%m.%Y")
    from queue_bot.services.working_days import get_working_saturday, DAY_NAMES_UK as WS_DAY_NAMES
    date_str = dt.isoformat()
    ws = get_working_saturday(conn, date_str) if conn else None

    if ws:
        rep_day_uk = WS_DAY_NAMES.get(ws["replaces_day"], ws["replaces_day"].capitalize())
        ws_wtype_uk = "Знаменник" if (ws.get("week_type") or w_type) == "denominator" else "Чисельник"
        header = (
            f"📅 <b>{day_uk}, {date_formatted}</b> ({ws_wtype_uk})\n"
            f"🏢 <b>Робоча субота за розкладом: {rep_day_uk}</b>"
        )
        if ws.get("pairs_count"):
            header += f"\n🔢 Пар у цю суботу: <b>{ws['pairs_count']}</b>"
    else:
        header = f"📅 <b>{day_uk}, {date_formatted}</b> ({w_type_uk})"

    lessons, replacements = get_actual_schedule(conn, schedule_data, dt, group_name)
    from queue_bot.services.channel_import import confirmed_results, format_no_replacements
    confirmed = confirmed_results(conn, dt.isoformat())
    if confirmed and not replacements and not confirmed[0]['replacements']:
        header += '\n✅ ' + format_no_replacements(dt.isoformat())
    if not lessons and dt.weekday() >= 5 and not ws:
        return f"{header}\n\n🏖 <i>Занять немає (вихідний або вільний день).</i>"
    return f"{header}\n\n{format_lesson_slots(lessons)}"


def _lesson_details(lesson: dict) -> tuple:
    people = lesson["teachers_raw"] or [{"name": lesson["teacher"], "room": lesson["room"]}]
    teachers = tuple(sorted((person.get("name") or "", person.get("room") or "") for person in people))
    return lesson["subject"], teachers, lesson["startTime"], lesson["endTime"], lesson["note"]


def get_base_week_slots(data: dict, day: str) -> dict[int, dict[str, list[dict]]]:
    """Group each pair by week only if its lessons differ."""
    weeks = {
        week: {slot["number"]: slot["lessons"] for slot in get_day_slots(get_base_schedule_for_day(data, day, week))}
        for week in WEEK_NAMES_UK
    }
    slots = {}
    for pair in sorted(set(weeks["numerator"]) | set(weeks["denominator"])):
        numerator = weeks["numerator"].get(pair, [])
        denominator = weeks["denominator"].get(pair, [])
        same = Counter(map(_lesson_details, numerator)) == Counter(map(_lesson_details, denominator))
        slots[pair] = ({"both": numerator} if same else
                       {"numerator": numerator, "denominator": denominator})
    return slots


def format_base_week_slots(slots: dict[int, dict[str, list[dict]]]) -> str:
    def summary(lessons, *, details=False):
        labels = []
        for lesson in lessons:
            label = lesson["subject"]
            if details:
                extra = " · ".join(value for value in (lesson["teacher"], lesson["room"], lesson["note"]) if value)
                if extra:
                    label += f" · {extra[:139]}…" if len(extra) > 140 else f" · {extra}"
            labels.append(html.escape(label))
        return " / ".join(labels) if labels else "немає заняття"

    lines = []
    for pair, variants in slots.items():
        if "both" in variants:
            lines.append(f"{pair} пара — {summary(variants['both'])}")
        else:
            same_subjects = summary(variants["numerator"]) == summary(variants["denominator"])
            lines.append(f"<b>{pair} пара</b>")
            for week, lessons in variants.items():
                lines.append(f"{WEEK_NAMES_UK[week]} — {summary(lessons, details=same_subjects)}")
    return "\n".join(lines)


def format_lesson_slots(lessons: list[dict]) -> str:
    blocks = []
    for slot in get_day_slots(lessons):
        if slot["lessons"]:
            blocks.extend(_format_lesson(lesson) for lesson in slot["lessons"])
        else:
            blocks.append(f"{slot['number']} пара — немає заняття")
    return "\n\n".join(blocks)


def _format_lesson(l: dict) -> str:
    lines = []
    time_part = f" ({l['startTime']}–{l['endTime']})" if l.get("startTime") and l.get("endTime") else ""
    badge = " ⚠️ <b>[ЗАМІНА]</b>" if l.get("is_replacement") else ""
    when = l.get('exam_time') or f"{l['number']} пара"
    lines.append(f"⏰ <b>{html.escape(when)}</b>{time_part}{badge}")
    lines.append(f"📚 <b>{html.escape(l.get('subject', ''))}</b>")

    if l.get("teachers_raw"):
        for t in l["teachers_raw"]:
            t_name = html.escape(t.get("name", ""))
            t_room = f" (ауд. {html.escape(t['room'])})" if t.get("room") else ""
            lines.append(f"👨‍🏫 {t_name}{t_room}")
    else:
        if l.get("teacher"):
            lines.append(f"👨‍🏫 {html.escape(l['teacher'])}")
        if l.get("room"):
            lines.append(f"🚪 Ауд. {html.escape(l['room'])}")
    if l.get("note"):
        lines.append(f"📝 <i>{html.escape(l['note'])}</i>")

    return "\n".join(lines).strip()


def format_week_schedule(conn, schedule_data: dict, ref_date: date, group_name: str = "ПІ-231") -> list[str]:
    """Повертає список відформатованих днів для поточного тижня (з Пн по Пт/Нд)."""
    monday = ref_date - timedelta(days=ref_date.weekday())
    result = []
    for i in range(7):
        day_date = monday + timedelta(days=i)
        result.append(format_schedule_for_date(conn, schedule_data, day_date, group_name))
    return result

