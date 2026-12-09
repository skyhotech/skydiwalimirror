import io
import shutil
import tempfile
from datetime import datetime, timedelta, timezone as utc

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from unittest import skipUnless

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from pypdf import PdfReader, PdfWriter

from .extract import ocr_available

from unittest.mock import patch

from .throttles import RepeatThrottle
from .models import Branch, Customer, CustomerEvent, InvoiceSubmission, Mirror, SpinItem

MEDIA = tempfile.mkdtemp()
IMEI = "490154203237518"
OTHER_IMEI = "356938035643809"


def bill_text(phone, imei, invoice=None, name="Asha", product="Phone 15"):
    return (
        f"TAX INVOICE\nInvoice No : {invoice or 'INV-' + imei}\nBilled To,\n{name}\nPh: {phone}\n"
        f"{product}\nIMEI NO: {imei}\nNet Total 1 24,999.00\n"
    )


def text_pdf(text):
    """A one-page PDF whose text layer holds `text`."""
    lines = "".join(f"({l.replace('(', '').replace(')', '')}) Tj T*\n" for l in text.splitlines())
    stream = f"BT /F1 11 Tf 40 800 Td 14 TL\n{lines}ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
    ]
    out, offsets = "%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode()


def jpeg(name="selfie.jpg"):
    out = io.BytesIO()
    Image.new("RGB", (640, 800), (180, 120, 90)).save(out, "JPEG")
    return SimpleUploadedFile(name, out.getvalue(), content_type="image/jpeg")


@override_settings(MEDIA_ROOT=MEDIA, STUDIO_URL="https://studio.example", MATCH_INVOICE_DETAILS=True)
class BranchFlowTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()  # rate-limit counters
        # Tests repeat actions instantly; the 5-second guard has its own test.
        patcher = patch.object(RepeatThrottle, "get_rate", lambda self: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.branch = Branch.objects.create(name="Anna Nagar")
        self.staff = User.objects.create_user("staff@sky.in", password="x", is_staff=True)

    def test_replacing_spin_item_image_updates_admin_and_public_wheel_urls(self):
        from rest_framework.test import APIClient

        from .serializers import wheel_items

        item = SpinItem.objects.create(name="Wheel gift", image=jpeg("gift.jpg"))
        endpoint = f"/api/admin/spin-items/{item.pk}/"
        self.client.force_login(self.staff)
        previous_url = self.client.get(endpoint).json()["image"]
        admin = APIClient()
        admin.force_authenticate(user=self.staff)
        response = admin.patch(endpoint, {"image": jpeg("gift.jpg")}, format="multipart")
        self.assertEqual(response.status_code, 200, response.data)
        current_url = response.json()["image"]
        self.assertNotEqual(current_url, previous_url)
        self.assertEqual(self.client.get(endpoint).json()["image"], current_url)
        item.refresh_from_db()
        self.assertEqual(wheel_items([item])[0]["image"], current_url)

        self.client.logout()
        response = self.client.get(current_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertTrue(b"".join(response.streaming_content).startswith(b"\xff\xd8"))
        self.assertEqual(self.client.get(previous_url).status_code, 404)
        self.assertEqual(self.client.get(item.image.url).status_code, 403)
        self.assertEqual(self.client.get(current_url.replace(item.slug, "different-gift")).status_code, 404)

    def check(self, phone="9845011111", imei=IMEI, **extra):
        body = {
            "name": "Asha", "phone": phone, "product_details": "Phone 15", "imei": imei,
            "invoice_number": f"INV-{imei}", "bill_value": "24999.00",
            "branch": "anna-nagar", "blur_score": 200, **extra,
        }
        # The text Django read from the invoice (ManagerScan), by its scan id.
        text = body.pop("ocr_text", None) or bill_text(phone, imei)
        scan = f"test-{len(text)}-{hash(text) & 0xffff}"
        cache.set(f"invoice-scan:{scan}", text, 600)
        body["scan"] = scan
        if "scan_override" in body:
            body["scan"] = body.pop("scan_override")
        return self.client.post("/api/manager/check/", body)

    def token(self, res):
        return res.json()["link"].split("spin=")[1]

    def accept(self, token, **body):
        return self.client.post("/api/customers/terms/", {"token": token, "accept": True, **body},
                                content_type="application/json")

    def spin(self, token, accept=True):
        if accept:
            self.accept(token)
        return self.client.post(
            "/api/customers/spin/", {"token": token}, content_type="application/json"
        )

    def test_slug_and_link_are_generated(self):
        self.assertEqual(self.branch.slug, "anna-nagar")
        self.client.force_login(self.staff)
        data = self.client.get("/api/admin/branches/").json()
        links = [b["link"] for b in data]
        self.assertIn("https://studio.example/?branch=anna-nagar", links)

    def test_abandoned_is_a_failed_check_or_an_unsent_link(self):
        self.client.force_login(self.staff)
        self.check(ocr_text="Invoice No : WRONG1")
        data = self.client.get("/api/admin/customers/abandoned/").json()
        self.assertEqual(data["check_failed"][0]["detail"]["name"], "Asha")
        self.assertEqual(self.client.get("/api/admin/stats/").json()["abandoned"], 1)
        self.check()  # the retry passes: now only the link is outstanding
        data = self.client.get("/api/admin/customers/abandoned/").json()
        self.assertEqual((len(data["check_failed"]), len(data["link_not_sent"])), (0, 1))
        self.client.post("/api/manager/sent/", {"phone": "9845011111"})
        self.assertEqual(self.client.get("/api/admin/stats/").json()["abandoned"], 0)

    def test_admin_image_links_stay_on_the_current_site(self):
        Customer.objects.create(phone="9845022222", session="s", poster="customers/p.jpg")
        self.client.force_login(self.staff)
        row = self.client.get("/api/admin/customers/").json()["results"][0]
        self.assertEqual(row["poster"], "/media/customers/p.jpg")

    def price_bands(self):
        SpinItem.objects.all().delete()
        SpinItem.objects.create(name="Stand", min_bill=0, max_bill=9999)
        SpinItem.objects.create(name="Speaker", min_bill=10000, max_bill=19999)
        SpinItem.objects.create(name="Watch", min_bill=20000)

    def test_bill_decides_the_gift(self):
        self.price_bands()
        token = self.token(self.check())  # bill 24,999
        link = self.client.get(f"/api/customers/link/{token}/").json()
        # Every gift is on the wheel; the bill still decides the prize.
        self.assertEqual([i["label"] for i in link["items"]], ["Stand", "Speaker", "Watch"])
        self.assertEqual(self.spin(token).json()["reward"], "watch")

    def test_bill_in_a_gap_gets_the_range_below(self):
        self.price_bands()
        SpinItem.objects.filter(name="Watch").update(min_bill=30000)
        self.assertEqual([i.name for i in SpinItem.for_bill(25000)], ["Speaker"])
        self.assertEqual([i.name for i in SpinItem.for_bill(500)], ["Stand"])

    def test_admin_manages_spin_items(self):
        self.client.force_login(self.staff)
        res = self.client.post("/api/admin/spin-items/", {"name": "TV", "min_bill": 50000, "max_bill": 100})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/admin/spin-items/", {"name": "TV", "min_bill": 50000})
        self.assertEqual(res.status_code, 201)
        url = f"/api/admin/spin-items/{res.json()['id']}/"
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.client.logout()
        self.assertEqual(self.client.get("/api/admin/spin-items/").status_code, 403)

    def test_journey_steps_list_their_customers(self):
        self.spin(self.token(self.check()))
        self.check("bad")
        self.client.force_login(self.staff)
        spun = self.client.get("/api/admin/customers/?reached=spun").json()["results"]
        self.assertEqual(len(spun), 1)
        self.assertEqual(self.client.get("/api/admin/customers/?reached=shared").json()["count"], 0)
        self.assertEqual(len(self.client.get("/api/admin/customers/failed/").json()), 1)

    def test_highest_branch_by_bill_value(self):
        self.check()
        self.client.force_login(self.staff)
        top = self.client.get("/api/admin/stats/").json()["branch_sales"][0]
        self.assertEqual((top["name"], float(top["value"]), top["n"]), ("Anna Nagar", 24999.0, 1))

    def test_branch_cards_rank_and_show_the_journey(self):
        self.spin(self.token(self.check()))
        self.client.force_login(self.staff)
        top = self.client.get("/api/admin/branches/").json()[0]
        self.assertEqual((top["name"], top["customer_count"], top["journey"]["spun"]), ("Anna Nagar", 1, 1))
        self.assertEqual(float(top["sales"]), 24999.0)

    def test_starting_gifts_have_pictures(self):
        self.client.force_login(self.staff)
        rows = self.client.get("/api/admin/spin-items/").json()
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["image"].startswith("/static/mirrors/rewards/") for r in rows))

    def test_second_spin_stops_at_the_middleware(self):
        token = self.token(self.check())
        first = self.spin(token).json()["reward"]
        again = self.spin(token).json()
        self.assertEqual(again, {"reward": first, "next": "review"})
        link = self.client.get(f"/api/customers/link/{token}/").json()
        self.assertEqual((link["next"], link["poster"]), ("review", None))
        Customer.objects.update(poster="customers/p.jpg")
        link = self.client.get(f"/api/customers/link/{token}/").json()
        self.assertEqual((link["next"], link["poster"]), ("share", "/media/customers/p.jpg"))

    def review(self, token, **body):
        return self.client.post("/api/customers/review/", {"token": token, **body},
                                content_type="application/json")

    def test_rating_and_review_come_after_the_spin(self):
        token = self.token(self.check())
        self.assertEqual(self.review(token, rating=5).status_code, 400)  # not spun yet
        self.spin(token)
        self.assertEqual(self.review(token, rating=6).status_code, 400)
        self.assertEqual(self.review(token, rating=4, review="Great").json(), {"next": "mirror"})
        c = Customer.objects.get()
        self.assertEqual((c.rating, c.review), (4, "Great"))
        self.client.force_login(self.staff)
        stats = self.client.get("/api/admin/stats/").json()
        self.assertEqual((stats["rating"]["avg"], stats["reviews"][0]["review"]), (4.0, "Great"))

    def test_terms_come_first_and_store_the_instagram_id(self):
        token = self.token(self.check())
        self.assertEqual(self.client.get(f"/api/customers/link/{token}/").json()["next"], "terms")
        self.assertEqual(self.spin(token, accept=False).status_code, 400)
        self.assertEqual(self.accept(token, video_review=True).status_code, 400)  # no ID
        res = self.accept(token, video_review=True, instagram_id="@asha.k")
        self.assertEqual(res.json(), {"next": "spin"})
        c = Customer.objects.get()
        self.assertEqual((c.video_review, c.instagram_id), (True, "asha.k"))
        self.assertTrue(c.terms_accepted_at)

    def test_shares_are_counted_per_platform(self):
        token = self.token(self.check())
        for kind in ("shared_whatsapp", "shared_whatsapp", "shared_instagram"):
            self.client.post("/api/customers/event/", {"token": token, "kind": kind},
                             content_type="application/json")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/api/admin/stats/").json()["shares"],
                         {"whatsapp": 2, "instagram": 1})
        row = self.client.get("/api/admin/customers/").json()["results"][0]
        self.assertEqual(row["shared_on"], {"whatsapp": 2, "instagram": 1})

    def test_live_visitors_are_counted(self):
        for visitor in ("a", "b", "a"):
            self.client.post("/api/live/", {"id": visitor}, content_type="application/json")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/api/admin/stats/").json()["live"], 2)

    def test_the_same_action_twice_within_5_seconds_is_refused(self):
        token = self.token(self.check())
        with patch.object(RepeatThrottle, "get_rate", lambda self: "1/5s"):
            self.assertEqual(self.accept(token).status_code, 200)
            self.assertEqual(self.accept(token).status_code, 429)
            body = {"token": token, "kind": "shared_more"}
            ok = self.client.post("/api/customers/event/", body, content_type="application/json")
            self.assertEqual(ok.status_code, 200)  # a different action is fine

    def test_server_status_is_staff_only_and_lists_live_users(self):
        self.client.post("/api/live/", {"id": "v1", "role": "customer", "screen": "terms"},
                         content_type="application/json")
        self.assertEqual(self.client.get("/api/admin/server/").status_code, 403)
        self.client.force_login(self.staff)
        data = self.client.get("/api/admin/server/").json()
        self.assertGreater(data["disk"]["total"], 0)
        self.assertGreater(data["cpu"]["cores"], 0)
        self.assertEqual([(v["role"], v["screen"]) for v in data["live"]], [("customer", "terms")])

    def test_bills_below_10000_get_no_link(self):
        res = self.check(bill_value="9999.99")
        self.assertEqual(res.status_code, 400)
        self.assertIn("below ₹10,000", res.json()["bill_value"][0])
        self.assertFalse(Customer.objects.exists())
        self.assertEqual(self.check(bill_value="10000").status_code, 200)

    def test_scan_reads_a_text_pdf_and_the_check_uses_that_reading(self):
        pdf = SimpleUploadedFile("bill.pdf", text_pdf(bill_text("9845011111", IMEI)), "application/pdf")
        res = self.client.post("/api/manager/scan/", {"invoice": pdf})
        self.assertEqual(res.status_code, 200)
        self.assertIn(IMEI, res.json()["text"])
        body = {
            "name": "Asha", "phone": "9845011111", "product_details": "Phone 15", "imei": IMEI,
            "invoice_number": f"INV-{IMEI}", "bill_value": "24999.00", "branch": "anna-nagar",
            "blur_score": 200, "scan": res.json()["scan"],
        }
        wrong = self.client.post("/api/manager/check/", {**body, "bill_value": "50000"})
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("bill_value", wrong.json())
        self.assertFalse(Customer.objects.filter(phone=body["phone"]).exists())
        self.assertEqual(self.client.post("/api/manager/check/", body).status_code, 200)
        customer = Customer.objects.get(phone=body["phone"])
        self.assertLess(customer.invoice_image.size, 200_000)
        with Image.open(customer.invoice_image) as proof:
            self.assertEqual(proof.format, "JPEG")
        self.assertEqual(self.client.get(customer.invoice_image.url).status_code, 403)
        self.client.force_login(self.staff)
        response = self.client.get(customer.invoice_image.url)
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "image/jpeg")
        self.assertIn("no-store", response.headers["Cache-Control"])

    @override_settings(MATCH_INVOICE_DETAILS=False)
    def test_submitted_corrections_without_a_branch_save_the_complete_invoice_pdf(self):
        writer = PdfWriter()
        writer.append(io.BytesIO(text_pdf(bill_text("9845011111", IMEI))))
        writer.add_blank_page(width=612, height=792)
        pdf = io.BytesIO()
        writer.write(pdf)
        scan = self.client.post("/api/manager/scan/", {
            "invoice": SimpleUploadedFile("two-page-invoice.pdf", pdf.getvalue(), "application/pdf")
        })
        self.assertEqual(scan.status_code, 200, scan.data)
        data = {
            "name": "Corrected Name", "phone": "9845011111", "email": "asha@example.test",
            "product_details": "Corrected product", "invoice_number": "CORRECTED001",
            "bill_value": "50000.00", "blur_score": 200, "scan": scan.json()["scan"],
        }
        invalid = self.client.post("/api/manager/check/", {**data, "email": "invalid-email"})
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("email", invalid.data)
        self.assertFalse(InvoiceSubmission.objects.exists())
        response = self.client.post("/api/manager/check/", data)
        self.assertEqual(response.status_code, 200, response.data)
        customer = Customer.objects.get(phone="9845011111")
        self.assertEqual(customer.invoice_number, "CORRECTED001")
        self.assertIsNone(customer.imei)
        self.assertIsNone(customer.branch)
        self.assertEqual(customer.bill_value, 50000)
        self.assertLess(customer.invoice_image.size, 200_000)

        url = f"/api/admin/customers/{customer.pk}/invoice-pdf/"
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.staff)
        response = self.client.get(url)
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "application/pdf")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("inline", response.headers["Content-Disposition"])
        document = b"".join(response.streaming_content)
        self.assertLess(len(document), 200_000)
        self.assertEqual(len(PdfReader(io.BytesIO(document)).pages), 2)

        pdf_path = customer.invoice_image.name.removesuffix(".jpg") + ".pdf"
        storage = customer.invoice_image.storage
        self.assertTrue(storage.exists(pdf_path))
        with self.captureOnCommitCallbacks(execute=True):
            deleted = self.client.delete(f"/api/admin/customers/{customer.pk}/")
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(storage.exists(pdf_path))
        self.assertEqual(InvoiceSubmission.objects.count(), 1)

    @override_settings(MATCH_INVOICE_DETAILS=False)
    def test_invoice_filename_is_reserved_only_after_successful_check(self):
        scanned = []
        for filename in ("COUNTER-123.PDF", "counter-123.pdf"):
            invoice = text_pdf(bill_text("9845011111", IMEI))
            res = self.client.post("/api/manager/scan/", {
                "invoice": SimpleUploadedFile(filename, invoice, "application/pdf")
            })
            self.assertEqual(res.status_code, 200, res.data)
            scanned.append(res.json()["scan"])
        data = {
            "name": "Asha", "phone": "9845011111", "product_details": "Phone 15",
            "invoice_number": "INVOICE-123", "bill_value": "24999", "branch": "anna-nagar",
            "blur_score": 200,
        }
        rejected = self.client.post("/api/manager/check/", {
            **data, "scan": scanned[0], "email": "invalid-email",
        })
        self.assertEqual(rejected.status_code, 400)
        self.assertFalse(InvoiceSubmission.objects.exists())
        accepted = self.client.post("/api/manager/check/", {**data, "scan": scanned[0]})
        self.assertEqual(accepted.status_code, 200, accepted.data)
        duplicate = self.client.post("/api/manager/check/", {
            **data, "scan": scanned[1], "phone": "9845022222", "invoice_number": "DIFFERENT-123",
        })
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(Customer.objects.count(), 1)
        again = self.client.post("/api/manager/scan/", {
            "invoice": SimpleUploadedFile("Counter-123.pdf", b"not read again", "application/pdf")
        })
        self.assertEqual(again.status_code, 409)

    def test_admin_loads_private_images_from_server_storage(self):
        customer = Customer.objects.create(session="media-route", spin_token="sample-owner-token")
        customer.poster_thumb.save("thumb.jpg", jpeg("thumb.jpg"))
        customer.whatsapp_proof.save("proof.jpg", jpeg("proof.jpg"))
        poster_proofs = ("wa_poster1", "wa_poster2", "wa_poster3", "ig_poster1", "ig_poster2", "ig_poster3")
        proof_fields = [("whatsapp_proof", customer.whatsapp_proof)]
        for name in poster_proofs:
            field = getattr(customer, name)
            field.save(f"{name}.jpg", jpeg(f"{name}.jpg"))
            proof_fields.append((name, field))

        images = [("poster_thumb", customer.poster_thumb), *proof_fields]
        for _, field in images:
            self.assertEqual(self.client.get(field.url).status_code, 403)
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {customer.spin_token}"}
        response = self.client.get(customer.poster_thumb.url, **bearer)
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        for _, field in proof_fields:
            self.assertEqual(self.client.get(field.url, **bearer).status_code, 403)

        self.client.force_login(self.staff)
        detail = self.client.get(f"/api/admin/customers/{customer.pk}/").json()
        for name, field in images:
            self.assertEqual(detail[name], field.url)
            response = self.client.get(detail[name])
            self.addCleanup(response.close)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertTrue(b"".join(response.streaming_content).startswith(b"\xff\xd8"))

    def test_legacy_invoice_preview_can_be_opened_as_a_one_page_pdf(self):
        customer = Customer.objects.create(session="legacy-invoice")
        customer.invoice_image.save("legacy.jpg", jpeg("legacy.jpg"))
        self.client.force_login(self.staff)
        response = self.client.get(f"/api/admin/customers/{customer.pk}/invoice-pdf/")
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        document = b"".join(response.streaming_content)
        self.assertLess(len(document), 200_000)
        self.assertEqual(len(PdfReader(io.BytesIO(document)).pages), 1)

    def test_customer_period_filters_use_indian_calendar_dates(self):
        day = datetime(2026, 11, 18, 18, 30, tzinfo=utc.utc)  # Nov 19 starts in India
        deepam = Mirror.objects.create(name="Karthigai Deepam")
        today = Customer.objects.create(name="Today", session="today")
        older = Customer.objects.create(name="Older", session="older", mirror=deepam)
        Customer.objects.filter(pk=today.pk).update(created_at=day)
        Customer.objects.filter(pk=older.pk).update(created_at=day - timedelta(seconds=1))
        self.client.force_login(self.staff)
        url = "/api/admin/customers/"
        with patch("django.utils.timezone.now", return_value=day):
            self.assertEqual(self.client.get(url, {"period": "today"}).json()["count"], 1)
        data = self.client.get(url, {"season": "karthigai"}).json()
        self.assertEqual([c["name"] for c in data["results"]], ["Older"])
        dates = {"date_from": "2026-11-18", "date_to": "2026-11-18"}
        data = self.client.get(url, dates).json()
        self.assertEqual([c["name"] for c in data["results"]], ["Older"])
        exported = b"".join(self.client.get(url + "export/", dates).streaming_content)
        self.assertIn(b"Older", exported)
        self.assertNotIn(b"Today", exported)
        self.assertEqual(self.client.get(url, {"date_from": "2026-11-31"}).status_code, 400)

    def test_an_unknown_scan_is_refused(self):
        res = self.check(scan_override="nope")
        self.assertIn("upload the invoice again", res.json()["invoice_image"][0])

    def test_invoice_number_prefix_slip_is_fixed(self):
        from .extract import normalize_invoice_number

        self.assertEqual(normalize_invoice_number("S12627CHE1041"), "SI2627CHE1041")
        self.assertEqual(normalize_invoice_number(" si2627vlr31054 "), "SI2627VLR31054")
        self.assertEqual(normalize_invoice_number("INV-12345"), "INV-12345")

    @skipUnless(ocr_available(), "needs the tesseract-ocr package")
    def test_a_photo_is_enhanced_and_read(self):
        from .extract import extract_text

        image = Image.new("RGB", (900, 260), (205, 205, 200))
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=34)
        draw.text((30, 40), "Invoice No : SI2627CHE1041", fill=(70, 70, 70), font=font)
        draw.text((30, 140), f"IMEI NO: {IMEI}", fill=(70, 70, 70), font=font)
        out = io.BytesIO()
        image.filter(ImageFilter.GaussianBlur(1)).save(out, "JPEG", quality=60)
        text = extract_text(out.getvalue(), "bill.jpg")
        self.assertIn(IMEI, text.replace(" ", ""))

    def test_share_journey_profile_open_shared_and_post_link(self):
        token = self.token(self.check())
        post = lambda path, body: self.client.post(path, {"token": token, **body}, content_type="application/json")
        self.assertEqual(post("/api/customers/profile/", {"platform": "instagram", "handle": "https://instagram.com/asha.k/"}).json(), {"handle": "asha.k"})
        self.assertEqual(post("/api/customers/profile/", {"platform": "facebook", "handle": "bad"}).status_code, 400)
        post("/api/customers/profile/", {"platform": "facebook", "handle": "https://facebook.com/asha.k"})
        post("/api/customers/event/", {"kind": "share_opened_instagram"})
        post("/api/customers/event/", {"kind": "shared_instagram"})
        self.assertEqual(post("/api/customers/event/", {"kind": "posted_instagram"}).status_code, 400)
        post("/api/customers/event/", {"kind": "posted_instagram", "url": "https://www.instagram.com/p/abc123/"})
        self.client.force_login(self.staff)
        stats = self.client.get("/api/admin/stats/").json()
        self.assertEqual((stats["share_opened"], stats["shares"], stats["posted"]),
                         ({"instagram": 1}, {"instagram": 1}, {"instagram": 1}))
        row = self.client.get("/api/admin/customers/").json()["results"][0]
        self.assertEqual(row["posts"], [{"platform": "instagram", "url": "https://www.instagram.com/p/abc123/"}])
        self.assertEqual((row["instagram_id"], row["facebook_profile"]), ("asha.k", "https://facebook.com/asha.k"))

    def test_phone_imei_is_checked_against_the_bill(self):
        bad = self.check(imei="490154203237519")  # fails the IMEI check
        self.assertIn("not valid", bad.json()["imei"][0])
        res = self.check(imei=OTHER_IMEI, ocr_text=bill_text("9845011111", IMEI, "SI2627VLR31054"),
                         invoice_number="SI2627VLR31054")
        self.assertIn("IMEI", res.json()["invoice_image"][0])
        missing = self.check(imei="", ocr_text=bill_text("9845011111", IMEI, "SI2627VLR31054"),
                             invoice_number="SI2627VLR31054")
        self.assertIn("Enter the IMEI", missing.json()["imei"][0])

    def test_a_bill_without_a_phone_imei_needs_none(self):
        text = bill_text("9845011111", "P-12568801-D", "SI2627VLR31054")  # a TV's serial
        res = self.check(imei="", invoice_number="SI2627VLR31054", ocr_text=text)
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(Customer.objects.get().imei)  # stored as NULL

    def test_admin_approves_a_rejection_with_corrections(self):
        self.check(invoice_number="SI2627VLR31099", ocr_text=bill_text("9845011111", IMEI, "SI2627VLR31054"))
        self.client.force_login(self.staff)
        rows = self.client.get("/api/admin/rejections/").json()
        self.assertEqual(len(rows), 1)
        self.assertIn("SI2627VLR31054", rows[0]["detail"]["ocr_text"])
        body = {"name": "Asha K", "phone": "9845011111", "product_details": "Phone 15",
                "imei": IMEI, "invoice_number": "SI2627VLR31054", "bill_value": "24999",
                "branch": "anna-nagar"}
        res = self.client.post(f"/api/admin/rejections/{rows[0]['id']}/approve/", body,
                               content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertIn("?spin=", res.json()["link"])
        c = Customer.objects.get()
        self.assertEqual((c.name, c.invoice_number), ("Asha K", "SI2627VLR31054"))
        self.assertEqual(self.client.get("/api/admin/rejections/").json(), [])
        self.assertEqual(c.events.get(kind="checked").detail["approved_by"], "staff@sky.in")

    def test_dismissed_rejections_leave_the_list(self):
        self.check(invoice_number="SI2627VLR31099", ocr_text=bill_text("9845011111", IMEI, "SI2627VLR31054"))
        self.client.force_login(self.staff)
        pk = self.client.get("/api/admin/rejections/").json()[0]["id"]
        self.client.post(f"/api/admin/rejections/{pk}/dismiss/")
        self.assertEqual(self.client.get("/api/admin/rejections/").json(), [])

    def test_rejections_are_staff_only(self):
        self.assertEqual(self.client.get("/api/admin/rejections/").status_code, 403)

    def test_a_mismatch_says_what_the_bill_shows(self):
        text = bill_text("7695837705", IMEI, "SI2627RPT-12260")
        res = self.check(invoice_number="SI2627RPT-12261", ocr_text=text)
        message = res.json()["invoice_image"][0]
        self.assertIn("invoice number", message)
        self.assertIn("The bill shows invoice number SI2627RPT-12260", message)
        self.assertIn("mobile number 7695837705", message)

    def test_imei_run_into_the_next_column_is_still_found(self):
        from .serializers import invoice_imeis

        # Seen on a real PDF: IMEI 860209082539285 followed directly by HSN 85171300.
        self.assertEqual(invoice_imeis("BLUE MOBILEIMEI NO: 86020908253928585171300"), ["860209082539285"])

    def test_a_qr_poster_or_box_photo_is_not_an_invoice(self):
        poster = "SKY Dream Karthigai Deepam\nscan the QR code or open this link:\nhttps://example/?branch=x"
        res = self.check(ocr_text=poster)
        self.assertIn("doesn't look like a SKY invoice", res.json()["invoice_image"][0])

    def test_dual_sim_phone_matches_either_imei(self):
        from .serializers import _same_phone

        # Real case: the box showed …190644, the bill listed the second IMEI …190651.
        self.assertTrue(_same_phone("867335086190644", "867335086190651"))
        self.assertFalse(_same_phone("867335086190644", "867335086290651"))  # other phone
        self.assertFalse(_same_phone("356938035643809", "867335086190651"))  # other model

    def test_missing_scan_asks_to_upload_again(self):
        res = self.check(scan_override="")
        self.assertIn("upload the invoice again", res.json()["scan"][0])

    def test_gift_unlocks_only_after_instagram_link_and_whatsapp(self):
        token = self.token(self.check())
        post = lambda body: self.client.post("/api/customers/event/", {"token": token, **body}, content_type="application/json")
        self.assertEqual(post({"kind": "gift_unlocked"}).status_code, 400)
        self.assertEqual(post({"kind": "posted_instagram", "url": "https://example.com/x"}).status_code, 400)
        self.assertEqual(post({"kind": "posted_instagram", "url": "https://www.instagram.com/reel/C1a2b3/"}).status_code, 200)
        self.assertEqual(post({"kind": "gift_unlocked"}).status_code, 400)  # WhatsApp still to do
        self.assertEqual(post({"kind": "posted_whatsapp"}).status_code, 400)  # needs a screenshot
        res = self.client.post("/api/customers/whatsapp-proof/", {"token": token, "screenshot": jpeg("status.jpg")})
        self.assertEqual(res.json(), {"status": "pending"})
        self.assertEqual(post({"kind": "gift_unlocked"}).status_code, 400)  # staff haven't verified yet
        c = Customer.objects.get()
        self.client.force_login(self.staff)
        res = self.client.post(f"/api/admin/customers/{c.pk}/whatsapp-verify/", {"verified": True},
                               content_type="application/json")
        self.assertEqual(res.json(), {"status": "verified"})
        self.assertEqual(self.client.get(f"/api/customers/whatsapp-proof/?token={token}").json()["status"], "verified")
        self.assertEqual(post({"kind": "gift_unlocked"}).status_code, 400)  # Instagram follow not proven yet
        self.client.post("/api/customers/follow-proof/", {"token": token, "screenshot": jpeg("follow.jpg")})
        self.client.post(f"/api/admin/customers/{c.pk}/follow-verify/", {"verified": True}, content_type="application/json")
        progress = self.client.get(f"/api/customers/follow-proof/?token={token}").json()["progress"]
        self.assertEqual((progress["instagram_follow"], progress["ready"]), ("verified", True))
        self.assertEqual(post({"kind": "gift_unlocked"}).status_code, 200)
        row = self.client.get("/api/admin/sharers/whatsapp/").json()["results"][0]
        self.assertEqual(row["screenshot_status"], "verified")

    def test_admin_lists_video_review_customers(self):
        token = self.token(self.check())
        self.accept(token, video_review=True, instagram_id="asha.k")
        Customer.objects.create(session="no-video", phone="9845022222")
        self.client.force_login(self.staff)
        rows = self.client.get("/api/admin/customers/?video=1").json()["results"]
        self.assertEqual([(r["phone"], r["instagram_id"]) for r in rows], [("9845011111", "asha.k")])

    def test_admin_sharer_profiles_per_platform(self):
        token = self.token(self.check())
        ev = lambda body: self.client.post("/api/customers/event/", {"token": token, **body}, content_type="application/json")
        self.accept(token, video_review=True, instagram_id="asha.k")
        for kind in ("share_opened_instagram", "shared_instagram", "shared_instagram"):
            ev({"kind": kind})
        ev({"kind": "posted_instagram", "url": "https://www.instagram.com/p/abc123/"})
        ev({"kind": "shared_whatsapp"})
        self.client.force_login(self.staff)
        ig = self.client.get("/api/admin/sharers/instagram/").json()
        self.assertEqual(ig["count"], 1)
        row = ig["results"][0]
        self.assertEqual((row["instagram_id"], row["shares"], row["proof"]), ("asha.k", 2, "https://www.instagram.com/p/abc123/"))
        wa = self.client.get("/api/admin/sharers/whatsapp/").json()["results"][0]
        self.assertEqual((wa["shares"], wa["proof"]), (1, ""))
        self.client.logout()
        self.assertEqual(self.client.get("/api/admin/sharers/instagram/").status_code, 403)

    def test_excel_branches_are_seeded(self):
        self.assertEqual(Branch.objects.exclude(name="Anna Nagar").count(), 31)
        self.assertTrue(Branch.objects.filter(slug="thiruvannamalai-1").exists())

    def test_check_files_the_customer_and_returns_a_link(self):
        res = self.check()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["link"].startswith("https://studio.example/?spin="))
        c = Customer.objects.get(phone="9845011111")
        self.assertEqual((c.branch, c.branch_name, c.imei), (self.branch, "Anna Nagar", IMEI))
        self.assertFalse(c.invoice_image or c.selfie)

    def test_invoice_text_must_match_and_failures_are_tracked(self):
        res = self.check(ocr_text="Invoice No : X123\nBilled To,\nAsha\nNet Total 100.00")
        self.assertEqual(res.status_code, 400)
        self.assertIn("invoice number", res.json()["invoice_image"][0])
        self.assertEqual(CustomerEvent.objects.get().kind, "check_failed")

    def test_labelled_invoice_number_must_match_exactly(self):
        text = bill_text("9845011111", IMEI, "SI2627VLR31054")
        ok = self.check(invoice_number="SI2627VLR31054", ocr_text=text)
        self.assertEqual(ok.status_code, 200)
        bad = self.check(invoice_number="SI2627VLR31055", ocr_text=text)
        self.assertEqual(bad.status_code, 400)

    def test_scanner_letter_mixups_still_match(self):
        res = self.check(ocr_text=bill_text("9845011111", IMEI, f"lNV-{IMEI.replace('0', 'O')}"))
        self.assertEqual(res.status_code, 200)

    def test_changed_details_replace_the_link(self):
        first = self.token(self.check())
        second = self.token(self.check(
            product_details="Phone 16", ocr_text=bill_text("9845011111", IMEI, product="Phone 16")
        ))
        self.assertNotEqual(first, second)
        self.assertEqual(self.spin(first).status_code, 404)
        self.assertEqual(Customer.objects.get().link_version, 2)

    def test_journey_is_tracked_for_the_admin(self):
        token = self.token(self.check())
        self.client.post("/api/manager/sent/", {"phone": "9845011111"})
        self.client.get(f"/api/customers/link/{token}/")
        self.spin(token)
        self.client.post("/api/customers/event/", {"token": token, "kind": "shared_whatsapp"},
                         content_type="application/json")
        self.client.force_login(self.staff)
        c = Customer.objects.get()
        data = self.client.get(f"/api/admin/customers/{c.pk}/").json()
        self.assertEqual(
            [e["kind"] for e in data["events"]],
            ["checked", "whatsapp_sent", "link_opened", "terms_accepted", "spun", "shared_whatsapp"],
        )
        self.assertIn("IMEI", data["ocr_text"])
        funnel = self.client.get("/api/admin/stats/").json()["funnel"]
        self.assertEqual((funnel["spun"], funnel["shared"]), (1, 1))

    def test_reviewed_link_records_repeated_shares_and_screenshot_evidence(self):
        token = self.token(self.check())
        self.client.post("/api/manager/sent/", {"phone": "9845011111"})
        link_url = f"/api/customers/link/{token}/"
        self.assertEqual(self.client.get(link_url).json()["next"], "terms")
        self.assertEqual(self.client.get(link_url).status_code, 200)
        self.assertEqual(self.spin(token).status_code, 200)
        self.assertEqual(self.client.post("/api/customers/review/", {"token": token, "rating": 5}).status_code, 200)
        upload = self.client.post("/api/customers/", {
            "phone": "9845011111", "token": token, "session": "link-journey",
            "poster": jpeg("poster.jpg"), "selfie": jpeg("selfie.jpg"),
        })
        self.assertEqual(upload.status_code, 200, upload.data)
        profile = self.client.post("/api/customers/profile/", {
            "token": token, "platform": "instagram", "handle": "test.user",
        })
        self.assertEqual(profile.status_code, 200, profile.data)

        def action(kind):
            event = self.client.post("/api/customers/event/", {"token": token, "kind": kind})
            self.assertEqual(event.status_code, 200, event.data)

        def screenshot(platform):
            proof = self.client.post(f"/api/customers/{platform}-proof/", {
                "token": token, "screenshot": jpeg("proof.jpg"),
            })
            self.assertEqual(proof.status_code, 200, proof.data)

        for kind in ("share_opened_whatsapp", "shared_whatsapp", "returned_whatsapp"):
            action(kind)
        screenshot("whatsapp")
        for kind in ("share_opened_whatsapp", "shared_whatsapp", "returned_whatsapp", "share_opened_more"):
            action(kind)
        screenshot("more")
        for kind in ("share_opened_more", "share_opened_instagram", "shared_instagram", "returned_instagram"):
            action(kind)
        screenshot("instagram")
        returned = self.client.get(link_url).json()
        self.assertEqual(returned["next"], "share")
        self.assertTrue(returned["instagram_profile_saved"])
        self.assertEqual(self.client.get(link_url).status_code, 200)

        self.client.force_login(self.staff)
        customer = Customer.objects.get(phone="9845011111")
        details = self.client.get(f"/api/admin/customers/{customer.pk}/").json()
        self.assertEqual([event["kind"] for event in details["events"]], [
            "checked", "whatsapp_sent", "link_opened", "link_opened", "terms_accepted",
            "spun", "reviewed", "poster_saved", "profile_instagram",
            "share_opened_whatsapp", "shared_whatsapp", "returned_whatsapp", "posted_whatsapp",
            "share_opened_whatsapp", "shared_whatsapp", "returned_whatsapp",
            "share_opened_more", "more_proof_sent", "share_opened_more",
            "share_opened_instagram", "shared_instagram", "returned_instagram", "instagram_proof_sent",
            "link_opened", "link_opened",
        ])

    def test_imei_is_found_when_a_scan_garbles_its_label(self):
        text = (f"Invoice No : SI2627A14813\nBilled To,\nAsha\nPh: 9845011111\n"
                f"IEE NO: {IMEI} 85171300\n")
        self.assertEqual(self.check(invoice_number="SI2627A14813", ocr_text=text).status_code, 200)

    def test_a_photo_scan_may_split_or_misread_the_invoice_number(self):
        for scanned in ("SI2627KRI 1251", "SI2627KR11251", "S12627KRl1251", "SI2627KRI125l"):
            text = f"Invoice No : {scanned} Invoice Date : 02/11/2026\nBilled To,\nAsha\nPh: 9845011111\nIMEI NO: {IMEI}\n"
            Customer.objects.all().delete()
            res = self.check(invoice_number="SI2627KRI1251", ocr_text=text)
            self.assertEqual(res.status_code, 200, scanned)

    def test_a_different_invoice_number_is_still_refused(self):
        text = f"Invoice No : SI2627KRI1251 Invoice Date : 02/11/2026\nBilled To,\nAsha\nPh: 9845011111\nIMEI NO: {IMEI}\n"
        res = self.check(invoice_number="SI2627VLR3105", ocr_text=text)
        self.assertIn("invoice number", res.json()["invoice_image"][0])
        self.assertIn("SI2627KRI1251", CustomerEvent.objects.get(kind="check_failed").detail["ocr_text"])

    def test_mobile_number_must_match_the_bill(self):
        res = self.check(ocr_text=bill_text("9845022222", IMEI))
        self.assertIn("mobile number", res.json()["invoice_image"][0])

    def test_public_branch_list_has_the_store_number(self):
        rows = self.client.get("/api/manager/branches/").json()
        self.assertEqual(next(b for b in rows if b["slug"] == "vellore-3")["phone"], "8754740002")

    def test_used_imei_or_invoice_is_refused(self):
        self.check()
        self.assertIn("IMEI", self.check("9845022222").json()["imei"][0])
        res = self.check(
            "9845022222", OTHER_IMEI, invoice_number=f"INV-{IMEI}",
            ocr_text=bill_text("9845022222", OTHER_IMEI, f"INV-{IMEI}"),
        )
        self.assertIn("invoice", res.json()["invoice_number"][0])

    def test_correction_before_spin_updates_the_same_customer(self):
        self.check()
        self.check(name="Asha K", ocr_text=bill_text("9845011111", IMEI, name="Asha K"))
        self.assertEqual(Customer.objects.get().name, "Asha K")

    def test_no_second_entry_after_spinning(self):
        self.spin(self.token(self.check()))
        self.assertEqual(self.check().status_code, 400)

    def test_switched_off_branch_is_refused(self):
        self.branch.is_active = False
        self.branch.save()
        self.assertEqual(self.check().status_code, 400)
        self.assertEqual(self.client.get("/api/branches/anna-nagar/").status_code, 404)

    def test_public_lookup_gives_the_branch_name(self):
        self.assertEqual(
            self.client.get("/api/branches/anna-nagar/").json(),
            {"slug": "anna-nagar", "name": "Anna Nagar", "phone": ""},
        )

    def test_spin_is_once_only_and_needs_no_selfie(self):
        token = self.token(self.check())
        first = self.spin(token).json()["reward"]
        self.assertEqual(self.spin(token).json()["reward"], first)
        link = self.client.get(f"/api/customers/link/{token}/").json()
        self.assertEqual((link["phone"], link["reward"]), ("9845011111", first))

    def test_unknown_token_cannot_spin(self):
        self.assertEqual(self.spin("nope").status_code, 404)
        self.assertEqual(self.client.get("/api/customers/link/nope/").status_code, 404)

    def test_upload_cannot_set_a_prize(self):
        self.check()
        self.client.post("/api/customers/", {
            "session": "s", "phone": "9845011111", "reward": "smart-watch",
            "poster": jpeg("poster.jpg"),
        })
        self.assertEqual(Customer.objects.get().reward, "")

    def test_branch_stats_qr_and_customer_filter(self):
        self.spin(self.token(self.check()))
        Customer.objects.create(phone="9845022222", session="other")
        self.client.force_login(self.staff)
        pk = self.branch.pk
        stats = self.client.get(f"/api/admin/branches/{pk}/stats/").json()
        self.assertEqual((stats["customers"], stats["gifts"]), (1, 1))
        qr = self.client.get(f"/api/admin/branches/{pk}/qr/?download=1")
        self.assertEqual(qr["Content-Type"], "image/png")
        self.assertIn("SKY-anna-nagar-QR.png", qr["Content-Disposition"])
        self.assertTrue(qr.content.startswith(b"\x89PNG"))
        listed = self.client.get(f"/api/admin/customers/?branch={pk}").json()
        self.assertEqual([c["phone"] for c in listed["results"]], ["9845011111"])

    def test_deleting_a_branch_keeps_its_customers(self):
        self.check()
        self.client.force_login(self.staff)
        self.assertEqual(self.client.delete(f"/api/admin/branches/{self.branch.pk}/").status_code, 204)
        c = Customer.objects.get(phone="9845011111")
        self.assertIsNone(c.branch)
        self.assertEqual(c.branch_name, "Anna Nagar")

    def test_branch_admin_needs_staff(self):
        self.assertEqual(self.client.get("/api/admin/branches/").status_code, 403)



@override_settings(MEDIA_ROOT=MEDIA, STUDIO_URL="https://studio.example")
class ReliabilityTests(TestCase):
    """Ported from an audit of the original studio code."""

    def setUp(self):
        cache.clear()
        patcher = patch.object(RepeatThrottle, "get_rate", lambda self: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.staff = User.objects.create_user("staff2@sky.in", password="x", is_staff=True)

    def upload(self, **extra):
        return self.client.post("/api/customers/", {"session": "s1", "poster": jpeg("poster.jpg"), **extra})

    def test_blank_values_are_null_so_unique_keys_allow_many(self):
        Customer.objects.create(session="a", phone="", imei="", invoice_number="")
        Customer.objects.create(session="b", phone="", imei="", invoice_number="")
        self.assertEqual(Customer.objects.filter(imei__isnull=True).count(), 2)

    def test_database_refuses_a_duplicate_imei(self):
        from django.db import IntegrityError

        Customer.objects.create(session="a", phone="9845011111", imei=IMEI)
        with self.assertRaises(IntegrityError):
            Customer.objects.create(session="b", phone="9845022222", imei=IMEI)

    def test_poster_only_upload_keeps_the_selfie_preview(self):
        self.assertEqual(self.upload(selfie=jpeg("selfie.jpg")).status_code, 201)
        thumb = Customer.objects.get().selfie_thumb.name
        self.assertEqual(self.upload().status_code, 200)
        c = Customer.objects.get()
        self.assertEqual(c.selfie_thumb.name, thumb)
        self.assertTrue(c.selfie_thumb.storage.exists(thumb))

    def test_csv_cells_cannot_run_as_formulas(self):
        Customer.objects.create(session="x", phone="9845011111", name="=HYPERLINK(\"http://bad\")")
        self.client.force_login(self.staff)
        response = self.client.get("/api/admin/customers/export/")
        body = b"".join(response.streaming_content).decode()
        self.assertIn("'=HYPERLINK", body)

    def test_junk_filter_ids_are_client_errors(self):
        self.client.force_login(self.staff)
        for path in ("customers/?branch=x", "customers/?mirror=-1", "customers/?branch=1e9"):
            self.assertEqual(self.client.get("/api/admin/" + path).status_code, 400, path)

    def test_reorder_validates_ids(self):
        self.client.force_login(self.staff)
        for ids in ("1", [1, 1], [0], ["1"], [True]):
            res = self.client.post("/api/admin/mirrors/reorder/", {"ids": ids}, content_type="application/json")
            self.assertEqual(res.status_code, 400, ids)

    def test_locked_login_never_checks_the_password(self):
        for key in ("login-fail:ip:127.0.0.1", "login-fail:user:staff2@sky.in"):
            cache.set(key, 99)
        with patch("django.contrib.auth.forms.authenticate") as authenticate:
            res = self.client.post("/sky/mirror/admin/login/", {"username": "staff2@sky.in", "password": "x"})
        authenticate.assert_not_called()
        self.assertContains(res, "Too many failed sign-ins")


class BackupDownloadTests(TransactionTestCase):
    def test_database_download_is_staff_only_sql(self):
        # MySQL's dump runs on another connection and must see committed rows.
        Customer.objects.create(session="backup-check", phone="9845011111", name="Synthetic backup")
        self.assertEqual(self.client.get("/api/admin/backup.sql").status_code, 403)
        staff = User.objects.create_user("backup-staff", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get("/api/admin/backup.sql")
        self.assertEqual(response.status_code, 200)
        sql = b"".join(response.streaming_content).decode()
        self.assertIn("mirrors_customer", sql)
        self.assertIn("9845011111", sql)
        self.assertIn("no-store", response["Cache-Control"])

    def test_full_backup_has_database_media_and_manifest(self):
        import io
        import json
        import tarfile
        import tempfile
        from pathlib import Path

        Customer.objects.create(session="full-backup", phone="9845022222", name="Synthetic full")
        self.assertEqual(self.client.get("/api/admin/backup-full.tar").status_code, 403)
        with tempfile.TemporaryDirectory() as media, self.settings(MEDIA_ROOT=media):
            (Path(media) / "posters").mkdir()
            (Path(media) / "posters" / "p1.jpg").write_bytes(b"synthetic-jpeg")
            self.client.force_login(User.objects.create_user("full-staff", is_staff=True))
            response = self.client.get("/api/admin/backup-full.tar")
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            data = b"".join(response.streaming_content)
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = tar.getnames()
            root = names[0].split("/")[0]
            self.assertIn(f"{root}/database.sql", names)
            self.assertIn(f"{root}/media/posters/p1.jpg", names)
            self.assertIn(b"9845022222", tar.extractfile(f"{root}/database.sql").read())
            self.assertEqual(tar.extractfile(f"{root}/media/posters/p1.jpg").read(), b"synthetic-jpeg")
            manifest = json.load(tar.extractfile(f"{root}/manifest.json"))
            self.assertEqual(manifest["media_files"], 1)
        # The lock is released, so a second backup can start.
        self.assertEqual(self.client.get("/api/admin/backup-full.tar").status_code, 200)



@override_settings(MEDIA_ROOT=MEDIA, STUDIO_URL="https://studio.example")
class AdminRedesignFeatureTests(TestCase):
    """Tests for the redesigned Command Center dashboard and newly added admin/counter endpoints."""

    def setUp(self):
        cache.clear()
        patcher = patch.object(RepeatThrottle, "get_rate", lambda self: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.staff = User.objects.create_user("commander@sky.in", password="x", is_staff=True)
        self.branch = Branch.objects.create(name="Vellore Main", slug="vellore-main", phone="9876543210")

    def test_dashboard_and_login_render_redesigned_views(self):
        login_res = self.client.get("/sky/mirror/admin/login/")
        self.assertEqual(login_res.status_code, 200)
        self.assertContains(login_res, "Command Center")
        self.assertContains(login_res, "toggle-password")

        self.client.force_login(self.staff)
        dash_res = self.client.get("/sky/mirror/admin/")
        self.assertEqual(dash_res.status_code, 200)
        for view_id in (
            "view-dashboard", "view-analytics", "view-customers", "view-verifications",
            "view-rejections", "view-reviews", "view-journey", "view-branches",
            "view-mirrors", "view-spin-items", "view-diagnostics", "view-server",
            "cmd-dialog",
        ):
            self.assertContains(dash_res, view_id)

    def test_customer_edit_gift_claim_regenerate_bulk_and_qr(self):
        c = Customer.objects.create(
            session="s-crm", phone="9845012345", name="Old Name",
            branch=self.branch, branch_name=self.branch.name,
            reward="smart-watch", bill_value="19999.00", spin_token="tok_initial_123",
        )
        # Counter QR works for valid token and 404s for unknown token
        qr = self.client.get("/api/customers/link/tok_initial_123/qr/")
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr["Content-Type"], "image/png")
        self.assertEqual(self.client.get("/api/customers/link/unknown_tok/qr/").status_code, 404)

        self.client.force_login(self.staff)
        # Edit customer & add staff note
        patched = self.client.patch(
            f"/api/admin/customers/{c.pk}/",
            {"name": "Asha Kumar", "instagram_id": "@asha.k", "admin_note": "Checked physical bill"},
            content_type="application/json",
        )
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["name"], "Asha Kumar")
        self.assertEqual(patched.json()["instagram_id"], "asha.k")
        self.assertEqual(patched.json()["admin_notes"][0]["text"], "Checked physical bill")

        # Claim gift & verify summary
        claim = self.client.post(f"/api/admin/customers/{c.pk}/claim-gift/", {"claimed": True}, content_type="application/json")
        self.assertEqual(claim.status_code, 200)
        self.assertTrue(claim.json()["gift_claimed"])

        listed = self.client.get("/api/admin/customers/?claimed=1").json()
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["summary"]["gifts_claimed"], 1)
        self.assertEqual(listed["summary"]["total_sales"], 19999.0)

        # Regenerate link rotates token
        regen = self.client.post(f"/api/admin/customers/{c.pk}/regenerate-link/")
        self.assertEqual(regen.status_code, 200)
        c.refresh_from_db()
        self.assertNotEqual(c.spin_token, "tok_initial_123")

        # Bulk unclaim
        bulk = self.client.post(
            "/api/admin/customers/bulk/",
            {"ids": [c.pk], "action": "unclaim_gift"},
            content_type="application/json",
        )
        self.assertEqual(bulk.json()["affected"], 1)
        self.assertEqual(self.client.get("/api/admin/customers/?claimed=1").json()["count"], 0)

    def test_verifications_analytics_activity_and_mirror_duplicate(self):
        c = Customer.objects.create(
            session="s-ver", phone="9845098765", name="Priya",
            branch=self.branch, branch_name=self.branch.name,
            reward="neckband", bill_value="15000.00", spin_token="tok_ver_1",
            rating=5, review="Awesome store!",
        )
        self.client.post("/api/customers/instagram-proof/", {"token": "tok_ver_1", "screenshot": jpeg("ig.jpg")})
        self.client.post("/api/customers/more-proof/", {"token": "tok_ver_1", "screenshot": jpeg("more.jpg")})
        self.client.post("/api/client-error/", {"where": "Camera", "message": "OverconstrainedError"}, content_type="application/json")

        self.client.force_login(self.staff)
        ver = self.client.get("/api/admin/verifications/?status=pending").json()
        self.assertEqual(ver["count"], 1)
        self.assertEqual(ver["counts"]["pending"], 1)

        self.assertEqual(
            self.client.post(f"/api/admin/customers/{c.pk}/instagram-verify/", {"verified": True}, content_type="application/json").status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/admin/customers/{c.pk}/more-verify/", {"verified": True}, content_type="application/json").status_code,
            200,
        )
        self.assertEqual(self.client.get("/api/admin/verifications/?status=pending").json()["count"], 0)

        # Analytics endpoint
        an = self.client.get("/api/admin/analytics/").json()
        self.assertEqual(len(an["daily"]), 30)
        self.assertEqual(len(an["hours"]), 24)
        self.assertEqual(an["ratings"]["5"], 1)

        # Activity & diagnostics clear
        act = self.client.get("/api/admin/activity/").json()
        self.assertEqual(len(act["client_errors"]), 1)
        cleared = self.client.post("/api/admin/diagnostics/clear/", {}, content_type="application/json").json()
        self.assertEqual(cleared["cleared"], 1)
        self.assertEqual(len(self.client.get("/api/admin/activity/").json()["client_errors"]), 0)

        # Mirror duplicate
        m = Mirror.objects.create(name="Golden Glow", artwork=jpeg("frame.jpg"))
        dup = self.client.post(f"/api/admin/mirrors/{m.pk}/duplicate/")
        self.assertEqual(dup.status_code, 201)
        self.assertFalse(dup.json()["is_active"])
        self.assertIn("(Copy)", dup.json()["name"])
