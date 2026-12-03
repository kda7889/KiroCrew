"""MAX replies linked to a dashboard chat appear in both surfaces."""

from __future__ import annotations

import json

import pytest
from chat_test_helpers import _make_state

from kiro_crew.dashboard.channel_slots import project_channel_turn_live
from kiro_crew.dashboard.chat_persistence import _save_slot_to_history
from kiro_crew.dashboard.state import row_mid
from kiro_crew.max.dispatch import MaxDispatcher
from kiro_crew.messaging.dispatch_contract import TurnRecord


def _rows(state, key):
    return [
        row
        for line in state.conversation_log._path(key).read_text(encoding="utf-8").splitlines()
        if (row := json.loads(line)).get("role") in {"user", "assistant"}
    ]


@pytest.mark.asyncio
async def test_linked_max_user_message_is_live_before_agent_answers(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:chat-1"
    slot = state.get_or_create_slot(name="chat-1", linked_session_key=key)
    notes = []
    state._broadcast = notes.append
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    user_mid = await dispatch._begin_turn(key, "kirocrew", "from MAX")

    assert user_mid == row_mid(slot.messages[-1])
    assert [(row["role"], row["content"]) for row in slot.messages] == [("user", "from MAX")]
    assert [(row["role"], row["content"]) for row in _rows(state, key)] == [("user", "from MAX")]
    assert [note["role"] for note in notes if note.get("_type") == "chat_message"] == ["user"]
    assert _save_slot_to_history(state, slot, force=True)

    await dispatch._record_turn(
        TurnRecord("answered", key, "kirocrew", "expanded prompt", "reply to MAX", False),
        user_mid=user_mid,
        inbound_text="from MAX",
    )

    assert [(row["role"], row["content"]) for row in slot.messages] == [
        ("user", "from MAX"),
        ("assistant", "reply to MAX"),
    ]
    assert _save_slot_to_history(state, slot, force=True)
    rows = _rows(state, key)
    assert [(row["role"], row["content"]) for row in rows] == [
        ("user", "from MAX"),
        ("assistant", "reply to MAX"),
    ]
    assert [row_mid(row) for row in rows] == [row_mid(row) for row in slot.messages]
    assert [note["role"] for note in notes if note.get("_type") == "chat_message"] == [
        "user",
        "assistant",
    ]


@pytest.mark.asyncio
async def test_failed_max_turn_reuses_early_user_row(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:chat-1"
    slot = state.get_or_create_slot(name="chat-1", linked_session_key=key)
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    user_mid = await dispatch._begin_turn(key, "kirocrew", "from MAX")
    await dispatch._record_failed_turn(key, "kirocrew", "from MAX", user_mid=user_mid)

    assert [row["role"] for row in slot.messages] == ["user", "error"]
    assert _save_slot_to_history(state, slot, force=True)
    rows = [
        json.loads(line)
        for line in state.conversation_log._path(key).read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("role") in {"user", "error"}
    ]
    assert [row["role"] for row in rows] == ["user", "error"]
    assert [row_mid(row) for row in rows] == [row_mid(row) for row in slot.messages]


@pytest.mark.asyncio
async def test_restricted_max_inbound_is_not_projected_early(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:private"
    slot = state.get_or_create_slot(name="private", linked_session_key=key, memory_mode="incognito")
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    assert await dispatch._begin_turn(key, "kirocrew", "private") is None
    assert not slot.messages
    assert not state.conversation_log.has_messages(key)


@pytest.mark.asyncio
async def test_linked_max_turn_is_live_and_durable_once(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:chat-1"
    slot = state.get_or_create_slot(name="chat-1", linked_session_key=key)
    notes = []
    state._broadcast = notes.append
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    await dispatch._record_turn(
        TurnRecord("answered", key, "kirocrew", "from MAX", "reply to MAX", False)
    )

    assert [(row["role"], row["content"]) for row in slot.messages[-2:]] == [
        ("user", "from MAX"),
        ("assistant", "reply to MAX"),
    ]
    assert [
        (note["slot"], note["role"]) for note in notes if note.get("_type") == "chat_message"
    ] == [
        ("chat-1", "user"),
        ("chat-1", "assistant"),
    ]
    assert _save_slot_to_history(state, slot, force=True)
    rows = _rows(state, key)
    assert [(row["role"], row["content"]) for row in rows] == [
        ("user", "from MAX"),
        ("assistant", "reply to MAX"),
    ]
    assert [row_mid(row) for row in rows] == [row_mid(row) for row in slot.messages[-2:]]


@pytest.mark.asyncio
async def test_restricted_linked_chat_keeps_max_turn_out_of_history(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:private"
    slot = state.get_or_create_slot(name="private", linked_session_key=key, memory_mode="incognito")
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    await dispatch._record_turn(
        TurnRecord("answered", key, "kirocrew", "private", "private reply", False)
    )

    assert not slot.messages
    assert not state.conversation_log.has_messages(key)


@pytest.mark.asyncio
async def test_max_turn_without_open_dashboard_slot_still_persists(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:closed-chat"
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    await dispatch._record_turn(TurnRecord("answered", key, "kirocrew", "from MAX", "reply", False))

    assert [(row["role"], row["content"]) for row in _rows(state, key)] == [
        ("user", "from MAX"),
        ("assistant", "reply"),
    ]


def test_slot_save_before_max_writer_does_not_duplicate_rows(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:chat-1"
    slot = state.get_or_create_slot(name="chat-1", linked_session_key=key)
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    mids = project_channel_turn_live(state, key, "from MAX", "reply", broadcast_user=True)
    assert mids is not None
    assert _save_slot_to_history(state, slot, force=True)

    dispatch._persist(key, "from MAX", "reply", "kirocrew", mids)

    assert len(_rows(state, key)) == 2
    assert [row_mid(row) for row in _rows(state, key)] == list(mids)


@pytest.mark.asyncio
async def test_failed_max_turn_keeps_user_message_and_error_in_linked_chat(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:chat-1"
    slot = state.get_or_create_slot(name="chat-1", linked_session_key=key)
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    await dispatch._record_failed_turn(key, "kirocrew", "from MAX")

    assert [(row["role"], row["content"]) for row in slot.messages[-2:]] == [
        ("user", "from MAX"),
        ("error", "Ответ не получен. Проверьте состояние агента."),
    ]
    assert _save_slot_to_history(state, slot, force=True)
    rows = [
        json.loads(line)
        for line in state.conversation_log._path(key).read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("role") in {"user", "error"}
    ]
    assert [(row["role"], row["content"]) for row in rows] == [
        ("user", "from MAX"),
        ("error", "Ответ не получен. Проверьте состояние агента."),
    ]
    assert [row_mid(row) for row in rows] == [row_mid(row) for row in slot.messages[-2:]]


@pytest.mark.asyncio
async def test_failed_max_turn_without_open_slot_is_durable(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:closed-chat"
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    await dispatch._record_failed_turn(key, "kirocrew", "from MAX")

    rows = [
        json.loads(line)
        for line in state.conversation_log._path(key).read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("role") in {"user", "error"}
    ]
    assert [row["role"] for row in rows] == ["user", "error"]


@pytest.mark.asyncio
async def test_failed_max_turn_in_restricted_chat_is_not_saved(tmp_path):
    state = _make_state(tmp_path)
    key = "dashboard:private"
    slot = state.get_or_create_slot(name="private", linked_session_key=key, memory_mode="incognito")
    dispatch = MaxDispatcher(state.sessions, None, None, state.conversation_log)
    dispatch.dashboard_state = state

    await dispatch._record_failed_turn(key, "kirocrew", "private")

    assert not slot.messages
    assert not state.conversation_log.has_messages(key)
