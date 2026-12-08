"""Pure Round-8 aggregation and event-heatmap functions.

The module deliberately accepts plain dictionaries and returns plain
dictionaries.  Database queries, authorization, anonymity policy, translation,
and templates stay in their respective phase-2 layers.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from statistics import fmean
from typing import Any, Iterable, Mapping, Sequence

from . import periods as P
from .questions import NA_SENTINEL

RAW_UNAVAILABLE_REASON = (
    "Raw average unavailable: questions use different scales and do not have "
    "the same linked composition."
)


def _numeric(values: Iterable[Any]) -> list[float]:
    return [float(value) for value in values
            if isinstance(value, (int, float)) and not isinstance(value, bool)]


def _eligible(series: Mapping[str, Sequence[dict]]) -> dict[str, list[dict]]:
    return {key: [q for q in questions if q.get("type") == "scale" and
                  isinstance(q.get("min"), (int, float)) and
                  isinstance(q.get("max"), (int, float)) and q["min"] < q["max"]]
            for key, questions in series.items()}


def _linked_classes(series: Mapping[str, Sequence[dict]]) -> dict[str, dict[str, dict]] | None:
    """link id -> series id -> one question, or None when composition differs."""
    if not series:
        return {}
    classes: dict[str, dict[str, dict]] = defaultdict(dict)
    for series_id, questions in series.items():
        for question in questions:
            link = question.get("link_id")
            if link in (None, "") or series_id in classes[str(link)]:
                return None
            classes[str(link)][series_id] = question
    expected = set(series)
    if any(set(members) != expected for members in classes.values()):
        return None
    # Every series must have exactly the same number of linked classes.
    if any(len(questions) != len(classes) for questions in series.values()):
        return None
    for members in classes.values():
        ranges = {(question["min"], question["max"]) for question in members.values()}
        if len(ranges) != 1:
            return None
    return dict(classes)


def value_mode_availability(series: Mapping[str, Sequence[dict]]) -> dict[str, Any]:
    """Return rule-7 raw availability and the stable theoretical raw range."""
    eligible = _eligible(series)
    ranges = {(q["min"], q["max"]) for questions in eligible.values() for q in questions}
    if len(ranges) <= 1:
        raw_range = next(iter(ranges), None)
        return {"normalised": True, "raw": True, "composition": "same_scale",
                "raw_reason": None, "raw_range": raw_range, "linked_classes": None}
    classes = _linked_classes(eligible)
    if classes is None:
        return {"normalised": True, "raw": False, "composition": "incompatible",
                "raw_reason": RAW_UNAVAILABLE_REASON, "raw_range": None,
                "linked_classes": None}
    # Each class has one common counterpart range.  The fixed axis is the
    # arithmetic mean of the full composition's minima/maxima.
    class_ranges = [next(iter({(q["min"], q["max"]) for q in members.values()}))
                    for members in classes.values()]
    raw_range = ((fmean(lo for lo, _hi in class_ranges),
                  fmean(hi for _lo, hi in class_ranges)) if class_ranges else None)
    return {"normalised": True, "raw": True, "composition": "linked",
            "raw_reason": None, "raw_range": raw_range,
            "linked_classes": tuple(sorted(classes))}


def category_group_values(series: Mapping[str, Sequence[dict]], periods: Sequence[str], *,
                          mode: str = "normalised") -> dict[str, Any]:
    """Aggregate ordinary scale questions with equal question weight.

    Each question dict is ``{id,type,min,max,link_id?,answers}``, where
    ``answers`` maps period keys to an iterable of stored values.  ``"na"`` is
    counted but never numeric.  Change and all non-scale questions are ignored.
    """
    eligible = _eligible(series)
    availability = value_mode_availability(eligible)
    if mode not in ("normalised", "raw"):
        raise ValueError("invalid_mode")
    if mode == "raw" and not availability["raw"]:
        raise ValueError("raw_unavailable")
    linked = _linked_classes(eligible) if availability["composition"] == "linked" else None
    result: dict[str, dict[str, dict[str, Any]]] = {series_id: {} for series_id in eligible}
    for period in periods:
        complete_links: set[str] | None = None
        if linked is not None:
            complete_links = {
                link for link, members in linked.items()
                if all(_numeric((question.get("answers") or {}).get(period, ()))
                       for question in members.values())
            }
        for series_id, questions in eligible.items():
            question_values: list[float] = []
            numeric_count = na_count = answered_questions = 0
            for question in questions:
                raw_values = list((question.get("answers") or {}).get(period, ()))
                numbers = _numeric(raw_values)
                na_count += sum(value == NA_SENTINEL for value in raw_values)
                if not numbers:
                    continue
                if complete_links is not None and str(question.get("link_id")) not in complete_links:
                    continue
                numeric_count += len(numbers)
                # Weekly questionnaires: one value per respondent instead of one per answer.
                mean = fmean((question.get("units") or {}).get(period) or numbers)
                question_values.append(
                    mean if mode == "raw" else
                    100.0 * (mean - question["min"]) / (question["max"] - question["min"])
                )
                answered_questions += 1
            result[series_id][period] = {
                "value": fmean(question_values) if question_values else None,
                "numeric_answers": numeric_count,
                "cant_assess": na_count,
                "answered_questions": answered_questions,
                "eligible_questions": len(questions),
                "complete_linked_questions": len(complete_links) if complete_links is not None else None,
                "linked_questions": len(linked) if linked is not None else None,
            }
    return {"mode": mode, "availability": availability, "series": result}


def entry_aggregate(questions: Sequence[dict], answers: Mapping[str, Any], *,
                    mode: str = "normalised", eligible_link_ids: set[str] | None = None
                    ) -> dict[str, Any]:
    """One event's category/group value; never combines multiple events."""
    values: list[float] = []
    na_count = numeric_count = 0
    for question in questions:
        if question.get("type") != "scale":
            continue
        if eligible_link_ids is not None and str(question.get("link_id")) not in eligible_link_ids:
            continue
        value = answers.get(str(question["id"]))
        if value == NA_SENTINEL:
            na_count += 1
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        numeric_count += 1
        values.append(float(value) if mode == "raw" else
                      100.0 * (float(value) - question["min"]) /
                      (question["max"] - question["min"]))
    return {"value": fmean(values) if values else None, "questions": len(values),
            "numeric_answers": numeric_count, "cant_assess": na_count}


def direction_aware_trend_sign(first: float | None, last: float | None, direction: str,
                               *, epsilon: float = 1e-12) -> int | None:
    """1 = semantically better, -1 = worse, 0 = unchanged, None = missing."""
    if first is None or last is None:
        return None
    if direction not in ("better", "worse"):
        raise ValueError("invalid_direction")
    delta = last - first
    sign = 0 if abs(delta) <= epsilon else 1 if delta > 0 else -1
    return -sign if direction == "worse" else sign


def periodic_expectations(stage: Mapping[str, Any], respondent_ids: Iterable[Any], start: date,
                          end: date, *, excluded_period_keys: set[str] | None = None
                          ) -> list[dict[str, Any]]:
    """Expected events for once/daily/weekly using the same period constructor as fill."""
    periodicity = str(stage["periodicity"])
    if periodicity in (P.FREE, P.CUSTOM) or stage.get("start_date") is None:
        return []
    stage_start = max(start, stage["start_date"])
    stage_end = min(end, stage.get("end_date") or end)
    periods = P.stage_periods(stage_start, stage_end, periodicity,
                              bool(stage.get("school_days_only")), until=end)
    excluded_period_keys = set(excluded_period_keys or ())
    out = []
    for respondent_id in respondent_ids:
        for period in periods:
            if period.key in excluded_period_keys:
                continue
            out.append({"respondent_id": respondent_id, "stage_id": stage["id"],
                        "period_key": period.key, "event_date": period.end,
                        "event_time": None, "subject_id": None,
                        "schedule_mode": None, "period_start": period.start,
                        "period_end": period.end})
    return out


def _slot_for(slots: Sequence[Mapping[str, Any]], day: date) -> str | None:
    return next((str(slot["key"]) for slot in slots if slot["start"] <= day <= slot["end"]), None)


def _event_key(event: Mapping[str, Any]) -> tuple[Any, Any, Any, Any]:
    return (event.get("respondent_id"), event.get("stage_id"), event.get("period_key"),
            event.get("subject_id"))


def build_heatmap(slots: Sequence[Mapping[str, Any]], row_groups: Sequence[Mapping[str, Any]],
                  expectations: Sequence[Mapping[str, Any]], completed: Sequence[Mapping[str, Any]], *,
                  schedule_modes: set[str] | None = None, time_of_day_values: set[Any] | None = None,
                  aggregate_questions: Sequence[dict] | None = None,
                  aggregate_mode: str = "normalised",
                  eligible_links_by_slot: Mapping[str, set[str]] | None = None,
                  today: date | None = None) -> dict[str, Any]:
    """Build respondent×questionnaire groups and one sub-row per question.

    ``row_groups`` records have ``respondent_id``, ``stage_id``, ``role``,
    ``label``, and ``questions`` (``id``, label metadata).  Completed records
    carry ``answers``, actual ``at`` datetime, and optional ``time_of_day``.
    Matching uses only existing respondent/stage/period/subject context.
    """
    slot_keys = [str(slot["key"]) for slot in slots]
    slot_by_key = {str(slot["key"]): slot for slot in slots}
    schedule_modes = set(schedule_modes or ())
    time_of_day_values = set(time_of_day_values or ())
    all_expected = [dict(event) for event in expectations]
    expected_by_context = {_event_key(event): event for event in all_expected}
    expected = [event for event in all_expected
                if not schedule_modes or event.get("schedule_mode") in schedule_modes]
    all_completed = [dict(event) for event in completed]
    # A completed event keeps an expectation satisfied even when the answer
    # filter hides its tiles.  This prevents a false Missed state.
    completion_keys = {_event_key(event) for event in all_completed}
    visible_completed = []
    for event in all_completed:
        expected_match = expected_by_context.get(_event_key(event))
        schedule_mode = event.get("schedule_mode") or (
            expected_match.get("schedule_mode") if expected_match else None)
        if schedule_modes and schedule_mode not in schedule_modes:
            continue
        if time_of_day_values and event.get("time_of_day") not in time_of_day_values:
            continue
        visible_completed.append(event)
    expected_by_group_slot: dict[tuple[Any, Any, str], list[dict]] = defaultdict(list)
    for event in expected:
        slot = _slot_for(slots, event["event_date"])
        if slot is not None:
            expected_by_group_slot[(event.get("respondent_id"), event.get("stage_id"), slot)].append(event)
    completed_by_group_slot: dict[tuple[Any, Any, str], list[dict]] = defaultdict(list)
    for event in visible_completed:
        at = event.get("at")
        day = at.date() if isinstance(at, datetime) else event.get("event_date")
        slot = _slot_for(slots, day) if isinstance(day, date) else None
        if slot is not None:
            completed_by_group_slot[(event.get("respondent_id"), event.get("stage_id"), slot)].append(event)

    rows: list[dict[str, Any]] = []
    for group in row_groups:
        base = (group["respondent_id"], group["stage_id"])
        subrows: list[tuple[str, Any, str]] = []
        if aggregate_questions is not None:
            subrows.append(("aggregate", None, str(group.get("aggregate_label") or "")))
        for question in group.get("questions", ()):
            subrows.append(("question", str(question["id"]), str(question.get("label") or "")))
        for row_kind, question_id, label in subrows:
            cells: dict[str, list[dict[str, Any]]] = {}
            for slot in slot_keys:
                key = (base[0], base[1], slot)
                tiles: list[dict[str, Any]] = []

                def completed_tile(event: Mapping[str, Any]) -> dict[str, Any]:
                    at = event.get("at")
                    order = ((at.date(), at.time()) if isinstance(at, datetime)
                             else (event.get("event_date") or date.min, time.min))
                    if row_kind == "aggregate":
                        value = entry_aggregate(
                            aggregate_questions or (), event.get("answers") or {}, mode=aggregate_mode,
                            eligible_link_ids=(eligible_links_by_slot or {}).get(slot))
                        return {"state": "completed", "entry_id": event.get("entry_id"),
                                "at": event.get("at"), "event_date": order[0],
                                "value": value["value"], "cant_assess": value["cant_assess"],
                                "late": bool(event.get("late")),
                                "missed_week": bool(event.get("missed_week")), "_order": order}
                    answer = (event.get("answers") or {}).get(question_id)
                    return {"state": "completed", "entry_id": event.get("entry_id"),
                            "at": event.get("at"), "event_date": order[0], "value": answer,
                            "cant_assess": answer == NA_SENTINEL, "late": bool(event.get("late")),
                            "missed_week": bool(event.get("missed_week")), "_order": order}

                slot_meta = slot_by_key[slot]
                if group.get("daily_layout"):
                    expected_weekdays = tuple(group.get("expected_weekdays") or ())
                    column_dates = [
                        slot_meta["start"] + timedelta(days=offset)
                        for offset in range((slot_meta["end"] - slot_meta["start"]).days + 1)
                        if (slot_meta["start"] + timedelta(days=offset)).weekday()
                        in expected_weekdays
                    ]
                    expected_events = expected_by_group_slot.get(key, ())
                    completed_events = sorted(
                        completed_by_group_slot.get(key, ()),
                        key=lambda event: (event.get("at") or datetime.min,
                                           str(event.get("period_key") or "")))
                    for column_date in column_dates:
                        day_expected = [event for event in expected_events
                                        if event.get("event_date") == column_date]
                        expected_keys = {_event_key(event) for event in day_expected}
                        completed_event = next((
                            event for event in completed_events
                            if event.get("event_date") == column_date
                            and _event_key(event) in expected_keys
                        ), None)
                        if completed_event is not None:
                            tile = completed_tile(completed_event)
                        else:
                            missed = next((event for event in day_expected
                                           if _event_key(event) not in completion_keys), None)
                            tile = ({"state": "pending" if column_date == today else "missed", "entry_id": None,
                                     "event_date": column_date,
                                     "event_time": missed.get("event_time"),
                                     "period_key": missed.get("period_key"),
                                     "subject_id": missed.get("subject_id")}
                                    if missed is not None else
                                    {"state": "not_expected", "event_date": column_date})
                        tile["_order"] = (column_date, tile.get("event_time") or time.min)
                        tiles.append(tile)
                else:
                    for event in sorted(completed_by_group_slot.get(key, ()), key=lambda event: (
                            event.get("at") or datetime.min,
                            str(event.get("period_key") or ""))):
                        tiles.append(completed_tile(event))
                    absent = [event for event in expected_by_group_slot.get(key, ())
                              if _event_key(event) not in completion_keys]
                    for event in sorted(absent, key=lambda event: (
                            event.get("event_date"), event.get("event_time") or time.min,
                            event.get("subject_id") or 0)):
                        # A weekly questionnaire stays open until the end of its catch-up.
                        is_open = event.get("open", event.get("event_date") == today)
                        tiles.append({"state": "pending" if is_open else "missed",
                                      **({"open_week": event["open"]} if "open" in event else {}),
                                      "entry_id": None,
                                      "event_date": event.get("event_date"),
                                      "event_time": event.get("event_time"),
                                      "period_key": event.get("period_key"),
                                      "subject_id": event.get("subject_id"),
                                      "_order": (event.get("event_date") or date.min,
                                                 event.get("event_time") or time.min)})
                tiles.sort(key=lambda tile: tile.get("_order", (date.min, time.min)))
                for tile in tiles:
                    tile.pop("_order", None)
                if not tiles and not expected_by_group_slot.get(key):
                    tiles = [{"state": "not_expected"}]
                cells[slot] = tiles
            rows.append({"role": group["role"], "respondent_id": group["respondent_id"],
                         "respondent_label": group["label"], "stage_id": group["stage_id"],
                         "questionnaire_label": group.get("questionnaire_label", ""),
                         "fixed_weekdays": bool(group.get("fixed_weekdays")),
                         "daily_layout": bool(group.get("daily_layout")),
                         "day_columns": bool(group.get("day_columns", group.get("daily_layout"))),
                         "expected_weekdays": tuple(group.get("expected_weekdays") or ()),
                         "row_kind": row_kind, "question_id": question_id,
                         "label": label, "cells": cells})
    return {"slots": [dict(slot) for slot in slots], "rows": rows,
            "roles": list(dict.fromkeys(row["role"] for row in rows))}
