"""局部单帧重做：准备新版本、动态派发与生成。"""

from typing import TypedDict

from langgraph.types import Send

from server.schema import Asset, FrameRedoItem, ImageGenerationRequest
from server.services.image import ImageGenerationError, ImageGenerator
from server.states import ComicDramaState

from .helpers import frame_key, redo_request


class FrameRedoInput(TypedDict):
    redo_task: dict


def prepare_frame_redos(state: ComicDramaState) -> dict:
    index = dict(state["frame_index"])
    counts = dict(state.get("frame_redo_counts", {}))
    tasks = []
    for raw in state["pending_frame_redos"]:
        item = FrameRedoItem.model_validate(raw)
        key = frame_key(item.shot_id, item.frame_type)
        previous = ImageGenerationRequest.model_validate(index[key])
        request = redo_request(previous, item)
        tasks.append(
            {
                "key": key,
                "request": request.model_dump(mode="json"),
                "previous_request_id": previous.request_id,
            }
        )
        index[key] = request.model_dump(mode="json")
        counts[key] = counts.get(key, 0) + 1
    if not tasks:
        raise ValueError("重做计划不能为空")
    return {
        "frame_index": index,
        "frame_redo_counts": counts,
        "frame_redo_tasks": tasks,
        "pending_frame_redos": [],
        "approved_frames": {},
        "current_stage": "frames_regenerating",
        "events": [f"已准备 {len(tasks)} 个局部单帧任务"],
    }


def dispatch_frame_redos(state: ComicDramaState) -> list[Send]:
    tasks = state.get("frame_redo_tasks", [])
    if state["current_stage"] != "frames_regenerating" or not tasks:
        raise ValueError("必须先保存非空局部计划")
    return [Send("regenerate_frame", {"redo_task": task}) for task in tasks]


def make_regenerate_frame(generator: ImageGenerator):
    def regenerate_frame(state: FrameRedoInput) -> dict:
        task = state["redo_task"]
        request = ImageGenerationRequest.model_validate(task["request"])
        common = request.model_dump(mode="json")
        try:
            image = generator.generate(request)
            asset = Asset(**common, status="succeeded", image=image)
        except ImageGenerationError as exc:
            asset = Asset(**common, status="failed", error_code=exc.code)
        except (OSError, ValueError):
            asset = Asset(**common, status="failed", error_code="asset_storage_invalid")
        return {
            "assets": {request.request_id: asset.model_dump(mode="json")},
            "events": [f"局部重做完成：{task['key']} v{request.version}"],
        }

    return regenerate_frame
