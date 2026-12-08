"""
텔레그램 접속 설정을 읽고 클라이언트를 만들어 연결합니다.

접속 방식은 두 가지입니다. (doc/DEV_PLAN_CLOUD_RUN_BATCH_20261208.md)

- 수동 실행(서버): config.json 의 API 정보와 세션 파일(my_session.session)을 씁니다.
  세션이 인증돼 있지 않으면 터미널에서 인증 코드를 입력받습니다(기존 동작).
- 배치 실행(Cloud Run): 환경 변수 TELE_SESSION 의 세션 문자열을 씁니다.
  입력을 기다리지 않고, 인증되지 않은 세션이면 바로 오류를 냅니다.

API ID 와 API 해시는 환경 변수(TELE_API_ID, TELE_API_HASH)가 있으면 그 값을, 없으면 config.json 값을 씁니다.
세션 문자열은 계정 전체에 접근할 수 있는 값이므로 로그나 오류 메시지에 넣지 않습니다.
"""
import os
import json
from dataclasses import dataclass, field

from telethon.sync import TelegramClient
from telethon.sessions import StringSession

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))

DEFAULT_CONFIG_PATH = os.path.join(PROJECT_DIR, 'config.json')
# 세션 파일 경로 (Telethon 이 .session 을 붙입니다). 프로젝트 루트에서 실행하던 기존 경로와 같습니다.
DEFAULT_SESSION_PATH = os.path.join(PROJECT_DIR, 'my_session')

ENV_API_ID = 'TELE_API_ID'
ENV_API_HASH = 'TELE_API_HASH'
ENV_SESSION = 'TELE_SESSION'

# 배치 전용 세션의 기기 이름: 텔레그램 앱의 기기 목록에서 이 이름으로 구분합니다.
BATCH_DEVICE_MODEL = 'tech-news-telegram-cloudrun'


class TelegramSetupError(Exception):
    """설정 누락이나 인증되지 않은 세션처럼 수집을 시작할 수 없는 오류"""


@dataclass(frozen=True)
class TelegramConfig:
    """텔레그램 접속 설정. 비밀 값은 repr 에 나오지 않습니다."""
    api_id: int
    api_hash: str = field(repr=False)
    session_string: str = field(default=None, repr=False)
    phone: str = field(default=None, repr=False)

    @property
    def uses_session_string(self) -> bool:
        return bool(self.session_string)


def _read_config_file(config_path: str) -> dict:
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)
    except FileNotFoundError:
        raise TelegramSetupError(
            f"설정 파일 '{config_path}' 이 없습니다. config.json 을 만들거나 "
            f"환경 변수 {ENV_API_ID}, {ENV_API_HASH}, {ENV_SESSION} 을 지정해주세요.") from None
    except json.JSONDecodeError as e:
        raise TelegramSetupError(f"설정 파일 '{config_path}' 을 읽을 수 없습니다: {e}") from None
    if not isinstance(config, dict):
        raise TelegramSetupError(f"설정 파일 '{config_path}' 의 형식이 잘못되었습니다.")
    return config


def load_config(env=None, config_path: str = DEFAULT_CONFIG_PATH) -> TelegramConfig:
    """
    환경 변수와 config.json 에서 접속 설정을 읽습니다.

    - API ID, API 해시: 환경 변수가 있으면 그 값, 없으면 config.json 의 tele_api_id, tele_api_hash
    - 세션: TELE_SESSION 이 있으면 세션 문자열(전화번호 불필요), 없으면 세션 파일 + config.json 의 tele_pn
    config.json 은 필요한 값이 환경 변수에 없을 때만 읽습니다.

    :param env: 환경 변수 매핑 (기본값: os.environ)
    :raises TelegramSetupError: 필요한 값이 어디에도 없거나 형식이 잘못된 경우
    """
    env = os.environ if env is None else env
    file_config = None

    def from_env(name):
        value = (env.get(name) or '').strip()
        return value or None

    def from_file(key):
        nonlocal file_config
        if file_config is None:
            file_config = _read_config_file(config_path)
        value = str(file_config.get(key) or '').strip()
        if not value:
            raise TelegramSetupError(f"설정 파일 '{config_path}' 에 필요한 키('{key}')가 없습니다.")
        return value

    session_string = from_env(ENV_SESSION)
    api_id = from_env(ENV_API_ID) or from_file('tele_api_id')
    api_hash = from_env(ENV_API_HASH) or from_file('tele_api_hash')
    phone = None if session_string else from_file('tele_pn')

    try:
        api_id = int(api_id)
    except ValueError:
        raise TelegramSetupError("API ID 는 숫자여야 합니다.") from None

    return TelegramConfig(api_id=api_id, api_hash=api_hash, session_string=session_string, phone=phone)


def create_client(config: TelegramConfig, session_path: str = DEFAULT_SESSION_PATH) -> TelegramClient:
    """
    설정에 맞는 클라이언트를 만듭니다. (아직 연결하지 않습니다)

    세션 문자열이면 배치 전용 기기 이름을 쓰고, 아니면 세션 파일을 씁니다.
    """
    if config.uses_session_string:
        try:
            session = StringSession(config.session_string)
        except Exception as e:
            # 세션 문자열 자체는 메시지에 넣지 않습니다.
            raise TelegramSetupError(
                f"세션 문자열({ENV_SESSION})을 읽을 수 없습니다 ({type(e).__name__}).") from None
        return TelegramClient(session, config.api_id, config.api_hash, device_model=BATCH_DEVICE_MODEL)
    return TelegramClient(session_path, config.api_id, config.api_hash)


def connect_client(client: TelegramClient, config: TelegramConfig) -> None:
    """
    클라이언트를 연결하고 로그인 상태를 확인합니다.

    세션 문자열이면 인증 코드를 기다리지 않습니다. 인증되지 않은 세션이면 TelegramSetupError 를 냅니다.
    세션 파일이면 기존처럼 start() 로 시작합니다(처음 실행 시 터미널에서 인증 코드 입력).
    """
    if config.uses_session_string:
        client.connect()
        if not client.is_user_authorized():
            raise TelegramSetupError(
                "세션 문자열이 인증되지 않았습니다(만료되었거나 로그아웃됨). "
                "scripts/create_session.sh 로 세션을 다시 만들어 비밀에 넣어주세요.")
    else:
        client.start(phone=config.phone)
