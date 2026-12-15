"""
텔레그램 장문 글(rich_message)의 블록을 수집 JSON 의 본문(text)으로 풉니다.

텔레그램의 새 장문 글 형식으로 올린 글은 message(본문)와 media(미디어)가 비어 있고, 내용 전체가
rich_message 에 제목·문단·목록·표·사진 블록으로 들어 있습니다. t.me 웹 페이지도 이 형식을 보여 주지 못해
"Please open Telegram to view this post" 만 나옵니다.
(2026-12-15 확인: 본문·미디어가 빈 채로 수집된 145건이 모두 이 형식. aethersemiconductor 27704 등)

변환 규칙
- 블록은 위에서부터 차례로 풀고, 블록 사이는 빈 줄 하나로 띄웁니다. 블록 글 앞뒤의 줄바꿈은 지웁니다.
- 글자 꾸밈(굵게·밑줄·링크 등)은 버리고 보이는 글자만 남깁니다. 숨은 링크 주소는 넣지 않습니다(일반 글과 같음).
  맞춤 이모지는 대체 글자로 씁니다.
- 목록: 항목마다 한 줄. 순서 없는 목록은 '- ', 번호 목록은 '1. ' 을 앞에 붙입니다.
- 표: 제목 다음에 행마다 한 줄, 칸 사이는 ' | ' 입니다. 모든 칸이 빈 행은 뺍니다.
- 사진·동영상 등: 설명(caption)이 있으면 그 글만 남깁니다.
- 접기·인용처럼 블록을 품은 블록은 제목·안쪽 블록·설명 순으로 풉니다.
- 구분선처럼 글이 없는 블록은 건너뜁니다. 위 속성(title, text, blocks, caption)이 없는 블록도 건너뜁니다.

블록 종류는 실제 글 145건에서 확인한 문단·사진·제목(1~3)·목록·번호 목록·접기·표·인용·인용 묶음·꼬리말·구분선을
기준으로 했습니다. 다른 종류도 같은 속성 이름을 쓰면 같은 규칙으로 풀립니다.

Telethon 에 의존하지 않고 클래스 이름과 속성만 읽습니다.
"""

BLOCK_SEPARATOR = "\n\n"
TABLE_CELL_SEPARATOR = " | "

_LIST_BLOCKS = ('PageBlockList', 'PageBlockOrderedList')


def rich_message_text(rich_message) -> str:
    """
    장문 글의 블록을 본문 문자열로 풉니다.

    :param rich_message: Telethon 메시지의 rich_message (RichMessage). None 이면 빈 문자열.
    :return: 본문. 글이 없으면 빈 문자열.
    """
    if rich_message is None:
        return ""
    return BLOCK_SEPARATOR.join(_blocks_paragraphs(getattr(rich_message, 'blocks', None)))


def _blocks_paragraphs(blocks) -> list:
    paragraphs = []
    for block in blocks or []:
        paragraphs.extend(_block_paragraphs(block))
    return paragraphs


def _block_paragraphs(block) -> list:
    """블록 하나를 문단 리스트로 풉니다. 빈 문단은 넣지 않습니다."""
    name = type(block).__name__
    if name in _LIST_BLOCKS:
        pieces = ["\n".join(_list_lines(block))]
    elif name == 'PageBlockTable':
        pieces = ["\n".join([_inline_text(block.title)] + _table_lines(block))]
    else:
        pieces = [_inline_text(getattr(block, 'title', None)),      # 접기 제목
                  _inline_text(getattr(block, 'text', None)),       # 제목·문단·인용·꼬리말
                  *_blocks_paragraphs(getattr(block, 'blocks', None)),  # 접기·인용 묶음의 안쪽 블록
                  _caption_text(getattr(block, 'caption', None))]   # 사진 설명·인용 출처
    return [piece.strip() for piece in pieces if piece and piece.strip()]


def _list_lines(block) -> list:
    ordered = type(block).__name__ == 'PageBlockOrderedList'
    start = getattr(block, 'start', None) or 1
    lines = []
    for index, item in enumerate(block.items or []):
        if getattr(item, 'blocks', None) is not None:
            body = "\n".join(_blocks_paragraphs(item.blocks))
        else:
            body = _inline_text(getattr(item, 'text', None)).strip()
        if not body:
            continue
        marker = f"{getattr(item, 'num', None) or start + index}. " if ordered else "- "
        lines.append(marker + body)
    return lines


def _table_lines(block) -> list:
    lines = []
    for row in block.rows or []:
        cells = [_inline_text(getattr(cell, 'text', None)).strip() for cell in row.cells or []]
        if any(cells):
            lines.append(TABLE_CELL_SEPARATOR.join(cells))
    return lines


def _caption_text(caption) -> str:
    """사진 등의 설명. PageCaption 이면 설명과 출처를, 일반 글이면 그 글을 씁니다."""
    if caption is None:
        return ""
    if type(caption).__name__ == 'PageCaption':
        parts = [_inline_text(caption.text).strip(), _inline_text(caption.credit).strip()]
        return " ".join(part for part in parts if part)
    return _inline_text(caption)


def _inline_text(rich_text) -> str:
    """
    꾸밈이 섞인 글(RichText)에서 보이는 글자만 꺼냅니다.

    - TextPlain·TextWithEntities: text(문자열)
    - TextConcat: texts 를 차례로 잇기
    - 굵게·링크 등 꾸밈: 안쪽 text 를 다시 풀기 (링크 주소는 버림)
    - TextCustomEmoji: alt
    - TextEmpty 등 글이 없는 것: 빈 문자열
    """
    if rich_text is None:
        return ""
    if isinstance(rich_text, str):
        return rich_text
    texts = getattr(rich_text, 'texts', None)
    if texts is not None:
        return "".join(_inline_text(part) for part in texts)
    for attr in ('text', 'alt'):
        value = getattr(rich_text, attr, None)
        if value is not None:
            return _inline_text(value)
    return ""
