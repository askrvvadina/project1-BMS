from datetime import date, datetime, time, timedelta, timezone


# Bishkek has used UTC+06:00 throughout the supported retail reporting era.
# One offset keeps SQLite grouping and Python conversion identical on Windows.
BUSINESS_UTC_OFFSET_HOURS = 6
BUSINESS_TIMEZONE = timezone(timedelta(hours=BUSINESS_UTC_OFFSET_HOURS), "Asia/Bishkek")
MIN_REPORT_DATE = date(2006, 1, 1)
MAX_REPORT_DATE = date(9999, 12, 30)
MAX_REPORT_PERIOD_DAYS = 366


class ReportingDateError(ValueError):
    def __init__(self, message, localized):
        super().__init__(message)
        self.localized = localized


def business_today():
    return datetime.now(BUSINESS_TIMEZONE).date()


def business_datetime(timestamp):
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(BUSINESS_TIMEZONE)


def utc_midnight(local_date):
    return datetime.combine(local_date, time.min, BUSINESS_TIMEZONE).astimezone(timezone.utc).replace(tzinfo=None)


def validate_reporting_period(start, end):
    for boundary in (start, end):
        if boundary is not None and not MIN_REPORT_DATE <= boundary <= MAX_REPORT_DATE:
            raise ReportingDateError("Date is outside the supported reporting calendar.",
                                     "Отчётная дата должна быть между 01.01.2006 и 30.12.9999.")
    if start is None or end is None:
        return
    if start > end:
        raise ReportingDateError("Start date must be on or before end date.",
                                 "Начальная дата не может быть позже конечной.")
    if (end - start).days + 1 > MAX_REPORT_PERIOD_DAYS:
        raise ReportingDateError(f"Date range cannot exceed {MAX_REPORT_PERIOD_DAYS} days.",
                                 f"Период не может превышать {MAX_REPORT_PERIOD_DAYS} дней.")


def parse_reporting_period(start_value, end_value):
    dates = []
    for value, label in ((start_value, "начальную"), (end_value, "конечную")):
        if not value:
            dates.append(None)
            continue
        try:
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError
        except ValueError:
            raise ReportingDateError("Expected an ISO date.", f"Укажите корректную {label} дату.") from None
        dates.append(parsed)
    validate_reporting_period(*dates)
    return tuple(dates)


def sale_date_conditions(column, start, end):
    validate_reporting_period(start, end)
    conditions = []
    # A whole-second SQLite bound includes both legacy and ORM timestamp formats
    # at the opening instant and excludes both at the closing instant.
    if start is not None:
        conditions.append(column >= utc_midnight(start).isoformat(" ", timespec="seconds"))
    if end is not None:
        conditions.append(column < utc_midnight(end + timedelta(days=1)).isoformat(" ", timespec="seconds"))
    return conditions
