"""Agent Teams: Team Lead + autonomous Teammates, Shared Task Dependencies, Mailboxes, Plan Approval,
Delegate Mode, and Negotiated Graceful Shutdown (inspired by Claude Code Agent Teams).

Persistent layout under `~/.swax/teams/<team_name>/`:
    config.json               team metadata, members, delegate mode, pending plans & shutdown requests
    tasks.json                live snapshot of the Hub's dependency-aware SwarmBoard
    mailboxes/<member>.jsonl  append-only per-member inbox (direct messages, broadcasts, plan & shutdown handshakes)
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from swarm import paths as _paths
from swarm.tools.subagent import restrict_permissions

if TYPE_CHECKING:
    from swarm.hub import Hub

TEAM_LEAD_TOOL_NAMES = [
    "team_create",
    "team_spawn_teammate",
    "team_broadcast",
    "team_review_plan",
    "team_request_shutdown",
    "team_status",
    "team_cleanup",
    "team_mailbox",
]
TEAMMATE_TOOL_NAMES = [
    "team_mailbox",
    "team_broadcast",
    "team_submit_plan",
    "team_respond_shutdown",
    "team_status",
]

MAX_IDLE_HOOK_RETRIES = 2
_NAME_RE = re.compile(r"[^a-z0-9_-]+")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_name(raw: str) -> str:
    clean = _NAME_RE.sub("-", (raw or "").strip().lower()).strip("-")
    if not clean or len(clean) > 40:
        raise ValueError(f"Team/member name {raw!r} must use 1-40 lowercase letters, digits, '-' or '_'.")
    return clean


@dataclass
class TeamMember:
    name: str
    role: str = ""
    agent_profile: str = ""
    model: str = ""
    worktree: bool = True
    branch: str = ""
    require_plan: bool = False
    plan_approved: bool = True
    joined_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MailMessage:
    msg_id: str
    sender: str
    recipient: str          # member name or "*" for broadcast
    kind: Literal["message", "broadcast", "plan_submission", "plan_decision", "shutdown_request", "shutdown_response"]
    text: str
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now_iso)
    read: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PlanSubmission:
    plan_id: str
    author: str
    task_id: str
    plan: str
    status: Literal["pending", "approved", "rejected"] = "pending"
    feedback: str = ""
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ShutdownRequest:
    req_id: str
    target: str
    reason: str
    status: Literal["pending", "accepted", "rejected"] = "pending"
    response_reason: str = ""
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


TEAM_LEAD_PROMPT = """## Agent Team Lead Protocol
You are the Lead of an Agent Team:
- Create/manage shared dependency-aware tasks with `board_add_task(title, description, depends_on=['T1'])`.
  Tasks waiting on prerequisites stay blocked until dependencies complete and automatically unblock downstream work.
- Spawn autonomous teammates with `team_spawn_teammate(name, role, worktree=True, require_plan=False|True, initial_task=...)`.
  Use `require_plan=True` for risky or architectural changes so the teammate starts in read-only plan mode and submits a plan for your approval (`team_review_plan`) before editing any files.
- Coordinate via `team_broadcast(text)` (all teammates) or `send_message(to=..., text=...)` (direct peer-to-peer).
- Check `team_mailbox()` and `team_status()` for submitted plans, teammate questions, and shutdown responses.
- Shut down finished teammates gracefully with `team_request_shutdown(member, reason)` before calling `team_cleanup()`."""

TEAMMATE_PROMPT = """## Agent Team Member Protocol
You are an autonomous teammate in an Agent Team:
- Check your inbox with `team_mailbox()` and inspect shared tasks/findings with `board_read()`.
- Self-claim ready (unblocked) tasks using `board_claim_task()` and mark them done with `board_complete_task(task_id, result)` once verified.
- Post key discoveries, interfaces, and schemas via `board_post_finding(topic, content)` and message peers directly via `send_message(to="<teammate-or-lead>", text=...)` or `team_broadcast(text)`.
- If you were started with plan approval required (read-only `plan` mode), inspect the code first and submit your plan with `team_submit_plan(plan, task_id=...)` — wait for the lead's approval before editing files.
- If you receive a `shutdown_request`, respond with `team_respond_shutdown(req_id, accept=True|False, reason=...)` — reject gracefully if you are mid-edit or mid-commit, or accept once your work is safely finished."""


class TeamManager:
    """Manages one active Agent Team on a Hub: config, mailboxes, plan approvals, delegate mode & shutdowns."""

    def __init__(self, hub: "Hub"):
        self._hub = hub
        self._lock = threading.Lock()
        self.name: str = ""
        self.lead: str = "main"
        self.delegate_mode: bool = False
        self.auto_claim: bool = False
        self.created_at: str = ""
        self.members: dict[str, TeamMember] = {}
        self.mailboxes: dict[str, list[MailMessage]] = {}
        self.plans: dict[str, PlanSubmission] = {}
        self.shutdowns: dict[str, ShutdownRequest] = {}
        self._lead_base_perms: Any = None
        self._member_base_perms: dict[str, Any] = {}
        self._idle_hook_retries: dict[str, int] = {}
        self._reminded: set[str] = set()          # shutdown requests that were asked twice

    @property
    def active(self) -> bool:
        return bool(self.name)

    def team_dir(self) -> Path | None:
        if not self.name:
            return None
        return _paths.swax_home() / "teams" / self.name

    def _persist_config(self) -> None:
        d = self.team_dir()
        if d is None:
            return
        d.mkdir(parents=True, exist_ok=True)
        payload = {
            "name": self.name,
            "lead": self.lead,
            "delegate_mode": self.delegate_mode,
            "auto_claim": self.auto_claim,
            "created_at": self.created_at,
            "members": {k: v.to_dict() for k, v in self.members.items()},
            "plans": {k: v.to_dict() for k, v in self.plans.items()},
            "shutdowns": {k: v.to_dict() for k, v in self.shutdowns.items()},
        }
        _paths.write_private(d / "config.json", json.dumps(payload, indent=2, ensure_ascii=False))

    def persist_tasks(self) -> None:
        d = self.team_dir()
        if d is None:
            return
        d.mkdir(parents=True, exist_ok=True)
        snap = self._hub.board.snapshot()
        _paths.write_private(d / "tasks.json", json.dumps(snap, indent=2, ensure_ascii=False))

    def _append_mailbox_disk(self, member: str, msg: MailMessage) -> None:
        d = self.team_dir()
        if d is None:
            return
        mb = d / "mailboxes"
        mb.mkdir(parents=True, exist_ok=True)
        _paths.add_private(mb / f"{member}.jsonl", json.dumps(msg.to_dict(), ensure_ascii=False))

    def _emit(self, action: str, detail: dict[str, Any]) -> None:
        self._hub.events.publish("team", "team_update", {"team": self.name, "action": action, **detail})

    # ------------------------------------------------------- lifecycle

    def create(
        self,
        name: str,
        *,
        lead: str = "main",
        delegate_mode: bool = False,
        auto_claim: bool = False,
    ) -> dict[str, Any]:
        norm = _norm_name(name)
        with self._lock:
            if self.active and self.name != norm:
                raise RuntimeError(f"Team {self.name!r} is already active. Call cleanup first.")
            self.name = norm
            self.lead = lead
            self.auto_claim = bool(auto_claim)
            self.created_at = self.created_at or _now_iso()
            self.mailboxes.setdefault(lead, [])
            self._persist_config()
            self.persist_tasks()
        # Attach team lead tools to the lead session if present and not yet attached
        lead_sess = self._hub.sessions.get(lead)
        if lead_sess is not None:
            if "team_lead" not in lead_sess.harness.toolbox.sources:
                lead_sess.harness.toolbox.add_toolset("team_lead", team_lead_toolset(self._hub, lead), TEAM_LEAD_TOOL_NAMES)
            if delegate_mode:
                self.set_delegate_mode(True)
        self._emit("created", {"lead": lead, "delegate_mode": self.delegate_mode})
        return self.status_summary()

    def set_delegate_mode(self, enabled: bool) -> bool:
        """Restrict the lead session to coordination/read-only mode while teammates keep full write permissions."""
        lead_sess = self._hub.sessions.get(self.lead)
        with self._lock:
            self.delegate_mode = bool(enabled)
            if lead_sess is not None:
                if enabled:
                    if self._lead_base_perms is None:
                        self._lead_base_perms = lead_sess.harness.ce.permissions
                    lead_sess.harness.ce.permissions = restrict_permissions(self._lead_base_perms, "plan")
                elif self._lead_base_perms is not None:
                    lead_sess.harness.ce.permissions = self._lead_base_perms
                    self._lead_base_perms = None
            self._persist_config()
        self._emit("delegate_mode", {"enabled": self.delegate_mode})
        return self.delegate_mode

    def leads_only(self, name: str) -> bool:
        """Whether this chat is a lead in Delegate Mode: it reads and coordinates, whatever mode is chosen."""
        return self.active and self.delegate_mode and name == self.lead

    def base_working_permissions(self) -> Any:
        """Permissions teammates inherit (always the lead's full working policy, even when lead is in Delegate Mode)."""
        if self._lead_base_perms is not None:
            return self._lead_base_perms
        lead_sess = self._hub.sessions.get(self.lead)
        return lead_sess.harness.ce.permissions if lead_sess is not None else None

    async def spawn_teammate(
        self,
        name: str,
        *,
        role: str = "",
        agent: str = "",
        model: str | object = "",
        worktree: bool = True,
        require_plan: bool = False,
        initial_task: str = "",
    ) -> TeamMember:
        if not self.active:
            self.create("default-team")
        norm = _norm_name(name)
        if norm == self.lead:
            raise ValueError(f"{norm!r} is the team lead; pick a different teammate name.")

        lead_sess = self._hub.sessions.get(self.lead)
        root = lead_sess.workspace.root if lead_sess is not None else Path.cwd()
        resolved_model = model or (lead_sess.harness.model if lead_sess is not None else "super-vl")
        working_perms = self.base_working_permissions()
        start_perms = restrict_permissions(working_perms, "plan") if require_plan else working_perms
        child_gr = (
            lead_sess.harness.guardrails.clone_for_child()
            if lead_sess is not None and lead_sess.harness.guardrails is not None else None
        )
        sandbox = lead_sess.workspace.sandbox if lead_sess is not None else None

        plan_note = (
            "\n\nIMPORTANT: You are starting in PLAN APPROVAL mode (read-only). Inspect the code, "
            "design your approach, and call `team_submit_plan(plan, task_id=...)`. Do NOT attempt "
            "to edit files until the lead approves your plan."
            if require_plan else ""
        )
        full_role = "\n\n".join(filter(None, [role.strip(), TEAMMATE_PROMPT + plan_note]))

        sess = await self._hub.spawn(
            norm,
            resolved_model,
            root=root,
            worktree=worktree,
            role=full_role,
            agent=agent,
            parent=self.lead,
            sandbox=sandbox,
            permissions=start_perms,
            guardrails=child_gr,
            budget_controller=lead_sess.harness.budget if lead_sess is not None else None,
        )
        # Attach teammate coordination tools
        if "teammate" not in sess.harness.toolbox.sources:
            sess.harness.toolbox.add_toolset("teammate", teammate_toolset(self._hub, sess.name), TEAMMATE_TOOL_NAMES)

        is_wt = ".agent" in sess.workspace.root.parts and "worktrees" in sess.workspace.root.parts
        member = TeamMember(
            name=sess.name,
            role=role.strip(),
            agent_profile=agent.strip(),
            model=sess.harness.model_name,
            worktree=is_wt,
            branch=f"swax/{sess.name}" if is_wt else "",
            require_plan=require_plan,
            plan_approved=not require_plan,
        )
        with self._lock:
            self.members[sess.name] = member
            self.mailboxes.setdefault(sess.name, [])
            self._member_base_perms[sess.name] = working_perms
            self._persist_config()
        self._emit("teammate_spawned", member.to_dict())

        if initial_task.strip():
            self.send_mail(self.lead, sess.name, initial_task.strip(), kind="message", wake=True)
        elif self.auto_claim and (claimed := self._claim_next(sess.name)):     # it only looks for the next task after a turn
            self.send_mail(self.lead, sess.name, claimed, kind="message", wake=True)
        return member

    def _claim_next(self, member: str) -> str:
        """The next ready task of the board, now this member's, as a prompt. Empty: there is none."""
        claimed = self._hub.board.claim_task(owner=member) if self._hub.board.open_unblocked_tasks() else None
        if claimed is None:
            return ""
        return f"[Auto-claimed next ready task {claimed.task_id}: {claimed.title}]" + (f"\nDetails: {claimed.description}" if claimed.description else "")

    # ------------------------------------------------------- mailbox & broadcast

    def send_mail(
        self,
        sender: str,
        recipient: str,
        text: str,
        *,
        kind: Literal["message", "broadcast", "plan_submission", "plan_decision", "shutdown_request", "shutdown_response"] = "message",
        meta: dict[str, Any] | None = None,
        wake: bool = False,
    ) -> MailMessage:
        msg = MailMessage(
            msg_id=f"M-{uuid.uuid4().hex[:6]}",
            sender=sender,
            recipient=recipient,
            kind=kind,
            text=text.strip(),
            meta=dict(meta or {}),
        )
        with self._lock:
            self.mailboxes.setdefault(recipient, []).append(msg)
            self._append_mailbox_disk(recipient, msg)
        self._emit("mail", msg.to_dict())

        if wake and recipient in self._hub.sessions:
            sess = self._hub.sessions[recipient]
            prefix = f"[Team {kind} from {'the lead' if sender == self.lead else sender}] "
            if sess.busy:
                self._hub.send(recipient, "btw", prefix + msg.text, sender=sender)
            else:
                self._hub.send(recipient, "prompt", prefix + msg.text, sender=sender)
        return msg

    def broadcast(self, sender: str, text: str, *, wake: bool = True) -> list[str]:
        """Deliver a broadcast message to every teammate (and lead if sent by a teammate) except sender."""
        body = (text or "").strip()
        if not body:
            raise ValueError("Broadcast text cannot be empty.")
        with self._lock:
            targets = [m for m in [self.lead, *self.members.keys()] if m != sender and m in self._hub.sessions]
            targets = list(dict.fromkeys(targets))
        for target in targets:
            self.send_mail(sender, target, body, kind="broadcast", wake=wake and target != self.lead)
        self._emit("broadcast", {"sender": sender, "targets": targets, "text": body[:200]})
        return targets

    def read_mailbox(self, member: str, *, unread_only: bool = True, mark_read: bool = True) -> list[MailMessage]:
        with self._lock:
            inbox = self.mailboxes.get(member, [])
            selected = [m for m in inbox if not unread_only or not m.read]
            if mark_read:
                for m in selected:
                    m.read = True
            return list(selected)

    # ------------------------------------------------------- plan approval

    def submit_plan(self, author: str, plan_text: str, *, task_id: str = "") -> PlanSubmission:
        body = (plan_text or "").strip()
        if not body:
            raise ValueError("Plan text cannot be empty.")
        sub = PlanSubmission(
            plan_id=f"P-{uuid.uuid4().hex[:6]}",
            author=author,
            task_id=task_id.strip().upper(),
            plan=body,
        )
        with self._lock:
            self.plans[sub.plan_id] = sub
            if author in self.members:
                self.members[author].plan_approved = False
            # Submitting a new plan puts the teammate back in read-only plan mode until approved
            sess = self._hub.sessions.get(author)
            if sess is not None:
                base_perms = self._member_base_perms.get(author)
                if base_perms is None:
                    base_perms = sess.harness.ce.permissions
                    self._member_base_perms[author] = base_perms
                if base_perms is not None:
                    sess.harness.ce.permissions = restrict_permissions(base_perms, "plan")
            self._persist_config()
        self.send_mail(
            author,
            self.lead,
            f"Submitted plan {sub.plan_id}" + (f" for {sub.task_id}" if sub.task_id else "") + f":\n{body}",
            kind="plan_submission",
            meta={"plan_id": sub.plan_id, "task_id": sub.task_id},
            wake=False,
        )
        self._emit("plan_submitted", sub.to_dict())
        return sub

    def review_plan(
        self,
        plan_id: str,
        decision: Literal["approve", "reject"],
        *,
        feedback: str = "",
        reviewer: str = "main",
        wake: bool = True,
    ) -> PlanSubmission:
        pid = plan_id.strip()
        with self._lock:
            sub = self.plans.get(pid)
            if sub is None:
                raise KeyError(f"Unknown plan ID {plan_id!r}.")
            if decision == "approve":
                sub.status = "approved"
                sub.feedback = feedback.strip()
                if sub.author in self.members:
                    self.members[sub.author].plan_approved = True
                # Unlock teammate permissions from read-only plan mode back to base working permissions
                sess = self._hub.sessions.get(sub.author)
                base_perms = self._member_base_perms.get(sub.author)
                if sess is not None and base_perms is not None:
                    sess.harness.ce.permissions = base_perms
            elif decision == "reject":
                sub.status = "rejected"
                sub.feedback = feedback.strip() or "Revise the plan and resubmit."
                if sub.author in self.members:
                    self.members[sub.author].plan_approved = False
                # Re-lock teammate into read-only plan mode so rejected plans never leave write rights active
                sess = self._hub.sessions.get(sub.author)
                if sess is not None:
                    base_perms = self._member_base_perms.get(sub.author)
                    if base_perms is None:
                        base_perms = sess.harness.ce.permissions
                        self._member_base_perms[sub.author] = base_perms
                    if base_perms is not None:
                        sess.harness.ce.permissions = restrict_permissions(base_perms, "plan")
            else:
                raise ValueError("Decision must be 'approve' or 'reject'.")
            self._persist_config()

        msg_text = (
            f"Plan {sub.plan_id} APPROVED — your write permissions are now unlocked. Proceed with implementation."
            + (f" Note: {sub.feedback}" if sub.feedback else "")
            if decision == "approve"
            else f"Plan {sub.plan_id} REJECTED — stay in plan mode, revise your plan, and call team_submit_plan again. Feedback: {sub.feedback}"
        )
        self.send_mail(
            reviewer, sub.author, msg_text,
            kind="plan_decision",
            meta={"plan_id": sub.plan_id, "decision": decision},
            wake=wake,
        )
        self._emit(f"plan_{sub.status}", sub.to_dict())
        return sub

    # ------------------------------------------------------- negotiated shutdown

    def request_shutdown(self, target: str, *, reason: str = "", sender: str = "main", wake: bool = True) -> ShutdownRequest:
        if target == self.lead:
            raise ValueError("Cannot request shutdown of the team lead.")
        if target not in self._hub.sessions:
            raise KeyError(f"No active teammate named {target!r}.")
        req = ShutdownRequest(
            req_id=f"SD-{uuid.uuid4().hex[:6]}",
            target=target,
            reason=reason.strip() or "Team work complete; please wrap up and shut down.",
        )
        with self._lock:
            self.shutdowns[req.req_id] = req
            self._persist_config()
        self.send_mail(
            sender,
            target,
            f"Shutdown request {req.req_id}: {req.reason}\n"
            f"Call `team_respond_shutdown('{req.req_id}', accept=True)` if safe to exit, "
            f"or `team_respond_shutdown('{req.req_id}', accept=False, reason='...')` if mid-operation.",
            kind="shutdown_request",
            meta={"req_id": req.req_id},
            wake=wake,
        )
        self._emit("shutdown_requested", req.to_dict())
        return req

    async def respond_shutdown(
        self,
        req_id: str,
        *,
        member: str,
        accept: bool,
        reason: str = "",
    ) -> ShutdownRequest:
        rid = req_id.strip()
        with self._lock:
            req = self.shutdowns.get(rid)
            if req is None:
                raise KeyError(f"Unknown shutdown request {req_id!r}.")
            if req.target != member:
                raise PermissionError(f"Shutdown request {rid} belongs to {req.target!r}, not {member!r}.")
            req.status = "accepted" if accept else "rejected"
            req.response_reason = reason.strip()
            self._persist_config()

        note = (
            f"Teammate `{member}` ACCEPTED shutdown ({rid})." + (f" Note: {req.response_reason}" if req.response_reason else "")
            if accept else
            f"Teammate `{member}` REJECTED shutdown ({rid}): {req.response_reason or 'still finishing active work'}"
        )
        self.send_mail(
            member, self.lead, note,
            kind="shutdown_response",
            meta={"req_id": rid, "accept": accept},
            wake=False,
        )
        self._emit(f"shutdown_{req.status}", req.to_dict())
        if accept and member in self._hub.sessions:
            # Close asynchronously after this tool call returns so the response is recorded cleanly
            async def _deferred_close():
                await asyncio.sleep(0.05)
                if member in self._hub.sessions:
                    await self._hub.close(member)
            asyncio.create_task(_deferred_close())
        return req

    # ------------------------------------------------------- idle gate & cleanup

    async def on_teammate_idle(self, member: str, said: str = "") -> str:
        """Run `TeammateIdle` quality-gate hooks (and optional auto-claim) when a teammate finishes a turn.
        `said`: how it ended. Weaker models write their plan as an answer and forget the tool: the lead would wait for ever.

        Returns a continuation prompt string if the teammate should keep working, or "" if it may stay idle.
        """
        if not self.active or member not in self.members:
            return ""
        sess = self._hub.sessions.get(member)
        if sess is None:
            return ""
        ends = next((r for r in self.shutdowns.values() if r.target == member and r.status == "pending"), None)
        if ends is not None:                      # asked to end, and its turn is over without a word about it
            if ends.req_id not in self._reminded:
                self._reminded.add(ends.req_id)
                return (f"[The lead asked you to end ({ends.req_id}): {ends.reason}]\nAnswer with `team_respond_shutdown('{ends.req_id}', accept=True)`, "
                        "or with accept=False and the reason if you are in the middle of something.")
            await self.respond_shutdown(ends.req_id, member=member, accept=True, reason="It gave no answer, and its turn is over.")
            return ""
        m = self.members[member]
        if m.require_plan and not m.plan_approved and not any(p.author == member and p.status == "pending" for p in self.plans.values()):
            if said.strip():
                self.submit_plan(member, said)
            return ""
        retries = self._idle_hook_retries.get(member, 0)
        open_ready = self._hub.board.open_unblocked_tasks()

        hm = sess.harness.hooks
        if hm is not None and hm.hooks.get("TeammateIdle") and retries < MAX_IDLE_HOOK_RETRIES:
            results = await hm.trigger("TeammateIdle", {
                "team": self.name,
                "member": member,
                "open_unblocked_tasks": [t.task_id for t in open_ready],
                "idle_hook_active": retries > 0,
            })
            for hr in results:
                if hr.blocked:
                    self._idle_hook_retries[member] = retries + 1
                    why = hr.reason or hr.output or f"exit {hr.exit_code}"
                    return f"[TeammateIdle hook kept you active: {why}]\nAddress this before going idle."
        self._idle_hook_retries[member] = 0

        return self._claim_next(member) if self.auto_claim else ""

    async def cleanup(self, *, force: bool = False) -> dict[str, Any]:
        if not self.active:
            return {"cleaned": False, "reason": "no active team"}
        busy = [
            m for m in self.members
            if m in self._hub.sessions and self._hub.sessions[m].busy
        ]
        if busy and not force:
            raise RuntimeError(
                f"Cannot clean up team {self.name!r}: teammate(s) still working: {', '.join(busy)}. "
                "Request shutdown first or pass force=True."
            )
        closed: list[str] = []
        for m in list(self.members):
            if m in self._hub.sessions:
                await self._hub.close(m)
                closed.append(m)
        if self.delegate_mode:
            self.set_delegate_mode(False)
        old_name = self.name
        old_dir = self.team_dir()
        with self._lock:
            self.name = ""
            self.created_at = ""
            self.members.clear()
            self.mailboxes.clear()
            self.plans.clear()
            self.shutdowns.clear()
            self._member_base_perms.clear()
            self._idle_hook_retries.clear()
            self._reminded.clear()
        if old_dir is not None and old_dir.is_dir():
            shutil.rmtree(old_dir, ignore_errors=True)
        self._hub.events.publish("team", "team_update", {"team": old_name, "action": "cleaned", "closed": closed})
        return {"cleaned": True, "team": old_name, "closed": closed}

    # ------------------------------------------------------- inspection

    def status_summary(self) -> dict[str, Any]:
        with self._lock:
            members = []
            for m in self.members.values():
                sess = self._hub.sessions.get(m.name)
                members.append({
                    **m.to_dict(),
                    "online": sess is not None,
                    "busy": bool(sess.busy) if sess is not None else False,
                    "perm_mode": getattr(sess.harness.ce.permissions, "mode", "") if sess is not None else "",
                    "unread_mail": sum(1 for msg in self.mailboxes.get(m.name, []) if not msg.read),
                })
            pending_plans = [p.to_dict() for p in self.plans.values() if p.status == "pending"]
            pending_shutdowns = [s.to_dict() for s in self.shutdowns.values() if s.status == "pending"]
            lead_unread = sum(1 for msg in self.mailboxes.get(self.lead, []) if not msg.read)
            return {
                "active": self.active,
                "name": self.name,
                "lead": self.lead,
                "delegate_mode": self.delegate_mode,
                "auto_claim": self.auto_claim,
                "dir": str(self.team_dir()) if self.team_dir() else "",
                "lead_unread_mail": lead_unread,
                "members": members,
                "pending_plans": pending_plans,
                "pending_shutdowns": pending_shutdowns,
                "board": self._hub.board.snapshot(),
            }

    def live_summary(self, member: str) -> str:
        if not self.active:
            return ""
        with self._lock:
            unread = sum(1 for msg in self.mailboxes.get(member, []) if not msg.read)
            pending_plans = sum(1 for p in self.plans.values() if p.status == "pending")
            pending_sd = [s.req_id for s in self.shutdowns.values() if s.target == member and s.status == "pending"]
        bits = [f"agent team `{self.name}` ({len(self.members)} teammate(s))"]
        if member == self.lead and self.delegate_mode:
            bits.append("DELEGATE MODE (coordination-only)")
        if unread:
            bits.append(f"{unread} unread mail (call team_mailbox())")
        if member == self.lead and pending_plans:
            bits.append(f"{pending_plans} plan(s) awaiting review")
        if pending_sd:
            bits.append(f"SHUTDOWN REQUEST {', '.join(pending_sd)} pending")
        return " · ".join(bits)


# ------------------------------------------------------------------ Toolsets


def team_lead_toolset(hub: "Hub", lead: str) -> FunctionToolset:
    """Team orchestration tools exposed to the Agent Team Lead."""

    def team_create(name: str, delegate_mode: bool = False, auto_claim: bool = False) -> str:
        """Create a named Agent Team on this Hub (persisted in `~/.swax/teams/<name>/`).

        Args:
            name: Short lowercase team name, e.g. 'auth-refactor'.
            delegate_mode: True restricts you (the lead) to coordination-only tools while teammates implement code.
            auto_claim: True lets idle teammates automatically claim the next unblocked task on the board.
        """
        try:
            info = hub.team.create(name, lead=lead, delegate_mode=delegate_mode, auto_claim=auto_claim)
        except Exception as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Created Agent Team `{info['name']}` (delegate_mode={info['delegate_mode']}, auto_claim={info['auto_claim']})."

    async def team_spawn_teammate(
        name: str,
        role: str = "",
        agent: str = "",
        model: str = "",
        worktree: bool = True,
        require_plan: bool = False,
        initial_task: str = "",
    ) -> str:
        """Spawn an autonomous teammate in the active Agent Team.

        Args:
            name: Short lowercase name (e.g. 'backend', 'frontend', 'tests').
            role: Role description and responsibilities.
            agent: Optional custom agent profile name (`~/.swax/agents/`, `.agent/agents/`).
            model: Optional model spec override (empty = inherit lead's model).
            worktree: True (default) isolates the teammate in its own git worktree `swax/<name>`.
            require_plan: True starts the teammate in read-only plan mode until you approve its plan with `team_review_plan`.
            initial_task: Optional initial prompt dispatched immediately to the teammate.
        """
        try:
            m = await hub.team.spawn_teammate(
                name, role=role, agent=agent, model=model,
                worktree=worktree, require_plan=require_plan, initial_task=initial_task,
            )
        except Exception as exc:
            return f"Error spawning teammate {name!r}: {type(exc).__name__}: {exc}"
        plan_s = " [plan-approval required]" if m.require_plan else ""
        wt_s = f" on branch `{m.branch}`" if m.branch else ""
        return f"Spawned teammate `{m.name}` ({m.model}){wt_s}{plan_s}."

    def team_broadcast(text: str) -> str:
        """Broadcast a message to every teammate's mailbox and wake/notify them."""
        try:
            targets = hub.team.broadcast(lead, text, wake=True)
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
        if not targets:
            return "No active teammates to broadcast to."
        return f"Broadcast delivered to {len(targets)} teammate(s): {', '.join(targets)}."

    def team_review_plan(plan_id: str, decision: Literal["approve", "reject"], feedback: str = "") -> str:
        """Approve or reject a teammate's submitted plan. Approving unlocks their write permissions.

        Args:
            plan_id: Plan ID (e.g. 'P-a1b2c3') from `team_mailbox()` or `team_status()`.
            decision: 'approve' or 'reject'.
            feedback: Optional guidance or required changes.
        """
        try:
            sub = hub.team.review_plan(plan_id, decision, feedback=feedback, reviewer=lead)
        except (KeyError, ValueError) as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Plan {sub.plan_id} ({sub.author}) marked {sub.status}."

    def team_request_shutdown(member: str, reason: str = "") -> str:
        """Send a graceful shutdown request to a teammate (they may accept or reject if mid-operation)."""
        try:
            req = hub.team.request_shutdown(member, reason=reason, sender=lead)
        except (KeyError, ValueError) as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Sent shutdown request {req.req_id} to `{member}`."

    def team_mailbox(unread_only: bool = True) -> str:
        """Read your team mailbox (plan submissions, teammate messages, shutdown responses)."""
        msgs = hub.team.read_mailbox(lead, unread_only=unread_only)
        if not msgs:
            return "(no unread team mail)" if unread_only else "(mailbox empty)"
        return "\n\n".join(f"[{m.msg_id} · {m.kind} · from {m.sender} · {m.created_at}]\n{m.text}" for m in msgs)

    def team_status() -> str:
        """Return the current Agent Team roster, pending plans, shutdown requests, and shared tasks."""
        return json.dumps(hub.team.status_summary(), indent=2)

    async def team_cleanup(force: bool = False) -> str:
        """Shut down idle teammates and remove the team workspace under `~/.swax/teams/<name>/`."""
        try:
            res = await hub.team.cleanup(force=force)
        except RuntimeError as exc:
            raise ModelRetry(str(exc)) from exc
        if not res["cleaned"]:
            return "No active team to clean up."
        return f"Cleaned up team `{res['team']}` (closed: {', '.join(res['closed']) or 'none'})."

    return FunctionToolset(
        [team_create, team_spawn_teammate, team_broadcast, team_review_plan,
         team_request_shutdown, team_status, team_cleanup, team_mailbox],
        id="team_lead",
    )


def teammate_toolset(hub: "Hub", me: str) -> FunctionToolset:
    """Coordination tools exposed to every Agent Team teammate."""

    def team_mailbox(unread_only: bool = True) -> str:
        """Read your team inbox (broadcasts, plan feedback, direct messages, shutdown requests)."""
        msgs = hub.team.read_mailbox(me, unread_only=unread_only)
        if not msgs:
            return "(no unread team mail)" if unread_only else "(mailbox empty)"
        return "\n\n".join(f"[{m.msg_id} · {m.kind} · from {m.sender} · {m.created_at}]\n{m.text}" for m in msgs)

    def team_broadcast(text: str) -> str:
        """Broadcast an update or question to the lead and all sibling teammates."""
        try:
            targets = hub.team.broadcast(me, text, wake=True)
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Broadcast delivered to: {', '.join(targets) or 'none'}."

    def team_submit_plan(plan: str, task_id: str = "") -> str:
        """Submit your implementation plan to the team lead for approval (required when started in plan mode)."""
        try:
            sub = hub.team.submit_plan(me, plan, task_id=task_id)
        except ValueError as exc:
            raise ModelRetry(str(exc)) from exc
        return f"Submitted plan {sub.plan_id} to lead `{hub.team.lead}`. Wait for approval before editing files."

    async def team_respond_shutdown(req_id: str, accept: bool = True, reason: str = "") -> str:
        """Accept or reject a graceful shutdown request from the team lead."""
        try:
            req = await hub.team.respond_shutdown(req_id, member=me, accept=accept, reason=reason)
        except (KeyError, PermissionError) as exc:
            raise ModelRetry(str(exc)) from exc
        if accept:
            return f"Accepted shutdown {req.req_id}. Closing session cleanly."
        return f"Rejected shutdown {req.req_id} ({req.response_reason or 'continuing work'})."

    def team_status() -> str:
        """Inspect current Agent Team members, shared tasks, and pending approvals."""
        return json.dumps(hub.team.status_summary(), indent=2)

    return FunctionToolset(
        [team_mailbox, team_broadcast, team_submit_plan, team_respond_shutdown, team_status],
        id="teammate",
    )
