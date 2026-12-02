import re
from datetime import datetime, time
from decimal import Decimal
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django.db import transaction as db_transaction
from inventory.models import ProductStock, IngredientStock, StockAdjustment
from accounts.models import AuditLog
from .models import Product, Transaction, PaymentRecord, TransactionItem
from .serializers import (
    ProductSerializer,
    TransactionSerializer,
    TransactionReceiptSerializer,
    POSCheckoutSerializer,
)
from .services import (
    is_cake_or_pastry_prod,
    is_hub_branch,
    convert_to_ingredient_unit,
    process_pos_transaction,
    process_pos_refund
)

class ProductListView(generics.ListAPIView):
    serializer_class = ProductSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.role != 'Staff' and not user.is_superuser:
            return Product.objects.none()

        branch = user.branch
        if branch:
            # POS terminal ONLY returns products that have a ProductStock record at that branch
            assigned_product_ids = ProductStock.objects.filter(branch=branch).values_list('product_id', flat=True)
            return Product.objects.filter(
                is_active=True,
                product_ID__in=assigned_product_ids
            ).select_related('category').prefetch_related('bom_ingredients__ingredient').order_by('product_name')

        return Product.objects.filter(is_active=True).select_related('category').prefetch_related('bom_ingredients__ingredient').order_by('product_name')

    def get_serializer_context(self):
        context = super().get_serializer_context()
        user = self.request.user
        branch = getattr(user, 'branch', None)
        if branch:
            context['branch'] = branch
            context['product_stock_map'] = {
                ps.product_id: int(ps.quantity_available)
                for ps in ProductStock.objects.filter(branch=branch)
            }
            context['ingredient_stock_map'] = {
                ist.ingredient_id: ist
                for ist in IngredientStock.objects.filter(branch=branch)
            }
        return context

class TransactionListView(generics.ListAPIView):
    serializer_class = TransactionSerializer
    permission_classes = [IsAuthenticated]
    
    def get_queryset(self):
        user = self.request.user
        if user.role != 'Staff' and not user.is_superuser:
            return Transaction.objects.none()

        include_refunded = str(self.request.query_params.get('include_refunded', '')).strip().lower() in ('true', '1', 'yes')
        qs = Transaction.objects.filter(branch=user.branch)
        if include_refunded:
            qs = qs.filter(transaction_status__in=['Completed', 'Refunded'])
        else:
            qs = qs.filter(transaction_status='Completed')
        tz = timezone.get_current_timezone()
        from_date = getattr(self, '_parsed_from_date', None)
        to_date = getattr(self, '_parsed_to_date', None)
        if from_date:
            qs = qs.filter(transaction_date__gte=timezone.make_aware(datetime.combine(from_date, time.min), tz))
        if to_date:
            qs = qs.filter(transaction_date__lte=timezone.make_aware(datetime.combine(to_date, time.max), tz))

        return qs.select_related('branch', 'user', 'refunded_by').prefetch_related('items__product', 'payments').order_by('-transaction_date')[:100]

    def list(self, request, *args, **kwargs):
        from_str = (request.query_params.get('from_date') or '').strip()
        to_str = (request.query_params.get('to_date') or '').strip()
        self._parsed_from_date = None
        self._parsed_to_date = None
        try:
            if from_str and from_str.lower() not in ('null', 'none', 'n/a'):
                self._parsed_from_date = datetime.strptime(from_str[:10], '%Y-%m-%d').date()
            if to_str and to_str.lower() not in ('null', 'none', 'n/a'):
                self._parsed_to_date = datetime.strptime(to_str[:10], '%Y-%m-%d').date()
        except ValueError:
            return Response({"error": "Invalid date format. Use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)

        if self._parsed_from_date and self._parsed_to_date and self._parsed_from_date > self._parsed_to_date:
            return Response({"error": "From date cannot be later than To date."}, status=status.HTTP_400_BAD_REQUEST)
        return super().list(request, *args, **kwargs)


class TransactionReceiptDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, txn_id):
        txn = (
            Transaction.objects.select_related('branch', 'user', 'refunded_by')
            .prefetch_related('items__product', 'payments')
            .filter(transaction_ID=txn_id)
            .first()
        )
        if not txn:
            return Response({"error": "Transaction not found."}, status=status.HTTP_404_NOT_FOUND)

        user = request.user
        role = getattr(user, 'role', '')
        is_owner_or_admin = (role in ('Business Owner', 'Admin', 'System Admin', 'System Administrator') or user.is_superuser)
        if not is_owner_or_admin:
            if role not in ('Staff', 'Branch Manager') or not user.branch or txn.branch_id != user.branch_id:
                return Response(
                    {"error": "Access denied: You can only view receipts for your assigned branch."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        serializer = TransactionReceiptSerializer(txn)
        return Response(serializer.data, status=status.HTTP_200_OK)

class TransactionCreateView(APIView):
    permission_classes = [IsAuthenticated]
    
    @db_transaction.atomic
    def post(self, request):
        user = request.user
        if user.role != 'Staff' and not user.is_superuser:
            return Response(
                {"error": "Access denied. Only Staff can process transactions."}, 
                status=status.HTTP_403_FORBIDDEN
            )
            
        branch = user.branch
        if not branch:
            return Response(
                {"error": "Only branch-assigned staff can process transactions."}, 
                status=status.HTTP_403_FORBIDDEN
            )
            
        data = request.data
        try:
            raw_items = data.get('items', [])
            if not raw_items:
                return Response({"error": "No items provided for transaction."}, status=status.HTTP_400_BAD_REQUEST)

            serializer = POSCheckoutSerializer(data=data)
            if not serializer.is_valid():
                first_err = next(iter(serializer.errors.values()))
                err_msg = str(first_err[0]) if isinstance(first_err, list) else str(first_err)
                return Response({"error": err_msg}, status=status.HTTP_400_BAD_REQUEST)

            vdata = serializer.validated_data
            items_data = vdata['items']
            discount_type = vdata.get('discount_type') or ''
            discount_id_count = vdata.get('discount_id_count', 1)
            idempotency_key = vdata.get('idempotency_key')
            amount_tendered = vdata.get('amount_tendered')

            # --- E-Wallet Reference Number Validation ---
            payment_method = vdata.get('payment_method', 'Cash')
            reference_number = str(vdata.get('reference_number') or '').strip()

            if payment_method in ('E-Wallet', 'Split Payment'):
                if not reference_number:
                    return Response(
                        {"error": "An E-Wallet reference number is required for this payment method."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                if not re.fullmatch(r'^\d{13}$', reference_number):
                    return Response(
                        {"error": "E-Wallet reference number must be exactly 13 digits (numbers only)."},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            txn = process_pos_transaction(
                branch=branch,
                user=user,
                items_data=items_data,
                payment_data={'payment_method': payment_method, 'reference_number': reference_number},
                discount_type=discount_type,
                discount_id_count=discount_id_count,
                idempotency_key=idempotency_key,
                amount_tendered=amount_tendered,
            )
            recovered = bool(getattr(txn, '_recovered', False))
            breakdown = getattr(txn, '_discount_breakdown', {})
            pm_list = list(txn.payments.all())
            pm_name = pm_list[0].payment_method if pm_list else payment_method

            return Response(
                {
                    "message": "Existing transaction receipt recovered safely (no duplicate charge)." if recovered else "Transaction successful. Inventory deducted.",
                    "recovered": recovered,
                    "transaction_ID": txn.transaction_ID,
                    "idempotency_key": txn.idempotency_key,
                    "subtotal_amount": float(txn.subtotal_amount),
                    "discount_amount": float(txn.discount_amount),
                    "total_amount": float(txn.total_amount),
                    "payment_method": pm_name,
                    "discount_id_count": breakdown.get('discount_id_count', 0),
                    "beverages_discounted": breakdown.get('beverages_discounted', 0),
                    "food_discounted": breakdown.get('food_discounted', 0),
                },
                status=status.HTTP_200_OK if recovered else status.HTTP_201_CREATED
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class TransactionRefundView(APIView):
    permission_classes = [IsAuthenticated]

    def _parse_restock_flag(self, request):
        raw = None
        if isinstance(request.data, dict) and 'restock_items' in request.data:
            raw = request.data.get('restock_items')
        elif 'restock_items' in request.query_params:
            raw = request.query_params.get('restock_items')
        if raw is None:
            return False
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ('true', '1', 'yes', 'on')

    @db_transaction.atomic
    def _handle_refund(self, request, txn_id):
        if request.user.role != 'Staff' and not request.user.is_superuser:
            return Response(
                {"error": "Access denied. Only Staff can process refunds."},
                status=status.HTTP_403_FORBIDDEN
            )

        refund_reason = ''
        if isinstance(request.data, dict):
            refund_reason = str(request.data.get('refund_reason') or '').strip()
        if not refund_reason:
            refund_reason = str(request.query_params.get('refund_reason') or '').strip()
        if not refund_reason:
            return Response(
                {"error": "A non-empty refund_reason is mandatory to process any refund."},
                status=status.HTTP_400_BAD_REQUEST
            )

        restock_items = self._parse_restock_flag(request)

        try:
            txn, restocked_skus = process_pos_refund(
                txn_id=txn_id,
                branch=request.user.branch,
                user=request.user,
                refund_reason=refund_reason,
                restock_items=restock_items,
            )
            return Response({
                "message": f"TXN-{txn_id} successfully refunded.",
                "transaction_ID": txn.transaction_ID,
                "transaction_status": txn.transaction_status,
                "refund_reason": txn.refund_reason,
                "refund_restocked": txn.refund_restocked,
                "restocked_items": restocked_skus,
                "refunded_amount": float(txn.total_amount),
            }, status=status.HTTP_200_OK)
        except Transaction.DoesNotExist:
            return Response({"error": "Transaction not found."}, status=status.HTTP_404_NOT_FOUND)
        except ValueError as ve:
            return Response({"error": str(ve)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, txn_id):
        return self._handle_refund(request, txn_id)

    def post(self, request, txn_id):
        return self._handle_refund(request, txn_id)
