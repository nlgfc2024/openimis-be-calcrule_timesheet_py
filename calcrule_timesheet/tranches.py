"""Paying a work project in two tranches.

A payment plan without a ``tranche`` pays each completed project in one payment, as
before. A plan with ``tranche`` 1 pays the first half of a project's working days, while
the project is still in progress; a plan with ``tranche`` 2 pays the rest once the project
is completed and tranche one is reconciled.

Every benefit this rule creates records what it paid under
``BenefitConsumption.json_ext["timesheet"]``: the enrollment, the tranche (``None`` for a
whole project) and the days and amount paid. Those records decide what an enrollment can
still be paid.
"""
from decimal import ROUND_HALF_UP, Decimal

from project_social_protection.models import ProjectStatus

BENEFIT_RECORD_KEY = "timesheet"
TRANCHE_ONE = 1
TRANCHE_TWO = 2
# Tranche one's share of a project's working days, rounded down: 40 days pay 20 + 20.
TRANCHE_ONE_SHARE_OF_DAYS = 50
# The Payment Plan form's empty choice.
NO_CHOICE = "null"

CENT = Decimal("0.01")


class TrancheConfigurationError(ValueError):
    """The payment plan's tranche settings are invalid: the whole run stops."""


def plan_tranche(payment_plan):
    """The tranche the plan pays (1 or 2), or None for a whole project."""
    parameters = (getattr(payment_plan, "json_ext", None) or {}).get("calculation_rule") or {}
    value = parameters.get("tranche")
    if value is None or (isinstance(value, str) and value.strip() in ("", NO_CHOICE)):
        return None
    if str(value).strip() in ("1", "2"):
        return int(str(value).strip())
    raise TrancheConfigurationError(
        "Payment plan %s: tranche must be 1, 2 or empty (whole project), got %r." % (payment_plan.code, value))


def tranche_one_last_day(working_days):
    """The last working day tranche one pays."""
    return working_days * TRANCHE_ONE_SHARE_OF_DAYS // 100


def recorded_payments(enrollment_ids):
    """{enrollment ID: [record]} of the payments this rule recorded for the enrollments,
    leaving out rejected or deleted benefits and benefits of a deleted payroll. Each
    record is the benefit's ``timesheet`` block with its status as ``_status``."""
    from payroll.models import BenefitConsumption, BenefitConsumptionStatus

    enrollment_ids = [str(enrollment_id) for enrollment_id in enrollment_ids]
    if not enrollment_ids:
        return {}
    benefits = BenefitConsumption.objects.filter(
        is_deleted=False,
        payrollbenefitconsumption__is_deleted=False,
        payrollbenefitconsumption__payroll__is_deleted=False,
        **{"json_ext__%s__enrollment_id__in" % BENEFIT_RECORD_KEY: enrollment_ids},
    ).exclude(status=BenefitConsumptionStatus.REJECTED)
    records = {}
    for benefit_id, json_ext, status in benefits.values_list("id", "json_ext", "status").distinct():
        record = (json_ext or {}).get(BENEFIT_RECORD_KEY)
        if isinstance(record, dict):
            records.setdefault(str(record.get("enrollment_id")), []).append({**record, "_status": status})
    return records


def payment_due(enrollment, tranche, base_day_rate, records):
    """What the plan pays the enrollment: ``(amount, record)``, or ``(None, reason)`` when
    the enrollment is not paid by this plan now.

    ``records`` are the enrollment's recorded payments (recorded_payments). The amount
    may be zero; the caller decides whether a zero payment is made.
    """
    project = enrollment.project
    entries = _entries(enrollment)
    rate = Decimal(str(base_day_rate))

    if tranche is None:
        if records:
            return None, "already paid (%s)" % _describe(records)
        return _pay(enrollment, None, 1, project.working_days, rate, _earned(entries, rate, 1, project.working_days))

    split = tranche_one_last_day(project.working_days)
    if tranche == TRANCHE_ONE:
        if project.status not in (ProjectStatus.IN_PROGRESS, ProjectStatus.COMPLETED):
            return None, "project is %s, not in progress or completed" % project.status
        if records:
            return None, "already paid (%s)" % _describe(records)
        if project.status == ProjectStatus.IN_PROGRESS:
            missing = [day for day in range(1, split + 1) if day not in entries]
            if missing:
                return None, "days %s of 1-%s not recorded yet" % (_days(missing), split)
        return _pay(enrollment, TRANCHE_ONE, 1, split, rate, _earned(entries, rate, 1, split))

    if project.status != ProjectStatus.COMPLETED:
        return None, "project is %s, not completed" % project.status
    later = [record for record in records if record.get("tranche") != TRANCHE_ONE]
    if later:
        return None, "already paid (%s)" % _describe(later)
    tranche_one = [record for record in records if record.get("tranche") == TRANCHE_ONE]
    if tranche_one:
        unreconciled = [record for record in tranche_one if record.get("_status") != "RECONCILED"]
        if unreconciled:
            return None, "tranche one is not reconciled yet"
        paid = sum((_cents(record.get("amount")) for record in tranche_one), Decimal("0.00"))
        first_day = max(int(record.get("last_day") or 0) for record in tranche_one) + 1
    else:
        # Tranche one is paid only when the first days earned something; with nothing
        # earned there, the whole project is paid now.
        if _earned(entries, rate, 1, split) > 0:
            return None, "tranche one is not paid yet"
        paid, first_day = Decimal("0.00"), 1
    # The rest of what the whole project earned, so a late correction to tranche one's
    # days is paid (or recovered) now.
    amount = _earned(entries, rate, 1, project.working_days) - paid
    if amount < 0:
        return None, "tranche one paid %s, more than the whole project earned" % paid
    due, record = _pay(enrollment, TRANCHE_TWO, first_day, project.working_days, rate, amount)
    record["tranche_one_amount"] = float(paid)
    return due, record


def whole_project_earnings(enrollment, base_day_rate):
    """What the enrollment earned over all its recorded days, to the cent."""
    return float(_cents(_earned(_entries(enrollment), Decimal(str(base_day_rate)), 1, None)))


def _entries(enrollment):
    """{day number: percent complete} of the enrollment's recorded days."""
    return {
        entry.day_number: entry.percent_complete
        for entry in enrollment.time_entries.filter(is_deleted=False)
    }


def _pay(enrollment, tranche, first_day, last_day, rate, amount):
    amount = _cents(amount)
    return float(amount), {
        "enrollment_id": str(enrollment.id),
        "project_id": str(enrollment.project_id),
        "tranche": tranche,
        "first_day": first_day,
        "last_day": last_day,
        "base_day_rate": float(rate),
        "amount": float(amount),
    }


def _earned(entries, rate, first_day, last_day):
    """Day rate x percent complete, summed over the recorded days first_day..last_day
    (no upper bound when last_day is None)."""
    return sum(
        (Decimal(percent) / 100 * rate for day, percent in entries.items()
         if day >= first_day and (last_day is None or day <= last_day)),
        Decimal("0"),
    )


def _cents(value):
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _describe(records):
    names = sorted({"whole project" if record.get("tranche") is None else "tranche %s" % record.get("tranche")
                    for record in records})
    return ", ".join(names)


def _days(days):
    shown = ", ".join(str(day) for day in days[:5])
    return shown + (" and %s more" % (len(days) - 5) if len(days) > 5 else "")
