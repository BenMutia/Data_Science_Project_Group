"""Tests for the member portal, contributions, screenshot payments and the workbook import."""
import os
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import mail
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from . import calc, payments, treasury
from .approval import approve_application
from .models import Client, Contribution, Loan, LoanApplication, LoanSettings, Payment
from .portal import greeting
from .tests import TEST_MEDIA, Base

D = Decimal
User = get_user_model()
PRIVATE = TEST_MEDIA + "-private"
os.makedirs(PRIVATE, exist_ok=True)
SMS = "UCF1AB2CDE Confirmed. Ksh{amount} sent to SALORE ALLIANCE 0712345678 on {d} at 10:59 AM. New M-PESA balance"


def png(color=(255, 255, 255)):
    buf = BytesIO()
    Image.new("RGB", (40, 40), color).save(buf, "PNG")
    return buf.getvalue()


def upload(color=(255, 255, 255), name="shot.png"):
    return SimpleUploadedFile(name, png(color), content_type="image/png")


class Members(Base):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.staff = User.objects.create_user("boss", password="pw-12345-boss", is_staff=True, is_superuser=True)
        # most tests use the flat maximum; LimitTests covers the "2 x contributions" rule
        LoanSettings.objects.update_or_create(pk=1, defaults={"borrowing_multiple": 0})

    def member(self, name="Ben Mutia", with_login=True, member=True):
        c = Client.objects.create(name=name, is_member=member, id_number=f"{abs(hash(name)) % 10**8:08d}",
                                  phone="0711000111")
        if with_login:
            c.user = User.objects.create_user(c.id_number, password="pw-12345-mem")
            c.save()
        return c

    def months(self, client, paid=(), n=3, amount=1000, back=2):
        """n monthly contributions, the first `back` months ago; `paid` = indexes already paid in full."""
        out = []
        for i in range(n):
            due = calc.add_months(self.today.replace(day=10), i - back)
            out.append(Contribution.objects.create(
                client=client, due_date=due, amount_due=D(amount),
                amount_paid=D(amount) if i in paid else D(0)))
        return out

    def login(self, client):
        self.client.force_login(client.user)


class RateTests(Members):
    def test_reduced_rate_applies_to_new_loans_only(self):
        s = LoanSettings.load()
        s.reduced_rate_from, s.reduced_rate_percent, s.reduced_rate_months = date(2025, 12, 23), D("7.5"), 3
        s.save()
        calc.clear_policy_cache()
        p = calc.get_policy()
        self.assertEqual(p.percent_for(1, date(2026, 1, 5)), D("7.5"))
        self.assertEqual(p.percent_for(3, date(2026, 1, 5)), D("22.5"))
        self.assertEqual(p.percent_for(4, date(2026, 1, 5)), D("32.5"))     # 3 x 7.5 + 1 x 10
        self.assertEqual(p.percent_for(5, date(2026, 1, 5)), D("42.5"))
        self.assertEqual(p.percent_for(4, date(2025, 12, 22)), D("40"))     # older loans stay at 10% a month

    def test_overrides_win_over_the_reduced_rate(self):
        s = LoanSettings.load()
        s.reduced_rate_from = date(2025, 12, 23)
        s.save()
        s.overrides.create(month=2, cumulative_percent=D("15"))
        calc.clear_policy_cache()
        self.assertEqual(calc.get_policy().percent_for(2, date(2026, 2, 1)), D("15"))

    def test_row_uses_the_borrow_date(self):
        s = LoanSettings.load()
        s.reduced_rate_from = date(2025, 12, 23)
        s.save()
        calc.clear_policy_cache()
        l = self.loan(amount=15000, borrowed=date(2026, 9, 2))
        r = self.row(l, date(2026, 12, 15))
        self.assertEqual((r.months, r.percent, r.payment_expected), (4, D("32.5"), D("19875.00")))


class GreetingTests(Members):
    def test_greeting_by_hour(self):
        from datetime import datetime
        for hour, word in [(0, "morning"), (11, "morning"), (12, "afternoon"), (16, "afternoon"),
                           (17, "evening"), (23, "evening")]:
            self.assertEqual(greeting(datetime(2026, 1, 1, hour)), f"Good {word}")

    def test_home_greets_the_member_by_first_name(self):
        c = self.member("BEN MUTIA")
        self.login(c)
        r = self.client.get(reverse("portal_home"))
        self.assertContains(r, ", Ben")
        self.assertContains(r, "data-greet")


class ParseTests(Members):
    def test_parse_typical_message(self):
        p = payments.parse_mpesa(SMS.format(amount="1,500.00", d="15/12/26"))
        self.assertEqual((p["code"], p["amount"], p["date"]), ("UCF1AB2CDE", D("1500.00"), date(2026, 12, 15)))

    def test_balance_and_cost_are_not_mistaken_for_the_amount(self):
        t = "QJK9X2LMNP Confirmed. Ksh500.00 paid to X on 3/1/2026. New M-PESA balance is Ksh9,999.00. Transaction cost, Ksh7.00"
        self.assertEqual(payments.parse_mpesa(t)["amount"], D("500.00"))

    def test_garbage(self):
        p = payments.parse_mpesa("hello world")
        self.assertEqual((p["code"], p["amount"], p["date"], p["looks_like_mpesa"]), ("", None, None, False))


class AssessTests(Members):
    def test_loan_full_partial_over(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000, borrowed=self.today)       # owes 1,100 in month 1
        self.assertEqual(payments.assess(c, "loan", D(1100), l).outcome, "exact")
        a = payments.assess(c, "loan", D(1500), l)
        self.assertEqual((a.outcome, a.excess), ("overpayment", D("400.00")))
        a = payments.assess(c, "loan", D(400), l)
        self.assertEqual((a.outcome, a.after), ("partial", D("700.00")))

    def test_partial_then_remaining(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000, partial=300)
        self.assertEqual(payments.assess(c, "loan", D(800), l).outcome, "exact")

    def test_contribution_outcomes(self):
        c = self.member()
        self.months(c, paid=(), n=3, back=2)          # two months overdue + this month => 3,000 due now
        self.assertEqual(payments.assess(c, "contribution", D(3000)).outcome, "exact")
        self.assertEqual(payments.assess(c, "contribution", D(1000)).outcome, "partial")
        self.assertEqual(payments.assess(c, "contribution", D(3500)).outcome, "overpayment")


class PostingTests(Members):
    def pending(self, client, kind="loan", loan=None, amount=1100, code="UCF1AB2CDE"):
        p = Payment(client=client, kind=kind, loan=loan, amount=D(amount), mpesa_code=code, paid_at=self.today,
                    status=Payment.PENDING, screenshot="payments/x.png")
        p.save()
        return p

    def test_full_payment_clears_the_loan(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        out = payments.approve_payment(self.pending(c, loan=l), self.staff)
        l.refresh_from_db()
        self.assertEqual(l.final_payment_date, self.today)
        self.assertEqual(l.row.status, calc.PAID)
        self.assertIn("cleared", out[0])

    def test_partial_payment_accumulates(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        payments.approve_payment(self.pending(c, loan=l, amount=300, code="AAA1111111"), self.staff)
        payments.approve_payment(self.pending(c, loan=l, amount=200, code="BBB2222222"), self.staff)
        l.refresh_from_db()
        self.assertEqual(l.partial_payment, D("500.00"))
        self.assertIsNone(l.final_payment_date)
        self.assertEqual(l.row.balance, D("600.00"))
        payments.approve_payment(self.pending(c, loan=l, amount=600, code="CCC3333333"), self.staff)
        self.assertEqual(Loan.objects.get(pk=l.pk).row.status, calc.PAID)

    def test_overpayment_flows_to_contributions(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        cs = self.months(c, n=2, back=1)
        p = self.pending(c, loan=l, amount=2100)                      # 1,100 loan + 1,000 extra
        payments.approve_payment(p, self.staff, apply_excess=True)
        cs[0].refresh_from_db()
        p.refresh_from_db()
        self.assertEqual(cs[0].amount_paid, D("1000.00"))
        self.assertEqual((p.outcome, p.excess), ("overpayment", D("0")))

    def test_overpayment_can_be_kept_as_credit(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        cs = self.months(c, n=2, back=1)
        p = self.pending(c, loan=l, amount=2100)
        payments.approve_payment(p, self.staff, apply_excess=False)
        cs[0].refresh_from_db()
        p.refresh_from_db()
        self.assertEqual(cs[0].amount_paid, D("0"))
        self.assertEqual(p.excess, D("1000.00"))

    def test_contribution_payment_fills_oldest_months_first(self):
        c = self.member()
        cs = self.months(c, n=3, back=2)
        p = self.pending(c, kind="contribution", amount=1500)
        payments.approve_payment(p, self.staff)
        for x in cs:
            x.refresh_from_db()
        self.assertEqual([x.amount_paid for x in cs], [D("1000.00"), D("500.00"), D("0")])
        self.assertEqual(cs[0].reference, "UCF1AB2CDE")

    def test_cannot_approve_twice(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        p = self.pending(c, loan=l)
        payments.approve_payment(p, self.staff)
        with self.assertRaises(payments.PostingError):
            payments.approve_payment(p, self.staff)

    def test_same_code_cannot_be_live_twice(self):
        from django.db import IntegrityError, transaction
        c = self.member()
        self.pending(c, code="DUP1111111")
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.pending(c, code="DUP1111111")

    def test_rejected_code_can_be_resubmitted(self):
        c = self.member()
        p = self.pending(c, code="REJ1111111")
        payments.reject_payment(p, self.staff, "blurry")
        self.pending(c, code="REJ1111111")          # allowed again


@override_settings(PRIVATE_ROOT=PRIVATE, STORAGES={
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class FlowTests(Members):
    def setUp(self):
        super().setUp()
        self.c = self.member()
        self.l = self.loan(name=self.c.name, amount=1000, borrowed=self.today)
        self.months(self.c, n=2, back=1)
        self.login(self.c)
        text = SMS.format(amount="1,100.00", d=self.today.strftime("%d/%m/%y"))
        patcher = mock.patch("loans.payments.run_ocr", return_value=(text, "test"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def submit(self, color=(255, 255, 255), kind="loan", **data):
        r = self.client.post(reverse("portal_pay"), {"kind": kind, "loan": self.l.pk,
                                                     "screenshot": upload(color)})
        self.assertEqual(r.status_code, 302, getattr(r, "content", b"")[:300])
        pk = int(r["Location"].split("/")[-3])
        fields = {"mpesa_code": "UCF1AB2CDE", "amount": "1100", "paid_at": self.today.isoformat(),
                  "kind": kind, "loan": self.l.pk, "action": "submit"}
        fields.update(data)
        return pk, self.client.post(reverse("payment_confirm", args=[pk]), fields)

    def test_upload_reads_the_screenshot_and_prefills(self):
        r = self.client.post(reverse("portal_pay"), {"kind": "loan", "loan": self.l.pk, "screenshot": upload()},
                             follow=True)
        self.assertContains(r, 'value="UCF1AB2CDE"')
        self.assertContains(r, "1100.00")
        self.assertContains(r, "Full payment")

    def test_submit_creates_a_pending_task_and_posts_nothing(self):
        pk, r = self.submit()
        self.assertRedirects(r, reverse("payment_detail", args=[pk]))
        p = Payment.objects.get(pk=pk)
        self.assertEqual((p.status, p.outcome), (Payment.PENDING, "exact"))
        self.l.refresh_from_db()
        self.assertIsNone(self.l.final_payment_date)                    # nothing posted yet

    def test_staff_approval_posts_it(self):
        pk, _ = self.submit()
        self.client.force_login(self.staff)
        r = self.client.post(reverse("staff_payment_decide", args=[pk]), {"decision": "approve"}, follow=True)
        self.assertEqual(r.status_code, 200)
        self.l.refresh_from_db()
        self.assertEqual(self.l.row.status, calc.PAID)
        self.assertEqual(Payment.objects.get(pk=pk).status, Payment.APPROVED)

    def test_reject_needs_a_reason(self):
        pk, _ = self.submit()
        self.client.force_login(self.staff)
        self.client.post(reverse("staff_payment_decide", args=[pk]), {"decision": "reject"})
        self.assertEqual(Payment.objects.get(pk=pk).status, Payment.PENDING)
        self.client.post(reverse("staff_payment_decide", args=[pk]), {"decision": "reject", "note": "Wrong code"})
        self.assertEqual(Payment.objects.get(pk=pk).status, Payment.REJECTED)

    def test_same_code_twice_is_refused(self):
        self.submit()
        pk2, r = self.submit(color=(250, 250, 250))
        self.assertContains(r, "already been submitted")
        self.assertEqual(Payment.objects.get(pk=pk2).status, Payment.DRAFT)

    def test_same_picture_twice_is_refused(self):
        self.submit()
        r = self.client.post(reverse("portal_pay"), {"kind": "loan", "loan": self.l.pk, "screenshot": upload()})
        self.assertContains(r, "already been submitted")

    def test_mismatch_is_flagged_for_staff(self):
        pk, _ = self.submit(amount="900")
        self.assertIn("differs", Payment.objects.get(pk=pk).flags)

    def test_future_date_and_bad_code_are_rejected(self):
        pk, r = self.submit(paid_at=(self.today + timedelta(days=2)).isoformat(), mpesa_code="12")
        self.assertContains(r, "cannot be in the future")
        self.assertContains(r, "10 letters/digits")

    def test_not_a_picture_is_refused(self):
        bad = SimpleUploadedFile("x.png", b"not an image", content_type="image/png")
        r = self.client.post(reverse("portal_pay"), {"kind": "loan", "loan": self.l.pk, "screenshot": bad})
        self.assertContains(r, "not a picture")

    def test_cannot_pay_another_members_loan(self):
        other = self.member("Other Person")
        ol = self.loan(name=other.name, amount=500)
        r = self.client.post(reverse("portal_pay"), {"kind": "loan", "loan": ol.pk, "screenshot": upload((1, 2, 3))})
        pk = int(r["Location"].split("/")[-3])
        self.assertIsNone(Payment.objects.get(pk=pk).loan)

    def test_screenshots_are_private(self):
        pk, _ = self.submit()
        url = reverse("payment_image", args=[pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        stranger = self.member("Stranger One")
        self.client.force_login(stranger.user)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.get("/media/" + Payment.objects.get(pk=pk).screenshot.name).status_code, 404)

    def test_members_cannot_use_staff_pages(self):
        for name in ("staff_payments", "staff_contributions", "staff_treasury"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403, name)


class PortalPageTests(Members):
    def test_contributions_tab_only_for_members(self):
        m, b = self.member("Mem Ber"), self.member("Bor Rower", member=False)
        self.months(m, paid=(0,))
        self.login(m)
        self.assertContains(self.client.get(reverse("portal_home")), reverse("portal_contributions"))
        self.assertEqual(self.client.get(reverse("portal_contributions")).status_code, 200)
        self.login(b)
        self.assertNotContains(self.client.get(reverse("portal_home")), reverse("portal_contributions"))
        self.assertRedirects(self.client.get(reverse("portal_contributions")), reverse("portal_home"))

    def test_dashboard_numbers(self):
        c = self.member()
        self.months(c, paid=(0,), n=3, back=2)
        self.loan(name=c.name, amount=1000)
        self.loan(name=c.name, amount=500, borrowed=self.today - timedelta(days=200),
                  paid=self.today - timedelta(days=100))
        self.login(c)
        r = self.client.get(reverse("portal_home"))
        self.assertEqual(r.context["contrib"]["paid_total"], D("1000"))
        self.assertEqual(r.context["contrib"]["overdue_total"], D("2000"))
        self.assertEqual(r.context["loans"]["settled"], 1)
        self.assertEqual(r.context["loans"]["owed"], D("1100.00"))
        self.assertEqual(r.context["loans"]["borrowable"], D("14000"))

    def test_member_cannot_see_someone_elses_data(self):
        a, b = self.member("Aaa Aaa"), self.member("Bbb Bbb")
        self.months(a, paid=(0, 1, 2))
        self.login(b)
        self.assertEqual(self.client.get(reverse("portal_contributions")).context["contrib"]["paid_total"], D("0"))

    def test_contribution_exports(self):
        m = self.member()
        self.months(m, paid=(0,))
        self.login(m)
        r = self.client.get(reverse("contributions_export"))
        self.assertEqual(r.status_code, 200)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("staff_contributions_export")).status_code, 200)
        self.assertContains(self.client.get(reverse("staff_contributions")), "Ben Mutia")
        self.assertEqual(self.client.get(reverse("staff_treasury")).status_code, 200)

    def test_staff_dashboard_shows_payment_button(self):
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(reverse("staff_dashboard")), "Payments to verify")


WORKBOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "workbook.xlsm")


class ImportTests(Members):
    def setUp(self):
        super().setUp()
        if not os.path.exists(WORKBOOK):
            self.skipTest("data/workbook.xlsm not present")

    def test_import_matches_the_workbook(self):
        call_command("import_workbook", WORKBOOK, stdout=BytesIO().__class__ and __import__("io").StringIO())
        self.assertEqual(Loan.objects.count(), 278)
        self.assertEqual(Client.objects.filter(is_member=True).count(), 11)
        self.assertEqual(Loan.objects.filter(pk=1).get().client.name, "John Mutua")
        paid = Loan.objects.get(pk=1)
        self.assertEqual((paid.row.months, paid.row.percent, paid.row.payment_expected), (1, D("10"), D("550.00")))
        self.assertEqual(Contribution.objects.filter(client__name="Ben Mutia", amount_paid=0).count(), 0)
        calc.clear_policy_cache()
        # a 4-month loan taken after 23 Dec 2025 costs 7.5% x 3 + 10%
        l = Loan.objects.get(pk=264)
        self.assertEqual(calc.get_policy().percent_for(4, l.date_borrowed), D("32.5"))
        # S/NO is kept, so the next loan carries on after the highest one
        new = self.loan(name="John Mutua", amount=100)
        self.assertGreater(new.pk, 278)

    def test_once_flag_and_replace(self):
        out = __import__("io").StringIO()
        call_command("import_workbook", WORKBOOK, "--once", stdout=out)
        call_command("import_workbook", WORKBOOK, "--once", stdout=out)
        self.assertIn("already imported", out.getvalue())
        self.assertEqual(Loan.objects.count(), 278)
        call_command("import_workbook", WORKBOOK, stdout=out)         # a plain re-run only updates
        self.assertEqual(Loan.objects.count(), 278)
        call_command("import_workbook", WORKBOOK, "--replace", stdout=out)
        self.assertEqual(Loan.objects.count(), 278)


class AutoLinkTests(Members):
    def test_hand_made_login_is_linked_by_name(self):
        c = self.member("Harrison Nyamai", with_login=False)
        u = User.objects.create_user("Harrison_Nyamai", password="pw-12345-mem")
        self.client.force_login(u)
        r = self.client.get(reverse("portal_home"))
        self.assertContains(r, ", Harrison")
        c.refresh_from_db()
        self.assertEqual(c.user_id, u.pk)

    def test_unknown_or_ambiguous_names_are_not_linked(self):
        self.member("Harrison Nyamai", with_login=False)
        u = User.objects.create_user("Someone_Else", password="pw-12345-mem")
        self.client.force_login(u)
        self.assertContains(self.client.get(reverse("portal_home")), "not linked")

    def test_a_member_who_already_has_a_login_is_not_taken_over(self):
        self.member("Harrison Nyamai")
        u = User.objects.create_user("Harrison_Nyamai", password="pw-12345-mem")
        self.client.force_login(u)
        self.assertContains(self.client.get(reverse("portal_home")), "not linked")


from django.core import mail
from .models import LoanApplication, Notification, TreasuryEntry
from . import approval, notify, reminders


class TreasuryTests(Members):
    def bal(self):
        s = LoanSettings.load()
        return s.mpesa_float_balance, s.ncba_balance

    def setUp(self):
        super().setUp()
        s = LoanSettings.load()
        s.mpesa_float_balance, s.ncba_balance = D("50000"), D("10000")
        s.save()

    def test_issuing_a_loan_reduces_the_float(self):
        self.loan(amount=2000)
        self.assertEqual(self.bal(), (D("48000"), D("10000")))
        e = TreasuryEntry.objects.first()
        self.assertEqual((e.account, e.amount, e.balance_after), ("mpesa", D("-2000"), D("48000")))

    def test_paying_a_loan_increases_the_float(self):
        l = self.loan(amount=1000)                        # float 49,000
        l.partial_payment = D("300")
        l.save()
        self.assertEqual(self.bal()[0], D("49300"))
        l.final_payment_date = self.today                 # clears: pays the rest of 1,100
        l.partial_payment = None
        l.save()
        self.assertEqual(self.bal()[0], D("50100"))       # 49,000 + 1,100

    def test_undoing_a_payment_takes_it_back(self):
        l = self.loan(amount=1000, paid=self.today)
        self.assertEqual(self.bal()[0], D("50100"))
        l.final_payment_date = None
        l.save()
        self.assertEqual(self.bal()[0], D("49000"))

    def test_contribution_goes_to_ncba(self):
        c = self.member()
        cs = self.months(c, n=2)
        self.assertEqual(self.bal(), (D("50000"), D("10000")))     # unpaid months move nothing
        cs[0].amount_paid = D("1000")
        cs[0].save()
        self.assertEqual(self.bal(), (D("50000"), D("11000")))
        cs[0].amount_paid = D("400")
        cs[0].save()
        self.assertEqual(self.bal()[1], D("10400"))

    def test_approved_member_payment_moves_both_balances(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)                    # float 49,000
        self.months(c, n=2, back=1)
        p = Payment.objects.create(client=c, kind="loan", loan=l, amount=D("2100"), mpesa_code="TRE1111111",
                                   paid_at=self.today, status=Payment.PENDING, screenshot="payments/x.png")
        payments.approve_payment(p, self.staff, apply_excess=True)   # 1,100 loan + 1,000 contribution
        self.assertEqual(self.bal(), (D("50100"), D("11000")))

    def test_credit_goes_to_the_float(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        p = Payment.objects.create(client=c, kind="loan", loan=l, amount=D("1500"), mpesa_code="TRE2222222",
                                   paid_at=self.today, status=Payment.PENDING, screenshot="payments/x.png")
        payments.approve_payment(p, self.staff, apply_excess=False)
        self.assertEqual(self.bal()[0], D("50500"))                 # 49,000 + 1,100 + 400 credit held

    def test_manual_entry_and_deleting_a_loan(self):
        from . import treasury
        treasury.adjust("mpesa", D("5000"), "Top-up")
        self.assertEqual(self.bal()[0], D("55000"))
        l = self.loan(amount=1000)
        l.delete()
        self.assertEqual(self.bal()[0], D("55000"))                 # reversed

    def test_import_does_not_touch_balances(self):
        if not os.path.exists(WORKBOOK):
            self.skipTest("no workbook")
        call_command("import_workbook", WORKBOOK, stdout=__import__("io").StringIO())
        s = LoanSettings.load()
        self.assertEqual((s.mpesa_float_balance.quantize(D("1")), s.ncba_balance), (D("75906"), D("11257.00")))
        self.assertEqual(TreasuryEntry.objects.filter(reason__icontains='workbook').count(), 3)


class ApprovalAmountTests(Members):
    def app(self, **kw):
        return LoanApplication.objects.create(name="Jane Doe", phone="0712345678", amount_requested=D("2000"),
                                              consent=True, **kw)

    def test_approve_a_smaller_amount(self):
        s = LoanSettings.load()
        s.mpesa_float_balance = D("10000")
        s.save()
        a = self.app(email="jane@example.com")
        loan, created, problem = approval.approve_application(a, D("1500"))
        a.refresh_from_db()
        self.assertEqual((loan.amount_borrowed, a.amount_approved), (D("1500"), D("1500.00")))
        self.assertEqual(LoanSettings.load().mpesa_float_balance, D("8500"))    # 1,500 left the float, not 2,000
        self.assertEqual(loan.client.email, "jane@example.com")
        msg = mail.outbox[-1]
        self.assertEqual(msg.to, ["jane@example.com"])
        self.assertIn("You asked for KSh 2,000", msg.body)
        self.assertIn("approved KSh 1,500", msg.body)

    def test_preset_approved_amount_is_used_by_default(self):
        a = self.app(amount_approved=D("1200"))
        loan, _, _ = approval.approve_application(a)
        self.assertEqual(loan.amount_borrowed, D("1200"))

    def test_staff_page_shows_float_and_the_amount_field(self):
        self.app()
        self.client.force_login(self.staff)
        r = self.client.get(reverse("staff_applications"))
        self.assertContains(r, "Amount you can give")
        self.assertContains(r, "M-PESA float available")

    def test_member_requests_a_loan_from_the_portal(self):
        c = self.member()
        self.login(c)
        r = self.client.post(reverse("portal_request_loan"), {"amount": "2000", "message": "school fees"})
        self.assertRedirects(r, reverse("portal_request_loan"))
        a = LoanApplication.objects.get(client=c)
        self.assertEqual(a.amount_requested, D("2000.00"))
        self.client.post(reverse("portal_request_loan"), {"amount": "500"})
        self.assertEqual(LoanApplication.objects.filter(client=c).count(), 1)     # one waiting request at a time
        loan, created, _ = approval.approve_application(a, D("1500"))
        self.assertEqual((loan.client_id, created), (c.pk, False))

    def test_cannot_request_more_than_the_limit(self):
        c = self.member()
        self.login(c)
        r = self.client.post(reverse("portal_request_loan"), {"amount": "16000"})
        self.assertContains(r, "up to 15,000")
        self.assertFalse(LoanApplication.objects.exists())


class EmailTests(Members):
    def test_payment_emails(self):
        c = self.member()
        c.email = "ben@example.com"
        c.save()
        l = self.loan(name=c.name, amount=1000)
        p = Payment.objects.create(client=c, kind="loan", loan=l, amount=D("1100"), mpesa_code="EML1111111",
                                   paid_at=self.today, status=Payment.PENDING, screenshot="payments/x.png")
        notify.payment_submitted(p)
        self.assertEqual(mail.outbox[-1].to, ["ben@example.com"])
        lines = payments.approve_payment(p, self.staff)
        p.refresh_from_db()
        notify.payment_approved(p, lines)
        self.assertIn("full payment", mail.outbox[-1].body)
        self.assertIn("EML1111111", mail.outbox[-1].body)

    def test_no_email_no_message_and_opt_out(self):
        c = self.member()
        l = self.loan(name=c.name, amount=1000)
        before = len(mail.outbox)
        notify.loan_issued(l)
        self.assertEqual(len(mail.outbox), before)
        c.email, c.email_notifications = "ben@example.com", False
        c.save()
        notify.loan_issued(l)
        self.assertEqual(len(mail.outbox), before)

    def test_staff_are_alerted_about_requests(self):
        s = LoanSettings.load()
        s.notify_email = "boss@example.com, second@example.com"
        s.save()
        a = LoanApplication.objects.create(name="Jane Doe", phone="0712345678", amount_requested=D("2000"), consent=True)
        notify.application_received(a)
        self.assertEqual(mail.outbox[-1].to, ["boss@example.com", "second@example.com"])

    def test_reminders_are_sent_once(self):
        c = self.member()
        c.email = "ben@example.com"
        c.save()
        self.loan(name=c.name, amount=1000, borrowed=self.today - timedelta(days=45))     # overdue
        self.months(c, n=2, back=1)                                                         # unpaid contributions
        first = reminders.run()
        self.assertEqual(first, 2)
        self.assertEqual(reminders.run(), 0)                                                # not repeated
        self.assertTrue(any("overdue" in m.subject for m in mail.outbox))

    def test_email_failures_do_not_break_and_are_logged(self):
        c = self.member()
        c.email = "ben@example.com"
        c.save()
        with mock.patch("loans.notify.EmailMessage.send", side_effect=OSError("no internet")):
            self.assertFalse(notify.send("x", "Hi", "Body", client=c))
        self.assertEqual(Notification.objects.get().status, "failed")

    def test_profile_saves_email(self):
        c = self.member()
        self.login(c)
        self.assertContains(self.client.get(reverse("portal_home")), "Add your email")
        self.client.post(reverse("portal_profile"), {"email": "ben@example.com", "email_notifications": "on"})
        c.refresh_from_db()
        self.assertEqual(c.email, "ben@example.com")
        self.assertNotContains(self.client.get(reverse("portal_home")), "Add your email")

    def test_activation_takes_the_email(self):
        c = Client.objects.create(name="New Member", id_number="55555555", phone="0700111222", is_member=True)
        r = self.client.post(reverse("activate"), {"id_number": "55555555", "phone": "0700111222",
                                                   "email": "new@example.com", "password1": "Strong-Pass-9876",
                                                   "password2": "Strong-Pass-9876"})
        c.refresh_from_db()
        self.assertEqual(c.email, "new@example.com")
        self.assertTrue(any("Welcome" in m.subject for m in mail.outbox))

    def test_reminders_button_is_staff_only(self):
        c = self.member()
        self.login(c)
        self.assertEqual(self.client.post(reverse("staff_send_reminders")).status_code, 403)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(reverse("staff_send_reminders")).status_code, 302)


class ForSomeoneElseTests(Members):
    def test_member_request_for_self_by_default(self):
        c = self.member()
        self.login(c)
        r = self.client.post(reverse("portal_request_loan"), {"amount": "5000", "for_whom": "self",
                                                              "beneficiary_name": "ignored"})
        self.assertEqual(r.status_code, 302)
        app = LoanApplication.objects.get()
        self.assertEqual(app.borrowed_for, "")

    def test_member_request_for_another_member_carries_to_loan(self):
        c, other = self.member("Ben Mutia"), self.member("Jane Wanjiru")
        self.login(c)
        self.client.post(reverse("portal_request_loan"), {"amount": "5000", "for_whom": "other",
                                                          "beneficiary": other.pk})
        app = LoanApplication.objects.get()
        self.assertEqual(app.beneficiary, other)
        loan, _, problem = approve_application(app, date=self.today)
        self.assertIsNone(problem)
        self.assertEqual(loan.client, c)                  # the loan stays on the borrower's account
        self.assertEqual(loan.borrowed_for, "Jane Wanjiru")

    def test_member_request_for_non_member_by_name(self):
        c = self.member()
        self.login(c)
        self.client.post(reverse("portal_request_loan"), {"amount": "5000", "for_whom": "other",
                                                          "beneficiary_name": "  Peter   Kamau "})
        self.assertEqual(LoanApplication.objects.get().borrowed_for, "Peter Kamau")

    def test_other_requires_someone_and_not_self(self):
        c = self.member()
        self.login(c)
        r = self.client.post(reverse("portal_request_loan"), {"amount": "5000", "for_whom": "other"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(LoanApplication.objects.count(), 0)
        self.assertNotIn(c, list(r.context["form"].fields["beneficiary"].queryset))

    def test_staff_quick_form_records_beneficiary(self):
        other = self.member("Jane Wanjiru")
        self.client.force_login(self.staff)
        r = self.client.post(reverse("loan_new"), {
            "client_name": "Ben Mutia", "amount_borrowed": "3000", "date_borrowed": self.today.isoformat(),
            "for_whom": "other", "beneficiary": other.pk})
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        self.assertEqual(Loan.objects.get().borrowed_for, "Jane Wanjiru")

    def test_staff_quick_form_same_person_rejected(self):
        other = self.member("Jane Wanjiru")
        self.client.force_login(self.staff)
        r = self.client.post(reverse("loan_new"), {
            "client_name": "jane wanjiru", "amount_borrowed": "3000", "date_borrowed": self.today.isoformat(),
            "for_whom": "other", "beneficiary": other.pk})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Loan.objects.count(), 0)


class StaffRecordContributionTests(Members):
    def setUp(self):
        super().setUp()
        self.m = self.member()
        self.months(self.m, n=3, amount=1000)
        self.client.force_login(self.staff)

    def post(self, **kw):
        data = {"member": self.m.pk, "amount": "1500", "paid_at": self.today.isoformat()}
        data.update(kw)
        return self.client.post(reverse("staff_record_contribution"), data)

    def test_records_without_screenshot_and_posts(self):
        before = treasury.balances()["ncba"]
        self.post(mpesa_code="abc123")
        paid = [c.amount_paid for c in self.m.contributions.order_by("due_date")]
        self.assertEqual(paid, [D(1000), D(500), D(0)])
        self.assertEqual(treasury.balances()["ncba"], before + D(1500))
        p = Payment.objects.get()
        self.assertEqual((p.source, p.status, p.mpesa_code), ("staff", "approved", "ABC123"))

    def test_no_code_is_allowed_twice(self):
        self.post()
        self.post(amount="500")
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(sum(c.amount_paid for c in self.m.contributions.all()), D(2000))

    def test_duplicate_code_rejected(self):
        self.post(mpesa_code="XYZ999")
        self.post(mpesa_code="XYZ999", amount="100")
        self.assertEqual(Payment.objects.count(), 1)

    def test_more_than_owed_rejected(self):
        self.post(amount="9000")
        self.assertEqual(Payment.objects.count(), 0)

    def test_emails_member(self):
        self.m.email = "ben@example.com"
        self.m.save()
        self.post()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("recorded by our staff", mail.outbox[0].body)

    def test_staff_page_shows_form(self):
        self.assertContains(self.client.get(reverse("staff_contributions")), "Record a contribution")


class ProfilePhotoTests(Members):
    def png(self, size=(300, 200)):
        b = BytesIO()
        Image.new("RGB", size, (200, 50, 50)).save(b, "PNG")
        return SimpleUploadedFile("me.png", b.getvalue(), content_type="image/png")

    def test_upload_resizes_and_shows(self):
        c = self.member()
        self.login(c)
        r = self.client.post(reverse("portal_profile"), {"email": "", "email_notifications": "on",
                                                         "new_photo": self.png()})
        self.assertEqual(r.status_code, 302)
        c.refresh_from_db()
        self.assertTrue(c.photo)
        self.assertEqual(Image.open(c.photo.path).size, (256, 256))
        page = self.client.get(reverse("portal_profile"))
        self.assertContains(page, reverse("profile_photo", args=[c.pk]))
        self.assertEqual(self.client.get(reverse("profile_photo", args=[c.pk])).status_code, 200)

    def test_private_to_owner_and_staff(self):
        a, b = self.member("Ann One"), self.member("Bob Two")
        self.login(a)
        self.client.post(reverse("portal_profile"), {"email": "", "new_photo": self.png()})
        a.refresh_from_db()
        self.client.logout()
        self.login(b)
        self.assertEqual(self.client.get(reverse("profile_photo", args=[a.pk])).status_code, 404)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("profile_photo", args=[a.pk])).status_code, 200)

    def test_bad_file_and_remove(self):
        c = self.member()
        self.login(c)
        bad = SimpleUploadedFile("x.png", b"not an image", content_type="image/png")
        r = self.client.post(reverse("portal_profile"), {"email": "", "new_photo": bad})
        self.assertEqual(r.status_code, 200)
        self.client.post(reverse("portal_profile"), {"email": "", "new_photo": self.png()})
        self.client.post(reverse("portal_profile"), {"email": "", "remove_photo": "on"})
        c.refresh_from_db()
        self.assertFalse(c.photo)


class AdminPhotoTests(ProfilePhotoTests):
    def test_admin_shows_photo(self):
        c = self.member()
        self.login(c)
        self.client.post(reverse("portal_profile"), {"email": "", "new_photo": self.png()})
        self.client.force_login(self.staff)
        url = reverse("profile_photo", args=[c.pk])
        self.assertContains(self.client.get(reverse("admin:loans_client_changelist")), url)
        self.assertContains(self.client.get(reverse("admin:loans_client_change", args=[c.pk])), url)


class UsernameSyncTests(Members):
    def test_editing_id_number_changes_login_username(self):
        c = self.member()
        c.user.username = "Ben_Mutia"
        c.user.save()
        c.id_number = " 12345678 "
        c.save()
        c.user.refresh_from_db()
        self.assertEqual(c.user.username, "12345678")
        r = self.client.post(reverse("login"), {"username": "12345678", "password": "pw-12345-mem"})
        self.assertEqual(r.status_code, 302)

    def test_clash_and_staff_untouched(self):
        b = self.member("Bob Two")
        User.objects.create_user("77777777", password="x-12345-xx")
        b.id_number = "77777777"
        b.save()
        b.user.refresh_from_db()
        self.assertNotEqual(b.user.username, "77777777")
        self.staff.client = None
        s = Client.objects.create(name="Staff Person", id_number="99999999", user=self.staff)
        self.staff.refresh_from_db()
        self.assertEqual(self.staff.username, "boss")

    def test_command(self):
        c = self.member()
        Client.objects.filter(pk=c.pk).update(id_number="55555555")
        call_command("sync_usernames")
        c.user.refresh_from_db()
        self.assertEqual(c.user.username, "55555555")


class InsightsTests(Members):
    def test_member_insights_page_renders_with_data(self):
        c = self.member()
        self.months(c, n=4, amount=1000)
        Contribution.objects.filter(client=c).update(amount_paid=1000)
        Loan.objects.create(client=c, amount_borrowed=D(3000), date_borrowed=self.today)
        self.login(c)
        r = self.client.get(reverse("portal_insights"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "<svg")
        self.assertContains(r, "Borrowing limit used")
        self.assertContains(r, "Contribution consistency")
        self.assertContains(self.client.get(reverse("portal_home")), "My savings trend")

    def test_new_member_with_nothing_renders(self):
        c = self.member()
        self.login(c)
        self.assertEqual(self.client.get(reverse("portal_insights")).status_code, 200)

    def test_group_analytics_is_staff_only(self):
        c = self.member()
        Loan.objects.create(client=c, amount_borrowed=D(3000), date_borrowed=self.today)
        self.login(c)
        self.assertNotEqual(self.client.get(reverse("staff_analytics")).status_code, 200)
        self.client.force_login(self.staff)
        r = self.client.get(reverse("staff_analytics"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Group analytics")
        self.assertContains(r, "<svg")


class PeriodAndLeagueTests(Members):
    def test_period_options_follow_the_financial_year(self):
        from datetime import date
        from . import analytics
        s = LoanSettings.load()
        s.fy_name, s.fy_start, s.fy_end = "FY 2026", date(2025, 12, 23), date(2026, 12, 22)
        s.save()
        p, opts = analytics.pick_period(s, "fy1")
        self.assertEqual((p.start, p.end), (date(2024, 12, 23), date(2025, 12, 22)))
        self.assertEqual(opts[0].key, "fy0")
        self.assertEqual(analytics.pick_period(s, "nonsense")[0].key, "fy0")
        self.assertIsNone(analytics.pick_period(s, "all")[0].start)

    def test_filter_changes_the_numbers(self):
        c = self.member()
        s = LoanSettings.load()
        s.fy_start, s.fy_end = date(2025, 12, 23), date(2026, 12, 22)
        s.save()
        Loan.objects.create(client=c, amount_borrowed=D(2000), date_borrowed=date(2026, 1, 10))
        Loan.objects.create(client=c, amount_borrowed=D(7000), date_borrowed=date(2024, 5, 10))
        self.login(c)
        cur = self.client.get(reverse("portal_insights") + "?fy=fy0").context["ins"]
        allt = self.client.get(reverse("portal_insights") + "?fy=all").context["ins"]
        self.assertEqual(cur["total_borrowed"], D(2000))
        self.assertEqual(allt["total_borrowed"], D(9000))

    def test_staff_analytics_filter_and_league(self):
        a, b = self.member("Ann One"), self.member("Bob Two")
        self.months(a, n=2, amount=1000)
        Contribution.objects.filter(client=a).update(amount_paid=1000)
        Loan.objects.create(client=b, amount_borrowed=D(4000), date_borrowed=self.today)
        self.client.force_login(self.staff)
        r = self.client.get(reverse("staff_analytics") + "?fy=all&sort=name")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Members league table")
        names = [d["name"] for d in r.context["league"]]
        self.assertEqual(names, sorted(names))
        r = self.client.get(reverse("staff_analytics") + "?sort=saved")
        self.assertEqual(r.context["league"][0]["name"], "Ann One")

    def test_phone_menu_button_is_in_the_page(self):
        c = self.member()
        self.login(c)
        self.assertContains(self.client.get(reverse("portal_home")), "side-toggle")


class LinkByIdTests(Members):
    def test_login_made_in_admin_with_id_number_username_links(self):
        c = Client.objects.create(name="Jane Wanjiru", id_number="23456789", is_member=True)
        u = User.objects.create_user("23456789", password="pw-12345-mem")
        self.client.force_login(u)
        r = self.client.get(reverse("portal_home"))
        self.assertEqual(r.status_code, 200)
        c.refresh_from_db()
        self.assertEqual(c.user_id, u.pk)


class LinkByIdTests(Members):
    def test_login_made_in_admin_with_id_number_links_to_member(self):
        c = Client.objects.create(name="Jane Wanjiru", id_number="23456789", phone="0711000000", is_member=True)
        u = User.objects.create_user("23456789", password="pw-12345-mem")
        self.client.force_login(u)
        r = self.client.get(reverse("portal_home"))
        self.assertEqual(r.status_code, 200)
        c.refresh_from_db()
        self.assertEqual(c.user_id, u.pk)


class OverviewCardsTests(Members):
    def test_open_loans_card_and_panel_placement(self):
        c = self.member()
        Loan.objects.create(client=c, amount_borrowed=D(3000), date_borrowed=self.today)
        self.login(c)
        html = self.client.get(reverse("portal_home")).content.decode()
        self.assertIn(">Open loans</span>", html)
        self.assertEqual(html.count("<h2>Open loans</h2>"), 1)
        self.assertLess(html.index("<h2>Open loans</h2>"), html.index("Recent payments"))


class ContributionFlagTests(Members):
    def setUp(self):
        super().setUp()
        self.m = self.member()
        self.login(self.m)

    def month(self, days_from_today, paid=0, due=1000):
        Contribution.objects.create(client=self.m, due_date=self.today + timedelta(days=days_from_today),
                                    amount_due=D(due), amount_paid=D(paid))

    def test_overdue_month_shows_red_flag_and_badge(self):
        self.month(-3)
        r = self.client.get(reverse("portal_home"))
        self.assertContains(r, "Contribution due: KSh 1,000")
        self.assertContains(r, "3 days overdue")
        self.assertContains(r, 'flagdot overdue')
        self.assertContains(self.client.get(reverse("portal_contributions")), 'flagdot overdue')

    def test_reminder_three_days_before_only(self):
        self.month(3)
        self.assertContains(self.client.get(reverse("portal_home")), "is due in 3 days")
        Contribution.objects.all().delete()
        self.month(4)
        self.assertNotContains(self.client.get(reverse("portal_home")), "Pay my contribution")

    def test_paid_and_part_paid(self):
        self.month(-3, paid=1000)
        self.assertNotContains(self.client.get(reverse("portal_home")), "Pay my contribution")
        Contribution.objects.all().delete()
        self.month(-3, paid=400)
        self.assertContains(self.client.get(reverse("portal_home")), "KSh 600")

    def test_several_months_add_up_and_non_members_see_nothing(self):
        self.month(-40)
        self.month(-3)
        self.assertContains(self.client.get(reverse("portal_home")), "KSh 2,000")
        self.m.is_member = False
        self.m.save()
        self.assertNotContains(self.client.get(reverse("portal_home")), "Pay my contribution")


class ContributionDayTests(Members):
    def test_admin_action_moves_due_dates_to_the_15th(self):
        c = self.member()
        a = Contribution.objects.create(client=c, due_date=date(2026, 12, 10), amount_due=D(1000))
        b = Contribution.objects.create(client=c, due_date=date(2027, 1, 15), amount_due=D(1000))
        self.client.force_login(self.staff)
        r = self.client.post(reverse("admin:loans_contribution_changelist"), {
            "action": "set_contribution_day", "_selected_action": [a.pk, b.pk]}, follow=True)
        self.assertEqual(r.status_code, 200)
        a.refresh_from_db()
        self.assertEqual(a.due_date, date(2026, 12, 15))
        self.assertEqual(LoanSettings.load().contribution_due_day, 15)


class SetContributionDayCommandTests(Members):
    def test_command_moves_all(self):
        c = self.member()
        a = Contribution.objects.create(client=c, due_date=date(2026, 12, 10), amount_due=D(1000))
        call_command("set_contribution_day")
        a.refresh_from_db()
        self.assertEqual(a.due_date, date(2026, 12, 15))


class NotificationTests(Members):
    def setUp(self):
        super().setUp()
        self.m = self.member()
        self.login(self.m)

    def loan(self, borrowed_days_ago):
        return Loan.objects.create(client=self.m, amount_borrowed=D(10000),
                                   date_borrowed=self.today - timedelta(days=borrowed_days_ago))

    def test_months_overdue_wording(self):
        from . import notifications as n
        self.assertEqual(n.overdue_label(date(2026, 11, 2), date(2026, 11, 20))[0], "18 days overdue")
        self.assertEqual(n.overdue_label(date(2026, 11, 2), date(2026, 12, 2))[0], "Overdue by 1 month")
        self.assertEqual(n.overdue_label(date(2026, 10, 2), date(2026, 12, 18))[0], "Overdue by 2 months")
        self.assertEqual(n.overdue_label(date(2026, 11, 20), date(2026, 12, 19))[1], 0)

    def test_page_lists_overdue_loans_with_pay_button(self):
        self.loan(75)                                    # due ~45 days ago
        r = self.client.get(reverse("portal_notifications"))
        self.assertContains(r, "Overdue by 1 month")
        self.assertContains(r, "Pay now")
        home = self.client.get(reverse("portal_home"))
        self.assertNotContains(home, "loan is overdue")                # details only on the Notifications page
        self.assertContains(home, 'flagdot overdue')                   # but the menu shows the count

    def test_due_soon_amber_and_not_overdue_loan_is_quiet(self):
        self.loan(29)                                    # due in ~1-2 days
        self.assertContains(self.client.get(reverse("portal_notifications")), "Due in")
        Loan.objects.all().delete()
        self.loan(5)
        r = self.client.get(reverse("portal_notifications"))
        self.assertContains(r, "all caught up")

    def test_paid_loan_never_flagged_and_payment_update_shown(self):
        l = self.loan(90)
        Loan.objects.filter(pk=l.pk).update(final_payment_date=self.today, notes="")
        from .models import Payment
        Payment.objects.create(client=self.m, amount=D(500), mpesa_code="ABC1234567", status="rejected",
                               review_note="Amount did not match", reviewed_at=timezone.now(), kind="loan")
        r = self.client.get(reverse("portal_notifications"))
        self.assertNotContains(r, "overdue")
        self.assertContains(r, "Amount did not match")


from .models import DividendPayout  # noqa: E402


class OldestFirstTests(Members):
    def setUp(self):
        super().setUp()
        self.m = self.member()
        self.l1 = Loan.objects.create(client=self.m, amount_borrowed=D(200), date_borrowed=self.today)
        self.l2 = Loan.objects.create(client=self.m, amount_borrowed=D(500), date_borrowed=self.today)
        self.l3 = Loan.objects.create(client=self.m, amount_borrowed=D(400), date_borrowed=self.today)

    def owed(self):
        return [payments._loan_due(l, self.today)[1] for l in (self.l1, self.l2, self.l3)]

    def pot(self):                                   # enough for loans 1 and 2 plus all but 100 of loan 3
        a, b, c = self.owed()
        return a + b + c - D(100)

    def pay(self, amount, **kw):
        p = Payment.objects.create(client=self.m, kind="loan", loan=None, amount=D(amount), paid_at=self.today,
                                   mpesa_code="ABC1234567", status="pending", **kw)
        return payments.approve_payment(p, self.staff, note="ok"), p

    def test_assessment_splits_oldest_first(self):
        a = payments.assess(self.m, "loan", self.pot(), None, self.today)
        self.assertEqual([s["result"] for s in a.splits], ["Cleared", "Cleared", "Part-payment"])
        d = [s["due"] for s in a.splits]
        self.assertEqual([s["pays"] for s in a.splits], [d[0], d[1], d[2] - 100])
        self.assertEqual(a.splits[2]["after"], D(100))
        self.assertEqual(a.outcome, "partial")

    def test_approving_clears_two_loans_and_part_pays_the_third(self):
        owed = self.owed()
        lines, p = self.pay(self.pot())
        for l in (self.l1, self.l2, self.l3):
            l.refresh_from_db()
        self.assertIsNotNone(self.l1.final_payment_date)
        self.assertIsNotNone(self.l2.final_payment_date)
        self.assertIsNone(self.l3.final_payment_date)
        self.assertEqual(self.l3.partial_payment, owed[2] - 100)
        self.assertEqual(p.excess, D(0))

    def test_money_left_after_all_loans_goes_to_contributions(self):
        self.months(self.m, n=1, amount=1000)
        lines, p = self.pay(sum(self.owed()) + 400)
        self.assertEqual(Contribution.objects.get().amount_paid, D(400))

    def test_staff_page_shows_the_split(self):
        p = Payment.objects.create(client=self.m, kind="loan", amount=self.pot(), paid_at=self.today,
                                   mpesa_code="ABC1234568", status="pending")
        self.client.force_login(self.staff)
        r = self.client.get(reverse("staff_payment_detail", args=[p.pk]))
        self.assertContains(r, "Part-payment")
        self.assertContains(r, "all open loans, oldest first")

    def test_single_loan_choice_still_works(self):
        p = Payment.objects.create(client=self.m, kind="loan", loan=self.l3, amount=self.owed()[2], paid_at=self.today,
                                   mpesa_code="ABC1234569", status="pending")
        payments.approve_payment(p, self.staff)
        self.l3.refresh_from_db()
        self.l1.refresh_from_db()
        self.assertIsNotNone(self.l3.final_payment_date)
        self.assertIsNone(self.l1.final_payment_date)


class DividendPayoutTests(Members):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.member("Ann One"), self.member("Bob Two")
        for c in (self.a, self.b):
            c.gets_dividend = True
            c.save()
        s = LoanSettings.load()
        s.dividend_published, s.mpesa_float_balance, s.fy_name = True, D(50000), "FY 2026"
        s.fy_start, s.fy_end = date(2020, 1, 1), None
        s.save()
        l = Loan.objects.create(client=self.a, amount_borrowed=D(10000), date_borrowed=self.today - timedelta(days=60))
        Loan.objects.filter(pk=l.pk).update(final_payment_date=self.today - timedelta(days=5))
        self.client.force_login(self.staff)

    def test_payout_lowers_float_and_shows_only_after_recording(self):
        from . import dividend
        fig, rows = dividend.share_table()
        each = fig["each"]
        self.assertGreater(each, 0)
        self.client.logout()
        self.login(self.a)
        self.assertNotContains(self.client.get(reverse("portal_home")), "Disbursed to you")
        self.client.force_login(self.staff)
        before = treasury.balances()["mpesa"]
        r = self.client.post(reverse("staff_dividend_payout"), {"member": self.a.pk, "amount": str(each),
                                                                "paid_on": self.today.isoformat()})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(treasury.balances()["mpesa"], before - each)
        self.client.logout()
        self.login(self.a)
        self.assertContains(self.client.get(reverse("portal_home")), "Disbursed to you")

    def test_partial_then_over_balance_rejected(self):
        from . import dividend
        each = dividend.share_table()[0]["each"]
        self.client.post(reverse("staff_dividend_payout"), {"member": self.a.pk, "amount": "100"})
        self.client.post(reverse("staff_dividend_payout"), {"member": self.a.pk, "amount": str(each)})
        self.assertEqual(DividendPayout.objects.count(), 1)
        row = [r for r in dividend.share_table()[1] if r["client"] == self.a][0]
        self.assertEqual(row["balance"], each - D(100))

    def test_pay_everyone_needs_confirmation_and_delete_reverses(self):
        r = self.client.post(reverse("staff_dividend_payout"), {"all": "1"})
        self.assertEqual(DividendPayout.objects.count(), 0)
        before = treasury.balances()["mpesa"]
        self.client.post(reverse("staff_dividend_payout"), {"all": "1", "confirm": "yes"})
        self.assertEqual(DividendPayout.objects.count(), 2)
        paid = sum(p.amount for p in DividendPayout.objects.all())
        self.assertEqual(treasury.balances()["mpesa"], before - paid)
        DividendPayout.objects.first().delete()
        self.assertGreater(treasury.balances()["mpesa"], before - paid)


class DividendUsesPaymentDateTests(Members):
    def test_interest_counts_in_the_year_the_loan_was_paid_not_borrowed(self):
        from . import dividend
        m = self.member()
        s = LoanSettings.load()
        s.fy_start, s.fy_end = date(2026, 1, 1), date(2026, 12, 31)
        s.save()
        # borrowed in 2025, paid in 2026 -> counts this year
        a = Loan.objects.create(client=m, amount_borrowed=D(10000), date_borrowed=date(2025, 11, 1))
        Loan.objects.filter(pk=a.pk).update(final_payment_date=date(2026, 2, 1))
        # borrowed in 2026, paid in 2027 -> does not count this year
        b = Loan.objects.create(client=m, amount_borrowed=D(10000), date_borrowed=date(2026, 11, 1))
        Loan.objects.filter(pk=b.pk).update(final_payment_date=date(2027, 1, 5))
        ra = Loan.objects.get(pk=a.pk).row
        earned = dividend.year_figures()["earned"]
        self.assertEqual(earned, ra.interest)
        self.assertGreater(earned, 0)
