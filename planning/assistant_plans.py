"""Build and adopt assistant previews with the existing search and calculation rules."""

from copy import copy
from datetime import date
from decimal import Decimal

from catalog.models import CatalogState
from routesearch import MODE_INITIAL, STATUS_SUCCEEDED

from . import search_services, services
from .assistant_tools import REQUIRED
from .errors import CatalogUpdated, DomainError, InvalidInput, StaleRevision, StateNotAllowed
from .idempotency import payload_hash, run_idempotent
from .models import ConditionVersion, Preview, Trip, TripStatus
from .shortcuts import hhmm_field


def condition_input(values):
    if any(not values.get(key) for key in REQUIRED):
        raise InvalidInput("请补齐标出的行程条件。")
    return date.fromisoformat(values["trip_date"]), {
        "origin_code": values["origin_code"],
        "depart_sod": hhmm_field(values, "depart", "出发时间"),
        "deadline_sod": hhmm_field(values, "deadline", "最晚返回时间"),
        "budget_cents": int(Decimal(values["budget_yuan"]) * 100),
        "candidate_codes": values["candidate_codes"],
        "must_visit_codes": values.get("must_visit_codes", []),
        "interest_tags": values.get("interest_tags", []),
        "reservation_codes": values.get("reservation_codes", []),
        "rest_node_codes": values.get("rest_node_codes", []),
        "rest_intervals": [
            {"start_sod": start, "end_sod": end, "label": label}
            for start, end, label in values.get("rest_intervals", [])
        ],
    }


def check_editable(trip, revision):
    if trip.status != TripStatus.NOT_STARTED:
        raise StateNotAllowed("当前行程状态已变化，请返回行程查看。")
    if trip.revision != revision:
        raise StaleRevision("行程已更新，请核对最新条件后重新生成。")


def _search_options(values, key, assisted):
    selected = set(values["candidate_codes"])
    order = tuple(code for code in values.get("seed_order", []) if code in selected) if assisted else ()
    return {
        "params": search_services.DEFAULT_PARAMS,
        "seed": int(key[:8], 16) % search_services.MAX_SEED + 1,
        "seed_routes": (order,) if order else (),
        "seed_sources": ("assistant",) if order else (),
    }


def bind_new_trip(*, user, values, key, retry):
    day, payload = condition_input(values)
    intent = {"date": str(day), "conditions": payload}
    digest = payload_hash(intent)
    if retry and retry["digest"] == digest:
        trip = Trip.objects.filter(pk=retry["trip_id"], owner=user).first()
        if trip is not None:
            check_editable(trip, retry["revision"])
            return retry
    candidate = Trip(owner=user, trip_date=day, name=f"{day} 长沙一日游")
    services.parse_condition_input(trip=candidate, data=payload, trip_date=day)

    def create(_):
        candidate.save()
        services.confirm_conditions(user=user, trip=candidate, expected_revision=candidate.revision,
                                    data=payload, trip_date=day)
        return {"trip_id": candidate.pk, "revision": candidate.revision}

    saved, _ = run_idempotent(owner=user, scope="assistant-new", key=key,
                              payload=intent, action=create)
    return {**saved, "digest": digest}


def search_new_trip(*, user, values, key, assisted, saved):
    trip = services.get_own_trip(user, saved["trip_id"])
    try:
        result, _ = search_services.run_genetic_search(
            user=user, trip=trip, expected_revision=saved["revision"],
            request_key=f"assistant-{key}", **_search_options(values, key, assisted),
        )
    except DomainError as exc:
        return exc.message
    return "" if result.get("ok") else result.get("message", "请重新核算这份行程。")


def stage_preview(*, trip, values, key, assisted, revision):
    check_editable(trip, revision)
    day, payload = condition_input(values)
    condition = _proposed_condition(trip, day, payload)
    prepared = search_services._prepare_search(
        trip=condition.trip, condition=condition, expected_revision=revision, mode=MODE_INITIAL,
        **_search_options(values, key, assisted),
    )
    snapshot = prepared["snapshot"]
    if prepared["stale_reasons"] or CatalogState.current() != snapshot.catalog_revision:
        raise CatalogUpdated("景点资料已更新，请重新生成路线。")
    trip.refresh_from_db(fields=["revision", "status"])
    check_editable(trip, revision)
    outcome = prepared["result"].outcome
    succeeded = outcome.status == STATUS_SUCCEEDED
    result = (
        search_services.verified_preview_result(condition=condition, snapshot=snapshot, outcome=outcome)
        if succeeded else search_services._best_result_payload(outcome, seed_diagnostics=outcome.seed_diagnostics)
    )
    search_input = search_services.input_to_dict(prepared["search_input"])
    return {
        "key": key, "revision": revision, "catalog_revision": snapshot.catalog_revision,
        "day": str(day), "payload": payload, "result": result,
        "order": list(outcome.best.route) if succeeded else [],
        "used_versions": snapshot.used_versions, "used_legs": snapshot.used_legs,
        "feedback": {key: search_input[key] for key in ("node_blocks", "reservation_ids", "nodes")},
    }


def _proposed_condition(trip, day, payload):
    fields = services.parse_condition_input(trip=trip, data=payload, trip_date=day)
    proposed_trip = copy(trip)
    proposed_trip.trip_date = day
    return ConditionVersion(trip=proposed_trip, trip_date=day, **fields)


def preview_from_stage(trip, pending):
    condition = _proposed_condition(trip, date.fromisoformat(pending["day"]), pending["payload"])
    return Preview(
        trip=condition.trip, condition_version=condition, mode=MODE_INITIAL, order=pending["order"],
        result_snapshot=pending["result"], catalog_revision=pending["catalog_revision"],
        used_versions=pending["used_versions"], used_legs=pending["used_legs"],
    )


def adopt_stage(*, user, trip, key, pending):
    def prepare():
        if not pending or pending["key"] != key or not pending["result"].get("formally_passed"):
            raise InvalidInput("这份预览已失效，请重新生成路线。")
        check_editable(trip, pending["revision"])
        if CatalogState.current() != pending["catalog_revision"]:
            raise CatalogUpdated("景点资料已更新，请重新生成路线。")
        preview = preview_from_stage(trip, pending)
        return services._verify_adoption(trip=preview.trip, preview=preview, condition=preview.condition_version,
                                         revision_at_start=pending["catalog_revision"])

    def save(prepared):
        condition = services.confirm_conditions(
            user=user, trip=trip, expected_revision=pending["revision"],
            data=pending["payload"], trip_date=prepared["condition"].trip_date,
        )
        prepared.update(condition=condition, trip_revision=trip.revision)
        return services._do_adopt(prepared=prepared)

    return run_idempotent(owner=user, scope=f"assistant-adopt:{trip.pk}", key=key,
                          payload={"preview": key}, prepare=prepare, action=save)
