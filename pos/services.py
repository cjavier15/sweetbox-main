from decimal import Decimal, ROUND_HALF_UP
from django.db import transaction
from django.utils import timezone
from inventory.models import BillOfMaterial, IngredientStock, ProductStock, StockAdjustment
from accounts.models import AuditLog
from pos.models import Transaction, TransactionItem, Product, PaymentRecord

BEVERAGE_CATEGORY_KEYWORDS = (
    'drink', 'beverage', 'coffee', 'espresso', 'milk tea', 'frappe', 'fruit tea', 'tea'
)

def is_cake_or_pastry_prod(product):
    cat_name = (product.category.category_name if product.category else '').strip().lower()
    return any(k in cat_name for k in ['cake', 'pastry', 'pastries'])

def is_beverage_product(product):
    cat_name = (product.category.category_name if product and product.category else '').strip().lower()
    return any(k in cat_name for k in BEVERAGE_CATEGORY_KEYWORDS)

def calculate_pos_discount_and_totals(resolved_items, discount_type='', discount_id_count=1):
    """
    Enforce the Philippine Senior Citizen / PWD personal-consumption discount rule:
    20% applies strictly to at most N beverage units and at most N food/pastry/cake units
    (highest-priced eligible units first), where N = discount_id_count (>= 1).
    """
    subtotal = Decimal('0.00')
    bev_unit_prices = []
    food_unit_prices = []

    for item in resolved_items:
        product = item['product']
        qty = int(item['quantity'])
        unit_price = Decimal(str(item['unit_price']))
        if qty <= 0:
            raise ValueError("Item quantity must be at least 1.")
        if unit_price < Decimal('0.00'):
            raise ValueError("Item unit price cannot be negative.")
        subtotal += (unit_price * qty)

        bucket = bev_unit_prices if is_beverage_product(product) else food_unit_prices
        bucket.extend([unit_price] * qty)

    subtotal = subtotal.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    d_type_lower = str(discount_type or '').strip().lower()
    is_senior_pwd = bool(d_type_lower and any(tok in d_type_lower for tok in ('senior', 'pwd')))

    if not is_senior_pwd:
        return {
            'subtotal': subtotal,
            'discount_amount': Decimal('0.00'),
            'total': subtotal,
            'discount_id_count': 0,
            'beverages_discounted': 0,
            'food_discounted': 0,
        }

    if isinstance(discount_id_count, bool):
        raise ValueError("Number of valid Senior Citizen / PWD IDs must be at least 1.")
    try:
        id_count = int(discount_id_count if discount_id_count not in (None, '') else 1)
    except (TypeError, ValueError):
        raise ValueError("Number of valid Senior Citizen / PWD IDs must be a valid integer.")
    if id_count < 1:
        raise ValueError("Number of valid Senior Citizen / PWD IDs must be at least 1.")

    bev_unit_prices.sort(reverse=True)
    food_unit_prices.sort(reverse=True)

    eligible_bev = bev_unit_prices[:id_count]
    eligible_food = food_unit_prices[:id_count]
    eligible_subtotal = sum(eligible_bev, Decimal('0.00')) + sum(eligible_food, Decimal('0.00'))

    discount_amount = (eligible_subtotal * Decimal('0.20')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if discount_amount > subtotal:
        discount_amount = subtotal
    total = (subtotal - discount_amount).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    return {
        'subtotal': subtotal,
        'discount_amount': discount_amount,
        'total': total,
        'discount_id_count': id_count,
        'beverages_discounted': len(eligible_bev),
        'food_discounted': len(eligible_food),
    }

def is_hub_branch(branch):
    if not branch:
        return False
    return bool(getattr(branch, 'main_hub', False) or getattr(branch, 'branch_ID', None) == 1 or 'ibaan' in getattr(branch, 'name', '').lower())

def convert_to_ingredient_unit(req_qty, bom_unit, ing_unit):
    b_unit = (bom_unit or '').strip().lower()
    i_unit = (ing_unit or '').strip().lower()
    val = Decimal(str(req_qty))
    if b_unit == i_unit:
        return val
    if b_unit in ['g', 'grams'] and i_unit == 'kg':
        return val / Decimal('1000')
    if b_unit == 'kg' and i_unit in ['g', 'grams']:
        return val * Decimal('1000')
    if b_unit in ['ml', 'milliliters'] and i_unit in ['l', 'liter', 'liters']:
        return val / Decimal('1000')
    if b_unit in ['l', 'liter', 'liters'] and i_unit in ['ml', 'milliliters']:
        return val * Decimal('1000')
    return val

# Alias for backward-compatibility
convert_bom_to_ing_unit = convert_to_ingredient_unit

@transaction.atomic
def process_pos_transaction(
    branch,
    user,
    items_data,
    payment_data,
    subtotal=None,
    discount_type='',
    discount_amount=None,
    total=None,
    discount_id_count=1,
):
    resolved_items = []
    for item in items_data:
        prod_val = item.get('product') if 'product' in item else item.get('product_id')
        product = prod_val if isinstance(prod_val, Product) else Product.objects.select_related('category').get(product_ID=prod_val)
        resolved_items.append({
            'product': product,
            'quantity': int(item['quantity']),
            'unit_price': Decimal(str(item['unit_price'])),
        })

    totals_info = calculate_pos_discount_and_totals(
        resolved_items,
        discount_type=discount_type,
        discount_id_count=discount_id_count,
    )
    calc_subtotal = totals_info['subtotal']
    calc_discount = totals_info['discount_amount']
    calc_total = totals_info['total']

    # 1. Create Transaction Record using server-computed totals
    txn = Transaction.objects.create(
        branch=branch,
        user=user,
        subtotal_amount=calc_subtotal,
        discount_type=discount_type,
        discount_amount=calc_discount,
        total_amount=calc_total,
        transaction_status='Completed'
    )
    txn._discount_breakdown = totals_info

    is_hub = is_hub_branch(branch)
    required_bom_ingredients = {}
    ingredient_products_map = {}
    now = timezone.now()

    # 2. Process Items and Analyze Requirements
    for item in resolved_items:
        product = item['product']
        quantity_sold = item['quantity']
        unit_price = item['unit_price']

        TransactionItem.objects.create(
            transaction=txn,
            product=product,
            quantity=quantity_sold,
            unit_price=unit_price,
            subtotal=unit_price * quantity_sold
        )

        is_cake_or_pastry = is_cake_or_pastry_prod(product)

        if is_cake_or_pastry:
            # Finished Goods (Pre-made ProductStock)
            stock_record = ProductStock.objects.select_for_update().filter(branch=branch, product=product).first()
            if not stock_record or stock_record.quantity_available < quantity_sold:
                avail = stock_record.quantity_available if stock_record else 0
                raise ValueError(f"Insufficient stock for {product.product_name}. Only {avail} left in stock.")

            stock_record.quantity_available -= Decimal(str(quantity_sold))
            stock_record.save()

            StockAdjustment.objects.create(
                user=user,
                product_inventory=stock_record,
                adjustment_type='Stock-out',
                quantity_change=Decimal(str(quantity_sold)),
                reason=f"POS Sale TXN-{txn.transaction_ID}"
            )
        else:
            # Made-to-Order Meal or Drink:
            # If a ProductStock row exists for that Meal/Beverage at that branch (daily kitchen prep limit),
            # verify and decrement it by quantity_sold
            stock_record = ProductStock.objects.select_for_update().filter(branch=branch, product=product).first()
            if stock_record:
                if stock_record.quantity_available < quantity_sold:
                    avail = int(stock_record.quantity_available)
                    raise ValueError(f"Insufficient daily kitchen preparation for {product.product_name}. Only {avail} serving(s) available today.")
                stock_record.quantity_available -= Decimal(str(quantity_sold))
                stock_record.save()
                StockAdjustment.objects.create(
                    user=user,
                    product_inventory=stock_record,
                    adjustment_type='Stock-out',
                    quantity_change=Decimal(str(quantity_sold)),
                    reason=f"POS Sale TXN-{txn.transaction_ID}"
                )

            # Accumulate BOM raw ingredient deductions
            bom_recipes = list(product.bom_ingredients.select_related('ingredient').all())
            if not bom_recipes:
                raise ValueError(f"No recipe (BOM) configured for made-to-order item '{product.product_name}'. Cannot prepare.")

            for recipe in bom_recipes:
                ing = recipe.ingredient
                deduct_per_serving = convert_to_ingredient_unit(recipe.quantity_required, recipe.measurement_unit, ing.measurement_unit)
                total_for_item = deduct_per_serving * Decimal(str(quantity_sold))
                
                required_bom_ingredients[ing] = required_bom_ingredients.get(ing, Decimal('0.00')) + total_for_item
                if ing not in ingredient_products_map:
                    ingredient_products_map[ing] = []
                ingredient_products_map[ing].append(product.product_name)

    # 3. Validate and Deduct Made-to-Order BOM Ingredients at Branch
    if required_bom_ingredients:
        # Step A: Lock and verify all required ingredients under select_for_update
        for ing, total_needed in required_bom_ingredients.items():
            ing_stock = IngredientStock.objects.select_for_update().filter(branch=branch, ingredient=ing).first()
            prod_names = ", ".join(list(set(ingredient_products_map.get(ing, []))))
            if not ing_stock:
                raise ValueError(f"Insufficient or expired ingredient '{ing.ingredient_name}' for {prod_names} (Need {total_needed} {ing.measurement_unit}, Available 0 {ing.measurement_unit}).")
            if ing_stock.expiry_date and ing_stock.expiry_date <= now:
                raise ValueError(f"Insufficient or expired ingredient '{ing.ingredient_name}' for {prod_names} (Expired on {ing_stock.expiry_date.strftime('%Y-%m-%d')}).")
            if ing_stock.quantity_available < total_needed:
                raise ValueError(f"Insufficient or expired ingredient '{ing.ingredient_name}' for {prod_names} (Need {total_needed} {ing.measurement_unit}, Available {ing_stock.quantity_available} {ing.measurement_unit}).")

        # Step B: Apply deductions to IngredientStock
        for ing, total_needed in required_bom_ingredients.items():
            ing_stock = IngredientStock.objects.select_for_update().filter(branch=branch, ingredient=ing).first()
            if ing_stock.quantity_available > 0 and ing_stock.total_cost > 0:
                cost_per_unit = ing_stock.total_cost / ing_stock.quantity_available
                ing_stock.total_cost = max(Decimal('0.00'), ing_stock.total_cost - (cost_per_unit * total_needed))
            ing_stock.quantity_available -= total_needed
            ing_stock.save()

            StockAdjustment.objects.create(
                user=user,
                ingredients_inventory=ing_stock,
                adjustment_type='Stock-out',
                quantity_change=total_needed,
                reason=f"POS Made-to-Order Sale TXN-{txn.transaction_ID}"
            )

    # 4. Record the Payment & Audit Log
    if isinstance(payment_data, dict):
        pm_method = payment_data.get('payment_method', 'Cash')
        ref_num = payment_data.get('reference_number')
    else:
        pm_method = str(payment_data) if payment_data else 'Cash'
        ref_num = None

    PaymentRecord.objects.create(
        transaction=txn,
        amount_paid=calc_total,
        payment_method=pm_method,
        reference_number=ref_num if ref_num else None
    )

    AuditLog.objects.create(
        user=user,
        action="Sale Transaction",
        module="POS",
        details=f"Processed TXN-{txn.transaction_ID} at {branch.name} totaling ₱{calc_total}"
    )

    return txn
