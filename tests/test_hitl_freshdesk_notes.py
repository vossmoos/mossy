"""The Freshdesk private-note medium: a request is a note, and its thread holds the decision.

Freshdesk is an in-memory ticket with the endpoints the medium uses. Nothing reaches the network.
"""

from __future__ import annotations

import asyncio

import pytest

from mossy.hitl import REGISTRY, discover_media
from mossy.hitl.base import APPROVED, CANCELLED, PENDING, REJECTED
from mossy.hitl.freshdesk_private_notes import FreshdeskPrivateNotes
from mossy.runtime.core import Runtime
from mossy.runtime.models import Envelope

US, AGENT, CONTACT = 1, 2, 3
NAMES = {US: "Mossy Bot", AGENT: "Sam Agent"}
TASK = "Send the reminder <b>today</b>\nto the customer"


class Desk:
    domain = "desk.invalid"

    def __init__(self) -> None:
        self.notes: list[dict] = []
        self.messages: list[dict] = []
        self.gone = False
        self.not_an_agent = 404

    def get_ticket_conversations(self, _ticket_id):
        return list(self.notes)

    def post_private_note(self, _ticket_id, body):
        self.notes.append({"id": 100 + len(self.notes), "private": True, "body": body, "body_text": body})

    def request_json(self, method, path, *, query=None, body=None):
        if path == "/agents/me":
            return 200, {"id": US, "contact": {"name": NAMES[US]}}
        if path.startswith("/agents/"):
            who = int(path.rsplit("/", 1)[1])
            if who not in NAMES:
                return self.not_an_agent, None
            return 200, {"id": who, "contact": {"name": NAMES[who]}}
        if path.startswith("/tickets/"):
            return (404, None) if self.gone else (200, {"id": 7})
        if path == "/collaboration/threads":
            assert query == {"parent_id": "7", "parent_type": "ticket"}
            return 200, {"threads": [
                {"id": thread, "anchor": {"id": thread[1:], "type": "conversation"}}
                for thread in dict.fromkeys(m["thread_id"] for m in self.messages)]}
        if method == "GET":
            return 200, {"messages": [m for m in reversed(self.messages) if m["thread_id"] == query["thread_id"]]}
        assert (method, path) == ("POST", "/collaboration/messages")
        self.say(body["body"], by=US, tagged=(), thread=body["thread_id"])
        return 201, {}

    def say(self, text, *, by=AGENT, tagged=(US,), thread="t100"):
        number = len(self.messages) + 1
        self.messages.append({
            "id": str(number), "thread_id": thread, "created_by": str(by), "body_text": text,
            "participants": {"tagged_users": {"ids": [str(t) for t in tagged]}} if tagged else None,
            "created_at": f"2026-01-01T10:{number:02d}:00Z"})


@pytest.fixture
def desk():
    return Desk()


@pytest.fixture
def runtime(desk, monkeypatch):
    class Registered(FreshdeskPrivateNotes):
        def __init__(self) -> None:
            super().__init__(desk)

        @classmethod
        def configured(cls) -> bool:
            return True

    monkeypatch.setitem(REGISTRY, Registered.name, Registered)
    return Runtime(enable_duties=False)


def _submit(runtime, *, raw=None, **options):
    options.setdefault("origin_conversation", {"ticket_id": 7})
    return asyncio.run(runtime.submit_for_approval(
        Envelope(payload=TASK, raw=raw or {}), summary="Reminder", **options))


def _review(runtime):
    return [request.status for request in asyncio.run(runtime.hitl.review())]


def test_a_freshdesk_key_alone_does_not_turn_approvals_on(monkeypatch):
    monkeypatch.setenv("FRESHDESK_DOMAIN", "desk.invalid")
    monkeypatch.setenv("FRESHDESK_API_KEY", "x")
    assert FreshdeskPrivateNotes.configured() is True
    assert FreshdeskPrivateNotes.name not in discover_media()


def test_the_note_shows_the_task_and_how_to_decide(desk, runtime):
    request = _submit(runtime)
    (note,) = desk.notes
    assert "Send the reminder &lt;b&gt;today&lt;/b&gt;<br>to the customer" in note["body"]
    assert "<b>Reminder</b>" in note["body"] and "@Mossy Bot" in note["body"]
    assert request.external_id == "7:100"
    assert FreshdeskPrivateNotes(desk).link("7:100") == "https://desk.invalid/a/tickets/7"


def test_the_caller_can_give_the_note_and_the_ticket_can_be_in_the_task(desk, runtime):
    _submit(runtime, origin_conversation={"ticket_id": 7, "note_html": "<p>Mine</p>"})
    assert desk.notes[0]["body"].startswith("<p>Mine</p><div>To decide")
    assert _submit(runtime, origin_conversation=None, raw={"ticket_id": 7}).external_id == "7:101"


def test_without_a_ticket_nothing_is_opened(desk, runtime):
    with pytest.raises(Exception, match="names no Freshdesk ticket"):
        _submit(runtime, origin_conversation=None)
    assert desk.notes == [] and runtime.hitl.store.pending() == []


def test_no_note_is_posted_when_freshdesk_does_not_say_who_we_are(desk, runtime, monkeypatch):
    monkeypatch.setattr(desk, "request_json", lambda *_a, **_k: (500, {}))
    with pytest.raises(Exception, match="/agents/me failed"):
        _submit(runtime)
    assert desk.notes == [] and runtime.hitl.store.pending() == []


def test_a_note_already_posted_for_the_request_is_found_again(desk, runtime):
    request = _submit(runtime)
    assert asyncio.run(FreshdeskPrivateNotes(desk).open(request)) == "7:100"
    assert len(desk.notes) == 1


def test_yes_releases_the_task_unchanged_and_says_who(desk, runtime):
    _submit(runtime)
    assert _review(runtime) == []
    desk.say("Mossy Bot yes, please")
    assert _review(runtime) == [APPROVED]
    (task,) = runtime.list_tasks()
    assert task.goal == TASK and task.context["hitl"]["by"] == "Sam Agent"


def test_no_rejects(desk, runtime):
    _submit(runtime)
    desk.say("@Mossy Bot No, not now")
    assert _review(runtime) == [REJECTED]


@pytest.mark.parametrize("message", [
    {"tagged": ()}, {"tagged": (AGENT,)}, {"by": US}, {"thread": "t999"},
], ids=["no mention", "somebody else mentioned", "our own message", "another note's thread"])
def test_a_yes_that_does_not_count(desk, runtime, message):
    _submit(runtime)
    desk.say("Mossy Bot yes", **message)
    assert _review(runtime) == []


def test_only_an_agent_decides(desk, runtime):
    _submit(runtime)
    desk.say("Mossy Bot no")
    desk.say("Mossy Bot yes", by=CONTACT)
    desk.not_an_agent = 403  # not told who wrote it: nobody's word is taken
    assert _review(runtime) == []
    desk.not_an_agent = 404
    assert _review(runtime) == [REJECTED]


def test_the_newest_answer_decides(desk, runtime):
    _submit(runtime)
    desk.say("Mossy Bot yes")
    desk.say("Mossy Bot no")
    assert _review(runtime) == [REJECTED]


def test_an_unclear_answer_is_asked_back_once(desk, runtime):
    _submit(runtime)
    desk.say("Mossy Bot yes, but change the date")
    assert _review(runtime) == [] and _review(runtime) == []
    assert [m["created_by"] for m in desk.messages] == [str(AGENT), str(US)]
    desk.say("Mossy Bot yes")
    assert _review(runtime) == [APPROVED]


def test_a_deleted_ticket_cancels(desk, runtime):
    _submit(runtime)
    desk.gone = True
    assert _review(runtime) == [CANCELLED]


def test_a_failing_freshdesk_decides_nothing(desk, runtime, monkeypatch):
    _submit(runtime)
    desk.say("Mossy Bot yes")
    monkeypatch.setattr(desk, "request_json", lambda *_a, **_k: (500, None))
    assert _review(runtime) == [] and runtime.hitl.store.pending()[0].status == PENDING


def test_the_words_and_texts_are_a_subclass_away(desk):
    class French(FreshdeskPrivateNotes):
        yes = frozenset({"oui"})
        plain_yes = yes
        no = frozenset({"non"})

    french = French(desk)
    assert french.decision_in("Mossy Bot: Oui!", "Mossy Bot") == APPROVED
    assert french.decision_in("Non", "Mossy Bot") == REJECTED
    assert french.decision_in("Non, oui", "Mossy Bot") is None
    assert french.decision_in("yes", "Mossy Bot") is None
    assert french.decision_in("", "Mossy Bot") is None
