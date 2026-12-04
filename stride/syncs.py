"""转场同步标记与目标相位匹配。

同步标记独立于普通帧事件，描述可参与转场的落脚相位。源动作一拍内可能穿越
多个同步点（含跨越循环边界的连续阶段），本模块按真实推进顺序取首个被穿越
的同名标记，并映射到目标动作同序号的同名落脚点；任一侧缺少有效相位时回退
到目标首帧，保证既有动作边仍从零开始。
"""


def crossed_syncs(clip, passed, sync_index):
    """按本拍实际穿越顺序返回同步标记（at、tag），可含跨越循环边界的同名点。"""
    return [dict(at=frame, tag=tag) for frame in passed
            for tag in sync_index.get((clip['id'], frame), ())]


def resolve_entry(edge, source_clip, target_clip, passed, sync_index):
    """返回进入目标动作的相位描述。

    无同步要求或源、目标任一侧缺少有效相位时进入第零帧；否则以本拍首个被
    穿越的同名同步点在该标记序列中的序号，定位目标动作的同序号落脚点。
    """
    tag = edge.get('sync')
    fallback = dict(frame=0, sync=None, ordinal=None)
    if tag is None or not passed:
        return fallback
    hits = [item for item in crossed_syncs(source_clip, passed, sync_index)
            if item['tag'] == tag]
    source_hits = sorted((mark['at'] for mark in source_clip['syncs']
                          if mark['tag'] == tag))
    target_hits = sorted((mark['at'] for mark in target_clip['syncs']
                          if mark['tag'] == tag))
    if not hits or not target_hits:
        return fallback
    ordinal = min(source_hits.index(hits[0]['at']), len(target_hits) - 1)
    return dict(frame=target_hits[ordinal], sync=tag, ordinal=ordinal)
