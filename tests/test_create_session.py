import io
import os
import sys
import site
import subprocess
from types import SimpleNamespace

import pytest
from telethon.sessions import StringSession

pjt_home_path = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))

site.addsitedir(pjt_home_path)

from src import create_session  # noqa: E402
from src.telegram_session import TelegramConfig, TelegramSetupError  # noqa: E402

# 단위테스트 실행 커멘드 (텔레그램 접속 없음)
# pytest -vs tests/test_create_session.py

WRAPPER = os.path.join(pjt_home_path, 'scripts', 'create_session.sh')

# 셸 스크립트 테스트용 환경 변수: API ID 가 숫자가 아니어서 설정을 읽는 단계에서 반드시 멈춥니다.
# 다른 검사가 잘못되더라도 텔레그램 로그인(계정으로 인증 코드 발송)까지 가지 않게 하기 위한 안전장치입니다.
SAFE_ENV = {**os.environ, 'TELE_API_ID': 'not-a-number', 'TELE_API_HASH': 'x'}

CONFIG = TelegramConfig(api_id=1, api_hash='hash', phone='+821000000000')


class TtyStringIO(io.StringIO):
    def isatty(self):
        return True


class FakeLoginClient:
    """로그인 대역: start() 는 Telethon 처럼 인증 코드를 묻고, 성공 문구를 표준 출력에 찍습니다."""
    instances = []

    def __init__(self, session, api_id, api_hash, **kwargs):
        self.session_arg = session
        self.kwargs = kwargs
        self.session = SimpleNamespace(save=lambda: 'NEW-SESSION-STRING')
        self.code = None
        self.disconnected = False
        self.logged_out = False
        FakeLoginClient.instances.append(self)

    def start(self, phone=None, code_callback=None, password=None):
        self.phone = phone
        self.code = code_callback()
        print('Signed in successfully as 테스트; remember to not break the ToS')
        return self

    def disconnect(self):
        self.disconnected = True

    def log_out(self):
        self.logged_out = True


@pytest.fixture
def login(mocker, monkeypatch):
    FakeLoginClient.instances = []
    monkeypatch.setattr(sys, 'stdin', io.StringIO('12345\n'))
    load = mocker.patch.object(create_session, 'load_config', return_value=CONFIG)
    return load


def test_refuses_when_stdout_is_terminal(login, capsys):
    out = TtyStringIO()

    assert create_session.main(env={}, stdout=out, client_factory=FakeLoginClient) == 1

    assert out.getvalue() == ''
    assert FakeLoginClient.instances == []
    assert 'gcloud secrets versions add telegram-session' in capsys.readouterr().err


def test_outputs_only_session_string(login, capsys):
    out = io.StringIO()

    assert create_session.main(env={}, stdout=out, client_factory=FakeLoginClient) == 0

    assert out.getvalue() == 'NEW-SESSION-STRING'   # 줄바꿈도, Telethon 의 성공 문구도 섞이지 않음
    err = capsys.readouterr().err
    assert '인증 코드를 입력하세요' in err and 'Signed in successfully' in err


def test_logs_in_as_new_batch_device_and_only_disconnects(login):
    create_session.main(env={}, stdout=io.StringIO(), client_factory=FakeLoginClient)

    client = FakeLoginClient.instances[0]
    assert isinstance(client.session_arg, StringSession)
    assert client.kwargs['device_model'] == 'tech-news-telegram-cloudrun'
    assert client.phone == '+821000000000' and client.code == '12345'
    assert client.disconnected and not client.logged_out   # 로그아웃하면 세션이 무효가 됨


def test_ignores_existing_session_string_env(login):
    create_session.main(env={'TELE_SESSION': 'OLD', 'TELE_API_ID': '1'}, stdout=io.StringIO(),
                        client_factory=FakeLoginClient)

    env = login.call_args.kwargs['env']
    assert 'TELE_SESSION' not in env and env['TELE_API_ID'] == '1'


def test_config_error_exits_1(login, capsys):
    login.side_effect = TelegramSetupError("설정 파일이 없습니다.")

    assert create_session.main(env={}, stdout=io.StringIO(), client_factory=FakeLoginClient) == 1

    assert FakeLoginClient.instances == []


def test_unknown_argument_is_rejected(login):
    with pytest.raises(SystemExit):
        create_session.main(['--unknown'], env={}, stdout=io.StringIO(), client_factory=FakeLoginClient)

    assert FakeLoginClient.instances == []


# --- scripts/create_session.sh (실제 실행) ---

def run_wrapper(*args, **kwargs):
    return subprocess.run(['bash', WRAPPER, *args], env=SAFE_ENV, cwd=os.path.dirname(__file__),
                          capture_output=True, text=True, timeout=60, **kwargs)


def test_wrapper_help_runs_module_from_any_directory():
    result = run_wrapper('--help')

    assert result.returncode == 0
    assert result.stdout.startswith('usage: scripts/create_session.sh')


def test_wrapper_writes_nothing_but_session_to_stdout():
    """설정 오류로 멈출 때 표준 출력이 비어 있어야 합니다. (셸 스크립트의 안내 문구가 비밀 값에 섞이지 않음)"""
    result = run_wrapper(stdin=subprocess.DEVNULL)

    assert result.returncode == 1
    assert result.stdout == ''
    # 오류 문구는 config.json 이 있으면 API ID 형식 오류, 없으면(컨테이너·Cloud Build) 설정 파일 없음 오류입니다.
    assert result.stderr.startswith('❌') and 'Traceback' not in result.stderr


def test_wrapper_refuses_terminal_stdout():
    pty = pytest.importorskip('pty')
    master, slave = pty.openpty()
    try:
        result = subprocess.run(['bash', WRAPPER], env=SAFE_ENV, stdin=subprocess.DEVNULL, stdout=slave,
                                stderr=subprocess.PIPE, text=True, timeout=60)
    finally:
        os.close(slave)
        os.close(master)

    assert result.returncode == 1
    assert '표준 출력이 터미널' in result.stderr
