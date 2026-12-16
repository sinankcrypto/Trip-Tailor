from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from admin_app.models import PlatformFee
from agency_app.models import AgencyProfile
from bookings.models import Booking
from core.constants import BookingStatus, PaymentMethod, PaymentStatus
from packages.models import Package
from payments.models import Transaction

User = get_user_model()


class RetryPaymentViewTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.url = reverse("retry-payment")

        self.user = User.objects.create_user(
            username="traveler",
            email="traveler@example.com",
            password="Password123!",
        )
        self.other_user = User.objects.create_user(
            username="other",
            email="other@example.com",
            password="Password123!",
        )
        self.agency_user = User.objects.create_user(
            username="agency_owner",
            email="agency@example.com",
            password="Password123!",
            is_agency=True,
        )
        self.agency, _ = AgencyProfile.objects.update_or_create(
            user=self.agency_user,
            defaults={
                "agency_name": "Wanderlust Tours",
                "address": "123 Main St",
                "phone_number": "9999999999",
                "description": "Great trips",
                "stripe_account_id": "acct_test_123",
                "status": AgencyProfile.Status.VERIFIED,
            },
        )
        self.package = Package.objects.create(
            agency=self.agency,
            title="Kerala Backwaters",
            price=Decimal("5000.00"),
            duration=3,
            main_image="https://example.com/kerala.jpg",
            description="Scenic tour",
        )
        PlatformFee.objects.create(percentage=Decimal("10.00"), minimum_fee=Decimal("100.00"))

        self.booking = Booking.objects.create(
            package=self.package,
            user=self.user,
            agency=self.agency,
            no_of_members=2,
            no_of_adults=2,
            no_of_kids=0,
            amount=Decimal("10000.00"),
            date=timezone.localdate() + timedelta(days=5),
            payment_method=PaymentMethod.ONLINE,
            payment_status=PaymentStatus.PENDING,
            booking_status=BookingStatus.ACTIVE,
        )

    @patch("payments.repository.payment_repository.stripe.checkout.Session.expire")
    @patch("payments.repository.payment_repository.stripe.checkout.Session.create")
    def test_retry_pending_payment_cancels_old_pending_txn_and_creates_new_session(
        self, mock_session_create, mock_session_expire
    ):
        old_txn = Transaction.objects.create(
            booking=self.booking,
            user=self.user,
            agency=self.agency,
            stripe_session_id="cs_old_pending",
            amount=10000,
            platform_fee=1000,
            currency="inr",
            status=Transaction.Status.PENDING,
        )
        mock_session = MagicMock()
        mock_session.id = "cs_new_retry"
        mock_session.url = "https://checkout.stripe.com/pay/cs_new_retry"
        mock_session_create.return_value = mock_session

        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["checkout_url"], mock_session.url)

        old_txn.refresh_from_db()
        self.assertEqual(old_txn.status, Transaction.Status.CANCELLED)
        mock_session_expire.assert_called_once_with("cs_old_pending")

        new_txn = Transaction.objects.get(stripe_session_id="cs_new_retry")
        self.assertEqual(new_txn.status, Transaction.Status.PENDING)
        self.assertEqual(new_txn.booking, self.booking)

    @patch("payments.repository.payment_repository.stripe.checkout.Session.create")
    def test_retry_failed_payment_resets_booking_status_to_pending(self, mock_session_create):
        self.booking.payment_status = PaymentStatus.FAILED
        self.booking.save(update_fields=["payment_status"])

        Transaction.objects.create(
            booking=self.booking,
            user=self.user,
            agency=self.agency,
            stripe_session_id="cs_failed_old",
            amount=10000,
            platform_fee=1000,
            currency="inr",
            status=Transaction.Status.FAILED,
        )
        mock_session = MagicMock()
        mock_session.id = "cs_retry_after_fail"
        mock_session.url = "https://checkout.stripe.com/pay/cs_retry_after_fail"
        mock_session_create.return_value = mock_session

        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["checkout_url"], mock_session.url)

        self.booking.refresh_from_db()
        self.assertEqual(self.booking.payment_status, PaymentStatus.PENDING)
        self.assertTrue(Transaction.objects.filter(stripe_session_id="cs_retry_after_fail").exists())

    def test_retry_payment_requires_authentication(self):
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_retry_payment_forbids_other_user(self):
        self.client.force_authenticate(user=self.other_user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_retry_payment_rejects_paid_booking(self):
        self.booking.payment_status = PaymentStatus.PAID
        self.booking.save(update_fields=["payment_status"])

        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retry_payment_rejects_cancelled_booking(self):
        self.booking.booking_status = BookingStatus.CANCELLED
        self.booking.save(update_fields=["booking_status"])

        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retry_payment_rejects_on_hand_booking(self):
        self.booking.payment_method = PaymentMethod.ON_HAND
        self.booking.save(update_fields=["payment_method"])

        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_retry_payment_rejects_missing_or_unknown_booking(self):
        self.client.force_authenticate(user=self.user)

        missing_res = self.client.post(self.url, {}, format="json")
        self.assertEqual(missing_res.status_code, status.HTTP_400_BAD_REQUEST)

        not_found_res = self.client.post(self.url, {"booking_id": 999999}, format="json")
        self.assertEqual(not_found_res.status_code, status.HTTP_404_NOT_FOUND)

    def test_retry_payment_rejects_if_completed_txn_exists(self):
        Transaction.objects.create(
            booking=self.booking,
            user=self.user,
            agency=self.agency,
            stripe_session_id="cs_completed_txn",
            amount=10000,
            platform_fee=1000,
            currency="inr",
            status=Transaction.Status.COMPLETED,
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url, {"booking_id": self.booking.id}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("payments.views.stripe.Webhook.construct_event")
    def test_expired_cancelled_session_webhook_does_not_fail_paid_booking(self, mock_construct_event):
        self.booking.payment_status = PaymentStatus.PAID
        self.booking.save(update_fields=["payment_status"])
        superseded_txn = Transaction.objects.create(
            booking=self.booking,
            user=self.user,
            agency=self.agency,
            stripe_session_id="cs_superseded",
            amount=10000,
            platform_fee=1000,
            currency="inr",
            status=Transaction.Status.CANCELLED,
        )

        mock_construct_event.return_value = {
            "type": "checkout.session.expired",
            "data": {"object": {"id": "cs_superseded"}},
        }

        response = self.client.post(
            reverse("stripe-webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="sig_test",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        superseded_txn.refresh_from_db()
        self.booking.refresh_from_db()
        self.assertEqual(superseded_txn.status, Transaction.Status.CANCELLED)
        self.assertEqual(self.booking.payment_status, PaymentStatus.PAID)
