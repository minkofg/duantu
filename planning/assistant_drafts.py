"""Persist assistant drafts independently of Django's session response writes."""

from uuid import uuid4

from django.db.models import Exists

from .assistant_tools import trip_values
from .errors import StaleRevision
from .models import AssistantDraft, Trip, TripStatus


STALE_DRAFT = "草稿已更新，请刷新后核对最新安排再继续。"
ACTIONS = ("message", "generate", "reset", "use_saved", "recommend")


class DraftConflict(StaleRevision):
    def __init__(self):
        super().__init__(STALE_DRAFT)


def empty_state(trip, previous=None):
    history = {}
    if previous and trip and trip.status in (TripStatus.IN_PROGRESS, TripStatus.FINISHED):
        history = {key: previous[key] for key in ("chat_turns", "recent_messages") if key in previous}
    return {
        **history,
        "values": trip_values(trip), "revision": trip.revision if trip else None,
        "show_conditions": bool(trip and trip.status == TripStatus.NOT_STARTED),
    }


def load(request, trip):
    slot = trip.pk if trip else 0
    legacy = request.session.get(f"itinerary_assistant_{slot or 'new'}")
    initial = empty_state(trip, legacy)
    if legacy and legacy.get("revision") == initial["revision"]:
        initial.update(legacy)
    if request.session.session_key is None:
        request.session.save()
    draft, _ = AssistantDraft.objects.get_or_create(
        session_id=request.session.session_key, owner=request.user, slot=slot,
        defaults={"state": {**initial, "request_keys": _new_keys()}},
    )
    if trip and draft.state["revision"] != trip.revision:
        try:
            commit(draft, empty_state(trip, draft.state))
        except DraftConflict:
            draft.refresh_from_db()
    return draft


def _new_keys():
    return {action: uuid4().hex for action in ACTIONS}


def validate(draft, post, action):
    key = draft.state["request_keys"].get(action)
    if key is None or post.get("request_key") != key or post.get("draft_version") != str(draft.draft_version):
        raise DraftConflict()


def commit(draft, state):
    """Compare and increment in the same database write, including on reset."""
    next_state = {**state, "request_keys": _new_keys()}
    expected = AssistantDraft.objects.filter(pk=draft.pk, draft_version=draft.draft_version)
    if draft.slot:
        expected = expected.filter(Exists(Trip.objects.filter(
            pk=draft.slot, owner_id=draft.owner_id, revision=state["revision"],
        )))
    version = draft.draft_version + 1
    if expected.update(state=next_state, draft_version=version) != 1:
        raise DraftConflict()
    draft.state = next_state
    draft.draft_version = version
