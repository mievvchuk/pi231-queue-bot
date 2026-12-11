import json
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import default
from io import BytesIO

import pytest
from PIL import Image

from queue_bot import config
from queue_bot.services import recognition
from queue_bot.services.errors import UnreadableTable


# Transcribed from the public two-photo table in replacements_xpk/899.
HEADER = (
    '<x_0.20><y_0.01>**Заміни в розкладі 09 грудня 2026 р.**<class_Section-header>\n'
    '<x_0.20><y_0.03>Середа – знаменник<class_Text>\n'
)
PAGE_ONE = HEADER + r'''
\begin{tabular}{llllll}
Група & № & Кого замінили & Предмет & Викладач & Ауд. \\
\multicolumn{6}{c}{Черговий викладач: Матіяш Т.О.} \\
ПІ-251 & 1-2 & & Лінійна алгебра & Студинська & 125 \\
\end{tabular}<class_Table>
'''
PAGE_TWO = r'''
\begin{tabular}{llllll}
АТ-242 & 8:30 & & Охорона праці в галузі екзамен & Громик & 237а \\
КІ-231,233 \newline ПІ-231,232 & 5-6 & & Психологічна підготовка & Галіцька & 138 \\
КІ-231,233 & 7-8 & & Осн. нац. спротиву & Овчарук & 111 \\
ПІ-231,232 & & & & & \\
КІ-231,233 \newline ПІ-231,232 & 9-10 & & Військова топографія, навігація & Масічев & 111 \\
ПІ-232 & 8:30 & & Філософія екзамен & Багас & \\
\end{tabular}<class_Table>
'''


@pytest.mark.asyncio
async def test_parse_model_reads_both_pages_and_filters_group(monkeypatch):
    calls = []

    async def request(session, image, api_key):
        calls.append((image, api_key))
        return PAGE_ONE if image == b'first' else PAGE_TWO

    monkeypatch.setattr(config, 'NVIDIA_MODEL', 'nvidia/nemotron-3.5-parse')
    monkeypatch.setattr(config, 'RECOGNITION_API_KEY', 'nvapi-test')
    monkeypatch.setattr(recognition, 'request_parse_page', request)
    result = await recognition._ask_ai([b'first', b'second'], 'ПІ-231', '2026-12-12', True)
    review = recognition._parse_result(result, 'ПІ-231', '2026-12-12', True, {})

    assert calls == [(b'first', 'nvapi-test'), (b'second', 'nvapi-test')]
    assert review['date'] == '2026-12-09'
    assert result['headerWeekType'] == 'denominator'
    assert [(row['lesson_number'], row['new_subject'], row['room']) for row in review['replacements']] == [
        (3, 'Психологічна підготовка', '138'),
        (4, 'Осн. нац. спротиву', '111'),
        (5, 'Військова топографія, навігація', '111'),
    ]


@pytest.mark.parametrize('page', [HEADER, PAGE_TWO.replace(' & 138', '')])
def test_unreadable_page_does_not_become_an_empty_schedule(page):
    with pytest.raises(UnreadableTable):
        recognition.parse_nemotron_page(page)


@pytest.mark.asyncio
@pytest.mark.parametrize('finish_reason', ['stop', 'length'])
async def test_parse_multipart_contract(finish_reason, monkeypatch):
    class Response:
        status = 200

        async def json(self):
            return {'content': PAGE_ONE, 'finish_reason': finish_reason}

    class Session:
        @asynccontextmanager
        async def post(self, url, *, data, headers):
            assert url == 'https://ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-parse/parse'
            assert headers == {'Authorization': 'Bearer nvapi-test', 'Accept': 'application/json'}
            multipart, sink = data(), BytesIO()

            class Writer:
                async def write(self, chunk):
                    sink.write(chunk)

            await multipart.write(Writer())
            message = BytesParser(policy=default).parsebytes(
                f'Content-Type: {multipart.content_type}\r\n\r\n'.encode() + sink.getvalue())
            document, options = message.iter_parts()
            assert document.get_content_type() == 'image/png'
            assert document.get_param('name', header='content-disposition') == 'document'
            assert document.get_payload(decode=True).startswith(b'\x89PNG\r\n\x1a\n')
            assert options.get_content_type() == 'application/json'
            assert options.get_param('name', header='content-disposition') == 'options'
            assert json.loads(options.get_payload(decode=True)) == {'decoding': {'max_output_tokens': 4096}}
            yield Response()

    monkeypatch.setattr(config, 'RECOGNITION_MAX_TOKENS', 4096)
    image = BytesIO()
    Image.new('RGB', (2000, 10)).save(image, 'PNG')
    if finish_reason == 'length':
        with pytest.raises(UnreadableTable):
            await recognition.request_parse_page(Session(), image.getvalue(), 'nvapi-test')
    else:
        assert await recognition.request_parse_page(Session(), image.getvalue(), 'nvapi-test') == PAGE_ONE
