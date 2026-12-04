from .runner import run

# entry 是转场拍上的相位说明，其可见效果已体现在目标首拍的 frame/crossed，
# 故不纳入可见差异比较；syncs 作为可观测的同步事件保留。
OBSERVABLE = ('clip', 'frame', 'crossed', 'world', 'edge', 'target', 'events', 'pose', 'consumed',
              'syncs')


def compare(left_doc, left_scene, right_doc, right_scene):
    left, right = run(left_doc, left_scene), run(right_doc, right_scene)
    differences = []
    for a, b in zip(left['rows'], right['rows']):
        fields = [field for field in OBSERVABLE if a[field] != b[field]]
        if fields:
            differences.append(dict(tick=a['tick'], fields=fields))
    matched = min(len(left['rows']), len(right['rows']))
    for tick in range(matched, max(len(left['rows']), len(right['rows']))):
        differences.append(dict(tick=tick, fields=['length']))
    return dict(left=left, right=right, differences=differences,
                first=differences[0] if differences else None)
