"""世界根位置、普通帧事件与同步标记共用同一个实际推进列表。"""


def traverse(graph, clip, passed, mirror):
    delta = sum(clip['root'][frame] for frame in passed)
    marks = [dict(at=frame, tag=tag) for frame in passed
             for tag in graph.marks.get((clip['id'], frame), ())]
    syncs = [dict(at=frame, tag=tag) for frame in passed
             for tag in graph.syncs.get((clip['id'], frame), ())]
    return -delta if mirror else delta, marks, syncs
