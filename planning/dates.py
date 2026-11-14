from datetime import date
from django.core.exceptions import ValidationError
from .errors import InvalidInput

MIN_YEAR, MAX_YEAR = 2000, 2100
DATE_RANGE_MESSAGE = "请选择 2000 至 2100 年之间的日期。"


def validate_planning_date(value):
    if not MIN_YEAR <= value.year <= MAX_YEAR:
        raise ValidationError(DATE_RANGE_MESSAGE)


def planning_date(raw):
    try:
        value = raw if isinstance(raw, date) else date.fromisoformat(str(raw))
    except (TypeError, ValueError):
        raise InvalidInput("请填写合法的行程日期（YYYY-MM-DD）。") from None
    try:
        validate_planning_date(value)
    except ValidationError:
        raise InvalidInput(DATE_RANGE_MESSAGE) from None
    return value
