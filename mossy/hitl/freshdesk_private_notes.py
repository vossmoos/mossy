"""HITL medium: a private note on a Freshdesk ticket, decided in the note's thread.

* ``open`` posts the request as a private note that ends with how to decide.
* A Freshdesk agent answers **in that note's thread**, mentions Mossy's user and writes yes or no.
* ``check`` reads that thread. The words are read by code, never by a model.

What counts: a message in the thread hanging from our note, written by another **agent**, that
mentions Mossy's user. The newest such message decides. Who is an agent is asked of Freshdesk
(``GET /agents/{id}``): a 404 does not count, and any other refusal decides nothing. Only a message made of nothing but a yes
is a yes, so "yes, but ..." approves nothing. An answer that is neither is answered once in the
thread and stays pending: that reply is the one thing ``check`` writes.

Mossy's user is whoever the API key belongs to (``GET /agents/me``). It must not be the user of a
person who decides: our own messages never count. Thread messages are not in the ticket's
conversations; they have their own endpoints, ``/collaboration/threads`` and
``/collaboration/messages``.

The ticket comes from ``origin_conversation["ticket_id"]``, or from ``ticket_id`` in the task's
context. ``origin_conversation["note_html"]`` replaces the body of the note; without it the note
shows the summary and the task, word for word.

**Not registered here**: the core ships no active medium, and a Freshdesk key alone must not turn
approvals on. A repo registers it in its own ``hitl/`` package, and changes the words or the texts
there if its agents do not write English::

    from mossy.hitl import register
    from mossy.hitl.freshdesk_private_notes import FreshdeskPrivateNotes

    register(FreshdeskPrivateNotes)
"""

from __future__ import annotations

import asyncio
import html
import re
from typing import Any

from mossy.capabilities.freshdesk import FreshdeskClient, FreshdeskError
from mossy.hitl.base import APPROVED, CANCELLED, PENDING, REJECTED, Decision, Medium
from mossy.hitl.store import ApprovalRequest


def _age(message: dict[str, Any]) -> tuple[str, int]:
    return str(message.get("created_at") or ""), int(message.get("id") or 0)


def _tagged(message: dict[str, Any]) -> set[str]:
    tagged = (message.get("participants") or {}).get("tagged_users") or {}
    ids = tagged.get("ids") if isinstance(tagged, dict) else tagged
    return {str(item) for item in ids or []}


def _agent_name(agent: dict[str, Any]) -> str:
    return str((agent.get("contact") or {}).get("name") or "").strip()


class FreshdeskPrivateNotes(Medium):
    name = "freshdesk_private_notes"

    #: A message made only of these (and ``polite`` words) approves.
    yes = frozenset({"yes", "ok", "okay", "approved", "send"})
    #: A message that starts with one of these, and holds no ``plain_yes``, rejects.
    no = frozenset({"no", "rejected", "stop"})
    plain_yes = frozenset({"yes"})
    polite = frozenset({"please", "thanks"})
    #: Plain text; ``{name}`` is the name of Mossy's user.
    how_to_decide = (
        "To decide: answer in the thread of this note with @{name} and \"yes\" or \"no\". After "
        "\"yes\" it is carried out exactly as written here. Without an answer nothing happens."
    )
    unclear = (
        "That answer was not clear, so nothing was done. Please answer here again with @{name} "
        "and only \"yes\" or \"no\"."
    )

    def __init__(self, client: Any = None) -> None:
        self._client = client or FreshdeskClient.from_env()

    @classmethod
    def configured(cls) -> bool:
        return FreshdeskClient.from_env() is not None

    async def open(self, request: ApprovalRequest) -> str:
        return await asyncio.to_thread(self._open, request)

    async def check(self, external_id: str) -> Decision:
        return await asyncio.to_thread(self._check, external_id)

    async def cancel(self, external_id: str) -> None:
        """Nothing to do: the note stays, and a request that is not pending is not looked at."""

    def link(self, external_id: str) -> str | None:
        return f"https://{self._client.domain}/a/tickets/{external_id.partition(':')[0]}"

    def decision_in(self, text: str, our_name: str) -> str | None:
        """``APPROVED``, ``REJECTED``, or None when the words are not clearly one of them."""
        spoken = " ".join(str(text or "").split()).casefold()
        if our_name:
            spoken = spoken.replace(" ".join(our_name.split()).casefold(), " ")
        words = [word for word in re.findall(r"\w+", spoken) if word not in self.polite]
        if words and all(word in self.yes for word in words):
            return APPROVED
        if words and words[0] in self.no and not self.plain_yes & set(words):
            return REJECTED
        return None

    # ------------------------------------------------------------------ Freshdesk
    def _json(self, method: str, path: str, *, query: dict[str, str] | None = None, body: Any = None) -> Any:
        status, data = self._client.request_json(method, path, query=query, body=body)
        if status not in (200, 201):
            raise FreshdeskError(f"Freshdesk {method} {path} failed.", status=status, body=data)
        return data

    def _listed(self, path: str, key: str, query: dict[str, str]) -> list[dict[str, Any]]:
        data = self._json("GET", path, query=query)
        rows = data.get(key) if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise FreshdeskError(f"Freshdesk GET {path} answered no list.", body=data)
        return [row for row in rows if isinstance(row, dict)]

    def _note_with(self, ticket_id: int, marker: str) -> int | None:
        for item in self._client.get_ticket_conversations(ticket_id):
            if item.get("private") and marker in f"{item.get('body') or ''} {item.get('body_text') or ''}":
                return int(item["id"])
        return None

    def _open(self, request: ApprovalRequest) -> str:
        origin = request.origin_conversation if isinstance(request.origin_conversation, dict) else {}
        ticket_id = origin.get("ticket_id") or request.task_envelope().raw.get("ticket_id")
        if not ticket_id:
            raise ValueError("the request names no Freshdesk ticket (ticket_id)")
        ticket_id = int(ticket_id)
        marker = f"HITL:{request.id}"
        note_id = self._note_with(ticket_id, marker)  # posted by a run that stopped right after
        if note_id is None:
            body = origin.get("note_html") or (
                f"<div><b>{html.escape(request.summary or 'Approval needed')}</b></div>"
                f"<div>{html.escape(request.task_text).replace(chr(10), '<br>')}</div>"
            )
            how = self.how_to_decide.format(name=_agent_name(self._json("GET", "/agents/me")))
            self._client.post_private_note(
                ticket_id,
                f'{body}<div>{html.escape(how, quote=False)}</div><div style="display:none">{marker}</div>',
            )
            note_id = self._note_with(ticket_id, marker)
        if note_id is None:
            raise FreshdeskError("The approval note is not on the ticket.")
        return f"{ticket_id}:{note_id}"

    def _check(self, external_id: str) -> Decision:
        ticket_id, _, note_id = external_id.partition(":")
        status, _data = self._client.request_json("GET", f"/tickets/{ticket_id}")
        if status == 404:
            return Decision(CANCELLED, comment="ticket not found")
        threads = [
            thread for thread in self._listed(
                "/collaboration/threads", "threads", {"parent_id": ticket_id, "parent_type": "ticket"})
            if str((thread.get("anchor") or {}).get("id")) == note_id
        ]
        if not threads:
            return Decision(PENDING)
        us = self._json("GET", "/agents/me")
        our_id, our_name = str(us["id"]), _agent_name(us)
        messages = sorted(
            (message for thread in threads for message in self._listed(
                "/collaboration/messages", "messages", {"thread_id": str(thread["id"])})),
            key=_age,
        )
        answers = [m for m in messages if str(m.get("created_by")) != our_id and our_id in _tagged(m)]
        answer, who = self._newest_by_an_agent(answers)
        if answer is None:
            return Decision(PENDING)
        text = str(answer.get("body_text") or "")
        decision = self.decision_in(text, our_name)
        if decision is None:
            if not any(str(m.get("created_by")) == our_id and _age(m) > _age(answer) for m in messages):
                reply = html.escape(self.unclear.format(name=our_name), quote=False)
                self._json("POST", "/collaboration/messages", body={
                    "thread_id": str(answer["thread_id"]), "body": f"<div>{reply}</div>"})
            return Decision(PENDING)
        return Decision(decision, by=who, comment=text)

    def _newest_by_an_agent(self, answers: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
        """The newest answer an agent wrote, and that agent's name. A contact is not an agent."""
        for answer in reversed(answers):
            author = str(answer.get("created_by") or "")
            status, data = self._client.request_json("GET", f"/agents/{author}")
            if status == 200 and isinstance(data, dict):
                return answer, _agent_name(data) or author
            if status != 404:
                raise FreshdeskError(f"Freshdesk GET /agents/{author} failed.", status=status, body=data)
        return None, ""


__all__ = ["FreshdeskPrivateNotes"]
