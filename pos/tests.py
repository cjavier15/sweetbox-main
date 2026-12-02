from decimal import Decimal
from django.test import TestCase
from rest_framework.test import APIClient
from accounts.models import User, Branch, AuditLog
from inventory.models import ProductStock, Ingredient, IngredientStock, BillOfMaterial
from pos.models import Product, ProductCategory, Transaction, TransactionItem, PaymentRecord

class POSTransactionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.branch = Branch.objects.create(name="POS Branch", address="Retail Ave")
        self.owner = User.objects.create(name="Owner", email="owner_pos@sweetbox.ph", role="Business Owner", is_active=True)
        self.staff = User.objects.create(name="Staff", email="staff_pos@sweetbox.ph", role="Staff", branch=self.branch, is_active=True)

        self.category = ProductCategory.objects.create(category_name="Pastries")
        self.product = Product.objects.create(category=self.category, product_name="Croissant", price=120.00, is_active=True)
        self.stock = ProductStock.objects.create(branch=self.branch, product=self.product, quantity_available=20)

    def test_pos_access_restricted_to_staff(self):
        """Business Owner must NOT be able to process transactions via POS checkout."""
        self.client.force_authenticate(user=self.owner)
        payload = {
            'items': [{'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00}],
            'total_amount': 240.00,
            'payment_method': 'Cash'
        }
        response = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertIn("Only Staff can process transactions", response.data.get('error', ''))

    def test_pos_access_allowed_for_staff(self):
        """Staff can successfully process a transaction, deducting finished goods inventory."""
        self.client.force_authenticate(user=self.staff)
        payload = {
            'items': [{'product_id': self.product.product_ID, 'quantity': 3, 'unit_price': 120.00}],
            'total_amount': 360.00,
            'payment_method': 'Cash'
        }
        response = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(response.status_code, 201)

        # Inventory deduction
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity_available, 17)

        # Transaction created
        txn = Transaction.objects.get(transaction_ID=response.data['transaction_ID'])
        self.assertEqual(txn.transaction_status, 'Completed')
        self.assertEqual(txn.subtotal_amount, Decimal('360.00'))
        self.assertEqual(txn.total_amount, Decimal('360.00'))

    def test_pos_checkout_insufficient_stock(self):
        self.client.force_authenticate(user=self.staff)
        payload = {
            'items': [{'product_id': self.product.product_ID, 'quantity': 50, 'unit_price': 120.00}],
            'total_amount': 6000.00,
            'payment_method': 'Cash'
        }
        response = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn("Insufficient stock", response.data.get('error', ''))

    def test_transaction_list_staff_vs_owner(self):
        Transaction.objects.create(
            branch=self.branch, user=self.staff, subtotal_amount=Decimal('120.00'),
            total_amount=Decimal('120.00'), transaction_status='Completed'
        )
        # Staff sees transaction
        self.client.force_authenticate(user=self.staff)
        res_staff = self.client.get('/api/pos/transactions/')
        self.assertEqual(len(res_staff.data), 1)

        # Owner cannot access POS transactions (returns empty)
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.get('/api/pos/transactions/')
        self.assertEqual(len(res_owner.data), 0)

    def test_product_list_staff_vs_owner(self):
        # Staff sees products
        self.client.force_authenticate(user=self.staff)
        res_staff = self.client.get('/api/pos/products/')
        self.assertEqual(len(res_staff.data), 1)

        # Owner is blocked from POS product list (returns empty)
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.get('/api/pos/products/')
        self.assertEqual(len(res_owner.data), 0)

    def test_transaction_refund_staff_only_and_restores_stock(self):
        txn = Transaction.objects.create(
            branch=self.branch, user=self.staff, subtotal_amount=Decimal('240.00'),
            total_amount=Decimal('240.00'), transaction_status='Completed'
        )
        TransactionItem.objects.create(
            transaction=txn, product=self.product, quantity=2,
            unit_price=Decimal('120.00'), subtotal=Decimal('240.00')
        )
        self.stock.quantity_available = 10
        self.stock.save()

        # Owner cannot refund (returns 403)
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.delete(f'/api/pos/refund/{txn.transaction_ID}/')
        self.assertEqual(res_owner.status_code, 403)

        # Staff can refund (with mandatory refund_reason; restock_items=True explicitly chosen for undamaged physical return)
        self.client.force_authenticate(user=self.staff)
        res_staff = self.client.delete(
            f'/api/pos/refund/{txn.transaction_ID}/',
            {'refund_reason': 'Customer changed mind at counter', 'restock_items': True},
            format='json',
        )
        self.assertEqual(res_staff.status_code, 200)

        txn.refresh_from_db()
        self.assertEqual(txn.transaction_status, 'Refunded')

        # Stock rolled back (+2)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity_available, 12)

    def test_ewallet_checkout_valid_13_digit_reference(self):
        """Valid 13-digit reference number is saved in PaymentRecord."""
        self.client.force_authenticate(user=self.staff)
        payload = {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'total_amount': 120.00,
            'payment_method': 'E-Wallet',
            'reference_number': '1234567890123'
        }
        res = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(res.status_code, 201)
        txn_id = res.data['transaction_ID']
        payment = PaymentRecord.objects.get(transaction_id=txn_id)
        self.assertEqual(payment.payment_method, 'E-Wallet')
        self.assertEqual(payment.reference_number, '1234567890123')

    def test_ewallet_checkout_invalid_reference(self):
        """Non-13-digit or alphabetic references must be rejected with 400."""
        self.client.force_authenticate(user=self.staff)

        # Missing reference
        res1 = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'total_amount': 120.00,
            'payment_method': 'E-Wallet',
            'reference_number': ''
        }, format='json')
        self.assertEqual(res1.status_code, 400)
        self.assertIn("reference number is required", res1.data['error'])

        # 12 digits (too short)
        res2 = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'total_amount': 120.00,
            'payment_method': 'E-Wallet',
            'reference_number': '123456789012'
        }, format='json')
        self.assertEqual(res2.status_code, 400)
        self.assertIn("must be exactly 13 digits", res2.data['error'])

        # 14 digits (too long)
        res3 = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'total_amount': 120.00,
            'payment_method': 'E-Wallet',
            'reference_number': '12345678901234'
        }, format='json')
        self.assertEqual(res3.status_code, 400)
        self.assertIn("must be exactly 13 digits", res3.data['error'])

        # Non-digits
        res4 = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'total_amount': 120.00,
            'payment_method': 'E-Wallet',
            'reference_number': '12345ABC90123'
        }, format='json')
        self.assertEqual(res4.status_code, 400)
        self.assertIn("must be exactly 13 digits", res4.data['error'])

    def _setup_beverage_and_pastries(self):
        bev_cat = ProductCategory.objects.create(category_name="Espresso Based")
        coffee_expensive = Product.objects.create(category=bev_cat, product_name="Iced Spanish Latte (16oz)", price=Decimal('150.00'), is_active=True)
        coffee_regular = Product.objects.create(category=bev_cat, product_name="Americano (12oz)", price=Decimal('100.00'), is_active=True)
        pastry_budget = Product.objects.create(category=self.category, product_name="Cheese Ensaymada", price=Decimal('75.00'), is_active=True)

        beans = Ingredient.objects.create(ingredient_name="Espresso Beans", measurement_unit="g", cost_per_unit=Decimal('1.00'))
        IngredientStock.objects.create(branch=self.branch, ingredient=beans, quantity_available=Decimal('5000.00'), reorder_threshold=Decimal('100.00'))

        for coffee in (coffee_expensive, coffee_regular):
            ProductStock.objects.create(branch=self.branch, product=coffee, quantity_available=Decimal('50.00'))
            BillOfMaterial.objects.create(product=coffee, ingredient=beans, quantity_required=Decimal('18.00'), measurement_unit='g')

        ProductStock.objects.create(branch=self.branch, product=pastry_budget, quantity_available=Decimal('50.00'))
        return coffee_expensive, coffee_regular, pastry_budget

    def test_senior_pwd_discount_one_id_multiple_drinks_and_pastries(self):
        """1 Senior ID + 2 coffees + 3 pastries -> 20% off strictly 1 highest coffee & 1 highest pastry."""
        coffee_expensive, coffee_regular, pastry_budget = self._setup_beverage_and_pastries()
        self.client.force_authenticate(user=self.staff)

        # Subtotal = 150 + 100 + 2*120 + 75 = 565.00
        # Eligible with 1 ID = 150 (highest coffee) + 120 (highest pastry) = 270.00 -> 20% = 54.00
        # Total = 565.00 - 54.00 = 511.00
        # Also pass forged client discount_amount/total_amount to ensure server ignores client math.
        payload = {
            'items': [
                {'product_id': coffee_expensive.product_ID, 'quantity': 1, 'unit_price': 150.00},
                {'product_id': coffee_regular.product_ID, 'quantity': 1, 'unit_price': 100.00},
                {'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00},
                {'product_id': pastry_budget.product_ID, 'quantity': 1, 'unit_price': 75.00},
            ],
            'discount_type': 'Senior / PWD (20%)',
            'discount_id_count': 1,
            'discount_amount': 113.00,
            'total_amount': 452.00,
            'payment_method': 'Cash',
        }
        res = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(res.status_code, 201)
        txn = Transaction.objects.get(transaction_ID=res.data['transaction_ID'])
        self.assertEqual(txn.subtotal_amount, Decimal('565.00'))
        self.assertEqual(txn.discount_amount, Decimal('54.00'))
        self.assertEqual(txn.total_amount, Decimal('511.00'))
        self.assertEqual(res.data['beverages_discounted'], 1)
        self.assertEqual(res.data['food_discounted'], 1)

    def test_senior_pwd_discount_two_ids_multiple_drinks_and_pastries(self):
        """2 Senior IDs + 2 coffees + 3 pastries -> 20% off 2 coffees & 2 highest pastries."""
        coffee_expensive, coffee_regular, pastry_budget = self._setup_beverage_and_pastries()
        self.client.force_authenticate(user=self.staff)

        # Subtotal = 150 + 100 + 2*120 + 75 = 565.00
        # Eligible with 2 IDs = (150 + 100) + (120 + 120) = 490.00 -> 20% = 98.00
        # Total = 565.00 - 98.00 = 467.00
        payload = {
            'items': [
                {'product_id': coffee_expensive.product_ID, 'quantity': 1, 'unit_price': 150.00},
                {'product_id': coffee_regular.product_ID, 'quantity': 1, 'unit_price': 100.00},
                {'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00},
                {'product_id': pastry_budget.product_ID, 'quantity': 1, 'unit_price': 75.00},
            ],
            'discount_type': 'Senior / PWD (20%)',
            'discount_id_count': 2,
            'payment_method': 'Cash',
        }
        res = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(res.status_code, 201)
        txn = Transaction.objects.get(transaction_ID=res.data['transaction_ID'])
        self.assertEqual(txn.subtotal_amount, Decimal('565.00'))
        self.assertEqual(txn.discount_amount, Decimal('98.00'))
        self.assertEqual(txn.total_amount, Decimal('467.00'))
        self.assertEqual(res.data['beverages_discounted'], 2)
        self.assertEqual(res.data['food_discounted'], 2)

    def test_senior_pwd_discount_one_id_three_pastries_no_drink(self):
        """1 Senior ID + 3 pastries (no drink) -> 20% off strictly 1 highest pastry only."""
        pastry_budget = Product.objects.create(category=self.category, product_name="Mini Cookie Box", price=Decimal('80.00'), is_active=True)
        ProductStock.objects.create(branch=self.branch, product=pastry_budget, quantity_available=Decimal('30.00'))
        self.client.force_authenticate(user=self.staff)

        # Subtotal = 2*120 + 1*80 = 320.00 -> 1 pastry discounted (120 * 20% = 24.00) -> Total = 296.00
        payload = {
            'items': [
                {'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00},
                {'product_id': pastry_budget.product_ID, 'quantity': 1, 'unit_price': 80.00},
            ],
            'discount_type': 'Senior / PWD (20%)',
            'discount_id_count': 1,
            'payment_method': 'Cash',
        }
        res = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(res.status_code, 201)
        txn = Transaction.objects.get(transaction_ID=res.data['transaction_ID'])
        self.assertEqual(txn.subtotal_amount, Decimal('320.00'))
        self.assertEqual(txn.discount_amount, Decimal('24.00'))
        self.assertEqual(txn.total_amount, Decimal('296.00'))
        self.assertEqual(res.data['beverages_discounted'], 0)
        self.assertEqual(res.data['food_discounted'], 1)

        # Invalid ID count < 1 must fail cleanly with 400
        bad_res = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'discount_type': 'Senior / PWD (20%)',
            'discount_id_count': 0,
            'payment_method': 'Cash',
        }, format='json')
        self.assertEqual(bad_res.status_code, 400)

    def test_san_jose_mto_foods_and_drinks_bom_availability_and_checkout_deduction(self):
        """
        San Jose (main_hub=False) POS shows assigned Foods & Drinks with servings computed from
        San Jose's non-expired IngredientStock, and checkout deducts San Jose ingredients (not Ibaan Hub's)
        while pre-made cakes deduct San Jose ProductStock.
        """
        from datetime import timedelta
        from django.utils import timezone

        hub = Branch.objects.create(name="Ibaan (Main Hub)", address="Ibaan Batangas", main_hub=True)
        san_jose = Branch.objects.create(name="San Jose", address="San Jose Batangas", main_hub=False)
        sj_staff = User.objects.create(
            name="SJ Cashier", email="sj_cashier@sweetbox.ph", role="Staff", branch=san_jose, is_active=True
        )

        cake_cat = ProductCategory.objects.create(category_name="Decorated Cakes")
        bev_cat = ProductCategory.objects.create(category_name="Milk Tea")
        meal_cat = ProductCategory.objects.create(category_name="Rice Meals")

        cake = Product.objects.create(category=cake_cat, product_name="Bento Vanilla Cake", price=Decimal('350.00'), is_active=True)
        milk_tea = Product.objects.create(category=bev_cat, product_name="Wintermelon Milk Tea (16oz)", price=Decimal('110.00'), is_active=True)
        tapsilog = Product.objects.create(category=meal_cat, product_name="Beef Tapa Rice Meal", price=Decimal('165.00'), is_active=True)

        tea_leaves = Ingredient.objects.create(ingredient_name="Assam Tea", measurement_unit="kg", cost_per_unit=Decimal('400.00'))
        beef = Ingredient.objects.create(ingredient_name="Marinated Beef", measurement_unit="kg", cost_per_unit=Decimal('380.00'))
        BillOfMaterial.objects.create(product=milk_tea, ingredient=tea_leaves, quantity_required=Decimal('50.00'), measurement_unit="g")
        BillOfMaterial.objects.create(product=tapsilog, ingredient=beef, quantity_required=Decimal('200.00'), measurement_unit="g")

        future_exp = timezone.now() + timedelta(days=30)
        # Seed BOTH Hub and San Jose with distinct IngredientStock quantities
        hub_tea = IngredientStock.objects.create(branch=hub, ingredient=tea_leaves, quantity_available=Decimal('10.00'), expiry_date=future_exp)
        hub_beef = IngredientStock.objects.create(branch=hub, ingredient=beef, quantity_available=Decimal('10.00'), expiry_date=future_exp)

        # San Jose: 0.50 kg tea = 10 servings @ 50g; 0.80 kg beef = 4 servings @ 200g
        sj_tea = IngredientStock.objects.create(branch=san_jose, ingredient=tea_leaves, quantity_available=Decimal('0.50'), expiry_date=future_exp)
        sj_beef = IngredientStock.objects.create(branch=san_jose, ingredient=beef, quantity_available=Decimal('0.80'), expiry_date=future_exp)

        sj_cake_ps = ProductStock.objects.create(branch=san_jose, product=cake, quantity_available=Decimal('6.00'))
        ProductStock.objects.create(branch=san_jose, product=milk_tea, quantity_available=Decimal('25.00'))
        ProductStock.objects.create(branch=san_jose, product=tapsilog, quantity_available=Decimal('25.00'))

        self.client.force_authenticate(user=sj_staff)
        prod_res = self.client.get('/api/pos/products/')
        self.assertEqual(prod_res.status_code, 200)
        avail_map = {p['product_ID']: p['quantity_available'] for p in prod_res.data}
        self.assertEqual(avail_map[cake.product_ID], 6)
        self.assertEqual(avail_map[milk_tea.product_ID], 10)
        self.assertEqual(avail_map[tapsilog.product_ID], 4)

        # Checkout 2 Milk Teas, 1 Beef Tapa Meal, and 1 Cake at San Jose
        chk_res = self.client.post('/api/pos/checkout/', {
            'items': [
                {'product_id': milk_tea.product_ID, 'quantity': 2, 'unit_price': 110.00},
                {'product_id': tapsilog.product_ID, 'quantity': 1, 'unit_price': 165.00},
                {'product_id': cake.product_ID, 'quantity': 1, 'unit_price': 350.00},
            ],
            'payment_method': 'Cash'
        }, format='json')
        self.assertEqual(chk_res.status_code, 201)

        sj_tea.refresh_from_db()
        sj_beef.refresh_from_db()
        sj_cake_ps.refresh_from_db()
        hub_tea.refresh_from_db()
        hub_beef.refresh_from_db()

        self.assertEqual(sj_tea.quantity_available, Decimal('0.40'))   # 0.50 - 2*0.05
        self.assertEqual(sj_beef.quantity_available, Decimal('0.60'))  # 0.80 - 0.20
        self.assertEqual(sj_cake_ps.quantity_available, Decimal('5.00'))
        # Ibaan Hub remains completely untouched
        self.assertEqual(hub_tea.quantity_available, Decimal('10.00'))
        self.assertEqual(hub_beef.quantity_available, Decimal('10.00'))

    def test_senior_pwd_item_level_discount_and_unit_cogs_snapshot(self):
        """Enforces 1 beverage + 1 food per SC ID on cheapest units, stamps TransactionItem.discount_amount & unit_cogs."""
        from inventory.models import Ingredient, IngredientStock, BillOfMaterial
        bev_cat = ProductCategory.objects.create(category_name="Beverages")
        coffee = Product.objects.create(category=bev_cat, product_name="Americano", price=100.00, is_active=True)
        ProductStock.objects.create(branch=self.branch, product=coffee, quantity_available=Decimal('20.00'))

        beans = Ingredient.objects.create(ingredient_name="Beans", measurement_unit="kg", cost_per_unit=Decimal('400.00'))
        IngredientStock.objects.create(branch=self.branch, ingredient=beans, quantity_available=Decimal('10.00'))
        BillOfMaterial.objects.create(product=coffee, ingredient=beans, quantity_required=Decimal('0.05'), measurement_unit='kg')  # 20.00 unit_cogs

        self.client.force_authenticate(user=self.staff)
        # 2 coffees (100 each -> 1 discounted by 20) + 2 croissants (120 each -> 1 discounted by 24)
        # Subtotal = 440.00, Discount = 44.00, Total = 396.00
        res = self.client.post('/api/pos/checkout/', {
            'items': [
                {'product_id': coffee.product_ID, 'quantity': 2, 'unit_price': 100.00},
                {'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00},
            ],
            'discount_type': 'Senior Citizen',
            'discount_id_count': 1,
            'payment_method': 'Cash',
            'amount_tendered': 500.00,
        }, format='json')
        self.assertEqual(res.status_code, 201)
        txn = Transaction.objects.get(pk=res.data['transaction_ID'])
        self.assertEqual(txn.discount_amount, Decimal('44.00'))
        self.assertEqual(txn.total_amount, Decimal('396.00'))

        coffee_item = txn.items.get(product=coffee)
        pastry_item = txn.items.get(product=self.product)
        self.assertEqual(coffee_item.discount_amount, Decimal('20.00'))
        self.assertEqual(pastry_item.discount_amount, Decimal('24.00'))
        self.assertEqual(coffee_item.unit_cogs, Decimal('20.0000'))

    def test_refund_requires_mandatory_reason_and_food_safety_default(self):
        """Blank refund_reason returns 400; default restock_items=False keeps physical stock unchanged for food safety."""
        from accounts.models import AuditLog
        self.stock.quantity_available = Decimal('10.00')
        self.stock.save()
        txn = Transaction.objects.create(
            branch=self.branch, user=self.staff, subtotal_amount=Decimal('120.00'),
            total_amount=Decimal('120.00'), transaction_status='Completed'
        )
        TransactionItem.objects.create(
            transaction=txn, product=self.product, quantity=1,
            unit_price=Decimal('120.00'), subtotal=Decimal('120.00')
        )

        self.client.force_authenticate(user=self.staff)
        # Missing refund_reason -> 400
        res_missing = self.client.post(f'/api/pos/refund/{txn.transaction_ID}/', {}, format='json')
        self.assertEqual(res_missing.status_code, 400)

        # Valid refund without restock_items (defaults False) -> does not return food to stock
        res_ok = self.client.post(
            f'/api/pos/refund/{txn.transaction_ID}/',
            {'refund_reason': 'Incorrect drink temperature'},
            format='json',
        )
        self.assertEqual(res_ok.status_code, 200)
        txn.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(txn.transaction_status, 'Refunded')
        self.assertFalse(txn.refund_restocked)
        self.assertEqual(txn.refund_reason, 'Incorrect drink temperature')
        self.assertEqual(self.stock.quantity_available, Decimal('10.00'))
        self.assertTrue(AuditLog.objects.filter(action="Refund", user=self.staff).exists())

    def test_idempotent_checkout_prevents_duplicate_deduction(self):
        """Retrying checkout with the same idempotency_key returns existing transaction (200) without double deducting."""
        self.stock.quantity_available = Decimal('10.00')
        self.stock.save()
        self.client.force_authenticate(user=self.staff)
        payload = {
            'idempotency_key': 'pos-idem-unique-key-001',
            'items': [{'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00}],
            'payment_method': 'Cash',
            'amount_tendered': 300.00,
        }
        res1 = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(res1.status_code, 201)
        self.assertFalse(res1.data.get('recovered', False))

        res2 = self.client.post('/api/pos/checkout/', payload, format='json')
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.data.get('recovered'))
        self.assertEqual(res1.data['transaction_ID'], res2.data['transaction_ID'])
        self.assertEqual(Transaction.objects.filter(idempotency_key='pos-idem-unique-key-001').count(), 1)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity_available, Decimal('8.00'))

    def test_checkout_insufficient_cash_atomic_rollback(self):
        """Cash amount_tendered < total rejects checkout (400) and rolls back any stock deduction."""
        self.stock.quantity_available = Decimal('10.00')
        self.stock.save()
        self.client.force_authenticate(user=self.staff)
        res = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00}],
            'payment_method': 'Cash',
            'amount_tendered': 100.00,
        }, format='json')
        self.assertEqual(res.status_code, 400)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity_available, Decimal('10.00'))

    def test_view_receipt_completed_transaction_with_discount_and_ewallet(self):
        """Staff can retrieve the complete itemized digital receipt including line discounts, VAT, and E-Wallet ref."""
        self.stock.quantity_available = Decimal('15.00')
        self.stock.save()
        self.client.force_authenticate(user=self.staff)

        chk = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00}],
            'discount_type': 'Senior Citizen',
            'discount_id_count': 1,
            'payment_method': 'E-Wallet',
            'reference_number': '1234567890123',
        }, format='json')
        self.assertEqual(chk.status_code, 201)
        txn_id = chk.data['transaction_ID']

        res = self.client.get(f'/api/pos/transactions/{txn_id}/receipt/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['transaction_code'], f"TXN-{txn_id}")
        self.assertEqual(res.data['branch_name'], self.branch.name)
        self.assertEqual(res.data['cashier_name'], self.staff.name)
        self.assertIn('+08:00', res.data['transaction_date'])
        self.assertEqual(res.data['transaction_status'], 'Completed')
        self.assertEqual(Decimal(str(res.data['subtotal_amount'])), Decimal('240.00'))
        self.assertEqual(Decimal(str(res.data['discount_amount'])), Decimal('24.00'))
        self.assertEqual(Decimal(str(res.data['total_amount'])), Decimal('216.00'))
        self.assertEqual(Decimal(str(res.data['vat_amount'])), Decimal('23.14'))

        self.assertEqual(len(res.data['items']), 1)
        self.assertEqual(res.data['items'][0]['product_name'], self.product.product_name)
        self.assertEqual(Decimal(str(res.data['items'][0]['discount_amount'])), Decimal('24.00'))

        self.assertEqual(len(res.data['payments']), 1)
        self.assertEqual(res.data['payments'][0]['payment_method'], 'E-Wallet')
        self.assertEqual(res.data['payments'][0]['reference_number'], '1234567890123')

    def test_view_receipt_refunded_transaction_preserves_items_and_refund_details(self):
        """Refunded transaction receipt returns original line items alongside refund reason, user, and disposition."""
        self.stock.quantity_available = Decimal('10.00')
        self.stock.save()
        self.client.force_authenticate(user=self.staff)

        chk = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 1, 'unit_price': 120.00}],
            'payment_method': 'Cash',
            'amount_tendered': 150.00,
        }, format='json')
        self.assertEqual(chk.status_code, 201)
        txn_id = chk.data['transaction_ID']

        ref = self.client.post(f'/api/pos/refund/{txn_id}/', {
            'refund_reason': 'Customer returned unopened box',
            'restock_items': True,
        }, format='json')
        self.assertEqual(ref.status_code, 200)

        res = self.client.get(f'/api/pos/transactions/{txn_id}/receipt/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['transaction_status'], 'Refunded')
        self.assertEqual(res.data['refund_reason'], 'Customer returned unopened box')
        self.assertEqual(res.data['refunded_by_name'], self.staff.name)
        self.assertIsNotNone(res.data['refunded_at'])
        self.assertTrue(res.data['refund_restocked'])
        self.assertEqual(len(res.data['items']), 1)
        self.assertEqual(res.data['items'][0]['product_name'], self.product.product_name)

    def test_view_receipt_branch_rbac_blocks_cross_branch_allows_owner(self):
        """Front Staff cannot access receipts from other branches (403); Business Owner can view any branch."""
        other_branch = Branch.objects.create(name="San Jose Branch", address="SJ Rd")
        other_staff = User.objects.create(
            name="Other Staff", email="other_staff_rcpt@sweetbox.ph",
            role="Staff", branch=other_branch, is_active=True
        )
        other_txn = Transaction.objects.create(
            branch=other_branch, user=other_staff,
            subtotal_amount=Decimal('120.00'), total_amount=Decimal('120.00'),
            transaction_status='Completed'
        )
        TransactionItem.objects.create(
            transaction=other_txn, product=self.product, quantity=1,
            unit_price=Decimal('120.00'), subtotal=Decimal('120.00')
        )
        PaymentRecord.objects.create(transaction=other_txn, amount_paid=Decimal('120.00'), payment_method='Cash')

        # Cross-branch staff blocked
        self.client.force_authenticate(user=self.staff)
        res_blocked = self.client.get(f'/api/pos/transactions/{other_txn.transaction_ID}/receipt/')
        self.assertEqual(res_blocked.status_code, 403)

        # Business Owner allowed across branches
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.get(f'/api/pos/transactions/{other_txn.transaction_ID}/receipt/')
        self.assertEqual(res_owner.status_code, 200)
        self.assertEqual(res_owner.data['branch_name'], 'San Jose Branch')

    def test_view_receipt_cash_checkout_and_history_list_fields(self):
        """Cash checkout receipt & history list both expose full itemized/payment/branch fields cleanly."""
        self.stock.quantity_available = Decimal('10.00')
        self.stock.save()
        self.client.force_authenticate(user=self.staff)

        chk = self.client.post('/api/pos/checkout/', {
            'items': [{'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 120.00}],
            'payment_method': 'Cash',
            'amount_tendered': 300.00,
        }, format='json')
        self.assertEqual(chk.status_code, 201)
        txn_id = chk.data['transaction_ID']

        hist_res = self.client.get('/api/pos/transactions/?include_refunded=true')
        self.assertEqual(hist_res.status_code, 200)
        row = next(r for r in hist_res.data if r['transaction_ID'] == txn_id)
        self.assertEqual(row['branch_name'], self.branch.name)
        self.assertEqual(row['cashier_name'], self.staff.name)
        self.assertEqual(len(row['payments']), 1)

        rcpt_res = self.client.get(f'/api/pos/transactions/{txn_id}/receipt/')
        self.assertEqual(rcpt_res.status_code, 200)
        self.assertEqual(rcpt_res.data['payments'][0]['payment_method'], 'Cash')
        self.assertEqual(Decimal(str(rcpt_res.data['payments'][0]['amount_paid'])), Decimal('240.00'))
        self.assertEqual(len(rcpt_res.data['items']), 1)





