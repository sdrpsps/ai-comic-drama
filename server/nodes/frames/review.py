"""对应的是人工审核，由用户来审核分镜的首尾帧"""

from typing import Literal

from langgraph.types import Command, interrupt
from pydantic import ValidationError

from server.schema import FrameReview, ImageGenerationRequest
from server.states import ComicDramaState
from server.storage import AssetStore

from .helpers import (
    MAX_FRAME_REDOS,
    frame_key,
    frame_project_id,
    inspect_frames,
    redo_request,
    snapshot_token,
)


# 对生成的首尾帧做一个审核
# 如果生成帧有问题，并且有重做的额度，那么就将需要返工的帧记录到 pending_frame_redos 里面
# 方便后面 regenerate_frame 重做
def make_check_frames(store: AssetStore):
    def check_frames(
        state: ComicDramaState,
    ) -> Command[Literal["prepare_frame_redos", "review_frames"]]:
        index, frames, failed = inspect_frames(state, store)

        # 从图的状态里面去获取帧重做的次数
        # counts: {"shot_03:end": 2}
        # counts 是一个字典，里面键为帧标识，值为重做的次数
        counts = state.get("frame_redo_counts", {})

        # 接下来就要判断是否超出最大次数
        #  exhausted -> ["shot_03:end"] 里面记录的是超过了最大重做次数的帧
        exhausted = [
            frame_key(x["shot_id"], x["frame_type"])
            for x in failed
            if counts.get(frame_key(x["shot_id"], x["frame_type"]), 0)
            >= MAX_FRAME_REDOS
        ]

        # 用户审核轮次数
        round_number = state.get("frame_review_round", 0) + 1

        # 生成 review_token
        token = snapshot_token(
            frame_project_id(state), state["approved_version"], round_number, frames
        )

        # auto_redo 是一个 boolean
        auto_redo = bool(failed) and not exhausted

        return Command(
            goto="prepare_frame_redos" if auto_redo else "review_frames",
            update={
                "frame_index": index,
                "frame_check": {
                    "frames": frames,
                    "failed": failed,
                    "is_complete": not failed,
                    "exhausted_keys": exhausted,
                },
                # 需要重做的帧
                "pending_frame_redos": failed if auto_redo else [],
                "frame_review_round": round_number,
                "frame_review_token": token,
                "frame_review_error": None,
                "approved_frames": {},
                "current_stage": (
                    "frame_redo_pending"
                    if auto_redo
                    else (
                        "frame_redo_exhausted" if exhausted else "frames_review_pending"
                    )
                ),
                "events": [f"画面检查：失败 {len(failed)}，耗尽 {len(exhausted)}"],
            },
        )

    return check_frames


# 中断，交给用户来做人工审核
def make_review_frames(store: AssetStore):
    def review_frames(
        state: ComicDramaState,
    ) -> Command[
        Literal[
            "frames_approved",
            "prepare_frame_redos",
            "frames_cancelled",
            "review_frames",
        ]
    ]:
        # 中断
        # 中断之后，用户填写相应信息，交给 raw
        raw = interrupt(
            {
                "project_id": frame_project_id(state),
                "version": state["approved_version"],
                "review_token": state["frame_review_token"],
                "error": state.get("frame_review_error"),
                "automatic_check": state["frame_check"],
                "allowed_actions": ["approve", "regenerate", "cancel"],
                "max_redos_per_frame": MAX_FRAME_REDOS,
                "redo_counts": state.get("frame_redo_counts", {}),
            }
        )

        try:
            # 对用户输入的信息做了一个校验，必须是 FrameReview 内容
            review = FrameReview.model_validate(raw)
            if review.command_id in state.get("frame_command_ids", []):
                raise ValueError("该审核命令已处理，请刷新当前审核载荷后再提交")
            if (
                review.version != state["approved_version"]
                or review.review_token != state["frame_review_token"]
            ):
                raise ValueError("审核快照已过期，请使用当前 version 和 review_token")

            # 说明当前用户的行为不是取消，而是可能是通过和重做
            # 如果行为是通过或者重做，那么就必须要核对 review_token
            if review.action != "cancel":
                _, frames, _ = inspect_frames(state, store)
                # 针对所有帧生成一个 review_token
                current = snapshot_token(
                    frame_project_id(state),
                    state["approved_version"],
                    state["frame_review_round"],
                    frames,
                )
                if current != review.review_token:
                    raise ValueError(
                        "审核期间文件发生变化，请取消并检查档案；不能批准旧快照"
                    )
            if review.action == "approve" and not state["frame_check"]["is_complete"]:
                raise ValueError("素材不完整或重做额度耗尽，不能批准；可取消作品")

            unique = {}

            # 遍历 items（items里面是要重做的帧）
            for item in review.items:
                # 先得到要重做的帧的标识，例如 "shot_03:end"
                key = frame_key(item.shot_id, item.frame_type)

                if key not in state["frame_index"]:
                    raise ValueError("重做项引用了未知镜头或帧")
                if key in unique and unique[key] != item.model_dump(mode="json"):
                    raise ValueError("同一帧存在冲突意见，请合并后提交")
                if state.get("frame_redo_counts", {}).get(key, 0) >= MAX_FRAME_REDOS:
                    raise ValueError("该帧重做次数已达上限，可取消作品并人工检查")

                # 用当前请求和这条意见预先造出下一版生图请求
                # 修改要求追加后提示词超长，或新请求字段不合法，会在这里失败
                # 避免错误发生在模型重做期间（可能涉及付费）
                redo_request(
                    ImageGenerationRequest.model_validate(state["frame_index"][key]),
                    item,
                )
                # {
                #     "shot_03:end": {
                #         "shot_id": "shot_03",
                #         "frame_type": "end",
                #         "reason": "....",
                #         "comment": "....."
                #     }
                # }
                unique[key] = item.model_dump(mode="json")
        except (ValidationError, ValueError) as exc:
            return Command(
                goto="review_frames", update={"frame_review_error": str(exc)}
            )

        # 根据用户输入的 action 字段，决定下一个节点
        target = {
            "approve": "frames_approved",
            "regenerate": "prepare_frame_redos",
            "cancel": "frames_cancelled",
        }[review.action]

        return Command(
            goto=target,
            update={
                "frame_review_error": None,
                "frame_review_result": review.model_dump(mode="json"),
                "frame_command_ids": [
                    *state.get("frame_command_ids", []),
                    review.command_id,
                ],
                # 审核节点里的那段循环只检查意见，并把它们写入 pending_frame_redos
                "pending_frame_redos": list(unique.values()),
                "events": [f"画面审核决定：{review.action}"],
            },
        )

    return review_frames


def make_approve_frames(store: AssetStore):
    def frames_approved(state: ComicDramaState) -> dict:
        _, frames, failed = inspect_frames(state, store)

        # 针对生成的帧，去做一个 review_token
        token = snapshot_token(
            frame_project_id(state),
            state["approved_version"],
            state["frame_review_round"],
            frames,
        )

        if (
            failed
            or token != state["frame_review_token"]
            or state["frame_review_result"]["action"] != "approve"
        ):
            raise ValueError("批准前素材再次校验失败")

        # 接下来就是更新图的状态
        return {
            # 视频阶段只能消费这个字段，该字段是一个明确锁定的帧的清单
            "approved_frames": {x["key"]: x for x in frames},
            "current_stage": "frames_approved",
            "events": ["首尾帧版本已批准，等待视频阶段"],
        }

    return frames_approved


def frames_cancelled(state: ComicDramaState) -> dict:
    # 更新图的状态
    return {
        "approved_frames": {},  # 通过的帧为空
        "current_stage": "frames_cancelled",
        "stop_reason": "frames_cancelled_by_user",
        "events": ["用户取消画面制作"],
    }
