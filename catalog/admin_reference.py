"""Present the existing reference-period policy without changing verification data."""
from django.contrib import admin
from django.db.models import Prefetch
from django.utils import timezone

from .models import PlaceVersion
from .validity import apply_reference_period, reference_deadline


REFERENCE_CHOICES = (
    ("current", "参考期内"), ("expired", "已超参考期"),
    ("missing", "缺核验日期"), ("exempt", "起点 / 合成数据"),
)


def with_reference_data(queryset):
    return queryset.select_related("dataset").prefetch_related(
        Prefetch("versions", queryset=PlaceVersion.objects.order_by("-version_no"), to_attr="admin_versions"),
    )


def reference_info(place):
    if place.is_synthetic or place.is_origin:
        return {"state": "exempt", "label": "不适用", "until": None}
    versions = getattr(place, "admin_versions", None)
    version = (versions[0] if versions else None) if versions is not None else place.latest_version()
    checked = place.dataset.checked_at if place.dataset else None
    until = reference_deadline(checked)
    # Dated official calendars take precedence on their applicable dates, exactly
    # as they do in planning; old weekly schedules do not bypass the horizon.
    result = apply_reference_period(version, timezone.localdate(), {}) if version else {}
    boundary = result.get("boundary_source")
    if boundary == "verification_expired" or (version is None and until and timezone.localdate() > until):
        state = "expired"
    elif boundary == "verification_date_missing" or (version is None and checked is None):
        state = "missing"
    else:
        state = "current"
    return {"state": state, "label": dict(REFERENCE_CHOICES)[state], "until": until,
            "calendar": bool(version and state == "current" and "reference_valid_until" not in result)}


class ReferenceStateFilter(admin.SimpleListFilter):
    title = "资料参考期"
    parameter_name = "reference_state"

    def lookups(self, request, model_admin):
        return REFERENCE_CHOICES

    def queryset(self, request, queryset):
        if self.value() not in dict(REFERENCE_CHOICES):
            return queryset
        ids = [place.pk for place in queryset
               if reference_info(place)["state"] == self.value()]
        return queryset.filter(pk__in=ids)
