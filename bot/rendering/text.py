"""Monospace Mobile Unicode Table Renderer.

Renders mobile-optimized Unicode comparison tables formatted strictly to
<= 28 characters per line for zero line wrap across iOS, Android, and Desktop
Telegram clients.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _extract_field(payload: Any, field_name: str, default: Any = None) -> Any:
    """Helper to extract field from object or dict."""
    if hasattr(payload, field_name):
        return getattr(payload, field_name)
    if isinstance(payload, dict):
        return payload.get(field_name, default)
    return default


def _extract_str(val: Any) -> str:
    """Extract string value from enum, object, or string."""
    if val is None:
        return ""
    if hasattr(val, "value"):
        return str(val.value)
    if hasattr(val, "name"):
        return str(val.name)
    return str(val)


def _safe_float(val: Any, default: float = 0.0) -> float:
    """Safely convert value to float without raising exceptions."""
    try:
        return float(val) if val is not None else default
    except (ValueError, TypeError):
        return default


EMOJI_SLOT_MAP: Dict[str, str] = {
    "ON": "🟩",
    "OFF": "⬛",
    "MAYBE": "🟨",
    "EMERGENCY": "🚨",
}


def _get_joint_badge(
    joint_str: str,
    alias_a: str,
    alias_b: str,
    single_mode: bool,
    alias_limit: int = 10,
) -> str:
    """Get compact badge representation for table row and current status (fits <= 28 chars)."""
    a_short = (alias_a[:alias_limit] if alias_a else "СЛ1")
    b_short = (alias_b[:alias_limit] if alias_b else "СЛ2")

    if single_mode:
        if joint_str in ("ON", "BOTH_ON"):
            return "🟩Світло є"
        elif joint_str in ("OFF", "BOTH_OFF"):
            return "⬛Відключення"
        elif joint_str in ("MAYBE", "BOTH_MAYBE"):
            return "🟨Можливе"
        elif joint_str == "EMERGENCY":
            return "🚨Аварія"
        return f"⚪{joint_str[:6]}"

    badge_map: Dict[str, str] = {
        "BOTH_ON": "🟢Всюди",
        "GROUP1_ONLY": f"🔵{a_short}",
        "GROUP2_ONLY": f"🟣{b_short}",
        "BOTH_OFF": "Відключення" if alias_limit <= 10 else "⬛Відключення",
        "GROUP1_ON_GROUP2_MAYBE": "🟢Є/Мож",
        "GROUP1_MAYBE_GROUP2_ON": "🟣Мож/Є",
        "GROUP1_OFF_GROUP2_MAYBE": "⬛Ні/Мож",
        "GROUP1_MAYBE_GROUP2_OFF": "⬛Мож/Ні",
        "BOTH_MAYBE": "🟨Сіра",
        "EMERGENCY": "🚨Аварія",
    }
    return badge_map.get(joint_str, f"⚪{joint_str[:6]}")


def _pad_emoji_cell(emoji: str, col_width: int) -> str:
    """Center a 3-column-wide emoji (Telegram monospace) inside a col_width cell."""
    pad_total = max(0, col_width - 3)
    left = pad_total // 2
    right = pad_total - left
    return f"{' ' * left}{emoji}{' ' * right}"


def _uk_plural(n: int, form1: str, form2_4: str, form5: str) -> str:
    """Return Ukrainian noun form for integer n."""
    n_abs = abs(n) % 100
    if 11 <= n_abs <= 19:
        return form5
    last = n_abs % 10
    if last == 1:
        return form1
    if 2 <= last <= 4:
        return form2_4
    return form5


def format_duration_uk(minutes: int) -> str:
    """Format duration in minutes as human-readable Ukrainian text (e.g. '1 година 8 хвилин')."""
    total = max(0, int(minutes))
    hours, mins = divmod(total, 60)
    parts: List[str] = []
    if hours > 0:
        h_word = _uk_plural(hours, "година", "години", "годин")
        parts.append(f"{hours} {h_word}")
    if mins > 0 or hours == 0:
        m_word = _uk_plural(mins, "хвилина", "хвилини", "хвилин")
        parts.append(f"{mins} {m_word}")
    return " ".join(parts)


def _render_timeline_rows(
    raw_timeline: List[Any],
    single_mode: bool,
    joint_timeline_mode: bool,
    alias_a: str,
    alias_b: str,
    col_w_a: int = 3,
    col_w_b: int = 3,
) -> List[str]:
    """Aggregate 48 slots into contiguous HH:MM-HH:MM rows."""
    rows: List[str] = []
    i = 0
    total_slots = len(raw_timeline)
    while i < total_slots:
        item_i = raw_timeline[i]
        joint_state = _extract_str(_extract_field(item_i, "joint_status", "BOTH_MAYBE"))
        sa = _extract_str(_extract_field(item_i, "status_a", "MAYBE"))
        sb = _extract_str(_extract_field(item_i, "status_b", "MAYBE")) if not single_mode else None

        raw_start = _extract_field(item_i, "start_time")
        chunk_start = str(raw_start)[:5] if raw_start else f"{i//2:02d}:{(i%2)*30:02d}"

        j = i
        while j < total_slots:
            item_j = raw_timeline[j]
            curr_joint = _extract_str(_extract_field(item_j, "joint_status", "BOTH_MAYBE"))
            curr_sa = _extract_str(_extract_field(item_j, "status_a", "MAYBE"))
            curr_sb = _extract_str(_extract_field(item_j, "status_b", "MAYBE")) if not single_mode else None

            if joint_timeline_mode:
                if curr_joint != joint_state:
                    break
            elif curr_joint != joint_state or curr_sa != sa or curr_sb != sb:
                break
            j += 1

        last_item = raw_timeline[j - 1]
        raw_end = _extract_field(last_item, "end_time")
        if j >= total_slots:
            chunk_end = "24:00"
        elif raw_end:
            chunk_end = str(raw_end)[:5]
        else:
            chunk_end = f"{j//2:02d}:{(j%2)*30:02d}"

        time_range = f"{chunk_start}-{chunk_end}"
        if single_mode:
            badge = _get_joint_badge(sa, alias_a, alias_b, single_mode)
            rows.append(f"{time_range:11s} │ {badge}")
        elif joint_timeline_mode:
            joint_labels: Dict[str, str] = {
                "BOTH_ON": "🟢 Всюди",
                "GROUP1_ONLY": f"🔵 {alias_a[:11]}",
                "GROUP2_ONLY": f"🟣 {alias_b[:11]}",
                "BOTH_OFF": "⬛ Світла нема",
                "GROUP1_ON_GROUP2_MAYBE": "🟢 Є / Мож",
                "GROUP1_MAYBE_GROUP2_ON": "🟣 Мож / Є",
                "GROUP1_OFF_GROUP2_MAYBE": "⬛ Ні / Мож",
                "GROUP1_MAYBE_GROUP2_OFF": "⬛ Мож / Ні",
                "BOTH_MAYBE": "🟨 Можливо",
                "EMERGENCY": "🚨 Аварія",
            }
            badge = joint_labels.get(
                joint_state,
                _get_joint_badge(joint_state, alias_a, alias_b, False, alias_limit=11),
            )
            rows.append(f"{time_range:11s} │ {badge}")
        else:
            ea = _pad_emoji_cell(EMOJI_SLOT_MAP.get(sa, "⬜"), col_w_a)
            eb = _pad_emoji_cell(EMOJI_SLOT_MAP.get(sb, "⬜") if sb else "⬜", col_w_b)
            rows.append(f"{time_range:11s} │ {ea} │ {eb}".rstrip())
        i = j
    return rows


def _render_summary_lines(
    title: str,
    summary: Any,
    single_mode: bool,
    show_joint: bool,
    alias_a: str,
    alias_b: str,
) -> List[str]:
    """Render daily summary metrics block."""
    out: List[str] = ["", title]
    both_on_h = _extract_field(summary, "both_on_hours", 0.0)
    g1_only_h = _extract_field(summary, "group1_only_hours", 0.0)
    g2_only_h = _extract_field(summary, "group2_only_hours", 0.0)
    both_off_h = _extract_field(summary, "both_off_hours", 0.0)
    uncertain_h = _extract_field(summary, "uncertain_hours", 0.0)

    if single_mode:
        on_hours = both_on_h if _safe_float(both_on_h) > 0 else g1_only_h
        out.append(f"• 🟢 Світло є: {on_hours} год")
        out.append(f"• ⬛ Відключення: {both_off_h} год")
        if _safe_float(uncertain_h) > 0:
            out.append(f"• 🟨 Сіра: {uncertain_h} год")
    else:
        if show_joint:
            out.append(f"• 🟢 Всюди: {both_on_h} год")
            out.append(f"• 🔵 {alias_a[:11]}: {g1_only_h} год")
            out.append(f"• 🟣 {alias_b[:11]}: {g2_only_h} год")
        out.append(f"• ⬛ Відключення: {both_off_h} год")
        if _safe_float(uncertain_h) > 0:
            out.append(f"• 🟨 Сіра: {uncertain_h} год")
    return out


def render_timeline_text(
    timeline_data: Any,
    show_joint: bool = True,
    tomorrow_data: Any = None,
    **kwargs: Any,
) -> str:
    """
    Render mobile monospace Unicode table strictly <= 28 characters wide.
    Supports both dual-slot schedule comparison and single-slot fallback.
    """
    lines: List[str] = []

    # 1. Header extraction
    comp_date = _extract_str(_extract_field(timeline_data, "comparison_date", "11.11.2026")) or "11.11.2026"
    is_emergency = bool(_extract_field(timeline_data, "is_emergency", False))
    stale = bool(_extract_field(timeline_data, "stale", False))

    slot_a = _extract_field(timeline_data, "slot_a") or {}
    slot_b = _extract_field(timeline_data, "slot_b")
    single_mode = slot_b is None

    alias_a = str(_extract_field(slot_a, "alias", "Дім") or "Дім")
    alias_b = str(_extract_field(slot_b, "alias", "Офіс") or "Офіс") if not single_mode else ""
    subgrp_a = str(_extract_field(slot_a, "subgroup_id", "") or "")
    subgrp_b = str(_extract_field(slot_b, "subgroup_id", "") or "") if not single_mode else ""

    summary = _extract_field(timeline_data, "summary") or {}
    raw_timeline = _extract_field(timeline_data, "timeline") or []

    # Title with variation selector matching test_cross_feature contract
    updated_at = _extract_field(timeline_data, "updated_at")
    lines.append(f"⚡️ ДТЕК: {comp_date}")
    if updated_at:
        lines.append(f"🕒 Оновл.: {str(updated_at)[:17]}")
    lines.append(f"🏠 {subgrp_a or '1'}: {alias_a[:18]}")
    if not single_mode:
        lines.append(f"🏢 {subgrp_b or '2'}: {alias_b[:18]}")

    if is_emergency:
        lines.append("🚨 АВАРІЙНІ ВІДКЛЮЧЕННЯ")
    elif stale:
        lines.append("⚠️ Застарілі дані (кеш)")

    lines.append("")

    # 2. Table Column Headers (<= 28 chars)
    joint_timeline_mode = (not single_mode) and bool(show_joint)
    col_w_a = 3
    col_w_b = 3
    table_header_lines: List[str] = []
    if single_mode:
        table_header_lines = [
            "ЧАС         │ СТАН",
            "────────────┼─────────────",
        ]
    elif joint_timeline_mode:
        lines.append("📊 Підсумковий графік:")
        table_header_lines = [
            "ЧАС         │ СВІТЛО",
            "────────────┼───────────────",
        ]
    else:
        name_a = alias_a or "СЛ1"
        name_b = alias_b or "СЛ2"
        if len(name_a) + len(name_b) > 11:
            hdr_a = name_a[:5]
            hdr_b = name_b[: max(1, 11 - len(hdr_a))]
        else:
            hdr_a, hdr_b = name_a, name_b
        col_w_a = max(3, len(hdr_a))
        col_w_b = max(3, len(hdr_b))
        hdr_a = hdr_a.center(col_w_a)
        hdr_b = hdr_b.center(col_w_b)
        table_header_lines = [
            f"ЧАС         │ {hdr_a} │ {hdr_b}",
            f"{'─' * 12}┼{'─' * (col_w_a + 2)}┼{'─' * (col_w_b + 1)}",
        ]
    lines.extend(table_header_lines)

    # 3. Contiguous Time Window Aggregation (30-min precision HH:MM-HH:MM)
    lines.extend(
        _render_timeline_rows(
            raw_timeline=raw_timeline,
            single_mode=single_mode,
            joint_timeline_mode=joint_timeline_mode,
            alias_a=alias_a,
            alias_b=alias_b,
            col_w_a=col_w_a,
            col_w_b=col_w_b,
        )
    )

    has_tomorrow = False
    tmw_summary = None
    if tomorrow_data is not None:
        tmw_timeline = _extract_field(tomorrow_data, "timeline", []) or []
        if tmw_timeline:
            has_tomorrow = True
            tmw_summary = _extract_field(tomorrow_data, "summary", {}) or {}
            tmw_date = _extract_str(_extract_field(tomorrow_data, "comparison_date", ""))
            lines.append("")
            lines.append(f"📅 Завтра ({tmw_date}):" if tmw_date else "📅 Завтра:")
            lines.extend(table_header_lines)
            lines.extend(
                _render_timeline_rows(
                    raw_timeline=tmw_timeline,
                    single_mode=single_mode,
                    joint_timeline_mode=joint_timeline_mode,
                    alias_a=alias_a,
                    alias_b=alias_b,
                    col_w_a=col_w_a,
                    col_w_b=col_w_b,
                )
            )

    # 4. Summary Statistics Section
    today_title = "📊 Підсумок (сьогодні):" if has_tomorrow else "📊 Підсумок доби:"
    lines.extend(_render_summary_lines(today_title, summary, single_mode, show_joint, alias_a, alias_b))
    if has_tomorrow and tmw_summary is not None:
        lines.extend(_render_summary_lines("📊 Підсумок (завтра):", tmw_summary, single_mode, show_joint, alias_a, alias_b))

    # 5. Now Indicator and Countdown
    lines.append("")
    cur_joint = _extract_str(_extract_field(summary, "current_joint_status", "BOTH_MAYBE"))
    cur_badge = _get_joint_badge(cur_joint, alias_a, alias_b, single_mode, alias_limit=16)
    lines.append(f"📍 Зараз: {cur_badge}")

    next_trans_time = _extract_field(summary, "next_transition_time")
    min_to_trans = _extract_field(summary, "minutes_to_next_transition")

    if min_to_trans is not None and next_trans_time:
        dur_text = format_duration_uk(int(min_to_trans))
        lines.append(f"⏳ До зміни ({next_trans_time}):")
        lines.append(f"  {dur_text}")
    elif min_to_trans is not None:
        dur_text = format_duration_uk(int(min_to_trans))
        lines.append("⏳ До зміни:")
        lines.append(f"  {dur_text}")
    elif next_trans_time:
        lines.append(f"⏳ До зміни: {next_trans_time}")
    else:
        lines.append("⏳ До зміни: —")

    clamped_lines = [line[:28] for line in lines]
    return "\n".join(clamped_lines)


class TextRenderer:
    """Monospace table renderer supporting class-level and instance-level invocation."""

    @classmethod
    def render_timeline_text(cls, timeline_data: Any, **kwargs: Any) -> str:
        return render_timeline_text(timeline_data, **kwargs)

    render = render_timeline_text
