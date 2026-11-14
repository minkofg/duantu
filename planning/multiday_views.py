"""跨日行程规划与采用视图（仅本人可访问）。"""

from datetime import date, time
from uuid import uuid4

from django import forms
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from catalog.models import Place

from . import assistant_tools, multiday
from .errors import DomainError
from .models import MultiDayPlan, Trip
from .shortcuts import handle_domain_errors
from .dates import validate_planning_date


class MultiDayForm(forms.Form):
    name = forms.CharField(label="行程名称", max_length=80, initial="长沙跨日自驾")
    start_date = forms.DateField(label="出发日期", validators=[validate_planning_date], widget=forms.DateInput(attrs={"type": "date", "min": "2000-01-01", "max": "2100-12-31"}))
    end_date = forms.DateField(label="返程日期", validators=[validate_planning_date], widget=forms.DateInput(attrs={"type": "date", "min": "2000-01-01", "max": "2100-12-31"}))
    origin = forms.ModelChoiceField(label="出发与最终返回地点", queryset=Place.objects.none())
    lodging = forms.ModelChoiceField(label="住宿附近的规划起落点", queryset=Place.objects.none())
    depart = forms.TimeField(label="首日出发", initial=time(9), widget=forms.TimeInput(attrs={"type": "time"}))
    deadline = forms.TimeField(label="最后一天最晚返回", initial=time(19), widget=forms.TimeInput(attrs={"type": "time"}))
    daily_depart = forms.TimeField(label="住宿地每日出发", initial=time(9), widget=forms.TimeInput(attrs={"type": "time"}))
    daily_deadline = forms.TimeField(label="每日最晚抵达住宿地", initial=time(18), widget=forms.TimeInput(attrs={"type": "time"}))
    budget = forms.DecimalField(label="全程单人门票预算（元）", min_value=0, max_digits=10, decimal_places=2)
    candidates = forms.ModelMultipleChoiceField(label="想去的景点", queryset=Place.objects.none(), widget=forms.CheckboxSelectMultiple)
    required = forms.ModelMultipleChoiceField(label="必去景点", required=False, queryset=Place.objects.none())
    reservation_text = forms.CharField(
        label="已预约的日期和景点", required=False, max_length=1600,
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "2026-11-15 湖南省博物馆"}),
        help_text="每行填写一项，日期和景点之间用空格隔开。",
    )
    request_key = forms.UUIDField(widget=forms.HiddenInput, initial=uuid4)

    def __init__(self, *args, catalog, **kwargs):
        super().__init__(*args, **kwargs)
        origin_ids = [place.pk for place in catalog.get("origins", ())]
        candidate_ids = [place.pk for place in catalog.get("attractions", ())]
        self.fields["origin"].queryset = Place.objects.filter(pk__in=origin_ids)
        self.fields["lodging"].queryset = Place.objects.filter(pk__in=origin_ids + candidate_ids)
        for key in ("candidates", "required"):
            self.fields[key].queryset = Place.objects.filter(pk__in=candidate_ids)
        for key in ("origin", "lodging", "required", "candidates"):
            self.fields[key].label_from_instance = lambda place: place.name
        for key, field in self.fields.items():
            if key != "candidates" and not field.widget.is_hidden:
                field.widget.attrs["class"] = "form-select" if isinstance(field.widget, forms.Select) else "form-control"
        self._candidate_info = {}
        for place in catalog.get("attractions", ()):
            version = place.latest_version()
            self._candidate_info[str(place.pk)] = {
                "code": place.code,
                "ticket": assistant_tools.catalog_ticket(version) if version else None,
                "ticket_status": version.ticket_status if version else "unknown",
                "duration_seconds": version.visit_duration_seconds if version and version.duration_status == "known" else None,
                "duration_status": version.duration_status if version else "unknown",
                "reservation": assistant_tools.reservation_requirement(version) if version else "unknown",
            }

    @property
    def candidate_options(self):
        return [{"control": choice, **self._candidate_info[str(choice.data["value"])]}
                for choice in self["candidates"]]

    def clean(self):
        values = super().clean()
        start, end = values.get("start_date"), values.get("end_date")
        if start and end and not 2 <= (end - start).days + 1 <= multiday.MAX_DAYS:
            self.add_error("end_date", f"请选择 2 至 {multiday.MAX_DAYS} 天。")
        candidates = list(values.get("candidates", ()))
        lookup = {place.name: place.code for place in candidates}
        lookup.update({place.code: place.code for place in candidates})
        reservations = {}
        for line in values.get("reservation_text", "").splitlines():
            if not line.strip():
                continue
            try:
                day_text, place_name = line.strip().split(maxsplit=1)
                day = date.fromisoformat(day_text)
                code = lookup[place_name.strip()]
                if not start or not end or not start <= day <= end:
                    raise ValueError
            except (KeyError, ValueError):
                self.add_error("reservation_text", "请填写行程内的日期和本次候选景点名称。")
                break
            reservations.setdefault(day.isoformat(), [])
            if code not in reservations[day.isoformat()]:
                reservations[day.isoformat()].append(code)
        values["reservations"] = reservations
        return values


def assistant_initial(state, catalog):
    draft = state.get("multiday") or {}
    effective, _ = assistant_tools.effective_multiday(draft)
    values = state.get("values") or {}
    places = {place.code: place.pk for place in (*catalog.get("origins", ()), *catalog.get("attractions", ()))}
    selected = assistant_tools.chat_values(values).get("candidate_codes", ())
    lodging = draft.get("lodging_code")
    candidates = [code for code in selected if code in places and code != lodging]
    bookings = assistant_tools.multiday_bookings(draft, candidates)
    return {
        "start_date": draft.get("departure_date", timezone.localdate()),
        "end_date": draft.get("return_date"),
        "origin": places.get(values.get("origin_code")),
        "lodging": places.get(lodging),
        "depart": values.get("depart") or time(9),
        "deadline": values.get("deadline") or time(19),
        "budget": values.get("budget_yuan"),
        "candidates": [places[code] for code in candidates],
        "required": [places[code] for code in values.get("must_visit_codes", ()) if code in places],
        "daily_depart": effective["daily_depart"],
        "daily_deadline": effective["daily_deadline"],
        "name": "长沙跨日自驾",
        "reservation_text": "\n".join(f"{day} {code}" for code, days in bookings.items() for day in days),
    }


def generate_from_form(*, user, form, values, commit=None):
    data = form.cleaned_data
    candidates = list(data["candidates"])
    codes = {place.code for place in candidates}
    seed = [code for code in values.get("seed_order", ()) if code in codes]
    spec = {
        "name": data["name"], "start_date": data["start_date"], "end_date": data["end_date"],
        "depart": data["depart"], "deadline": data["deadline"],
        "daily_depart": data["daily_depart"], "daily_deadline": data["daily_deadline"],
        "budget_cents": int(data["budget"] * 100), "required": [place.code for place in data["required"]],
        "reservations": data["reservations"], "interest_tags": values.get("interest_tags", []),
        "seed_routes": [seed] if seed else [],
    }
    return multiday.generate(user=user, spec=spec, origin=data["origin"], lodging=data["lodging"],
                             candidates=candidates, request_key=data["request_key"].hex, commit=commit)


@login_required
@handle_domain_errors
@require_http_methods(["GET", "POST"])
def create(request):
    catalog = assistant_tools.catalog_for(None)
    state = request.session.get("itinerary_assistant_new", {})
    form = MultiDayForm(request.POST if request.method == "POST" else None,
                        catalog=catalog, initial=assistant_initial(state, catalog))
    if request.method == "POST" and form.is_valid():
        try:
            plan = generate_from_form(user=request.user, form=form, values=state.get("values", {}))
        except DomainError as exc:
            form.add_error(None, exc.message)
        else:
            request.session.pop("itinerary_assistant_new", None)
            return redirect("planning:multiday_detail", pk=plan.pk)
    return render(request, "planning/multiday_form.html", {"form": form})


@login_required
def detail(request, pk):
    plan = get_object_or_404(MultiDayPlan.objects.select_related("origin", "lodging"), owner=request.user, pk=pk)
    children = {trip.trip_date.isoformat(): trip for trip in plan.daily_trips.all()}
    days = [{**day, "trip": children.get(day["date"])} for day in plan.days]
    codes = {code for day in days for code in day["order"]}
    names = {place.code: place.name for place in Place.objects.filter(code__in=codes)}
    def display_name(code, name):
        return "五一广场附近" if code == "CS-START-PRESET-01" else name

    for day in days:
        for endpoint in ("origin", "destination"):
            day[f"{endpoint}_name"] = display_name(day[f"{endpoint}_code"], day[f"{endpoint}_name"])
        day["visits"] = [
            {**segment, "name": names.get(segment["node_id"], segment["node_id"])}
            for segment in day["result"]["segments"] if segment["kind"] == "visit"
        ]
    return render(request, "planning/multiday_detail.html", {
        "plan": plan, "days": days,
        "origin_name": display_name(plan.origin.code, plan.origin.name),
        "lodging_name": display_name(plan.lodging.code, plan.lodging.name),
        "ticket_total": sum(day["result"]["cumulative_ticket_cents"] for day in days),
        "can_delete": not any(trip.status == "in_progress" for trip in children.values()),
    })


@login_required
@handle_domain_errors
@require_POST
def adopt(request, pk):
    plan = get_object_or_404(MultiDayPlan.objects.select_related("origin", "lodging"), owner=request.user, pk=pk)
    multiday.adopt(user=request.user, plan=plan)
    return redirect("planning:multiday_detail", pk=plan.pk)


@login_required
@handle_domain_errors
@require_POST
def delete(request, pk):
    plan = get_object_or_404(MultiDayPlan, owner=request.user, pk=pk)
    multiday.delete(user=request.user, plan=plan)
    return redirect("planning:trip_list")
