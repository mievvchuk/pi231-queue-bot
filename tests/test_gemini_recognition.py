import json
from contextlib import asynccontextmanager

import pytest

from queue_bot import config
from queue_bot.services import recognition
from queue_bot.services.errors import UnreadableTable


@pytest.mark.asyncio
async def test_gemini_reads_both_pages_and_matches_pi231(monkeypatch):
    pages = iter([
        {'dateText': '09 грудня 2026 р.\nСереда', 'confidence': 0.95, 'tableReadable': True,
         'rows': [['ПІ-251', '1-2', '', 'Лінійна алгебра', '', '125']]},
        {'date': None, 'confidence': 0.95, 'tableReadable': True, 'rows': [
            ['КІ-231,233 ПІ-231,232', '5-6', '', 'Психологічна підготовка', 'Галицька', '138'],
            ['КІ-231,233', '7-8', '', 'Осн. нац. спротиву', 'Овчарук', '111'],
            ['ПІ-231,232', '', '', '', '', ''],
            ['КІ-231,233 ПІ-231,232', '9-10', '', 'Військова топографія', 'Масіцев', '111'],
        ]},
    ])
    requests = []

    @asynccontextmanager
    async def post(self, url, *, json, headers, timeout):
        assert url == 'https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent'
        assert headers == {'x-goog-api-key': 'test-google-key'}
        requests.append(json)
        yield GeminiResponse(next(pages))

    monkeypatch.setattr(config, 'RECOGNITION_PROVIDER', 'gemini')
    monkeypatch.setattr(config, 'GEMINI_API_KEY', 'test-google-key', raising=False)
    monkeypatch.setattr(config, 'RECOGNITION_API_KEY', 'nvapi-unused')
    monkeypatch.setattr(recognition.aiohttp.ClientSession, 'post', post)
    parsed = await recognition._ask_ai([b'jpeg-first', b'jpeg-second'], 'ПІ-231', '2026-12-10', True)
    review = recognition._parse_result(parsed, 'ПІ-231', '2026-12-10', True, {})

    assert len(requests) == 2
    assert requests[0]['contents'][0]['parts'][1]['inlineData'] == {
        'mimeType': 'image/jpeg', 'data': 'anBlZy1maXJzdA==',
    }
    assert requests[1]['contents'][0]['parts'][1]['inlineData']['data'] == 'anBlZy1zZWNvbmQ='
    assert requests[0]['generationConfig']['responseMimeType'] == 'application/json'
    assert review['date'] == '2026-12-09'
    assert [(row['lesson_number'], row['room']) for row in review['replacements']] == [(3, '138'), (4, '111'), (5, '111')]


class GeminiResponse:
    status = 200

    def __init__(self, data, reason='STOP'):
        self.data = data
        self.reason = reason

    async def json(self):
        return {'candidates': [{'finishReason': self.reason, 'content': {'parts': [
            {'thought': True, 'text': 'Reasoning is excluded from JSON.'},
            {'text': json.dumps(self.data)},
        ]}}]}


@pytest.mark.asyncio
async def test_gemini_rejects_truncated_output(monkeypatch):
    @asynccontextmanager
    async def post(self, *args, **kwargs):
        yield GeminiResponse({'rows': []}, 'MAX_TOKENS')

    monkeypatch.setattr(recognition.aiohttp.ClientSession, 'post', post)
    with pytest.raises(UnreadableTable):
        await recognition._request_gemini('test-google-key', 'Read the table', [b'jpeg'], 4096)
