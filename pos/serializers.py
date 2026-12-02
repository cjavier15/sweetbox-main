from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from django.utils import timezone
from rest_framework import serializers
from .models import ProductCategory, Product, Transaction, TransactionItem, PaymentRecord
from inventory.models import ProductStock, IngredientStock
from inventory.utils import is_batch_expired
from .services import (
    is_cake_or_pastry_prod,
    is_hub_branch,
    convert_to_ingredient_unit,
    convert_bom_to_ing_unit
)

class ProductSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.category_name', read_only=True)
    quantity_available = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = ['product_ID', 'category_name', 'product_name', 'price', 'is_active', 'quantity_available']

    def get_quantity_available(self, obj):
        branch = None
        request = self.context.get('request')
        if request and hasattr(request.user, 'branch') and request.user.branch:
            branch = request.user.branch
        elif 'branch' in self.context and self.context['branch']:
            branch = self.context['branch']

        if not branch:
            return 0
        is_cp = is_cake_or_pastry_prod(obj)

        # Case A: Pre-Made Cake or Pastry at ANY branch
        if is_cp:
            if 'product_stock_map' in self.context:
                return max(0, self.context['product_stock_map'].get(obj.product_ID, 0))
            stock = ProductStock.objects.filter(branch=branch, product=obj).first()
            return max(0, int(stock.quantity_available)) if stock else 0

        # Case B: Made-to-Order Meal or Drink (Daily kitchen prep cap AND BOM Ingredient bottleneck)
        # 1. Check branch's ProductStock row (daily prep/portion limit)
        if 'product_stock_map' in self.context:
            prep_stock_qty = self.context['product_stock_map'].get(obj.product_ID, None)
        else:
            ps_rec = ProductStock.objects.filter(branch=branch, product=obj).first()
            prep_stock_qty = int(ps_rec.quantity_available) if ps_rec else None

        if prep_stock_qty is None or prep_stock_qty <= 0:
            return 0

        # 2. Check BOM IngredientStock bottleneck
        recipes = list(obj.bom_ingredients.all())
        if not recipes:
            return prep_stock_qty

        min_servings = float('inf')
        now = timezone.now()
        ing_map = self.context.get('ingredient_stock_map')

        for bom in recipes:
            ing = bom.ingredient
            if ing_map is not None:
                ing_stock = ing_map.get(bom.ingredient_id)
            else:
                ing_stock = IngredientStock.objects.filter(branch=branch, ingredient=ing).first()

            if not ing_stock or ing_stock.quantity_available <= 0:
                return 0
            if ing_stock.expiry_date and is_batch_expired(ing_stock.expiry_date, now=now):
                return 0

            req_converted = convert_to_ingredient_unit(bom.quantity_required, bom.measurement_unit, ing.measurement_unit)
            if req_converted <= Decimal('0.00'):
                continue

            servings = int(Decimal(str(ing_stock.quantity_available)) // req_converted)
            if servings <= 0:
                return 0

            if servings < min_servings:
                min_servings = servings

        bom_servings = int(min_servings) if min_servings != float('inf') else 0
        return max(0, min(prep_stock_qty, bom_servings))

class TransactionItemSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source='product.product_name', read_only=True)

    class Meta:
        model = TransactionItem
        fields = ['product', 'product_name', 'quantity', 'unit_price', 'discount_amount', 'subtotal', 'unit_cogs']

class PaymentRecordReceiptSerializer(serializers.ModelSerializer):
    payment_time = serializers.SerializerMethodField()

    class Meta:
        model = PaymentRecord
        fields = ['payment_ID', 'payment_method', 'amount_paid', 'reference_number', 'payment_time']

    def get_payment_time(self, obj):
        if not obj.payment_time:
            return None
        return timezone.localtime(obj.payment_time, ZoneInfo('Asia/Manila')).isoformat()


class TransactionSerializer(serializers.ModelSerializer):
    items = TransactionItemSerializer(many=True, read_only=True)
    # Expose the payment method associated with this transaction
    payment_method = serializers.SerializerMethodField()
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    branch_address = serializers.CharField(source='branch.address', read_only=True)
    cashier_name = serializers.SerializerMethodField()
    vat_amount = serializers.SerializerMethodField()
    payments = PaymentRecordReceiptSerializer(many=True, read_only=True)
    refunded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = Transaction
        fields = [
            'transaction_ID', 'branch', 'branch_name', 'branch_address', 'cashier_name',
            'subtotal_amount', 'discount_type', 'discount_amount', 'vat_amount',
            'total_amount', 'transaction_status', 'transaction_date', 'idempotency_key',
            'refund_reason', 'refunded_at', 'refunded_by_name', 'refund_restocked',
            'items', 'payments', 'payment_method'
        ]

    def get_payment_method(self, obj):
        payments = list(obj.payments.all())
        return payments[0].payment_method if payments else "N/A"

    def get_cashier_name(self, obj):
        return obj.user.name if obj.user else "POS Staff"

    def get_vat_amount(self, obj):
        total = Decimal(str(obj.total_amount or 0))
        vat = total - (total / Decimal('1.12'))
        return f"{vat.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"

    def get_refunded_by_name(self, obj):
        if obj.transaction_status != 'Refunded' or not obj.refunded_by:
            return None
        return obj.refunded_by.name


class TransactionReceiptSerializer(serializers.ModelSerializer):
    transaction_id = serializers.IntegerField(source='transaction_ID', read_only=True)
    transaction_code = serializers.SerializerMethodField()
    branch_name = serializers.CharField(source='branch.name', read_only=True)
    branch_address = serializers.CharField(source='branch.address', read_only=True)
    cashier_name = serializers.SerializerMethodField()
    transaction_date = serializers.SerializerMethodField()
    vat_amount = serializers.SerializerMethodField()
    items = TransactionItemSerializer(many=True, read_only=True)
    payments = PaymentRecordReceiptSerializer(many=True, read_only=True)
    refunded_at = serializers.SerializerMethodField()
    refunded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = Transaction
        fields = [
            'transaction_id',
            'transaction_ID',
            'transaction_code',
            'branch',
            'branch_name',
            'branch_address',
            'cashier_name',
            'transaction_date',
            'transaction_status',
            'items',
            'subtotal_amount',
            'discount_type',
            'discount_amount',
            'vat_amount',
            'total_amount',
            'payments',
            'refund_reason',
            'refunded_at',
            'refunded_by_name',
            'refund_restocked',
        ]

    def get_transaction_code(self, obj):
        return f"TXN-{obj.transaction_ID}"

    def get_cashier_name(self, obj):
        return obj.user.name if obj.user else "POS Staff"

    def get_transaction_date(self, obj):
        if not obj.transaction_date:
            return None
        return timezone.localtime(obj.transaction_date, ZoneInfo('Asia/Manila')).isoformat()

    def get_vat_amount(self, obj):
        total = Decimal(str(obj.total_amount or 0))
        vat = total - (total / Decimal('1.12'))
        return f"{vat.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"

    def get_refunded_at(self, obj):
        if obj.transaction_status != 'Refunded' or not obj.refunded_at:
            return None
        return timezone.localtime(obj.refunded_at, ZoneInfo('Asia/Manila')).isoformat()

    def get_refunded_by_name(self, obj):
        if obj.transaction_status != 'Refunded' or not obj.refunded_by:
            return None
        return obj.refunded_by.name


class POSCheckoutItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField(required=False)
    product = serializers.IntegerField(required=False)
    quantity = serializers.IntegerField(min_value=1)
    unit_price = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.00'))

    def validate(self, attrs):
        if attrs.get('product_id') is None and attrs.get('product') is None:
            raise serializers.ValidationError("Each item must include 'product_id' or 'product'.")
        return attrs


class POSCheckoutSerializer(serializers.Serializer):
    items = POSCheckoutItemSerializer(many=True)
    discount_type = serializers.CharField(required=False, allow_blank=True, allow_null=True, default='')
    discount_id_count = serializers.IntegerField(required=False, default=1, min_value=1)
    payment_method = serializers.CharField(required=False, default='Cash')
    reference_number = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None)
    discount_amount = serializers.DecimalField(max_digits=10, decimal_places=2, required=False, allow_null=True)
    total_amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    amount_tendered = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    idempotency_key = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=64, default=None)

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError("No items provided for transaction.")
        return value
