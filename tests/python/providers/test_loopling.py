import asyncio
import hashlib
from io import BytesIO
import json
import socket
import subprocess
from unittest.mock import Mock
from uuid import uuid4

import httpx
from PIL import Image
import pytest

from opendirector.agent.tools import AgentTools
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.application.media_tools.creation_tool_assets import CreationToolAssets
from opendirector.domain.generation import GenerationError
from opendirector.domain.projects import ProjectError
from opendirector.domain.providers.loopling import BASE, FRAMES, MODELS, parameters
from opendirector.infrastructure.generation_results import GenerationResults
from opendirector.infrastructure.model_configs import ModelConfigs
from opendirector.integrations.loopling import LooplingGeneration
from opendirector.integrations.model_capabilities import read_service_models
from opendirector.integrations.providers import GenerationProviders
from opendirector_api.localization import localized_error_for_language
from generation_helpers import command as generation_command, new_project, settled


pytestmark = pytest.mark.cpu
KEY = 'synthetic-loopling-key'
TASK = 'vgen_01J9X6K3M8Q2'
RESULT = 'https://cdn.example.test/clip.mp4?sig=private'
FILES = ['file_' + digit * 32 for digit in '12']


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture(autouse=True)
def public_cdn(monkeypatch):
    lookup = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host == 'cdn.example.test':
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port))]
        return lookup(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', resolve)


@pytest.fixture(scope='module')
def video_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp('loopling-media') / 'output.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=64x64:r=24',
                    '-t', '4', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)], check=True)
    return path.read_bytes()


def config(model_id='seedance-2.6', **changes):
    return {**dict(kind='video', modelId=model_id, protocol='loopling', url=BASE, apiKey=KEY,
                   authMode='bearer', connectionType='api'), **changes}


def frame(width=640, height=360):
    stream = BytesIO()
    Image.new('RGB', (width, height), 'red').save(stream, 'PNG')
    return stream.getvalue()


class Media:
    def __init__(self, *blobs):
        self.items = {str(uuid4()): blob for blob in blobs}

    def asset(self, project, identity):
        blob = self.items[identity]
        text = blob.startswith(b'text:')
        return blob, dict(id=identity, kind='text' if text else 'image', name='reference',
                          type='text/plain' if text else 'image/png',
                          fingerprint='sha256:' + hashlib.sha256(blob).hexdigest())


def task(model_id='seedance-2.6', media=None, roles=(), intent=None, **changes):
    ids = list(media.items) if media else []
    images = sum(not blob.startswith(b'text:') for blob in media.items.values()) if media else 0
    return {**dict(kind='video', id=str(uuid4()), projectId=str(uuid4()), prompt='A paper boat', videoMode='first_frame',
                   referenceIds=ids, referenceRoles=[dict(assetId=key, role=role) for key, role in zip(ids, roles)],
                   parameters=parameters(config(model_id), intent or {}, images)), **changes}


def generation(status, **changes):
    return dict(id=TASK, object='video.generation', status=status, created_at='2026-12-23T10:00:00.000Z',
                deadline_at='2026-12-23T11:00:00.000Z', **changes)


def refusal(status, code):
    kind = {401: 'authentication_error', 402: 'insufficient_ink_error', 403: 'permission_error', 429: 'rate_limit_error',
            500: 'server_error', 503: 'provider_error'}.get(status, 'invalid_request_error')
    return httpx.Response(status, headers={'x-request-id': 'req_fixture'},
                          json={'error': {'type': kind, 'code': code, 'message': 'Fixture message.'}})


class Cloud:
    def __init__(self, output=b'mp4-result', submissions=()):
        self.output, self.submissions, self.calls = output, list(submissions), []

    def sent(self, method, path):
        return [request for request in self.calls if (request.method, request.url.path) == (method, path)]

    @property
    def posted(self):
        return [(r.headers['idempotency-key'], json.loads(r.content)) for r in self.sent('POST', '/v1/video/generations')]

    def __call__(self, request):
        self.calls.append(request)
        if request.url.host != 'loopling.ai':
            assert 'authorization' not in request.headers
            return httpx.Response(200, content=self.output)
        assert request.headers['authorization'] == 'Bearer ' + KEY
        if request.url.path == '/v1/files':
            return httpx.Response(201, json={'id': FILES[len(self.sent('POST', '/v1/files')) - 1], 'object': 'file'})
        if request.method == 'POST':
            step = self.submissions.pop(0) if self.submissions else httpx.Response(202, json=generation('queued'))
            if isinstance(step, Exception):
                raise step
            return step
        return httpx.Response(200, json=generation('succeeded', video={'url': RESULT}, usd_payg_charged=.1))


async def run(cloud, value, tmp_path, *, media=None, settings=None, **options):
    accepted = []

    async def submitted(identity):
        accepted.append(identity)

    adapter = LooplingGeneration(media, httpx.MockTransport(cloud), poll_interval=0, retry_delays=(0,))
    result = await adapter.generate(settings or config(), value, submitted,
                                    recovery_cache=GenerationResults(tmp_path, value['id']), **options)
    assert accepted == ([] if value.get('externalTaskId') else [TASK])
    return result


def test_connection_declares_each_models_limits(tmp_path):
    configs = ModelConfigs(tmp_path)
    rules = {name: configs.save('video', BASE, name, KEY, protocol='loopling')['inputRules'] for name in MODELS}
    assert rules['happywan']['videoCapabilities']['outputs'][0] == {'resolution': '480P', 'durations': list(range(2, 46))}
    assert rules['kling-4.5']['videoCapabilities']['defaultResolution'] == '1080P'
    assert [rules[name]['frameRoles'] for name in ('seedance-2.6', 'pixverse-v7', 'magi-2')] == [
        ['first_frame', 'last_frame'], ['first_frame'], []]
    assert rules['magi-2']['allowedKinds'] == ['text']
    assert rules['omni-1.2-flash']['aspectRatios'] == ['16:9', '9:16']
    assert set(rules['pixverse-v7']['aspectRatios']) - set(rules['happywan']['aspectRatios']) == {'3:2', '2:3'}
    assert [rules[name]['maxPromptCharacters'] for name in ('muse-video-2', 'seedance-2.6', 'happywan')] == [10000, 15000, 20000]
    assert rules['happywan']['generateAudioOptions'] == [True, False]
    assert rules['kling-4.5']['generateAudioOptions'] == [True]
    for arguments, options in [(('https://proxy.example/v1', 'happywan'), {}), ((BASE, 'unknown'), {}),
                               ((BASE, 'happywan'), {'auth_mode': 'none'})]:
        with pytest.raises(ProjectError) as failure:
            configs.save('video', *arguments, KEY, protocol='loopling', **options)
        assert failure.value.code == 'loopling_model'


@pytest.mark.anyio
async def test_model_list_is_built_in():
    rows = await read_service_models(config(), httpx.MockTransport(lambda request: pytest.fail('no request expected')))
    assert [row['id'] for row in rows] == list(MODELS)


@pytest.mark.parametrize(('model_id', 'intent'), [
    ('happywan', {'durationSeconds': 1}), ('happywan', {'durationSeconds': 4.5}), ('happywan', {'resolution': '4K'}),
    ('muse-video-2', {'resolution': '1080P'}), ('kling-4.0', {'aspectRatio': '4:3'}),
    ('magi-2', {'generateAudio': False}), ('seedance-2.0', {'durationSeconds': 16}),
])
def test_unsupported_output_is_refused(model_id, intent):
    with pytest.raises(ProjectError) as failure:
        parameters(config(model_id), intent, 0)
    assert failure.value.code == 'loopling_output'


@pytest.mark.anyio
async def test_text_request_and_download(tmp_path):
    cloud, value = Cloud(), task('happywan', intent={'durationSeconds': 2, 'resolution': '480P', 'generateAudio': False})
    assert await run(cloud, value, tmp_path, settings=config('happywan')) == ('mp4', b'mp4-result')
    assert cloud.posted == [(value['id'], dict(model='happywan', prompt='A paper boat', duration=2, resolution='480p',
        aspect_ratio='16:9', generate_audio=False, metadata={'client': 'OpenDirector'}))]
    assert (cloud.calls[-1].headers['host'], cloud.calls[-1].url.query) == ('cdn.example.test', b'sig=private')
    assert KEY not in json.dumps(GenerationResults(tmp_path, value['id']).submission())


@pytest.mark.anyio
async def test_frames_are_uploaded_before_the_request(tmp_path):
    media = Media(frame(), frame(640, 480), b'text:Slow pan')
    cloud, value = Cloud(), task(media=media, roles=('first_frame', 'last_frame', 'reference'))
    await run(cloud, value, tmp_path, media=media)
    uploads = cloud.sent('POST', '/v1/files')
    assert [blob in request.content for blob, request in zip(media.items.values(), uploads, strict=False)] == [True, True]
    (_, body), = cloud.posted
    assert (body['first_frame_url'], body['last_frame_url']) == tuple(FILES)
    assert body['prompt'] == 'A paper boat\ntext:Slow pan' and 'generate_audio' not in body


@pytest.mark.anyio
@pytest.mark.parametrize(('model_id', 'ratio'), [('kling-4.5', None), ('pixverse-v7', '2:3')])
async def test_an_automatic_ratio_is_left_to_the_api(tmp_path, model_id, ratio):
    media = Media(frame())
    cloud, value = Cloud(), task(model_id, media, ('first_frame',), {'aspectRatio': ratio})
    await run(cloud, value, tmp_path, media=media, settings=config(model_id))
    assert [body.get('aspect_ratio') for _, body in cloud.posted] == [ratio]


@pytest.mark.parametrize(('model_id', 'blobs', 'roles', 'changes', 'code'), [
    ('pixverse-v7', [frame(), frame()], ('first_frame', 'last_frame'), {}, 'loopling_frames'),
    ('seedance-2.6', [frame()], ('last_frame',), {}, 'loopling_frames'),
    ('seedance-2.6', [frame(), frame()], ('reference', 'reference'), {}, 'loopling_frames'),
    ('seedance-2.6', [frame(299, 400)], ('first_frame',), {}, 'loopling_image'),
    ('seedance-2.6', [frame(1200, 400)], ('first_frame',), {}, 'loopling_image'),
    ('seedance-2.6', [frame()[:60]], ('first_frame',), {}, 'loopling_image'),
    ('muse-video-2', [], (), {'prompt': 'x' * 10001}, 'loopling_prompt'),
    ('seedance-2.6', [frame()], ('first_frame',), {'prompt': ' '}, 'loopling_prompt'),
])
def test_invalid_inputs_are_refused_before_upload(model_id, blobs, roles, changes, code):
    media = Media(*blobs)
    value = task(model_id, media, roles, **changes)
    with pytest.raises(ProjectError) as failure:
        LooplingGeneration(media).prepare_inputs(value['projectId'], value, config(model_id))
    assert failure.value.code == code
    translated = localized_error_for_language('en-US', chinese=str(failure.value), status=422, code=code)
    assert translated.isascii() or '–' in translated


@pytest.mark.anyio
@pytest.mark.parametrize(('status', 'code', 'category'), [
    (401, 'invalid_api_key', 'authentication'), (402, 'insufficient_ink', 'quota'), (403, 'tier_gated', 'quota'),
    (422, 'content_rejected', 'input'), (429, 'rate_limit_exceeded', 'rate_limit'), (503, 'provider_unavailable', 'temporary'),
])
async def test_a_refused_submission_is_final(tmp_path, status, code, category):
    cloud = Cloud(submissions=[refusal(status, code)])
    with pytest.raises(GenerationError) as failure:
        await run(cloud, task(), tmp_path)
    assert (failure.value.details.category, failure.value.details.providerCode) == (category, code)
    assert len(cloud.posted) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('answer', [
    httpx.ReadTimeout('response lost'), refusal(409, 'idempotency_conflict'), refusal(500, 'internal_error'),
    httpx.Response(502, text='<html>Bad gateway</html>'), httpx.Response(202, json={'status': 'queued'}),
])
async def test_an_unknown_submission_repeats_the_same_request(tmp_path, answer):
    media = Media(frame())
    cloud = Cloud(submissions=[answer, refusal(402, 'insufficient_ink'), httpx.ConnectError('no route')])
    value = task(media=media, roles=('first_frame',))
    reasons = []
    for _ in range(3):
        with pytest.raises(GenerationError) as failure:
            await run(cloud, value, tmp_path, media=media)
        assert failure.value.details.category == 'submission_unknown'
        reasons.append(failure.value.details.message)
    assert reasons[1:] == ['模型账户余额或套餐额度不足。', '生成请求的提交结果不明。']
    with pytest.raises(GenerationError, match='API Key') as failure:
        await run(cloud, value, tmp_path, settings=config(apiKey='another-key'))
    assert failure.value.details.category == 'submission_unknown'
    media.items.clear()
    value['prompt'] = 'A later edit'
    assert await run(cloud, value, tmp_path, media=media) == ('mp4', b'mp4-result')
    assert len(cloud.posted) == 4 and all(sent == cloud.posted[0] for sent in cloud.posted)
    assert len(cloud.sent('POST', '/v1/files')) == 1


@pytest.mark.anyio
async def test_a_request_that_never_left_can_still_be_refused(tmp_path):
    cloud, value = Cloud(submissions=[httpx.ConnectError('no route'), refusal(402, 'insufficient_ink')]), task()
    for code, category in [('submission_not_sent', 'temporary'), ('insufficient_ink', 'quota')]:
        with pytest.raises(GenerationError) as failure:
            await run(cloud, value, tmp_path)
        assert (failure.value.details.providerCode, failure.value.details.category) == (code, category)


@pytest.mark.anyio
async def test_polling_ends_with_the_task_or_after_its_deadline(tmp_path, monkeypatch):
    answers, clock, stages = [], [0], []
    cloud = Cloud()

    def handle(request):
        if request.method == 'GET' and request.url.host == 'loopling.ai':
            clock[0] += 1800
            return answers.pop(0)
        return cloud(request)

    monkeypatch.setattr('opendirector.integrations.loopling.time.monotonic', lambda: clock[0])
    monkeypatch.setattr('opendirector.integrations.loopling.report_generation_activity', lambda *, stage: stages.append(stage))
    value = task(externalTaskId=TASK)
    answers[:] = [httpx.Response(503, text='busy'), httpx.Response(200, json=generation('queued')),
                  httpx.Response(200, json=generation('succeeded', video={'url': RESULT}))]
    assert await run(handle, value, tmp_path) == ('mp4', b'mp4-result')
    answers[:] = [httpx.Response(200, json=generation('running')) for _ in range(3)]
    with pytest.raises(GenerationError) as failure:
        await run(handle, value, tmp_path)
    assert (failure.value.details.stage, failure.value.details.providerStatus, answers) == ('poll', None, [])
    assert stages == ['queued', 'running', 'running']
    for status in ('failed', 'cancelled'):
        answers[:] = [httpx.Response(200, json=generation(status, error={'code': 'content_rejected', 'message': 'Fixture.'}))]
        with pytest.raises(GenerationError) as failure:
            await run(handle, value, tmp_path)
        assert failure.value.details.providerStatus == status
    assert not cloud.posted


@pytest.mark.anyio
async def test_cancel_reports_only_a_confirmed_stop():
    for answer, outcome in [(httpx.Response(200, json=generation('cancelled')), 'confirmed'), (refusal(409, 'not_cancellable'), None)]:
        adapter = LooplingGeneration(None, httpx.MockTransport(lambda request, answer=answer: answer))
        if outcome:
            assert await adapter.cancel(config(), TASK) == outcome
        else:
            with pytest.raises(GenerationError):
                await adapter.cancel(config(), TASK)


class App:
    def __init__(self, path, handle, model_id='seedance-2.6', images=1):
        self.project = self.projects, self.pid, self.session = new_project(path)
        self.configs, self.handle = ModelConfigs(path), handle
        self.model = self.configs.save('video', BASE, model_id, KEY, protocol='loopling')
        self.images = [CreationToolAssets(self.projects).import_file(
            str(self.pid), str(uuid4()), 'frame.png', frame(640, 360 + index), self.session)['id'] for index in range(images)]

    @property
    def job(self):
        return self.projects.snapshot(self.pid).jobs[-1]

    async def run(self, action, *, until=None):
        runner, transport = CreationGeneration(self.projects, self.configs), httpx.MockTransport(self.handle)
        runner.provider = GenerationProviders(runner.store, transport)
        runner.provider.loopling = LooplingGeneration(runner.store, transport, 0, ())
        try:
            result = await action(runner)
            await (until.wait() if until else settled(runner))
        finally:
            await runner.close()
        return result

    async def generate(self, seconds=4, *, source='ui', until=None):
        command = generation_command(self.project, self.model, references=self.images, roles=FRAMES[:len(self.images)],
                                     parameters={'videoMode': 'first_frame', 'durationSeconds': seconds})
        return await self.run(lambda runner: runner.execute(command, session=self.session, source=source), until=until)

    async def generate_and_close(self, path):
        cloud, sent = self.handle, asyncio.Event()

        async def handle(request):
            answer = cloud(request)
            if request.url.path == path:
                sent.set()
                await asyncio.Event().wait()
            return answer

        self.handle = handle
        await self.generate(until=sent)
        self.handle = cloud

    async def restart(self):
        await self.run(lambda runner: runner.start())

    async def resume(self):
        await self.run(lambda runner: runner.recover(str(self.pid), str(self.job.id), explicit=True))

    async def set_save_limit(self, mib):
        await self.run(lambda runner: asyncio.to_thread(runner.settings.update, {'generatedVideoMaxMiB': mib}))


@pytest.mark.anyio
@pytest.mark.parametrize('source', ['ui', 'agent'])
async def test_two_frames_have_their_own_time_limit(tmp_path, video_bytes, source):
    cloud = Cloud(video_bytes)
    app = App(tmp_path, cloud, 'omni-1.2-flash', images=2)
    refused = await app.generate(11, source=source)
    issue, = refused.issues
    assert (refused.status, issue.code) == ('rejected', 'loopling_frame_duration')
    assert '10 seconds' in localized_error_for_language('en-US', chinese=issue.message, status=422, code=issue.code)
    assert (await app.generate(10, source=source)).status == 'accepted' and app.job.status == 'succeeded'
    (_, body), = cloud.posted
    assert (body['duration'], body['first_frame_url'], body['last_frame_url']) == (10, *FILES)


@pytest.mark.anyio
async def test_the_assistant_reads_the_limits_and_makes_a_clip(tmp_path, video_bytes):
    cloud, turn, spec, item = Cloud(video_bytes), uuid4(), str(uuid4()), str(uuid4())
    app = App(tmp_path, cloud, 'happywan', images=0)

    async def act(runner):
        tools = AgentTools(app.projects, runner, app.configs)

        async def call(name, **arguments):
            return await tools.execute(app.pid, turn, app.session, str(uuid4()), name, arguments, [], None)

        model, = (await call('read_project'))['models']
        assert model['id'] == app.model['id']
        assert model['inputRules']['videoCapabilities']['outputs'][0] == {'resolution': '480P', 'durations': list(range(2, 46))}
        created = await call('execute_command', type='canvas.createGeneration', payload=dict(
            spec=dict(id=spec, projectId=str(app.pid), kind='video', purpose='generation', modelConfigId=app.model['id'],
                      prompt='A paper boat', parameters=dict(videoMode='first_frame', durationSeconds=2, resolution='480P')),
            item=dict(id=item, projectId=str(app.pid), kind='video', position=dict(x=0, y=0),
                      binding=dict(role='generation', objectRef=dict(id=spec))), references=[]))
        assert created['status'] == 'applied', created
        snapshot = app.projects.snapshot(app.pid)
        (current,), (node,) = snapshot.generationSpecs, snapshot.canvasItems
        sent = await call('execute_command', type='generation.submit', expectedVersions=[
            dict(objectType='generation_spec', id=spec, revision=current.revision),
            dict(objectType='canvas_item', id=item, revision=node.revision)],
            payload=dict(specId=spec, expectedSpecRevision=current.revision, originItemId=item))
        assert sent['status'] == 'accepted', sent

    await app.run(act)
    assert (app.job.status, app.job.agentRunId) == ('succeeded', turn)
    assert cloud.posted == [(str(app.job.id), dict(model='happywan', prompt='A paper boat', duration=2, resolution='480p',
                                                   aspect_ratio='16:9', metadata={'client': 'OpenDirector'}))]


@pytest.mark.anyio
@pytest.mark.parametrize('failure', ['submission-refused', 'upload-refused', 'upload-unreadable', 'upload-lost'])
async def test_a_job_that_ended_before_its_start_is_not_sent_later(tmp_path, video_bytes, failure):
    refused = refusal(402, 'insufficient_ink')
    cloud = Cloud(video_bytes, [refused] if failure == 'submission-refused' else ())
    uploads = {'upload-refused': refused, 'upload-unreadable': httpx.Response(200, text='<html>Welcome</html>')}

    def handle(request):
        if request.url.path == '/v1/files' and failure == 'upload-lost':
            raise httpx.ReadTimeout('response lost', request=request)
        return uploads[failure] if request.url.path == '/v1/files' and failure in uploads else cloud(request)

    app = App(tmp_path, handle)
    await app.generate()
    assert app.job.recovery == 'retry' and not app.job.resumeAllowed
    posted, app.handle = len(cloud.posted), cloud
    await app.restart()
    assert len(cloud.posted) == posted == (failure == 'submission-refused')


@pytest.mark.anyio
@pytest.mark.parametrize(('path', 'posts'), [('/v1/files', 1), ('/v1/video/generations', 2)])
async def test_a_job_cut_by_closing_the_application_goes_on_at_the_next_start(tmp_path, video_bytes, path, posts):
    cloud = Cloud(video_bytes)
    app = App(tmp_path, cloud)
    await app.generate_and_close(path)
    assert (app.job.status, app.job.recovery) == ('interrupted', 'submit')
    await app.restart()
    assert app.job.status == 'succeeded'
    assert len(cloud.posted) == posts and cloud.posted[0] == cloud.posted[-1]


@pytest.mark.anyio
@pytest.mark.parametrize('action', ['restart', 'resume'])
async def test_a_request_that_could_not_connect_is_sent_later(tmp_path, video_bytes, action):
    cloud = Cloud(video_bytes, [httpx.ConnectError('no route')])
    app = App(tmp_path, cloud)
    await app.generate()
    assert app.job.resumeAllowed and app.job.errorDetails.providerCode == 'submission_not_sent'
    await getattr(app, action)()
    assert app.job.status == 'succeeded'
    assert [key for key, _ in cloud.posted] == [str(app.job.id)] * 2


@pytest.mark.anyio
@pytest.mark.parametrize('cut', [httpx.ReadTimeout('response lost'), OSError('local failure'), None])
@pytest.mark.parametrize('problem', [FileNotFoundError('missing.pem'), ValueError('unknown proxy scheme'), ImportError('no SOCKS support')])
async def test_a_repeat_that_fails_on_this_machine_stays_unconfirmed(tmp_path, video_bytes, monkeypatch, cut, problem):
    cloud = Cloud(video_bytes, [cut] if cut else ())
    app = App(tmp_path, cloud)
    await (app.generate() if cut else app.generate_and_close('/v1/video/generations'))
    with monkeypatch.context() as patch:
        patch.setattr(httpx, 'AsyncClient', Mock(side_effect=problem))
        await app.restart()
        await app.resume()
    assert app.job.errorDetails.category == 'submission_unknown' and app.job.resumeAllowed
    await app.restart()
    assert len(cloud.posted) == 1
    await app.resume()
    assert app.job.status == 'succeeded'
    assert len(cloud.posted) == 2 and cloud.posted[0] == cloud.posted[1]


@pytest.mark.anyio
async def test_a_clip_above_the_save_limit_is_saved_once_the_limit_is_raised(tmp_path, video_bytes):
    padding = 50 * 1024 * 1024
    cloud = Cloud(video_bytes + padding.to_bytes(4, 'big') + b'free' + bytes(padding - 8))
    app = App(tmp_path, cloud)
    await app.set_save_limit(50)
    await app.generate()
    assert app.job.errorDetails.videoSaveLimit.limitBytes == padding and app.job.resumeAllowed
    await app.set_save_limit(51)
    await app.resume()
    assert app.job.status == 'succeeded' and len(cloud.posted) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('interruption', ['submission', 'download', 'download-deleted'])
async def test_interrupted_job_is_recovered_without_a_second_charge(tmp_path, video_bytes, interruption):
    cloud = Cloud(video_bytes, [httpx.ReadTimeout('response lost'), httpx.ConnectError('no route')] if interruption == 'submission' else ())
    interrupted = []

    def handle(request):
        if request.url.host != 'loopling.ai' and interruption != 'submission' and not interrupted:
            interrupted.append(request)
            raise httpx.ReadTimeout('download interrupted', request=request)
        return cloud(request)

    app = App(tmp_path, handle)
    await app.generate()
    assert app.job.recovery == ('submit' if interruption == 'submission' else 'remote')
    if interruption == 'submission':
        await app.restart()
        assert len(cloud.posted) == 1
        await app.resume()
        await app.restart()
        assert (len(cloud.posted), app.job.errorDetails.category) == (2, 'submission_unknown')
    if interruption == 'download-deleted':
        app.configs.delete(app.model['id'])
    await app.resume()
    assert app.job.status == 'succeeded', app.job
    assert {key for key, _ in cloud.posted} == {str(app.job.id)}
    assert len(cloud.posted) == (3 if interruption == 'submission' else 1)
