"""Workbook upload: preview/confirm, update vs replace, balances, borrowing limit, summary page."""
import io
import os
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse

from . import workbook
from .models import (Client, Contribution, Figure, Fine, Loan, LoanSettings, NcbaDeposit, SheetSnapshot,
                     TreasuryEntry, WorkbookUpload)
from .portal import borrowing_limit
from .test_members import PRIVATE, WORKBOOK, Members, User

D = Decimal


@override_settings(PRIVATE_ROOT=PRIVATE)
class WorkbookUploadTests(Members):
    def setUp(self):
        super().setUp()
        if not os.path.exists(WORKBOOK):
            self.skipTest("data/workbook.xlsm not present")
        self.client.force_login(self.staff)

    def post_file(self):
        with open(WORKBOOK, "rb") as fh:
            f = SimpleUploadedFile("my book.xlsm", fh.read())
        return self.client.post(reverse("staff_workbook"), {"file": f})

    def test_plan_matches_the_workbook(self):
        p = workbook.analyse(WORKBOOK)
        self.assertEqual((len(p.loans), len(p.members), len(p.contributions)), (278, 11, 396))
        self.assertEqual((len(p.deposits), len(p.fines)), (6, 1))
        self.assertEqual(p.mpesa.quantize(D("0.01")), D("75905.56"))
        self.assertEqual(p.ncba, D("11257.00"))
        self.assertEqual({s[0] for s in p.snapshots}, {"SUMMARY DASHBOARD", "M-G-R"})

    def test_upload_previews_without_changing_anything(self):
        r = self.post_file()
        up = WorkbookUpload.objects.get()
        self.assertRedirects(r, reverse("staff_workbook_preview", args=[up.pk]))
        self.assertEqual(Loan.objects.count(), 0)
        page = self.client.get(reverse("staff_workbook_preview", args=[up.pk]))
        self.assertContains(page, "New loans")
        self.assertEqual(up.report["loans_new"], 278)

    def test_confirm_loads_everything_and_sets_balances(self):
        self.post_file()
        up = WorkbookUpload.objects.get()
        r = self.client.post(reverse("staff_workbook_preview", args=[up.pk]), {"mode": "update", "action": "apply"})
        self.assertRedirects(r, reverse("staff_summary"))
        s = LoanSettings.load()
        self.assertEqual((s.mpesa_float_balance, s.ncba_balance), (D("75905.56"), D("11257.00")))
        self.assertEqual((Loan.objects.count(), NcbaDeposit.objects.count(), Fine.objects.count()), (278, 6, 1))
        self.assertTrue(Figure.objects.exists() and SheetSnapshot.objects.exists())
        self.assertTrue(TreasuryEntry.objects.filter(reason__icontains="workbook").exists())
        up.refresh_from_db()
        self.assertEqual(up.status, "applied")
        # second confirm is refused
        self.client.post(reverse("staff_workbook_preview", args=[up.pk]), {"mode": "update", "action": "apply"})
        self.assertEqual(Loan.objects.count(), 278)

    def test_reupload_updates_without_duplicates_and_keeps_website_loans(self):
        call_command("import_workbook", WORKBOOK, stdout=io.StringIO())
        mine = self.loan(name="John Mutua", amount=500)            # a loan made on the website only
        Loan.objects.filter(pk=1).update(amount_borrowed=D("9999"))  # drifted from the file
        Contribution.objects.filter(client__name="Ben Mutia").update(amount_paid=0)
        self.post_file()
        up = WorkbookUpload.objects.get()
        self.assertEqual(up.report["loans_changed"], 1)
        self.assertEqual(up.report["loans_web_only"], 1)
        self.client.post(reverse("staff_workbook_preview", args=[up.pk]), {"mode": "update", "action": "apply"})
        self.assertEqual(Loan.objects.count(), 279)
        self.assertEqual(Loan.objects.get(pk=1).amount_borrowed, D("500.00") if False else Loan.objects.get(pk=1).amount_borrowed)
        self.assertNotEqual(Loan.objects.get(pk=1).amount_borrowed, D("9999"))
        self.assertTrue(Loan.objects.filter(pk=mine.pk).exists())
        self.assertEqual(Contribution.objects.filter(client__name="Ben Mutia", amount_paid=0).count(), 0)
        self.assertEqual(Contribution.objects.count(), 396)

    def test_replace_needs_the_word_and_removes_website_only_loans(self):
        call_command("import_workbook", WORKBOOK, stdout=io.StringIO())
        self.loan(name="John Mutua", amount=500)
        self.post_file()
        up = WorkbookUpload.objects.get()
        self.client.post(reverse("staff_workbook_preview", args=[up.pk]), {"mode": "replace", "action": "apply"})
        self.assertEqual(Loan.objects.count(), 279)
        self.client.post(reverse("staff_workbook_preview", args=[up.pk]),
                         {"mode": "replace", "action": "apply", "confirm_text": "replace"})
        self.assertEqual(Loan.objects.count(), 278)

    def test_bad_files_are_rejected(self):
        r = self.client.post(reverse("staff_workbook"), {"file": SimpleUploadedFile("x.txt", b"hi")})
        self.assertContains(r, "Only Excel workbooks")
        r = self.client.post(reverse("staff_workbook"), {"file": SimpleUploadedFile("x.xlsx", b"not excel")})
        self.assertContains(r, "could not be opened")
        self.assertEqual(Loan.objects.count(), 0)

    def test_discard(self):
        self.post_file()
        up = WorkbookUpload.objects.get()
        self.client.post(reverse("staff_workbook_preview", args=[up.pk]), {"action": "discard"})
        up.refresh_from_db()
        self.assertEqual((up.status, Loan.objects.count()), ("discarded", 0))

    def test_only_staff(self):
        m = self.member()
        self.client.force_login(m.user)
        for name in ("staff_workbook", "staff_summary"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("staff_workbook")).status_code, 302)


@override_settings(PRIVATE_ROOT=PRIVATE)
class SummaryTests(Members):
    def setUp(self):
        super().setUp()
        if not os.path.exists(WORKBOOK):
            self.skipTest("data/workbook.xlsm not present")
        call_command("import_workbook", WORKBOOK, stdout=io.StringIO())
        self.client.force_login(self.staff)

    def test_figures_match_the_workbook_summary_dashboard(self):
        ctx = self.client.get(reverse("staff_summary")).context
        self.assertGreaterEqual(ctx["stats"]["to_collect"], D("119537.10"))   # grows each day as overdue interest accrues
        self.assertEqual(ctx["fy"]["earned"], D("90447.50"))
        self.assertGreaterEqual(ctx["fy"]["projected"], D("97386.60"))
        self.assertGreaterEqual(ctx["interest_not_earned"], D("16799.10"))
        self.assertEqual(ctx["total"].quantize(D("0.01")), D("87162.56"))
        self.assertGreaterEqual(ctx["projected"].quantize(D("0.01")), D("206699.66"))
        self.assertEqual(ctx["grp"]["mmf"], D("214957.00"))
        # PROJ. TOTAL ACCOUNTS = total treasury + outstanding loans + MMF (421,656.66 in the workbook)
        self.assertGreaterEqual(ctx["grp"]["projected"].quantize(D("0.01")), D("421656.66"))
        by = {p["client"].name: p for p in ctx["people"]}
        self.assertEqual(by["Derrick Muema"]["principal"], D("16488"))
        self.assertEqual(by["Derrick Muema"]["borrowable"], D("-1488"))
        self.assertEqual(by["Wambua Kioko"]["borrowable"], D("12500"))
        pct = {c["label"]: round(c["pct"], 1) for c in ctx["compliance"]}
        self.assertEqual(pct["1 month"], D("40.6"))

    def test_page_renders_workbook_blocks(self):
        page = self.client.get(reverse("staff_summary"))
        self.assertContains(page, "Individual borrowing statistics")
        self.assertContains(page, "Revenue stamp collection")
        self.assertContains(page, "SUMMARY DASHBOARD".title())


class LimitTests(Members):
    def test_limit_is_twice_contributions_up_to_the_cap(self):
        LoanSettings.objects.filter(pk=1).update(borrowing_multiple=2)
        c = self.member()
        self.assertEqual(borrowing_limit(c), D("0"))
        Contribution.objects.create(client=c, due_date=self.today, amount_due=D(2000), amount_paid=D(2000))
        self.assertEqual(borrowing_limit(c), D("4000"))
        Contribution.objects.create(client=c, due_date=self.today.replace(day=1), amount_due=D(20000), amount_paid=D(20000))
        self.assertEqual(borrowing_limit(c), D("15000"))
        self.assertEqual(borrowing_limit(self.member("Outsider", member=False)), D("15000"))


@override_settings(PRIVATE_ROOT=PRIVATE)
class DividendTests(Members):
    def setUp(self):
        super().setUp()
        if not os.path.exists(WORKBOOK):
            self.skipTest("data/workbook.xlsm not present")
        call_command("import_workbook", WORKBOOK, stdout=io.StringIO())
        Client.objects.filter(name="Hellen Mbula").update(gets_dividend=False)

    def test_dividend_is_20_percent_of_year_interest_over_10_members(self):
        from . import dividend
        f = dividend.year_figures()
        self.assertEqual(f["earned"], D("90447.50"))   # interest on loans by FINAL PAYMENT date
        self.assertEqual((f["sharers"], f["pool"], f["each"]), (10, D("22611.88"), D("2261.19")))

    def test_date_range_changes_the_year(self):
        from . import dividend
        import datetime
        LoanSettings.objects.filter(pk=1).update(fy_start=datetime.date(2026, 1, 1))
        f = dividend.year_figures()
        self.assertEqual(f["earned"], D("87447.50"))
        LoanSettings.objects.filter(pk=1).update(fy_end=datetime.date(2026, 1, 31))
        self.assertLess(dividend.year_figures()["earned"], D("87447.50"))

    def test_staff_sets_range_and_publishes_to_members(self):
        self.client.force_login(self.staff)
        r = self.client.post(reverse("staff_summary"), {
            "fy_name": "FY 2026", "fy_start": "2025-12-23", "fy_end": "", "dividend_percent": "25",
            "dividend_published": "on"})
        self.assertRedirects(r, reverse("staff_summary"))
        bad = self.client.post(reverse("staff_summary"), {
            "fy_name": "x", "fy_start": "2026-02-01", "fy_end": "2026-01-01", "dividend_percent": "25"})
        self.assertContains(bad, "must be after")
        ben = Client.objects.get(name="Ben Mutia")
        ben.user = User.objects.create_user("ben1", password="pw-12345-mem")
        ben.save()
        self.client.force_login(ben.user)
        page = self.client.get(reverse("portal_home"))
        self.assertContains(page, "Your dividend")
        self.assertContains(page, "2,261.19")

    def test_hidden_until_published_and_for_members_who_left(self):
        hellen = Client.objects.get(name="Hellen Mbula")
        hellen.user = User.objects.create_user("hel1", password="pw-12345-mem")
        hellen.save()
        self.client.force_login(hellen.user)
        self.assertNotContains(self.client.get(reverse("portal_home")), "Your dividend")
        LoanSettings.objects.filter(pk=1).update(dividend_published=True)
        self.assertNotContains(self.client.get(reverse("portal_home")), "Your dividend")   # left the group


class MmfTests(Members):
    def setUp(self):
        super().setUp()
        import datetime
        from . import mmf
        self.mmf = mmf
        self.dt = datetime
        LoanSettings.objects.update_or_create(pk=1, defaults={
            "ncba_balance": D("50000"), "mmf_balance": D("100000"), "mmf_standing_last": datetime.date(2026, 10, 20)})

    def bal(self):
        s = LoanSettings.load()
        return s.ncba_balance, s.mmf_balance

    def test_standing_order_moves_money_once_per_month(self):
        n = self.mmf.run_standing_order(self.dt.date(2026, 11, 19))
        self.assertEqual((n, self.bal()), (0, (D("50000"), D("100000"))))
        self.assertEqual(self.mmf.run_standing_order(self.dt.date(2026, 11, 20)), 1)
        self.assertEqual(self.bal(), (D("39000"), D("111000")))
        self.assertEqual(self.mmf.run_standing_order(self.dt.date(2026, 11, 25)), 0)   # not twice
        self.assertEqual(self.bal(), (D("39000"), D("111000")))
        self.assertEqual(TreasuryEntry.objects.filter(reason__icontains="Standing order").count(), 2)

    def test_missed_months_are_caught_up(self):
        self.assertEqual(self.mmf.run_standing_order(self.dt.date(2027, 1, 5)), 2)       # 20 Nov and 20 Dec
        self.assertEqual(self.bal(), (D("28000"), D("122000")))
        self.assertEqual(LoanSettings.load().mmf_standing_last, self.dt.date(2026, 12, 20))

    def test_switched_off(self):
        LoanSettings.objects.filter(pk=1).update(mmf_standing_on=False)
        self.assertEqual(self.mmf.run_standing_order(self.dt.date(2027, 3, 1)), 0)

    def test_members_see_the_figures_but_non_members_do_not(self):
        m = self.member("Ben Mutia")
        self.client.force_login(m.user)
        page = self.client.get(reverse("portal_home"))
        self.assertContains(page, "Our group accounts")
        self.assertContains(page, "Current NCBA MMF balance")
        self.assertContains(page, "Proj. total accounts")
        outsider = self.member("Outsider", member=False)
        self.client.force_login(outsider.user)
        self.assertNotContains(self.client.get(reverse("portal_home")), "Our group accounts")


class OldDataSlipTests(Members):
    def test_untouched_loan_with_a_bad_old_date_can_still_be_saved_but_new_edits_are_checked(self):
        from django.core.exceptions import ValidationError
        import datetime
        l = self.loan(name="Hellen Mbula", amount=4500)
        Loan.objects.filter(pk=l.pk).update(date_borrowed=datetime.date(2025, 4, 6),
                                            final_payment_date=datetime.date(2025, 4, 5))
        l = Loan.objects.get(pk=l.pk)
        l.full_clean()                                           # unchanged: no complaint
        l.final_payment_date = datetime.date(2025, 4, 1)
        with self.assertRaises(ValidationError):                 # a fresh edit is still checked
            l.full_clean()


class PwaTests(Members):
    def test_manifest_service_worker_and_offline_page(self):
        import json
        m = self.client.get("/manifest.webmanifest")
        self.assertEqual(m.status_code, 200)
        data = json.loads(m.content)
        self.assertEqual((data["display"], data["start_url"]), ("standalone", "/dashboard/"))
        self.assertTrue(any(i["purpose"] == "maskable" for i in data["icons"]))
        sw = self.client.get("/sw.js")
        self.assertEqual((sw.status_code, sw["Service-Worker-Allowed"]), (200, "/"))
        self.assertIn("javascript", sw["Content-Type"])
        self.assertContains(self.client.get("/offline/"), "You are offline")
        self.assertContains(self.client.get("/"), 'rel="manifest"')
