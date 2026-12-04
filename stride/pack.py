from . import FORMAT
from . import blocks
from .codec import digest
from .problems import Problem
from .runner import run


def find_scene(doc, key):
    scene = next((scene for scene in doc['scenes'] if scene['id'] == key), None)
    if scene is None:
        raise Problem('未找到指定预演场景', 404)
    return scene


def block_payload(doc, scene):
    data = blocks.build(doc, scene)
    report = blocks.describe(data)
    keys = ('stream_id', 'ticks', 'blocks', 'ticks_per_block', 'words_per_block',
            'bytes_per_block', 'scale', 'world_error', 'counts', 'sha256')
    return dict(format=blocks.FORMAT, base64=blocks.encode_base64(data),
                **{key: report[key] for key in keys})


def freeze(record, key):
    doc = record['document']
    scene = find_scene(doc, key)
    content = dict(format=FORMAT, revision=record['revision'], parent=record['parent'],
                   document=doc, scene=key, trace=run(doc, scene),
                   blocks=block_payload(doc, scene))
    return dict(content=content, sha256=digest(content))
