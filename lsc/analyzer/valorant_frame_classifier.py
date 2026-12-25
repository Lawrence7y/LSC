"""Valorant 五分类视觉模型的最小运行时包装器。

该模块只负责模型契约、provider 选择和批量推理；回合边界策略位于
``valorant_broadcast`` / ``valorant_ocr_rounds``，避免模型概率直接改变 FSM。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np

from lsc.analyzer.ocr_accel import (
    list_accel_candidates,
    normalize_ocr_accel,
    read_settings_ocr_accel,
)

_log = logging.getLogger(__name__)

_CLASS_NAMES = ("non_game", "buy", "combat", "result", "replay")
# B5：不参与顶部 HUD 融合的类别。回放标记在画面边缘，顶部裁剪看不到它，
# 融合权重会系统性压低该类置信度（详见 predict_broadcast_batch 文档）。
_FUSION_BYPASS_CLASSES: tuple[str, ...] = ("replay",)
# 回放标记支路（2026-09-10）：整帧压缩到 224×224 后，回放标记只剩 ≈20×8 px
# （右上角风格）/ ≈21×14 px（右下角风格），仅占整帧 8% 的边缘能量 → 模型只能改抓
# 画面内容。故把标记区按**原生分辨率**单独裁出、放大成一路独立输入。
# 该键缺失或 weight<=0 时**行为与不带该支路完全一致**（默认关闭）。
_MARKER_ROI_BRANCH_KEY = "marker_roi_branch"
_MARKER_ROI_DEFAULT_CLASS = "replay"
# 单次 run 的裁图数上限：输入是 `ROI 数 × 帧数` 个 224×224 图，实测 3544 个
# （886 帧 × 4 路，≈2GB）会让 DML 抛 E_OUTOFMEMORY。分块后峰值有界。
_MARKER_MAX_CROPS_PER_RUN = 256
# 推理期连续失败多少次后停用支路（环境性问题继续重试只会刷日志+白烧时间）
_MARKER_MAX_FAILURES = 3
_DEFAULT_DIR = Path(
    os.environ.get("LSC_VALORANT_MODEL_DIR", "")
    or (Path(__file__).resolve().parent / "models")
)
# 官方解说/二路分支使用赛事融合模型（full_frame 0.7 + top_HUD 0.3），POV
# 继续使用根目录的普通整帧模型。该目录中的 onnx 与根目录文件名相同，但元数据
# 带 broadcast_input_fusion，因此不能与 POV 共用同一份根目录模型。
_DEFAULT_BROADCAST_MODEL_DIR = Path(
    os.environ.get("LSC_VALORANT_BROADCAST_MODEL_DIR", "")
    or (Path(__file__).resolve().parent / "models" / "valorant_phase_broadcast_finetune_v4_fused_20260907")
)


class ModelContractError(RuntimeError):
    """模型文件、元数据或推理输出不符合运行时契约。"""


def _provider_name(accel: str) -> str:
    return {
        "dml": "DmlExecutionProvider",
        "cuda": "CUDAExecutionProvider",
        "cpu": "CPUExecutionProvider",
    }[accel]


def marker_roi_config(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """读取并校验模型元数据里的「回放标记支路」声明；未启用返回 None。

    契约（全部可缺省，缺省即关闭）：

    .. code-block:: json

        "marker_roi_branch": {
          "model_path": "valorant_marker_v1.onnx",  // 相对主模型目录；也接受绝对路径
          "weight": 1.0,                            // 证据乘子，<=0 视为关闭，1.0 = 完全信任
          "rois": {"top_right": [x, y, w, h], ...}, // 归一化坐标
          "class": "replay"
        }
    """
    if not isinstance(meta, dict):
        return None
    raw = meta.get(_MARKER_ROI_BRANCH_KEY)
    if not isinstance(raw, dict):
        return None
    try:
        weight = float(raw.get("weight", 0.0))
    except (TypeError, ValueError):
        return None
    rois = raw.get("rois")
    if not isinstance(rois, dict) or not rois:
        return None
    boxes: dict[str, tuple[float, float, float, float]] = {}
    for name, box in rois.items():
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            return None
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            return None
        if not (0.0 <= x < 1.0 and 0.0 <= y < 1.0 and 0.0 < w <= 1.0 and 0.0 < h <= 1.0):
            return None
        if x + w > 1.0 + 1e-9 or y + h > 1.0 + 1e-9:
            return None
        boxes[str(name)] = (x, y, w, h)
    model_path = str(raw.get("model_path") or "")
    if not model_path:
        return None
    target = str(raw.get("class") or _MARKER_ROI_DEFAULT_CLASS)
    if target not in _CLASS_NAMES:
        return None
    if weight <= 0.0:
        return None
    return {
        "model_path": model_path,
        "weight": weight,
        "rois": boxes,
        "class": target,
        "class_index": _CLASS_NAMES.index(target),
    }


def crop_normalized_roi(
    frame: np.ndarray,
    box: tuple[float, float, float, float],
) -> np.ndarray | None:
    """按归一化 (x, y, w, h) 裁出 ROI；非法/过小返回 None。"""
    if frame is None or frame.ndim != 3 or frame.shape[0] < 2 or frame.shape[1] < 2:
        return None
    height, width = frame.shape[:2]
    x0, y0, bw, bh = box
    left, top = int(x0 * width), int(y0 * height)
    right, bottom = int((x0 + bw) * width), int((y0 + bh) * height)
    left, top = max(0, left), max(0, top)
    right, bottom = min(width, right), min(height, bottom)
    if right - left < 2 or bottom - top < 2:
        return None
    return frame[top:bottom, left:right]


class _SharedSessionEntry:
    """One ORT InferenceSession shared across classifier facades."""

    __slots__ = ("session", "lock", "provider", "refcount")

    def __init__(self, session: Any, provider: str) -> None:
        self.session = session
        self.lock = threading.Lock()
        self.provider = provider
        self.refcount = 1


_session_cache_lock = threading.Lock()
_session_cache: dict[tuple[str, tuple[str, ...]], _SharedSessionEntry] = {}


class ValorantFrameClassifier:
    """线程安全懒加载的 Valorant 五分类器。"""

    def __init__(
        self,
        model_dir: Path | None = None,
        *,
        profile: str | None = None,
    ) -> None:
        self._profile = str(profile or "").strip().lower()
        if model_dir is not None:
            self._dir = Path(model_dir)
        elif self._profile == "broadcast":
            self._dir = _DEFAULT_BROADCAST_MODEL_DIR
        else:
            self._dir = _DEFAULT_DIR
        self._session: Any = None
        self._meta: dict[str, Any] | None = None
        self._provider: str | None = None
        self._provider_warning: str | None = None
        # 回放标记支路（懒加载；未声明或 weight<=0 时永不创建，行为与不带支路一致）
        self._marker_session: Any = None
        self._marker_error: str | None = None
        self._marker_failures = 0
        self._lock = threading.Lock()
        self._inference_lock = threading.Lock()
        self._marker_inference_lock = threading.Lock()
        self._shared_session_key: tuple[str, tuple[str, ...]] | None = None
        self._shared_marker_key: tuple[str, tuple[str, ...]] | None = None
        self._telemetry_lock = threading.Lock()
        self._inference_frames_total = 0
        self._last_inference_frames = 0
        self._inference_elapsed_total = 0.0
        self._inference_latencies_ms: deque[float] = deque(maxlen=120)

    @property
    def model_version(self) -> str:
        if self._meta is None:
            raise ModelContractError("model not loaded")
        return str(self._meta["model_version"])

    @property
    def provider(self) -> str | None:
        return self._provider

    @property
    def provider_warning(self) -> str | None:
        return self._provider_warning

    @property
    def thresholds(self) -> dict[str, float]:
        if self._meta is None:
            raise ModelContractError("model not loaded")
        return {str(k): float(v) for k, v in self._meta["thresholds"].items()}

    @property
    def class_stable_prob(self) -> dict[str, float]:
        """Optional per-class threshold used by the broadcast phase audit."""
        if self._meta is None:
            raise ModelContractError("model not loaded")
        raw = self._meta.get("class_stable_prob", {})
        if not isinstance(raw, dict):
            return {}
        return {str(key): float(value) for key, value in raw.items()}

    @property
    def telemetry(self) -> dict[str, Any]:
        """Return thread-safe runtime model timing counters for status reporting."""
        with self._telemetry_lock:
            latencies = sorted(self._inference_latencies_ms)
            if latencies:
                p50 = latencies[(len(latencies) - 1) // 2]
                p90 = latencies[min(len(latencies) - 1, int(round((len(latencies) - 1) * 0.9)))]
            else:
                p50 = p90 = 0.0
            fps = (
                self._inference_frames_total / self._inference_elapsed_total
                if self._inference_elapsed_total > 0.0
                else 0.0
            )
            return {
                "last_model_inference_frames": self._last_inference_frames,
                "model_inference_frames_total": self._inference_frames_total,
                "model_infer_fps": round(fps, 2),
                "model_infer_ms_p50": round(p50, 2),
                "model_infer_ms_p90": round(p90, 2),
                "model_version": self.model_version if self._meta is not None else None,
                "provider": self._provider,
                "provider_warning": self._provider_warning,
            }

    def _record_inference(self, frame_count: int, elapsed_sec: float) -> None:
        with self._telemetry_lock:
            self._last_inference_frames = max(0, int(frame_count))
            self._inference_frames_total += max(0, int(frame_count))
            self._inference_elapsed_total += max(0.0, float(elapsed_sec))
            self._inference_latencies_ms.append(max(0.0, float(elapsed_sec)) * 1000.0)

    def load(self) -> None:
        with self._lock:
            if self._session is not None and self._meta is not None:
                return
            onnx_path = self._dir / "valorant_phase_v1.onnx"
            meta_path = self._dir / "valorant_phase_v1.json"
            if not onnx_path.is_file() or not meta_path.is_file():
                raise ModelContractError(f"missing model or metadata under {self._dir}")
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ModelContractError(f"invalid model metadata: {exc}") from exc
            self._validate_meta(meta)
            digest = hashlib.sha256(onnx_path.read_bytes()).hexdigest()
            if digest.lower() != str(meta["sha256"]).lower():
                raise ModelContractError("sha256 mismatch")
            session, inference_lock = self._acquire_shared_session(onnx_path)
            self._session = session
            self._inference_lock = inference_lock
            self._meta = meta
            _log.info(
                "Valorant classifier loaded: model=%s provider=%s path=%s",
                meta["model_version"], self._provider, onnx_path,
            )

    def _validate_meta(self, meta: dict[str, Any]) -> None:
        required = {
            "model_version", "class_names", "input_size", "color_order",
            "normalize_mean", "normalize_std", "threshold_version",
            "sha256", "dataset_version", "thresholds",
        }
        missing = required - set(meta)
        if missing:
            raise ModelContractError(f"metadata missing keys: {sorted(missing)}")
        promotion_state = str(meta.get("promotion_state") or "").strip().lower()
        gate_results = meta.get("gate_results")
        if promotion_state == "active" and (
            not isinstance(gate_results, dict)
            or gate_results.get("gates_passed") is not True
        ):
            raise ModelContractError(
                "active model metadata must reference a passing promotion report"
            )
        if list(meta["class_names"]) != list(_CLASS_NAMES):
            raise ModelContractError("class_names mismatch")
        if list(meta["input_size"]) != [224, 224] or meta["color_order"] != "RGB":
            raise ModelContractError("input preprocessing contract mismatch")
        try:
            mean = np.asarray(meta["normalize_mean"], dtype=np.float32)
            std = np.asarray(meta["normalize_std"], dtype=np.float32)
            stable = float(meta["thresholds"]["stable_prob"])
            high = float(meta["thresholds"]["high_prob"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelContractError("model metadata contract invalid") from exc
        if mean.shape != (3,) or std.shape != (3,):
            raise ModelContractError("normalize contract invalid")
        if not np.all(np.isfinite(mean)) or not np.all(np.isfinite(std)) or np.any(std <= 0):
            raise ModelContractError("normalize contract invalid")
        if not (0.0 < stable <= high <= 1.0):
            raise ModelContractError("threshold contract invalid")
        class_thresholds = meta.get("class_stable_prob", {})
        if not isinstance(class_thresholds, dict):
            raise ModelContractError("class threshold contract invalid")
        try:
            valid_class_thresholds = all(
                label in _CLASS_NAMES and 0.0 < float(value) <= 1.0
                for label, value in class_thresholds.items()
            )
        except (TypeError, ValueError):
            valid_class_thresholds = False
        if not valid_class_thresholds:
            raise ModelContractError("class threshold contract invalid")

    def _apply_provider_metadata(self, actual_provider: str) -> None:
        self._provider = actual_provider
        self._provider_warning = None
        if actual_provider == "CPUExecutionProvider":
            requested = normalize_ocr_accel(read_settings_ocr_accel())
            if requested != "cpu":
                self._provider_warning = (
                    f"Valorant classifier fell back to CPU (ocr_accel={requested})"
                )
                _log.warning(self._provider_warning)

    def _acquire_shared_session(
        self,
        onnx_path: Path,
        *,
        marker: bool = False,
    ) -> tuple[Any, threading.Lock]:
        """Return a process-shared ORT session + its inference lock.

        Keyed by ``(resolved_model_dir, providers_tuple)`` so multiple rooms
        loading the same model reuse one session instead of duplicating VRAM.
        """
        providers_key = tuple(list_accel_candidates())
        key = (str(onnx_path.resolve()), providers_key)
        with _session_cache_lock:
            entry = _session_cache.get(key)
            if entry is None:
                session = (
                    self._create_marker_session(onnx_path)
                    if marker
                    else self._create_session(onnx_path)
                )
                actual = str(session.get_providers()[0])
                entry = _SharedSessionEntry(session, actual)
                _session_cache[key] = entry
            else:
                entry.refcount += 1
        if marker:
            self._shared_marker_key = key
        else:
            self._shared_session_key = key
            self._apply_provider_metadata(entry.provider)
        return entry.session, entry.lock

    def _create_session(self, onnx_path: Path) -> Any:
        try:
            import onnxruntime as ort  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ModelContractError("onnxruntime is unavailable") from exc

        last_error: Exception | None = None
        for accel in list_accel_candidates():
            provider = _provider_name(accel)
            try:
                session = ort.InferenceSession(
                    str(onnx_path), providers=[provider, "CPUExecutionProvider"],
                )
                actual = session.get_providers()[0]
                if accel != "cpu" and actual == "CPUExecutionProvider":
                    last_error = RuntimeError(f"{provider} unavailable")
                    continue
                return session
            except Exception as exc:  # noqa: BLE001 - 尝试下一个 provider
                last_error = exc
                _log.warning("Valorant classifier provider %s failed: %s", provider, exc)
        raise ModelContractError(f"failed to init onnx session: {last_error}")

    def predict_batch(
        self,
        frames_bgr: list[np.ndarray],
        *,
        _record_telemetry: bool = True,
    ) -> np.ndarray:
        self.load()
        if self._session is None or self._meta is None:
            raise ModelContractError("model session unavailable")
        if not frames_bgr:
            return np.zeros((0, len(_CLASS_NAMES)), dtype=np.float32)
        started = time.perf_counter()
        batch = self._preprocess_batch(frames_bgr)
        input_name = self._session.get_inputs()[0].name
        with self._inference_lock:
            probs = np.asarray(
                self._session.run(None, {input_name: batch})[0], dtype=np.float32,
            )
        expected = (len(frames_bgr), len(_CLASS_NAMES))
        if probs.shape != expected:
            raise ModelContractError(f"probabilities shape mismatch: {probs.shape}")
        if (
            not np.all(np.isfinite(probs))
            or np.any(probs < -1e-5)
            or np.any(probs > 1.0 + 1e-5)
            or not np.allclose(probs.sum(axis=1), 1.0, atol=1e-3)
        ):
            raise ModelContractError("model output must be normalized probabilities")
        if _record_telemetry:
            self._record_inference(len(frames_bgr), time.perf_counter() - started)
        return probs

    def _create_marker_session(self, onnx_path: Path) -> Any:
        """为标记支路建 session。不覆写主模型的 provider 记账（两者互不影响）。"""
        try:
            import onnxruntime as ort  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ModelContractError("onnxruntime is unavailable") from exc
        last_error: Exception | None = None
        for accel in list_accel_candidates():
            provider = _provider_name(accel)
            try:
                session = ort.InferenceSession(
                    str(onnx_path), providers=[provider, "CPUExecutionProvider"],
                )
                actual = session.get_providers()[0]
                if accel != "cpu" and actual == "CPUExecutionProvider":
                    last_error = RuntimeError(f"{provider} unavailable")
                    continue
                return session
            except Exception as exc:  # noqa: BLE001 - 尝试下一个 provider
                last_error = exc
        raise ModelContractError(f"failed to init marker roi session: {last_error}")

    def _load_marker_session(self) -> Any:
        if self._marker_session is not None or self._marker_error is not None:
            return self._marker_session
        cfg = marker_roi_config(self._meta)
        if cfg is None:
            self._marker_error = "marker roi branch not configured"
            return None
        path = Path(cfg["model_path"])
        if not path.is_absolute():
            path = self._dir / path
        if not path.is_file():
            self._marker_error = f"marker roi model missing: {path}"
            _log.warning("回放标记支路不可用（%s），按整帧证据处理", self._marker_error)
            return None
        try:
            marker_session, marker_lock = self._acquire_shared_session(path, marker=True)
            self._marker_session = marker_session
            self._marker_inference_lock = marker_lock
            _log.info("回放标记支路已加载: %s", path)
        except ModelContractError as exc:
            self._marker_error = str(exc)
            _log.warning("回放标记支路加载失败（%s），按整帧证据处理", exc)
            return None
        return self._marker_session

    def marker_roi_evidence(self, frames_bgr: list[np.ndarray]) -> np.ndarray | None:
        """回放标记支路对每帧给出的 ``replay`` 证据；未启用/不可用返回 None。

        每一路 ROI 都按**原生分辨率**裁出后用 ``INTER_CUBIC`` 放大到模型输入尺寸
        ——这一步必须与离线生成 ROI 训练集时一致（`build_marker_roi_dataset.py`
        用 CUBIC；若交给 `_preprocess_batch` 的 ``INTER_AREA`` 去放大，字形会被
        退化得像最近邻，和训练分布对不上）。裁剪后尺寸已是输入尺寸，故随后的
        `_preprocess_batch` 只做归一化（identity resize）。

        多路 ROI 之间取**逐帧最大值**：标记只会出现在其中一个角。
        """
        import cv2

        self.load()
        cfg = marker_roi_config(self._meta)
        if cfg is None or not frames_bgr or self._meta is None:
            return None
        session = self._load_marker_session()
        if session is None:
            return None
        size = int(self._meta["input_size"][0])
        evidence = np.zeros(len(frames_bgr), dtype=np.float32)
        try:
            input_name = session.get_inputs()[0].name
            # 所有 ROI × 所有帧拼成**一个 batch**，只做一次 session.run
            # （逐 ROI 调用的固定开销在小裁图上占比很高）。
            crops: list[np.ndarray] = []
            owners: list[int] = []
            for box in cfg["rois"].values():
                for index, frame in enumerate(frames_bgr):
                    roi = crop_normalized_roi(frame, box)
                    if roi is None:
                        continue
                    crops.append(cv2.resize(roi, (size, size), interpolation=cv2.INTER_CUBIC))
                    owners.append(index)
            if not crops:
                return None
            # 分块推理：一次 run 的输入是 `ROI 数 × 帧数` 个 224×224 裁图。
            # 2026-09-11 实测 886 帧 × 4 路 = 3544 个裁图（≈2GB 输入）时 DML 直接
            # `E_OUTOFMEMORY`。分块后单次输入有界，也顺带限制峰值显存。
            column: list[float] = []
            for offset in range(0, len(crops), _MARKER_MAX_CROPS_PER_RUN):
                chunk = crops[offset : offset + _MARKER_MAX_CROPS_PER_RUN]
                with self._marker_inference_lock:
                    probs = np.asarray(
                        session.run(None, {input_name: self._preprocess_batch(chunk)})[0],
                        dtype=np.float32,
                    )
                if probs.shape != (len(chunk), len(_CLASS_NAMES)):
                    raise ModelContractError(
                        f"marker roi probabilities shape mismatch: {probs.shape}"
                    )
                column.extend(float(value) for value in probs[:, cfg["class_index"]])
            for index, value in zip(owners, column, strict=True):
                evidence[index] = max(evidence[index], value)
            # `weight` 是**证据乘子**（不是开关）：`weight<1` 表示"要更强才认"。
            # `weight=1.0` 时是恒等，便于把默认行为写成"完全信任"。
            if cfg["weight"] != 1.0:
                evidence = np.clip(evidence * float(cfg["weight"]), 0.0, 1.0)
        except ModelContractError as exc:
            self._marker_error = str(exc)
            _log.warning("回放标记支路推理失败（%s），按整帧证据处理", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - 见下：支路**绝不能**拖垮主链路
            # 2026-09-11 实测：大批量（886 帧 → 3544 个裁图）时 DML 抛
            # `E_OUTOFMEMORY`，而 ORT 在拼错误信息时又把它解码成
            # `UnicodeDecodeError`（非 ModelContractError）→ 异常直接冒泡，
            # **整个 predict_broadcast_batch 被打断**，广播档连主预测都拿不到。
            # 支路只是"锦上添花"的证据源，任何推理期异常都必须降级为"无支路证据"。
            self._marker_failures += 1
            self._marker_error = f"{type(exc).__name__}: {exc}"
            if self._marker_failures <= _MARKER_MAX_FAILURES:
                _log.warning(
                    "回放标记支路推理异常（%s: %s），本次按整帧证据处理（第 %d 次）",
                    type(exc).__name__, exc, self._marker_failures,
                )
            if self._marker_failures >= _MARKER_MAX_FAILURES:
                # 连续失败说明是环境性问题（显存/Provider），继续每批重试只会刷日志+白烧时间
                self._marker_session = None
                self._marker_error = f"disabled_after_{self._marker_failures}_failures: {exc}"
                marker_key = self._shared_marker_key
                self._shared_marker_key = None
                if marker_key is not None:
                    self._release_shared_keys([marker_key])
                _log.error(
                    "回放标记支路连续失败 %d 次，已停用（本进程内不再尝试）：%s",
                    self._marker_failures, exc,
                )
            return None
        return evidence

    def predict_broadcast_batch(self, frames_bgr: list[np.ndarray]) -> np.ndarray:
        """Fuse full-frame / top-HUD / replay-marker branches for broadcast models.

        ``replay`` 例外（B5）：回放标记在画面**边缘**，而融合的第二路只看顶部 34%
        HUD 区域，其权重会把整帧的高置信度回放判定拉到阈值以下（2026-09-10 实测：
        整帧 0.96–0.99 被拉到 0.58–0.75，而阈值为 0.77，导致 72 帧水印确证回放全部
        漏检）。故 ``_FUSION_BYPASS_CLASSES`` 中的类别不参与顶部融合、直接采用整帧
        概率，再重新归一化以维持"概率行"契约。

        **标记支路（可选）**：整帧压缩到 224×224 后标记只剩 ≈20×8 px、仅占整帧 8%
        的边缘能量，模型实测只能靠画面内容判回放（2026-09-10：纠正标签后重训会把
        `combat` 召回从 0.9490 打到 0.7937）。元数据声明 ``marker_roi_branch`` 且
        ``weight>0`` 时，额外把标记区按原生分辨率放大成一路独立输入，并与整帧证据取
        逐帧最大值（标记**只增不减**回放证据）。未声明时行为与不带该支路完全一致。
        """
        self.load()
        if not frames_bgr:
            return np.zeros((0, len(_CLASS_NAMES)), dtype=np.float32)
        fusion = self._meta.get("broadcast_input_fusion", {}) if self._meta else {}
        if not isinstance(fusion, dict):
            fusion = {}
        top_weight = float(fusion.get("top_hud_weight", 0.0))
        full_weight = float(fusion.get("full_frame_weight", 1.0 - top_weight))
        if top_weight <= 0.0 or full_weight <= 0.0:
            # 未配置融合：退化为整帧概率，但**仍然**允许标记支路补强回放证据
            full_probs = self.predict_batch(frames_bgr)
            fused = full_probs
        else:
            total = full_weight + top_weight
            full_weight /= total
            top_weight /= total
            top_frames: list[np.ndarray] = []
            for frame in frames_bgr:
                height = max(1, int(frame.shape[0] * 0.34))
                top_frames.append(frame[:height, :])
            started = time.perf_counter()
            full_probs = self.predict_batch(frames_bgr, _record_telemetry=False)
            top_probs = self.predict_batch(top_frames, _record_telemetry=False)
            self._record_inference(len(frames_bgr), time.perf_counter() - started)
            fused = (full_probs * full_weight + top_probs * top_weight).astype(np.float32)
        bypass = [
            _CLASS_NAMES.index(name)
            for name in _FUSION_BYPASS_CLASSES
            if name in _CLASS_NAMES
        ]
        if bypass:
            marker = self.marker_roi_evidence(frames_bgr)
            for index in bypass:
                # 回放证据取"整帧"与"标记支路"的逐帧最大值：标记只会**加强**回放证据。
                # 未声明标记支路时 marker is None，此处逐字等价于原先的
                # `fused[:, index] = full_probs[:, index]`（B5 行为不变）。
                evidence = full_probs[:, index]
                if marker is not None:
                    evidence = np.maximum(evidence, marker)
                fused[:, index] = evidence
            # 条件归一化：**保持被豁免类别（replay）的取值不变**，把其余类别按比例
            # 缩放到行和为 1。若改用"整行除以总和"，会把刚抬上来的 replay 值又压回
            # 阈值下（实测 0.77 下检出会从 12/72 掉到 6/72），等于白改。
            bypass_total = fused[:, bypass].sum(axis=1, keepdims=True)
            other = np.delete(fused, bypass, axis=1)
            other_total = other.sum(axis=1, keepdims=True)
            scale = np.clip((1.0 - bypass_total) / np.clip(other_total, 1e-6, None), 0.0, None)
            for index in range(len(_CLASS_NAMES)):
                if index not in bypass:
                    fused[:, index] = fused[:, index] * scale[:, 0]
            # 极端情形（豁免类之和已 ≥1）下兜底再归一，仍保证"概率行"契约
            row_total = fused.sum(axis=1, keepdims=True)
            fused = (fused / np.clip(row_total, 1e-6, None)).astype(np.float32)
        return fused

    def _release_shared_keys(self, keys: list[tuple[str, tuple[str, ...]]]) -> None:
        if not keys:
            return
        with _session_cache_lock:
            for key in keys:
                entry = _session_cache.get(key)
                if entry is None:
                    continue
                entry.refcount -= 1
                if entry.refcount <= 0:
                    _session_cache.pop(key, None)

    def close(self) -> None:
        """Release this facade's references to shared ORT sessions (idempotent)."""
        with self._lock:
            keys = [
                key
                for key in (self._shared_session_key, self._shared_marker_key)
                if key is not None
            ]
            self._session = None
            self._marker_session = None
            self._meta = None
            self._shared_session_key = None
            self._shared_marker_key = None
            self._inference_lock = threading.Lock()
            self._marker_inference_lock = threading.Lock()
        self._release_shared_keys(keys)

    def _preprocess_batch(self, frames_bgr: list[np.ndarray]) -> np.ndarray:
        import cv2

        if self._meta is None:
            raise ModelContractError("model metadata unavailable")
        size = int(self._meta["input_size"][0])
        mean = np.asarray(self._meta["normalize_mean"], dtype=np.float32).reshape(3, 1, 1)
        inv_std = 1.0 / np.asarray(self._meta["normalize_std"], dtype=np.float32).reshape(3, 1, 1)
        batch = np.empty((len(frames_bgr), 3, size, size), dtype=np.float32)
        for idx, frame in enumerate(frames_bgr):
            resized = cv2.resize(frame, (size, size), interpolation=cv2.INTER_AREA)
            rgb = resized[:, :, ::-1].astype(np.float32) / 255.0
            batch[idx] = (np.transpose(rgb, (2, 0, 1)) - mean) * inv_std
        return batch


__all__ = ["ModelContractError", "ValorantFrameClassifier", "_CLASS_NAMES"]
