import os
import site

from telethon.tl import types as t

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src import rich_message  # noqa: E402

# 단위테스트 실행 커멘드 (텔레그램 접속 없음)
# pytest -vs tests/test_rich_message.py
#
# 대역 대신 Telethon 의 실제 타입으로 장문 글(rich_message)을 만듭니다.
# 구조는 2026-12-15 에 API 로 조회한 실제 글 145건(aethersemiconductor 27704 등)에서 확인한 형태를 따릅니다.


def plain(text):
    return t.TextPlain(text=text)


def empty_caption():
    return t.PageCaption(text=t.TextEmpty(), credit=t.TextEmpty())


def photo_block(photo_id, caption=None):
    return t.PageBlockPhoto(photo_id=photo_id, caption=caption or empty_caption())


def make_photo(photo_id):
    return t.Photo(id=photo_id, access_hash=0, file_reference=b'', date=None, sizes=[], dc_id=5)


def rich(*blocks, photos=0):
    return t.RichMessage(blocks=list(blocks), photos=[make_photo(i) for i in range(photos)], documents=[])


def test_heading_and_paragraphs_are_separated_by_one_blank_line():
    """실제 글은 문단 앞뒤에 줄바꿈이 붙어 오기도 합니다('\\n\\nJP모건은 ...'). 지우고 빈 줄 하나로 띄웁니다."""
    message = rich(
        t.PageBlockHeading1(text=plain('JP모건) 앤트로픽 커버리지 개시\n')),
        t.PageBlockParagraph(text=plain('\n\nJP모건은 비중확대 의견입니다.\n둘째 줄입니다.')),
        t.PageBlockParagraph(text=plain('리스크 요인입니다.\n')),
    )

    assert rich_message.rich_message_text(message) == (
        'JP모건) 앤트로픽 커버리지 개시\n\n'
        'JP모건은 비중확대 의견입니다.\n둘째 줄입니다.\n\n'
        '리스크 요인입니다.'
    )


def test_inline_formatting_keeps_visible_text_only():
    """굵게·밑줄·링크 같은 꾸밈은 버리고 보이는 글자만 남깁니다. 숨은 링크 주소는 넣지 않고, 맞춤 이모지는 대체 글자로 씁니다."""
    message = rich(t.PageBlockParagraph(text=t.TextConcat(texts=[
        t.TextBold(text=plain('HPE')),
        plain(' 실적 '),
        t.TextUrl(text=t.TextBold(text=plain('AMD 3Q26 Rev BEAT 예상')), url='https://badonion.co.kr/board/214',
                  webpage_id=0),
        plain(' '),
        t.TextItalic(text=t.TextUnderline(text=plain('무료 확인'))),
        plain(' '),
        t.TextCustomEmoji(document_id=6302797960656724617, alt='😎'),
        plain(' '),
        t.TextCashtag(text=plain('$NVDA')),
        plain(' '),
        t.TextAutoUrl(text=plain('https://badonion.co.kr/trade/mapping')),
        t.TextEmpty(),
    ])))

    assert rich_message.rich_message_text(message) == (
        'HPE 실적 AMD 3Q26 Rev BEAT 예상 무료 확인 😎 $NVDA https://badonion.co.kr/trade/mapping'
    )


def test_photo_without_caption_adds_nothing_and_caption_is_kept():
    message = rich(
        t.PageBlockParagraph(text=plain('표를 보면')),
        photo_block(1),
        photo_block(2, t.PageCaption(text=t.TextAutoUrl(text=plain('https://badonion.co.kr/twse-revenue')),
                                     credit=t.TextEmpty())),
        t.PageBlockParagraph(text=plain('끝')),
        photos=2,
    )

    assert rich_message.rich_message_text(message) == '표를 보면\n\nhttps://badonion.co.kr/twse-revenue\n\n끝'


def test_unordered_list_puts_each_item_on_its_own_line():
    message = rich(t.PageBlockList(items=[
        t.PageListItemText(text=plain('매출 $115.8B (+103% YoY)')),
        t.PageListItemBlocks(blocks=[photo_block(1)]),  # 설명 없는 사진뿐인 항목은 빠집니다
        t.PageListItemBlocks(blocks=[t.PageBlockParagraph(text=plain('데이터센터 $107.6B'))]),
    ]))

    assert rich_message.rich_message_text(message) == '- 매출 $115.8B (+103% YoY)\n- 데이터센터 $107.6B'


def test_ordered_list_uses_item_number_or_counts_from_start():
    # 항목에 번호(num)가 있으면 그대로 씁니다. (앞 목록에서 이어지는 번호)
    numbered = rich(t.PageBlockOrderedList(items=[
        t.PageListOrderedItemText(text=t.TextConcat(texts=[t.TextBold(text=plain('메모리 업황은 견조')),
                                                           plain('할 것으로 판단.')]), num='2'),
        t.PageListOrderedItemBlocks(blocks=[t.PageBlockParagraph(text=plain('변동성 중립 유지'))], num='3'),
    ]))
    unnumbered = rich(t.PageBlockOrderedList(start=3, items=[
        t.PageListOrderedItemText(text=plain('셋째')),
        t.PageListOrderedItemText(text=plain('넷째')),
    ]))

    assert rich_message.rich_message_text(numbered) == '2. 메모리 업황은 견조할 것으로 판단.\n3. 변동성 중립 유지'
    assert rich_message.rich_message_text(unnumbered) == '3. 셋째\n4. 넷째'


def test_table_rows_become_lines_with_cells_separated_by_bars():
    message = rich(t.PageBlockTable(title=plain('분기 실적'), rows=[
        t.PageTableRow(cells=[t.PageTableCell(text=plain('분기·지표'), header=True), t.PageTableCell(text=plain('3Q26'))]),
        # 빈 칸도 자리를 지켜 열이 밀리지 않습니다
        t.PageTableRow(cells=[t.PageTableCell(text=plain('매출')), t.PageTableCell(text=None),
                              t.PageTableCell(text=plain('$115.8B'))]),
        t.PageTableRow(cells=[t.PageTableCell(text=t.TextEmpty())]),  # 빈 행은 빠집니다
    ]))

    assert rich_message.rich_message_text(message) == '분기 실적\n분기·지표 | 3Q26\n매출 |  | $115.8B'


def test_nested_blocks_are_unfolded_in_order():
    message = rich(
        t.PageBlockDetails(title=plain('대만 월매출'), blocks=[
            t.PageBlockParagraph(text=plain('접힌 문단')),
            photo_block(1),
        ]),
        t.PageBlockBlockquoteBlocks(blocks=[t.PageBlockParagraph(text=plain('“We will pace AI.”'))],
                                    caption=plain('앤트로픽')),
        t.PageBlockBlockquote(text=plain('CAPEX 전망'), caption=t.TextEmpty()),
        t.PageBlockDivider(),
        t.PageBlockFooter(text=plain('각 제품군은 연결 월매출 합계.')),
    )

    assert rich_message.rich_message_text(message) == (
        '대만 월매출\n\n접힌 문단\n\n“We will pace AI.”\n\n앤트로픽\n\nCAPEX 전망\n\n각 제품군은 연결 월매출 합계.'
    )


def test_empty_rich_message_gives_empty_text():
    assert rich_message.rich_message_text(rich()) == ''
    assert rich_message.rich_message_text(rich(photo_block(1), t.PageBlockDivider(), photos=1)) == ''
    assert rich_message.rich_message_text(None) == ''


def test_post_shaped_like_aethersemiconductor_27704():
    """27704 의 블록 순서(제목, 문단, 사진 2, 문단, 사진 2, 문단)를 줄인 글"""
    message = rich(
        t.PageBlockHeading1(text=plain('JP모건) 앤트로픽; 승수 효과')),
        t.PageBlockParagraph(text=plain('\n\nJP모건은 앤트로픽(ANT) 커버리지를 비중확대 의견으로 개시했습니다.')),
        photo_block(11), photo_block(12),
        t.PageBlockParagraph(text=plain('\n\n컴퓨트 효율성이 핵심입니다.')),
        photo_block(13), photo_block(14),
        t.PageBlockParagraph(text=plain('\n\n지배구조도 위험으로 꼽았습니다.')),
        photos=4,
    )

    assert rich_message.rich_message_text(message) == (
        'JP모건) 앤트로픽; 승수 효과\n\n'
        'JP모건은 앤트로픽(ANT) 커버리지를 비중확대 의견으로 개시했습니다.\n\n'
        '컴퓨트 효율성이 핵심입니다.\n\n'
        '지배구조도 위험으로 꼽았습니다.'
    )
