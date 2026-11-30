"""通过 OpenAI SDK 调用 JOJO 视频任务，并保存本地 MP4。"""

import math
import os
import shutil
import subprocess
from json import JSONDecodeError
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit
from urllib.request import urlopen

from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, OpenAI
from pydantic import BaseModel, Field, ValidationError

from server.schema import GeneratedImage, ImageReference
from server.storage import AssetStore


class VideoGenerationError(RuntimeError):
    """以稳定错误码向工作流报告视频服务异常。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class VideoResult(BaseModel):
    url: str = Field(min_length=1)


class VideoTask(BaseModel):
    task_id: str = Field(min_length=1)
    status: Literal["pending", "processing", "completed", "failed"]
    data: list[VideoResult] | None = None
    error: dict | str | None = None

    @property
    def video_url(self) -> str | None:
        if self.status == "completed" and self.data:
            return self.data[0].url
        return None


class VideoService:
    def __init__(self, store: AssetStore):
        self.store = store

    def submit(self, job: dict) -> str:
        model = self._required_env("ARK_VIDEO_MODEL")
        image_urls = job.get("image_urls")
        if image_urls is None:
            image_urls = [self._frame_url(frame) for frame in job.get("frames", [])]
        if not isinstance(image_urls, list) or len(image_urls) > 2:
            raise ValueError("image_urls 应为按首帧、尾帧顺序排列的列表，最多两项")
        for url in image_urls:
            if not isinstance(url, str) or not self._is_http_url(url):
                raise ValueError("参考图片必须使用 JOJO 可访问的 HTTP(S) 直链")

        prompt = job["prompt"]
        if len(image_urls) == 1:
            prompt += "\n使用参考图1作为首帧。"
        elif len(image_urls) == 2:
            prompt += "\n使用参考图1作为首帧，参考图2作为尾帧。"
        body = {
            "model": model,
            "prompt": prompt,
            "size": job["ratio"],
            "duration": job["duration"],
            "resolution": os.getenv("VIDEO_RESOLUTION", "720p").strip().lower(),
            "generate_audio": False,
        }
        if image_urls:
            body["image_urls"] = image_urls

        response = self._request("/videos", body=body)
        task_id = response.get("task_id") if isinstance(response, dict) else None
        if not isinstance(task_id, str) or not task_id.strip():
            raise VideoGenerationError("invalid_response", "创建视频响应缺少 task_id")
        return task_id

    def query(self, task_id: str) -> VideoTask:
        if not task_id.strip() or task_id in {".", ".."}:
            raise ValueError("无效的视频 task_id")
        response = self._request(f"/tasks/{quote(task_id, safe='')}")
        try:
            return VideoTask.model_validate(response)
        except ValidationError as exc:
            raise VideoGenerationError("invalid_response", "视频任务响应格式无效") from exc

    def _request(self, path: str, *, body: dict | None = None) -> object:
        try:
            with self._client() as client:
                if body is None:
                    return client.get(path, cast_to=object)
                return client.post(path, body=body, cast_to=object)
        except APITimeoutError as exc:
            raise VideoGenerationError("request_timeout", "视频服务请求超时") from exc
        except APIConnectionError as exc:
            raise VideoGenerationError(
                "provider_unavailable", "无法连接视频服务"
            ) from exc
        except APIStatusError as exc:
            payload = exc.body if isinstance(exc.body, dict) else {}
            provider_error = payload.get("error") if payload else exc.body
            if isinstance(provider_error, dict):
                payload = provider_error
            if body is None and (
                exc.status_code == 404
                or "task_not_exist"
                in (exc.code, payload.get("code"), payload.get("message"), provider_error)
            ):
                raise VideoGenerationError("task_not_found", "视频任务不存在") from exc
            errors = {
                400: ("request_rejected", "视频请求被平台拒绝，请检查参数与内容"),
                401: ("authentication_failed", "视频服务鉴权失败"),
                403: ("permission_denied", "没有视频接口调用权限"),
                408: ("request_timeout", "视频服务请求超时"),
                410: ("result_expired", "视频任务结果已过期"),
                422: ("request_rejected", "视频请求被平台拒绝，请检查参数与内容"),
                429: ("rate_limited", "视频服务限流"),
                503: ("provider_unavailable", "视频服务暂时不可用"),
            }
            code, message = errors.get(
                exc.status_code, ("provider_error", "视频服务返回错误")
            )
            raise VideoGenerationError(code, message) from exc
        except JSONDecodeError as exc:
            raise VideoGenerationError(
                "invalid_response", "视频服务返回了无效 JSON"
            ) from exc
        except APIError as exc:
            raise VideoGenerationError("provider_error", "视频服务返回错误") from exc

    def _frame_url(self, frame: dict | ImageReference) -> str:
        reference = ImageReference.model_validate(frame)
        self.store.read_reference(reference)
        image_path = (self.store.project_root / reference.local_path).resolve()
        metadata_path = image_path.with_suffix(".json").resolve()
        if not metadata_path.is_relative_to(self.store.output_root):
            raise ValueError("参考图元数据必须位于当前项目 outputs 中")
        if not metadata_path.is_file():
            raise ValueError("参考图缺少元数据，请通过 image_urls 提供可访问的直链")
        image = GeneratedImage.model_validate_json(metadata_path.read_bytes())
        if image.local_path != reference.local_path or not image.remote_url:
            raise ValueError("参考图缺少匹配的远程链接，请通过 image_urls 提供直链")
        return image.remote_url

    @staticmethod
    def _required_env(name: str) -> str:
        value = os.getenv(name, "").strip()
        if not value:
            raise ValueError(f"缺少视频服务环境变量 {name}")
        return value

    @staticmethod
    def _is_http_url(url: str) -> bool:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)

    def _client(self) -> OpenAI:
        api_key = self._required_env("ARK_VIDEO_API_KEY")
        base_url = self._required_env("ARK_VIDEO_BASE_URL").rstrip("/")
        parsed = urlsplit(base_url)
        if not self._is_http_url(base_url) or parsed.query or parsed.fragment:
            raise ValueError("ARK_VIDEO_BASE_URL 必须是有效的 HTTP(S) API 地址")
        if not parsed.path:
            base_url += "/v1"

        timeout = float(os.getenv("VIDEO_TIMEOUT_SECONDS", "60"))
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("VIDEO_TIMEOUT_SECONDS 必须是有限正数")
        return OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=0,
        )

    def download(self, url: str, folder: str, shot_id: str) -> str:
        directory = self.store.output_root / "videos" / folder
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{shot_id}.mp4"
        partial = path.with_suffix(".part")
        try:
            with urlopen(url, timeout=60) as response, partial.open("wb") as file:
                shutil.copyfileobj(response, file)
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)
        return path.relative_to(self.store.project_root).as_posix()

    def compose(self, folder: str, paths: list[str]) -> str:
        directory = self.store.output_root / "videos" / folder
        manifest = directory / "concat.txt"
        manifest.write_text("".join(f"file '{Path(path).name}'\n" for path in paths))
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                manifest.name,
                "-c",
                "copy",
                "final.part.mp4",
            ],
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
        )
        final = directory / "final.mp4"
        (directory / "final.part.mp4").replace(final)
        return final.relative_to(self.store.project_root).as_posix()
