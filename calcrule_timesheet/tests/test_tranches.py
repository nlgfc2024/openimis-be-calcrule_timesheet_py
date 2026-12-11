from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase

from contribution_plan.models import PaymentPlan
from core.test_helpers import LogInHelper
from individual.models import Individual
from payroll.models import BenefitConsumption, BenefitConsumptionStatus, Payroll, PayrollBenefitConsumption
from project_social_protection.models import ProjectStatus
from project_social_protection.tests.test_helpers import create_project
from social_protection.models import Beneficiary, BeneficiaryStatus
from social_protection.tests.test_helpers import create_benefit_plan, create_individual

from calcrule_timesheet.strategies import IndividualTimesheetStrategy
from calcrule_timesheet.tests.test_helpers import create_enrollment, create_multiple_time_entries
from calcrule_timesheet.tranches import (
    TrancheConfigurationError, payment_due, plan_tranche, recorded_payments, tranche_one_last_day,
)

RATE = 50.0


def plan(tranche):
    return SimpleNamespace(code="PWP-T", json_ext={"calculation_rule": {"base_day_rate": "50", "tranche": tranche}})


def days(first, last, percent=100):
    return [{"day_number": day, "percent_complete": percent} for day in range(first, last + 1)]


class TrancheSettingsTest(SimpleTestCase):
    def test_the_plan_names_its_tranche(self):
        for value, expected in ((None, None), ("null", None), ("", None), (" ", None),
                                ("1", 1), (1, 1), ("2", 2), (2, 2)):
            with self.subTest(value=value):
                self.assertEqual(plan_tranche(plan(value)), expected)
        self.assertIsNone(plan_tranche(SimpleNamespace(code="X", json_ext=None)))

    def test_an_unknown_tranche_stops_the_run(self):
        for value in ("3", "first", 0):
            with self.subTest(value=value):
                with self.assertRaisesMessage(TrancheConfigurationError, "tranche must be 1, 2 or empty"):
                    plan_tranche(plan(value))

    def test_tranche_one_pays_the_first_half_of_the_days_rounded_down(self):
        self.assertEqual([tranche_one_last_day(n) for n in (40, 25, 2, 1)], [20, 12, 1, 0])


class TranchePaymentTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = LogInHelper().get_or_create_user_api()
        cls.benefit_plan = create_benefit_plan(cls.user.username, payload_override={'code': 'PWPTR01', 'type': 'INDIVIDUAL'})

    def enrollment(self, status=ProjectStatus.IN_PROGRESS, working_days=40, entries=()):
        project = create_project('Tranche project %s' % uuid4().hex[:6], self.benefit_plan, self.user.username,
                                 status=status, working_days=working_days)
        individual = create_individual(self.user.username, payload_override={'first_name': 'Tranche'})
        beneficiary = Beneficiary(individual=individual, benefit_plan=self.benefit_plan, status=BeneficiaryStatus.ACTIVE)
        beneficiary.save(user=self.user)
        enrollment = create_enrollment(beneficiary, project, self.user)
        create_multiple_time_entries(enrollment, list(entries), self.user.username)
        return enrollment

    def tranche_one_record(self, amount, status=BenefitConsumptionStatus.RECONCILED, last_day=20):
        return {"tranche": 1, "last_day": last_day, "amount": amount, "_status": status}

    def test_tranche_one_pays_the_first_half_while_the_project_is_in_progress(self):
        enrollment = self.enrollment(entries=days(1, 19) + days(20, 20, 50) + days(21, 25))
        amount, record = payment_due(enrollment, 1, RATE, [])
        self.assertEqual(amount, 19 * 50 + 25)
        self.assertEqual(record, {
            "enrollment_id": str(enrollment.id), "project_id": str(enrollment.project_id), "tranche": 1,
            "first_day": 1, "last_day": 20, "base_day_rate": 50.0, "amount": 975.0,
        })

    def test_while_in_progress_a_day_left_blank_counts_as_not_worked(self):
        enrollment = self.enrollment(entries=days(1, 10))
        self.assertEqual(payment_due(enrollment, 1, RATE, [])[0], 500)

    def test_an_absent_day_recorded_as_zero_counts_as_recorded(self):
        enrollment = self.enrollment(entries=days(1, 10) + days(11, 20, 0))
        self.assertEqual(payment_due(enrollment, 1, RATE, [])[0], 500)

    def test_once_completed_a_day_not_recorded_counts_as_not_worked(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 10))
        self.assertEqual(payment_due(enrollment, 1, RATE, [])[0], 500)

    def test_tranche_one_needs_a_project_in_progress_or_completed(self):
        enrollment = self.enrollment(status=ProjectStatus.PREPARATION, entries=days(1, 20))
        self.assertEqual(payment_due(enrollment, 1, RATE, []),
                         (None, "project is PREPARATION, not in progress or completed"))

    def test_an_enrollment_is_paid_once_per_tranche(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 40))
        self.assertEqual(payment_due(enrollment, 1, RATE, [self.tranche_one_record(1000)]),
                         (None, "already paid (tranche 1)"))
        tranche_two = {"tranche": 2, "_status": "ACCEPTED"}
        self.assertEqual(payment_due(enrollment, 2, RATE, [self.tranche_one_record(1000), tranche_two]),
                         (None, "already paid (tranche 2)"))

    def test_a_project_paid_in_full_is_not_paid_by_tranches_and_the_reverse(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 40))
        whole = {"tranche": None, "_status": "RECONCILED"}
        self.assertEqual(payment_due(enrollment, 1, RATE, [whole]), (None, "already paid (whole project)"))
        self.assertEqual(payment_due(enrollment, 2, RATE, [whole]), (None, "already paid (whole project)"))
        self.assertEqual(payment_due(enrollment, None, RATE, [self.tranche_one_record(1000)]),
                         (None, "already paid (tranche 1)"))

    def test_a_whole_project_plan_pays_every_day_and_records_it(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 40, 50))
        amount, record = payment_due(enrollment, None, RATE, [])
        self.assertEqual(amount, 1000)
        self.assertEqual((record["tranche"], record["first_day"], record["last_day"]), (None, 1, 40))

    def test_tranche_two_waits_for_the_project_to_complete(self):
        enrollment = self.enrollment(entries=days(1, 30))
        self.assertEqual(payment_due(enrollment, 2, RATE, [self.tranche_one_record(1000)]),
                         (None, "project is IN_PROGRESS, not completed"))

    def test_tranche_two_waits_for_tranche_one_to_be_reconciled(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 40))
        for status in (BenefitConsumptionStatus.ACCEPTED, BenefitConsumptionStatus.APPROVE_FOR_PAYMENT):
            with self.subTest(status=status):
                self.assertEqual(payment_due(enrollment, 2, RATE, [self.tranche_one_record(1000, status)]),
                                 (None, "tranche one is not reconciled yet"))

    def test_tranche_two_pays_the_rest_of_the_project(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 40))
        amount, record = payment_due(enrollment, 2, RATE, [self.tranche_one_record(1000)])
        self.assertEqual(amount, 1000)
        self.assertEqual(record, {
            "enrollment_id": str(enrollment.id), "project_id": str(enrollment.project_id), "tranche": 2,
            "first_day": 21, "last_day": 40, "base_day_rate": 50.0, "amount": 1000.0, "tranche_one_amount": 1000.0,
        })

    def test_tranche_two_settles_a_correction_to_tranche_one_days(self):
        # Tranche one paid 20 full days; two of them were corrected to 0% afterwards.
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 18) + days(19, 20, 0) + days(21, 40))
        self.assertEqual(payment_due(enrollment, 2, RATE, [self.tranche_one_record(1000)])[0], 900)

    def test_tranche_two_never_pays_a_negative_amount(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 10))
        self.assertEqual(payment_due(enrollment, 2, RATE, [self.tranche_one_record(1000)]),
                         (None, "tranche one paid 1000.00, more than the whole project earned"))

    def test_tranche_two_waits_for_an_unpaid_tranche_one(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 40))
        self.assertEqual(payment_due(enrollment, 2, RATE, []), (None, "tranche one is not paid yet"))

    def test_with_nothing_earned_in_the_first_half_tranche_two_pays_the_whole_project(self):
        enrollment = self.enrollment(status=ProjectStatus.COMPLETED, entries=days(1, 20, 0) + days(21, 40))
        amount, record = payment_due(enrollment, 2, RATE, [])
        self.assertEqual((amount, record["first_day"], record["tranche_one_amount"]), (1000, 1, 0.0))


class RecordedPaymentsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = LogInHelper().get_or_create_user_api()
        benefit_plan = create_benefit_plan(cls.user.username, payload_override={'code': 'PWPTR02', 'type': 'INDIVIDUAL'})
        cls.payment_plan = PaymentPlan(
            code="PWP-TR-02", name="PWP tranche 1", periodicity=1, calculation=uuid4(),
            benefit_plan_type=ContentType.objects.get_for_model(benefit_plan), benefit_plan_id=str(benefit_plan.id),
        )
        cls.payment_plan.save(user=cls.user)
        cls.individual = Individual(first_name="Recorded", last_name="Payments", dob="1990-01-01")
        cls.individual.save(user=cls.user)

    def benefit(self, enrollment_id, status=BenefitConsumptionStatus.ACCEPTED, deleted_payroll=False, tranche=1):
        payroll = Payroll(name="PWP payroll %s" % uuid4().hex[:6], payment_plan=self.payment_plan)
        payroll.save(user=self.user)
        benefit = BenefitConsumption(
            individual=self.individual, code=uuid4().hex[:8], amount=100, status=status,
            json_ext={"timesheet": {"enrollment_id": enrollment_id, "tranche": tranche, "amount": 100.0}},
        )
        benefit.save(user=self.user)
        PayrollBenefitConsumption(payroll=payroll, benefit=benefit).save(user=self.user)
        if deleted_payroll:
            Payroll.objects.filter(id=payroll.id).update(is_deleted=True)
        return benefit

    def test_the_recorded_payments_of_each_enrollment(self):
        first, second = str(uuid4()), str(uuid4())
        self.benefit(first, status=BenefitConsumptionStatus.RECONCILED)
        self.benefit(second, tranche=2)
        self.assertEqual(recorded_payments([first, second, uuid4()]), {
            first: [{"enrollment_id": first, "tranche": 1, "amount": 100.0, "_status": "RECONCILED"}],
            second: [{"enrollment_id": second, "tranche": 2, "amount": 100.0, "_status": "ACCEPTED"}],
        })

    def test_rejected_and_deleted_payments_do_not_count(self):
        enrollment_id = str(uuid4())
        self.benefit(enrollment_id, status=BenefitConsumptionStatus.REJECTED)
        self.benefit(enrollment_id, deleted_payroll=True)
        deleted = self.benefit(enrollment_id)
        BenefitConsumption.objects.filter(id=deleted.id).update(is_deleted=True)
        self.assertEqual(recorded_payments([enrollment_id]), {})


class TrancheCalculationTest(TestCase):
    """The rule records each payment on the benefit it creates."""

    @classmethod
    def setUpTestData(cls):
        cls.user = LogInHelper().get_or_create_user_api()
        cls.benefit_plan = create_benefit_plan(cls.user.username, payload_override={'code': 'PWPTR03', 'type': 'INDIVIDUAL'})
        cls.project = create_project('Tranche calculation', cls.benefit_plan, cls.user.username,
                                     status=ProjectStatus.IN_PROGRESS, working_days=4)
        individual = create_individual(cls.user.username, payload_override={'first_name': 'Calculated'})
        beneficiary = Beneficiary(individual=individual, benefit_plan=cls.benefit_plan, status=BeneficiaryStatus.ACTIVE)
        beneficiary.save(user=cls.user)
        cls.enrollment = create_enrollment(beneficiary, cls.project, cls.user)
        create_multiple_time_entries(cls.enrollment, days(1, 3), cls.user.username)

    def payment_plan(self, tranche):
        payment_plan = PaymentPlan(
            code="PWP-T-%s" % uuid4().hex[:4], name="PWP tranche", periodicity=1, calculation=uuid4(),
            benefit_plan_type=ContentType.objects.get_for_model(self.benefit_plan),
            benefit_plan_id=str(self.benefit_plan.id),
            json_ext={"calculation_rule": {"base_day_rate": "50", "tranche": tranche}},
        )
        payment_plan.save(user=self.user)
        return payment_plan

    def calculate(self, tranche):
        """The benefits the run creates, as given to BenefitConsumptionService.create."""
        calculation = SimpleNamespace(
            get_payment_cycle_parameters=lambda **kwargs: (
                self.user.id, None, None, SimpleNamespace(start_date="2026-12-01", end_date="2026-12-31")),
            run_convert=lambda payment_plan, **kwargs: IndividualTimesheetStrategy.convert(payment_plan, **kwargs),
        )
        with patch("calcrule_timesheet.strategies.timesheet_base_strategy.BillService") as bills, \
                patch("calcrule_timesheet.strategies.timesheet_base_strategy.BenefitConsumptionService") as benefits:
            bills.bill_create.return_value = {"success": True, "data": {"id": str(uuid4())}}
            benefits.return_value.create.return_value = {"success": False}
            self.result = IndividualTimesheetStrategy.calculate(
                calculation, self.payment_plan(tranche), payroll=SimpleNamespace(id=None))
        return [call.args[0] for call in benefits.return_value.create.call_args_list]

    def test_a_tranche_one_plan_pays_a_project_in_progress_and_records_it(self):
        [benefit] = self.calculate("1")
        self.assertEqual(benefit["amount"], 100.0)
        self.assertEqual(benefit["json_ext"]["timesheet"], {
            "enrollment_id": str(self.enrollment.id), "project_id": str(self.project.id), "tranche": 1,
            "first_day": 1, "last_day": 2, "base_day_rate": 50.0, "amount": 100.0,
        })

    def test_a_whole_project_plan_does_not_pay_a_project_in_progress(self):
        self.assertEqual(self.calculate("null"), [])

    def test_the_run_reports_who_it_left_out_and_why(self):
        idle = create_enrollment(self.enrollment.beneficiary, create_project(
            'Nothing logged', self.benefit_plan, self.user.username, status=ProjectStatus.IN_PROGRESS,
            working_days=4), self.user)
        paid = {str(self.enrollment.id): [{"enrollment_id": str(self.enrollment.id), "tranche": 1, "amount": 100.0,
                                           "_status": "ACCEPTED"}]}
        with patch("calcrule_timesheet.strategies.timesheet_base_strategy.recorded_payments", return_value=paid):
            self.assertEqual(self.calculate("1"), [])
        name = " ".join([self.enrollment.beneficiary.individual.first_name,
                         self.enrollment.beneficiary.individual.last_name])
        self.assertEqual(sorted(self.result["left_out"], key=lambda item: item["project"]), [
            {"enrollment_id": str(idle.id), "beneficiary": name, "project": "Nothing logged",
             "reason": "no time logged, nothing earned"},
            {"enrollment_id": str(self.enrollment.id), "beneficiary": name, "project": "Tranche calculation",
             "reason": "already paid (tranche 1)"},
        ])

    def test_a_run_that_pays_everyone_leaves_nobody_out(self):
        self.calculate("1")
        self.assertEqual(self.result["left_out"], [])

    def test_an_invalid_tranche_stops_the_run(self):
        with self.assertRaises(TrancheConfigurationError):
            self.calculate("3")
