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


def lane(w):
    doc = w.doc()
    lane_scene = next(scene for scene in doc['scenes'] if scene.get('lane'))
    key = lane_scene['id']
    answer = w.call('lane', dict(document=doc, scene=key))
    base = w.call('run', dict(document=doc, scene=key))
    require(answer['base'] == base, '过道求值的基础预演与 run 轨迹不一致')
    for item in answer['source']:
        row = base['rows'][item['tick']]
        require(item['crossed'] == row['crossed'] and item['events'] == row['events']
                and item['frame'] == row['frame'], f'第 {item["tick"]} 拍事件未映射回原来源帧')
    plans = {plan['id']: plan for plan in answer['plans']}
    greedy, steady = plans['greedy'], plans['steady']
    require(not greedy['feasible'], '贪心走法不应被判为全程可接受')
    goal_failure = next(failure for failure in greedy['failures'] if failure['code'] == 'goal-miss')
    require((goal_failure['beat'], goal_failure['tick'], goal_failure['candidate']) == (7, 8, 'reach'),
            f'贪心收尾失败未定位到第 8 拍候选 reach：{goal_failure}')
    require(goal_failure['repairCandidates'] == ['plain', 'source'], '目标拍应给出可修复候选')
    require(steady['feasible'] and steady['goal']['met'] and steady['goal']['actual'] == -58,
            '全局解应在目标拍踩上指定位置 -58')
    require(steady['selection'][0] == 'reach' and steady['selection'][7] == 'plain',
            f'规范解选择异常：{steady["selection"]}')
    rejected = next(option for option in greedy['beats'][1]['options']
                    if option['candidate'] == 'reach')
    require(rejected['verdict'] == 'rejected'
            and any(reason['code'] == 'lane-cap' and reason.get('segment') == 'narrow'
                    for reason in rejected['reasons']), '窄段中的大跨应被 lane-cap 拒绝并曝光')
    bad_selection = steady['selection'].copy()
    bad_selection[2] = 'ghost'
    custom = w.call('lane', dict(document=doc, scene=key, selection=bad_selection))
    custom_plan = next(plan for plan in custom['plans'] if plan['id'] == 'custom')
    unknown = next(failure for failure in custom_plan['failures']
                   if failure['code'] == 'unknown-candidate')
    require((unknown['beat'], unknown['candidate']) == (2, 'ghost'), '未知候选未定位到具体拍')
    w.call('lane', dict(document=doc, scene=key, selection=steady['selection'][:-1]), 422)
    w.call('lane', dict(document=doc, scene='dock-pass'), 422)
    pack = w.call(f"lane-pack?revision={w.origin['revision']}&scene={key}&plan=steady")
    require(digest(pack['content']) == pack['sha256'], '脚步交接包摘要无效')
    reheard = w.call('rehearse', dict(pack=pack))
    require(reheard['lane']['report']['selection'] == steady['selection'], '脚步包重播选择不一致')
    summary = w.call('verify', dict(pack=pack))
    require(summary.get('laneFeasible') is True, '脚步包复验摘要缺少可行性结论')
    greedy_pack = w.call(f"lane-pack?revision={w.origin['revision']}&scene={key}&plan=greedy")
    greedy_replay = w.call('rehearse', dict(pack=greedy_pack))
    greedy_report = greedy_replay['lane']['report']
    require(greedy_report['feasible'] is False
            and any(failure['code'] == 'goal-miss' for failure in greedy_report['failures']),
            '贪心脚步包必须复演出同一收尾失败')
    pack['content']['lane_pick']['report']['beats'][0]['world'] = 123
    pack['sha256'] = digest(pack['content'])
    tampered = w.call('verify', dict(pack=pack), 422)
    require('无法复演' in tampered['error'], '篡改脚步选择未被复验识别')
    w.call(f"lane-pack?revision={w.origin['revision']}&scene={key}&plan=nope", expected=404)
    w.call(f"lane-pack?revision={w.origin['revision']}&scene=missing&plan=steady", expected=404)
    return f'{key}：贪心第 8 拍 reach 踩空 -62，规范解第 8 拍 plain 踩上 -58；选择包可复演'


CHECKS = dict(load=load, validate=validate, preview=preview, variants=variants, compare=compare,
              save=save, history=history, freeze=freeze, verify=verify, rehearse=rehearse, lane=lane)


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
