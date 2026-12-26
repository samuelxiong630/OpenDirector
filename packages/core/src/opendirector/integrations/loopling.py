import asyncio
from datetime import datetime
import hashlib
from io import BytesIO
import json
import re
import time
from urllib.parse import urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

from opendirector.domain.generation import GenerationError
from opendirector.domain.input_rules import input_rules
from opendirector.domain.projects import ProjectError
from opendirector.domain.providers.loopling import BASE, IMAGE_TYPES, validate_model
from opendirector.domain.references import project_content
from opendirector.integrations.downloads import PendingDownload
from opendirector.integrations.generation_errors import protocol_failure, provider_failure, transport_failure
from opendirector.integrations.http_settings import MODEL_HTTP_HOOKS, auth_headers, trust_environment
from opendirector.integrations.reference_inputs import image_type, references, reference_text
from opendirector.integrations.volcengine import VolcengineGeneration, bounded
from opendirector.media.probe import require_ffprobe
from opendirector.ports.execution import report_generation_activity


GENERATIONS = BASE + '/video/generations'
DEADLINE_GRACE_SECONDS = 60


def _generation_id(value, stage):
    if not isinstance(value, str) or not re.fullmatch(r'vgen_[A-Za-z0-9_-]{1,128}', value):
        raise protocol_failure(stage)
    return value


def _seconds_allowed(value):
    try:
        created, deadline = (datetime.fromisoformat(value[key]) for key in ('created_at', 'deadline_at'))
    except KeyError:
        return float('inf')
    return (deadline - created).total_seconds() + DEADLINE_GRACE_SECONDS


class LooplingGeneration(VolcengineGeneration):
    def __init__(self, store, transport=None, poll_interval=3, retry_delays=(.5, 1)):
        super().__init__(store, transport, poll_interval, retry_delays)
        self.upload = asyncio.Lock()

    def validate(self, kind, config):
        validate_model({**config, 'kind': kind})
        require_ffprobe()

    def prepare_inputs(self, project_id, task, config, *, complete=True):
        self.validate(task['kind'], config)
        rules = input_rules(config)
        source = {str(meta['id']): (blob, meta, kind) for blob, meta, kind in references(self.store, project_id, task['referenceIds'])}
        bindings = task.get('referenceRoles') or [{'assetId': key, 'role': 'reference'} for key in source]
        image_count = sum(source[item['assetId']][2] == 'image' for item in bindings)
        frames, manifest, texts = {}, [], []
        for binding in bindings:
            asset_id, role = binding['assetId'], binding['role']
            blob, meta, kind = source[asset_id]
            if kind == 'text':
                texts.append(reference_text(blob))
                role = 'text'
            else:
                if role == 'reference' and image_count == 1:
                    role = 'first_frame'
                if kind != 'image' or role not in rules['frameRoles'] or role in frames:
                    raise ProjectError('所选 loopling 模型不支持该帧槽位，或首尾帧不完整。每个槽位使用一张图片，尾帧需要搭配首帧。',
                                       422, code='loopling_frames')
                mime = image_type(blob)
                try:
                    with Image.open(BytesIO(blob)) as image:
                        image.load()
                        width, height = image.size
                except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                    mime = None
                if (mime not in IMAGE_TYPES or len(blob) > rules['imageBytes'] or min(width, height) < 300
                        or max(width, height) > 6000 or not .4 <= width / height <= 2.5):
                    raise ProjectError('图片需为有效的 JPEG、PNG、WebP 或 GIF，不超过 20 MB，边长 300–6000 像素，宽高比 0.4–2.5。',
                                       422, code='loopling_image')
                frames[role] = (blob, mime)
            manifest.append(dict(assetId=asset_id, fingerprint=meta['fingerprint'], kind=kind, role=role, transmission='content'))
        if 'last_frame' in frames and 'first_frame' not in frames:
            raise ProjectError('所选 loopling 模型不支持该帧槽位，或首尾帧不完整。每个槽位使用一张图片，尾帧需要搭配首帧。',
                               422, code='loopling_frames')
        prompt = task['prompt'] if task.get('promptContent') is None else project_content(task['promptContent'])[0]
        prompt = prompt + ''.join('\n' + text for text in texts) if prompt.strip() else '\n'.join(texts)
        if complete and (not prompt.strip() or len(prompt) > rules['maxPromptCharacters']):
            raise ProjectError('请填写提示词，长度不超过所选 loopling 模型的上限。', 422, code='loopling_prompt')
        return dict(prompt=prompt, frames=frames, references=manifest)

    async def _payload(self, client, config, task):
        prepared = await asyncio.to_thread(self.prepare_inputs, task['projectId'], task, config)
        frozen = task['parameters']
        body = dict(model=config['modelId'], prompt=prepared['prompt'], duration=frozen['duration'],
                    resolution=frozen['resolution'].lower(), metadata={'client': 'OpenDirector'})
        if frozen['ratio'] != 'adaptive':
            body['aspect_ratio'] = frozen['ratio']
        if not frozen['generate_audio']:
            body['generate_audio'] = False
        for role, (blob, mime) in prepared['frames'].items():
            async with self.upload:
                value = await self._retry_read(lambda: self._json(client, config, 'POST', BASE + '/files', 'prepare',
                    files={'file': ('frame.' + mime.split('/')[1], blob, mime)}))
            if not isinstance(value.get('id'), str) or not value['id'].startswith('file_'):
                raise protocol_failure('prepare')
            body[role + '_url'] = value['id']
        return body

    async def _json(self, client, config, method, url, stage, **kwargs):
        async with client.stream(method, url, headers=auth_headers(config), **kwargs) as response:
            value = json.loads(await bounded(response, stage=stage, secrets=(config['apiKey'],), limit=1024 * 1024))
            if not isinstance(value, dict):
                raise protocol_failure(stage)
            return value

    async def _submit(self, client, config, record, replay):
        async with client.stream('POST', GENERATIONS, json=record['payload'],
                headers={**auth_headers(config), 'Idempotency-Key': record['key']}) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk[:max(0, 1024 * 1024 - len(body))])
        try:
            value = json.loads(body)
        except ValueError:
            value = None
        value = value if isinstance(value, dict) else {}
        if response.is_success:
            return _generation_id(value.get('id'), 'submit')
        failure = provider_failure(value, stage='submit', headers=response.headers,
                                   http_status=response.status_code, secrets=(config['apiKey'],))
        error = value.get('error')
        refused = isinstance(error, dict) and error.get('type') and error.get('message') and response.status_code not in {409, 500}
        if refused and not replay:
            raise failure
        unknown = transport_failure('submit')
        kept = {'category'} if refused else {'category', 'message', 'suggestion'}
        raise GenerationError(failure.details.model_copy(update=unknown.details.model_dump(include=kept)), status=unknown.status)

    async def generate(self, config, task, submitted, *, result_ready=None, recovery_cache=None):
        self.validate(task['kind'], config)
        if recovery_cache is None:
            raise protocol_failure('prepare')
        stage, external_id = 'prepare', task.get('externalTaskId')
        credential = hashlib.sha256(config['apiKey'].encode()).hexdigest()
        try:
            async with httpx.AsyncClient(event_hooks=MODEL_HTTP_HOOKS, transport=self.transport,
                    trust_env=trust_environment(BASE, config=config), timeout=httpx.Timeout(240, connect=15), follow_redirects=False) as client:
                if external_id is None:
                    record = await asyncio.to_thread(recovery_cache.submission)
                    replay = record is not None and record['payload'] is not None
                    if not replay:
                        record = dict(key=task['id'], credential=credential, payload=None)
                        await asyncio.to_thread(recovery_cache.save_submission, record)
                        record['payload'] = await self._payload(client, config, task)
                        await asyncio.to_thread(recovery_cache.save_submission, record)
                    stage = 'submit'
                    if record['credential'] != credential:
                        raise protocol_failure(stage, message='原请求使用的 loopling API Key 已变化，请恢复原 Key 后再恢复任务。')
                    try:
                        external_id = await self._submit(client, config, record, replay)
                    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                        if replay:
                            raise transport_failure(stage) from None
                        await asyncio.to_thread(recovery_cache.clear)
                        raise
                    await submitted(external_id)
                stage = 'poll'
                url = f'{GENERATIONS}/{_generation_id(external_id, stage)}'
                started = time.monotonic()
                while True:
                    value = await self._retry_read(lambda: self._json(client, config, 'GET', url, stage))
                    status = value.get('status')
                    if value.get('id') != external_id or status not in {'queued', 'running', 'succeeded', 'failed', 'cancelled'}:
                        raise protocol_failure(stage)
                    if status in {'failed', 'cancelled'}:
                        raise provider_failure(value, stage=stage, http_status=200, secrets=(config['apiKey'],))
                    if status == 'succeeded':
                        break
                    if time.monotonic() - started > _seconds_allowed(value):
                        raise transport_failure(stage, timeout=True)
                    report_generation_activity(stage=status)
                    await asyncio.sleep(max(self.poll_interval, (value.get('estimated_seconds') or 0) / 10))
            result = value['video']['url']
            if urlsplit(result).scheme != 'https':
                raise protocol_failure('download')
            if result_ready:
                pending = await result_ready('mp4', result)
                if isinstance(pending, PendingDownload):
                    return 'mp4', pending
            return await self.resume_result(config, 'mp4', result)
        except httpx.TimeoutException as failure:
            raise transport_failure(stage, timeout=True, kind=type(failure).__name__) from None
        except httpx.HTTPError as failure:
            raise transport_failure(stage, kind=type(failure).__name__) from None
        except (ValueError, TypeError, KeyError, AttributeError):
            raise protocol_failure(stage) from None

    async def resume_result(self, config, suffix, url, *, recovery_cache=None):
        return await super().resume_result(config, suffix, url, public_only=True, video_cache=recovery_cache)

    async def cancel(self, config, external_id):
        try:
            async with httpx.AsyncClient(event_hooks=MODEL_HTTP_HOOKS, transport=self.transport,
                    trust_env=trust_environment(BASE, config=config), timeout=15, follow_redirects=False) as client:
                value = await self._json(client, config, 'POST', f"{GENERATIONS}/{_generation_id(external_id, 'cancel')}/cancel", 'cancel')
        except httpx.TimeoutException:
            raise transport_failure('cancel', timeout=True) from None
        except httpx.HTTPError:
            raise transport_failure('cancel') from None
        except ValueError:
            raise protocol_failure('cancel') from None
        return 'confirmed' if value.get('status') == 'cancelled' else None
