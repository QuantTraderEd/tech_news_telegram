import io
import os
import site
import socket
import logging
import urllib.error

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import tme_photo  # noqa: E402

# 단위테스트 실행 커멘드 (네트워크 접속 없음)
# pytest -vs tests/test_tme_photo.py

FIXTURE_DIR = os.path.join(src_path, 'fixtures')

ALBUM_IDS = [27423, 27424, 27425, 27426, 27427, 27428]
ALBUM_URL_TAILS = [  # 2026-12-06 수집한 27423 앨범 페이지의 이미지 주소 끝부분 (메시지 ID 순)
    '1yH6uedw.jpg', 'llfNnp_g.jpg', 'PIDs_ILw.jpg', 'l4gnJ3Cw.jpg', 'P89cr1gg.jpg', 'SHfIxo_A.jpg',
]


def read_fixture(name):
    with open(os.path.join(FIXTURE_DIR, name), encoding='utf-8') as f:
        return f.read()


class FakeResponse(io.BytesIO):
    """urlopen 이 돌려주는 응답 객체 대역 (with 문 지원)"""


def fake_urlopen_factory(results):
    """
    호출마다 results 의 다음 값을 돌려주는 urlopen 대역을 만듭니다.
    값이 예외 인스턴스면 발생시키고, 문자열이면 그 HTML 을 응답 본문으로 돌려줍니다.
    """
    calls = []
    remaining = list(results)

    def fake_urlopen(url, timeout=None):
        calls.append((url, timeout))
        result = remaining.pop(0)
        if isinstance(result, Exception):
            raise result
        return FakeResponse(result.encode('utf-8'))

    return fake_urlopen, calls


@pytest.fixture
def sleeps():
    """sleep 대역: 실제로 쉬지 않고 대기 시간만 기록합니다."""
    recorded = []
    return recorded


# --- parse_photo_urls ---

def test_parse_album_returns_all_photos_in_message_order():
    pairs = tme_photo.parse_photo_urls(read_fixture('tme_embed_album.html'))

    assert [message_id for message_id, _ in pairs] == ALBUM_IDS
    for (_, url), tail in zip(pairs, ALBUM_URL_TAILS):
        assert url.startswith('https://cdn5.telesco.pe/file/')
        assert url.endswith(tail)


def test_parse_single_photo_with_href_before_style():
    pairs = tme_photo.parse_photo_urls(read_fixture('tme_embed_single_photo.html'))

    assert len(pairs) == 1
    message_id, url = pairs[0]
    assert message_id == 55376  # href 에 ?single 이 없는 형태
    assert url.startswith('https://cdn5.telesco.pe/file/urqpYAQDAgSxOef5')
    assert url.endswith('.jpg')


def test_parse_ignores_link_preview_image():
    assert tme_photo.parse_photo_urls(read_fixture('tme_embed_link_preview.html')) == []


@pytest.mark.parametrize('page_html', ['', None, '<html><body>no photos</body></html>'])
def test_parse_empty_or_photo_less_page(page_html):
    assert tme_photo.parse_photo_urls(page_html) == []


def test_parse_unescapes_html_entities_and_keeps_block_without_href():
    page_html = ('<a class="tgme_widget_message_photo_wrap" '
                 "style=\"background-image:url('https://cdn5.telesco.pe/file/a&amp;b.jpg')\"></a>")

    assert tme_photo.parse_photo_urls(page_html) == [(None, 'https://cdn5.telesco.pe/file/a&b.jpg')]


def test_parse_skips_non_https_url():
    page_html = ('<a class="tgme_widget_message_photo_wrap" href="https://t.me/ch/1" '
                 "style=\"background-image:url('data:image/png;base64,AAAA')\"></a>")

    assert tme_photo.parse_photo_urls(page_html) == []


# --- select_photo_urls ---

def test_select_keeps_only_requested_ids_sorted():
    pairs = [(3, 'u3'), (1, 'u1'), (2, 'u2'), (9, 'u9')]

    assert tme_photo.select_photo_urls(pairs, [2, 1, 3], page_message_id=1) == ['u1', 'u2', 'u3']


def test_select_uses_page_id_for_single_block_without_href():
    assert tme_photo.select_photo_urls([(None, 'u')], [7], page_message_id=7) == ['u']


def test_select_drops_unknown_ids_when_several_blocks():
    pairs = [(None, 'a'), (None, 'b')]

    assert tme_photo.select_photo_urls(pairs, [7], page_message_id=7) == []


def test_select_keeps_first_url_for_duplicate_id():
    assert tme_photo.select_photo_urls([(1, 'first'), (1, 'second')], [1], page_message_id=1) == ['first']


# --- fetch_photo_urls ---

def test_fetch_album_success(sleeps):
    fake_urlopen, calls = fake_urlopen_factory([read_fixture('tme_embed_album.html')])

    urls = tme_photo.fetch_photo_urls('aethersemiconductor', 27423, ALBUM_IDS,
                                      urlopen=fake_urlopen, sleep=sleeps.append)

    assert [u[-12:] for u in urls] == ALBUM_URL_TAILS
    assert calls == [('https://t.me/aethersemiconductor/27423?embed=1&mode=tme', tme_photo.REQUEST_TIMEOUT)]
    assert sleeps == [tme_photo.REQUEST_INTERVAL]  # 요청 1회 뒤 간격 대기만


def test_fetch_defaults_to_requested_message_only(sleeps):
    fake_urlopen, _ = fake_urlopen_factory([read_fixture('tme_embed_album.html')])

    urls = tme_photo.fetch_photo_urls('aethersemiconductor', 27425, urlopen=fake_urlopen, sleep=sleeps.append)

    assert len(urls) == 1
    assert urls[0].endswith('PIDs_ILw.jpg')


def test_fetch_retries_once_then_succeeds(sleeps, caplog):
    caplog.set_level(logging.INFO)
    fake_urlopen, calls = fake_urlopen_factory([
        urllib.error.URLError('temporary failure'),
        read_fixture('tme_embed_single_photo.html'),
    ])

    urls = tme_photo.fetch_photo_urls('bumgore', 55376, urlopen=fake_urlopen, sleep=sleeps.append)

    assert len(urls) == 1
    assert len(calls) == 2
    assert sleeps == [tme_photo.RETRY_WAIT, tme_photo.REQUEST_INTERVAL]
    assert '재시도' in caplog.text
    assert '실패(재시도 포함)' not in caplog.text


@pytest.mark.parametrize('error', [
    urllib.error.HTTPError('https://t.me/x', 502, 'Bad Gateway', None, None),
    socket.timeout('timed out'),
    ConnectionResetError('reset'),
])
def test_fetch_returns_empty_after_two_failures(error, sleeps, caplog):
    fake_urlopen, calls = fake_urlopen_factory([error, error])

    urls = tme_photo.fetch_photo_urls('bumgore', 55376, urlopen=fake_urlopen, sleep=sleeps.append)

    assert urls == []
    assert len(calls) == 2
    assert sleeps == [tme_photo.RETRY_WAIT, tme_photo.REQUEST_INTERVAL]
    assert '사진 주소 수집 실패(재시도 포함)' in caplog.text


def test_fetch_warns_when_fewer_photos_than_expected(sleeps, caplog):
    # 55377 은 기본 페이지에도, 사진 한 장 페이지에도 없음
    fake_urlopen, calls = fake_urlopen_factory([read_fixture('tme_embed_single_photo.html'),
                                                read_fixture('tme_embed_link_preview.html')])

    urls = tme_photo.fetch_photo_urls('bumgore', 55376, [55376, 55377], urlopen=fake_urlopen, sleep=sleeps.append)

    assert len(urls) == 1
    assert calls[1][0] == 'https://t.me/bumgore/55377?embed=1&mode=tme&single=1'
    assert '사진 주소 일부만 수집' in caplog.text
    assert '1/2장' in caplog.text


def test_fetch_photo_less_page_returns_empty_with_warning(sleeps, caplog):
    fake_urlopen, calls = fake_urlopen_factory([read_fixture('tme_embed_link_preview.html'),
                                                read_fixture('tme_embed_link_preview.html')])

    urls = tme_photo.fetch_photo_urls('aethersemiconductor', 27421, urlopen=fake_urlopen, sleep=sleeps.append)

    assert urls == []
    assert len(calls) == 2  # 기본 페이지 + 사진 한 장 페이지
    assert '0/1장' in caplog.text


# --- 사진 한 장 페이지로 다시 찾기 ---

def test_parse_orphan_album_page_has_no_photo():
    """앨범의 다른 메시지가 지워져 혼자 남은 사진은 기본 페이지에 빈 앨범 틀만 나옵니다."""
    assert tme_photo.parse_photo_urls(read_fixture('tme_embed_orphan_album.html')) == []


def test_fetch_orphan_album_photo_from_single_page(sleeps, caplog):
    fake_urlopen, calls = fake_urlopen_factory([read_fixture('tme_embed_orphan_album.html'),
                                                read_fixture('tme_embed_orphan_single.html')])

    urls = tme_photo.fetch_photo_urls('bumgore', 55327, urlopen=fake_urlopen, sleep=sleeps.append)

    assert len(urls) == 1 and urls[0].startswith('https://cdn5.telesco.pe/file/')
    assert [c[0] for c in calls] == ['https://t.me/bumgore/55327?embed=1&mode=tme',
                                     'https://t.me/bumgore/55327?embed=1&mode=tme&single=1']
    assert sleeps == [tme_photo.REQUEST_INTERVAL, tme_photo.REQUEST_INTERVAL]
    assert '일부만 수집' not in caplog.text


def test_fetch_album_complete_makes_no_extra_request(sleeps):
    fake_urlopen, calls = fake_urlopen_factory([read_fixture('tme_embed_album.html')])

    tme_photo.fetch_photo_urls('aethersemiconductor', 27423, ALBUM_IDS, urlopen=fake_urlopen, sleep=sleeps.append)

    assert len(calls) == 1


def test_fetch_retries_only_missing_album_photos(sleeps):
    """앨범 6장 중 5장만 기본 페이지에 있으면, 빠진 1장만 사진 한 장 페이지로 요청합니다."""
    page = read_fixture('tme_embed_album.html')
    blocks = page.split('</a>')
    page_without_27425 = '</a>'.join(b for b in blocks if '/27425?single' not in b)
    single_27425 = [b for b in blocks if '/27425?single' in b][0] + '</a>'
    fake_urlopen, calls = fake_urlopen_factory([page_without_27425, single_27425])

    urls = tme_photo.fetch_photo_urls('aethersemiconductor', 27423, ALBUM_IDS,
                                      urlopen=fake_urlopen, sleep=sleeps.append)

    assert [u[-12:] for u in urls] == ALBUM_URL_TAILS
    assert calls[1][0] == 'https://t.me/aethersemiconductor/27425?embed=1&mode=tme&single=1'


def test_fetch_single_page_failure_keeps_found_photos(sleeps, caplog):
    page = read_fixture('tme_embed_album.html')
    page_without_27425 = '</a>'.join(b for b in page.split('</a>') if '/27425?single' not in b)
    error = urllib.error.URLError('down')
    fake_urlopen, calls = fake_urlopen_factory([page_without_27425, error, error])

    urls = tme_photo.fetch_photo_urls('aethersemiconductor', 27423, ALBUM_IDS,
                                      urlopen=fake_urlopen, sleep=sleeps.append)

    assert len(urls) == 5
    assert len(calls) == 3
    assert '5/6장' in caplog.text
