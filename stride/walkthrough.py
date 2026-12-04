"""对真实 HTTP 入口运行有界、隔离的生产走查。"""
from copy import deepcopy
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .codec import decode, digest, encode
from .http import server


def require(value, description):
    if not value:
        raise RuntimeError(description)


class Walk:
    def __init__(self, port):
        self.url = f'http://127.0.0.1:{port}/stride/api/'
        self.origin = self.call('graph')

    def call(self, route, payload=None, expected=200):
        body = encode(payload) if payload is not None else None
        request = Request(self.url + route, body, headers={'Content-Type': 'application/json'})
        try:
            reply = urlopen(request, timeout=8)
        except HTTPError as error:
            reply = error
        with reply:
            result = decode(reply.read())
            require(reply.code == expected, f'{route}：{reply.code} 不符 {expected}，{result}')
            return result

    def doc(self):
        return deepcopy(self.origin['document'])

    def scene(self, **values):
        return dict(self.doc()['scenes'][0], **values)

    def pack(self):
        return self.call(f"pack?revision={self.origin['revision']}&scene=dock-pass")


def load(w):
    listed = w.call('revisions')
    require(listed[0]['revision'] == w.origin['revision'], '演示修订未列出')
    w.call('graph?revision=missing', expected=404)
    return f"{w.origin['document']['title']} · {len(w.doc()['clips'])} 段动作"


def validate(w):
    doc = w.doc()
    require(w.call('validate', dict(document=doc))['document'] == doc, '合法图被改变')
    doc['edges'][0]['mark'] = 'missing'
    w.call('validate', dict(document=doc), 422)
    return '合法图规范化一致，未知事件条件被拒绝'


def preview(w):
    trace = w.call('run', dict(document=w.doc(), scene='dock-pass'))
    rows = trace['rows']
    picked = [(r['tick'], r['edge'], r['consumed']) for r in rows if r['edge']]
    require(picked[:3] == [(0, 'start_walk', 1), (3, 'plant_crouch', 2),
                           (6, 'stand_up', 3)], f'转场或消费顺序异常 {picked}')
    w.call('run', dict(document=w.doc(), scene=w.scene(ticks=0)), 422)
    return str(picked)


def variants(w):
    trace = w.call('run', dict(document=w.doc(), scene=w.scene(speed=2, mirror=True)))
    rows = trace['rows']
    require(rows[1]['crossed'] == [0, 1] and rows[1]['delta'] == -10, '镜像快进异常')
    w.call('run', dict(document=w.doc(), scene=w.scene(speed=3)), 422)
    return '首个行走拍穿越源帧 0、1，根位移 −10'


def footfall(w):
    doc = w.doc()
    trace = w.call('run', dict(document=doc, scene='footfall-pace'))
    rows = trace['rows']
    cut = [(r['tick'], r['edge'], r['crossed'], r['syncs'], r['entry'])
           for r in rows if r['edge'] in ('walk_pace_sync', 'quick_stride_sync')]
    # 两次连续切入：踏行→疾步→踏行，均落在同名落脚点 footfall
    require([item[1] for item in cut] == ['walk_pace_sync', 'quick_stride_sync'],
            f'同步转场顺序异常 {cut}')
    first, second = cut
    # 第一拍穿过两个同名同步点（循环边界两侧），展示帧 0 不在首个同步点 4
    require(first[2] == [4, 0] and first[3] == [
        {'at': 4, 'tag': 'footfall'}, {'at': 0, 'tag': 'footfall'}],
        f'踏行末拍应穿过边界两侧的同名落脚点 {first}')
    require(first[4] == {'frame': 3, 'sync': 'footfall', 'ordinal': 1},
            f'应按首个穿越点映射到疾步边界落脚点 {first[4]}')
    # 进入相位与目标首拍真正发出的事件、根增量一致：目标首拍从源帧 3 开始
    target_first = rows[first[0] + 1]
    require(target_first['clip'] == 'quick' and target_first['crossed'] == [3, 0]
            and target_first['syncs'] == [{'at': 3, 'tag': 'footfall'}],
            f'疾步首拍未从匹配相位推进 {target_first}')
    require(second[4] == {'frame': 0, 'sync': 'footfall', 'ordinal': 0},
            f'回合踏行应匹配序号零的落脚点 {second[4]}')
    # 两次切入后脚相序号回到同一相位（1 再回 0），世界位置单调连续
    worlds = [r['world'] for r in rows]
    require(worlds == sorted(worlds), '同步转场后世界位置出现回退')
    bad = w.doc()
    bad['edges'][0]['sync'] = 'missing'
    w.call('validate', dict(document=bad), 422)
    return '两次切入脚相 1→0、世界位置连续，未知同步标记被拒绝'


def compare(w):
    left = dict(document=w.doc(), scene='dock-pass')
    right = dict(document=w.doc(), scene=w.scene(inputs=[]))
    answer = w.call('compare', dict(left=left, right=right))
    require(answer['first'] == {'tick': 0, 'fields': ['edge', 'target', 'consumed']}, '首差异异常')
    w.call('compare', dict(left=left, right=dict(document=w.doc(), scene='missing')), 404)
    return '第零拍转场、目标、消费分歧；未知场景无法比较'


def save(w):
    doc = w.doc()
    base = w.call('graph')['revision']
    doc['title'] += ' · 调校'
    saved = w.call('save', dict(document=doc, base=base))
    require(saved['parent'] == base and saved['revision'] != base, '修订谱系异常')
    require(w.call('save', dict(document=doc, base=saved['revision'])) == saved, '相同内容重复写入')
    w.call('save', dict(document=w.doc(), base=base), 409)
    return '新子修订可读，相同内容沿用工作头，过期写入被拒绝'


def history(w):
    save(w)
    origin = w.call(f"graph?revision={w.origin['revision']}")
    require(origin == w.origin and len(w.call('revisions')) >= 2, '历史修订消失')
    w.call('graph?revision=' + 'a'*64, expected=404)
    return '旧图与最新图共存，未知修订返回 404'


def freeze(w):
    pack = w.pack()
    require(digest(pack['content']) == pack['sha256'], '冻结摘要无效')
    w.call('pack?scene=missing', expected=404)
    return f"交接摘要 {pack['sha256'][:14]}…，未知场景返回 404"


def verify(w):
    pack = w.pack()
    report = w.call('verify', dict(pack=pack))
    require(report['ticks'] == w.doc()['scenes'][0]['ticks'], '复验拍数异常')
    pack['content']['trace']['rows'][0]['world'] = 999
    w.call('verify', dict(pack=pack), 422)
    pack['sha256'] = digest(pack['content'])
    report = w.call('verify', dict(pack=pack), 422)
    require('无法复演' in report['error'], '复验未区分语义失败')
    return '摘要正确时仍可识别伪造逐拍结果'


def rehearse(w):
    pack = w.pack()
    result = w.call('rehearse', dict(pack=pack))
    require(result['trace'] == pack['content']['trace'], '重播与冻结轨迹不同')
    pack['content']['format'] = 'unknown'
    w.call('rehearse', dict(pack=pack), 422)
    return '重播与冻结轨迹一致，未知格式阻止重播'


CHECKS = dict(load=load, validate=validate, preview=preview, variants=variants, footfall=footfall,
              compare=compare, save=save, history=history, freeze=freeze, verify=verify,
              rehearse=rehearse)


def walkthrough(which):
    names = CHECKS if which == 'all' else [which]
    for name in names:
        with TemporaryDirectory(prefix='stride-walk-') as directory, server('127.0.0.1', 0, directory, True) as app:
            worker = Thread(target=app.serve_forever, daemon=True)
            worker.start()
            try:
                print(f'{name} ✓ {CHECKS[name](Walk(app.server_port))}', flush=True)
            finally:
                app.shutdown()
                worker.join()
