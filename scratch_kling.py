"""Scratch check, not part of the pull request: what follows from Kling's first answer to a submission, on whichever tree it runs.

Run from the repository root, with the packages and the test helpers on the path:
PYTHONPATH=packages/core/src:apps/api/src:tests/support:tests/python/creation:tests/python/canvas:tests/python/providers \
  python -m pytest -q -s -c pyproject.toml --rootdir=. <this file>
"""
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from opendirector.agent.decisions import receipt_outcome
from opendirector.application.creation.creation_generation import CreationGeneration
from opendirector.application.creation.creation_node_versions import blocking_version_jobs
from opendirector.domain.creation.commands import parse_command
from opendirector.domain.projects import ProjectError
from opendirector.integrations.generation_errors import provider_failure, transport_failure
from opendirector.integrations.providers import GenerationProviders
from opendirector.wiring import configure_runtime
from test_creation_canvas_service import project  # noqa: F401
from test_kling_video import (  # noqa: F401
    ModelConfigs, config, generation_command, new_project, resolve_kling_cdn, settled, ver, video_bytes)
from test_pipeline import StubProvider, _make_runtime, _make_text_node, _wait_pipeline

pytestmark = pytest.mark.cpu
configure_runtime()


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.mark.anyio
@pytest.mark.parametrize(('status', 'code'), [
    (502, None), (504, 5002), (200, 5000), (400, 5000), (422, 5000), (408, 5000), (408, None), (200, 1302), (503, 1302)])
async def test_finalize_again(tmp_path, video_bytes, status, code):  # noqa: F811
    projects, pid, session = owned = new_project(tmp_path)
    configs, selected = ModelConfigs(tmp_path), config('kling-4.5-preview')
    model = configs.save('video', selected['url'], selected['modelId'], selected['apiKey'], protocol='kling_video')

    def handle(request):
        if request.method == 'POST' and request.url.path.startswith('/draft-to-video/'):
            return httpx.Response(status, json={'code': code} if code else {})
        if request.method == 'POST':
            return httpx.Response(200, json=dict(code=0, data=dict(id='draft', status='submitted')))
        if request.headers['host'] == 'cdn.example.test':
            return httpx.Response(200, content=video_bytes)
        output = dict(type='video', id='output-123', expires_at=1999900000000, url='https://cdn.example.test/video.mp4')
        return httpx.Response(200, json=dict(code=0, data=[dict(id=request.url.params['task_ids'], status='succeeded', outputs=[output])]))

    def finalize():
        snapshot = projects.snapshot(pid)
        spec, item = snapshot.generationSpecs[-1], snapshot.canvasItems[-1]
        return parse_command(dict(commandId=uuid4(), projectId=pid, type='generation.submit',
            expectedVersions=[ver('generation_spec', spec), ver('canvas_item', item)],
            payload=dict(specId=spec.id, expectedSpecRevision=spec.revision, originItemId=item.id,
                         sourceDraftJobId=snapshot.jobs[0].id, adoptionPolicy='candidate_only')))

    runner = CreationGeneration(projects, configs)
    runner.provider = GenerationProviders(runner.store, httpx.MockTransport(handle), poll_interval=0)
    try:
        draft = generation_command(owned, model, parameters=dict(resolution='480P', durationSeconds=3, aspectRatio='4:3'))
        assert (await runner.execute(draft, session=session)).status == 'accepted'
        await settled(runner)
        assert (await runner.execute(finalize(), session=session)).status == 'accepted'
        await settled(runner)
        answered = projects.snapshot(pid).jobs[-1]
        issues = [issue.code for issue in runner.prepare(finalize(), session=session).issues]
        category = answered.errorDetails.category if answered.errorDetails else f'{answered.status}, no details'
        meaning = {'draft_final_exists': 'refused for good', 'submission_unknown': 'possible after a confirmation'}
        print(f'\n[final answered with HTTP {status}, code {code}] saved as {category}; the same draft again: '
              + (' '.join(meaning.get(issue, issue) for issue in issues) if issues else 'possible without a confirmation'))
    finally:
        await runner.close()


@pytest.mark.anyio
@pytest.mark.parametrize('then', ['Retry', 'a new run'])
@pytest.mark.parametrize('answer', ['HTTP 502', 'code 5000 in HTTP 200', 'no answer, timeout'])
async def test_pipeline(project, answer, then):  # noqa: F811
    class Failing(StubProvider):
        async def generate(self, config, task, submitted):  # noqa: F811
            self.calls.append(task['prompt'])
            if len(self.calls) == 1:
                raise {'HTTP 502': lambda: provider_failure({}, stage='submit', http_status=502, provider='kling'),
                       'code 5000 in HTTP 200': lambda: provider_failure({'code': 5000}, stage='submit', http_status=200, provider='kling'),
                       'no answer, timeout': lambda: transport_failure('submit', timeout=True)}[answer]()
            return 'md', b'second'

    store, pid, session = project
    provider = Failing()
    generation, pipelines, model = _make_runtime(project, provider)
    node, _ = _make_text_node(project, model, 'one')
    selection = {'scope': {'kind': 'selection', 'itemIds': [node.id]}}
    try:
        start = parse_command(dict(type='pipeline.start', projectId=pid, commandId=uuid4(), payload=selection))
        await generation.execute(start, session=session)
        assert (await _wait_pipeline(pipelines, pid, start.commandId))['status'] == 'failed'
        snapshot = store.snapshot(pid)
        job, = snapshot.jobs
        item = next(row for row in snapshot.canvasItems if row.id == node.id)
        receipt = receipt_outcome(dict(status='accepted', jobIds=[str(job.id)]), {str(job.id): job}, Path('/nonexistent'))
        if then == 'Retry':
            print(f'\n[pipeline step, {answer}] saved as {job.errorDetails.category}; blocks an older version of the node: '
                  f'{bool(blocking_version_jobs(snapshot, item))}; agent receipt: {receipt}')
            command = parse_command(dict(type='pipeline.retry', projectId=pid, commandId=uuid4(), payload=dict(executionId=start.commandId)))
            watched = start.commandId
        else:
            command = parse_command(dict(type='pipeline.start', projectId=pid, commandId=uuid4(), payload=selection))
            watched = command.commandId
        try:
            await generation.execute(command, session=session)
            state = await _wait_pipeline(pipelines, pid, watched)
            print(f'\n[pipeline step, {answer}] {then}: {state["status"]}, submissions in all: {len(provider.calls)}')
        except ProjectError as error:
            print(f'\n[pipeline step, {answer}] {then}: refused with {error.code}, submissions in all: {len(provider.calls)}')
    finally:
        await pipelines.close()
        await generation.close()
