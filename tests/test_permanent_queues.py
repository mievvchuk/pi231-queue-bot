import pytest

from queue_bot.services import attendance, queues
from queue_bot.storage.database import connect
from tests.test_mini_app import client, headers
from tests.test_navigation_bans import app, send


@pytest.mark.asyncio
async def test_signup_is_permanent_and_legacy_close_finish_requests_do_not_change_entries(client, conn, monkeypatch):
    clock = [10000]
    monkeypatch.setattr(attendance, 'now_seconds', lambda: clock[0])
    sid = queues.create_session(conn, 100, 1, 1)
    # Existing closed flags are compatibility data, never an access restriction.
    conn.execute("UPDATE queue_sessions SET status = 'closed' WHERE id = ?", (sid,))
    url = f'/api/miniapp/queues/{sid}'
    assert (await client.post(url+'/join', headers=headers(2), json={'labs':[1],'minutes':10})).status == 200
    entry = dict(queues._own_active_entry(conn, 2, sid))
    attendance.start(conn, 100, sid, minutes=10)
    clock[0] += 601
    attendance.tick(conn)
    assert attendance.active_run(conn, sid) is None
    assert dict(queues.get_entry(conn, entry['id'])) == entry
    assert (await client.post(url+'/join', headers=headers(1), json={'labs':[1],'minutes':10})).status == 200
    assert (await (await client.get(url, headers=headers(1))).json())['status'] == 'open'
    before = [dict(row) for row in queues.get_entries(conn, sid)]
    for action in ('open', 'close'):
        assert (await client.post(f'/api/miniapp/admin/queues/{sid}?mode=admin', headers=headers(100), json={'action':action})).status == 400
    assert (await client.post('/api/miniapp/admin/manage/history?mode=admin', headers=headers(100),
        json={'action':'finish','session_id':sid,'create_new':True})).status == 400
    assert before == [dict(row) for row in queues.get_entries(conn, sid)]
    assert conn.execute('SELECT COUNT(*) FROM queue_sessions').fetchone()[0] == 1


@pytest.mark.asyncio
async def test_deleted_queue_is_absent_from_bootstrap_and_after_reopening_database(client, conn, db_path):
    deleted = queues.create_session(conn, 100, 1, 1)
    survivor = queues.create_session(conn, 100, 1, 1, queue_type='consultation')
    queues.join_queue(conn, 1, deleted)
    conn.execute("UPDATE queue_sessions SET status = 'closed' WHERE id = ?", (deleted,))

    response = await client.post('/api/miniapp/admin/manage/history?mode=admin', headers=headers(100),
                                 json={'action': 'delete', 'session_id': deleted})
    assert response.status == 200
    for uid, mode in [(100, 'admin'), (1, 'student')]:
        response = await client.get('/api/miniapp/bootstrap?mode=' + mode, headers=headers(uid))
        assert response.status == 200
        assert [queue['id'] for queue in (await response.json())['queues']] == [survivor]

    restarted = connect(db_path)
    try:
        assert queues.get_session(restarted, deleted) is None
        assert queues.get_entries(restarted, deleted) == []
        assert [queue['id'] for queue in queues.list_sessions(restarted, ('open', 'closed'))] == [survivor]
    finally:
        restarted.close()


@pytest.mark.asyncio
async def test_create_queue_remains_inside_queues_after_leaving_admin_panel(conn, app):
    await send(app, '⚡ Адмін-панель')
    await send(app, '🏠 Головне меню')
    buttons = [b.text for row in app[1].call_args[0][0].reply_markup.keyboard for b in row]
    assert '➕ Створити чергу' not in buttons
    await send(app, 'Черги')
    assert '➕ Створити чергу' in [b.text for row in app[1].call_args[0][0].reply_markup.inline_keyboard for b in row]


@pytest.mark.asyncio
async def test_help_and_cancelled_bug_report_return_to_admin_main(conn, app):
    await send(app, '⚡ Адмін-панель')
    for feature, back in (('❓ Допомога','🔙 Назад'), ('🐞 Повідомити про баг','🔙 Скасувати')):
        await send(app, feature)
        await send(app, back)
        buttons = [b.text for r in app[1].call_args[0][0].reply_markup.keyboard for b in r]
        assert {'🏠 Головне меню', '🗳 Опитування', '👥 Список групи'} <= set(buttons)


@pytest.mark.asyncio
@pytest.mark.parametrize('feature,back', [('❓ Допомога', '🔙 Назад'), ('🐞 Повідомити про баг', '🔙 Скасувати')])
async def test_support_opened_from_student_more_returns_to_that_menu(app, feature, back):
    await send(app, 'Ще', uid=1)
    await send(app, feature, uid=1)
    await send(app, back, uid=1)
    buttons = [b.text for row in app[1].call_args[0][0].reply_markup.keyboard for b in row]
    assert buttons == ['👥 Моя підгрупа', '❓ Допомога', '🐞 Повідомити про баг', '🏠 Головне меню']
    await send(app, '🏠 Головне меню', uid=1)
    buttons = [b.text for row in app[1].call_args[0][0].reply_markup.keyboard for b in row]
    assert buttons == ['Черги', '📅 Розклад', 'Електронний журнал', 'Ще']


@pytest.mark.asyncio
async def test_old_telegram_finish_and_close_buttons_cannot_end_permanent_queue(conn, app):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 1, sid)
    before = dict(queues.get_entries(conn, sid)[0])
    for text in ('🔒 Закрити запис','📦 Завершити чергу','📦 Завершити й архівувати','📦 Нова черга (порожня)'):
        await send(app, text)
        assert queues.get_session(conn, sid)['status'] == 'open'
        assert dict(queues.get_entries(conn, sid)[0]) == before
    assert conn.execute('SELECT COUNT(*) FROM queue_sessions').fetchone()[0] == 1
