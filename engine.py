"""Fledge's runtime: hook callbacks that feed the evidence tracker, gate ``skill_manage`` writes, and
run probation. Every callback is wrapped so a Fledge bug can never break a Hermes turn: observers
swallow errors, and the save gate fails *open* (an internal error lets the write through and is logged).
"""

from __future__ import annotations

import functools
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from . import report
from .corrections import agent_asked_a_question
from .bridge import ORIGIN_FOREGROUND, ORIGIN_OTHER, ORIGIN_REVIEW, ORIGIN_UNKNOWN, HermesBridge
from .evidence import EvidenceTracker, Turn, Verdict, captured_exit_statuses, command_key, score_turn
from .gate import (
    ASK,
    KIND_BAD_RUN,
    KIND_HAND_TUNED,
    PROTECTED,
    Decision,
    SkillOp,
    as_edit,
    decide,
    mutating_ops,
    parse_ops,
    protected_ops,
    payload_digest,
    skill_key,
    staging_payload,
)
from .ledger import ARCHIVED, FLEDGED, GROUNDED, VETERAN, Ledger
from .notify import Notifier
from .probation import GRADUATED, GROUNDED_T, RELAPSED, judge_use, should_archive
from .settings import Settings, SettingsLoader

logger = logging.getLogger(__name__)

FILE_WRITE_TOOLS = frozenset({"write_file", "patch", "file_edit", "edit_file"})
_INFLIGHT_TTL = 300.0
_HOOKS = ("pre_llm_call", "pre_tool_call", "post_tool_call", "on_session_end", "on_session_finalize",
          "on_session_reset", "on_skill_lifecycle", "pre_command", "post_approval_response")


def _tool_output(result: Any) -> str:
    """The text a tool printed: ``output`` of Hermes' JSON tool result, else the result as text."""
    if isinstance(result, dict):
        return str(result.get("output") or "")
    if isinstance(result, str):
        try:
            parsed = json.loads(result)
        except (ValueError, TypeError):
            return result
        return str(parsed.get("output") or "") if isinstance(parsed, dict) else result
    return ""


def _viewed_skill(result: Any) -> str:
    """The skill a successful ``skill_view`` returned, else ''."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return ""
    if not isinstance(result, dict) or not result.get("success"):
        return ""
    return skill_key(result.get("name") or "")


def _safe(fn: Callable) -> Callable:
    """Observer wrapper: never let an exception escape into Hermes."""
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception:
            logger.warning("fledge: %s failed", fn.__name__, exc_info=True)
            return None
    return wrapper


class Fledge:
    def __init__(self, *, settings: SettingsLoader, bridge: HermesBridge, ledger: Ledger, tracker: EvidenceTracker,
                 notifier: Notifier, set_config: Callable[[str, Any], None] | None = None,
                 clock: Callable[[], float] = time.time):
        self.settings_loader = settings
        self.bridge = bridge
        self.ledger = ledger
        self.tracker = tracker
        self.notifier = notifier
        self._set_config = set_config
        self._clock = clock
        self._lock = threading.RLock()
        # skill name -> (session_id, turn_id, origin, at, ops_left) for writes Fledge let through and is
        # expecting; a batch with several ops on one skill fires one lifecycle event per op.
        self._inflight: dict[str, tuple] = {}
        # skill name -> its record before such a write (None: no record yet), to undo a rolled-back batch.
        self._before: dict[str, dict[str, Any] | None] = {}

    @property
    def s(self) -> Settings:
        return self.settings_loader.get()

    def hooks(self) -> dict[str, Callable]:
        """Hook name -> bound callback, for ctx.register_hook (matches plugin.yaml provides_hooks)."""
        return {name: getattr(self, f"hook_{name}") for name in _HOOKS}

    def close(self) -> None:
        self.ledger.close()

    # ============================================================================================
    # Evidence hooks (foreground turns only)
    # ============================================================================================

    def _foreground(self) -> bool:
        return self.bridge.write_origin() in (ORIGIN_FOREGROUND, ORIGIN_UNKNOWN)

    @_safe
    def hook_pre_llm_call(self, session_id: str = "", task_id: str = "", turn_id: str = "", user_message: Any = "",
                        conversation_history: Any = None, **_: Any) -> None:
        if not self.s.active or not self._foreground():
            return None
        sid = session_id or self.tracker.resolve_session(task_id=task_id)
        previous = self.tracker.begin_turn(sid, turn_id, user_message, task_id,
                                           after_question=agent_asked_a_question(conversation_history))
        if previous is not None and previous.correction is not None:
            self.ledger.add_event("corrected", "", f"session {sid[:12]}: “{previous.correction.phrase}”")
        self._settle()
        self.notifier.remember_context(sid)
        self.notifier.flush(sid)
        return None

    @_safe
    def hook_post_tool_call(self, tool_name: str = "", args: Any = None, session_id: str = "", task_id: str = "",
                          turn_id: str = "", status: str = "", error_type: Any = None, error_message: Any = None,
                          result: Any = None, **_: Any) -> None:
        if not self.s.active:
            return
        if tool_name == "skill_manage":
            self._finish_write(parse_ops(args)[0], landed=(status or "ok") == "ok")  # the review fork's too
        if not self._foreground():
            return
        sid = self.tracker.resolve_session(session_id, task_id, turn_id)
        captured = []
        if (status or "ok") == "ok" and isinstance(args, dict) and tool_name == "terminal":
            captured = captured_exit_statuses(str(args.get("command") or ""), _tool_output(result))
        if captured:
            # The command printed its own parts' exit statuses ($?): those are the real outcomes; the overall
            # "ok" is only the status of its last part.
            for key, code in captured:
                self.tracker.record_tool(sid, turn_id, tool_name, "error" if code else "ok",
                                         f"exit {code} (reported by the command's own $?)" if code else "", key=key)
        else:
            self.tracker.record_tool(sid, turn_id, tool_name, status or "ok", str(error_message or error_type or ""),
                                     key=command_key(tool_name, args))
        ok = (status or "ok") == "ok"
        if ok and tool_name == "skill_view":
            # Hermes fires its "loaded" event only when it serves the text: opening the same skill again later
            # in a chat gets an "unchanged" note and no event, but that run used the skill all the same.
            self._note_use(sid, _viewed_skill(result))
        if ok and tool_name == "skill_manage":
            self._drop_deleted([o.name for o in parse_ops(args)[0] if o.action == "delete"])
        if ok and tool_name in FILE_WRITE_TOOLS and isinstance(args, dict):
            # The agent edited a skill file directly: that is an agent write, not a hand edit.
            hit = self.bridge.skill_for_path(str(args.get("path") or args.get("file_path") or ""))
            if hit is not None:
                name, skill_dir = hit
                if self.ledger.get_skill(name) is not None:
                    self.ledger.set_hash(name, self.bridge.hash_dir(skill_dir))

    @_safe
    def hook_on_session_end(self, session_id: str = "", turn_id: str = "", task_id: str = "", completed: Any = None,
                          failed: Any = None, interrupted: Any = None, turn_exit_reason: str = "",
                          **_: Any) -> None:
        if not self.s.active or not self._foreground():
            return
        sid = self.tracker.resolve_session(session_id, task_id, turn_id)
        self.tracker.end_turn(sid, turn_id, completed=completed, failed=failed, interrupted=interrupted,
                              exit_reason=str(turn_exit_reason or ""))
        self._settle()
        self.notifier.remember_context(sid)
        self.notifier.flush(sid)

    @_safe
    def hook_on_session_finalize(self, session_id: str = "", **_: Any) -> None:
        if session_id:
            self.tracker.close_session(session_id)
            self.notifier.forget_context(session_id)
        self._settle()

    @_safe
    def hook_on_session_reset(self, session_id: str = "", old_session_id: str = "", **_: Any) -> None:
        closed = old_session_id or session_id
        if closed:
            self.tracker.close_session(closed)
            self.notifier.forget_context(closed)
        self._settle()

    @_safe
    def hook_pre_command(self, command: str = "", session_key: str = "", args_raw: str = "", **_: Any) -> None:
        name = str(command or "").lstrip("/").strip().lower()
        if name == "rollback" and not str(args_raw or "").strip():
            return  # bare /rollback only lists checkpoints
        if name in ("undo", "rollback", "retry") and self.s.active:
            self.tracker.record_command(self.tracker.resolve_session(session_key=session_key), name)

    @_safe
    def hook_post_approval_response(self, choice: str = "", turn_id: str = "", session_key: str = "",
                                  session_id: str = "", pattern_key: str = "", **_: Any) -> None:
        if not self.s.active:
            return
        if str(pattern_key or "").startswith("plugin_rule:fledge:"):
            # Fledge's own "save this skill?" prompt (tools/approval.py request_tool_approval): declining
            # it is the user agreeing with Fledge, not evidence that the turn's work went wrong.
            return
        # Hermes adds the approving turn's session_id when it is bound (tools/approval_context.py).
        sid = self.tracker.resolve_session(session_id, turn_id=turn_id, session_key=session_key)
        self.tracker.record_denial(sid, turn_id, choice)

    # ============================================================================================
    # Skill lifecycle (writes that landed, loads)
    # ============================================================================================

    @_safe
    def hook_on_skill_lifecycle(self, action: str = "", skill_name: str = "", provenance: str = "",
                              task_id: str = "", session_id: str = "", **_: Any) -> None:
        if not self.s.active or not skill_name:
            return
        name = skill_key(skill_name)
        origin = self.bridge.write_origin()
        if action in ("created", "patched", "edited"):
            self._register_write(name, action, origin, session_id or self.tracker.resolve_session(task_id=task_id),
                                 provenance)
        elif action == "loaded":
            if origin in (ORIGIN_REVIEW, ORIGIN_OTHER):
                return  # the review fork reading a skill is not a use
            self._note_use(self.tracker.resolve_session(session_id, task_id), name)
        elif action == "archived":
            if self.ledger.get_skill(name) is not None:
                self.ledger.set_state(name, ARCHIVED, "archived")
        elif action == "restored":
            if self.ledger.get_skill(name) is not None:
                self.ledger.restart_probation(name, "restored: back on probation")
                self.ledger.add_event("restored", name, "back on probation")

    def _note_use(self, sid: str, name: str) -> None:
        if name and self.tracker.record_skill_use(sid, name) and self.ledger.get_skill(name) is None:
            self.ledger.ensure_skill(name, VETERAN)

    def _drop_deleted(self, names: list[str]) -> None:
        """Hermes reports no lifecycle event for a plain delete: without this the skill stays "on probation"
        for good, and a later skill of the same name would inherit its record. (A background pass archives
        instead of deleting; that has its own event, and an archived skill keeps its record.)"""
        for name in names:
            record = self.ledger.get_skill(name) if name else None
            if record is not None and record["state"] != ARCHIVED and self.bridge.skill_missing(name):
                self.ledger.forget(name)
                self.ledger.add_event("deleted", name, "the skill was deleted")

    @_safe
    def _finish_write(self, ops: list[SkillOp], *, landed: bool) -> None:
        """A gated skill_manage call is over: nothing more is expected from it, and a failed one is undone."""
        names = sorted({o.name for o in mutating_ops(ops)})
        with self._lock:
            for name in names:
                self._inflight.pop(name, None)
            before = {name: self._before.pop(name) for name in names if name in self._before}
        if not landed:
            self._undo_unlanded(before)

    def _undo_unlanded(self, before: dict[str, dict[str, Any] | None]) -> None:
        """Hermes applies a batch op by op, firing a lifecycle event for each, and rolls every skill back when a
        later op fails. Put the records back too: the write must not leave a skill that does not exist on
        probation, or cost a fledged one its wings."""
        for name, old in before.items():
            now = self.ledger.get_skill(name)
            if now is None or (old is not None and old["generation"] == now["generation"]):
                continue  # no part of it was recorded
            if old is None:
                self.ledger.forget(name)
            else:
                self.ledger.put_back(old)
            self.ledger.add_event("rolled-back", name, "the write failed part way and Hermes undid it")

    def _register_write(self, name: str, action: str, origin: str, sid: str, provenance: str) -> None:
        with self._lock:
            inflight = self._inflight.pop(name, None)
            if inflight is not None and len(inflight) > 4 and inflight[4] > 1:
                self._inflight[name] = (*inflight[:4], inflight[4] - 1)
            self._expire_inflight()
        if inflight is None:
            # Not a call Fledge gated: a /skills approve replay, the Desktop editor or an external tool.
            birth = Verdict("approved", 0, ("saved outside a gated agent call (e.g. /skills approve)",))
            turn_id = ""
        else:
            sid, gated_turn_id, origin = inflight[0] or sid, inflight[1], inflight[2]
            turn = (self.tracker.find_turn(sid, gated_turn_id) if gated_turn_id else None) \
                or self._evidence_turn(sid, origin)
            birth = score_turn(turn, bad_threshold=self.s.bad_threshold)
            turn_id = turn.turn_id if turn is not None else ""
        agent_created = (provenance == "agent_created" or origin == ORIGIN_REVIEW
                         or self.bridge.created_by(name) == "agent")
        record = self.ledger.register_write(
            name, origin=origin, agent_created=agent_created, session_id=sid, turn_id=turn_id,
            birth_level=birth.level, birth_reasons=list(birth.reasons), agent_hash=self.bridge.hash_skill(name))
        self.ledger.add_event("written", name, f"{action} by {origin} (gen {record['generation']}); "
                                               + report.birth_phrase(birth.level))

    def _expire_inflight(self) -> None:
        now = self._clock()
        for key in [k for k, v in self._inflight.items() if now - v[3] > _INFLIGHT_TTL]:
            self._inflight.pop(key, None)

    def _evidence_turn(self, sid: str, origin: str) -> Turn | None:
        """The run a write learned from: the last finished turn for an autonomous pass, else the current turn."""
        if origin in (ORIGIN_REVIEW, ORIGIN_UNKNOWN):
            return self.tracker.latest_finished_turn(sid)
        return self.tracker.current_turn(sid)

    # ============================================================================================
    # The save gate
    # ============================================================================================

    def hook_pre_tool_call(self, tool_name: str = "", args: Any = None, session_id: str = "", task_id: str = "",
                         turn_id: str = "", **_: Any) -> dict[str, Any] | None:
        if tool_name in FILE_WRITE_TOOLS:
            self._check_hand_edit_before_file_write(args, session_id, task_id, turn_id)
            return None
        if tool_name != "skill_manage":
            return None
        try:
            return self._gate(args, session_id, task_id, turn_id)
        except Exception:
            # Fail open: a Fledge bug must not stop Hermes from saving skills.
            logger.warning("fledge: save gate error; letting the write through", exc_info=True)
            return None

    @_safe
    def _check_hand_edit_before_file_write(self, args: Any, session_id: str, task_id: str, turn_id: str) -> None:
        """The agent is about to edit a skill's files with a plain file tool. post_tool_call re-baselines the
        fingerprint afterwards (that write is the agent's), so a hand edit made before it would be absorbed
        silently: look for one first, while the files still show it. Observes only; never blocks."""
        settings = self.s
        if not settings.active or not settings.protect_hand_edits or not isinstance(args, dict):
            return
        hit = self.bridge.skill_for_path(str(args.get("path") or args.get("file_path") or ""))
        if hit is None:
            return
        name, skill_dir = hit
        record = self.ledger.get_skill(name)
        if record is None or record.get("human_tuned") or record.get("protected_manual"):
            return
        known = record.get("agent_hash") or ""
        current = self.bridge.hash_dir(skill_dir) if known else ""
        if current and current != known and not self.bridge.last_written_by_hermes(name):
            self._flag_hand_edit(name, self.tracker.resolve_session(session_id, task_id, turn_id))

    def _gate(self, args: Any, session_id: str, task_id: str, turn_id: str) -> dict[str, Any] | None:
        settings = self.s
        if not settings.active:
            return None
        ops, batch = parse_ops(args)
        targets = mutating_ops(ops)
        guarded = protected_ops(ops)
        if not targets and not guarded:
            return None
        origin = self.bridge.write_origin()
        sid = self.tracker.resolve_session(session_id, task_id, turn_id)
        turn = self._evidence_turn(sid, origin)
        verdict = score_turn(turn, bad_threshold=settings.bad_threshold)
        hand_tuned = self._hand_tuned(guarded, sid)
        decision = decide(ops, origin=origin, verdict=verdict, hand_tuned=hand_tuned, settings=settings,
                          unattended=origin == ORIGIN_REVIEW or self.bridge.is_unattended())
        if decision.allowed:
            if decision.kind == KIND_BAD_RUN:
                self.ledger.add_event("allowed", ",".join(decision.skills),
                                      "foreground_bad_run=allow: " + "; ".join(decision.reasons[:2]))
            self._mark_inflight(targets, sid, turn, origin)
            return None
        if not settings.enforcing:
            self.ledger.add_event(f"would-{decision.action}", ",".join(decision.skills),
                                  f"[watch] {decision.kind}: " + "; ".join(decision.reasons[:3]))
            self._mark_inflight(targets, sid, turn, origin)
            return None
        if decision.action == ASK:
            self._mark_inflight(targets, sid, turn, origin)  # the user may approve it
            return self._ask(decision)
        directive = self._hold(args, ops, batch, decision, sid, origin)
        if directive is None:
            self._mark_inflight(targets, sid, turn, origin)  # failed open: the write lands, on probation
        return directive

    def _mark_inflight(self, targets: list[SkillOp], sid: str, turn: Turn | None, origin: str) -> None:
        with self._lock:
            now = self._clock()
            counts: dict[str, int] = {}
            for op in targets:
                counts[op.name] = counts.get(op.name, 0) + 1
            for name in counts:
                try:
                    self._before[name] = self.ledger.get_skill(name)
                except Exception:  # bookkeeping only: never let it decide whether the write goes through
                    self._before.pop(name, None)
            for name, ops_left in counts.items():
                self._inflight[name] = (sid, turn.turn_id if turn else "", origin, now, ops_left)

    def _hand_tuned(self, targets: list[SkillOp], sid: str) -> list[str]:
        """Targets the user edited by hand: flagged before, or detected now by a changed fingerprint."""
        tuned: list[str] = []
        protect = self.s.protect_hand_edits
        for op in targets:
            if op.action not in PROTECTED:
                continue
            record = self.ledger.get_skill(op.name)
            if record is None:
                continue
            if record.get("human_tuned") or record.get("protected_manual"):
                tuned.append(op.name)
                continue
            known = record.get("agent_hash") or ""
            if protect and known:
                current = self.bridge.hash_skill(op.name)
                if current and current != known:
                    if self.bridge.last_written_by_hermes(op.name):
                        # An agent write Fledge failed to record (e.g. its database was locked): re-baseline,
                        # don't mistake the agent's own change for the user's.
                        self.ledger.set_hash(op.name, current)
                        self.ledger.add_event("rebaselined", op.name, "content last written by skill_manage")
                        continue
                    self._flag_hand_edit(op.name, sid)
                    tuned.append(op.name)
        return tuned

    def _flag_hand_edit(self, name: str, sid: str) -> None:
        self.ledger.set_human_tuned(name, True)
        locked = False
        if self.s.on_hand_edit == "lock" and self.s.enforcing:
            locked = self.bridge.set_locked(name, True)
        self.ledger.add_event("hand-edit", name, "content lock set" if locked else "protected from autonomous rewrites")
        if locked:
            self.notifier.queue(sid, f"you edited '{name}' by hand, so it is now locked against agent changes "
                                     f"(hermes curator unlock {name} to lift it).")

    def _ask(self, decision: Decision) -> dict[str, Any]:
        names = ", ".join(f"'{n}'" for n in decision.skills)
        if decision.kind == KIND_HAND_TUNED:
            message = f"Fledge: Hermes wants to change {names}, which you edited by hand. Allow this change?"
        else:
            message = (f"Fledge: save skill {names} from a run that went wrong? "
                       f"{'; '.join(decision.reasons[:3])}.")
        key = ",".join(decision.skills)[:120]
        return {"action": "approve", "message": message, "rule_key": f"fledge:{decision.kind}:{key}"}

    def _hold(self, args: Any, ops: list[SkillOp], batch: bool, decision: Decision, sid: str,
              origin: str) -> dict[str, Any] | None:
        payload = staging_payload(args if isinstance(args, dict) else {}, ops, batch)
        if batch and isinstance(args, dict) and args.get("name") and any(not o.op.get("name") for o in ops):
            # Legacy top-level default name: /skills approve replays it as skill_manage(name=...) ->
            # default_name, so ops that relied on it still resolve.
            payload["name"] = args["name"]
        digest = payload_digest(payload)
        previous = self.ledger.find_hold(digest)
        if previous is None:
            self._adopt_strays(self.bridge.pending_records())
            previous = self.ledger.find_hold(digest)
        if previous is not None and previous.get("pending_id"):
            waiting = self.bridge.pending_ids()
            if waiting is None or previous["pending_id"] in waiting:
                return {"action": "block", "message": report.model_hold_message(
                    decision, previous["pending_id"], repeat=True)}
        gist = self._gist(ops, batch)
        summary = report.pending_summary(gist, decision)
        pending_id = self.bridge.stage_skill_write(payload, summary)
        if not pending_id and decision.kind != KIND_HAND_TUNED:
            # The queue can't take it: fail open rather than drop a skill nobody could ever approve. It lands
            # on probation (born from a bad run, so its next bad runs ground it). A hand-tuned skill is the
            # exception: an autonomous rewrite is never allowed to overwrite the user's edit.
            for name in decision.skills:
                self.ledger.add_event("hold-failed", name, "pending queue unavailable; saved on probation: "
                                      + "; ".join(decision.reasons[:2]))
            self.notifier.queue(sid, report.hold_failed_notice(decision))
            self.notifier.flush_soon(sid)
            return None
        # From here the write sits in Hermes' queue, so it IS held: Fledge's own bookkeeping is best-effort.
        # Failing open now would save the skill AND leave a copy in the queue to be applied a second time.
        try:
            self.ledger.add_hold(pending_id=pending_id or "", digest=digest, kind=decision.kind,
                                 skills=decision.skills, session_id=sid, origin=origin, summary=summary,
                                 reasons=decision.reasons)
            for name in decision.skills:
                self.ledger.add_event("held", name, f"{decision.kind}: " + "; ".join(decision.reasons[:3]))
        except Exception:
            logger.warning("fledge: could not record hold %s; it is still in Hermes' queue", pending_id,
                           exc_info=True)
        try:
            self.notifier.queue(sid, report.user_hold_notice(decision, pending_id))
            self.notifier.flush_soon(sid)  # show it now if the session is reachable; else at the next turn
        except Exception:
            logger.warning("fledge: could not post the notice for hold %s", pending_id, exc_info=True)
        return {"action": "block", "message": report.model_hold_message(decision, pending_id)}

    @_safe
    def _adopt_strays(self, queue: list[dict[str, Any]] | None) -> None:
        """Hermes was killed, or Fledge's database was busy, between queueing a held write and recording the
        hold: the write waits in Hermes' queue, but /fledge would not list it. Record it from the queue."""
        ours = {str(r["id"]): r for r in queue or [] if str(r.get("summary") or "").startswith(report.HOLD_TAG)}
        known = {h["pending_id"] for h in self.ledger.holds_by_id(ours)}
        for pending_id in ours.keys() - known:
            record, payload = ours[pending_id], ours[pending_id].get("payload") or {}
            kind, reasons = report.read_pending_summary(record["summary"])
            skills = sorted({o.name for o in parse_ops(payload)[0] if o.name})
            if self.ledger.add_hold(pending_id=pending_id, digest=payload_digest(payload), kind=kind, skills=skills,
                                    session_id="", origin=str(record.get("origin") or ""), reasons=reasons,
                                    summary=record["summary"], at=record.get("created_at")):
                self.ledger.add_event("held", ",".join(skills), f"{kind}: found in Hermes' queue as {pending_id}")

    def _gist(self, ops: list[SkillOp], batch: bool) -> str:
        if batch and len(ops) > 1:
            acts = ", ".join(o.action for o in ops)
            names = ", ".join(sorted({o.name for o in ops}))
            return f"batch({len(ops)} ops: {acts}) on {names}"
        op = ops[0]
        return self.bridge.skill_gist(as_edit(op.op).get("action") or op.action, op.raw_name or op.name, op.op)

    # ============================================================================================
    # Probation
    # ============================================================================================

    def _settle(self) -> None:
        settings = self.s
        if not settings.active:
            # mode off: turns recorded earlier must not ground anything later; drop them.
            self.tracker.drain_settled(0.0)
            return
        # Drained turns are gone from the tracker, so one failure (e.g. the database stayed locked) must
        # cost only that skill's judgement, not every other turn and skill in this batch.
        for turn in self.tracker.drain_settled(settings.settle_seconds):
            verdict = score_turn(turn, bad_threshold=settings.bad_threshold, final=True)
            if verdict.bad:
                try:
                    born = self.ledger.skills_born_in(turn.session_id, turn.turn_id)
                except Exception:
                    logger.warning("fledge: could not look up skills saved in turn %s", turn.turn_id,
                                   exc_info=True)
                    born = []
                for record in born:
                    # Only a save that looked fine when it was made: one the user approved despite a bad
                    # run (birth_level "bad") keeps their decision.
                    if record.get("birth_level") in ("clean", "uncertain", "unknown"):
                        self._settle_step(self._ground, record, "it was learned from a run that went wrong "
                                          "afterwards: " + verdict.summary(2), turn.session_id)
            for name in sorted(turn.skills_used):
                self._settle_step(self._judge_use, name, turn, verdict, settings)

    def _settle_step(self, fn: Callable, *args: Any) -> None:
        try:
            fn(*args)
        except Exception:
            logger.warning("fledge: %s failed while settling a turn", fn.__name__, exc_info=True)

    def _judge_use(self, name: str, turn: Turn, verdict: Verdict, settings: Settings) -> None:
        record = self.ledger.get_skill(name)
        if record is None:
            if self.bridge.skill_missing(name):
                return  # used, then deleted or forgotten before the turn was judged: nothing left to track
            record = self.ledger.ensure_skill(name, VETERAN)
        if record["state"] in (GROUNDED, ARCHIVED):
            return
        if record.get("born_turn") and (record.get("born_session"), record.get("born_turn")) == \
                (turn.session_id, turn.turn_id):
            return  # the run it was learned from is its birth, not a use (a view right after saving, or the
            # reviewed turn that used the previous version)
        if not self.ledger.add_use(name, int(record["generation"]), turn.session_id, turn.turn_id, verdict.level,
                                   verdict.score, list(verdict.reasons)):
            return
        outcome = judge_use(record, verdict.level, settings)
        self.ledger.apply_counts(name, clean=outcome.clean, bad=outcome.bad, neutral=outcome.neutral,
                                 bad_streak=outcome.bad_streak)
        if record["state"] == VETERAN or outcome.transition is None:
            return
        if outcome.transition == GROUNDED_T:
            judged = int(record["clean_uses"]) + int(record["bad_uses"]) + outcome.clean + outcome.bad
            bad = int(record["bad_uses"]) + outcome.bad
            self._ground(record, f"{bad} of its {judged} runs on probation went wrong ({verdict.summary(1)})",
                         turn.session_id)
        elif outcome.transition == GRADUATED:
            self.ledger.set_state(name, FLEDGED, "graduated after clean runs")
            self.ledger.add_event("fledged", name, f"{int(record['clean_uses']) + outcome.clean} clean runs")
        elif outcome.transition == RELAPSED:
            self.ledger.restart_probation(name, "two bad runs in a row: back on probation")
            self.ledger.add_event("relapsed", name, verdict.summary(1))
            self.notifier.queue(turn.session_id, f"'{name}' went wrong twice in a row, so it is back on probation.")

    def _ground(self, record: dict[str, Any], reason: str, sid: str) -> None:
        name = record["name"]
        settings = self.s
        archived, detail = False, ""
        if should_archive(record, settings) and settings.enforcing:
            archived, detail = self.bridge.archive_skill(name)
        self.ledger.set_state(name, ARCHIVED if archived else GROUNDED, reason)
        self.ledger.add_event("grounded", name, reason + (" — archived" if archived else (f" — {detail}" if detail else "")))
        self.notifier.queue(sid, report.ground_notice(name, reason, archived=archived,
                                                       agent_created=bool(record.get("agent_created")),
                                                       watch=not settings.enforcing))

    # ============================================================================================
    # Commands
    # ============================================================================================

    def command(self, raw_args: str = "", **_: Any) -> str:
        try:
            return self._command(str(raw_args or "").strip())
        except Exception as exc:
            logger.warning("fledge: command failed", exc_info=True)
            return f"Fledge: that command failed ({type(exc).__name__}: {exc})."

    def _command(self, raw: str) -> str:
        parts = raw.split()
        sub = parts[0].lower() if parts else "status"
        arg = " ".join(parts[1:]).strip()
        if sub in ("status", ""):
            return report.status(self.ledger, self.s, self._waiting_holds()[0])
        if sub in ("help", "-h", "--help"):
            return report.HELP
        if sub == "doctor":
            return report.doctor(self.bridge.capabilities(), self.s, self.settings_loader.ignored())
        if sub == "mode":
            return self.set_mode(arg)
        if sub == "pending":
            return self._pending()
        if sub in ("diff", "approve", "reject"):
            return self._review(sub, arg)
        if sub not in ("skill", "show", "why", "protect", "unprotect", "release", "forget"):
            return f"Fledge has no '{sub}' command.\n{report.HELP}"
        if not arg:
            return f"Usage: /fledge {sub} <skill>"
        name = skill_key(arg)
        if sub in ("skill", "show", "why"):
            return report.skill_detail(self.ledger, name)
        if sub == "protect":
            self.ledger.set_human_tuned(name, True, manual=True)
            self.ledger.add_event("protect", name, "protected by you")
            unknown = " Hermes finds no skill with that name right now, so check the spelling." \
                if self.bridge.skill_missing(name) else ""
            return (f"Fledge: '{name}' is protected. Autonomous rewrites of it will wait for you in /fledge pending."
                    + unknown)
        if sub == "unprotect":
            self.ledger.set_human_tuned(name, False, manual=False)
            self.ledger.set_hash(name, self.bridge.hash_skill(name))
            self.ledger.add_event("unprotect", name, "protection lifted by you")
            return f"Fledge: '{name}' is no longer protected."
        if sub == "release":
            if self.ledger.get_skill(name) is None:
                self.ledger.ensure_skill(name, FLEDGED)
            self.ledger.set_state(name, FLEDGED, "released by you")
            self.ledger.add_event("released", name, "marked fledged by you")
            return f"Fledge: '{name}' is fledged (off probation)."
        if sub == "forget":
            self.ledger.forget(name)
            return f"Fledge: forgot everything about '{name}'."
        return report.HELP

    def _pending(self) -> str:
        holds, queue_readable = self._waiting_holds()
        return report.pending_list(holds, queue_readable=queue_readable)

    def _waiting_holds(self) -> tuple[list[dict[str, Any]], bool]:
        """Every Fledge hold still in Hermes' queue, newest first, and whether that queue could be read."""
        queue = self.bridge.pending_records()
        if queue is None:
            return [h for h in self.ledger.recent_holds(50) if h.get("pending_id")], False
        self._adopt_strays(queue)
        return self.ledger.holds_by_id(str(r["id"]) for r in queue), True

    def _review(self, action: str, pending_id: str) -> str:
        """diff / approve / reject one of Fledge's holds through Hermes' own /skills handler."""
        pending_id = pending_id.split()[0] if pending_id else ""
        if not pending_id:
            return f"Usage: /fledge {action} ID (see /fledge pending)"
        queue = self.bridge.pending_records()
        self._adopt_strays(queue)
        waiting = None if queue is None else {str(r["id"]) for r in queue}
        hold = self.ledger.get_hold(pending_id)
        if pending_id not in (waiting or ()) and hold is None:
            return f"Fledge has no held write '{pending_id}'. Other pending writes: /skills pending (CLI)."
        before = {name: self.ledger.get_skill(name) for name in hold["skills"]} \
            if action == "approve" and hold is not None else {}
        result = self.bridge.rewrite_diff(pending_id) if action == "diff" else None
        if result is None:
            result = self.bridge.pending_command([action, pending_id])
        if result is None:
            return f"Fledge can't reach Hermes' review queue here. In the Hermes CLI run: /skills {action} {pending_id}"
        if action not in ("approve", "reject") or not (waiting is None or pending_id in waiting):
            return result
        if pending_id in (self.bridge.pending_ids() or ()):
            self._undo_unlanded(before)  # Hermes could not apply it, so it kept it in the queue
        else:
            # Log it only if it happened: a second approve, or one Hermes could not apply, changes nothing.
            self.ledger.add_event({"approve": "approved", "reject": "rejected"}[action], "", pending_id)
            if action == "approve" and hold is not None:
                self._drop_deleted(hold["skills"])  # an approved delete
        return result

    def set_mode(self, mode: str) -> str:
        mode = mode.strip().lower()
        if mode not in ("enforce", "watch", "off"):
            return f"Fledge mode is '{self.s.mode}'. Set it with: /fledge mode enforce|watch|off"
        if self._set_config is None:
            return f"Run: hermes config set plugins.entries.fledge.settings.mode {mode}"
        self._set_config("mode", mode)
        self.settings_loader.invalidate()
        return f"Fledge mode set to '{mode}'."

    # -- CLI helpers ---------------------------------------------------------------------------------

    def scan(self) -> dict[str, int]:
        """Fingerprint every local skill so later hand edits can be told apart from agent writes."""
        seen = added = 0
        for root in self.bridge.skill_roots():
            for skill_md in sorted(root.rglob("SKILL.md")) if root.is_dir() else []:
                rel = skill_md.relative_to(root)
                if any(part.startswith(".") for part in rel.parts):
                    continue  # .archive, .hub, caches
                seen += 1
                name = self.bridge._skill_name(skill_md, skill_md.parent.name)
                if self.ledger.get_skill(name) is None:
                    self.ledger.ensure_skill(name, VETERAN)
                    self.ledger.set_hash(name, self.bridge.hash_dir(skill_md.parent))
                    added += 1
        self.ledger.add_event("scan", "", f"{seen} skills seen, {added} fingerprinted")
        return {"seen": seen, "fingerprinted": added}

    def export(self) -> str:
        data = {"skills": self.ledger.list_skills(limit=10000), "holds": self.ledger.recent_holds(1000),
                "events": self.ledger.recent_events(2000)}
        return json.dumps(data, indent=2, default=str)
