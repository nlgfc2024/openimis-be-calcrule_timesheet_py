CLASS_RULE_PARAM_VALIDATION = [
    {
        "class": "PaymentPlan",
        "parameters": [
            {
                "type": "number",
                "name": "base_day_rate",
                "label": {
                    "en": "Base Day Rate",
                    "fr": "Taux de base journalier"
                },
                "rights": {
                    "read": "157101",
                    "write": "157102",
                    "update": "157103",
                    "replace": "157206"
                },
                "relevance": "True",
                "condition": "INPUT>=0",
                "default": "0"
            },
            {
                # Empty: each completed project is paid in one payment. See tranches.py.
                "type": "select",
                "name": "tranche",
                "label": {
                    "en": "Tranche",
                    "fr": "Tranche"
                },
                "rights": {
                    "read": "157101",
                    "write": "157102",
                    "update": "157103",
                    "replace": "157206"
                },
                "relevance": "True",
                "optionSet": [
                    {"value": "null", "label": {"en": "Whole project", "fr": "Projet entier"}},
                    {"value": "1", "label": {"en": "Tranche 1 (first half of the days)",
                                             "fr": "Tranche 1 (première moitié des jours)"}},
                    {"value": "2", "label": {"en": "Tranche 2 (the rest)", "fr": "Tranche 2 (le reste)"}}
                ],
                "default": "null"
            }
        ]
    }
]

FROM_TO = None

DESCRIPTION_TIMESHEET_CALCULATION = (
    "Calculation rule for timesheet-based payments. "
    "Calculates payment based on base day rate multiplied by percentage of time worked/attended "
    "each day (from ProjectTimeEntry records), summed across all working days."
)
