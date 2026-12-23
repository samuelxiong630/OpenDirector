from typing import NamedTuple

from ..projects import ProjectError


BASE = 'https://loopling.ai/v1'
PROTOCOL = 'loopling'
PROFILE = 'loopling-video'
RATIOS = ('21:9', '16:9', '4:3', '1:1', '3:4', '9:16')
FRAMES = ('first_frame', 'last_frame')
IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = frozenset({'image/jpeg', 'image/png', 'image/webp', 'image/gif'})


class VideoModel(NamedTuple):
    resolutions: tuple[str, ...]
    seconds: tuple[int, int]
    prompt: int = 15000
    ratios: tuple[str, ...] = RATIOS
    frames: tuple[str, ...] = FRAMES
    silent: bool = False
    two_frame_seconds: int | None = None


MODELS = {
    'pixverse-v7': VideoModel(('480P', '720P', '1080P', '2K'), (4, 60), 20000,
                              ('21:9', '16:9', '3:2', '4:3', '1:1', '3:4', '2:3', '9:16'), FRAMES[:1], silent=True),
    'omni-1.2-flash': VideoModel(('720P', '1080P', '4K'), (3, 15), ratios=('16:9', '9:16'), two_frame_seconds=10),
    'seedance-2.6': VideoModel(('720P', '1080P', '4K'), (4, 30), silent=True),
    'seedance-2.6-flash': VideoModel(('480P', '720P', '1080P'), (4, 30), silent=True),
    'muse-video-2': VideoModel(('720P',), (4, 30), 10000, frames=FRAMES[:1]),
    'kling-4.5': VideoModel(('480P', '1080P'), (3, 45), 22000),
    'kling-4.0': VideoModel(('720P', '1080P'), (4, 30), 11000, ratios=('21:9', '16:9', '1:1', '9:16'), silent=True),
    'seedance-2.0-mini': VideoModel(('480P', '720P'), (4, 15), silent=True),
    'happywan': VideoModel(('480P', '720P', '1080P'), (2, 45), 25000, silent=True),
    'magi-2': VideoModel(('1080P',), (4, 30), frames=()),
    'seedance-2.5-flash': VideoModel(('480P', '720P'), (4, 30), silent=True),
    'seedance-2.5': VideoModel(('480P', '720P', '1080P', '4K'), (4, 30), silent=True),
    'seedance-2.0': VideoModel(('480P', '720P', '1080P', '4K'), (4, 15), silent=True),
    'seedance-2.0-fast': VideoModel(('480P', '720P'), (4, 15), silent=True),
}


def validate_model(config):
    if config['kind'] != 'video' or config['modelId'] not in MODELS or config['url'].rstrip('/') != BASE:
        raise ProjectError('请选择 loopling 支持的视频模型，并使用官方 API 地址和 API Key。', 422, code='loopling_model')
    return MODELS[config['modelId']]


def capabilities(model_id):
    model = validate_model({'kind': 'video', 'modelId': model_id, 'url': BASE})
    minimum, maximum = model.seconds
    return {'outputs': [{'resolution': label, 'durations': list(range(minimum, maximum + 1))} for label in model.resolutions],
            'defaultResolution': '720P' if '720P' in model.resolutions else '1080P', 'defaultDuration': 5, 'dimensionStep': 2}


def output_error():
    return ProjectError('所选 loopling 模型不支持该分辨率、时长、画幅或音频选项。', 422, code='loopling_output')


def validate_outputs(value, model_id):
    allowed = {item['resolution']: item['durations'] for item in capabilities(model_id)['outputs']}
    if any(not set(item['durations']) <= set(allowed.get(item['resolution'], ()))
           or item.get('width') is not None or item.get('height') is not None for item in value['outputs']):
        raise output_error()


def parameters(config, intent, images):
    model = validate_model(config)
    published = config.get('videoCapabilities') or capabilities(config['modelId'])
    validate_outputs(published, config['modelId'])
    outputs = {item['resolution']: item['durations'] for item in published['outputs']}
    seconds = intent.get('durationSeconds', published['defaultDuration'])
    resolution = intent.get('resolution', 'auto')
    if resolution == 'auto':
        resolution = published['defaultResolution']
        if seconds not in outputs.get(resolution, ()):
            resolution = next((label for label, durations in outputs.items() if seconds in durations), None)
    ratio = intent.get('aspectRatio') or ('adaptive' if images else '16:9')
    audio = intent.get('generateAudio', True)
    if (seconds not in outputs.get(resolution, ()) or ratio not in (*model.ratios, 'adaptive')
            or audio is not True and not (audio is False and model.silent)):
        raise output_error()
    if images > 1 and model.two_frame_seconds and seconds > model.two_frame_seconds:
        raise ProjectError('所选 loopling 模型同时使用首尾帧时，时长最多 10 秒。', 422, code='loopling_frame_duration')
    return {'duration': int(seconds), 'resolution': resolution, 'ratio': ratio, 'generate_audio': audio}
