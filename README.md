# openIMIS Backend calcrule_timesheet reference module
# description
This calculation rule calculates payment amounts based on time worked/attendance tracking. It computes payments by multiplying a base day rate by the percentage of time worked/attended each day (from ProjectTimeEntry records) and summing across all working days for each project under a benefit plan.

Only COMPLETED projects of the payment plan's benefit plan are paid, unless the plan
pays a tranche (below). Training sessions
(projects whose `project_type` is `TRAINING`) are always skipped: training attendance
never becomes a timesheet Bill or BenefitConsumption. It is paid by the attendance-grant
calculation rule instead. WORK projects are paid as described above.

# payment tranches

A payment plan's `tranche` parameter (Payment Plan form, stored under
`PaymentPlan.json_ext.calculation_rule`) splits each work project into two payments.
Make one payment plan per tranche and choose that plan when creating the payroll.

| `tranche` | Pays |
|---|---|
| empty (`null`, the default) | The whole project once it is COMPLETED, as before. |
| `1` | Days 1 to half of `working_days` (rounded down: 40 days pay 20), at the plan's `base_day_rate`. The project may still be IN_PROGRESS. A day left blank counts as not worked; a day ticked after tranche one is paid is settled by tranche two. |
| `2` | The rest, once the project is COMPLETED and the enrollment's tranche-one benefit is RECONCILED: everything the project earned at the plan's `base_day_rate`, less what tranche one paid. A correction to tranche one's days made after it was paid is therefore settled here. If the first half earned nothing, there is no tranche-one payment to wait for, and tranche two pays the whole project. |

Each enrollment is paid once per tranche, and a project paid in full is not paid again
by either tranche (and the reverse). Payments already made before this rule recorded
them carry no record and are not counted. A benefit that was rejected, deleted, or is
in a deleted payroll does not count as paid. Both tranche plans should use the same
`base_day_rate`.

An enrollment a plan cannot pay yet is skipped and logged with the reason, for example
`project is PREPARATION, not in progress or completed` or `tranche one is not reconciled yet`. An
invalid `tranche` stops the payroll.

# left-out enrollments

The calculation returns the enrollments it did not pay, so the payroll can show them
(`openimis-be-payroll` stores them on the payroll):

```json
{
  "message": "Calculation and transformation into bills completed successfully.",
  "left_out": [
    {"enrollment_id": "…", "beneficiary": "Jane Banda", "project": "Road A", "reason": "tranche one is not reconciled yet"}
  ]
}
```

`beneficiary` is the person's name, or the household code for a GROUP programme. Besides
the tranche reasons above, an enrollment that earned nothing is left out with
`no time logged, nothing earned` while `skip_zero_amount_benefits` is on.

Every benefit records what it paid under `BenefitConsumption.json_ext.timesheet`, which
reconciliation keeps:

```json
{
  "timesheet": {
    "enrollment_id": "…", "project_id": "…", "tranche": 1,
    "first_day": 1, "last_day": 20, "base_day_rate": 50.0, "amount": 950.0
  }
}
```

`tranche` is `null` for a whole project; a tranche-two record adds `tranche_one_amount`.

For a GROUP programme, payroll selects households on a project IN_PROGRESS only for a
tranche-one plan (`openimis-be-payroll`).
