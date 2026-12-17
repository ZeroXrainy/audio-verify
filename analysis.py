"""频谱计算与假无损判定。"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Any

import numpy as np

# 常见有损编码器的低通截止位置（Hz），命中即强提示
KNOWN_CUTS = (16000.0, 17000.0, 18500.0, 19500.0, 20000.0, 20500.0)

# 常见的标准截止边界：落在这里通常是采样率上转换，而不是有损编码
UPSAMPLE_BOUNDS = (22050.0, 24000.0)


@dataclass
class Thresholds:
    """判定阈值。严格度档位直接改这里的乘数。"""

    floor_delta: float = 55.0
    cliff_half: float = 500.0
    strong_cliff: float = 20.0
    weak_cliff: float = 12.0
    strong_gap: float = 35.0
    weak_gap: float = 24.0
    strong_silence: float = 0.85
    known_tolerance: float = 400.0
    top_ratio: float = 0.95
    fail_score: float = 70.0
    suspect_score: float = 35.0

    @classmethod
    def for_level(cls, level: str) -> "Thresholds":
        t = cls()
        if level == "strict":
            t.strong_cliff = 18.0
            t.weak_cliff = 9.0
            t.strong_gap = 30.0
            t.weak_gap = 20.0
            t.top_ratio = 0.97
            t.fail_score = 62.0
            t.suspect_score = 28.0
        elif level == "loose":
            t.strong_cliff = 30.0
            t.weak_cliff = 18.0
            t.strong_gap = 45.0
            t.weak_gap = 32.0
            t.top_ratio = 0.92
            t.fail_score = 80.0
            t.suspect_score = 48.0
        return t


@dataclass
class Segment:
    start: float
    duration: float


def plan_segments(
    duration: float,
    max_segments: int = 6,
    segment_sec: float = 5.0,
    head_skip: float = 5.0,
    tail_skip: float = 5.0,
) -> list[Segment]:
    """在曲目中段均匀布点，避开首尾的静音与淡入淡出。"""
    if duration is None or duration <= 0:
        return []
    guard_head = min(head_skip, duration * 0.08)
    guard_tail = min(tail_skip, duration * 0.08)
    start = guard_head
    end = duration - guard_tail
    span = end - start
    if span <= segment_sec:
        if span <= 0:
            return [Segment(0.0, max(0.5, duration * 0.5))]
        return [Segment(start, span)]
    count = max(1, min(max_segments, int(span // segment_sec)))
    if count == 1:
        return [Segment(start + (span - segment_sec) / 2.0, segment_sec)]
    starts = np.linspace(start, end - segment_sec, count)
    return [Segment(float(s), segment_sec) for s in starts]


def power_spectrum(x: np.ndarray, n_fft: int = 8192, hop: int = 2048) -> np.ndarray:
    """单声道信号的帧平均功率谱。"""
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    if n == 0:
        return np.zeros(n_fft // 2 + 1)
    if n < n_fft:
        x = np.pad(x, (0, n_fft - n))
        n = n_fft
    frames = 1 + (n - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(frames)[:, None]
    window = np.hanning(n_fft)
    spec = np.fft.rfft(x[idx] * window, axis=1)
    return np.mean(np.abs(spec) ** 2, axis=0)


def _moving_mean(a: np.ndarray, win: int) -> np.ndarray:
    """长度对齐的滑动平均，不足时返回原数组。"""
    if win <= 1 or len(a) < win:
        return a.astype(np.float64, copy=False)
    c = np.cumsum(np.insert(a.astype(np.float64), 0, 0.0))
    out = (c[win:] - c[:-win]) / float(win)
    return out


def _find_cliff(db: np.ndarray, freqs: np.ndarray, t: Thresholds) -> tuple[float, float]:
    """找频谱里最陡的下降台阶，返回 (位置 Hz, 台阶高度 dB)。"""
    df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 1.0
    w = max(3, int(round(t.cliff_half / df)))
    before = _moving_mean(db, w)
    after = _moving_mean(db, w)
    n = len(db)
    if n <= w:
        return float(freqs[-1]), 0.0
    # before[i] 覆盖 db[i:i+w]，after[j] 覆盖 db[j:j+w]
    # 台阶位置 j 对应 f = freqs[j + w] 处，落差 = before[j] - after[j + w]
    lo = int(np.searchsorted(freqs, 8000.0))
    hi = n - 2 * w
    if hi <= lo:
        return float(freqs[-1]), 0.0
    step = before[lo:hi] - after[lo + w : hi + w]
    k = int(np.argmax(step))
    pos_idx = lo + k + w
    return float(freqs[min(pos_idx, n - 1)]), float(step[k])


def _band_stats(db: np.ndarray, freqs: np.ndarray, lo: float, hi: float) -> dict[str, float]:
    i0 = int(np.searchsorted(freqs, lo))
    i1 = int(np.searchsorted(freqs, hi))
    if i1 <= i0:
        return {"mean": float("nan"), "median": float("nan"), "std": 0.0, "count": 0}
    band = db[i0:i1]
    return {
        "mean": float(np.mean(band)),
        "median": float(np.median(band)),
        "std": float(np.std(band)),
        "count": int(len(band)),
    }


@dataclass
class SpectralMetrics:
    f_cut: float = 0.0
    cut_ratio: float = 1.0
    cliff_drop: float = 0.0
    dead_level: float = 0.0
    active_level: float = 0.0
    dead_gap: float = 0.0
    dead_silence_ratio: float = 0.0
    dead_std: float = 0.0
    known_hit: bool = False
    upsampled: bool = False
    nyquist: float = 0.0
    sample_rate: int = 0
    low_energy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_metrics(
    db: np.ndarray,
    freqs: np.ndarray,
    sample_rate: int,
    t: Thresholds,
) -> SpectralMetrics:
    """db 为各段功率谱按 dB 取中位后的结果。"""
    nyq = float(sample_rate) / 2.0
    m = SpectralMetrics(nyquist=nyq, sample_rate=int(sample_rate))
    if len(db) < 16 or nyq <= 0:
        m.low_energy = True
        return m

    cliff_pos, cliff_drop = _find_cliff(db, freqs, t)
    m.cliff_drop = cliff_drop

    # 曲目整体几乎没有高频能量时，判定失效，标记出来交给人工
    top = _band_stats(db, freqs, nyq * 0.5, nyq)
    m.low_energy = bool(top["count"] and top["median"] < -95.0)

    # 频谱里随机起伏也会产生小台阶，只有落差够大才算真的被截断
    if cliff_drop < t.weak_cliff:
        m.f_cut = nyq
        m.cut_ratio = 1.0
        m.dead_gap = 0.0
        m.dead_silence_ratio = 0.0
        m.dead_std = 0.0
        m.active_level = 0.0
        m.dead_level = 0.0
        return m

    m.f_cut = cliff_pos
    m.cut_ratio = cliff_pos / nyq if nyq else 1.0

    below = _band_stats(db, freqs, max(0.0, cliff_pos - 1500.0), max(1.0, cliff_pos - 200.0))
    above_lo = min(cliff_pos + 200.0, nyq)
    above_hi = min(cliff_pos + 1200.0, nyq)
    above = _band_stats(db, freqs, above_lo, above_hi)
    if math.isnan(below["mean"]) or math.isnan(above["mean"]):
        return m

    m.active_level = below["mean"]
    m.dead_level = above["mean"]
    m.dead_gap = m.active_level - m.dead_level
    m.dead_std = above["std"]

    # 台阶以上的数字静音比例：真实录音不会在 20kHz 处出现精确的零
    i0 = int(np.searchsorted(freqs, above_lo))
    silent = db[i0:] < -180.0 if i0 < len(db) else np.zeros(0, dtype=bool)
    m.dead_silence_ratio = float(np.mean(silent)) if silent.size else 0.0

    tol = t.known_tolerance
    m.known_hit = any(abs(m.f_cut - k) <= tol for k in KNOWN_CUTS)

    # 目标采样率高于 44.1k，但内容停在 22.05k 附近：更可能是 CD 源上采样
    # 容差放宽到 800 Hz，因为上采样滤波器的过渡带会从 21k 左右就开始滚降
    if sample_rate > 44100:
        m.upsampled = any(abs(m.f_cut - b) <= 800.0 for b in UPSAMPLE_BOUNDS)
    return m


def detect_bit_depth(samples_i32: np.ndarray, declared_bits: int) -> dict[str, Any]:
    """用 32 位 PCM 的低位零值分布，反推原始有效位深。"""
    out: dict[str, Any] = {"effective_bits": None, "pseudo_24bit": False, "checked": 0}
    if samples_i32 is None or samples_i32.size == 0:
        return out
    flat = samples_i32.reshape(-1)
    step = max(1, flat.size // 300000)
    flat = flat[::step][:300000]
    out["checked"] = int(flat.size)
    if not np.any(flat):
        return out
    low16_zero = float(np.mean((flat & 0xFFFF) == 0))
    low8_zero = float(np.mean((flat & 0xFF) == 0))
    if low16_zero > 0.999:
        out["effective_bits"] = 16
    elif low8_zero > 0.999:
        out["effective_bits"] = 24
    else:
        out["effective_bits"] = 32
    if declared_bits and declared_bits > 16 and out["effective_bits"] == 16:
        out["pseudo_24bit"] = True
    return out


def detect_fake_stereo(samples_f: np.ndarray, source_channels: int) -> dict[str, Any]:
    """左右声道完全一致时判为假立体声。单声道源不参与判定。"""
    out: dict[str, Any] = {"applicable": False, "correlation": None, "side_db": None, "fake": False}
    if source_channels < 2 or samples_f is None or samples_f.ndim != 2 or samples_f.shape[1] < 2:
        return out
    left = samples_f[:, 0]
    right = samples_f[:, 1]
    if left.size < 1024:
        return out
    out["applicable"] = True
    lc = left - left.mean()
    rc = right - right.mean()
    denom = float(np.sqrt(np.sum(lc * lc) * np.sum(rc * rc)))
    if denom <= 0:
        out["fake"] = True
        out["correlation"] = 1.0
        return out
    corr = float(np.sum(lc * rc) / denom)
    mid = (left + right) / 2.0
    side = (left - right) / 2.0
    mid_e = float(np.sum(mid * mid))
    side_e = float(np.sum(side * side))
    side_db = 10.0 * math.log10((side_e + 1e-20) / (mid_e + 1e-20))
    out["correlation"] = corr
    out["side_db"] = side_db
    out["fake"] = bool(corr > 0.9999 and side_db < -70.0)
    return out