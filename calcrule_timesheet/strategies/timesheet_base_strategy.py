import logging

from django.db import transaction

from calcrule_timesheet.apps import CalcruleTimesheetConfig
from core.models import User
from core.signals import register_service_signal
from invoice.models import Bill
from invoice.services import BillService
from social_protection.models import BeneficiaryStatus
from project_social_protection.models import ProjectStatus
from payroll.services import BenefitConsumptionService, PayrollService

from calcrule_timesheet.strategies.timesheet_strategy_interface import TimesheetStrategyInterface
from calcrule_timesheet.tranches import (
    BENEFIT_RECORD_KEY, TRANCHE_ONE, payment_due, plan_tranche, recorded_payments, whole_project_earnings,
)


logger = logging.getLogger(__name__)

# Why an enrollment that computes to nothing is not paid (skip_zero_amount_benefits).
NOTHING_EARNED = "no time logged, nothing earned"

# Project.project_type of a training session. Training attendance is paid by the
# attendance-grant rule, never by this timesheet rule.
TRAINING_PROJECT_TYPE = "TRAINING"


class BaseTimesheetStrategy(TimesheetStrategyInterface):

    @classmethod
    def check_calculation(cls, calculation, payment_plan):
        return calculation.uuid == str(payment_plan.calculation)

    @classmethod
    def _resolve_enrollments(cls, payment_plan, **kwargs):
        """
        Work out which project enrollments this run should pay.

        `enrollments_queryset` is an explicit override (tests, direct callers) and wins.
        Otherwise start from every enrollment on a COMPLETED project of this benefit plan
        (also IN_PROGRESS for a tranche-one plan) and narrow it by `beneficiaries_queryset` - the kwarg PayrollService actually sends,
        carrying the payroll's filter criteria (project_ids / location_ids / advanced
        criteria) and its ACTIVE-beneficiary restriction. Without that narrowing a payroll
        scoped to one project pays the whole phase.

        Enrollments on TRAINING projects are always left out, including from an explicit
        override, so training attendance never becomes a timesheet payment.
        """
        enrollments = kwargs.get('enrollments_queryset', None)
        # `is not None`, not truthiness: evaluating an empty queryset must stay empty
        # rather than silently falling back to "everyone".
        if enrollments is not None:
            return cls._exclude_training_sessions(enrollments)

        statuses = [ProjectStatus.COMPLETED]
        if plan_tranche(payment_plan) == TRANCHE_ONE:
            statuses.append(ProjectStatus.IN_PROGRESS)
        enrollments = cls._exclude_training_sessions(cls.ENROLLMENT_OBJECT.objects.filter(
            project__benefit_plan=payment_plan.benefit_plan,
            project__status__in=statuses,
            is_deleted=False,
        )).select_related('project', cls.BENEFICIARY_FIELD)

        beneficiaries = kwargs.get('beneficiaries_queryset', None)
        if beneficiaries is None:
            return enrollments

        # PayrollService._select_beneficiary_based_on_criteria always builds a
        # social_protection.Beneficiary queryset, even for a GROUP benefit plan, so it can
        # be the wrong model for this strategy's enrollment FK. Filtering on a mismatched
        # model would quietly pay nobody; keep the unnarrowed set and say so instead.
        if getattr(beneficiaries, 'model', None) is not cls.BENEFICIARY_OBJECT:
            logger.warning(
                "%s: ignoring beneficiaries_queryset of %s, expected %s - "
                "payroll filter criteria will not be applied.",
                cls.__name__,
                getattr(beneficiaries, 'model', type(beneficiaries)).__name__,
                cls.BENEFICIARY_OBJECT.__name__,
            )
            return enrollments

        return enrollments.filter(**{f"{cls.BENEFICIARY_FIELD}__in": beneficiaries})

    @staticmethod
    def _exclude_training_sessions(enrollments):
        # Project.project_type only exists once the project module's training support
        # is migrated; before that every project is a WORK project, so filtering on it
        # would fail the whole payroll instead of excluding nothing.
        if not BaseTimesheetStrategy._projects_have_a_type(enrollments.model):
            return enrollments
        return enrollments.exclude(project__project_type=TRAINING_PROJECT_TYPE)

    @staticmethod
    def _projects_have_a_type(enrollment_model):
        project_model = enrollment_model._meta.get_field('project').related_model
        return any(field.name == 'project_type' for field in project_model._meta.get_fields())

    @classmethod
    def calculate(cls, calculation, payment_plan, **kwargs):
        payroll = kwargs.get('payroll', None)
        # An invalid tranche stops the run before anyone is paid.
        tranche = plan_tranche(payment_plan)
        enrollments = list(cls._resolve_enrollments(payment_plan, **kwargs))
        records = recorded_payments([enrollment.id for enrollment in enrollments])

        payment_plan_parameters = payment_plan.json_ext
        user_id, start_date, end_date, payment_cycle = \
            calculation.get_payment_cycle_parameters(**kwargs)
        user = User.objects.filter(id=user_id).first()

        base_day_rate = float(payment_plan_parameters['calculation_rule']['base_day_rate'])
        skip_zero = CalcruleTimesheetConfig.skip_zero_amount_benefits
        left_out = []

        for enrollment in enrollments:
            calculated_payment, record = payment_due(
                enrollment, tranche, base_day_rate, records.get(str(enrollment.id), [])
            )
            if calculated_payment is None:
                logger.info(
                    "%s: enrollment %s (project %s) not paid by payment plan %s: %s.",
                    cls.__name__, enrollment.id, enrollment.project_id, payment_plan.code, record,
                )
                left_out.append(cls._left_out(enrollment, record))
                continue

            # Enrolment is not attendance: someone enrolled on a completed project who
            # logged no time earns nothing. Billing them anyway inflates the participant
            # count on the wage sheet and puts zero-value instructions in the PSP file.
            if skip_zero and calculated_payment <= 0:
                left_out.append(cls._left_out(enrollment, NOTHING_EARNED))
                continue

            beneficiary = getattr(enrollment, cls.BENEFICIARY_FIELD)
            additional_params = {
                f"{cls.BENEFICIARY_TYPE}": beneficiary,
                "enrollment": enrollment,
                "amount": calculated_payment,
                "record": record,
                "user": user,
                "end_date": end_date,
                "payment_cycle": payment_cycle,
                "payroll": payroll,
            }
            calculation.run_convert(
                payment_plan,
                **additional_params
            )

        nothing_earned = sum(1 for item in left_out if item["reason"] == NOTHING_EARNED)
        if nothing_earned:
            logger.info(
                "%s: skipped %s enrollment(s) with no time logged (zero amount).",
                cls.__name__, nothing_earned,
            )
        # The payroll stores left_out, so officers see who was not paid and why.
        return {
            "message": "Calculation and transformation into bills completed successfully.",
            "left_out": left_out,
        }

    @classmethod
    def _left_out(cls, enrollment, reason):
        return {
            "enrollment_id": str(enrollment.id),
            "beneficiary": cls._beneficiary_label(getattr(enrollment, cls.BENEFICIARY_FIELD)),
            "project": enrollment.project.name,
            "reason": reason,
        }

    @classmethod
    def _beneficiary_label(cls, beneficiary):
        raise NotImplementedError()

    @classmethod
    def _calculate_timesheet_payment(cls, enrollment, base_day_rate):
        return whole_project_earnings(enrollment, base_day_rate)

    @classmethod
    def convert(cls, payment_plan, **kwargs):
        entity = kwargs.get('entity', None)
        amount = kwargs.get('amount', None)
        payroll = kwargs.get('payroll', None)
        end_date = kwargs.get('end_date', None)
        converter = kwargs.get('converter')
        converter_item = kwargs.get('converter_item')
        converter_benefit = kwargs.get('converter_benefit')
        payment_cycle = kwargs.get('payment_cycle')
        record = kwargs.get('record')
        convert_results = cls._convert_entity_to_bill(
            converter, converter_item, payment_plan, entity, amount, end_date, payment_cycle
        )
        convert_results['user'] = kwargs.get('user', None)
        convert_results_benefit = cls._convert_entity_to_benefit(
            converter_benefit, payment_plan, entity, amount, payment_cycle, record
        )
        user = convert_results['user']
        cls.create_and_save_business_entities(
            convert_results,
            convert_results_benefit,
            payroll.id,
            user
        )

    @classmethod
    def create_and_save_business_entities(
            cls, convert_results, convert_results_benefit, payroll_id, user, bill_status=None
    ):
        if bill_status is not None:
            convert_results['bill_data']['status'] = bill_status
        result_bill_creation = BillService.bill_create(convert_results=convert_results)
        if result_bill_creation["success"]:
            bill_id = result_bill_creation['data']['id']
            benefit_service = BenefitConsumptionService(user)
            benefit_result = benefit_service.create(convert_results_benefit['benefit_data'])
            if benefit_result["success"]:
                bill_queryset = Bill.objects.filter(id__in=[bill_id])
                benefit_id = benefit_result['data']['id']
                benefit_service.create_or_update_benefit_attachment(bill_queryset, benefit_id)
                if payroll_id:
                    payroll_service = PayrollService(user=user)
                    payroll_service.attach_benefit_to_payroll(payroll_id, benefit_id)
        return result_bill_creation

    @classmethod
    def _convert_entity_to_bill(
        cls, converter, converter_item, payment_plan, entity, amount, end_date, payment_cycle
    ):
        bill = converter.to_bill_obj(
            payment_plan, entity, amount, end_date, payment_cycle
        )
        bill_line_items = [
            converter_item.to_bill_item_obj(payment_plan, entity, amount)
        ]
        return {
            'bill_data': bill,
            'bill_data_line': bill_line_items,
            'type_conversion': 'beneficiary - bill'
        }

    @classmethod
    def _convert_entity_to_benefit(
            cls, converter_benefit, payment_plan, entity, amount, payment_cycle, record=None
    ):
        benefit = converter_benefit.to_benefit_obj(entity, amount, payment_plan, payment_cycle)
        if record is not None:
            # What was paid, so later plans know what the enrollment can still be paid.
            benefit["json_ext"] = {**(benefit.get("json_ext") or {}), BENEFIT_RECORD_KEY: record}
        return {
            'benefit_data': benefit,
            'type_conversion': 'beneficiary - benefit'
        }
