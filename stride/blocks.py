"""定长 16 位字块动作交换流。

每个块固定为 2048 个 16 位字（4096 字节），容纳四拍。块头带流身份、步长、
上一块末拍的世界位置；块自带名称字典、每拍行以及该块涉及的输入身份表，
并以 CRC-16 收尾。引擎可按 ``tick // TICKS_PER_BLOCK`` 单独取块解码，核对
这一拍的动作身份、来源帧、事件顺序、候选门和最终采用并消费的输入。

跨块读取与从头读取使用相同的事件身份（动作、来源帧、事件名、同帧同名序号）
与消费序号，因此两侧结论一致。世界位置与单拍增量按块头声明的固定步长量化；
导出与读取都给出误差上界 1/(2×步长)。导出时若世界位置或增量超出带符号
16 位字的范围，会以带拍号的错误定位。
"""
import base64
import hashlib
import math
import struct

from .codec import digest
from .inputs import schedule
from .problems import Problem
from .runner import run

FORMAT = 'stride-loom-blocks/1'
MAGIC = 0x534C              # 'SL'
VERSION = 1
WORDS_PER_BLOCK = 2048
BYTES_PER_BLOCK = WORDS_PER_BLOCK * 2
TICKS_PER_BLOCK = 4
DICTIONARY_ENTRIES = 48
DICTIONARY_WORDS = 18
HEADER_WORDS = 16
ROWS_AT = HEADER_WORDS + DICTIONARY_ENTRIES * DICTIONARY_WORDS
ROW_WORDS = 160
EVENT_SLOTS = 6
GATE_SLOTS = 8
# 每拍输入身份容量：到达、缓冲、过期。输入轨最多 320 项，单拍到达可能远多于
# 四拍；这里按常见输入脚本留出八项，超出时导出以带拍号的错误定位，而不是静默截断。
INPUT_SLOTS = 8
CHECKSUM_WORD = WORDS_PER_BLOCK - 1
SCALES = (8, 4, 2, 1)
NONE = 0xFFFF
INT_MIN, INT_MAX = -32768, 32767

# 拍行内的字偏移。
R_TICK, R_CLIP, R_FRAME, R_AGE, R_DELTA, R_WORLD = 0, 1, 2, 3, 4, 5
R_CROSSED, R_CROSSED_FRAMES = 6, 7
R_EVENTS = 9
EVENT_AT, EVENT_TAG, EVENT_ORDINAL, EVENT_ORDER = 0, 1, 2, 3
R_GATES = 34
W_GATE_EDGE, W_GATE_VERDICT, W_GATE_PRESS, W_GATE_MISSING = 0, 1, 2, 3
R_CONSUMED = 67
C_FLAG, C_ID, C_AT, C_COMMAND, C_SEQ = 0, 1, 2, 3, 4
# 每个输入身份占三字：编号、到达拍、命令名在块字典中的下标。容量常量为每类
# 最多四项，故每类占一个计数字加 4*3 个槽位。
R_ARRIVED, R_ARRIVED_SLOTS = 72, 73
R_PENDING, R_PENDING_SLOTS = 73 + INPUT_SLOTS * 3, 74 + INPUT_SLOTS * 3
R_EXPIRED, R_EXPIRED_SLOTS = (74 + INPUT_SLOTS * 3 + INPUT_SLOTS * 3,
                              75 + INPUT_SLOTS * 3 + INPUT_SLOTS * 3)

CLIP, TAG, EDGE, COMMAND = 1, 2, 3, 4
KIND_NAMES = {CLIP: '动作', TAG: '事件', EDGE: '转场', COMMAND: '命令'}
VERDICTS = {'blocked': 0, 'deferred': 1, 'chosen': 2}
VERDICT_NAMES = {code: name for name, code in VERDICTS.items()}
MISSING = {'command': 1, 'age': 2, 'mark': 4}
MISSING_NAMES = {bit: name for name, bit in MISSING.items()}


def _word(value):
    return value & 0xFFFF


def _signed(word):
    return word - 0x10000 if word & 0x8000 else word


def _quantize(value, scale):
    return math.floor(value * scale + 0.5)


def _error(scale):
    """定点字数与真实单位的最大偏差。"""
    return dict(numerator=1, denominator=2 * scale, bound=1 / (2 * scale))


def _select_scale(rows, base_worlds):
    """选择最细的固定步长，使世界位置、单拍增量和块基位置都写进带符号 16 位字。"""
    values = ([row['world'] for row in rows] + [row['delta'] for row in rows]
              + list(base_worlds))
    for scale in SCALES:
        if all(INT_MIN < _quantize(value, scale) <= INT_MAX for value in values):
            return scale
    scale = SCALES[-1]
    for row in rows:
        for name, value in (('世界', row['world']), ('增量', row['delta'])):
            if not INT_MIN < _quantize(value, scale) <= INT_MAX:
                raise Problem(f'世界位移超出 16 位定点可表示范围：第 {row["tick"]} 拍{name} '
                              f'{value} 在最小步长 1 下仍超出 ±32767')
    raise Problem(f'世界位移超出 16 位定点可表示范围：块基位置超出 ±32767，'
                  f'最小步长 1 下仍无法定位')


def _stream_identity(doc, scene):
    raw = digest(dict(format=FORMAT, document=doc, scene=scene))
    return [int(raw[offset:offset + 4], 16) for offset in range(0, 16, 4)]


def _identity_text(words):
    return ''.join(f'{int(word):04x}' for word in words)


def _text_words(name):
    try:
        raw = name.encode('ascii')
    except UnicodeError as error:
        raise Problem(f'交换流名称必须使用 ASCII：{name}') from error
    if len(raw) > 32:
        raise Problem(f'交换流名称最多 32 字节：{name}')
    padded = raw + b'\0' * (32 - len(raw))
    return [padded[index] | (padded[index + 1] << 8) for index in range(0, 32, 2)]


class _Dictionary:
    def __init__(self, first_tick):
        self.first_tick = first_tick
        self.entries, self.index = [], {}

    def ref(self, kind, name):
        key = (kind, name)
        if key not in self.index:
            if len(self.entries) >= DICTIONARY_ENTRIES:
                raise Problem(f'第 {self.first_tick} 拍起的块字典超出 '
                              f'{DICTIONARY_ENTRIES} 项，无法表示{KIND_NAMES[kind]}「{name}」')
            self.index[key] = len(self.entries)
            self.entries.append((kind, name))
        return self.index[key]

    def words(self):
        result = []
        for kind, name in self.entries:
            result.extend([kind, len(name.encode('ascii'))])
            result.extend(_text_words(name))
        return result + [0] * ((DICTIONARY_ENTRIES - len(self.entries)) * DICTIONARY_WORDS)


def _capacity(value, slots, tick, field):
    if len(value) > slots:
        raise Problem(f'第 {tick} 拍{field}超出定长块容量：{len(value)} 项，最多 {slots} 项')
    return len(value)


def _write_presses(words, count_at, slots_at, presses, slots, tick, field, dictionary):
    if len(presses) > slots:
        raise Problem(f'第 {tick} 拍{field}超出定长块容量：{len(presses)} 项，最多 {slots} 项')
    words[count_at] = len(presses)
    for index in range(slots):
        base = slots_at + index * 3
        if index < len(presses):
            press = presses[index]
            words[base], words[base + 1] = press.id, press.at
            words[base + 2] = dictionary.ref(COMMAND, press.command)
        else:
            words[base], words[base + 1], words[base + 2] = NONE, NONE, NONE


def _write_row(words, offset, row, dictionary, scale, press_by_id, consumed_seq):
    words[offset + R_TICK] = row['tick']
    words[offset + R_CLIP] = dictionary.ref(CLIP, row['clip'])
    words[offset + R_FRAME] = row['frame']
    words[offset + R_AGE] = row['age']
    words[offset + R_DELTA] = _word(_quantize(row['delta'], scale))
    words[offset + R_WORLD] = _word(_quantize(row['world'], scale))
    crossed = row['crossed']
    words[offset + R_CROSSED] = _capacity(crossed, 2, row['tick'], '穿越源帧')
    for index in range(2):
        words[offset + R_CROSSED_FRAMES + index] = crossed[index] if index < len(crossed) else NONE

    events = row['events']
    words[offset + R_EVENTS] = _capacity(events, EVENT_SLOTS, row['tick'], '帧事件')
    counters = {}
    for order, event in enumerate(events):
        key = (event['at'], event['tag'])
        ordinal = counters.get(key, 0)
        counters[key] = ordinal + 1
        slot = offset + R_EVENTS + 1 + order * 4
        words[slot + EVENT_AT] = event['at']
        words[slot + EVENT_TAG] = dictionary.ref(TAG, event['tag'])
        words[slot + EVENT_ORDINAL] = ordinal
        words[slot + EVENT_ORDER] = order

    gates = row['gates']
    gate_at = offset + R_GATES
    words[gate_at] = _capacity(gates, GATE_SLOTS, row['tick'], '候选转场')
    for order, gate in enumerate(gates):
        slot = gate_at + 1 + order * 4
        words[slot + W_GATE_EDGE] = dictionary.ref(EDGE, gate['id'])
        words[slot + W_GATE_VERDICT] = VERDICTS[gate['verdict']]
        words[slot + W_GATE_PRESS] = gate['press'] if gate['press'] is not None else NONE
        words[slot + W_GATE_MISSING] = sum(MISSING[item] for item in gate['missing'])

    consumed = row['consumed']
    position = offset + R_CONSUMED
    words[position + C_FLAG] = 0 if consumed is None else 1
    words[position + C_ID] = NONE if consumed is None else consumed
    words[position + C_AT] = NONE if consumed is None else press_by_id[consumed].at
    words[position + C_COMMAND] = (NONE if consumed is None
                                   else dictionary.ref(COMMAND, press_by_id[consumed].command))
    words[position + C_SEQ] = consumed_seq

    _write_presses(words, offset + R_ARRIVED, offset + R_ARRIVED_SLOTS,
                   [press_by_id[press] for press in row['arrived']],
                   INPUT_SLOTS, row['tick'], '到达输入', dictionary)
    _write_presses(words, offset + R_PENDING, offset + R_PENDING_SLOTS,
                   [press_by_id[press['id']] for press in row['pending']],
                   INPUT_SLOTS, row['tick'], '缓冲输入', dictionary)
    _write_presses(words, offset + R_EXPIRED, offset + R_EXPIRED_SLOTS,
                   [press_by_id[press] for press in row['expired']],
                   INPUT_SLOTS, row['tick'], '过期输入', dictionary)


def _crc16(words):
    crc = 0xFFFF
    for value in words:
        crc ^= value << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _encode_block(rows, first_tick, index, total_ticks, total_blocks, scale, id_words,
                  base_world, press_by_id, sequences):
    flags = (1 if index == 0 else 0) | (2 if index == total_blocks - 1 else 0)
    words = [0] * WORDS_PER_BLOCK
    words[:12] = [MAGIC, VERSION, index, first_tick, len(rows), TICKS_PER_BLOCK,
                  total_ticks, total_blocks, WORDS_PER_BLOCK, scale, flags,
                  _word(_quantize(base_world, scale))]
    words[12:16] = id_words
    dictionary = _Dictionary(first_tick)
    for slot, (row, consumed_seq) in enumerate(zip(rows, sequences)):
        _write_row(words, ROWS_AT + slot * ROW_WORDS, row, dictionary, scale,
                   press_by_id, consumed_seq)
    words[HEADER_WORDS:ROWS_AT] = dictionary.words()
    words[CHECKSUM_WORD] = _crc16(words)
    return words


def build(doc, scene):
    """把一次预演导出为定长块交换流。表示范围不足时抛出带拍号的 Problem。"""
    trace = run(doc, scene)
    rows = trace['rows']
    total = len(rows)
    total_blocks = (total + TICKS_PER_BLOCK - 1) // TICKS_PER_BLOCK
    base_worlds = [rows[first - 1]['world'] if first else 0
                   for first in range(0, total, TICKS_PER_BLOCK)]
    scale = _select_scale(rows, base_worlds)
    presses = {press.id: press for group in schedule(scene).values() for press in group}
    sequences, count = [], 0
    for row in rows:
        count += 1 if row['consumed'] is not None else 0
        sequences.append(count)
    id_words = _stream_identity(doc, scene)
    chunks = []
    for index in range(total_blocks):
        first = index * TICKS_PER_BLOCK
        chunk = rows[first:first + TICKS_PER_BLOCK]
        chunks.append(_encode_block(chunk, first, index, total, total_blocks, scale, id_words,
                                    base_worlds[index], presses,
                                    sequences[first:first + len(chunk)]))
    return b''.join(struct.pack(f'<{WORDS_PER_BLOCK}H', *chunk) for chunk in chunks)


def block_for(tick):
    if tick < 0:
        raise Problem('拍号不能为负')
    return tick // TICKS_PER_BLOCK


def slice_block(data, index):
    if len(data) % BYTES_PER_BLOCK:
        raise Problem('交换流字节数不是整块的倍数')
    total = len(data) // BYTES_PER_BLOCK
    if not 0 <= index < total:
        raise Problem(f'指定块 {index} 超出交换流范围 0 至 {total - 1}')
    return data[index * BYTES_PER_BLOCK:(index + 1) * BYTES_PER_BLOCK]


def _header(words):
    return dict(magic=words[0], version=words[1], block=words[2], first_tick=words[3],
                tick_count=words[4], ticks_per_block=words[5], total_ticks=words[6],
                total_blocks=words[7], words_per_block=words[8], scale=words[9],
                flags=words[10], base_world_q=_signed(words[11]),
                stream_id=_identity_text(words[12:16]))


def _name(table, index, kind, tick):
    if index == NONE:
        return None
    if index >= len(table) or table[index] is None:
        raise Problem(f'第 {tick} 拍引用了字典之外的{KIND_NAMES[kind]}条目')
    return table[index]


def _read_presses(words, count_at, slots_at, slots, table, tick, field):
    count = words[count_at]
    if count > slots:
        raise Problem(f'第 {tick} 拍{field}数量超出定长块容量')
    result = []
    for index in range(count):
        base = slots_at + index * 3
        press_id, at = words[base], words[base + 1]
        if press_id == NONE or at == NONE:
            raise Problem(f'第 {tick} 拍{field}条目为空位')
        result.append(dict(id=press_id, at=at,
                           command=_name(table, words[base + 2], COMMAND, tick)))
    return result


def decode_block(chunk, expected=None):
    """只解码一个块，得到的拍行不依赖流中其他块。"""
    if len(chunk) != BYTES_PER_BLOCK:
        raise Problem('块长度必须是定长交换块')
    words = struct.unpack(f'<{WORDS_PER_BLOCK}H', chunk)
    header = _header(words)
    if header['magic'] != MAGIC or header['version'] != VERSION:
        raise Problem('交换块标识或版本不受支持')
    if header['words_per_block'] != WORDS_PER_BLOCK or header['ticks_per_block'] != TICKS_PER_BLOCK:
        raise Problem('交换块字长或每块拍数不一致')
    if header['block'] >= header['total_blocks'] or header['first_tick'] != header['block'] * TICKS_PER_BLOCK:
        raise Problem('交换块序号与首拍不一致')
    if expected is not None and header['block'] != expected:
        raise Problem(f'块序号 {header["block"]} 与期待 {expected} 不一致')
    if header['tick_count'] > TICKS_PER_BLOCK or header['first_tick'] + header['tick_count'] > header['total_ticks']:
        raise Problem('交换块拍数与总拍数不一致')
    if _crc16(words[:CHECKSUM_WORD] + (0,)) != words[CHECKSUM_WORD]:
        raise Problem(f'第 {header["first_tick"]} 拍起的块校验字不一致')
    if header['scale'] not in SCALES:
        raise Problem('交换块量化步长不受支持')

    table = []
    for entry in range(DICTIONARY_ENTRIES):
        base = HEADER_WORDS + entry * DICTIONARY_WORDS
        kind, length = words[base], words[base + 1]
        if kind == 0 and length == 0:
            table.append(None)
            continue
        if kind not in KIND_NAMES or length > 32:
            raise Problem('交换块字典条目无效')
        raw = b''.join(struct.pack('<H', words[base + 2 + pair]) for pair in range(16))
        try:
            table.append(raw[:length].decode('ascii'))
        except UnicodeError as error:
            raise Problem('交换块字典名称不是 ASCII') from error

    scale = header['scale']
    rows = []
    for slot in range(header['tick_count']):
        base = ROWS_AT + slot * ROW_WORDS
        tick = words[base + R_TICK]
        if tick != header['first_tick'] + slot:
            raise Problem(f'交换块内拍号 {tick} 不连续')
        clip = _name(table, words[base + R_CLIP], CLIP, tick)
        crossed = [words[base + R_CROSSED_FRAMES + step]
                   for step in range(words[base + R_CROSSED])
                   if words[base + R_CROSSED_FRAMES + step] != NONE]
        world_q, delta_q = _signed(words[base + R_WORLD]), _signed(words[base + R_DELTA])
        events = []
        for order in range(words[base + R_EVENTS]):
            at = base + R_EVENTS + 1 + order * 4
            tag = _name(table, words[at + EVENT_TAG], TAG, tick)
            events.append(dict(
                at=words[at + EVENT_AT], tag=tag,
                ordinal=words[at + EVENT_ORDINAL], order=words[at + EVENT_ORDER],
                identity=[clip, words[at + EVENT_AT], tag, words[at + EVENT_ORDINAL]]))
        gates = []
        gate_at = base + R_GATES
        for order in range(words[gate_at]):
            entry = gate_at + 1 + order * 4
            gates.append(dict(
                edge=_name(table, words[entry + W_GATE_EDGE], EDGE, tick),
                verdict=VERDICT_NAMES.get(words[entry + W_GATE_VERDICT], 'unknown'),
                press=None if words[entry + W_GATE_PRESS] == NONE else words[entry + W_GATE_PRESS],
                missing=[MISSING_NAMES[bit] for bit in sorted(MISSING_NAMES)
                         if words[entry + W_GATE_MISSING] & bit]))
        consumed = None
        position = base + R_CONSUMED
        if words[position + C_FLAG]:
            consumed = dict(id=words[position + C_ID], at=words[position + C_AT],
                            command=_name(table, words[position + C_COMMAND], COMMAND, tick),
                            seq=words[position + C_SEQ])
        rows.append(dict(
            tick=tick, clip=clip, frame=words[base + R_FRAME], age=words[base + R_AGE],
            crossed=crossed, world_q=world_q, world=world_q / scale,
            delta_q=delta_q, delta=delta_q / scale,
            world_error=_error(scale), delta_error=_error(scale),
            events=events, gates=gates, consumed=consumed,
            consumed_seq=words[position + C_SEQ],
            arrived=_read_presses(words, base + R_ARRIVED, base + R_ARRIVED_SLOTS,
                                  INPUT_SLOTS, table, tick, '到达输入'),
            pending=_read_presses(words, base + R_PENDING, base + R_PENDING_SLOTS,
                                  INPUT_SLOTS, table, tick, '缓冲输入'),
            expired=_read_presses(words, base + R_EXPIRED, base + R_EXPIRED_SLOTS,
                                  INPUT_SLOTS, table, tick, '过期输入')))
    return dict(header, rows=rows, base_world=header['base_world_q'] / scale,
                world_error=_error(scale), bytes=BYTES_PER_BLOCK)


def _check_continuity(blocks):
    scale, last_seq = None, 0
    for index, block in enumerate(blocks):
        if scale is None:
            scale = block['scale']
        elif block['scale'] != scale:
            raise Problem(f'第 {block["first_tick"]} 拍起的块步长与首块不一致')
        if block['block'] != index:
            raise Problem(f'交换流块序 {block["block"]} 与位置 {index} 不一致')
        if block['stream_id'] != blocks[0]['stream_id']:
            raise Problem(f'第 {block["first_tick"]} 拍起的块来自另一条交换流')
        if index and block['base_world'] != blocks[index - 1]['world_end']:
            raise Problem(f'第 {block["first_tick"]} 拍起的块世界位置不连续')
        for row in block['rows']:
            if row['consumed_seq'] < last_seq:
                raise Problem(f'第 {row["tick"]} 拍的消费序号倒退')
            last_seq = row['consumed_seq']
    return blocks


def decode_stream(data):
    blocks = [decode_block(slice_block(data, index), index)
              for index in range(len(data) // BYTES_PER_BLOCK)]
    for block in blocks:
        block['world_end'] = block['rows'][-1]['world'] if block['rows'] else block['base_world']
    return _check_continuity(blocks)


def read_tick(data, tick):
    """只读取指定拍所在块，返回该块与该拍的独立解码结果。"""
    index = block_for(tick)
    block = decode_block(slice_block(data, index), index)
    block['world_end'] = block['rows'][-1]['world'] if block['rows'] else block['base_world']
    if not block['first_tick'] <= tick < block['first_tick'] + block['tick_count']:
        raise Problem(f'第 {tick} 拍超出交换流拍数')
    return block, block['rows'][tick - block['first_tick']]


def describe(data):
    if not data:
        raise Problem('交换流为空')
    block = decode_block(slice_block(data, 0), 0)
    return dict(format=FORMAT, stream_id=block['stream_id'], ticks=block['total_ticks'],
                blocks=block['total_blocks'], ticks_per_block=TICKS_PER_BLOCK,
                words_per_block=WORDS_PER_BLOCK, bytes_per_block=BYTES_PER_BLOCK,
                scale=block['scale'], world_error=_error(block['scale']),
                counts=dict(events=EVENT_SLOTS, gates=GATE_SLOTS), bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest())


def encode_base64(data):
    return base64.b64encode(data).decode('ascii')


def decode_base64(text):
    if not isinstance(text, str):
        raise Problem('交换流必须是 base64 字符串')
    try:
        return base64.b64decode(text.encode('ascii'), validate=True)
    except (ValueError, UnicodeError) as error:
        raise Problem('交换流不是有效的 base64 字节') from error


def _expected_consumed_seq(rows):
    result, count = [], 0
    for row in rows:
        count += 1 if row['consumed'] is not None else 0
        result.append(count)
    return result


def check_stream(data, trace, scene):
    """核对块交换流与从头预演的轨迹逐拍一致。"""
    presses = {press.id: press for group in schedule(scene).values() for press in group}
    chunks = decode_stream(data)
    if not chunks:
        raise Problem('交换流为空')
    scale = chunks[0]['scale']
    bound = 1 / (2 * scale)
    decoded = [row for block in chunks for row in block['rows']]
    rows = trace if isinstance(trace, list) else trace['rows']
    sequences = _expected_consumed_seq(rows)
    if len(decoded) != len(rows):
        raise Problem(f'交换流 {len(decoded)} 拍与预演 {len(rows)} 拍不一致')
    for row, expected, sequence in zip(decoded, rows, sequences):
        tick = expected['tick']
        if row['tick'] != tick:
            raise Problem(f'交换流拍号 {row["tick"]} 与预演 {tick} 不一致')
        for field in ('clip', 'frame', 'age', 'crossed'):
            if row[field] != expected[field]:
                raise Problem(f'第 {tick} 拍{field}与从头预演不一致')
        if abs(row['world'] - expected['world']) > bound:
            raise Problem(f'第 {tick} 拍世界位置量化误差超过 {1}/{2 * scale}')
        if abs(row['delta'] - expected['delta']) > bound:
            raise Problem(f'第 {tick} 拍单拍增量量化误差超过 {1}/{2 * scale}')
        counters, wanted = {}, []
        for event in expected['events']:
            key = (event['at'], event['tag'])
            ordinal = counters.get(key, 0)
            counters[key] = ordinal + 1
            wanted.append([expected['clip'], event['at'], event['tag'], ordinal])
        got = [event['identity'] for event in row['events']]
        if got != wanted:
            raise Problem(f'第 {tick} 拍事件身份或顺序与从头预演不一致')
        gates = [dict(edge=gate['id'], verdict=gate['verdict'], press=gate['press'],
                      missing=gate['missing']) for gate in expected['gates']]
        if row['gates'] != gates:
            raise Problem(f'第 {tick} 拍候选门与从头预演不一致')
        consumed = expected['consumed']
        if consumed is None:
            if row['consumed'] is not None or row['consumed_seq'] != sequence:
                raise Problem(f'第 {tick} 拍消费记录与从头预演不一致')
        else:
            press = presses[consumed]
            if row['consumed'] != dict(id=consumed, at=press.at,
                                       command=press.command, seq=sequence):
                raise Problem(f'第 {tick} 拍消费输入身份与从头预演不一致')
        if [held['id'] for held in row['pending']] != [item['id'] for item in expected['pending']]:
            raise Problem(f'第 {tick} 拍缓冲输入与从头预演不一致')
        if [item['id'] for item in row['arrived']] != expected['arrived']:
            raise Problem(f'第 {tick} 拍到达输入与从头预演不一致')
        if [item['id'] for item in row['expired']] != expected['expired']:
            raise Problem(f'第 {tick} 拍过期输入与从头预演不一致')
    return dict(ticks=len(decoded), blocks=len(chunks), scale=scale,
                bound=bound, stream_id=chunks[0]['stream_id'])


def evidence(block, row):
    """整理出足以判断这一拍的门采用了哪条输入的证据。"""
    chosen = next((gate for gate in row['gates'] if gate['verdict'] == 'chosen'), None)
    return dict( clip=row['clip'], frame=row['frame'], crossed=row['crossed'],
        events=row['events'], gates=row['gates'], arrived=row['arrived'],
        age=row['age'], consumed_seq=row['consumed_seq'],
        pending=row['pending'], expired=row['expired'], consumed=row['consumed'],
        world=row['world'], world_q=row['world_q'], world_error=row['world_error'],
        delta=row['delta'], delta_q=row['delta_q'], delta_error=row['delta_error'],
        adopted=(dict(edge=chosen['edge'], input=row['consumed'])
                 if chosen is not None and row['consumed'] is not None else None),
        block=dict(index=block['block'], first_tick=block['first_tick'],
                   tick_count=block['tick_count'], stream_id=block['stream_id'],
                   base_world=block['base_world']))
