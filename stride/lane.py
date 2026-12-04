"""受过道边界约束的根轨求值模式。

技术美术在不修改源片段的前提下，为踏行的每个求值拍试选替代跨步：

- 每个求值拍对齐动作图真实预演中 ``lane.clip`` 的一行，来源帧、穿越帧与帧事件
  全部沿用 runner 的结果（事件仍映射到原来的来源帧），替代步只替换根轨位移；
- 候选只有在“当前世界坐标 → 新坐标”与“最近落脚 → 新落脚”的同链连续，且落点与
  步段穿过的过道分段都满足跨步上限、不越过道边界时才生效；
- 贪心走法逐拍取局部最大可行跨步；全局求解器在同一组约束下搜索满足目标拍指定
  位置的全程选择，返回声明顺序下的第一个规范解；
- 每次判定都按“具体拍 + 候选”暴露拒绝原因，选择结果可冻结为交接包并独立复演。

所有坐标、跨步、拍号均为整数。
"""
from . import FORMAT
from .codec import digest
from .fields import flag, identifier, integer, items, label, mapping, unique
from .problems import Problem
from .runner import run

POSITION_LIMIT = 4000
STRIDE_LIMIT = 200
BEAT_LIMIT = 240

DEFAULT_PLANS = (
    dict(id='greedy', label='贪心先冲 · 逐拍最大可行跨步', strategy='greedy'),
    dict(id='steady', label='稳妥全程 · 目标拍全局可达', strategy='complete'),
)


def read_lane(raw):
    """校验并规范化过道研究定义；已规范化的字典重复读取是幂等的。"""
    row = mapping(raw, '过道研究')
    lane_id = identifier(row.get('id'), '过道标识')
    lane_label = label(row.get('label'), '过道名称')
    clip = identifier(row.get('clip', 'walk'), '过道对齐片段')
    start_world = integer(row.get('startWorld', 0), '起点世界坐标', -POSITION_LIMIT, POSITION_LIMIT)
    start_foot = integer(row.get('startFoot', start_world), '最近落脚坐标',
                         -POSITION_LIMIT, POSITION_LIMIT)

    bounds_raw = mapping(row.get('bounds'), '过道边界')
    low = integer(bounds_raw.get('low'), '过道边界下界', -POSITION_LIMIT, POSITION_LIMIT)
    high = integer(bounds_raw.get('high'), '过道边界上界', -POSITION_LIMIT, POSITION_LIMIT)
    if low >= high:
        raise Problem('过道边界要求 low 小于 high')

    segments = []
    for item in items(row.get('segments'), '过道分段', 1, 12):
        seg = mapping(item, '过道分段')
        seg_id = identifier(seg.get('id'), '分段标识')
        seg_label = label(seg.get('label'), '分段名称')
        origin = integer(seg.get('from'), '分段起点坐标', -POSITION_LIMIT, POSITION_LIMIT)
        end = integer(seg.get('to'), '分段终点坐标', -POSITION_LIMIT, POSITION_LIMIT)
        cap = integer(seg.get('maxStride'), '分段最大跨步', 1, STRIDE_LIMIT)
        segments.append(dict(id=seg_id, label=seg_label, **{'from': origin}, to=end,
                             low=min(origin, end), high=max(origin, end), maxStride=cap))
    unique(segments, '过道分段')

    goal_raw = mapping(row.get('goal'), '指定位置')
    goal_at = integer(goal_raw.get('at'), '指定位置坐标', -POSITION_LIMIT, POSITION_LIMIT)
    goal_beat = integer(goal_raw.get('beat'), '目标落脚拍', 0, BEAT_LIMIT - 1)
    rule = goal_raw.get('rule', 'exact')
    if rule not in ('exact', 'reach'):
        raise Problem('目标规则只能是 exact（踩上标记）或 reach（抵达或越过）')
    goal_label = (label(goal_raw.get('label'), '目标名称')
                  if goal_raw.get('label') is not None else '交接标记')
    goal = dict(at=goal_at, beat=goal_beat, rule=rule, label=goal_label)

    candidates = []
    for item in items(row.get('candidates'), '替代步候选', 1, 12):
        cand = mapping(item, '替代步候选')
        cand_id = identifier(cand.get('id'), '候选标识')
        cand_label = label(cand.get('label'), '候选名称') if cand.get('label') is not None else cand_id
        is_source = flag(cand.get('source', False), '来源步标记')
        if is_source:
            if cand.get('stride') is not None:
                raise Problem(f'候选 {cand_id} 是来源步，不能再指定固定跨步')
            candidates.append(dict(id=cand_id, label=cand_label, source=True, stride=None))
        else:
            stride = integer(cand.get('stride'), f'候选 {cand_id} 的跨步', 0, STRIDE_LIMIT)
            candidates.append(dict(id=cand_id, label=cand_label, source=False, stride=stride))
    unique(candidates, '替代步候选')

    plans = []
    raw_plans = row.get('plans')
    if raw_plans is None:
        plans = [dict(plan) for plan in DEFAULT_PLANS]
    else:
        for item in items(raw_plans, '求值方案', 0, 4):
            plan = mapping(item, '求值方案')
            strategy = plan.get('strategy')
            if strategy not in ('greedy', 'complete'):
                raise Problem('方案策略只能是 greedy 或 complete')
            plans.append(dict(id=identifier(plan.get('id'), '方案标识'),
                              label=label(plan.get('label'), '方案名称'), strategy=strategy))
        unique(plans, '求值方案')
    return dict(id=lane_id, label=lane_label, clip=clip, startWorld=start_world,
                startFoot=start_foot, bounds=dict(low=low, high=high), segments=segments,
                goal=goal, candidates=candidates, plans=plans)


def direction_of(scene):
    """镜像场景沿世界坐标负方向行进。"""
    return -1 if scene.get('mirror') else 1


def aligned_rows(trace, clip_id):
    rows = [row for row in trace['rows'] if row['clip'] == clip_id]
    if not rows:
        raise Problem(f'预演中没有片段 {clip_id} 的拍，无法对该踏行做过道求值', 422)
    return rows


def signed_delta(candidate, row, direction):
    """候选在本拍的有向根位移。来源步沿用真实穿越帧的根位移（含镜像符号）。"""
    if candidate['source']:
        return row['delta']
    return direction * candidate['stride']


def goal_met(goal, world, direction):
    if goal['rule'] == 'reach':
        return world <= goal['at'] if direction < 0 else world >= goal['at']
    return world == goal['at']


def option_report(lane, candidate, row, world, direction):
    """单个候选在当前链状态下的判定；reasons 为空即满足连续性与全部边界约束。"""
    delta = signed_delta(candidate, row, direction)
    end = world + delta
    reasons = []
    bounds = lane['bounds']
    if end < bounds['low'] or end > bounds['high']:
        reasons.append(dict(code='bound',
                            message=f'落脚坐标 {end} 越出过道边界 [{bounds["low"]}, {bounds["high"]}]',
                            low=bounds['low'], high=bounds['high'], at=end))
    lo, hi = (world, end) if world <= end else (end, world)
    magnitude = abs(delta)
    for seg in lane['segments']:
        if hi < seg['low'] or lo > seg['high']:
            continue
        if magnitude > seg['maxStride']:
            reasons.append(dict(
                code='lane-cap',
                message=f'本步穿过{seg["label"]}（{seg["id"]}），跨步 {magnitude} 超过该段上限 {seg["maxStride"]}',
                segment=seg['id'], segmentLabel=seg['label'], limit=seg['maxStride'], stride=magnitude))
    return dict(candidate=candidate['id'], label=candidate['label'], source=candidate['source'],
                stride=magnitude, delta=delta, world=end,
                verdict='accepted' if not reasons else 'rejected', reasons=reasons,
                link=dict(worldFrom=world, worldTo=end, step=delta))


def failure_at(index, tick, candidate, code, message, **extra):
    return dict(beat=index, tick=tick, candidate=candidate, code=code, message=message, **extra)


def evaluate_plan(lane, scene, rows, selection, *, plan_id, label, strategy):
    """按一条候选选择序列逐拍求值，返回方案结果与全部 beat×候选判定。"""
    direction = direction_of(scene)
    candidates = {cand['id']: cand for cand in lane['candidates']}
    world = lane['startWorld']
    foot = lane['startFoot']
    deadline = lane['goal']['beat']
    beats = []
    failures = []
    goal_actual = None

    for index, row in enumerate(rows):
        tick = row['tick']
        grid = [option_report(lane, cand, row, world, direction) for cand in lane['candidates']]
        wanted = selection[index] if selection and index < len(selection) else None
        beat = dict(index=index, tick=tick, frame=row['frame'], crossed=row['crossed'],
                    events=row['events'], baseDelta=row['delta'], candidate=wanted,
                    options=grid, applied=False)

        if wanted is None:
            failures.append(failure_at(index, tick, None, 'missing-selection', '该求值拍没有选择替代步'))
            beats.append(beat)
            continue
        cand = candidates.get(wanted)
        if cand is None:
            failures.append(failure_at(index, tick, wanted, 'unknown-candidate',
                                       f'候选「{wanted}」不在本过道的候选表中'))
            beats.append(beat)
            continue

        report = option_report(lane, cand, row, world, direction)
        attempted_foot = foot + report['delta']
        beat.update(stride=report['stride'], delta=report['delta'], world=report['world'],
                    foot=attempted_foot, link=report['link'], verdict=report['verdict'])
        if report['verdict'] == 'rejected':
            # 不满足约束（含链连续前提）的替代步不生效，链状态停在原处。
            for reason in report['reasons']:
                detail = {key: value for key, value in reason.items()
                          if key not in ('code', 'message')}
                failures.append(failure_at(index, tick, wanted, reason['code'], reason['message'], **detail))
            beats.append(beat)
            continue

        # 链连续且约束通过：替代步生效，世界坐标与最近落脚沿同一位移推进。
        world = report['world']
        foot = attempted_foot
        beat['applied'] = True
        beat['world'] = world
        beat['foot'] = foot

        if index == deadline:
            goal_actual = world
            if not goal_met(lane['goal'], world, direction):
                goal = lane['goal']
                repair = [option['candidate'] for option in grid
                          if option['verdict'] == 'accepted'
                          and goal_met(goal, option['world'], direction)]
                failures.append(failure_at(
                    index, tick, wanted, 'goal-miss',
                    f'第 {index + 1} 个求值步（工作台第 {tick} 拍）落脚坐标 {world}，'
                    f'未达到{goal["label"]}「{goal["at"]}」',
                    expected=goal['at'], actual=world, rule=goal['rule'],
                    repairCandidates=repair))
        beats.append(beat)

    goal_result = dict(beat=deadline, tick=rows[deadline]['tick'], at=lane['goal']['at'],
                       rule=lane['goal']['rule'], label=lane['goal']['label'], actual=goal_actual,
                       met=goal_actual is not None
                       and goal_met(lane['goal'], goal_actual, direction))
    return dict(id=plan_id, label=label, strategy=strategy, selection=list(selection or []),
                feasible=not failures and goal_result['met'], goal=goal_result,
                beats=beats, failures=failures)


def greedy_selection(lane, rows, direction):
    """每拍在当前链状态下取跨步最大的可行候选；同跨步按候选声明顺序。"""
    world = lane['startWorld']
    selection = []
    for row in rows:
        best = None
        for order, cand in enumerate(lane['candidates']):
            report = option_report(lane, cand, row, world, direction)
            if report['verdict'] != 'accepted':
                continue
            rank = (report['stride'], -order)
            if best is None or rank > best[0]:
                best = (rank, cand['id'], report['delta'])
        if best is None:
            selection.append(None)
        else:
            selection.append(best[1])
            world += best[2]
    return selection


def complete_selection(lane, rows, direction):
    """规范全局搜索：候选按声明顺序 DFS，带 (拍, 世界坐标) 失败记忆。

    除逐拍边界约束外，目标拍必须踩上指定位置；返回第一个全程可行的选择。
    """
    deadline = lane['goal']['beat']
    goal = lane['goal']
    dead = set()

    def search(index, world, selection):
        if index == len(rows):
            return selection
        key = (index, world)
        if key in dead:
            return None
        row = rows[index]
        for cand in lane['candidates']:
            report = option_report(lane, cand, row, world, direction)
            if report['verdict'] != 'accepted':
                continue
            if index == deadline and not goal_met(goal, report['world'], direction):
                continue
            answer = search(index + 1, report['world'], selection + [cand['id']])
            if answer is not None:
                return answer
        dead.add(key)
        return None

    return search(0, lane['startWorld'], [])


def evaluate(doc, scene, lane=None, selection=None):
    """运行普通预演并完成过道约束求值；返回基础轨迹、来源对齐和全部方案。"""
    trace = run(doc, scene)
    lane = read_lane(lane) if lane is not None else scene.get('lane')
    if lane is None:
        raise Problem('该预演场景没有过道边界定义，无法运行约束求值', 422)
    clip_ids = {clip['id'] for clip in doc['clips']}
    if lane['clip'] not in clip_ids:
        raise Problem(f'过道对齐片段不存在：{lane["clip"]}', 422)
    rows = aligned_rows(trace, lane['clip'])
    if lane['goal']['beat'] >= len(rows):
        raise Problem(f'目标拍 {lane["goal"]["beat"]} 超出该踏行的 {len(rows)} 个求值拍', 422)

    direction = direction_of(scene)
    meta = {plan['id']: plan for plan in lane['plans']}
    greedy_label = meta.get('greedy', DEFAULT_PLANS[0])['label']
    steady_label = meta.get('steady', DEFAULT_PLANS[1])['label']

    greedy_sel = greedy_selection(lane, rows, direction)
    complete_sel = complete_selection(lane, rows, direction)

    plans = [evaluate_plan(lane, scene, rows, greedy_sel, plan_id='greedy',
                          label=greedy_label, strategy='greedy')]
    if complete_sel is None:
        steady = evaluate_plan(lane, scene, rows, [None] * len(rows), plan_id='steady',
                               label=steady_label, strategy='complete')
        steady['solver'] = 'no-solution'
        steady['failures'].append(failure_at(
            lane['goal']['beat'], rows[lane['goal']['beat']]['tick'], None,
            'no-complete-path', '候选跨步与过道边界下，不存在满足目标拍的全程走法'))
    else:
        steady = evaluate_plan(lane, scene, rows, complete_sel, plan_id='steady',
                               label=steady_label, strategy='complete')
    plans.append(steady)

    custom = None
    if selection is not None:
        if not isinstance(selection, list) or len(selection) != len(rows) or \
                not all(isinstance(item, str) for item in selection):
            raise Problem(f'自定义选择必须是 {len(rows)} 个候选标识，每个求值拍一个', 422)
        custom = evaluate_plan(lane, scene, rows, selection, plan_id='custom',
                               label='自定义试选', strategy='custom')
        plans.append(custom)

    recommendation = 'steady' if steady['feasible'] else ('greedy' if plans[0]['feasible'] else None)
    return dict(scene=scene['id'], sceneLabel=scene.get('label', scene['id']),
                mirror=bool(scene.get('mirror')), speed=scene.get('speed', 1),
                direction=direction, lane=lane, ticks=len(rows),
                source=[dict(index=index, tick=row['tick'], clip=row['clip'], frame=row['frame'],
                             crossed=row['crossed'], events=row['events'],
                             delta=row['delta'], world=row['world'])
                        for index, row in enumerate(rows)],
                base=trace, plans=plans, recommendation=recommendation)


def freeze_lane_pack(record, scene_key, plan_id='steady', selection=None):
    """把已保存修订中的场景与其脚步选择冻结为可复演交接包。"""
    from .pack import find_scene

    doc = record['document']
    scene = find_scene(doc, scene_key)
    lane = scene.get('lane')
    if lane is None:
        raise Problem('该场景没有过道约束，不能冻结脚步选择', 404)

    if selection is None:
        result = evaluate(doc, scene)
        plan = next((item for item in result['plans'] if item['id'] == plan_id), None)
        if plan is None:
            raise Problem(f'未知脚步方案：{plan_id}', 404)
        selection = plan['selection']
        frozen_id = plan['id']
        report = plan
    else:
        result = evaluate(doc, scene, selection=selection)
        report = next(item for item in result['plans'] if item['id'] == 'custom')
        frozen_id = plan_id or 'custom'

    content = dict(format=FORMAT, kind='lane-selection', revision=record['revision'],
                   parent=record['parent'], document=doc, scene=scene_key,
                   trace=run(doc, scene),
                   lane_pick=dict(plan=frozen_id, selection=selection, lane=lane, report=report))
    return dict(content=content, sha256=digest(content))


def verify_lane_pick(doc, scene, pick):
    """按包内图与场景重算冻结选择，摘要不一致即明确失败。"""
    lane = read_lane(pick.get('lane'))
    selection = pick.get('selection')
    if not isinstance(selection, list):
        raise Problem('脚步交接包缺少选择序列')
    trace = run(doc, scene)
    rows = aligned_rows(trace, lane['clip'])
    stored = pick.get('report') or {}
    report = evaluate_plan(lane, scene, rows, selection,
                            plan_id=stored.get('id', pick.get('plan', 'frozen')),
                            label=stored.get('label', '冻结选择'),
                            strategy=stored.get('strategy', 'custom'))
    if digest(report) != digest(stored):
        raise Problem('交接包的脚步选择无法复演')
    return dict(plan=pick.get('plan'), selection=selection, lane=lane, report=report)
