"""把各项证据汇总成最终结论。"""
from __future__ import annotations

from typing import Any

from analysis import SpectralMetrics, Thresholds

PASS = "pass"
SUSPECT = "suspect"
FAIL = "fail"
ERROR = "error"

VERDICT_LABEL = {
    PASS: "合格",
    SUSPECT: "可疑",
    FAIL: "不合格",
    ERROR: "解码失败",
}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def judge(
    meta: dict[str, Any],
    metrics: SpectralMetrics,
    bitdepth: dict[str, Any],
    stereo: dict[str, Any],
    t: Thresholds,
    options: dict[str, Any],
) -> dict[str, Any]:
    """返回 verdict / score / confidence / reasons。"""
    reasons: list[str] = []
    hard: list[str] = []
    declared = meta.get("declared", {}) or {}
    sample_rate = int(declared.get("sample_rate") or 0)
    declared_bits = int(declared.get("bits") or 0)

    # ---- 硬证据：物理上不可能是真无损 ----
    if options.get("detect_hires", True) and not meta.get("is_dsd"):
        if sample_rate >= 88200 and metrics.f_cut and metrics.f_cut < 28000.0:
            if metrics.cliff_drop >= 22.0 or metrics.dead_gap >= 30.0:
                hard.append(
                    f"伪 Hi-Res：声明 {sample_rate} Hz，频谱却在 {metrics.f_cut:.0f} Hz 处断崖，"
                    "上方没有真实内容"
                )
    if options.get("detect_depth", True) and bitdepth.get("pseudo_24bit"):
        hard.append(
            f"伪 {declared_bits}bit：声明 {declared_bits} 位，实测有效位仅 16 位"
        )
    if options.get("detect_stereo", True) and stereo.get("fake"):
        hard.append(
            f"假立体声：左右声道相关系数 {stereo.get('correlation', 0):.6f}，"
            f"声压差 {stereo.get('side_db', 0):.1f} dB"
        )

    # ---- 频谱打分 ----
    score = 0.0
    if metrics.f_cut > 0 and metrics.nyquist > 0:
        if metrics.cliff_drop >= t.strong_cliff:
            score += 38.0
            reasons.append(f"高频出现陡峭下降：{metrics.cliff_drop:.0f} dB")
        elif metrics.cliff_drop >= t.weak_cliff:
            score += 16.0
            reasons.append(f"高频有轻微下降：{metrics.cliff_drop:.0f} dB")

        if metrics.dead_gap >= t.strong_gap:
            score += 20.0
            reasons.append(f"截止点以上比以下低 {metrics.dead_gap:.0f} dB")
        elif metrics.dead_gap >= t.weak_gap:
            score += 8.0
            reasons.append(f"截止点以上能量偏低 {metrics.dead_gap:.0f} dB")

        if metrics.dead_silence_ratio >= t.strong_silence:
            score += 20.0
            reasons.append(f"截止点以上 {metrics.dead_silence_ratio * 100:.0f}% 为数字静音")

        # 位置偏低只是旁证：断崖本身不够陡时，它更像母带滚降而不是编码器低通
        steep = metrics.cliff_drop >= t.strong_cliff
        if metrics.cut_ratio <= 0.80:
            score += 36.0 if steep else 14.0
            reasons.append(f"截止频率仅为奈奎斯特的 {metrics.cut_ratio * 100:.0f}%")
        elif metrics.cut_ratio <= 0.88:
            score += 30.0 if steep else 10.0
            reasons.append(f"截止频率仅为奈奎斯特的 {metrics.cut_ratio * 100:.0f}%")
        elif metrics.cut_ratio <= t.top_ratio:
            score += 20.0 if steep else 6.0
            reasons.append(f"截止频率位于奈奎斯特的 {metrics.cut_ratio * 100:.0f}%")

        if metrics.known_hit:
            score += 18.0
            reasons.append(f"{metrics.f_cut:.0f} Hz 命中常见有损编码低通位置")

        # 频谱一直延伸到顶端，就没有截断的证据
        if metrics.cut_ratio >= 0.97 and metrics.dead_gap < 22.0:
            score = min(score, 12.0)
            reasons = [r for r in reasons if "断崖" not in r and "静音" not in r]
            reasons.append("频谱连续延伸到奈奎斯特频率附近")

        # 断崖紧贴奈奎斯特时，更可能是母带低通或抗混叠滤波，不足以定案
        if metrics.cut_ratio >= 0.95:
            score = min(score, t.suspect_score + 5.0)

    if meta.get("lossy_hint"):
        score += 40.0
        reasons.append("无损容器标签内含 " + meta["lossy_hint"] + " 标记")

    score = _clamp(score, 0.0, 100.0)

    # ---- 结论 ----
    if hard:
        verdict = FAIL
        score = max(score, 88.0)
        reasons = hard + reasons
    elif score >= t.fail_score:
        verdict = FAIL
    elif score >= t.suspect_score:
        verdict = SUSPECT
    else:
        verdict = PASS
        if not reasons:
            reasons.append("频谱连续，未见截断痕迹")

    # 目标采样率高于 44.1k、内容却正好停在 22.05k / 24k：是上采样，不是有损转码
    if metrics.upsampled and 44100 < sample_rate < 88200:
        note = f"内容止于 {metrics.f_cut:.0f} Hz，采样率疑似由 44.1k 转换而来"
        if verdict == FAIL and not hard:
            verdict = SUSPECT
            score = min(score, t.suspect_score + 12.0)
            reasons.append(note)
        elif note not in reasons:
            reasons.append(note)

    if verdict == FAIL:
        confidence = int(_clamp(60 + score * 0.4, 60, 99))
    elif verdict == SUSPECT:
        confidence = int(_clamp(45 + score * 0.3, 40, 85))
    else:
        confidence = int(_clamp(60 + (100 - score) * 0.4, 50, 99))

    if metrics.low_energy:
        reasons.append("高频整体能量偏弱，本结论仅供参考")
        confidence = int(_clamp(confidence - 15, 20, 99))

    tag_issues = list(meta.get("tag_issues", []) or [])
    if bitdepth.get("pseudo_24bit") and declared_bits:
        tag_issues.append(f"声明 {declared_bits}bit，实际 16bit")

    return {
        "verdict": verdict,
        "score": round(score, 1),
        "confidence": confidence,
        "reasons": reasons,
        "hard_evidence": hard,
        "tag_issues": tag_issues,
    }