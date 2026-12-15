import stripe

from django.conf import settings
from django.db import transaction
from django.db.models import Sum, Avg
from django.db.models.functions import Coalesce
from admin_app.models import PlatformFee
from ..models import Transaction, Refund
from bookings.repositories.booking_repository import BookingRepository
from bookings.models import Booking
from core.constants import PaymentStatus, RefundStatus

class PaymentRepository:

    @staticmethod
    def get_transaction_by_payment_intent(payment_intent):
        return Transaction.objects.filter(stripe_payment_intent=payment_intent).first()

    @staticmethod
    def get_transaction_by_session_id(session_id):
        try:
            return Transaction.objects.get(stripe_session_id=session_id)
        except Transaction.DoesNotExist:
            return None
        
    @staticmethod
    def update_transaction_status(transaction, status: Transaction.Status, payment_intent: str = None):
        transaction.status = status
        if payment_intent:
            transaction.stripe_payment_intent = payment_intent
        transaction.save(update_fields=["status", "stripe_payment_intent"])
        return transaction
    
    @staticmethod
    def get_platform_fee(amount):
        
        platform_fee_obj = PlatformFee.get_current_fee()
        if not platform_fee_obj:
            raise ValueError("Platform fee configuration not found")
        

        final_fee = platform_fee_obj.calculate_fee(amount)
        return round(final_fee,2)
    
    @staticmethod
    def get_current_fee():
        return PlatformFee.objects.first()
    
    @staticmethod
    def get_or_create_fee(id):
        return PlatformFee.objects.get_or_create(id=id)
    
    @staticmethod
    def create_checkout_session(booking_id, user, agency, amount):
        fee = PaymentRepository.get_platform_fee(amount)

        platform_fee = int(fee)
        total_amount = int(amount)

        from datetime import datetime, timedelta, timezone

        expires_at = int((datetime.now(timezone.utc) + timedelta(minutes=30)).timestamp() )

        session = stripe.checkout.Session.create(
            payment_method_types=["card"],
            mode="payment",
            line_items=[
                {
                    "price_data":{
                        "currency":"inr",
                        "unit_amount":total_amount*100, #converted to paise since stripe uses paise
                        "product_data":{
                            "name":f"Trip Booking #{booking_id}",
                        },
                    },
                    "quantity":1,
                },
            ],
            payment_intent_data={
                "application_fee_amount":platform_fee*100,
                "transfer_data":{
                    "destination":agency.stripe_account_id,
                },
            },
            success_url=f"{settings.DOMAIN}/booking-success/{booking_id}?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{settings.DOMAIN}/payment/cancel",
            metadata={
                "booking_id":booking_id,
                "user_id":user.id,
                "agency_id":agency.id,
                "platform_fee":platform_fee,
            },
            expires_at=expires_at,
        )
        booking = BookingRepository.get_by_id(booking_id)

        Transaction.objects.create(
            booking=booking,
            user=user,
            agency=agency,
            stripe_session_id=session.id,
            amount=amount,
            platform_fee=platform_fee,
            currency="inr",
            status=Transaction.Status.PENDING,
        )

        return session.url

    @staticmethod
    def retry_checkout_session(booking, user):
        """
        Cancel any prior pending transactions for this booking, reset failed
        booking payment status to pending, and create a fresh Stripe checkout session.
        """
        if Transaction.objects.filter(
            booking=booking, status=Transaction.Status.COMPLETED
        ).exists():
            raise ValueError("Payment has already been completed for this booking")

        pending_session_ids = list(
            Transaction.objects.filter(
                booking=booking, status=Transaction.Status.PENDING
            ).values_list("stripe_session_id", flat=True)
        )

        with transaction.atomic():
            Transaction.objects.filter(
                booking=booking, status=Transaction.Status.PENDING
            ).update(status=Transaction.Status.CANCELLED)

            if booking.payment_status == PaymentStatus.FAILED:
                BookingRepository.update_payment_status(booking, PaymentStatus.PENDING)

            session_url = PaymentRepository.create_checkout_session(
                booking.id, user, booking.agency, booking.amount
            )

        for session_id in pending_session_ids:
            if session_id:
                try:
                    stripe.checkout.Session.expire(session_id)
                except Exception:
                    pass

        return session_url

    @staticmethod
    def list_transactions_for_admin(filters=None, ordering="-created_at"):
        queryset = Transaction.objects.all().select_related('user', 'agency')

        if filters:
            if 'status' in filters:
                queryset = queryset.filter(status=filters["status"])
            if 'agency' in filters:
                queryset= queryset.filter(agency__name__icontains=filters['agency'])
            if 'user' in filters:
                queryset = queryset.filter(user__username__icontains=filters["user"])

        if ordering:
            queryset = queryset.order_by(ordering)

        return queryset
    
    @staticmethod
    def list_transactions_for_user(user, filters=None, ordering="-created_at"):
        queryset = Transaction.objects.filter(user=user)

        if filters:
            if 'status' in filters:
                queryset = queryset.filter(status=filters["status"])
            
        if ordering:
            queryset = queryset.order_by(ordering)

        return queryset
    
    @staticmethod
    def list_transactions_for_agency(agency, filters=None, ordering = "-created_at"):
        queryset = Transaction.objects.filter(agency=agency)

        if filters:
            if "status" in filters:
                queryset = queryset.filter(status=filters["status"])

        if ordering:
            queryset = queryset.order_by(ordering)

        return queryset
    
    @staticmethod
    def total_earning_and_total_platform_fee():
        queryset = Transaction.objects.filter(
            status = Transaction.Status.COMPLETED
            ).aggregate(total_earning=Coalesce(Sum("amount"), 0), total_platform_fee=Coalesce(Sum("platform_fee"), 0))

        return queryset
    
    @staticmethod
    def total_earning_for_agency(agency):
        queryset = Transaction.objects.filter(
            agency=agency,
            status=Transaction.Status.COMPLETED,
        ).aggregate(total_earning=Sum("amount")-Sum("platform_fee"))

        return queryset
    
    @staticmethod
    def get_total_amount_transferred_by_date(start_date=None, end_date=None):
        qs = Transaction.objects.filter(status=Transaction.Status.COMPLETED)

        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)

        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)

        return qs.aggregate(total=Sum("amount"))["total"] or 0
    
    @staticmethod
    def get_total_platform_fee_collected_by_date(start_date=None, end_date=None):
        qs = Transaction.objects.filter(status=Transaction.Status.COMPLETED)

        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)

        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)

        return qs.aggregate(total=Sum("platform_fee"))["total"] or 0
    
    @staticmethod
    def get_average_platform_fee_by_date(start_date=None, end_date=None):
        qs = Transaction.objects.filter(status=Transaction.Status.COMPLETED)

        if start_date:
            qs = qs.filter(created_at__date__gte=start_date)

        if end_date:
            qs = qs.filter(created_at__date__lte=end_date)

        return qs.aggregate(avg=Avg("platform_fee"))["avg"] or 0