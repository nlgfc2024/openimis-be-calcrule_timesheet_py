from social_protection.models import GroupBeneficiary
from project_social_protection.models import GroupBeneficiaryProjectEnrollment

from calcrule_timesheet.converters import (
    GroupToBillConverter,
    GroupToBillItemConverter,
    GroupToBenefitConverter
)
from calcrule_timesheet.strategies.timesheet_base_strategy import BaseTimesheetStrategy


class GroupTimesheetStrategy(BaseTimesheetStrategy):
    TYPE = "GROUP"
    BENEFICIARY_OBJECT = GroupBeneficiary
    ENROLLMENT_OBJECT = GroupBeneficiaryProjectEnrollment
    BENEFICIARY_TYPE = "group"
    BENEFICIARY_FIELD = "group_beneficiary"

    @classmethod
    def _beneficiary_label(cls, beneficiary):
        return beneficiary.group.code

    @classmethod
    def convert(cls, payment_plan, **kwargs):
        group = kwargs.get('group', None)
        additional_parameters = {
            "entity": group,
            "converter": GroupToBillConverter,
            "converter_item": GroupToBillItemConverter,
            "converter_benefit": GroupToBenefitConverter,
            **kwargs
        }
        return super().convert(payment_plan, **additional_parameters)
