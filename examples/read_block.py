"""引擎侧接入示例：只读中间一个定长交换块，判断门采用了哪条输入。

用法（先运行 ``python3 -m stride serve``，再另开一个终端）：

    python3 examples/read_block.py --tick 4 --scene drum-loop

脚本通过 HTTP 取回导出块，按 ``tick // TICKS_PER_BLOCK`` 只解码所需的那一块，
打印动作身份、来源帧、事件顺序（含同帧同名序号）、候选门判定，以及胜者
真正消费的输入。它不下载整条流、也不访问 JSON 交接包。

也可以离线验证：``--pack pack.json`` 直接读取交接包内的 ``content.blocks``。
"""
import argparse
import json
import sys
from pathlib import Path
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stride import blocks  # noqa: E402


def from_server(base, revision, scene):
    url = f'{base}/stride/api/blocks?revision={revision}&scene={scene}'
    with urlopen(url, timeout=8) as reply:
        return json.loads(reply.read())


def from_pack(path):
    envelope = json.loads(Path(path).read_text(encoding='utf-8'))
    return envelope['content']['blocks']


def report(payload, tick):
    data = blocks.decode_base64(payload['base64'])
    index = blocks.block_for(tick)
    block, row = blocks.read_tick(data, tick)
    evidence = blocks.evidence(block, row)
    print(f"流 {payload['stream_id']} · 共 {payload['blocks']} 块 · "
          f"每块 {blocks.TICKS_PER_BLOCK} 拍 · 量化步长 {payload['scale']}，"
          f"误差上界 1/{payload['world_error']['denominator']}")
    print(f"第 {tick} 拍位于块 {index}（首拍 {block['first_tick']}），"
          f"块基位置 {block['base_world']}")
    print(f"动作 {evidence['clip']} · 展示源帧 {evidence['frame']} · "
          f"穿越 {evidence['crossed']}")
    print('事件顺序：')
    for event in evidence['events']:
        print(f"  #{event['order']} 帧 {event['at']} {event['tag']} "
              f"(同帧同名序号 {event['ordinal']})")
    print('候选门：')
    for gate in evidence['gates']:
        marks = '、'.join(gate['missing']) or '无'
        print(f"  {gate['edge']}: {gate['verdict']}，缺项 {marks}，"
              f"候选输入 {gate['press']}")
    print('缓冲中的输入：', [f"#{press['id']} {press['command']}@{press['at']}"
                              for press in evidence['pending']])
    print('促成转场的输入：', evidence['adopted'])
    return evidence


def main():
    parser = argparse.ArgumentParser(description='读取定长块并核对一拍')
    parser.add_argument('--tick', type=int, required=True)
    parser.add_argument('--scene', default='drum-loop')
    parser.add_argument('--revision', default=None)
    parser.add_argument('--origin', default='http://127.0.0.1:8675')
    parser.add_argument('--pack', default=None, help='改读交接包内的块交换流')
    args = parser.parse_args()
    if args.pack:
        payload = from_pack(args.pack)
    else:
        revision = args.revision
        if revision is None:
            with urlopen(f'{args.origin}/stride/api/graph', timeout=8) as reply:
                revision = json.loads(reply.read())['revision']
        payload = from_server(args.origin, revision, args.scene)
    report(payload, args.tick)


if __name__ == '__main__':
    main()
