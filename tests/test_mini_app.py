import hashlib
import asyncio
import hmac
import json
import time
from urllib.parse import urlencode
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from queue_bot import config
from queue_bot.mini_app.auth import authenticate, AuthenticationError
from queue_bot.services import queues, restrictions, users
from queue_bot.web import create_web_app


TOKEN = '123456:offline-test-token'


def signed(uid=1, *, when=None, **extra):
    data = {'auth_date': str(int(time.time()) if when is None else when),
            'user': json.dumps({'id': uid, 'first_name': 'Тест'}, separators=(',', ':')), **extra}
    secret = hmac.new(b'WebAppData', TOKEN.encode(), hashlib.sha256).digest()
    data['hash'] = hmac.new(secret, '\n'.join(f'{k}={v}' for k, v in sorted(data.items())).encode(), hashlib.sha256).hexdigest()
    return urlencode(data)


def headers(uid=1):
    return {'Authorization': 'tma ' + signed(uid)}


def test_authentication_proves_identity_not_unsafe_user_field():
    assert authenticate(signed(123), TOKEN) == 123
    with pytest.raises(AuthenticationError):
        authenticate(signed().replace('auth_date=', 'auth_date=1'), TOKEN)


@pytest.mark.parametrize('value', ['', 'user=1', signed(when=1), signed(when=1700000120), signed(when=1700000000)+'&user=forged'])
def test_authentication_rejects_missing_expired_future_and_duplicate_fields(value):
    with pytest.raises(AuthenticationError):
        authenticate(value, TOKEN, now=1700000000)


@pytest_asyncio.fixture
async def client(conn, make_user):
    make_user(1, 'Петренко Іван')
    make_user(2, 'Коваль Андрій')
    make_user(100, 'Адмін Власник')
    subjects = [{'id': 1, 'name': 'Програмування', 'teachers': [{'id': 1, 'name': 'Викладач'}]},
                {'id': 7, 'name': 'Курсова', 'teachers': [{'id': 1, 'name': 'Викладач'}]}]
    app = create_web_app(conn=conn, subjects=subjects, bot=AsyncMock(), bot_token=TOKEN)
    async with TestClient(TestServer(app)) as test_client:
        yield test_client


@pytest.mark.asyncio
async def test_timetable_returns_five_slots_separately_from_real_lessons(client, monkeypatch, tmp_path):
    path = tmp_path / 'schedule.json'
    path.write_text(json.dumps({'tuesday': [{'pair': 2, 'subject': 'Машинне навчання'}]}), encoding='utf-8')
    monkeypatch.setattr(config, 'SCHEDULE_PATH', str(path))
    for date in ('2026-11-03', '2026-11-08'):
        result = await client.get('/api/miniapp/schedule?date=' + date, headers=headers())
        assert result.status == 200
        data = await result.json()
        assert len(data['slots']) == 5
        assert data['slots'][4] == {'number': 5, 'startTime': '14:50', 'endTime': '16:10', 'lessons': []}
        assert len(data['lessons']) == (1 if date == '2026-11-03' else 0)
        assert data['slots'][0]['lessons'] == []


@pytest.mark.asyncio
async def test_health_and_shell_public_but_private_api_requires_signed_identity(client):
    assert (await client.get('/')).status == 200
    assert (await client.get('/app/')).status == 200
    assert (await client.get('/app/app.js')).status == 200
    assert (await client.get('/api/miniapp/bootstrap')).status == 401
    assert (await client.get('/api/miniapp/bootstrap?telegram_id=100')).status == 401
    response = await client.get('/api/miniapp/bootstrap', headers=headers(999))
    assert response.status == 200 and (await response.json())['me']['is_registered'] is False
    assert (await client.get('/api/miniapp/not-a-route', headers=headers())).status == 404


@pytest.mark.asyncio
async def test_student_privacy_and_current_admin_permissions(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 2, sid, lab_numbers=[1], planned_minutes=10)
    response = await client.get(f'/api/miniapp/queues/{sid}', headers=headers(100))
    payload = await response.json()
    assert response.status == 200
    assert 'telegram_id' not in payload['entries'][0] and 'user_id' not in payload['entries'][0]
    response = await client.get(f'/api/miniapp/queues/{sid}?mode=admin', headers=headers(100))
    assert (await response.json())['entries'][0]['telegram_id'] == 2
    assert (await client.get(f'/api/miniapp/queues/{sid}?mode=admin', headers=headers(1))).status == 403
    conn.execute('DELETE FROM admins WHERE telegram_id = ?', (100,))
    assert (await client.get(f'/api/miniapp/queues/{sid}?mode=admin', headers=headers(100))).status == 403


@pytest.mark.asyncio
async def test_signup_edit_partial_and_final_completion_share_bot_data(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    path = f'/api/miniapp/queues/{sid}'
    response = await client.post(path+'/join', headers=headers(), json={'labs': [1, 2], 'minutes': 20})
    assert response.status == 200
    row = queues._own_active_entry(conn, 1, sid)
    assert row['planned_minutes'] == 20
    ref = {'entry_id': row['id'], 'revision': row['entry_revision']}
    assert (await client.post(path+'/complete', headers=headers(), json={**ref, 'labs': [1]})).status == 200
    row = queues._own_active_entry(conn, 1, sid)
    assert json.loads(row['selected_labs']) == [2] and row['position'] == 1
    assert (await client.post(path+'/complete', headers=headers(), json=ref)).status == 400
    ref = {'entry_id': row['id'], 'revision': row['entry_revision']}
    assert (await client.post(path+'/complete', headers=headers(), json=ref)).status == 200
    assert queues.get_user_position(conn, 1, sid) is None
    assert queues.get_history(conn, sid)[0]['labs_passed'] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [{}, {'labs': [1], 'minutes': 4}, {'labs': [1], 'minutes': 41}, {'labs': [True], 'minutes': 10}])
async def test_api_cannot_bypass_lab_requirements(client, conn, body):
    sid = queues.create_session(conn, 100, 1, 1)
    assert (await client.post(f'/api/miniapp/queues/{sid}/join', headers=headers(), json=body)).status == 400
    assert queues.get_entries(conn, sid) == []


@pytest.mark.asyncio
async def test_join_grid_uses_real_vacancies_and_rechecks_conflicting_choice(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 2, sid, 3, lab_numbers=[1], planned_minutes=10)
    path = f'/api/miniapp/queues/{sid}'
    view = await (await client.get(path, headers=headers())).json()
    assert view['append_position'] == 4
    assert view['join_slots'] == [dict(number=n, state='busy' if n == 3 else 'free') for n in range(1, 21)]
    # Another actor fills the selected vacancy after the grid was loaded.
    queues.join_queue(conn, 100, sid, 2, lab_numbers=[1], planned_minutes=10)
    payload = {'position': 2, 'labs': [1], 'minutes': 10}
    assert (await client.post(path+'/join', headers=headers(), json=payload)).status == 400
    assert queues.get_user_position(conn, 1, sid) is None
    payload['position'] = 1
    response = await client.post(path+'/join', headers=headers(), json=payload)
    assert response.status == 200
    assert (await response.json())['position'] == 1
    view = await (await client.get(path, headers=headers())).json()
    assert view['join_slots'][0] == {'number': 1, 'state': 'yours'}


@pytest.mark.asyncio
async def test_full_first_ten_also_offer_later_free_positions(client, conn, make_user):
    sid = queues.create_session(conn, 100, 1, 1)
    for uid in range(10, 21):
        make_user(uid, 'Студент Тест' + chr(1040 + uid))
        queues.join_queue(conn, uid, sid, lab_numbers=[1], planned_minutes=10)
    path = f'/api/miniapp/queues/{sid}'
    view = await (await client.get(path, headers=headers())).json()
    assert len(view['join_slots']) == 20
    assert all(s['state'] == 'busy' for s in view['join_slots'][:11])
    assert view['join_slots'][13] == {'number':14, 'state':'free'}
    assert view['append_position'] == 12
    queues.leave_queue(conn, 10, sid)
    view = await (await client.get(path, headers=headers())).json()
    assert view['join_slots'][0]['state'] == 'free'


@pytest.mark.asyncio
async def test_consultation_without_catalog_and_legacy_completion_do_not_ask_labs(client, conn):
    sid = queues.create_session(conn, 100, 7, 1, queue_type='consultation')
    assert (await client.post(f'/api/miniapp/queues/{sid}/join', headers=headers(), json={})).status == 200
    row = queues._own_active_entry(conn, 1, sid)
    assert row['selected_labs'] is None
    assert (await client.post(f'/api/miniapp/queues/{sid}/complete', headers=headers(),
                             json={'entry_id': row['id'], 'revision': row['entry_revision']})).status == 200
    sid = queues.create_session(conn, 100, 1, 1, queue_type='consultation')
    queues.join_queue(conn, 1, sid)
    row = queues._own_active_entry(conn, 1, sid)
    assert (await client.post(f'/api/miniapp/queues/{sid}/complete', headers=headers(),
                             json={'entry_id': row['id'], 'revision': row['entry_revision']})).status == 200


@pytest.mark.asyncio
async def test_bans_and_ownership_enforced_for_every_request(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 2, sid)
    other = queues._own_active_entry(conn, 2, sid)
    body = {'entry_id': other['id'], 'revision': other['entry_revision']}
    assert (await client.post(f'/api/miniapp/queues/{sid}/complete', headers=headers(), json=body)).status == 400
    assert queues.get_user_position(conn, 2, sid) == 1
    restrictions.set_restriction(conn, 100, users.get_user(conn, 1)['id'], days=1)
    assert (await client.get('/api/miniapp/bootstrap', headers=headers())).status == 403
    assert (await client.post(f'/api/miniapp/queues/{sid}/join', headers=headers(), json={})).status == 403


@pytest.mark.asyncio
async def test_admin_operations_and_ban_then_unban(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    path = f'/api/miniapp/admin/queues/{sid}?mode=admin'
    assert (await client.post(path, headers=headers(), json={'action': 'close'})).status == 403
    assert (await client.post(path, headers=headers(100), json={'action': 'close'})).status == 400
    assert queues.get_session(conn, sid)['status'] == 'open'
    assert (await client.post(path, headers=headers(100), json={'action': 'open'})).status == 400
    uid = users.get_user(conn, 2)['id']
    queues.join_queue(conn, 2, sid)
    assert (await client.post(f'/api/miniapp/admin/users/{uid}?mode=admin', headers=headers(100), json={'action': 'ban', 'days': 2})).status == 200
    assert users.get_user(conn, 2)['banned_until'] and queues.get_user_position(conn, 2, sid) is None
    assert (await client.post(f'/api/miniapp/admin/users/{uid}?mode=admin', headers=headers(100), json={'action': 'unban'})).status == 200
    assert not users.get_user(conn, 2)['is_blocked']


@pytest.mark.asyncio
async def test_swap_created_and_answered_through_shared_service(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    for uid in (1, 2):
        queues.join_queue(conn, uid, sid)
    a, b = queues.get_entries(conn, sid)
    body = {'entry_id': a['id'], 'revision': a['entry_revision'], 'target_entry_id': b['id'], 'target_revision': b['entry_revision']}
    path = f'/api/miniapp/queues/{sid}/swap'
    assert (await client.post(path, headers=headers(), json=body)).status == 200
    assert (await client.post(path, headers=headers(), json=body)).status == 400
    inbox = await (await client.get('/api/miniapp/bootstrap', headers=headers(2))).json()
    token = inbox['swaps'][0]['token']
    sent = await (await client.get('/api/miniapp/bootstrap', headers=headers())).json()
    assert sent['outgoing_swaps'][0]['token'] == token
    assert sent['outgoing_swaps'][0]['sender_position'] == 1
    assert sent['outgoing_swaps'][0]['target_position'] == 2
    assert sent['swaps'] == [] and inbox['outgoing_swaps'] == []
    unrelated = await (await client.get('/api/miniapp/bootstrap', headers=headers(100))).json()
    assert unrelated['swaps'] == [] and unrelated['outgoing_swaps'] == []
    assert (await client.post(f'/api/miniapp/swaps/{token}', headers=headers(), json={'accept': True})).status == 400
    assert (await client.post(f'/api/miniapp/swaps/{token}', headers=headers(2), json={'accept': True})).status == 200
    assert queues.get_user_position(conn, 1, sid) == 2


@pytest.mark.asyncio
async def test_pre_ready_api_cannot_access_database():
    async with TestClient(TestServer(create_web_app())) as client:
        assert (await client.get('/')).status == 200
        assert (await client.get('/api/miniapp/bootstrap', headers=headers())).status == 503


@pytest.mark.asyncio
async def test_huge_position_is_rejected_without_creating_slots(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    response = await client.post(f'/api/miniapp/queues/{sid}/join', headers=headers(), json={'labs': [1], 'minutes': 10, 'position': 1001})
    assert response.status == 400
    assert queues.get_entries(conn, sid) == []


@pytest.mark.asyncio
async def test_swap_rejects_target_changed_since_screen_loaded(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    for uid in (1, 2):
        queues.join_queue(conn, uid, sid, lab_numbers=[1], planned_minutes=10)
    a, b = queues.get_entries(conn, sid)
    queues.set_own_planned_minutes(conn, 2, sid, 15)
    response = await client.post(f'/api/miniapp/queues/{sid}/swap', headers=headers(), json={
        'entry_id': a['id'], 'revision': a['entry_revision'], 'target_entry_id': b['id'], 'target_revision': b['entry_revision']})
    assert response.status == 400
    assert conn.execute('SELECT count(*) FROM swap_requests').fetchone()[0] == 0


@pytest.mark.asyncio
async def test_admin_identifiers_require_explicit_admin_mode(client):
    assert (await client.get('/api/miniapp/admin/users', headers=headers(100))).status == 403
    assert (await client.get('/api/miniapp/admin/users?mode=admin', headers=headers(100))).status == 200


@pytest.mark.asyncio
async def test_malformed_json_and_stale_leave_do_not_mutate_other_entries(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 1, sid, lab_numbers=[1], planned_minutes=10)
    row = queues._own_active_entry(conn, 1, sid)
    path = f'/api/miniapp/queues/{sid}'
    assert (await client.post(path+'/edit', headers={**headers(), 'Content-Type':'application/json'}, data='not json')).status == 400
    queues.set_own_planned_minutes(conn, 1, sid, 15)
    assert (await client.post(path+'/leave', headers=headers(), json={'entry_id':row['id'],'revision':row['entry_revision']})).status == 400
    assert queues.get_user_position(conn, 1, sid) == 1


@pytest.mark.asyncio
async def test_authentication_is_rechecked_when_body_wait_crosses_session_expiry(client, conn, monkeypatch):
    from types import SimpleNamespace
    from queue_bot.mini_app import api, auth
    clock = [int(time.time())]
    monkeypatch.setattr(auth, 'time', SimpleNamespace(time=lambda: clock[0]))
    entered, release = asyncio.Event(), asyncio.Event()
    original = api.body
    async def delayed_body(request):
        entered.set()
        await release.wait()
        return await original(request)
    monkeypatch.setattr(api, 'body', delayed_body)
    sid = queues.create_session(conn, 100, 1, 1)
    request = asyncio.create_task(client.post(f'/api/miniapp/queues/{sid}/join',
        headers={'Authorization': 'tma ' + signed(when=clock[0])}, json={'labs': [1], 'minutes': 10}))
    await asyncio.wait_for(entered.wait(), 3)
    clock[0] += 3601
    release.set()
    assert (await request).status == 401
    assert queues.get_user_position(conn, 1, sid) is None


@pytest.mark.asyncio
async def test_maintenance_enabled_while_body_waits_blocks_completion(client, conn, monkeypatch):
    from queue_bot.mini_app import api
    from queue_bot.services import maintenance
    entered, release = asyncio.Event(), asyncio.Event()
    original = api.body
    async def delayed_body(request):
        entered.set()
        await release.wait()
        return await original(request)
    monkeypatch.setattr(api, 'body', delayed_body)
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 1, sid, lab_numbers=[1], planned_minutes=10)
    row = queues._own_active_entry(conn, 1, sid)
    request = asyncio.create_task(client.post(f'/api/miniapp/queues/{sid}/complete', headers=headers(),
        json={'entry_id':row['id'], 'revision':row['entry_revision']}))
    await asyncio.wait_for(entered.wait(), 3)
    monkeypatch.setattr(maintenance, 'is_maintenance_active', lambda conn: True)
    release.set()
    assert (await request).status == 503
    assert queues.get_user_position(conn, 1, sid) == 1


def test_mini_app_is_not_duplicated_in_chat_keyboards(conn, monkeypatch):
    from queue_bot.handlers.common import get_reply_menu, get_student_more_menu
    monkeypatch.setattr(config, 'MINI_APP_URL', '', raising=False)
    before = [b.text for row in get_reply_menu(conn, 100).keyboard for b in row]
    monkeypatch.setattr(config, 'MINI_APP_URL', 'https://example.invalid/app/')
    after = [b.text for row in get_reply_menu(conn, 100).keyboard for b in row]
    assert after == before == ['Черги', '📅 Розклад', 'Електронний журнал', 'Ще', '⚡ Адмін-панель']
    assert '📱 Мініапка' not in [b.text for row in get_student_more_menu().keyboard for b in row]


@pytest.mark.parametrize('url', ['http://example.com/app/', 'https://user:password@example.com/app/', 'javascript:alert(1)', 'https://example.com/app/#bad'])
def test_unsafe_mini_app_urls_fail_runtime_validation(monkeypatch, url):
    monkeypatch.setenv('BOT_TOKEN', TOKEN)
    monkeypatch.setattr(config, 'DATABASE_URL', ':memory:')
    monkeypatch.setattr(config, 'OWNER_ID', 100)
    monkeypatch.setattr(config, 'MINI_APP_URL', url, raising=False)
    with pytest.raises(RuntimeError, match='MINI_APP_URL'):
        config.validate_runtime()


@pytest.mark.asyncio
async def test_home_cards_show_only_current_users_remaining_labs(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 1, sid, lab_numbers=[1, 2], planned_minutes=20)
    queues.join_queue(conn, 2, sid, lab_numbers=[3], planned_minutes=15)
    payload = await (await client.get('/api/miniapp/bootstrap', headers=headers())).json()
    card = next(q for q in payload['queues'] if q['id'] == sid)
    assert card['my_labs'] == [1, 2] and card['my_planned_minutes'] == 20
    row = queues._own_active_entry(conn, 1, sid)
    response = await client.post(f'/api/miniapp/queues/{sid}/complete', headers=headers(),
                                 json={'entry_id': row['id'], 'revision': row['entry_revision'], 'labs': [1]})
    assert response.status == 200
    payload = await (await client.get('/api/miniapp/bootstrap', headers=headers())).json()
    card = next(q for q in payload['queues'] if q['id'] == sid)
    assert card['my_labs'] == [2] and card['my_position'] == 1
    peer = await (await client.get('/api/miniapp/bootstrap', headers=headers(2))).json()
    card = next(q for q in peer['queues'] if q['id'] == sid)
    assert card['my_labs'] == [3] and card['my_planned_minutes'] == 15
    assert 'telegram_id' not in card and 'user_id' not in card
    outsider = await (await client.get('/api/miniapp/bootstrap', headers=headers(100))).json()
    card = next(q for q in outsider['queues'] if q['id'] == sid)
    assert card['my_labs'] is None and card['my_planned_minutes'] is None


@pytest.mark.asyncio
async def test_queue_wait_is_consistent_in_cards_and_details(client, conn):
    sid = queues.create_session(conn, 100, 1, 1)
    queues.join_queue(conn, 1, sid, lab_numbers=[1], planned_minutes=20)
    queues.join_queue(conn, 2, sid, lab_numbers=[2], planned_minutes=15)
    expected = {'people_ahead': 1, 'minutes': 20, 'live': False}
    cards = await (await client.get('/api/miniapp/bootstrap', headers=headers(2))).json()
    detail = await (await client.get(f'/api/miniapp/queues/{sid}', headers=headers(2))).json()
    assert next(q for q in cards['queues'] if q['id'] == sid)['wait'] == detail['wait'] == expected
    assert [row['wait_minutes'] for row in detail['entries']] == [0, 20]
    assert (await client.get('/app/lovable.css')).status == 200


def test_live_forecast_uses_call_order_and_withholds_unknown_minutes():
    from queue_bot.mini_app.payloads import wait_forecasts

    first = {'id': 1, 'user_id': 1, 'planned_minutes': 20}
    unknown = {'id': 2, 'user_id': 2, 'planned_minutes': None}
    deferred = {'id': 3, 'user_id': 3, 'planned_minutes': 30}
    rows = [first, unknown, deferred, {'id': 4, 'user_id': None, 'planned_minutes': 95}]
    lesson = {'collecting': False, 'ready_ids': [2, 1]}
    wait, positions = wait_forecasts(rows, lesson, first)
    assert wait == {'people_ahead': 1, 'minutes': None, 'live': True}
    assert positions[2]['minutes'] == 0 and 3 not in positions and 4 not in positions
    assert wait_forecasts(rows, lesson, deferred)[0] is None
    assert wait_forecasts(rows, {**lesson, 'collecting': True}, first) == (None, {})



@pytest.mark.asyncio
async def test_schedule_exposes_confirmed_empty_result_only_on_its_date(client, conn):
    from queue_bot.services.channel_import import set_state
    set_state(conn, 'channel_draft:replacements_xpk:828', dict(date='2026-11-09', replacements=[], status='confirmed'))
    result = await (await client.get('/api/miniapp/schedule?date=2026-11-09', headers=headers())).json()
    assert result['replacement_status'] == 'У групи ПІ-231 замін немає. 📅 09.11.2026'
    other = await (await client.get('/api/miniapp/schedule?date=2026-11-10', headers=headers())).json()
    assert other['replacement_status'] is None


@pytest.mark.asyncio
async def test_queue_list_and_detail_include_only_public_pair_plan_fields(client, conn, monkeypatch):
    from queue_bot.services import schedule
    from queue_bot.services.lesson_scheduler import subject_name

    lesson = queues.create_session(conn, 100, 1, 1)
    consultation = queues.create_session(conn, 100, 1, 1, queue_type='consultation')
    expected = {'remaining': 2, 'finish_date': '2026-12-03'}
    monkeypatch.setattr(schedule, 'get_remaining_pairs', lambda conn: {
        subject_name('Програмування'): {**expected, 'base_count': 3, 'saved_at': 123},
    })

    bootstrap = await (await client.get('/api/miniapp/bootstrap', headers=headers())).json()
    by_id = {item['id']: item['pair_plan'] for item in bootstrap['queues']}
    assert by_id == {lesson: expected, consultation: None}
    detail = await (await client.get(f'/api/miniapp/queues/{lesson}', headers=headers())).json()
    assert detail['pair_plan'] == expected


@pytest.mark.asyncio
async def test_consultation_can_select_edit_and_mark_labs(client, conn):
    sid = queues.create_session(conn, 100, 1, 1, queue_type='consultation')
    path = f'/api/miniapp/queues/{sid}'
    view = await (await client.get(path, headers=headers())).json()
    assert [lab['number'] for lab in view['labs']][:3] == [1, 2, 3]
    assert (await client.post(path + '/join', headers=headers(), json={'labs': [1, 2], 'minutes': 81})).status == 400
    assert (await client.post(path + '/join', headers=headers(), json={'labs': [1, 2], 'minutes': 30})).status == 200

    entry = (await (await client.get(path, headers=headers())).json())['entries'][0]
    assert (entry['labs'], entry['planned_minutes']) == ([1, 2], 30)
    reference = {'entry_id': entry['id'], 'revision': entry['entry_revision']}
    assert (await client.post(path + '/edit', headers=headers(),
                              json={**reference, 'labs': [2, 3], 'minutes': 35})).status == 200

    entry = (await (await client.get(path, headers=headers())).json())['entries'][0]
    reference = {'entry_id': entry['id'], 'revision': entry['entry_revision']}
    assert (await client.post(path + '/complete', headers=headers(), json={**reference, 'labs': [2]})).status == 200
    entry = (await (await client.get(path, headers=headers())).json())['entries'][0]
    assert entry['labs'] == [3] and entry['passed_labs'] == [2] and entry['position'] == 1
