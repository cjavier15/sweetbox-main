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
from .serializers import ProductSerializer, TransactionSerializer, POSCheckoutSerializer
from .services import (
    is_cake_or_pastry_prod,
    is_hub_branch,
    convert_to_ingredient_unit,
    process_pos_transaction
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

        qs = Transaction.objects.filter(
            branch=user.branch, 
            transaction_status='Completed'
        )
        tz = timezone.get_current_timezone()
        from_date = getattr(self, '_parsed_from_date', None)
        to_date = getattr(self, '_parsed_to_date', None)
        if from_date:
            qs = qs.filter(transaction_date__gte=timezone.make_aware(datetime.combine(from_date, time.min), tz))
        if to_date:
            qs = qs.filter(transaction_date__lte=timezone.make_aware(datetime.combine(to_date, time.max), tz))

        return qs.prefetch_related('items__product', 'payments').order_by('-transaction_date')[:100]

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
            )
            breakdown = getattr(txn, '_discount_breakdown', {})

            return Response(
                {
                    "message": "Transaction successful. Inventory deducted.",
                    "transaction_ID": txn.transaction_ID,
                    "subtotal_amount": float(txn.subtotal_amount),
                    "discount_amount": float(txn.discount_amount),
                    "total_amount": float(txn.total_amount),
                    "discount_id_count": breakdown.get('discount_id_count', 0),
                    "beverages_discounted": breakdown.get('beverages_discounted', 0),
                    "food_discounted": breakdown.get('food_discounted', 0),
                }, 
                status=status.HTTP_201_CREATED
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class TransactionRefundView(APIView):
    permission_classes = [IsAuthenticated]
    
    @db_transaction.atomic
    def delete(self, request, txn_id):
        if request.user.role != 'Staff' and not request.user.is_superuser:
            return Response(
                {"error": "Access denied. Only Staff can process refunds."}, 
                status=status.HTTP_403_FORBIDDEN
            )
            
        try:
            txn = Transaction.objects.get(transaction_ID=txn_id, branch=request.user.branch)
            if txn.transaction_status == 'Refunded':
                return Response({"error": "Transaction has already been refunded."}, status=status.HTTP_400_BAD_REQUEST)
                
            is_hub = is_hub_branch(txn.branch)

            # 1. Rollback Inventory
            for item in txn.items.select_related('product__category').all():
                product = item.product
                is_cake_or_pastry = is_cake_or_pastry_prod(product)

                if is_cake_or_pastry:
                    # Restore finished ProductStock
                    stock, _ = ProductStock.objects.select_for_update().get_or_create(
                        branch=txn.branch, product=product,
                        defaults={'quantity_available': Decimal('0.00'), 'reorder_threshold': Decimal('5.00')}
                    )
                    stock.quantity_available += Decimal(str(item.quantity))
                    stock.save()

                    StockAdjustment.objects.create(
                        user=request.user,
                        product_inventory=stock,
                        adjustment_type='Stock-in',
                        quantity_change=Decimal(str(item.quantity)),
                        reason=f"POS Refund TXN-{txn.transaction_ID}"
                    )
                else:
                    # Restore ProductStock portion count if a ProductStock record exists for this Made-to-Order item
                    prod_stock = ProductStock.objects.select_for_update().filter(branch=txn.branch, product=product).first()
                    if prod_stock:
                        prod_stock.quantity_available += Decimal(str(item.quantity))
                        prod_stock.save()
                        StockAdjustment.objects.create(
                            user=request.user,
                            product_inventory=prod_stock,
                            adjustment_type='Stock-in',
                            quantity_change=Decimal(str(item.quantity)),
                            reason=f"POS Refund TXN-{txn.transaction_ID}"
                        )

                    # Restore raw ingredients to IngredientStock at branch
                    boms = list(product.bom_ingredients.select_related('ingredient').all())
                    for bom in boms:
                        ing = bom.ingredient
                        deduct_per_serving = convert_to_ingredient_unit(bom.quantity_required, bom.measurement_unit, ing.measurement_unit)
                        restore_qty = deduct_per_serving * Decimal(str(item.quantity))

                        ing_stock, _ = IngredientStock.objects.select_for_update().get_or_create(
                            branch=txn.branch, ingredient=ing,
                            defaults={'quantity_available': Decimal('0.00'), 'total_cost': Decimal('0.00'), 'reorder_threshold': Decimal('10.00')}
                        )
                        ing_stock.quantity_available += restore_qty
                        ing_stock.total_cost += round(ing.cost_per_unit * restore_qty, 2)
                        ing_stock.save()

                        StockAdjustment.objects.create(
                            user=request.user,
                            ingredients_inventory=ing_stock,
                            adjustment_type='Stock-in',
                            quantity_change=restore_qty,
                            reason=f"POS Refund TXN-{txn.transaction_ID}"
                        )
                    
            # 2. Mark as Refunded
            txn.transaction_status = 'Refunded'
            txn.save()

            AuditLog.objects.create(
                user=request.user,
                action="Refund",
                module="POS",
                details=f"Refunded transaction TXN-{txn_id} totaling ₱{txn.total_amount}"
            )
            return Response({"message": f"TXN-{txn_id} successfully refunded."})
            
        except Transaction.DoesNotExist:
            return Response({"error": "Transaction not found."}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
