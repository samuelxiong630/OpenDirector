# Generate video with loopling

[中文](loopling-video.zh-CN.md)

In **Settings → Model connections → Video → Add service**, select **loopling**, enter an API key from [loopling.ai/developers/keys](https://loopling.ai/developers/keys) and enable the models you want. The Base URL is `https://loopling.ai/v1`. Your key is sent to this address only. loopling bills your account for each video.

Select the saved model in a video node, enter a prompt and generate. For image-to-video, select the first/last-frame mode and fill the first-frame slot. A last frame is optional where the model accepts one.

| Model ID | Resolution | Seconds | Frames | Sound can be turned off |
| --- | --- | --- | --- | --- |
| `pixverse-v7` | 480p, 720p, 1080p, 2K | 4–60 | First | Yes |
| `omni-1.2-flash` | 720p, 1080p, 4K | 3–15, or 3–10 with both frames | First, last | No |
| `seedance-2.6` | 720p, 1080p, 4K | 4–30 | First, last | Yes |
| `seedance-2.6-flash` | 480p, 720p, 1080p | 4–30 | First, last | Yes |
| `muse-video-2` | 720p | 4–30 | First | No |
| `kling-4.5` | 480p, 1080p | 3–45 | First, last | No |
| `kling-4.0` | 720p, 1080p | 4–30 | First, last | Yes |
| `seedance-2.0-mini` | 480p, 720p | 4–15 | First, last | Yes |
| `happywan` | 480p, 720p, 1080p | 2–45 | First, last | Yes |
| `magi-2` | 1080p | 4–30 | None | No |
| `seedance-2.5-flash` | 480p, 720p | 4–30 | First, last | Yes |
| `seedance-2.5` | 480p, 720p, 1080p, 4K | 4–30 | First, last | Yes |
| `seedance-2.0` | 480p, 720p, 1080p, 4K | 4–15 | First, last | Yes |
| `seedance-2.0-fast` | 480p, 720p | 4–15 | First, last | Yes |

Models accept 21:9, 16:9, 4:3, 1:1, 3:4 and 9:16, except `omni-1.2-flash` (16:9 and 9:16) and `kling-4.0` (21:9, 16:9, 1:1 and 9:16). `pixverse-v7` also accepts 3:2 and 2:3. With a first frame and an automatic aspect ratio, the clip takes the shape of the frame, or the closest one the model renders. Without a frame, automatic means 16:9. Prompts allow up to 15,000 characters, or 10,000 on `muse-video-2`, 11,000 on `kling-4.0` and 20,000 on `pixverse-v7`. `kling-4.5` and `happywan` take longer prompts, but OpenDirector's general limit of 20,000 applies. OpenDirector always needs a prompt, also for models that loopling lists with `prompt_required: false`.

OpenDirector accepts JPEG, PNG, WebP and GIF frames up to 20 MB, with sides of 300–6000 pixels and a width-to-height ratio of 0.4–2.5. It uploads them to your loopling account, which keeps a file for 7 days after its last use. Each generation request names `OpenDirector` as its client and carries no information about you beyond the prompt, frames and settings.

## Recovery

- If the connection drops during submission, or loopling answers with HTTP 409 or 500, open **Generation history** and select **Check the original task again**. OpenDirector repeats the saved request with its original idempotency key, so the same video is not generated twice. If loopling refuses the repeat, for example because the balance is empty, the entry shows the reason: correct it and select the button again. Keep the same API key: loopling ties the idempotency key to it and keeps it for as long as that API key exists.
- If you close OpenDirector during the request, it repeats the request at the next start. If you close it while a frame is uploading, the job starts over at the next start, because nothing had been requested yet. If the generation request could not connect, nothing was requested either: the same button sends it, and so does the next start.
- After a crash in a job's first attempt, during the upload or the request, the next start sends nothing and the entry stays at **Generating**. Select **Cancel cloud task** and generate again. A request that had already left may still be completed and charged. After a crash in a later attempt, the next start tries again by itself.
- An error returned by loopling before a task exists, such as an insufficient balance or a rejected prompt, is final and is not charged. The same goes for a failed frame upload. Correct the cause and generate again.
- An accepted task keeps its ID. Resuming it checks its status and downloads the result again without a new charge. OpenDirector waits as long as loopling allows for the task, plus one minute, and starts that time again when you resume.
- A clip is saved if it is no larger than **Settings → General → Generated video save limit**, 256 MiB by default. For a larger one, raise the limit and select **Resume original task** in **Generation history**. The same clip is downloaded without a new charge.
- Stopping an accepted task asks loopling to cancel it. A task that has already started may finish and be charged, and so may a request that was still open when you stopped.

API reference, accessed 2026-12-25: [Create a video generation](https://loopling.ai/developers/docs/create-video-generation) · [Errors](https://loopling.ai/developers/docs/errors) · [Idempotency](https://loopling.ai/developers/docs/idempotency) · [Models](https://loopling.ai/v1/models)
