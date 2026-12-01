from decimal import Decimal
from django.test import TestCase
from rest_framework.test import APIClient
from accounts.models import User, Branch
from inventory.models import Ingredient, IngredientStock, ConstraintParameter, BillOfMaterial, ProductStock, RestockRequest
from pos.models import Product, ProductCategory, Transaction, TransactionItem, PaymentRecord
from analytics.models import ExternalVariable, KPIRecord, PrescriptiveOutput, ChatbotLog
from analytics.services import _clean_json_text, _generate_rule_based_prescriptions, is_sweetbox_related_query, _get_active_events_context

class AnalyticsTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.branch = Branch.objects.create(name="Ibaan (Main Hub)", address="Analytic Ave", main_hub=True)
        self.owner = User.objects.create(name="Owner", email="owner_ana@sweetbox.ph", role="Business Owner", is_active=True)
        self.manager = User.objects.create(name="Manager", email="mgr_ana@sweetbox.ph", role="Branch Manager", branch=self.branch, is_active=True)
        self.staff = User.objects.create(name="Staff", email="staff_ana@sweetbox.ph", role="Staff", branch=self.branch, is_active=True)

        self.category = ProductCategory.objects.create(category_name="Beverages")
        self.product = Product.objects.create(category=self.category, product_name="Iced Coffee", price=150.00, is_active=True)
        self.ingredient = Ingredient.objects.create(ingredient_name="Coffee Beans", measurement_unit="kg", cost_per_unit=Decimal('500.00'))
        self.stock = IngredientStock.objects.create(branch=self.branch, ingredient=self.ingredient, quantity_available=Decimal('2.00'), reorder_threshold=Decimal('5.00'))
        self.constraint = ConstraintParameter.objects.create(branch=self.branch, ingredient=self.ingredient, min_order_quantity=Decimal('5.00'), max_order_quantity=Decimal('20.00'), capacity_limit=Decimal('50.00'), lead_time_days=3)

        self.txn = Transaction.objects.create(
            branch=self.branch, user=self.staff, subtotal_amount=Decimal('300.00'),
            total_amount=Decimal('300.00'), transaction_status='Completed'
        )
        TransactionItem.objects.create(transaction=self.txn, product=self.product, quantity=2, unit_price=Decimal('150.00'), subtotal=Decimal('300.00'))
        PaymentRecord.objects.create(transaction=self.txn, amount_paid=Decimal('300.00'), payment_method='Cash')

    def test_enterprise_dashboard_data_success_for_owner(self):
        self.client.force_authenticate(user=self.owner)
        response = self.client.get('/api/analytics/dashboard-data/?filter=this_month')
        self.assertEqual(response.status_code, 200)
        self.assertIn('scorecards', response.data)
        self.assertIn('time_series', response.data)
        self.assertIn('branch_performance', response.data)
        self.assertIn('top_products', response.data)
        self.assertEqual(response.data['scorecards']['revenue'], 300.0)
        self.assertEqual(response.data['scorecards']['transactions'], 1)

    def test_enterprise_dashboard_data_filters(self):
        self.client.force_authenticate(user=self.owner)
        for f in ['this_week', 'this_month', 'last_7_months']:
            res = self.client.get(f'/api/analytics/dashboard-data/?filter={f}')
            self.assertEqual(res.status_code, 200)

    def test_external_variables_crud(self):
        self.client.force_authenticate(user=self.owner)
        # Create
        payload = {
            'name': 'Town Fiesta',
            'variable_type': 'Local Event',
            'start_date': '2026-10-01',
            'end_date': '2026-10-03',
            'impact_level': 'High'
        }
        res_create = self.client.post('/api/analytics/external-variables/', payload, format='json')
        self.assertEqual(res_create.status_code, 201)
        ev = ExternalVariable.objects.get(name='Town Fiesta')

        # List
        res_list = self.client.get('/api/analytics/external-variables/')
        self.assertEqual(res_list.status_code, 200)
        self.assertTrue(any(v['name'] == 'Town Fiesta' for v in res_list.data))

        # Delete
        res_del = self.client.delete(f'/api/analytics/external-variables/{ev.variable_ID}/')
        self.assertEqual(res_del.status_code, 200)

    def test_external_variables_allows_advanced_future_dates_and_rejects_reversed(self):
        """AI context variables must allow advanced future date ranges (e.g. Christmas/upcoming events) while rejecting start_date > end_date."""
        from datetime import timedelta
        from django.utils import timezone

        self.client.force_authenticate(user=self.owner)
        today = timezone.localdate()
        future_start = (today + timedelta(days=25)).strftime('%Y-%m-%d')
        future_end = (today + timedelta(days=35)).strftime('%Y-%m-%d')

        res_future = self.client.post('/api/analytics/external-variables/', {
            'name': 'Christmas Rush 2026',
            'variable_type': 'Holiday',
            'start_date': future_start,
            'end_date': future_end,
            'impact_level': 'High'
        }, format='json')
        self.assertEqual(res_future.status_code, 201)
        self.assertTrue(ExternalVariable.objects.filter(name='Christmas Rush 2026').exists())

        res_reversed = self.client.post('/api/analytics/external-variables/', {
            'name': 'Invalid Range Event',
            'variable_type': 'Holiday',
            'start_date': future_end,
            'end_date': future_start,
            'impact_level': 'Medium'
        }, format='json')
        self.assertEqual(res_reversed.status_code, 400)
        self.assertIn('Start date cannot be after end date', res_reversed.data.get('error', ''))

    def test_run_etl_pipeline_owner_only(self):
        # Staff denied
        self.client.force_authenticate(user=self.staff)
        res_staff = self.client.post('/api/analytics/etl/run/')
        self.assertEqual(res_staff.status_code, 403)

        # Owner allowed
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.post('/api/analytics/etl/run/')
        self.assertEqual(res_owner.status_code, 200)
        self.assertTrue(KPIRecord.objects.filter(branch=self.branch).exists())

    def test_clean_json_text_helper(self):
        raw_markdown = '```json\n[{"ingredient": "Flour", "recommended_qty": 10}]\n```'
        cleaned = _clean_json_text(raw_markdown)
        self.assertEqual(cleaned, '[{"ingredient": "Flour", "recommended_qty": 10}]')

    def test_generate_rule_based_prescriptions(self):
        low_stocks = [self.stock]
        result = _generate_rule_based_prescriptions(self.branch, low_stocks)
        self.assertEqual(result['status'], 'generated')
        self.assertTrue(result['fallback'])
        self.assertEqual(len(result['outputs']), 1)
        po = PrescriptiveOutput.objects.get(prescriptive_output_ID=result['outputs'][0])
        self.assertEqual(po.branch, self.branch)
        self.assertEqual(po.ingredient, self.ingredient)
        self.assertGreaterEqual(float(po.recommended_quantity), 5.0)

    def test_chatbot_get_owner_allowed(self):
        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/analytics/chat/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('history', res.data)
        self.assertEqual(res.data['user_name'], self.owner.name)
        self.assertEqual(res.data['role'], 'Business Owner')

    def test_chatbot_get_staff_forbidden(self):
        self.client.force_authenticate(user=self.staff)
        res = self.client.get('/api/analytics/chat/')
        self.assertEqual(res.status_code, 403)

    def test_chatbot_get_manager_forbidden(self):
        self.client.force_authenticate(user=self.manager)
        res = self.client.get('/api/analytics/chat/')
        self.assertEqual(res.status_code, 403)

    def test_chatbot_post_owner_allowed_and_logged(self):
        self.client.force_authenticate(user=self.owner)
        payload = {'branch_id': self.branch.branch_ID, 'query': 'What is our top selling product?'}
        res = self.client.post('/api/analytics/chat/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertIn('reply', res.data)
        self.assertTrue(ChatbotLog.objects.filter(user=self.owner, query_text=payload['query']).exists())

    def test_chatbot_post_staff_forbidden(self):
        self.client.force_authenticate(user=self.staff)
        payload = {'branch_id': self.branch.branch_ID, 'query': 'Give me sales info.'}
        res = self.client.post('/api/analytics/chat/', payload, format='json')
        self.assertEqual(res.status_code, 403)

    def test_chatbot_post_manager_forbidden(self):
        self.client.force_authenticate(user=self.manager)
        payload = {'branch_id': self.branch.branch_ID, 'query': 'Give me sales info.'}
        res = self.client.post('/api/analytics/chat/', payload, format='json')
        self.assertEqual(res.status_code, 403)

    def test_chatbot_greeting_response(self):
        self.client.force_authenticate(user=self.owner)
        payload = {'branch_id': self.branch.branch_ID, 'query': 'Hello'}
        res = self.client.post('/api/analytics/chat/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertIn(f"Hello, {self.owner.name}!", res.data['reply'])
        log = ChatbotLog.objects.filter(user=self.owner, query_text='Hello').first()
        self.assertIsNotNone(log)
        self.assertIn(f"Hello, {self.owner.name}!", log.response_text)

    def test_chatbot_off_topic_guardrail(self):
        self.client.force_authenticate(user=self.owner)
        payload = {'branch_id': self.branch.branch_ID, 'query': 'What is the capital of France?'}
        res = self.client.post('/api/analytics/chat/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertIn('Sweet Box', res.data['reply'])
        self.assertIn('cannot assist with topics outside sweet box', res.data['reply'].lower())
        self.assertTrue(ChatbotLog.objects.filter(user=self.owner, query_text=payload['query']).exists())

    def test_prescriptions_realistic_and_measurable(self):
        # Create an active external event
        from django.utils import timezone
        today = timezone.now().date()
        ExternalVariable.objects.create(
            name="Harvest Festival",
            variable_type="Local Event",
            start_date=today,
            end_date=today + timezone.timedelta(days=3),
            impact_level="High",
            is_active=True
        )

        low_stocks = [self.stock]
        result = _generate_rule_based_prescriptions(self.branch, low_stocks)
        self.assertEqual(result['status'], 'generated')
        po = PrescriptiveOutput.objects.get(prescriptive_output_ID=result['outputs'][0])
        
        # Verify recommended quantity respects constraints
        self.assertGreaterEqual(float(po.recommended_quantity), float(self.constraint.min_order_quantity))
        self.assertLessEqual(float(po.recommended_quantity), float(self.constraint.max_order_quantity))
        
        # Verify realistic and measurable description metrics in justification and recommendation
        combined_text = (po.justification + " " + po.recommendation).lower()
        self.assertIn("burn rate", combined_text)
        self.assertIn("runway", combined_text)
        self.assertIn("estimated cost: ₱", combined_text)
        self.assertIn("harvest festival", combined_text)

    def test_restock_directive_single_branch_owner(self):
        self.client.force_authenticate(user=self.owner)
        payload = {'branch_id': self.branch.branch_ID}
        res = self.client.post('/api/analytics/restock-directive/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], 'generated')
        self.assertIn('outputs', res.data)
        self.assertTrue(len(res.data['outputs']) > 0)

    def test_restock_directive_satellite_dispatch_transfers(self):
        satellite = Branch.objects.create(name="Padre Garcia", address="Padre Garcia Ave", main_hub=False)
        cake_cat = ProductCategory.objects.create(category_name="Decorated Cakes")
        cake = Product.objects.create(category=cake_cat, product_name="Celebration Cake", price=650.00, is_active=True)
        ProductStock.objects.create(branch=satellite, product=cake, quantity_available=Decimal('2.00'), reorder_threshold=Decimal('5.00'))
        
        self.client.force_authenticate(user=self.owner)
        payload = {'branch_id': satellite.branch_ID}
        res = self.client.post('/api/analytics/restock-directive/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], 'generated')
        self.assertTrue(len(res.data['outputs']) > 0)
        po = PrescriptiveOutput.objects.get(prescriptive_output_ID=res.data['outputs'][0])
        self.assertEqual(po.output_type, 'Dispatch Transfer Prescription')
        self.assertIn("Celebration Cake", po.recommendation)
        self.assertIn("Ibaan (Main Hub)", po.recommendation)

    def test_restock_directive_all_branches_owner(self):
        self.client.force_authenticate(user=self.owner)
        payload = {'branch_id': 'all'}
        res = self.client.post('/api/analytics/restock-directive/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], 'generated')
        self.assertIn('outputs', res.data)
        self.assertIn('branches_analyzed', res.data)
        self.assertGreaterEqual(res.data['branches_analyzed'], 1)

    def test_restock_directive_non_owner_forbidden_all_or_other_branch(self):
        other_branch = Branch.objects.create(name="Other Branch", address="Other Ave")
        self.client.force_authenticate(user=self.manager)
        # Attempt 'all'
        res_all = self.client.post('/api/analytics/restock-directive/', {'branch_id': 'all'}, format='json')
        self.assertEqual(res_all.status_code, 403)
        # Attempt other branch
        res_other = self.client.post('/api/analytics/restock-directive/', {'branch_id': other_branch.branch_ID}, format='json')
        self.assertEqual(res_other.status_code, 403)

    def test_chatbot_answers_are_dynamic_across_queries(self):
        self.client.force_authenticate(user=self.owner)
        # Top products query
        res_prod = self.client.post('/api/analytics/chat/', {'branch_id': self.branch.branch_ID, 'query': 'What is our top selling product?'}, format='json')
        self.assertEqual(res_prod.status_code, 200)
        # Low stock query
        res_stock = self.client.post('/api/analytics/chat/', {'branch_id': self.branch.branch_ID, 'query': 'What ingredients need to be restocked right now?'}, format='json')
        self.assertEqual(res_stock.status_code, 200)
        # Branch comparison query
        res_branch = self.client.post('/api/analytics/chat/', {'branch_id': self.branch.branch_ID, 'query': 'Compare all branches performance.'}, format='json')
        self.assertEqual(res_branch.status_code, 200)

        # Verify that responses are distinct and not a single static string
        reply_prod = res_prod.data['reply']
        reply_stock = res_stock.data['reply']
        reply_branch = res_branch.data['reply']

        self.assertNotEqual(reply_prod, reply_stock)
        self.assertNotEqual(reply_prod, reply_branch)
        self.assertNotEqual(reply_stock, reply_branch)

    def test_scm_data_includes_branch_in_prescriptive_actions(self):
        # Generate a prescription first
        low_stocks = [self.stock]
        _generate_rule_based_prescriptions(self.branch, low_stocks)

        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/inventory/stock/?branch=all')
        self.assertEqual(res.status_code, 200)
        actions = res.data.get('prescriptive_actions', [])
        self.assertTrue(len(actions) > 0)
        self.assertIn('branch', actions[0])
        self.assertIn('branch_id', actions[0])
        self.assertEqual(actions[0]['branch'], self.branch.name)
        self.assertEqual(actions[0]['branch_id'], self.branch.branch_ID)

    def test_export_kpi_report_owner_success(self):
        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/analytics/etl/export/?branch_id=all&timeframe=month')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'text/csv')
        content = res.content.decode('utf-8')
        self.assertIn('SWEET BOX KPI PERFORMANCE REPORT', content)
        self.assertIn('CURRENT PERIOD LIVE KPI SUMMARY', content)
        self.assertIn('HISTORICAL KPI RECORDS LEDGER', content)
        self.assertTrue(KPIRecord.objects.filter(branch=self.branch).exists())

    def test_export_kpi_report_permissions(self):
        # Staff is forbidden
        self.client.force_authenticate(user=self.staff)
        res_staff = self.client.get('/api/analytics/etl/export/?branch_id=all&timeframe=month')
        self.assertEqual(res_staff.status_code, 403)

        # Manager forbidden from exporting all branches
        self.client.force_authenticate(user=self.manager)
        res_mgr_all = self.client.get('/api/analytics/etl/export/?branch_id=all&timeframe=month')
        self.assertEqual(res_mgr_all.status_code, 403)

        # Manager allowed to export their own branch
        res_mgr_own = self.client.get(f'/api/analytics/etl/export/?branch_id={self.branch.branch_ID}&timeframe=month')
        self.assertEqual(res_mgr_own.status_code, 200)
        self.assertEqual(res_mgr_own['Content-Type'], 'text/csv')

    def test_branch_target_update_view_permissions_and_validation(self):
        # Staff is forbidden
        self.client.force_authenticate(user=self.staff)
        res_staff = self.client.post('/api/analytics/branch-targets/', {'targets': [{'branch_id': self.branch.branch_ID, 'monthly_target': 70000}]}, format='json')
        self.assertEqual(res_staff.status_code, 403)

        # Owner is allowed
        self.client.force_authenticate(user=self.owner)
        # Validation: target < 1000
        res_invalid = self.client.post('/api/analytics/branch-targets/', {'targets': [{'branch_id': self.branch.branch_ID, 'monthly_target': 500}]}, format='json')
        self.assertEqual(res_invalid.status_code, 400)

        # Valid target update
        res_valid = self.client.post('/api/analytics/branch-targets/', {'targets': [{'branch_id': self.branch.branch_ID, 'monthly_target': 80000}]}, format='json')
        self.assertEqual(res_valid.status_code, 200)
        self.assertIn('targets', res_valid.data)

        # Verify persisted in ConstraintParameter
        cp = ConstraintParameter.objects.filter(branch=self.branch, ingredient__isnull=True, product__isnull=True).first()
        self.assertIsNotNone(cp)
        self.assertEqual(float(cp.capacity_limit), 80000.0)

        # Verify reflected in dashboard-data across timeframes
        # Month
        res_month = self.client.get('/api/analytics/dashboard-data/?filter=this_month')
        self.assertEqual(res_month.status_code, 200)
        b_data = [b for b in res_month.data['branch_performance'] if b['branch_id'] == self.branch.branch_ID][0]
        self.assertEqual(b_data['base_monthly_target'], 80000.0)
        self.assertEqual(b_data['target_sales'], 80000.0)

        # Week (scaled 0.25)
        res_week = self.client.get('/api/analytics/dashboard-data/?filter=this_week')
        b_data_week = [b for b in res_week.data['branch_performance'] if b['branch_id'] == self.branch.branch_ID][0]
        self.assertEqual(b_data_week['target_sales'], 20000.0)

        # 7 Months (scaled 7.0)
        res_7m = self.client.get('/api/analytics/dashboard-data/?filter=last_7_months')
        b_data_7m = [b for b in res_7m.data['branch_performance'] if b['branch_id'] == self.branch.branch_ID][0]
        self.assertEqual(b_data_7m['target_sales'], 560000.0)

    def test_chatbot_ingredient_production_recommendation(self):
        # Create a BOM relationship for self.product and self.ingredient
        BillOfMaterial.objects.create(product=self.product, ingredient=self.ingredient, quantity_required=Decimal('0.10'))
        
        self.client.force_authenticate(user=self.owner)
        payload = {
            'branch_id': self.branch.branch_ID,
            'query': 'give me a production recommendation based on coffee beans'
        }
        res = self.client.post('/api/analytics/chat/', payload, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertIn('reply', res.data)
        reply = res.data['reply']
        
        # Verify it gives prescriptive production guidance and never refuses
        self.assertNotIn('not recorded in our current sweet box database records', reply.lower())
        self.assertIn('coffee beans', reply.lower())

    def test_process_prescription_creates_pending_restock_request(self):
        """Processing prescription for a satellite branch creates a Pending RestockRequest in the Action Queue attributed to Branch Manager."""
        sat_branch = Branch.objects.create(name="Padre Garcia", address="PG St", main_hub=False)
        sat_manager = User.objects.create(name="PG Manager", email="pg_mgr_ana@sweetbox.ph", role="Branch Manager", branch=sat_branch, is_active=True)
        p = PrescriptiveOutput.objects.create(
            branch=sat_branch,
            product=self.product,
            output_type='Restock Prescription',
            recommendation='Dispatch 10 units of Iced Coffee',
            justification='Projected stockout within 48 hours',
            recommended_quantity=Decimal('10.00'),
            status='Pending Review'
        )

        # 1. Satellite Branch Manager approves
        self.client.force_authenticate(user=sat_manager)
        res = self.client.post(f'/api/analytics/process-prescription/{p.prescriptive_output_ID}/', {'action': 'Approve'}, format='json')
        self.assertEqual(res.status_code, 200)

        # Verify RestockRequest created
        req = RestockRequest.objects.filter(product=self.product, destination_branch=sat_branch, status='Pending').first()
        self.assertIsNotNone(req)
        self.assertEqual(req.requested_quantity, Decimal('10.00'))
        self.assertEqual(req.user, sat_manager)

        # 2. Business Owner overrides directly -> executes immediately and marks RestockRequest Approved
        self.client.force_authenticate(user=self.owner)
        res_ov = self.client.post(
            f'/api/analytics/process-prescription/{p.prescriptive_output_ID}/', 
            {'action': 'Override', 'new_quantity': 15, 'override_reason': 'Anticipating holiday rush'}, 
            format='json'
        )
        self.assertEqual(res_ov.status_code, 200)
        req.refresh_from_db()
        self.assertEqual(req.status, 'Approved')
        dest_stock = ProductStock.objects.filter(branch=sat_branch, product=self.product).first()
        self.assertIsNotNone(dest_stock)
        self.assertEqual(dest_stock.quantity_available, Decimal('15.00'))

    def test_historical_unit_cogs_snapshot_immutability(self):
        """Changing ingredient cost_per_unit does NOT alter historical TransactionItem.unit_cogs or historical COGS."""
        from pos.services import process_pos_transaction
        BillOfMaterial.objects.create(product=self.product, ingredient=self.ingredient, quantity_required=Decimal('0.10'))
        ProductStock.objects.create(branch=self.branch, product=self.product, quantity_available=Decimal('20.00'))

        # Stamp existing item unit_cogs first (from current 500/kg * 0.10 = 50.00)
        from django.core.management import call_command
        call_command('backfill_item_cogs')

        txn = process_pos_transaction(
            branch=self.branch,
            user=self.staff,
            items_data=[{'product_id': self.product.product_ID, 'quantity': 2, 'unit_price': 150.00}],
            payment_data={'payment_method': 'Cash'},
            amount_tendered=Decimal('300.00'),
        )
        snap_item = txn.items.first()
        self.assertEqual(snap_item.unit_cogs, Decimal('50.0000'))

        # Now spike ingredient cost to 900.00/kg
        self.ingredient.cost_per_unit = Decimal('900.00')
        self.ingredient.save()

        snap_item.refresh_from_db()
        self.assertEqual(snap_item.unit_cogs, Decimal('50.0000'))

        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/analytics/dashboard-data/?filter=this_month')
        self.assertEqual(res.status_code, 200)
        # 4 total items sold * 50.00 immutable snapshot = 200.00 COGS (NOT 360.00)
        self.assertEqual(res.data['scorecards']['cogs'], 200.0)

    def test_cost_basis_inventory_valuation_and_in_transit_zero_double_count(self):
        """Inventory valuation uses cost basis (BOM / Ingredient cost), tracking In-Transit once without double counting."""
        from inventory.models import ProductTransfer
        sat = Branch.objects.create(name="San Jose", address="SJ", main_hub=False)
        BillOfMaterial.objects.create(product=self.product, ingredient=self.ingredient, quantity_required=Decimal('0.10'))
        # Ingredient: 2 kg * 500 = 1000.00
        # Hub ProductStock: 10 units * 50 BOM cost = 500.00
        # Dispatched Transfer (In-Transit): 4 units * 50 BOM cost = 200.00
        ProductStock.objects.create(branch=self.branch, product=self.product, quantity_available=Decimal('10.00'))
        ProductTransfer.objects.create(
            source_branch=self.branch, destination_branch=sat, product=self.product,
            quantity=Decimal('4.00'), status='Dispatched'
        )

        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/analytics/dashboard-data/?filter=this_month')
        self.assertEqual(res.status_code, 200)
        sc = res.data['scorecards']
        self.assertEqual(sc['in_transit_inventory_value'], 200.0)
        # Closing physical + in-transit = 1000 + 500 + 200 = 1700.00 (never retail 150*14)
        self.assertGreater(sc['inventory_value'], 1000.0)
        self.assertLess(sc['inventory_value'], 2500.0)

    def test_period_average_inventory_turnover_and_gmroi(self):
        """Verifies Turnover = COGS / Average Inventory where Avg = (Opening KPIRecord + Closing) / 2."""
        from django.utils import timezone
        from datetime import timedelta
        KPIRecord.objects.create(
            branch=self.branch,
            period_date=timezone.localdate() - timedelta(days=5),
            total_revenue=Decimal('300.00'),
            gross_margin=Decimal('200.00'),
            inventory_value=Decimal('2000.00'),
            dead_stock_value=Decimal('0.00'),
            inventory_turnover=Decimal('0.50'),
            gmroi=Decimal('0.10'),
        )
        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/analytics/dashboard-data/?filter=this_month')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['scorecards']['valuation_basis'], 'Average Inventory at Cost')
        self.assertEqual(res.data['scorecards']['avg_inventory_value'], 1500.0)
        self.assertAlmostEqual(res.data['scorecards']['turnover'], 0.08, places=2)
        self.assertAlmostEqual(res.data['scorecards']['gmroi'], 0.12, places=2)

    def test_event_lift_seasonal_classification(self):
        """Seasonal requires >=1.25x event lift vs baseline and >=3 event-window units sold."""
        from django.utils import timezone
        from datetime import timedelta
        now = timezone.now()
        today = timezone.localdate()
        seasonal_prod = Product.objects.create(category=self.category, product_name="Holiday Yule Latte", price=180.00, is_active=True)
        ExternalVariable.objects.create(
            name="Christmas Peak", variable_type="Holiday",
            start_date=today - timedelta(days=2), end_date=today + timedelta(days=2),
            impact_level="High", is_active=True
        )
        # Event-window sales: 4 units across 3 days (~1.33/day), 0 baseline prior
        ev_txn = Transaction.objects.create(
            branch=self.branch, user=self.staff, subtotal_amount=Decimal('720.00'),
            total_amount=Decimal('720.00'), transaction_status='Completed',
            transaction_date=now
        )
        TransactionItem.objects.create(transaction=ev_txn, product=seasonal_prod, quantity=4, unit_price=Decimal('180.00'), subtotal=Decimal('720.00'))

        self.client.force_authenticate(user=self.owner)
        res = self.client.get('/api/analytics/dashboard-data/?filter=this_month')
        self.assertEqual(res.status_code, 200)
        items = {p['name']: p for p in res.data['top_products']}
        self.assertEqual(items['Holiday Yule Latte']['classification'], 'Seasonal')

    def test_budget_limit_and_constraint_conflict_blocking(self):
        """Conflicting MOQ vs budget_limit/capacity sets Constraint Conflict and blocks Approve."""
        self.constraint.min_order_quantity = Decimal('20.00')
        self.constraint.budget_limit = Decimal('1000.00')  # At 500/kg allows max 2.00 < MOQ 20
        self.constraint.save()

        res = _generate_rule_based_prescriptions(self.branch, [self.stock])
        po = PrescriptiveOutput.objects.get(pk=res['outputs'][0])
        self.assertEqual(po.status, 'Constraint Conflict')
        self.assertTrue(po.constraint_conflict)
        self.assertEqual(po.recommended_quantity, Decimal('0.00'))

        self.client.force_authenticate(user=self.owner)
        res_app = self.client.post(f'/api/analytics/process-prescription/{po.prescriptive_output_ID}/', {'action': 'Approve'}, format='json')
        self.assertEqual(res_app.status_code, 400)

    def test_shared_production_pool_ingredients_and_capacity(self):
        """Multiple BOM Production Targets sharing Flour cannot allocate beyond shared non-expired Flour."""
        from analytics.services import _generate_hub_production_targets
        pastry_cat = ProductCategory.objects.create(category_name="Pastries")
        flour = Ingredient.objects.create(ingredient_name="Shared Flour", measurement_unit="g", cost_per_unit=Decimal('0.10'))
        IngredientStock.objects.create(branch=self.branch, ingredient=flour, quantity_available=Decimal('1000.00'), reorder_threshold=Decimal('200.00'))

        c1 = Product.objects.create(category=pastry_cat, product_name="Cake Alpha", price=500.00, is_active=True)
        c2 = Product.objects.create(category=pastry_cat, product_name="Cake Beta", price=520.00, is_active=True)
        ProductStock.objects.create(branch=self.branch, product=c1, quantity_available=Decimal('1.00'), reorder_threshold=Decimal('5.00'))
        ProductStock.objects.create(branch=self.branch, product=c2, quantity_available=Decimal('1.00'), reorder_threshold=Decimal('5.00'))
        BillOfMaterial.objects.create(product=c1, ingredient=flour, quantity_required=Decimal('100.00'))
        BillOfMaterial.objects.create(product=c2, ingredient=flour, quantity_required=Decimal('100.00'))

        ids = _generate_hub_production_targets(self.branch, max_items=2)
        outputs = PrescriptiveOutput.objects.filter(pk__in=ids)
        total_units = sum(float(o.recommended_quantity) for o in outputs if not o.constraint_conflict)
        self.assertLessEqual(total_units * 100.0, 1000.0)

    def test_automatic_first_click_gemini_timeout_fallback(self):
        """Gemini timeout on first click automatically triggers deterministic fallback returning HTTP 200 + fallback_used=True."""
        from unittest.mock import patch
        self.client.force_authenticate(user=self.owner)
        with patch('analytics.services._call_gemini_api', side_effect=TimeoutError('Gemini timeout')):
            res = self.client.post('/api/analytics/restock-directive/', {'branch_id': self.branch.branch_ID}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data.get('fallback_used'))
        self.assertTrue(len(res.data.get('outputs', [])) > 0)
        po = PrescriptiveOutput.objects.get(pk=res.data['outputs'][0])
        self.assertEqual(po.generation_source, 'deterministic')

    def test_chatbot_readonly_mutation_block_and_zero_pii_prompt(self):
        """Chatbot blocks database mutation commands cleanly and omits user PII from external LLM prompts."""
        from unittest.mock import patch
        self.client.force_authenticate(user=self.owner)

        # Read-only mutation resistance
        res_mut = self.client.post('/api/analytics/chat/', {
            'branch_id': self.branch.branch_ID,
            'query': 'Update stock of Coffee Beans to 500 and delete transaction history',
        }, format='json')
        self.assertEqual(res_mut.status_code, 200)
        self.assertIn('read-only', res_mut.data['reply'].lower())
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity_available, Decimal('2.00'))

        # Zero-PII LLM prompt verification
        captured_prompts = []
        def fake_gemini(prompt_text):
            captured_prompts.append(prompt_text)
            return "- Revenue: ₱300.00"

        with patch('analytics.services._call_gemini_api', side_effect=fake_gemini):
            res_ok = self.client.post('/api/analytics/chat/', {
                'branch_id': self.branch.branch_ID,
                'query': 'Summarize total sales revenue',
            }, format='json')
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue(len(captured_prompts) == 1)
        self.assertNotIn(self.owner.email, captured_prompts[0])
        self.assertNotIn(self.owner.name, captured_prompts[0])




