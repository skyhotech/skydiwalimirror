import hashlib
import io
import json
import secrets
import threading
import time
import unicodedata
from datetime import datetime, timedelta
from uuid import uuid4

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.views import LoginView
from django.db import IntegrityError, close_old_connections, transaction
from django.core.cache import cache
from django.http import FileResponse, HttpResponse, JsonResponse, StreamingHttpResponse
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.views.decorators.http import require_safe
import re
from django.db.models import Avg, Count, IntegerField, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce, ExtractHour
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .images import POSTER_SIZE, SELFIE_SIZE, THUMB_SIZE, compressed_photo, optimized
from .serializers import MAX_UPLOAD_BYTES
from .models import Branch, Customer, CustomerEvent, InvoiceSubmission, Mirror, SpinItem
from .serializers import (
    BranchSerializer,
    PublicBranchSerializer,
    branch_link,
    spin_link,
    ApprovalSerializer,
    reward_progress,
    gift_claim_state,
    CustomerAdminUpdateSerializer,
    CustomerDetailSerializer,
    CustomerEventSerializer,
    CustomerIntakeSerializer,
    EventSerializer,
    ProfileSerializer,
    ReviewSerializer,
    TermsSerializer,
    SpinItemSerializer,
    wheel_items,
    CustomerSerializer,
    CustomerUploadSerializer,
    SpinSerializer,
    MirrorSerializer,
    PublicMirrorSerializer,
)
from .throttles import (
    client_ip,
    CustomerRegisterThrottle,
    CustomerSpinThrottle,
    ManagerThrottle,
    RepeatThrottle,
    CustomerUploadThrottle,
    MirrorPollThrottle,
    MirrorVersionThrottle,
)

# Photo compression is CPU-bound; one at a time per server process.
_IMAGE_WORK = threading.BoundedSemaphore(1)
IMAGE_WAIT_SECONDS = 25

NO_TERMS = "Please accept the terms and conditions first."
NO_GIFTS = "Gifts aren't set up yet. Please ask the SKY team."
_DRAW = secrets.SystemRandom()
INVALID_LINK = "This gift link isn't valid. Please ask the SKY team for a new one."

INACTIVE_BRANCH = (
    "This store link is no longer active. Please ask the SKY team for the current QR code."
)


def _link_unsent(customers):
    """Abandoned after passing: checked, but the WhatsApp link never went out."""
    return customers.filter(spin_token__isnull=False).exclude(events__kind="whatsapp_sent")


def _failed_attempts():
    """Abandoned at the check: each number's latest refusal, dropped as soon as
    that number passes or an admin approves or dismisses it."""
    # NOT IN with a NULL in the list matches nothing, so leave NULLs out.
    passed = Customer.objects.filter(spin_token__isnull=False, phone__isnull=False).values("phone")
    rows, seen = [], set()
    failed = CustomerEvent.objects.filter(kind="check_failed").exclude(phone__in=passed)
    for event in failed.order_by("-created_at"):
        if event.detail.get("resolved"):
            seen.add(event.phone)
            continue
        if not event.phone or event.phone not in seen:
            seen.add(event.phone)
            rows.append(event)
    return rows


def _branch(slug, strict=True):
    """The branch a studio link points at; None without one. A link to an
    unknown or switched-off branch is refused rather than filed nowhere,
    except for uploads already queued on a phone (strict=False), which must
    never be lost because a branch was switched off meanwhile."""
    if not slug:
        return None
    if not strict:
        return Branch.objects.filter(slug=slug).first()
    branch = Branch.objects.filter(slug=slug, is_active=True).first()
    if branch is None:
        raise ValidationError({"branch": [INACTIVE_BRANCH]})
    return branch


def _log(customer, kind, **detail):
    CustomerEvent.objects.create(
        customer=customer, phone=customer.phone or "", kind=kind, detail=detail
    )
    _clear_admin_caches()


def _file_under(customer, branch):
    """Files a customer under the branch whose link they used, once: the store
    where they first came in keeps them. Returns the fields that changed."""
    if branch is None or customer.branch_id:
        return []
    customer.branch, customer.branch_name = branch, branch.name
    return ["branch", "branch_name"]



# --- Public API used by the selfie studio ---------------------------------


_MIRROR_LIST_KEY = "mirrors_list_data"
_MIRROR_LIST_TTL = 5  # seconds; aligns with mirrors_version polling window


def _mirror_list_data(request):
    cached = cache.get(_MIRROR_LIST_KEY)
    if cached is not None:
        return cached
    data = PublicMirrorSerializer(
        Mirror.objects.filter(is_active=True), many=True, context={"request": request}
    ).data
    cache.set(_MIRROR_LIST_KEY, data, _MIRROR_LIST_TTL)
    return data


class PublicMirrorList(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MirrorPollThrottle]

    def get(self, request):
        return Response(_mirror_list_data(request))


class PublicMirrorVersion(APIView):
    """Tiny fingerprint of the active theme list; the studio polls it every second."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MirrorVersionThrottle]

    def get(self, request):
        return Response({"version": mirrors_version()})


def mirrors_version():
    # Every open studio asks once a second; a 5 s cache saves the DB query.
    from django.core.cache import cache
    cached = cache.get("mirrors_version")
    if cached:
        return cached
    version = _mirrors_version_uncached()
    cache.set("mirrors_version", version, 5)
    return version


def _mirrors_version_uncached():
    agg = Mirror.objects.aggregate(updated=Max("updated_at"), n=Count("id"))
    updated = agg["updated"].timestamp() if agg["updated"] else 0
    # Count catches deletes, which leave no newer updated_at behind.
    return f"{updated:.6f}-{agg['n']}"


# Server-sent events: the studio holds this connection open and receives the
# full theme list the moment an admin saves. Plain Django, no extra services.
STREAM_CHECK_SECONDS = 0.3
STREAM_HEARTBEAT_SECONDS = 15
# Connections are recycled so a threaded dev server never pins workers forever;
# EventSource reconnects automatically.
STREAM_LIFETIME_SECONDS = 300


MAX_STREAMS_PER_IP = 20


def mirror_stream(request):
    # Each open stream holds a worker thread; cap them per network.
    ip = client_ip(request)
    key = f"mirror-streams:{ip}"
    cache.add(key, 0, timeout=STREAM_LIFETIME_SECONDS + 60)
    if cache.incr(key) > MAX_STREAMS_PER_IP:
        cache.decr(key)
        return JsonResponse({"detail": "Too many live connections."}, status=429)

    def events():
        last, last_beat, started = None, time.monotonic(), time.monotonic()
        yield "retry: 1000\n\n"
        try:
            while time.monotonic() - started < STREAM_LIFETIME_SECONDS:
                version = mirrors_version()
                if version != last:
                    last = version
                    data = PublicMirrorSerializer(
                        Mirror.objects.filter(is_active=True), many=True,
                        context={"request": request},
                    ).data
                    yield f"event: mirrors\ndata: {json.dumps(data)}\n\n"
                    last_beat = time.monotonic()
                elif time.monotonic() - last_beat > STREAM_HEARTBEAT_SECONDS:
                    yield ": ping\n\n"
                    last_beat = time.monotonic()
                close_old_connections()
                time.sleep(STREAM_CHECK_SECONDS)
        finally:
            close_old_connections()
            try:
                cache.decr(key)
            except ValueError:
                pass

    response = StreamingHttpResponse(events(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"  # stop nginx from buffering events
    return response


class CustomerRegister(APIView):
    """Sign-in by mobile number. Returns the customer's prize if already spun."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerRegisterThrottle, RepeatThrottle]

    def post(self, request):
        from .serializers import RegisterSerializer
        ser = RegisterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        phone = ser.validated_data["phone"]
        branch = _branch(ser.validated_data.get("branch"))
        customer, created = Customer.objects.get_or_create(
            phone=phone, defaults={"session": f"phone-{phone}"}
        )
        changed = _file_under(customer, branch)
        if not customer.consent_at:
            customer.consent_at = timezone.now()
            changed.append("consent_at")
        if changed:
            customer.save(update_fields=[*changed, "updated_at"])
        return Response(
            {"phone": phone, "reward": customer.reward or None, "returning": not created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class CustomerUpload(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerUploadThrottle, RepeatThrottle]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        upload = CustomerUploadSerializer(data=request.data)
        upload.is_valid(raise_exception=True)
        data = upload.validated_data
        if data.get("phone") and not data.get("token") and Customer.objects.filter(phone=data["phone"], consent_at__isnull=False).exists():
            # Older deployed clients delete permanently rejected (4xx) outbox
            # items. A retryable response preserves the photo during rollout.
            return Response({"detail": "Reopen your customer link to update the studio and save your poster. Keep this tab open until it is saved.", "code": "customer_link_required"}, status=503, headers={"Retry-After": "30"})
        if data.get("phone") and not Customer.objects.filter(
            phone=data["phone"], spin_token=data.get("token", ""), consent_at__isnull=False,
        ).exists():
            raise ValidationError({"token": "Open your customer link before uploading photos."})
        if not data.get("phone") and data["session"].startswith("phone-"):
            raise ValidationError({"session": "Open your customer link before uploading photos."})
        if Customer.objects.filter(session=data["session"]).exclude(phone=data.get("phone") or None).exists():
            raise ValidationError({"session": "This photo session belongs to a different customer."})
        mirror = Mirror.objects.filter(slug=data.get("mirror") or "").first()
        branch = _branch(data.get("branch"), strict=False)
        # Compress one upload at a time per process so a rush of
        # uploads queues briefly instead of slowing every request down.
        if not _IMAGE_WORK.acquire(timeout=IMAGE_WAIT_SECONDS):
            return Response(
                {"detail": "SKY is busy saving other photos. Retrying shortly."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
                headers={"Retry-After": "10"},
            )
        try:
            # Compress photos to ≤200 KB at the highest quality that fits.
            for field, size in (("poster", POSTER_SIZE), ("selfie", SELFIE_SIZE)):
                if field in data:
                    data[field] = compressed_photo(data[field], size) or data[field]
            thumbs = {"poster_thumb": optimized(data["poster"], THUMB_SIZE, 78)}
            if not thumbs["poster_thumb"]:
                raise ValidationError({"poster": "This image could not be decoded. Choose another image."})
            if "selfie" in data:
                thumbs["selfie_thumb"] = optimized(data["selfie"], THUMB_SIZE, 78)
                if not thumbs["selfie_thumb"]:
                    raise ValidationError({"selfie": "This image could not be decoded. Choose another image."})
        finally:
            _IMAGE_WORK.release()
        replaced = []
        with transaction.atomic():
            # Registered customers are matched by mobile number, others by session.
            lookup = (
                {"phone": data["phone"]} if data.get("phone") else {"session": data["session"]}
            )
            customer, created = Customer.objects.select_for_update().get_or_create(
                **lookup, defaults={"session": data["session"], "poster": data["poster"]}
            )
            if customer.phone and (customer.phone != data.get("phone") or customer.spin_token != data.get("token")):
                raise ValidationError({"token": "This link does not own the photo session."})
            # Old files are deleted only after the new ones are saved, so a
            # failed save never leaves a customer without photos.
            if not created:
                if customer.poster:
                    replaced.append(customer.poster.name)
                customer.poster = data["poster"]
            # The selfie preview is replaced only together with a new selfie.
            thumbs_replaced = ("poster_thumb", "selfie_thumb") if "selfie" in data else ("poster_thumb",)
            for thumb in thumbs_replaced:
                if getattr(customer, thumb):
                    replaced.append(getattr(customer, thumb).name)
            customer.poster_thumb = thumbs["poster_thumb"]
            if "selfie" in data:
                if customer.selfie:
                    replaced.append(customer.selfie.name)
                customer.selfie = data["selfie"]
                customer.selfie_thumb = thumbs["selfie_thumb"]
            customer.mirror = mirror
            customer.mirror_name = mirror.name if mirror else data.get("mirror", "")
            if not data.get("token"):
                _file_under(customer, branch)
            if data.get("name") and not data.get("token"):
                customer.name = data["name"]
            customer.save()
            # Only once the new files are committed are the old ones removed.
            storage = customer.poster.storage
            transaction.on_commit(lambda: [storage.delete(n) for n in replaced if n])
            _log(customer, "poster_saved", mirror=customer.mirror_name)
        return Response(
            # Private poster address; staff sessions or the customer bearer token authorize reads.
            {"id": customer.pk, "poster": customer.poster.url if customer.poster else None},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class CustomerLink(APIView):
    """Who a WhatsApp link belongs to, and their prize if they already spun."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerRegisterThrottle, RepeatThrottle]

    def get(self, request, token):
        customer = Customer.objects.filter(spin_token=token).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        _log(customer, "link_opened", version=customer.link_version)
        # The wheel shows every gift; the bill decides only which one is won
        # (CustomerSpin), so a range with a single gift still spins a full wheel.
        items = cache.get("spin_items_active")
        if items is None:
            items = list(SpinItem.objects.filter(is_active=True))
            cache.set("spin_items_active", items, 10)
        won = next((i for i in items if i.slug == customer.reward), None)
        if won is None and customer.reward:
            won = SpinItem.objects.filter(slug=customer.reward).first()
        if won and won not in items:
            items.append(won)
        events = list(customer.events.all())
        kinds = {e.kind for e in events}
        return Response({
            "phone": customer.phone, "name": customer.name, "reward": customer.reward or None,
            "items": wheel_items(items),
            "next": customer.next_step,
            "video_review": customer.video_review,
            "instagram_id": customer.instagram_id,
            "instagram_profile_saved": bool(customer.instagram_id and "profile_instagram" in kinds),
            "poster": customer.poster.url if customer.poster else None,
            "branch_name": customer.branch_name,
            "bill_value": str(customer.bill_value) if customer.bill_value is not None else None,
            "proofs": reward_progress(customer, kinds),
            "gift_claimed": gift_claim_state(events)[0],
        }, headers={"Cache-Control": "private, no-store"})


@require_safe
def customer_link_qr(request, token):
    """PNG QR code for a verified customer spin link, shown on the store counter screen."""
    import qrcode

    if not token or len(token) > 64 or not Customer.objects.filter(spin_token=token).exists():
        return HttpResponse(status=404)
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=10, border=2)
    code.add_data(spin_link(token))
    code.make(fit=True)
    out = io.BytesIO()
    code.make_image(fill_color="#17120d", back_color="white").save(out, format="PNG")
    response = HttpResponse(out.getvalue(), content_type="image/png")
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


class CustomerSpin(APIView):
    """Picks the prize on the server, once per customer. Only the token from
    the WhatsApp link can spin; the selfie comes after the prize."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerSpinThrottle, RepeatThrottle]

    def post(self, request):
        ser = SpinSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        with transaction.atomic():
            customer = (
                Customer.objects.select_for_update()
                .filter(spin_token=ser.validated_data["token"])
                .first()
            )
            if customer is None:
                return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
            if not customer.terms_accepted_at:
                return Response({"detail": NO_TERMS}, status=status.HTTP_400_BAD_REQUEST)
            if not customer.reward:
                items = SpinItem.for_bill(customer.bill_value)
                if not items:
                    return Response({"detail": NO_GIFTS}, status=status.HTTP_400_BAD_REQUEST)
                customer.reward = _DRAW.choices(items, [max(i.weight, 1) for i in items])[0].slug
                customer.save(update_fields=["reward", "updated_at"])
                _log(customer, "spun", reward=customer.reward)
        return Response({"reward": customer.reward})


# --- Store manager API ------------------------------


class ManagerBranches(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ManagerThrottle, RepeatThrottle]

    def get(self, request):
        data = cache.get("manager_branches")
        if data is None:
            branches = Branch.objects.filter(is_active=True)
            data = PublicBranchSerializer(branches, many=True).data
            cache.set("manager_branches", data, 60)
        return Response(data)


class InvoiceAlreadySubmitted(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "An invoice with this filename has already been submitted."
    default_code = "invoice_already_submitted"


def invoice_filename_key(filename):
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFKC", basename).strip().casefold()
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _paired_invoice_pdf(image_name):
    if re.fullmatch(r"customers/invoice-[a-f0-9]{32}\.jpg", image_name or ""):
        return image_name.removesuffix(".jpg") + ".pdf"
    return None


def _save_purchase(data, branch, **log):
    """Files a checked purchase (by the manager's check or an admin's
    approval) and gives it a spin link."""
    uploaded_files = []
    try:
        with transaction.atomic():
            filename_key = data.get("invoice_filename_key")
            if filename_key:
                _, reserved = InvoiceSubmission.objects.get_or_create(filename_key=filename_key)
                if not reserved:
                    raise InvoiceAlreadySubmitted()
            customer = Customer.objects.select_for_update().filter(phone=data["phone"]).first()
            if customer and customer.reward:
                raise ValidationError({"phone": ["This customer has already claimed a gift."]})
            others = Customer.objects.exclude(pk=customer.pk if customer else None)
            if data["imei"] and others.filter(imei=data["imei"]).exists():
                raise ValidationError({"imei": ["This IMEI is already registered."]})
            if branch and others.filter(branch=branch, invoice_number=data["invoice_number"]).exists():
                raise ValidationError(
                    {"invoice_number": ["This invoice is already registered at this branch."]}
                )
            customer = customer or Customer(
                phone=data["phone"], session=f"phone-{data['phone']}"
            )
            new = customer.pk is None
            # Changed details get a fresh link; the old one stops working.
            changed = not new and (
                customer.name, customer.email, customer.product_details, customer.imei,
                customer.invoice_number, customer.bill_value, customer.branch_id,
            ) != (
                data["name"], data.get("email", ""), data["product_details"], data["imei"],
                data["invoice_number"], data["bill_value"], branch.pk if branch else None,
            )
            customer.name = data["name"]
            customer.email = data.get("email", "")
            customer.product_details = data["product_details"]
            customer.imei = data["imei"]
            customer.invoice_number = data["invoice_number"]
            customer.bill_value = data["bill_value"]
            customer.branch, customer.branch_name = branch, branch.name if branch else ""
            customer.consent_at = customer.consent_at or timezone.now()
            customer.ocr_text = data["ocr_text"]
            customer.blur_score = data["blur_score"]
            if changed or not customer.spin_token:
                customer.spin_token = secrets.token_urlsafe(24)
                customer.link_version += 1
            previous_invoice = customer.invoice_image.name
            preview = data.get("invoice_preview")
            if preview:
                storage = customer.invoice_image.storage
                name = storage.save(f"customers/invoice-{uuid4().hex}.jpg", ContentFile(preview))
                uploaded_files.append((storage, name))
                customer.invoice_image = name
                if data.get("invoice_pdf"):
                    pdf_name = _paired_invoice_pdf(name)
                    written = storage.save(pdf_name, ContentFile(data["invoice_pdf"]))
                    uploaded_files.append((storage, written))
                    if written != pdf_name:
                        raise RuntimeError("The invoice PDF could not be paired with its preview.")
            customer.save()
            if preview and previous_invoice and previous_invoice != customer.invoice_image.name:
                storage = customer.invoice_image.storage
                transaction.on_commit(lambda: storage.delete(previous_invoice), robust=True)
                previous_pdf = _paired_invoice_pdf(previous_invoice)
                if previous_pdf:
                    transaction.on_commit(lambda: storage.delete(previous_pdf), robust=True)
            _log(customer, "checked", version=customer.link_version, link_changed=changed, **log)
    except Exception as exc:
        for storage, name in uploaded_files:
            storage.delete(name)
        if isinstance(exc, IntegrityError):
            # Two counters submitted the same purchase at the same moment.
            raise ValidationError({"imei": ["This purchase is already registered."]}) from exc
        raise
    return customer


class ManagerCheck(APIView):
    """Checks a purchase and, if it holds up, saves it and returns the spin
    link. Pressing Check again after a correction updates the same customer
    until they have spun."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ManagerThrottle, RepeatThrottle]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        try:
            return self.check(request)
        except (ValidationError, InvoiceAlreadySubmitted) as exc:
            phone = str(request.data.get("phone", ""))[:20]
            # If this phone already has a spin link, return it so the manager
            # can resend it instead of being stuck.
            existing = Customer.objects.filter(phone=phone, spin_token__gt="").first() if phone else None
            if existing:
                return Response({
                    "phone": existing.phone,
                    "link": spin_link(existing.spin_token),
                    "already_registered": True,
                })
            CustomerEvent.objects.create(
                phone=phone, kind="check_failed",
                detail={
                    "errors": json.loads(json.dumps(exc.detail if hasattr(exc, "detail") else str(exc), default=str)),
                    **{
                        field: str(request.data.get(field, ""))[:160]
                        for field in ("branch", "name", "email", "product_details",
                                      "imei", "invoice_number", "bill_value")
                    },
                    "ocr_text": (cache.get(f"invoice-scan:{request.data.get('scan', '')}") or "")[:4000],
                },
            )
            _clear_admin_caches()
            raise

    def check(self, request):
        ser = CustomerIntakeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        data["invoice_filename_key"] = cache.get(f"invoice-filename:{data['scan']}")
        if data["scan"].startswith("f1_") and not data["invoice_filename_key"]:
            raise ValidationError({"invoice_image": ["Please upload the invoice again."]})
        branch = _branch(data["branch"])
        customer = _save_purchase(data, branch)
        return Response({"phone": customer.phone, "link": spin_link(customer.spin_token)})


# OCR is CPU-heavy: at most three invoices are read at once per worker.
_OCR_WORK = threading.BoundedSemaphore(3)
SCAN_SECONDS = 30 * 60


class ManagerScan(APIView):
    """Reads an uploaded invoice (photo or PDF) on the server and keeps the
    text and compressed preview briefly for the check."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ManagerThrottle]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from .extract import MAX_BYTES, UnreadableInvoice, extract_text, invoice_pdf, invoice_preview

        upload = request.FILES.get("invoice")
        if upload is None:
            return Response({"invoice": ["Upload the invoice image or PDF."]}, status=400)
        if upload.size > MAX_BYTES:
            return Response({"invoice": ["The invoice file is too large (max 15 MB)."]}, status=400)
        filename_key = invoice_filename_key(upload.name)
        if InvoiceSubmission.objects.filter(filename_key=filename_key).exists():
            raise InvoiceAlreadySubmitted()
        if not _OCR_WORK.acquire(timeout=5):
            return Response(
                {"detail": "SKY is busy reading other invoices. Please try again."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE, headers={"Retry-After": "5"},
            )
        try:
            raw = upload.read(MAX_BYTES + 1)
            text = extract_text(raw, upload.name)
            from .serializers import NOT_AN_INVOICE, looks_like_invoice

            if getattr(settings, "MATCH_INVOICE_DETAILS", False) and not looks_like_invoice(text):
                raise UnreadableInvoice(NOT_AN_INVOICE)
            preview = invoice_preview(raw)
            pdf = invoice_pdf(raw) if raw.startswith(b"%PDF-") else None
        except UnreadableInvoice as exc:
            return Response({"invoice": [str(exc)]}, status=400)
        finally:
            _OCR_WORK.release()
        scan = "f1_" + secrets.token_urlsafe(16)
        cache.set_many({
            f"invoice-scan:{scan}": text,
            f"invoice-files:{scan}": (preview, pdf),
            f"invoice-filename:{scan}": filename_key,
        }, SCAN_SECONDS)
        return Response(
            {"scan": scan, "text": text},
            headers={"Cache-Control": "private, no-store"},
        )


class ManagerSent(APIView):
    """The manager opened WhatsApp with this customer's link."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ManagerThrottle, RepeatThrottle]

    def post(self, request):
        customer = Customer.objects.filter(phone=str(request.data.get("phone", ""))).first()
        if customer is None:
            return Response({"detail": "Customer not found."}, status=404)
        _log(customer, "whatsapp_sent", version=customer.link_version)
        return Response({"ok": True})


class CustomerTerms(APIView):
    """Terms accepted on the link's first screen; no spin without them."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerSpinThrottle, RepeatThrottle]

    def post(self, request):
        ser = TermsSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        customer = Customer.objects.filter(spin_token=ser.validated_data["token"]).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        data = ser.validated_data
        customer.terms_accepted_at = customer.terms_accepted_at or timezone.now()
        customer.video_review = data["video_review"]
        customer.instagram_id = data.get("instagram_id", "").lstrip("@") if data["video_review"] else ""
        with transaction.atomic():
            customer.save(update_fields=["terms_accepted_at", "video_review", "instagram_id", "updated_at"])
            _log(customer, "terms_accepted", video_review=customer.video_review)
        return Response({"next": customer.next_step})


class CustomerReview(APIView):
    """Star rating and review, given after the spin."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerSpinThrottle, RepeatThrottle]

    def post(self, request):
        ser = ReviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        customer = Customer.objects.filter(spin_token=ser.validated_data["token"]).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        if not customer.reward:
            return Response({"detail": "Spin the wheel first."}, status=status.HTTP_400_BAD_REQUEST)
        customer.rating = ser.validated_data["rating"]
        customer.review = ser.validated_data.get("review", "").strip()
        with transaction.atomic():
            customer.save(update_fields=["rating", "review", "updated_at"])
            _log(customer, "reviewed", rating=customer.rating)
        return Response({"next": customer.next_step})


LIVE_KEY = "live-visitors"
LIVE_SECONDS = 70  # visitors ping every 30 s; two misses and they're gone


def live_visitors():
    """Open pages right now, newest first: who (customer or manager) and where."""
    now = time.time()
    rows = []
    for visitor, seen in (cache.get(LIVE_KEY) or {}).items():
        seen = seen if isinstance(seen, dict) else {"t": seen}
        if now - seen["t"] < LIVE_SECONDS:
            rows.append({"id": visitor, "seconds_ago": round(now - seen["t"]),
                         "role": seen.get("role", ""), "screen": seen.get("screen", "")})
    return sorted(rows, key=lambda r: r["seconds_ago"])


def live_count():
    return len(live_visitors())


class ClientError(APIView):
    """A crash on a customer's phone, with its browser, to fix pages that
    break only on some phones."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MirrorPollThrottle]

    def post(self, request):
        detail = {k: str(request.data.get(k, ""))[:1500] for k in ("where", "message", "stack", "url")}
        detail["browser"] = request.headers.get("User-Agent", "")[:300]
        CustomerEvent.objects.create(kind="client_error", detail=detail)
        return Response(status=status.HTTP_204_NO_CONTENT)


class LivePing(APIView):
    """A customer page saying it is still open, for the admin's live count."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MirrorPollThrottle]

    def post(self, request):
        visitor = str(request.data.get("id", ""))[:40]
        if visitor:
            now = time.time()
            seen = {
                k: v for k, v in (cache.get(LIVE_KEY) or {}).items()
                if now - (v["t"] if isinstance(v, dict) else v) < LIVE_SECONDS
            }
            seen[visitor] = {
                "t": now,
                "role": str(request.data.get("role", ""))[:20],
                "screen": str(request.data.get("screen", ""))[:40],
            }
            cache.set(LIVE_KEY, seen, LIVE_SECONDS * 2)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CustomerEventView(APIView):
    """Records which share button a customer pressed."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerSpinThrottle]

    def post(self, request):
        ser = EventSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        customer = Customer.objects.filter(spin_token=ser.validated_data["token"]).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        url, kind = ser.validated_data.get("url", ""), ser.validated_data["kind"]
        if kind == CustomerEvent.GIFT_UNLOCKED:
            # The reward is granted only once everything checks out: a checked
            # Instagram post link and a WhatsApp screenshot verified by staff.
            done = set(customer.events.values_list("kind", flat=True))
            if not reward_progress(customer, done)["ready"]:
                return Response({"detail": "SKY is still checking your shares."}, status=400)
        _log(customer, kind, **({"url": url} if url else {}))
        return Response({"ok": True})


PROOFS = {
    "whatsapp": ("whatsapp_proof", "whatsapp_proof_status", "posted_whatsapp"),
    "follow": ("follow_proof", "follow_proof_status", "follow_proof_sent"),
    "instagram": ("instagram_proof", "instagram_proof_status", "instagram_proof_sent"),
    "more": ("more_proof", "more_proof_status", "more_proof_sent"),
    "wa_poster1": ("wa_poster1", "wa_poster1_status", "wa_poster1_sent"),
    "wa_poster2": ("wa_poster2", "wa_poster2_status", "wa_poster2_sent"),
    "wa_poster3": ("wa_poster3", "wa_poster3_status", "wa_poster3_sent"),
    "ig_poster1": ("ig_poster1", "ig_poster1_status", "ig_poster1_sent"),
    "ig_poster2": ("ig_poster2", "ig_poster2_status", "ig_poster2_sent"),
    "ig_poster3": ("ig_poster3", "ig_poster3_status", "ig_poster3_sent"),
}
AUTO_VERIFY_PROOFS = {"wa_poster1", "wa_poster2", "wa_poster3", "ig_poster1", "ig_poster2", "ig_poster3"}


class CustomerProof(APIView):
    """A screenshot proving a step (WhatsApp Status, or following our
    Instagram), kept for staff to verify. GET returns every check's state so
    the customer's waiting screen can show progress."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerSpinThrottle, RepeatThrottle]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request, kind="whatsapp"):
        customer = Customer.objects.filter(spin_token=str(request.query_params.get("token", ""))).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        progress = reward_progress(customer, set(customer.events.values_list("kind", flat=True)))
        return Response({"status": getattr(customer, PROOFS[kind][1]) or "", "progress": progress})

    def post(self, request, kind="whatsapp"):
        image_field, status_field, event = PROOFS[kind]
        customer = Customer.objects.filter(spin_token=str(request.data.get("token", ""))).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        shot = request.FILES.get("screenshot")
        if shot is None:
            return Response({"screenshot": ["Upload a screenshot as proof."]}, status=400)
        if shot.size > MAX_UPLOAD_BYTES:
            return Response({"screenshot": ["The screenshot is too large (max 12 MB)."]}, status=400)
        if optimized(shot, THUMB_SIZE) is None:
            return Response({"screenshot": ["That file isn't an image."]}, status=400)
        small = compressed_photo(shot, SELFIE_SIZE)
        old = getattr(customer, image_field).name
        setattr(customer, image_field, small or shot)
        setattr(customer, status_field, "verified" if kind in AUTO_VERIFY_PROOFS else "pending")
        with transaction.atomic():
            customer.save(update_fields=[image_field, status_field, "updated_at"])
            if old:
                storage = getattr(customer, image_field).storage
                transaction.on_commit(lambda: storage.delete(old))
            _log(customer, event, proof=getattr(customer, image_field).url)
        return Response({"status": "pending"})


def _clear_admin_caches():
    cache.delete_many(["admin_stats:all", "admin_stats:karthigai", "admin_stats:other", "admin_analytics"])


def _annotate_claim_state(qs):
    latest = Subquery(
        CustomerEvent.objects.filter(
            customer=OuterRef("pk"),
            kind__in=("gift_claimed", "gift_unclaimed"),
        ).order_by("-created_at", "-id").values("kind")[:1]
    )
    return qs.annotate(_claim_state=latest)


@api_view(["POST"])
@permission_classes([IsAdminUser])
def verify_proof(request, pk, kind="whatsapp"):
    """Staff mark a proof screenshot as verified or rejected."""
    if kind not in PROOFS:
        return Response({"detail": "Unknown proof type."}, status=404)
    image_field, status_field, _ = PROOFS[kind]
    customer = Customer.objects.filter(pk=pk).first()
    if customer is None or not getattr(customer, image_field):
        return Response({"detail": "No screenshot for this customer."}, status=404)
    verdict = "verified" if request.data.get("verified") in (True, "true", "1") else "rejected"
    setattr(customer, status_field, verdict)
    with transaction.atomic():
        customer.save(update_fields=[status_field, "updated_at"])
        _log(customer, f"{kind}_{verdict}", by=request.user.get_username())
    _clear_admin_caches()
    return Response({"status": verdict})


class CustomerProfile(APIView):
    """The Instagram ID or Facebook profile a customer shares from."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [CustomerSpinThrottle]

    def post(self, request):
        ser = ProfileSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        customer = Customer.objects.filter(spin_token=ser.validated_data["token"]).first()
        if customer is None:
            return Response({"detail": INVALID_LINK}, status=status.HTTP_404_NOT_FOUND)
        platform, handle = ser.validated_data["platform"], ser.validated_data["handle"]
        field = "instagram_id" if platform == "instagram" else "facebook_profile"
        setattr(customer, field, handle)
        with transaction.atomic():
            customer.save(update_fields=[field, "updated_at"])
            _log(customer, f"profile_{platform}", handle=handle)
        return Response({"handle": handle})


# --- Staff API used by /sky/mirror/admin/ -----------------------------------


class AdminPagination(PageNumberPagination):
    page_size = 24
    page_size_query_param = "page_size"
    max_page_size = 100


def _positive_id(value, field):
    """A filter id from the query string, or a 400 (not a 500) if it's junk."""
    value = str(value)
    if not (value.isascii() and value.isdigit() and 0 < int(value) < 2**63):
        raise ValidationError({field: "Expected a positive id."})
    return int(value)


def _csv_cell(value):
    """Spreadsheets run cells starting = + - @ as formulas; a customer could
    type one. A leading apostrophe makes it plain text."""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


class MirrorViewSet(viewsets.ModelViewSet):
    serializer_class = MirrorSerializer
    permission_classes = [IsAdminUser]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        return Mirror.objects.annotate(customer_count=Count("customers"))

    def perform_create(self, serializer):
        last = Mirror.objects.order_by("-order").values_list("order", flat=True).first()
        serializer.save(order=(last or 0) + 1)

    def perform_update(self, serializer):
        old_artwork = serializer.instance.artwork.name
        mirror = serializer.save()
        if old_artwork and mirror.artwork.name != old_artwork:
            storage = mirror.artwork.storage
            transaction.on_commit(lambda: storage.delete(old_artwork))

    def perform_destroy(self, instance):
        storage, name = instance.artwork.storage, instance.artwork.name
        with transaction.atomic():
            instance.delete()
            if name:
                transaction.on_commit(lambda: storage.delete(name))

    @action(detail=False, methods=["post"])
    def reorder(self, request):
        ids = request.data.get("ids")
        if (not isinstance(ids, list) or len(ids) > 1000 or len(set(map(str, ids))) != len(ids)
                or any(type(pk) is not int or pk <= 0 for pk in ids)):
            return Response({"ids": "Expected up to 1000 unique positive mirror ids."}, status=400)
        with transaction.atomic():
            for position, pk in enumerate(ids, start=1):
                Mirror.objects.filter(pk=pk).update(order=position, updated_at=timezone.now())
        cache.delete_many(["mirrors_version", "mirrors_list_data"])
        return Response({"ok": True})

    @action(detail=True, methods=["post"])
    def duplicate(self, request, pk=None):
        source = self.get_object()
        last = Mirror.objects.order_by("-order").values_list("order", flat=True).first()
        artwork_copy = None
        if source.artwork:
            try:
                with source.artwork.open("rb") as f:
                    ext = source.artwork.name.rsplit(".", 1)[-1].lower()
                    artwork_copy = ContentFile(f.read(), name=f"{source.slug}-copy.{ext}")
            except FileNotFoundError:
                artwork_copy = None
        if artwork_copy is None:
            return Response({"detail": "Source mirror artwork file is unavailable."}, status=400)
        clone = Mirror(
            name=f"{source.name[:70]} (Copy)",
            subtitle=source.subtitle,
            artwork=artwork_copy,
            bg=source.bg,
            ink=source.ink,
            gold=source.gold,
            accent=source.accent,
            light=source.light,
            arch=source.arch,
            selfie=dict(source.selfie),
            product=dict(source.product),
            is_active=False,
            order=(last or 0) + 1,
        )
        clone.save()
        _clear_admin_caches()
        return Response(MirrorSerializer(clone, context={"request": request}).data, status=status.HTTP_201_CREATED)


def _customer_date_bounds(params):
    """Interpret the inclusive date range using the store's timezone."""
    period = params.get("period")
    today_date = timezone.localdate()
    if period == "today":
        first = last = today_date
    elif period == "yesterday":
        first = last = today_date - timedelta(days=1)
    elif period == "7d":
        first, last = today_date - timedelta(days=6), today_date
    elif period == "30d":
        first, last = today_date - timedelta(days=29), today_date
    else:
        dates = {}
        for name in ("date_from", "date_to"):
            raw = params.get(name)
            if not raw:
                continue
            try:
                day = parse_date(raw)
            except ValueError:
                day = None
            if day is None or day.year in (1, 9999):
                raise ValidationError({name: "Enter a valid date (YYYY-MM-DD)."})
            dates[name] = day
        first, last = dates.get("date_from"), dates.get("date_to")
        if first and last and first > last:
            raise ValidationError({"date_to": "To date must be on or after From date."})
    zone = timezone.get_current_timezone()
    bounds = {}
    if first:
        bounds["created_at__gte"] = timezone.make_aware(datetime.combine(first, datetime.min.time()), zone)
    if last:
        bounds["created_at__lt"] = timezone.make_aware(datetime.combine(last + timedelta(days=1), datetime.min.time()), zone)
    return bounds


def _delete_customer_files(instance):
    files = [(f.storage, f.name) for f in (
        instance.poster, instance.selfie, instance.poster_thumb, instance.selfie_thumb,
        instance.invoice_image, instance.whatsapp_proof, instance.follow_proof,
        instance.instagram_proof, instance.more_proof,
    ) if f]
    pdf_path = _paired_invoice_pdf(instance.invoice_image.name)
    if pdf_path:
        files.append((instance.invoice_image.storage, pdf_path))
    return files


class CustomerViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = CustomerSerializer
    permission_classes = [IsAdminUser]
    pagination_class = AdminPagination

    def get_serializer_class(self):
        return CustomerDetailSerializer if self.action == "retrieve" else CustomerSerializer

    def get_queryset(self):
        qs = Customer.objects.select_related("mirror", "branch", "repeat_of").prefetch_related("events")
        params = self.request.query_params
        if params.get("abandoned"):
            qs = _link_unsent(qs)
        if params.get("video"):
            qs = qs.filter(video_review=True)
        if params.get("pending_proof"):
            qs = qs.filter(
                Q(whatsapp_proof_status="pending")
                | Q(follow_proof_status="pending")
                | Q(instagram_proof_status="pending")
                | Q(more_proof_status="pending")
            )
        reached = params.get("reached")
        if reached == "shared":
            qs = qs.filter(events__kind__in=CustomerEvent.SHARE_KINDS).distinct()
        elif reached:
            qs = qs.filter(events__kind=reached).distinct()
        reward = params.get("reward")
        if reward == "any":
            qs = qs.exclude(reward="")
        elif reward == "none":
            qs = qs.filter(reward="")
        elif reward:
            qs = qs.filter(reward=reward[:40])
        rating = params.get("rating")
        if rating == "any":
            qs = qs.filter(rating__isnull=False)
        elif rating in ("1", "2", "3", "4", "5"):
            qs = qs.filter(rating=int(rating))
        claimed = params.get("claimed")
        if claimed in ("1", "true"):
            qs = _annotate_claim_state(qs).filter(_claim_state="gift_claimed")
        elif claimed in ("0", "false"):
            qs = _annotate_claim_state(qs).exclude(reward="").exclude(_claim_state="gift_claimed")
        season = params.get("season")
        if season == "karthigai":
            qs = qs.filter(mirror__slug="karthigai-deepam")
        elif season == "ammavasai":
            qs = qs.filter(mirror__slug="aasai-ammavasai")
        elif season == "other":
            qs = qs.exclude(mirror__slug__in=["karthigai-deepam", "aasai-ammavasai"])
        mirror = params.get("mirror")
        if mirror:
            qs = qs.filter(mirror_id=_positive_id(mirror, "mirror"))
        branch = params.get("branch")
        if branch == "none":
            qs = qs.filter(branch__isnull=True)
        elif branch:
            qs = qs.filter(branch_id=_positive_id(branch, "branch"))
        search = params.get("q")
        if search:
            qs = qs.filter(
                Q(name__icontains=search) | Q(phone__icontains=search)
                | Q(imei__icontains=search) | Q(invoice_number__icontains=search)
                | Q(product_details__icontains=search) | Q(instagram_id__icontains=search)
            )
        qs = qs.filter(**_customer_date_bounds(params))
        sort = params.get("sort")
        sort_map = {
            "oldest": ("created_at", "id"),
            "bill_desc": ("-bill_value", "-created_at"),
            "bill_asc": ("bill_value", "-created_at"),
            "rating_desc": ("-rating", "-created_at"),
            "rating_asc": ("rating", "-created_at"),
        }
        if sort in sort_map:
            qs = qs.order_by(*sort_map[sort])
        return qs

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        clean_base = Customer.objects.filter(pk__in=queryset.values("pk"))
        today_start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        agg = clean_base.aggregate(
            total=Count("id"),
            today=Count("id", filter=Q(created_at__gte=today_start)),
            total_sales=Sum("bill_value"),
            avg_bill=Avg("bill_value"),
            gifts_given=Count("id", filter=~Q(reward="")),
            posters_made=Count("id", filter=~Q(poster="")),
            pending_proofs=Count(
                "id",
                filter=Q(whatsapp_proof_status="pending")
                | Q(follow_proof_status="pending")
                | Q(instagram_proof_status="pending")
                | Q(more_proof_status="pending"),
            ),
        )
        agg["gifts_claimed"] = _annotate_claim_state(clean_base).filter(_claim_state="gift_claimed").count()
        agg["total_sales"] = float(agg["total_sales"] or 0)
        agg["avg_bill"] = round(float(agg["avg_bill"] or 0), 2)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            resp = self.get_paginated_response(serializer.data)
            resp.data["summary"] = agg
            return resp
        serializer = self.get_serializer(queryset, many=True)
        return Response({"count": len(serializer.data), "results": serializer.data, "summary": agg})

    def update(self, request, *args, **kwargs):
        instance = self.get_object()
        ser = CustomerAdminUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        changed_fields = []
        for field in ("name", "email", "product_details", "instagram_id", "facebook_profile"):
            if field in data and getattr(instance, field) != data[field]:
                setattr(instance, field, data[field])
                changed_fields.append(field)
        if "branch" in data:
            new_branch = data["branch"]
            if instance.branch_id != (new_branch.pk if new_branch else None):
                instance.branch = new_branch
                instance.branch_name = new_branch.name if new_branch else ""
                changed_fields.extend(["branch", "branch_name"])
        note = data.get("admin_note", "").strip()
        with transaction.atomic():
            if changed_fields:
                instance.save(update_fields=[*changed_fields, "updated_at"])
                _log(instance, "admin_edited", by=request.user.get_username(), fields=changed_fields)
            if note:
                _log(instance, "admin_note", by=request.user.get_username(), note=note)
        _clear_admin_caches()
        instance = self.get_queryset().get(pk=instance.pk)
        return Response(CustomerDetailSerializer(instance, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="claim-gift")
    def claim_gift(self, request, pk=None):
        customer = self.get_object()
        claimed = request.data.get("claimed") in (True, "true", "1", 1)
        note = str(request.data.get("note", "")).strip()[:200]
        kind = "gift_claimed" if claimed else "gift_unclaimed"
        detail = {"by": request.user.get_username()}
        if note:
            detail["note"] = note
        _log(customer, kind, **detail)
        _clear_admin_caches()
        return Response({
            "gift_claimed": claimed,
            "gift_claimed_by": request.user.get_username() if claimed else "",
            "gift_claimed_at": timezone.now().isoformat() if claimed else None,
        })

    @action(detail=True, methods=["post"], url_path="mark-sent")
    def mark_sent(self, request, pk=None):
        customer = self.get_object()
        _log(customer, "whatsapp_sent", version=customer.link_version, by=request.user.get_username())
        _clear_admin_caches()
        return Response({"ok": True, "link": spin_link(customer.spin_token) if customer.spin_token else ""})

    @action(detail=True, methods=["post"], url_path="regenerate-link")
    def regenerate_link(self, request, pk=None):
        customer = self.get_object()
        customer.spin_token = secrets.token_urlsafe(24)
        customer.link_version += 1
        with transaction.atomic():
            customer.save(update_fields=["spin_token", "link_version", "updated_at"])
            _log(customer, "link_regenerated", version=customer.link_version, by=request.user.get_username())
        return Response({
            "phone": customer.phone,
            "link": spin_link(customer.spin_token),
            "link_version": customer.link_version,
        })

    @action(detail=False, methods=["post"], url_path="bulk")
    def bulk_action(self, request):
        ids = request.data.get("ids")
        act = request.data.get("action")
        if not isinstance(ids, list) or not (1 <= len(ids) <= 200) or any(type(i) is not int or i <= 0 for i in ids):
            return Response({"ids": "Select between 1 and 200 customers."}, status=400)
        if act not in ("claim_gift", "unclaim_gift", "verify_proofs", "delete"):
            return Response({"action": "Unsupported bulk action."}, status=400)
        targets = list(Customer.objects.filter(pk__in=ids))
        by = request.user.get_username()
        affected = 0
        if act in ("claim_gift", "unclaim_gift"):
            kind = "gift_claimed" if act == "claim_gift" else "gift_unclaimed"
            with transaction.atomic():
                for c in targets:
                    if c.reward or act == "unclaim_gift":
                        _log(c, kind, by=by)
                        affected += 1
        elif act == "verify_proofs":
            with transaction.atomic():
                for c in targets:
                    changed = []
                    for p_kind, (img_field, st_field, _) in PROOFS.items():
                        if getattr(c, img_field) and getattr(c, st_field) != "verified":
                            setattr(c, st_field, "verified")
                            changed.append(st_field)
                            _log(c, f"{p_kind}_verified", by=by)
                    if changed:
                        c.save(update_fields=[*changed, "updated_at"])
                        affected += 1
        elif act == "delete":
            all_files = []
            for c in targets:
                all_files.extend(_delete_customer_files(c))
            with transaction.atomic():
                affected = len(targets)
                Customer.objects.filter(pk__in=[c.pk for c in targets]).delete()
                transaction.on_commit(lambda: [s.delete(n) for s, n in all_files])
        _clear_admin_caches()
        return Response({"ok": True, "affected": affected})

    @action(detail=True, methods=["get"], url_path="invoice-pdf")
    def invoice_pdf(self, request, pk=None):
        from .extract import MAX_BYTES, UnreadableInvoice, invoice_pdf

        image = self.get_object().invoice_image
        if not image:
            raise NotFound("This customer has no saved invoice.")
        paired_path = _paired_invoice_pdf(image.name)
        try:
            document = image.storage.open(paired_path, "rb") if paired_path else None
        except FileNotFoundError:
            document = None

        if document is None:
            try:
                with image.storage.open(image.name, "rb") as stored_image:
                    data = stored_image.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise UnreadableInvoice("The saved invoice preview is too large.")
                document = io.BytesIO(invoice_pdf(data))
            except FileNotFoundError as exc:
                raise NotFound("The saved invoice file could not be found.") from exc
            except UnreadableInvoice as exc:
                raise ValidationError({"invoice": str(exc)}) from exc
        response = FileResponse(document, content_type="application/pdf", filename="invoice.pdf")
        response["Cache-Control"] = "private, no-store, max-age=0"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def perform_destroy(self, instance):
        files = _delete_customer_files(instance)
        with transaction.atomic():
            instance.delete()
            transaction.on_commit(lambda: [storage.delete(name) for storage, name in files])
        _clear_admin_caches()

    @action(detail=False, methods=["get"])
    def failed(self, request):
        """Latest checks that were refused; these never became customers."""
        rows = CustomerEvent.objects.filter(kind="check_failed").order_by("-created_at")[:200]
        return Response(CustomerEventSerializer(rows, many=True).data)

    @action(detail=False, methods=["get"])
    def abandoned(self, request):
        """Everyone who filled the form but never got a link."""
        unsent = CustomerSerializer(
            _link_unsent(Customer.objects.all()).order_by("-created_at")[:200], many=True
        ).data
        return Response({
            "link_not_sent": unsent,
            "check_failed": CustomerEventSerializer(_failed_attempts()[:200], many=True).data,
        })

    @action(detail=False, methods=["get"], url_path="export")
    def export(self, request):
        """Stream customer records without retaining the full CSV in memory."""
        import csv
        class Output:
            def write(self, value):
                return value
        rows = self.get_queryset().order_by("created_at")
        writer = csv.writer(Output())
        def content():
            yield writer.writerow([
                'id', 'phone', 'name', 'branch', 'mirror', 'reward', 'gift_claimed', 'same_face_as',
                'consent_at', 'created_at', 'poster_url', 'selfie_url', 'stage', 'rating', 'review',
                'terms_accepted_at', 'video_review', 'instagram_id', 'email', 'product_details',
                'imei', 'invoice_number', 'bill_value', 'invoice_image_url',
                'whatsapp_proof_status', 'follow_proof_status', 'instagram_proof_status',
            ])
            for c in rows.iterator(chunk_size=500):
                claimed = gift_claim_state(c.events.all())[0]
                yield writer.writerow([_csv_cell(v) for v in [
                    c.pk, c.phone, c.name, c.branch_name, c.mirror_name, c.reward,
                    'yes' if claimed else 'no',
                    c.repeat_of.phone if c.repeat_of else '',
                    c.consent_at.isoformat() if c.consent_at else '',
                    c.created_at.isoformat(),
                    request.build_absolute_uri(c.poster.url) if c.poster else '',
                    request.build_absolute_uri(c.selfie.url) if c.selfie else '',
                    c.stage, c.rating or '', c.review,
                    c.terms_accepted_at.isoformat() if c.terms_accepted_at else '',
                    'yes' if c.video_review else 'no',
                    c.instagram_id, c.email, c.product_details, c.imei, c.invoice_number,
                    c.bill_value or '',
                    request.build_absolute_uri(c.invoice_image.url) if c.invoice_image else '',
                    c.whatsapp_proof_status, c.follow_proof_status, c.instagram_proof_status,
                ]])
        response = StreamingHttpResponse(content(), content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="sky-customers-{timezone.localdate():%Y%m%d}.csv"'
        return response


def _platform_counts(customers, kinds):
    """{"whatsapp": 3, ...}: how many such events per platform."""
    rows = (
        CustomerEvent.objects.filter(customer__in=customers, kind__in=kinds)
        .values("kind").annotate(n=Count("id"))
    )
    return {r["kind"].rsplit("_", 1)[1]: r["n"] for r in rows}


def _customer_stats(customers):
    """Counts the dashboard shows, for all customers or one branch."""
    today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    # Counts that used to take a query each now come back together.
    totals = customers.aggregate(
        customers=Count("id"),
        customers_today=Count("id", filter=Q(created_at__gte=today)),
        gifts=Count("id", filter=~Q(reward="")),
        posters=Count("id", filter=~Q(poster="")),
        repeat_faces=Count("id", filter=Q(repeat_of__isnull=False)),
        total_sales=Sum("bill_value"),
        avg_bill=Avg("bill_value"),
        rating_avg=Avg("rating"), rating_n=Count("rating"),
        **{
            f"day{i}": Count("id", filter=Q(created_at__gte=d, created_at__lt=d + timedelta(days=1)))
            for i, d in enumerate(days)
        },
    )
    totals["total_sales"] = float(totals["total_sales"] or 0)
    totals["avg_bill"] = round(float(totals["avg_bill"] or 0), 2)
    totals["gifts_claimed"] = _annotate_claim_state(customers).filter(_claim_state="gift_claimed").count()
    per_day = [{"date": d.date().isoformat(), "count": totals.pop(f"day{i}")} for i, d in enumerate(days)]
    platform_rows = list(CustomerEvent.objects.filter(customer__in=customers, kind__in=CustomerEvent.SHARE_KINDS + CustomerEvent.OPEN_KINDS + CustomerEvent.POSTED_KINDS).values("kind").annotate(n=Count("id")))
    def platform_counts(kinds):
        return {r["kind"].rsplit("_", 1)[1]: r["n"] for r in platform_rows if r["kind"] in kinds}
    rating = {"avg": totals.pop("rating_avg"), "n": totals.pop("rating_n")}
    steps = {
        "checked": Q(events__kind="checked"),
        "whatsapp_sent": Q(events__kind="whatsapp_sent"),
        "link_opened": Q(events__kind="link_opened"),
        "spun": Q(events__kind="spun"),
        "poster_saved": Q(events__kind="poster_saved"),
        "shared": Q(events__kind__in=CustomerEvent.SHARE_KINDS),
    }
    funnel = customers.aggregate(**{k: Count("id", filter=q, distinct=True) for k, q in steps.items()})
    rewards = (
        customers.exclude(reward="").values("reward").annotate(n=Count("id")).order_by("-n")
    )
    top = (
        customers.exclude(mirror_name="").values("mirror_name")
        .annotate(n=Count("id")).order_by("-n")[:5]
    )
    return {
        "funnel": funnel,
        "abandoned": _link_unsent(customers).count(),
        "shares": platform_counts(CustomerEvent.SHARE_KINDS),
        "share_opened": platform_counts(CustomerEvent.OPEN_KINDS),
        "posted": platform_counts(CustomerEvent.POSTED_KINDS),
        "rating": rating,
        "reviews": list(
            customers.exclude(rating=None).order_by("-updated_at")
            .values("id", "name", "phone", "branch_name", "rating", "review", "updated_at")[:6]
        ),
        **totals,
        "per_day": per_day,
        "rewards": [{"id": r["reward"], "n": r["n"]} for r in rewards],
        "top_mirrors": [{"name": m["mirror_name"], "n": m["n"]} for m in top],
    }


@api_view(["GET"])
@permission_classes([IsAdminUser])
def sharers(request, platform):
    """Everyone who shared on one platform: each customer once, with how often
    they shared and their proof. Newest first, 15 a page."""
    if platform not in ("instagram", "whatsapp", "facebook", "more"):
        return Response({"detail": "Unknown platform."}, status=404)
    kinds = [f"share_opened_{platform}", f"shared_{platform}", f"posted_{platform}"]
    if platform == "instagram":
        kinds += ["follow_opened", "follow_proof_sent", "instagram_proof_sent",
                  "ig_poster1_sent", "ig_poster2_sent", "ig_poster3_sent"]
    elif platform == "whatsapp":
        kinds += ["wa_poster1_sent", "wa_poster2_sent", "wa_poster3_sent"]
    elif platform == "more":
        kinds += ["more_proof_sent"]
    events = CustomerEvent.objects.filter(kind__in=kinds, customer__isnull=False)
    proof_filter = request.query_params.get("proof")
    if proof_filter in ("pending", "verified", "rejected"):
        if platform == "whatsapp":
            events = events.filter(customer__whatsapp_proof_status=proof_filter)
        elif platform == "instagram":
            events = events.filter(
                Q(customer__follow_proof_status=proof_filter)
                | Q(customer__instagram_proof_status=proof_filter)
            )
        elif platform == "more":
            events = events.filter(customer__more_proof_status=proof_filter)
    rows = (
        events
        .values("customer").annotate(last=Max("created_at"),
                                     shares=Count("id", filter=Q(kind=f"shared_{platform}")),
                                     opened=Count("id", filter=Q(kind=f"share_opened_{platform}")))
        .order_by("-last")
    )
    total = rows.count()
    page = request.query_params.get("page", "1")
    page = int(page) if page.isdigit() and int(page) > 0 else 1
    chunk = list(rows[(page - 1) * 15: page * 15])
    customers = {c.pk: c for c in Customer.objects.filter(pk__in=[r["customer"] for r in chunk])}
    proof = {}
    for e in CustomerEvent.objects.filter(customer__in=customers, kind=f"posted_{platform}").order_by("created_at"):
        proof[e.customer_id] = e.detail.get("url", "") or "screenshot"
    results = []
    for r in chunk:
        c = customers[r["customer"]]
        if platform == "whatsapp":
            image, image_status = c.whatsapp_proof, c.whatsapp_proof_status
        elif platform == "instagram":
            image, image_status = c.follow_proof, c.follow_proof_status
        elif platform == "more":
            image, image_status = c.more_proof, c.more_proof_status
        else:
            image, image_status = None, ""
        post_shot = c.instagram_proof if platform == "instagram" else None
        row = {
            "customer": c.pk, "name": c.name, "phone": c.phone, "branch": c.branch_name,
            "instagram_id": c.instagram_id, "facebook": c.facebook_profile, "reward": c.reward,
            "shares": r["shares"], "opened": r["opened"], "last": r["last"],
            "customer_link": spin_link(c.spin_token) if c.spin_token else "",
            "proof": proof.get(c.pk, ""),
            "screenshot": image.url if image else "",
            "screenshot_status": image_status,
            "post_screenshot": post_shot.url if post_shot else "",
            "post_screenshot_status": c.instagram_proof_status if platform == "instagram" else "",
        }
        if platform == "whatsapp":
            for i in range(1, 4):
                f = getattr(c, f"wa_poster{i}")
                row[f"wa_poster{i}"] = f.url if f else ""
                row[f"wa_poster{i}_status"] = getattr(c, f"wa_poster{i}_status") or ""
        elif platform == "instagram":
            for i in range(1, 4):
                f = getattr(c, f"ig_poster{i}")
                row[f"ig_poster{i}"] = f.url if f else ""
                row[f"ig_poster{i}_status"] = getattr(c, f"ig_poster{i}_status") or ""
        results.append(row)
    proved_kinds = [f"posted_{platform}"]
    if platform == "instagram":
        proved_kinds += ["follow_proof_sent", "instagram_proof_sent"]
    elif platform == "more":
        proved_kinds += ["more_proof_sent"]
    return Response({
        "count": total,
        "results": results,
        "proved": len(set(CustomerEvent.objects.filter(kind__in=proved_kinds).values_list("customer", flat=True))),
    })


@api_view(["GET"])
@permission_classes([IsAdminUser])
def rejections(request):
    """Refused checks still waiting: what was typed and what Django read."""
    return Response(CustomerEventSerializer(_failed_attempts()[:200], many=True, context={"ids": True}).data)


def _resolve(event, how, user):
    """Marks a refusal (and that number's earlier ones) as handled."""
    for e in CustomerEvent.objects.filter(kind="check_failed", phone=event.phone):
        e.detail = {**e.detail, "resolved": how, "resolved_by": user.get_username()}
        e.save(update_fields=["detail"])
    _clear_admin_caches()


@api_view(["POST"])
@permission_classes([IsAdminUser])
def approve_rejection(request, pk):
    """An admin checked the refused purchase by hand: file it with the
    corrected details and return the spin link to send."""
    event = CustomerEvent.objects.filter(pk=pk, kind="check_failed").first()
    if event is None:
        return Response({"detail": "This rejection no longer exists."}, status=404)
    ser = ApprovalSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    data = ser.validated_data
    data["ocr_text"] = event.detail.get("ocr_text", "")
    customer = _save_purchase(data, _branch(data["branch"]), approved_by=request.user.get_username())
    _resolve(event, "approved", request.user)
    return Response({"phone": customer.phone, "link": spin_link(customer.spin_token)})


@api_view(["POST"])
@permission_classes([IsAdminUser])
def dismiss_rejection(request, pk):
    event = CustomerEvent.objects.filter(pk=pk, kind="check_failed").first()
    if event is None:
        return Response({"detail": "This rejection no longer exists."}, status=404)
    _resolve(event, "dismissed", request.user)
    return Response({"ok": True})


@api_view(["GET"])
@permission_classes([IsAdminUser])
def server_status(request):
    """The VPS's CPU, memory, storage and network, and who is online now."""
    from .server import snapshot

    return Response({**snapshot(), "live": live_visitors()})


@api_view(["GET"])
@permission_classes([IsAdminUser])
def database_backup(request):
    """The whole database (every table and row) as a .sql file, streamed."""
    import os
    import subprocess

    from django.db import connection

    db = settings.DATABASES["default"]
    name = f"sky-database-{timezone.localtime():%Y%m%d-%H%M}.sql"
    if connection.vendor == "mysql":
        proc = subprocess.Popen(
            ["mysqldump", "--single-transaction", "--quick", "--no-tablespaces",
             "--routines", "-h", db["HOST"] or "127.0.0.1", "-P", str(db["PORT"] or 3306),
             "-u", db["USER"], db["NAME"]],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**os.environ, "MYSQL_PWD": db["PASSWORD"]},  # never on the command line
        )

        def chunks():
            try:
                yield from iter(lambda: proc.stdout.read(64 * 1024), b"")
            finally:
                proc.stdout.close()
                proc.wait()

        body = chunks()
    else:
        connection.ensure_connection()
        body = (line + "\n" for line in connection.connection.iterdump())
    response = StreamingHttpResponse(body, content_type="application/sql")
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    response["Cache-Control"] = "no-store"
    return response


def _dump_database(dest):
    """Write the whole database as SQL to the open binary file ``dest``."""
    import os
    import subprocess

    from django.db import connection

    db = settings.DATABASES["default"]
    if connection.vendor == "mysql":
        subprocess.run(
            ["mysqldump", "--single-transaction", "--quick", "--no-tablespaces",
             "--routines", "-h", db["HOST"] or "127.0.0.1", "-P", str(db["PORT"] or 3306),
             "-u", db["USER"], db["NAME"]],
            stdout=dest, stderr=subprocess.PIPE, check=True,
            env={**os.environ, "MYSQL_PWD": db["PASSWORD"]},  # never on the command line
        )
    else:
        connection.ensure_connection()
        for line in connection.connection.iterdump():
            dest.write((line + "\n").encode())


class _Chunks:
    """File-like sink for tarfile's stream mode; hands out what was written."""

    def __init__(self):
        self.parts = []

    def write(self, data):
        self.parts.append(bytes(data))
        return len(data)

    def take(self):
        out, self.parts = b"".join(self.parts), []
        return out


FULL_BACKUP_LOCK = "full-backup-running"


@api_view(["GET"])
@permission_classes([IsAdminUser])
def full_backup(request):
    """Database dump + every uploaded file (MEDIA_ROOT) + manifest, as one
    streamed .tar. Photos are already compressed, so the tar is not gzipped
    (faster, less CPU). One backup at a time."""
    import json
    import os
    import tarfile
    import tempfile
    from pathlib import Path

    from django.core.cache import cache

    if not cache.add(FULL_BACKUP_LOCK, 1, timeout=3600):
        return Response({"detail": "A full backup is already being prepared. Please wait for it to finish."},
                        status=status.HTTP_409_CONFLICT)
    stamp = f"{timezone.localtime():%Y%m%d-%H%M}"
    root = f"sky-backup-{stamp}"
    media = Path(settings.MEDIA_ROOT)
    try:
        sql = tempfile.NamedTemporaryFile(prefix="sky-db-", suffix=".sql", delete=False)
        with sql:
            _dump_database(sql)
    except Exception:
        cache.delete(FULL_BACKUP_LOCK)
        try:
            os.unlink(sql.name)
        except Exception:
            pass
        return Response({"detail": "The database could not be exported. Please try again."},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    files = []
    if media.is_dir():
        for path in sorted(media.rglob("*")):
            if path.is_file() and not path.is_symlink():
                files.append(path)

    def stream():
        sink = _Chunks()
        try:
            with tarfile.open(fileobj=sink, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                tar.add(sql.name, arcname=f"{root}/database.sql")
                yield sink.take()
                total = 0
                for path in files:
                    try:
                        tar.add(str(path), arcname=f"{root}/media/{path.relative_to(media).as_posix()}")
                        total += path.stat().st_size
                    except (FileNotFoundError, PermissionError):
                        continue  # deleted or unreadable while the backup ran
                    chunk = sink.take()
                    if chunk:
                        yield chunk
                manifest = json.dumps({
                    "created": timezone.localtime().isoformat(),
                    "database": "database.sql",
                    "database_bytes": os.path.getsize(sql.name),
                    "media_files": len(files),
                    "media_bytes": total,
                    "restore": [
                        "MySQL: mysql -u <user> -p <database> < database.sql",
                        "Media: copy media/ into MEDIA_ROOT (e.g. /var/lib/skymirror/media)",
                    ],
                }, indent=2).encode()
                info = tarfile.TarInfo(f"{root}/manifest.json")
                info.size = len(manifest)
                info.mtime = int(timezone.now().timestamp())
                import io
                tar.addfile(info, io.BytesIO(manifest))
            yield sink.take()
        finally:
            try:
                os.unlink(sql.name)
            except Exception:
                pass
            cache.delete(FULL_BACKUP_LOCK)

    response = StreamingHttpResponse(stream(), content_type="application/x-tar")
    response["Content-Disposition"] = f'attachment; filename="{root}.tar"'
    response["Cache-Control"] = "no-store"
    response["X-Accel-Buffering"] = "no"
    return response


def _sharer_customer_counts():
    """Distinct customer counts per sharing platform for sidebar badges."""
    counts = {}
    for p in ("instagram", "whatsapp", "facebook", "more"):
        kinds = [f"share_opened_{p}", f"shared_{p}", f"posted_{p}"]
        if p == "instagram":
            kinds += ["follow_opened", "follow_proof_sent", "instagram_proof_sent"]
        elif p == "more":
            kinds += ["more_proof_sent"]
        counts[p] = CustomerEvent.objects.filter(kind__in=kinds, customer__isnull=False).values("customer").distinct().count()
    return counts


def _unresolved_client_errors(limit=200):
    rows = []
    for e in CustomerEvent.objects.filter(kind="client_error").order_by("-created_at", "-id")[:limit]:
        if not e.detail.get("resolved"):
            rows.append(e)
    return rows


@api_view(["GET"])
@permission_classes([IsAdminUser])
def stats(request):
    season = request.query_params.get("season")
    if season == "karthigai":
        customers = Customer.objects.filter(mirror__slug="karthigai-deepam")
    elif season == "ammavasai":
        customers = Customer.objects.filter(mirror__slug="aasai-ammavasai")
    elif season == "other":
        customers = Customer.objects.exclude(mirror__slug__in=["karthigai-deepam", "aasai-ammavasai"])
    else:
        customers = Customer.objects.all()

    cache_key = f"admin_stats:{season or 'all'}"
    cached = cache.get(cache_key)
    if cached:
        # Always keep live visitor count fresh even on cached stats.
        return Response({**cached, "live": live_count()})

    data = _customer_stats(customers)
    failed_attempts = _failed_attempts()
    pending_verifications = Customer.objects.filter(
        Q(whatsapp_proof_status="pending")
        | Q(follow_proof_status="pending")
        | Q(instagram_proof_status="pending")
        | Q(more_proof_status="pending")
    ).count()
    client_errors = len(_unresolved_client_errors(500))
    mirrors_agg = Mirror.objects.aggregate(mirrors=Count("id"), active_mirrors=Count("id", filter=Q(is_active=True)))
    branches_count = Branch.objects.count()
    spin_items_count = SpinItem.objects.count()
    video_count = Customer.objects.filter(video_review=True).count()
    reviews_count = Customer.objects.filter(rating__isnull=False).count()
    sharer_badges = _sharer_customer_counts()

    data.update(
        **mirrors_agg,
        branches=branches_count,
        spin_items=spin_items_count,
        pending_verifications=pending_verifications,
        client_errors=client_errors,
        video_reviews=video_count,
        reviews_count=reviews_count,
        sharer_counts=sharer_badges,
        badges={
            "customers": Customer.objects.count(),
            "rejections": len(failed_attempts),
            "verifications": pending_verifications,
            "branches": branches_count,
            "mirrors": mirrors_agg["mirrors"],
            "spin_items": spin_items_count,
            "instagram": sharer_badges["instagram"],
            "facebook": sharer_badges["facebook"],
            "whatsapp": sharer_badges["whatsapp"],
            "more": sharer_badges["more"],
            "video": video_count,
            "reviews": reviews_count,
            "diagnostics": client_errors,
        },
        branch_sales=[
            {"id": b.pk, "name": b.name, "value": b.value, "n": b.n}
            for b in Branch.objects.annotate(
                value=Sum("customers__bill_value"), n=Count("customers")
            ).filter(value__gt=0).order_by("-value")[:8]
        ],
        live=live_count(),
        failed_checks=CustomerEvent.objects.filter(kind="check_failed").count(),
        abandoned=_link_unsent(Customer.objects.all()).count() + len(failed_attempts),
        top_branches=list(
            Branch.objects.annotate(n=Count("customers")).order_by("-n", "name").values("id", "name", "n")
        ),
        season=season or "all",
    )
    cache.set(cache_key, data, 10)
    return Response(data)


@api_view(["GET"])
@permission_classes([IsAdminUser])
def verifications(request):
    """Unified proof moderation queue across WhatsApp, Instagram Follow, Instagram Post, and Other shares."""
    status_filter = request.query_params.get("status", "pending")
    kind_filter = request.query_params.get("kind", "")
    qs = Customer.objects.select_related("branch", "mirror").prefetch_related("events").filter(
        ~Q(whatsapp_proof="") | ~Q(follow_proof="") | ~Q(instagram_proof="") | ~Q(more_proof="")
    )
    if kind_filter in PROOFS:
        img_f, st_f, _ = PROOFS[kind_filter]
        qs = qs.exclude(**{img_f: ""})
        if status_filter in ("pending", "verified", "rejected"):
            qs = qs.filter(**{st_f: status_filter})
    elif status_filter in ("pending", "verified", "rejected"):
        qs = qs.filter(
            Q(whatsapp_proof_status=status_filter)
            | Q(follow_proof_status=status_filter)
            | Q(instagram_proof_status=status_filter)
            | Q(more_proof_status=status_filter)
        )
    qs = qs.order_by("-updated_at")
    counts = Customer.objects.aggregate(
        pending=Count(
            "id",
            filter=Q(whatsapp_proof_status="pending")
            | Q(follow_proof_status="pending")
            | Q(instagram_proof_status="pending")
            | Q(more_proof_status="pending"),
        ),
        verified=Count(
            "id",
            filter=Q(whatsapp_proof_status="verified")
            | Q(follow_proof_status="verified")
            | Q(instagram_proof_status="verified")
            | Q(more_proof_status="verified"),
        ),
        rejected=Count(
            "id",
            filter=Q(whatsapp_proof_status="rejected")
            | Q(follow_proof_status="rejected")
            | Q(instagram_proof_status="rejected")
            | Q(more_proof_status="rejected"),
        ),
    )
    paginator = AdminPagination()
    page = paginator.paginate_queryset(qs, request)
    rows = CustomerSerializer(page, many=True, context={"request": request}).data
    resp = paginator.get_paginated_response(rows)
    resp.data["counts"] = counts
    return resp


@api_view(["GET"])
@permission_classes([IsAdminUser])
def analytics(request):
    """Deep-dive 30-day trends, hourly store activity, prize odds vs wins, and branch leaderboard."""
    cached = cache.get("admin_analytics")
    if cached and not request.query_params.get("fresh"):
        return Response(cached)

    today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    days = [today - timedelta(days=offset) for offset in range(29, -1, -1)]
    day_filters = {}
    for i, d in enumerate(days):
        nxt = d + timedelta(days=1)
        w = Q(created_at__gte=d, created_at__lt=nxt)
        day_filters[f"c_{i}"] = Count("id", filter=w)
        day_filters[f"s_{i}"] = Count("id", filter=w & ~Q(reward=""))
        day_filters[f"p_{i}"] = Count("id", filter=w & ~Q(poster=""))
        day_filters[f"v_{i}"] = Sum("bill_value", filter=w)
    agg = Customer.objects.aggregate(**day_filters)
    daily = [
        {
            "date": d.date().isoformat(),
            "customers": agg[f"c_{i}"],
            "spins": agg[f"s_{i}"],
            "posters": agg[f"p_{i}"],
            "sales": float(agg[f"v_{i}"] or 0),
        }
        for i, d in enumerate(days)
    ]

    # 24-hour distribution in store timezone
    tz = timezone.get_current_timezone()
    hour_rows = (
        Customer.objects.annotate(hr=ExtractHour("created_at", tzinfo=tz))
        .values("hr")
        .annotate(n=Count("id"))
    )
    hours_map = {r["hr"]: r["n"] for r in hour_rows if r["hr"] is not None}
    hours = [{"hour": h, "count": hours_map.get(h, 0)} for h in range(24)]

    # Prize distribution & claim tracking
    win_rows = {
        r["reward"]: {"wins": r["wins"], "sales": float(r["sales"] or 0)}
        for r in Customer.objects.exclude(reward="").values("reward").annotate(
            wins=Count("id"), sales=Sum("bill_value")
        )
    }
    claimed_by_reward = {
        r["reward"]: r["n"]
        for r in _annotate_claim_state(Customer.objects.exclude(reward=""))
        .filter(_claim_state="gift_claimed")
        .values("reward")
        .annotate(n=Count("id"))
    }
    spin_items = list(SpinItem.objects.all())
    total_active_weight = sum(max(i.weight, 1) for i in spin_items if i.is_active) or 1
    prizes = []
    seen_slugs = set()
    for item in spin_items:
        seen_slugs.add(item.slug)
        w = win_rows.get(item.slug, {"wins": 0, "sales": 0.0})
        prizes.append({
            "id": item.pk,
            "slug": item.slug,
            "name": item.name,
            "min_bill": float(item.min_bill),
            "max_bill": float(item.max_bill) if item.max_bill is not None else None,
            "weight": item.weight,
            "weight_share": round(100 * max(item.weight, 1) / total_active_weight, 1) if item.is_active else 0.0,
            "is_active": item.is_active,
            "wins": w["wins"],
            "claimed": claimed_by_reward.get(item.slug, 0),
            "sales": w["sales"],
        })
    for slug, w in win_rows.items():
        if slug not in seen_slugs:
            prizes.append({
                "id": None, "slug": slug, "name": slug.replace("-", " ").title(),
                "min_bill": 0, "max_bill": None, "weight": 0, "weight_share": 0.0,
                "is_active": False, "wins": w["wins"],
                "claimed": claimed_by_reward.get(slug, 0), "sales": w["sales"],
            })

    # Star rating distribution 1..5
    rating_rows = {
        r["rating"]: r["n"]
        for r in Customer.objects.exclude(rating=None).values("rating").annotate(n=Count("id"))
    }
    ratings = {str(star): rating_rows.get(star, 0) for star in range(1, 6)}

    # Branch leaderboard
    branch_qs = Branch.objects.annotate(
        customers_n=Count("customers", distinct=True),
        sales_total=Sum("customers__bill_value"),
        bill_avg=Avg("customers__bill_value"),
        spins_n=Count("customers", filter=~Q(customers__reward=""), distinct=True),
        posters_n=Count("customers", filter=~Q(customers__poster=""), distinct=True),
        rating_avg=Avg("customers__rating"),
        pending_n=Count(
            "customers",
            filter=Q(customers__whatsapp_proof_status="pending")
            | Q(customers__follow_proof_status="pending")
            | Q(customers__instagram_proof_status="pending")
            | Q(customers__more_proof_status="pending"),
            distinct=True,
        ),
    ).order_by("-sales_total", "-customers_n", "name")
    shared_by_branch = {
        r["customer__branch"]: r["n"]
        for r in CustomerEvent.objects.filter(
            kind__in=CustomerEvent.SHARE_KINDS, customer__branch__isnull=False
        ).values("customer__branch").annotate(n=Count("customer", distinct=True))
    }
    leaderboard = [
        {
            "id": b.pk,
            "name": b.name,
            "slug": b.slug,
            "is_active": b.is_active,
            "customers": b.customers_n,
            "sales": float(b.sales_total or 0),
            "avg_bill": round(float(b.bill_avg or 0), 2),
            "spins": b.spins_n,
            "posters": b.posters_n,
            "shares": shared_by_branch.get(b.pk, 0),
            "rating_avg": round(float(b.rating_avg), 2) if b.rating_avg is not None else None,
            "pending_proofs": b.pending_n,
        }
        for b in branch_qs
    ]

    payload = {
        "daily": daily,
        "hours": hours,
        "prizes": prizes,
        "ratings": ratings,
        "branches": leaderboard,
    }
    cache.set("admin_analytics", payload, 20)
    return Response(payload)


@api_view(["GET"])
@permission_classes([IsAdminUser])
def activity_feed(request):
    """Live stream of recent store/customer events plus client crash diagnostics."""
    kind = request.query_params.get("kind", "")
    events_qs = CustomerEvent.objects.select_related("customer").exclude(kind="client_error")
    if kind:
        events_qs = events_qs.filter(kind=kind)
    recent_events = [
        {
            "id": e.pk,
            "kind": e.kind,
            "phone": e.phone or (e.customer.phone if e.customer else ""),
            "customer_id": e.customer_id,
            "customer_name": e.customer.name if e.customer else "",
            "branch": e.customer.branch_name if e.customer else e.detail.get("branch", ""),
            "detail": e.detail,
            "created_at": e.created_at.isoformat(),
        }
        for e in events_qs.order_by("-created_at", "-id")[:100]
    ]
    errors = [
        {
            "id": e.pk,
            "detail": e.detail,
            "created_at": e.created_at.isoformat(),
        }
        for e in _unresolved_client_errors(50)
    ]
    return Response({"events": recent_events, "client_errors": errors})


@api_view(["POST"])
@permission_classes([IsAdminUser])
def clear_client_errors(request):
    """Marks one or all unresolved client_error logs as resolved."""
    pk = request.data.get("id")
    target_id = _positive_id(pk, "id") if pk else None
    by = request.user.get_username()
    count = 0
    for e in _unresolved_client_errors(500):
        if target_id and e.pk != target_id:
            continue
        e.detail = {**e.detail, "resolved": True, "resolved_by": by}
        e.save(update_fields=["detail"])
        count += 1
    _clear_admin_caches()
    return Response({"ok": True, "cleared": count})


class SpinItemViewSet(viewsets.ModelViewSet):
    """Wheel gifts and the bill range each one is for."""

    serializer_class = SpinItemSerializer
    permission_classes = [IsAdminUser]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        wins = Subquery(
            Customer.objects.filter(reward=OuterRef("slug"))
            .values("reward")
            .annotate(c=Count("id"))
            .values("c")[:1],
            output_field=IntegerField(),
        )
        return SpinItem.objects.annotate(win_count=Coalesce(wins, 0))


class BranchViewSet(viewsets.ModelViewSet):
    """Stores: add, edit, delete; each has a studio link and a QR code.
    Deleting a branch keeps its customers (their records keep the name)."""

    serializer_class = BranchSerializer
    permission_classes = [IsAdminUser]

    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        return Branch.objects.annotate(
            customer_count=Count("customers"), sales=Sum("customers__bill_value")
        ).order_by("-customer_count", "name")

    def get_serializer_context(self):
        """How far each branch's customers have got, for the cards' bars."""
        steps = {"sent": ["whatsapp_sent"], "opened": ["link_opened"], "spun": ["spun"],
                 "posters": ["poster_saved"], "shared": CustomerEvent.SHARE_KINDS}
        journey = {}
        for step, kinds in steps.items():
            rows = (
                CustomerEvent.objects.filter(kind__in=kinds, customer__branch__isnull=False)
                .values("customer__branch").annotate(n=Count("customer", distinct=True))
            )
            for row in rows:
                journey.setdefault(row["customer__branch"], {})[step] = row["n"]
        return {**super().get_serializer_context(), "journey": journey}

    @action(detail=True, methods=["get"])
    def stats(self, request, pk=None):
        branch = self.get_object()
        return Response(_customer_stats(Customer.objects.filter(branch=branch)))

    @action(detail=True, methods=["get"])
    def qr(self, request, pk=None):
        """PNG QR code of the branch link; ?download=1 saves it as a file."""
        from io import BytesIO

        import qrcode
        from django.http import HttpResponse

        branch = self.get_object()
        code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=12, border=3)
        code.add_data(branch_link(branch))
        code.make(fit=True)
        out = BytesIO()
        code.make_image(fill_color="#17120d", back_color="white").save(out, format="PNG")
        response = HttpResponse(out.getvalue(), content_type="image/png")
        response["Cache-Control"] = "private, no-store"
        if request.query_params.get("download"):
            response["Content-Disposition"] = f'attachment; filename="SKY-{branch.slug}-QR.png"'
        return response


class PublicBranch(APIView):
    """Branch name for the studio, from its link (?branch=<slug>)."""

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [MirrorPollThrottle]

    def get(self, request, slug):
        key = f"branch_public:{slug}"
        data = cache.get(key)
        if data is None:
            branch = Branch.objects.filter(slug=slug, is_active=True).first()
            if branch is None:
                return Response({"detail": INACTIVE_BRANCH}, status=status.HTTP_404_NOT_FOUND)
            data = PublicBranchSerializer(branch).data
            cache.set(key, data, 30)
        return Response(data)


@staff_member_required(login_url="mirror-login")
@ensure_csrf_cookie
def dashboard(request):
    return render(request, "mirrors/dashboard.html")


class LockoutLoginView(LoginView):
    """Staff login that locks a username or network out after repeated failures."""

    template_name = "mirrors/login.html"
    max_failures = 5
    lockout_seconds = 15 * 60

    def _keys(self):
        ip = client_ip(self.request)
        user = self.request.POST.get("username", "").strip().lower()[:150]
        return [f"login-fail:ip:{ip}", f"login-fail:user:{user}"]

    def _locked(self):
        return any((cache.get(k) or 0) >= self.max_failures for k in self._keys())

    def post(self, request, *args, **kwargs):
        if self._locked():
            # A bound login form checks the password when validated, which
            # would let a locked-out guesser keep testing passwords.
            form = self.form_class(request=self.request)
            form.cleaned_data = {}
            form.add_error(None, "Too many failed sign-ins. Try again in 15 minutes.")
            return self.render_to_response(self.get_context_data(form=form))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        for key in self._keys():
            cache.add(key, 0, timeout=self.lockout_seconds)
            cache.incr(key)
        return super().form_invalid(form)

    def form_valid(self, form):
        cache.delete_many(self._keys())
        return super().form_valid(form)


@require_safe
def invoice_media(request, filename):
    """Serve an invoice preview to authenticated staff only."""
    if not (request.user.is_authenticated and request.user.is_staff):
        response = HttpResponse(status=403)
    else:
        try:
            response = FileResponse(default_storage.open(f"customers/{filename}", "rb"), content_type="image/jpeg")
        except FileNotFoundError:
            response = HttpResponse(status=404)
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    response["Vary"] = "Cookie"
    return response


@require_safe
def spin_item_image(request, slug, filename):
    """Serve only artwork currently assigned to the requested wheel item."""
    extension = filename.rpartition(".")[2].lower()
    content_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(extension)
    if not content_type or not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:jpe?g|png|webp)", filename, flags=re.IGNORECASE):
        return HttpResponse(status=404)
    item = SpinItem.objects.filter(slug=slug, image=f"customers/{filename}").only("image").first()
    if not item:
        return HttpResponse(status=404)
    try:
        response = FileResponse(item.image.open("rb"), content_type=content_type)
    except FileNotFoundError:
        return HttpResponse(status=404)
    response["Cache-Control"] = "no-cache"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_safe
def customer_media(request, filename):
    """Staff may view customer images; a bearer token may read its own poster."""
    path = f"customers/{filename}"
    allowed = request.user.is_authenticated and request.user.is_staff
    if not allowed:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        allowed = bool(scheme.lower() == "bearer" and token and len(token) <= 128 and
                       Customer.objects.filter(spin_token=token).filter(
                           Q(poster=path) | Q(selfie=path) | Q(poster_thumb=path) | Q(selfie_thumb=path),
                       ).exists())
    if not allowed:
        response = HttpResponse(status=403)
    elif not re.fullmatch(r"[a-zA-Z0-9_-]+\.(?:jpe?g|png|webp)", filename, flags=re.IGNORECASE):
        response = HttpResponse(status=404)
    else:
        try:
            response = FileResponse(default_storage.open(path, "rb"))
        except FileNotFoundError:
            response = HttpResponse(status=404)
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    response["Vary"] = "Cookie, Authorization"
    return response
