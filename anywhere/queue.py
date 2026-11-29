"""Pairing, permissions and task transitions. All mutations are atomic."""
import secrets
import time
from uuid import uuid4

from .store import digest, matches

PAIR_TTL = 300
TASK_TTL = 600
QUESTION_PLAN = {"type": "question", "value": ""}
LEASE_TTL = 180
ONLINE_TTL = 20
DEVICE_TTL = 90 * 86400
TERMINAL = {"completed", "failed", "cancelled", "expired", "uncertain"}


class Rejected(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


def require(condition, status=404, code="not_found", message="Device or task unavailable."):
    if not condition:
        raise Rejected(status, code, message)


def public_task(task):
    public = {k: task[k] for k in ("id", "text", "status", "created", "expires", "updated", "result", "error", "preview")}
    public["mode"] = "question" if task.get("plan") == QUESTION_PLAN else "command"
    return public


def expire(device, now):
    for task in device.get("tasks", {}).values():
        status = task["status"]
        if status in {"queued", "awaiting_confirmation"} and task["expires"] <= now:
            task.update(status="expired", updated=now, error="task_expired")
        elif status == "running" and task["lease_until"] <= now:
            task.update(status="uncertain", updated=now, error="lease_lost",
                        result="Jarvis did not receive a result. Check the laptop before trying again.")


class Queue:
    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock

    def enroll(self, name, code, token):
        key, now = uuid4().hex, self.clock()

        def take_slot(state):
            recent = [stamp for stamp in state.get("attempts", []) if now - stamp < 3600]
            require(len(recent) < 8, 429, "enrollment_limit", "Too many pairing attempts. Try again later.")
            state["attempts"] = recent + [now]

        self.store.change("_enrollment_limit", take_slot)

        def create(device):
            device.update(name=name, created=now, owner=None, candidate=None, active=False, revoked=False,
                          pair_hash=digest(code), token_hash=digest(token), pair_attempts=0, tasks={},
                          token_until=now + DEVICE_TTL, seen=0, availability="offline", submissions=[])

        self.store.change(key, create)
        return key

    def claim(self, key, uid, email, code):
        now = self.clock()

        def apply(device):
            require(device and not device["revoked"] and not device["candidate"]
                    and device["created"] + PAIR_TTL > now and device["pair_attempts"] < 5)
            if not matches(code, device["pair_hash"]):
                device["pair_attempts"] += 1
                return False
            device.update(candidate={"uid": uid, "email": email}, pair_hash=None)
            return True

        require(self.store.change(key, apply))

    def _agent(self, key, token, operation, *, pairing=False):
        now = self.clock()

        def apply(device):
            require(device and not device["revoked"] and device["token_until"] > now
                    and matches(token, device["token_hash"]), 401, "device_auth", "Laptop credential rejected.")
            require(device["active"] or (pairing and device["created"] + PAIR_TTL > now),
                    409, "pairing_inactive", "Pairing requires approval on the laptop or has expired.")
            expire(device, now)
            return operation(device, now)

        return self.store.change(key, apply)

    def pair_status(self, key, token):
        return self._agent(key, token, lambda d, _: {"candidate": d["candidate"], "active": d["active"]}, pairing=True)

    def approve(self, key, token, uid):
        def apply(device, now):
            require(device["candidate"] and device["candidate"]["uid"] == uid)
            device.update(owner=uid, active=True, pair_hash=None)

        self._agent(key, token, apply, pairing=True)

    def rotate(self, key, token, replacement):
        def apply(device, now):
            device.update(token_hash=digest(replacement), token_until=now + DEVICE_TTL)

        self._agent(key, token, apply)

    def _user(self, key, uid, operation, *, revoked=False):
        now = self.clock()

        def apply(device):
            require(device and device["active"] and device["owner"] == uid and (revoked or not device["revoked"]))
            expire(device, now)
            return operation(device, now)

        return self.store.change(key, apply)

    def devices(self, uid):
        now = self.clock()
        return [{"id": key, "name": d["name"], "status": (
            "revoked" if d["revoked"] else d["availability"] if now - d["seen"] <= ONLINE_TTL
            and d["token_until"] > now else "offline")}
                for key, d in self.store.owned(uid)]

    def revoke(self, key, uid):
        def apply(device, now):
            device.update(revoked=True, token_hash=None, pair_hash=None)
            for task in device["tasks"].values():
                if task["status"] == "running":
                    task.update(status="uncertain", updated=now, error="device_revoked")
                elif task["status"] not in TERMINAL:
                    task.update(status="cancelled", updated=now, error="device_revoked")

        self._user(key, uid, apply, revoked=True)

    def submit(self, key, uid, task_id, text, issued, mode="command", reply_to=None):
        require(mode in ("question", "command"), 422, "invalid_mode", "Choose Ask or Run command.")
        question = mode == "question"
        require(not reply_to or question, 422, "invalid_mode", "Use Ask to follow up on an answer.")

        def apply(device, now):
            tasks = device["tasks"]
            existing = tasks.get(task_id)
            if existing:
                require(existing["text"] == text and existing["issued"] == issued
                        and existing.get("reply_to") == reply_to
                        and (existing.get("plan") == QUESTION_PLAN) == question, 409, "id_conflict",
                        "This request ID is already in use.")
                return public_task(existing)
            require(now - 120 <= issued <= now + 30, 422, "stale_request", "This request expired. Send it again.")
            recent = [t for t in device["submissions"] if now - t < 60]
            require(len(recent) < 8, 429, "rate_limit", "Too many commands. Wait a minute.")
            for tid, task in list(tasks.items()):
                if task["status"] in TERMINAL and now - task["updated"] > 7 * 86400:
                    del tasks[tid]
            if len(tasks) >= 60:
                oldest = sorted(tasks.values(), key=lambda t: t["updated"])
                for task in oldest:
                    if task["status"] in TERMINAL and now - task["created"] > TASK_TTL:
                        del tasks[task["id"]]
                        if len(tasks) < 60:
                            break
            require(len(tasks) < 60 and sum(t["status"] not in TERMINAL for t in tasks.values()) < 12,
                    429, "queue_full", "The queue is full. Cancel a task or wait for Jarvis.")
            device["submissions"] = recent + [now]
            if reply_to:
                parent = tasks.get(reply_to, {})
                require(parent.get("plan") == QUESTION_PLAN and parent.get("status") == "completed",
                        409, "answer_unavailable", "That answer is unavailable. Choose New question.")
            tasks[task_id] = dict(id=task_id, text=text, issued=issued, created=now, expires=now + TASK_TTL,
                                  updated=now, status="queued", result="", error="", preview="",
                                  plan=QUESTION_PLAN.copy() if question else None, reply_to=reply_to)
            return public_task(tasks[task_id])

        return self._user(key, uid, apply)

    def tasks(self, key, uid):
        return self._user(key, uid, lambda d, _: [public_task(t) for t in
                          sorted(d["tasks"].values(), key=lambda task: task["created"], reverse=True)], revoked=True)

    def clear_finished(self, key, uid):
        """Remove finished tasks (completed, failed, cancelled, expired, uncertain) from this laptop's history.
        Queued, running and awaiting tasks are never touched. Returns how many were removed."""
        def apply(device, now):
            done = [tid for tid, task in device["tasks"].items() if task["status"] in TERMINAL]
            for tid in done:
                del device["tasks"][tid]
            return len(done)

        return self._user(key, uid, apply)

    def decide(self, key, uid, task_id, accept):
        def apply(device, now):
            task = device["tasks"].get(task_id)
            require(task)
            if accept:
                require(task["status"] == "awaiting_confirmation", 409, "state_changed",
                        "This task is no longer awaiting confirmation.")
                task.update(status="queued", updated=now, approved=True)
            else:
                require(task["status"] in {"queued", "awaiting_confirmation", "cancelled"}, 409, "cannot_cancel",
                        "Jarvis may already have started. Check the task result before taking another action.")
                task.update(status="cancelled", updated=now)
            return public_task(task)

        return self._user(key, uid, apply)

    def poll(self, key, token, availability, ready):
        claim = secrets.token_urlsafe(32)

        def apply(device, now):
            if availability != device["availability"] or now - device["seen"] >= 9:
                device.update(seen=now, availability=availability)
            tasks = device["tasks"].values()
            if not ready or any(t["status"] == "running" for t in tasks):
                return None
            task = min((t for t in tasks if t["status"] == "queued"), key=lambda t: t["created"], default=None)
            if task is None:
                return None
            context = {}
            if task.get("reply_to"):
                parent = device["tasks"].get(task["reply_to"])
                if not parent:
                    task.update(status="failed", updated=now, error="answer_unavailable",
                                result="The earlier answer was cleared. Ask again as a new question.")
                    return None
                context["previous_question"] = {"question": parent["text"][:800], "answer": parent["result"][:2500]}
            task.update(status="running", updated=now, lease_until=now + LEASE_TTL, claim_hash=digest(claim))
            return {**public_task(task), **context, "claim": claim, "plan": task["plan"], "approved": task.get("approved", False),
                    "lease_until": task["lease_until"]}

        return self._agent(key, token, apply)

    def finish(self, key, token, task_id, claim, status, result, error, plan, preview):
        def apply(device, now):
            task = device["tasks"].get(task_id)
            require(task and matches(claim, task.get("claim_hash")))
            if task.get("finished_claim") == task["claim_hash"]:
                return  # retry of a result whose HTTP response was lost
            require(task["status"] == "running", 409, "lease_closed", "This execution lease has closed.")
            if status == "awaiting_confirmation":
                require(plan and preview and task["plan"] is None, 422, "invalid_plan", "Invalid approval request.")
                task.update(plan=plan, preview=preview)
            task.update(status=status, result=result, error=error, updated=now, finished_claim=task["claim_hash"])

        self._agent(key, token, apply)
