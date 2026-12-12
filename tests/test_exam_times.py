from datetime import datetime

import pytest

from queue_bot.mini_app.admin_api import replacement_item
from queue_bot.services import recognition, replacements, schedule
from queue_bot.services.errors import BotError


@pytest.mark.parametrize('start', ['8:30', '09:15', '11:50'])
def test_exam_from_table_to_review_storage_and_timetable(conn, start):
    day = '2099-12-14'
    result = recognition._parse_result({
        'date': day, 'confidence': 0.99,
        'rows': [dict(group='ПІ-231', lessons=start, subject='КПЗ екзамен',
                      teacher='Шулькін', room='243а')],
    }, 'ПІ-231', day, True, {})
    item, = result['replacements']
    clock = start.zfill(5)
    assert item['exam_time'] == clock
    replacements.validate_review(day, [item])
    replacements.save_replacement(conn, replacement_item(item))
    stored, = replacements.get_replacements(conn, day)
    assert stored['exam_time'] == clock
    lessons = schedule._apply_replacements([], [stored])
    next_event = schedule.get_upcoming_lesson(
        conn, {}, now=datetime(2099, 12, 14, 7, tzinfo=schedule.UK_TZ), today_lessons=lessons)
    assert next_event['exam_time'] == clock
    assert not next_event['endTime']
    for message in (replacements.format_review(day, [item]), replacements.format_replacement(stored),
                    replacements.format_replacements_broadcast([stored], day), schedule._format_lesson(lessons[0])):
        assert 'КПЗ екзамен' in message and start.lstrip('0') in message
        assert 'Шулькін' in message and '243а' in message
        assert 'пара' not in message.lower()


def test_old_exam_draft_and_regular_pair():
    exam = dict(lesson_number=1, new_subject='КПЗ екзамен')
    regular = dict(lesson_number=5, new_subject='Військова топографія')
    text = replacements.format_review('2099-12-14', [exam, regular])
    assert 'КПЗ екзамен · 8:30' in text and '1 пара' not in text
    assert '5 пара' in text
    assert not replacements.exam_time(dict(regular, new_subject='Підготовка до екзамену'))


def test_off_bell_exam_does_not_overwrite_regular_lesson():
    event = replacement_item(dict(date='2099-12-14', exam_time='9:15', new_subject='КПЗ іспит'))
    regular = dict(lesson_number=1, new_subject='Заняття')
    lessons = schedule._apply_replacements([], [event, regular])
    assert [row['subject'] for row in lessons] == ['Заняття', 'КПЗ іспит']
    assert [slot['startTime'] for slot in schedule.get_day_slots(lessons)][:3] == ['08:30', '09:15', '10:00']
    with pytest.raises(BotError):
        replacements.exam_slot('25:70')
