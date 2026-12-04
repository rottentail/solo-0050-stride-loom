from . import blocks
from .compare import compare
from .document import read_document
from .fields import mapping, integer
from .pack import find_scene, freeze, block_payload
from .problems import Problem
from .runner import run
from .scenes import read_scene
from .verify import verify

BASE = '/stride/api/'


def read_run(payload):
    data = mapping(payload, '预演请求')
    doc = read_document(data.get('document'))
    scene = data.get('scene')
    if isinstance(scene, str):
        return doc, find_scene(doc, scene)
    return doc, read_scene(scene, set(doc['commands']))


class API:
    def __init__(self, store):
        self.store = store

    def get(self, path, query):
        if path == 'graph':
            return self.store.get(query.get('revision', [None])[0])
        if path == 'revisions':
            return self.store.list()
        if path == 'pack':
            return freeze(self.store.get(query.get('revision', [None])[0]), query.get('scene', [None])[0])
        if path == 'blocks':
            return block_payload(*self._scene(query.get('revision', [None])[0],
                                              query.get('scene', [None])[0]))
        if path == 'blocks/tick':
            data = self._block_stream(query)
            tick = self._tick(query.get('tick'))
            block, row = blocks.read_tick(data, tick)
            return dict(stream=blocks.describe(data), block=blocks.evidence(block, row))
        raise Problem('未找到接口', 404)

    def _scene(self, revision, key):
        record = self.store.get(revision)
        return record['document'], find_scene(record['document'], key)

    def _tick(self, values):
        if not values:
            raise Problem('需要拍号 tick', 400)
        try:
            value = int(values[0])
        except ValueError as error:
            raise Problem('拍号必须是整数', 400) from error
        return integer(value, '拍号', 0, 240)

    def _block_stream(self, query):
        payload = block_payload(*self._scene(query.get('revision', [None])[0],
                                             query.get('scene', [None])[0]))
        return blocks.decode_base64(payload['base64'])

    def post(self, path, payload):
        body = mapping(payload, '请求')
        if path == 'validate':
            return dict(document=read_document(body.get('document')))
        if path == 'run':
            return run(*read_run(body))
        if path == 'compare':
            return compare(*read_run(body.get('left')), *read_run(body.get('right')))
        if path == 'save':
            return self.store.save(body.get('document'), body.get('base'))
        if path == 'blocks':
            doc, scene = read_run(body)
            return block_payload(doc, scene)
        if path == 'blocks/tick':
            doc, scene = read_run(body)
            data = blocks.decode_base64(block_payload(doc, scene)['base64'])
            block, row = blocks.read_tick(data, integer(body.get('tick'), '拍号', 0, 240))
            return dict(stream=blocks.describe(data), block=blocks.evidence(block, row))
        if path in {'verify', 'rehearse'}:
            result = verify(body.get('pack'))
            if path == 'rehearse':
                return result
            return dict(revision=result['revision'], scene=result['scene']['id'],
                        ticks=len(result['trace']['rows']), blocks=result['blocks'])
        raise Problem('未找到接口', 404)
