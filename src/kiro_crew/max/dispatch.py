"""Small MAX adapter around shared command, session, turn and approval logic."""

import asyncio
import logging
from dataclasses import dataclass

from kiro_crew.agent_switch_command import (
    ChannelAgentPicks,
    handle_channel_agent_command,
)
from kiro_crew.config.loader import default_template
from kiro_crew.max.renderer import MaxRenderer
from kiro_crew.max.sessions import MaxSessions
from kiro_crew.messaging.approval import (
    TextReplyApprovalDecider,
    deliver_verdict,
    parse_approval_reply,
    pending_for,
)
from kiro_crew.messaging.conversation import ConversationState, reserve_new_generation
from kiro_crew.messaging.dispatch import ChannelTurn, drive_turn
from kiro_crew.messaging.inbound_spool import InboundRoute
from kiro_crew.messaging.link import build_dm_session_key, seed_generation
from kiro_crew.messaging.queue_drain import owner_token
from kiro_crew.messaging.session_resume import ResumeReleaseError, persisted_session_agent
from kiro_crew.start_priority import person_priority

HELP = """Kiro Crew • MAX

Чаты и боты
/sessions [поиск] — выбрать существующую сессию кнопкой
/bots [имя] — активные чаты ботов Crew
/new — отдельная новая беседа MAX
/unlink — отключить выбранную сессию

Работа
/agents — доступные агенты; /agent имя — выбрать для беседы MAX
/status — текущий контекст и состояние
/stop — остановить ответ
/web или /mobile — открыть панель

Согласования инструментов: 1 — один раз, 2 — отказ, 3 — доверять сессии.
Также работают /approve и /deny. Без ответа за 5 минут — отказ.
Для смены сессии сначала завершите ответ или отправьте /stop.
Чтобы сменить агента подключённого чата: /new, затем /agent имя."""


@dataclass
class _RunningTurn:
    key: str
    task: asyncio.Task


class MaxDispatcher:
    def __init__(self, sessions, ctx_builder, cfg, conv_log=None):
        self.sessions = sessions
        self.ctx_builder = ctx_builder
        self.cfg = cfg
        self.conv_log = conv_log
        self.transport = None
        self.dashboard_owner = lambda: None
        self.picks = ChannelAgentPicks[str]()
        self._conv = ConversationState(seed_fn=self._seed, bucket_fn=self._agent)
        self._turns = {}
        self.dashboard_state = None
        self.sessions_ui = MaxSessions(sessions, conv_log) if conv_log is not None else None

    def _agent(self, uid):
        return self.picks.resolve(uid, default_template(self.cfg))

    def _seed(self, uid):
        return seed_generation(
            self.sessions,
            channel="max",
            agent=self._agent(uid),
            user_id=uid,
            dm_scope="per-channel-peer",
        )

    def _key(self, uid):
        return build_dm_session_key(
            "max",
            self._agent(uid),
            uid,
            gen=self._conv.current_gen(uid),
            dm_scope="per-channel-peer",
        )

    async def handle_message(self, inbound):
        transport = self.transport
        if transport is None:
            return
        if not transport.authorize(inbound):
            return
        from kiro_crew.messaging.identity import channel_inbound_permitted

        if not await channel_inbound_permitted("max"):
            return
        uid = inbound.user_id
        # Help and login do not require a session or provider.
        text = inbound.text.strip()
        command, _, arg = text.partition(" ")
        command = {
            "/agents": "/agent",
            "/session": "/sessions",
            "/bot": "/bots",
            "/cancel": "/stop",
        }.get(command, command)
        if command == "/help":
            await transport.send_message(uid, HELP)
            return
        if command == "/ping":
            await transport.send_message(uid, "pong")
            return
        if command in ("/web", "/mobile"):
            from kiro_crew.max.login import login_link

            try:
                link = login_link(self.cfg.dashboard.url, int(uid), self.dashboard_owner())
            except ValueError as exc:
                await transport.send_message(uid, str(exc))
            else:
                # Deliberate credential delivery, like Telegram's login command.
                await transport.client.send(int(uid), link)
            return
        key = self._key(uid)
        if command == "/status":
            if self.sessions_ui is not None:
                resolution = self.sessions_ui.controller.binder.resolve_inbound(
                    self.sessions_ui.link(uid)
                )
                if resolution.ambiguous:
                    await transport.send_message(
                        uid,
                        "MAX: неоднозначная привязка. /unlink — отключить; /sessions — выбрать заново.",
                    )
                    return
                key = resolution.key or key
                title = await self.sessions_ui._title(key)
            else:
                title = key
            if title in (key, key.removeprefix("dashboard:")):
                title = "Беседа MAX"
            from kiro_crew.max.sessions import _safe

            is_running = uid in self._turns and not self._turns[uid].task.done()
            state = (
                "ожидает согласования"
                if pending_for(key, uid)
                else "отвечает" if is_running else "готов"
            )
            agent = await self._session_agent(uid, key)
            await transport.send_message(
                uid,
                f"Kiro Crew • MAX\nЧат: {_safe(title)}\nАгент: {_safe(agent)}\nСостояние: {state}\n/sessions • /bots • /help",
            )
            return
        if command == "/stop":
            from kiro_crew.messaging.commands import note_user_stop

            running = self._turns.get(uid)
            if running is not None and not running.task.done():
                key = running.key
            elif self.sessions_ui is not None:
                resolution = self.sessions_ui.controller.binder.resolve_inbound(
                    self.sessions_ui.link(uid)
                )
                if resolution.ambiguous:
                    await transport.send_message(
                        uid, "Неоднозначная привязка. /unlink — восстановить выбор."
                    )
                    return
                key = resolution.key or key
            await note_user_stop(self.sessions, key, owner_token("max", (uid,)))
            if running is not None and not running.task.done():
                running.task.cancel()
            await self.sessions.stop_turn(key)
            await transport.send_message(uid, "Остановка запрошена.")
            return
        if command in ("/sessions", "/bots"):
            if self.sessions_ui is None:
                await transport.send_message(uid, "История недоступна. /new — новая беседа.")
            else:
                await self.sessions_ui.show(
                    transport, uid, arg, key, self.dashboard_state, bots=command == "/bots"
                )
            return
        if command in ("/new", "/unlink") and self.sessions_ui is not None:
            if uid in self._turns and not self._turns[uid].task.done():
                await transport.send_message(uid, "Сначала остановите текущий ответ: /stop.")
                return
            try:
                await self.sessions_ui.release(uid)
            except ResumeReleaseError:
                await transport.send_message(
                    uid, "Не удалось отключить сессию. Сообщение не обработано."
                )
                return
            if command == "/unlink":
                await transport.send_message(
                    uid, "Привязка снята. /sessions — выбрать другой чат; /new — новая беседа."
                )
                return
        elif command == "/unlink":
            await transport.send_message(uid, "Привязки нет. /sessions — список чатов.")
            return
        if self.sessions_ui is not None and command not in ("/agent", "/new"):
            decision = await self.sessions_ui.route(uid)
            if decision.refusal:
                await transport.send_message(uid, decision.refusal)
                await self.sessions_ui.settle(uid, decision)
                return
            key = decision.resumed_key or key
        if command in ("/approve", "/deny"):
            verdict = "approve" if command == "/approve" else "deny"
            receipt = deliver_verdict(key, verdict, uid, sessions=self.sessions)
            await transport.send_message(uid, receipt)
            return
        if pending_for(key, uid):
            verdict = parse_approval_reply(text)
            if verdict:
                receipt = deliver_verdict(key, verdict, uid, sessions=self.sessions)
                await transport.send_message(uid, receipt)
                return
            await transport.send_message(uid, "Use /approve or /deny for the pending tool.")
            if command != "/stop":
                return
        if uid in self._turns and not self._turns[uid].task.done():
            await transport.send_message(uid, "A reply is running. Use /stop first.")
            return
        if command == "/agent":
            if (
                arg
                and self.sessions_ui is not None
                and self.sessions_ui.controller.binder.resumed_session(self.sessions_ui.link(uid))
                is not None
            ):
                await transport.send_message(
                    uid,
                    "Подключён существующий чат. Для другого агента: /new, затем /agent имя. Текущий чат сохранится.",
                )
                return
            reply = await handle_channel_agent_command(
                self.picks,
                uid,
                arg,
                conv=self._conv,
                configured=default_template(self.cfg),
                sessions=self.sessions,
                session_key=lambda: self._key(uid),
            )
            await transport.send_message(uid, reply)
            return
        if command == "/new":
            self._conv.bump_gen(uid)
            saved = await reserve_new_generation(self.sessions, self._key(uid), channel_type="max")
            await transport.send_message(uid, "New session." if saved else "Session save failed.")
            return
        if command.startswith("/"):
            await transport.send_message(uid, "Неизвестная команда. /help — доступные действия.")
            return
        agent = await self._session_agent(uid, key)
        renderer = MaxRenderer(transport, uid, key)
        decider = TextReplyApprovalDecider(key, self.sessions)
        recorded_answer = False
        inbound_mid: str | None = None

        async def record_turn(record):
            nonlocal recorded_answer
            if record.kind != "failed":
                recorded_answer = True
            await self._record_turn(record, user_mid=inbound_mid, inbound_text=text)

        turn = ChannelTurn(
            channel_type="max",
            owner=owner_token("max", (uid,)),
            session_key=key,
            conversation_id=f"max:{uid}",
            agent=agent,
            user_text=text,
            renderer=renderer,
            approval_mode="interactive",
            decider=decider,
            auto_approve_session=decider.trusted,
            inbound_route=InboundRoute(conversation_id=uid, user_id=uid, text=text),
            start_priority=person_priority(inbound.person_origin),
            still_admitted=lambda: transport.access.allowed(int(uid))
            and (self.sessions_ui is None or self.sessions_ui.admitted(uid, key, self._key(uid))),
            record_turn=record_turn,
            after_persist=self._surface_new_session,
        )
        started = asyncio.Event()

        async def report_failure():
            try:
                await self._record_failed_turn(key, agent, text, user_mid=inbound_mid)
            except Exception:
                logging.getLogger(__name__).warning(
                    "MAX failed turn could not be recorded", exc_info=True
                )
            try:
                await transport.send_message(uid, "Ответ не получен. Проверьте состояние агента.")
            except Exception:
                logging.getLogger(__name__).warning(
                    "MAX failed turn notice could not be delivered", exc_info=True
                )

        async def run():
            nonlocal inbound_mid
            try:
                inbound_mid = await self._begin_turn(key, agent, text)
                started.set()
                outcome = await drive_turn(
                    turn, sessions=self.sessions, ctx_builder=self.ctx_builder
                )
                if (
                    outcome is not None
                    and outcome.verdict.value == "failed"
                    and not recorded_answer
                ):
                    await report_failure()
            except asyncio.CancelledError:
                started.set()
                raise
            except Exception:  # noqa: BLE001 -- report a fixed error without provider secrets
                started.set()
                await report_failure()
            finally:
                entry = pending_for(key, uid)
                if entry:
                    deliver_verdict(key, "deny", uid)

        self._turns[uid] = _RunningTurn(key, asyncio.create_task(run()))
        await started.wait()

    async def _session_agent(self, uid, key):
        if self.sessions_ui is not None and key != self._key(uid):
            saved = await asyncio.to_thread(persisted_session_agent, self.conv_log, key)
            if saved:
                return saved
        return self._agent(uid)

    async def handle_callback(self, raw):
        callback = raw.get("callback") or {}
        user = callback.get("user") or {}
        uid = user.get("user_id")
        message = raw.get("message") or {}
        if not isinstance(uid, int) or user.get("is_bot") or self.transport is None:
            return False
        await self.transport._refresh()
        if (
            not self.transport.access.allowed(uid)
            or (message.get("recipient") or {}).get("chat_type") != "dialog"
        ):
            return False
        uid = str(uid)
        if self.sessions_ui is None:
            return False
        if uid in self._turns and not self._turns[uid].task.done():
            await self.transport.client.answer(
                callback["callback_id"], "Сначала остановите текущий ответ: /stop."
            )
            return False
        chosen = await self.sessions_ui.choose(
            self.transport,
            uid,
            str(callback.get("payload") or ""),
            str((message.get("body") or {}).get("mid") or ""),
            self._key(uid),
        )
        await self.transport.client.answer(
            callback["callback_id"],
            "Сессия подключена" if chosen else "Выбор не выполнен: откройте /sessions снова",
        )
        return chosen

    async def _begin_turn(self, key, agent, text) -> str | None:
        if self.conv_log is None:
            return None
        from kiro_crew.dashboard.channel_slots import project_channel_turn_live
        from kiro_crew.dashboard.handlers._shared import _probe_persisted_session
        from kiro_crew.history import _redact_at_write_boundary, mint_row_mid
        from kiro_crew.messaging.upload_gate import session_is_restricted

        if await session_is_restricted(
            self.dashboard_state,
            key,
            persisted_probe=_probe_persisted_session,
            unknown_denies=False,
        ):
            return None
        user = await asyncio.to_thread(_redact_at_write_boundary, "user", text)
        mids = project_channel_turn_live(self.dashboard_state, key, user, "", broadcast_user=True)
        user_mid = mids[0] if mids else mint_row_mid()

        def persist():
            with self.conv_log.atomic_appends(key):
                self.conv_log.append_if_absent(key, "user", user, agent=agent, mid=user_mid)

        await asyncio.to_thread(persist)
        return user_mid

    async def _record_turn(self, record, *, user_mid=None, inbound_text=None) -> None:
        if record.kind == "failed" or self.conv_log is None:
            return
        from kiro_crew.dashboard.channel_slots import (
            project_channel_row_live,
            project_channel_turn_live,
        )
        from kiro_crew.dashboard.handlers._shared import _probe_persisted_session
        from kiro_crew.history import _redact_at_write_boundary, mint_row_mid
        from kiro_crew.messaging.upload_gate import session_is_restricted

        key = record.session_key
        if await session_is_restricted(
            self.dashboard_state,
            key,
            persisted_probe=_probe_persisted_session,
            unknown_denies=False,
        ):
            return
        user, reply = await asyncio.to_thread(
            lambda: (
                _redact_at_write_boundary(
                    "user", inbound_text if inbound_text is not None else record.user_text
                ),
                _redact_at_write_boundary("assistant", record.reply_text),
            )
        )
        if user_mid is not None:
            assistant_mid = (
                project_channel_row_live(self.dashboard_state, key, "assistant", reply, "msg msg-a")
                if reply
                else None
            )

            def persist():
                with self.conv_log.atomic_appends(key):
                    self.conv_log.append_if_absent(
                        key, "user", user, agent=record.agent, mid=user_mid
                    )
                    if reply:
                        self.conv_log.append_if_absent(
                            key,
                            "assistant",
                            reply,
                            agent=record.agent,
                            mid=assistant_mid or mint_row_mid(),
                        )

            await asyncio.to_thread(persist)
            return
        mirror_mids = project_channel_turn_live(
            self.dashboard_state, key, user, reply, broadcast_user=True
        )
        await asyncio.to_thread(self._persist, key, user, reply, record.agent, mirror_mids)

    async def _record_failed_turn(self, key, agent, text, *, user_mid=None) -> None:
        if self.conv_log is None:
            return
        from kiro_crew.dashboard.channel_slots import (
            project_channel_row_live,
            project_channel_turn_live,
        )
        from kiro_crew.dashboard.handlers._shared import _probe_persisted_session
        from kiro_crew.history import _redact_at_write_boundary, mint_row_mid
        from kiro_crew.messaging.upload_gate import session_is_restricted

        if await session_is_restricted(
            self.dashboard_state,
            key,
            persisted_probe=_probe_persisted_session,
            unknown_denies=False,
        ):
            return
        user = await asyncio.to_thread(_redact_at_write_boundary, "user", text)
        error = "Ответ не получен. Проверьте состояние агента."
        mids = (
            project_channel_turn_live(self.dashboard_state, key, user, "", broadcast_user=True)
            if user_mid is None
            else None
        )
        error_mid = project_channel_row_live(
            self.dashboard_state, key, "error", error, "msg msg-err"
        )

        def persist():
            with self.conv_log.atomic_appends(key):
                self.conv_log.append_if_absent(
                    key,
                    "user",
                    user,
                    agent=agent,
                    mid=user_mid or (mids[0] if mids else mint_row_mid()),
                )
                self.conv_log.append_if_absent(
                    key, "error", error, agent=agent, mid=error_mid or mint_row_mid()
                )

        await asyncio.to_thread(persist)

    def _persist(self, key, user, reply, agent, mirror_mids=None):
        from kiro_crew.history import mint_row_mid

        with self.conv_log.atomic_appends(key):
            if mirror_mids is not None:
                user_mid, assistant_mid = mirror_mids
                self.conv_log.append_if_absent(key, "user", user, agent=agent, mid=user_mid)
                if reply:
                    self.conv_log.append_if_absent(
                        key, "assistant", reply, agent=agent, mid=assistant_mid
                    )
            else:
                self.conv_log.append(key, "user", user, agent=agent, mid=mint_row_mid())
                if reply:
                    self.conv_log.append(key, "assistant", reply, agent=agent, mid=mint_row_mid())

    async def _surface_new_session(self) -> None:
        from kiro_crew.dashboard.channel_slots import surface_dispatcher_session

        await surface_dispatcher_session(self)

    async def close(self):
        tasks = [running.task for running in self._turns.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
