import os
import json
import site

import pytest
from telethon.crypto import AuthKey
from telethon.sessions import StringSession

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import telegram_session as ts  # noqa: E402

# 단위테스트 실행 커멘드 (텔레그램 접속 없음)
# pytest -vs tests/test_telegram_session.py


def make_session_string():
    """임의의 인증 키로 만든 형식상 올바른 세션 문자열 (실제 계정과 무관)"""
    session = StringSession()
    session.set_dc(2, '149.154.167.51', 443)
    session.auth_key = AuthKey(os.urandom(256))
    return session.save()


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'tele_api_id': '12345', 'tele_api_hash': 'file-hash', 'tele_pn': '+821000000000'}))
    return str(path)


# --- load_config ---

def test_env_only_needs_no_config_file(tmp_path):
    env = {'TELE_API_ID': '111', 'TELE_API_HASH': 'env-hash', 'TELE_SESSION': 'SESSION'}

    config = ts.load_config(env=env, config_path=str(tmp_path / 'missing.json'))

    assert config.api_id == 111 and config.api_hash == 'env-hash'
    assert config.session_string == 'SESSION' and config.phone is None
    assert config.uses_session_string


def test_config_file_used_when_env_missing(config_file):
    config = ts.load_config(env={}, config_path=config_file)

    assert config.api_id == 12345 and config.api_hash == 'file-hash'
    assert config.phone == '+821000000000'
    assert not config.uses_session_string


def test_env_overrides_config_file_per_value(config_file):
    config = ts.load_config(env={'TELE_API_HASH': 'env-hash'}, config_path=config_file)

    assert config.api_id == 12345 and config.api_hash == 'env-hash'
    assert config.phone == '+821000000000'   # 세션 문자열이 없으면 세션 파일 + 전화번호


def test_session_string_whitespace_is_stripped(tmp_path):
    """비밀 값 끝에 줄바꿈이 하나만 붙어도 Telethon 이 세션을 읽지 못하므로 앞뒤 공백을 지웁니다."""
    env = {'TELE_API_ID': '1', 'TELE_API_HASH': 'h', 'TELE_SESSION': '  SESSION\n'}

    assert ts.load_config(env=env, config_path=str(tmp_path / 'x')).session_string == 'SESSION'


def test_blank_session_env_falls_back_to_session_file(config_file):
    config = ts.load_config(env={'TELE_SESSION': ' \n'}, config_path=config_file)

    assert not config.uses_session_string and config.phone == '+821000000000'


def test_missing_config_file_without_env_raises(tmp_path):
    with pytest.raises(ts.TelegramSetupError, match='TELE_SESSION'):
        ts.load_config(env={}, config_path=str(tmp_path / 'missing.json'))


def test_missing_key_raises(tmp_path):
    path = tmp_path / 'config.json'
    path.write_text(json.dumps({'tele_api_id': '1', 'tele_api_hash': 'h'}))

    with pytest.raises(ts.TelegramSetupError, match='tele_pn'):
        ts.load_config(env={}, config_path=str(path))


def test_non_numeric_api_id_raises(tmp_path):
    with pytest.raises(ts.TelegramSetupError):
        ts.load_config(env={'TELE_API_ID': 'abc', 'TELE_API_HASH': 'h', 'TELE_SESSION': 'S'},
                       config_path=str(tmp_path / 'x'))


def test_repr_hides_secrets():
    config = ts.TelegramConfig(api_id=1, api_hash='SECRET-HASH', session_string='SECRET-SESSION', phone='SECRET-PN')

    assert 'SECRET' not in repr(config)


# --- create_client ---

@pytest.fixture
def client_calls(mocker):
    calls = []

    def fake_client(session, api_id, api_hash, **kwargs):
        calls.append({'session': session, 'api_id': api_id, 'api_hash': api_hash, **kwargs})
        return object()

    mocker.patch.object(ts, 'TelegramClient', fake_client)
    return calls


def test_create_client_with_session_string_uses_batch_device(client_calls):
    session_string = make_session_string()

    ts.create_client(ts.TelegramConfig(api_id=1, api_hash='h', session_string=session_string))

    call = client_calls[0]
    assert isinstance(call['session'], StringSession)
    assert call['session'].save() == session_string
    assert call['device_model'] == ts.BATCH_DEVICE_MODEL == 'tech-news-telegram-cloudrun'


def test_create_client_with_session_file_uses_project_path(client_calls):
    ts.create_client(ts.TelegramConfig(api_id=1, api_hash='h', phone='pn'))

    call = client_calls[0]
    assert call['session'] == os.path.join(pjt_home_path, 'my_session')
    assert 'device_model' not in call   # 기존 세션 파일의 기기 정보는 바꾸지 않음


def test_create_client_with_broken_session_string_hides_value(client_calls):
    broken = make_session_string() + '\n'   # 줄바꿈이 붙으면 형식 오류

    with pytest.raises(ts.TelegramSetupError) as exc_info:
        ts.create_client(ts.TelegramConfig(api_id=1, api_hash='h', session_string=broken))

    assert broken.strip() not in str(exc_info.value)
    assert exc_info.value.__cause__ is None and exc_info.value.__suppress_context__


# --- connect_client ---

class FakeClient:
    def __init__(self, authorized=True):
        self.authorized = authorized
        self.calls = []

    def connect(self):
        self.calls.append('connect')

    def is_user_authorized(self):
        return self.authorized

    def start(self, phone=None):
        self.calls.append(('start', phone))


def test_connect_with_session_string_checks_authorization_without_start():
    client = FakeClient(authorized=True)

    ts.connect_client(client, ts.TelegramConfig(api_id=1, api_hash='h', session_string='S'))

    assert client.calls == ['connect']


def test_connect_with_unauthorized_session_string_raises_without_start():
    client = FakeClient(authorized=False)

    with pytest.raises(ts.TelegramSetupError, match='create_session'):
        ts.connect_client(client, ts.TelegramConfig(api_id=1, api_hash='h', session_string='S'))

    assert client.calls == ['connect']


def test_connect_with_session_file_uses_start_with_phone():
    client = FakeClient()

    ts.connect_client(client, ts.TelegramConfig(api_id=1, api_hash='h', phone='+82'))

    assert client.calls == [('start', '+82')]
