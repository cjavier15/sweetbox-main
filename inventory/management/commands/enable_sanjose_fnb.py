from datetime import timedelta
from decimal import Decimal
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from accounts.models import Branch
from inventory.models import (
    BillOfMaterial,
    ConstraintParameter,
    IngredientStock,
    ProductStock,
)
from pos.models import Product
from pos.services import is_cake_or_pastry_prod


class Command(BaseCommand):
    help = (
        "Idempotently assign all active Foods & Drinks (Made-to-Order) products and their "
        "BOM raw ingredients to the San Jose satellite branch without setting main_hub=True."
    )

    @transaction.atomic
    def handle(self, *args, **options):
        san_jose = (
            Branch.objects.filter(name__iexact="San Jose").first()
            or Branch.objects.filter(branch_ID=3).first()
        )
        if not san_jose:
            self.stderr.write(self.style.ERROR("San Jose branch not found."))
            return

        if san_jose.main_hub:
            san_jose.main_hub = False
            san_jose.save(update_fields=["main_hub"])

        now = timezone.now()
        mto_products = [
            p
            for p in Product.objects.filter(is_active=True)
            .select_related("category")
            .order_by("product_ID")
            if not is_cake_or_pastry_prod(p)
        ]

        ps_created = 0
        ps_updated = 0
        cp_created = 0

        for prod in mto_products:
            unit_c = prod.price * Decimal("0.35")
            default_qty = Decimal("25.00")
            ps, created = ProductStock.objects.get_or_create(
                branch=san_jose,
                product=prod,
                defaults={
                    "quantity_available": default_qty,
                    "reorder_threshold": Decimal("3.00"),
                    "total_cost": (default_qty * unit_c).quantize(Decimal("0.01")),
                    "expiry_date": now + timedelta(days=30),
                    "batch_number": f"SJ-MTO-{prod.product_ID}",
                },
            )
            if created:
                ps_created += 1
            elif ps.quantity_available <= Decimal("0.00"):
                ps.quantity_available = default_qty
                ps.reorder_threshold = Decimal("3.00")
                ps.total_cost = (default_qty * unit_c).quantize(Decimal("0.01"))
                if not ps.expiry_date or ps.expiry_date <= now:
                    ps.expiry_date = now + timedelta(days=30)
                ps.save()
                ps_updated += 1

            if not ConstraintParameter.objects.filter(branch=san_jose, product=prod).exists():
                ConstraintParameter.objects.create(
                    branch=san_jose,
                    product=prod,
                    lead_time_days=2,
                    min_order_quantity=Decimal("5.00"),
                    max_order_quantity=Decimal("30.00"),
                    production_limit=Decimal("25.00"),
                    capacity_limit=Decimal("60.00"),
                )
                cp_created += 1

        # Initialize BOM raw ingredients strictly referenced by San Jose's Food & Drink products
        boms = (
            BillOfMaterial.objects.filter(product__in=mto_products)
            .select_related("ingredient")
            .order_by("ingredient_id")
        )
        seen_ing_ids = set()
        ing_created = 0
        ing_updated = 0

        for bom in boms:
            ing = bom.ingredient
            if ing.ingredient_ID in seen_ing_ids:
                continue
            seen_ing_ids.add(ing.ingredient_ID)

            unit_lower = (ing.measurement_unit or "").strip().lower()
            init_qty = Decimal("25.00") if unit_lower in ["pcs", "tray", "box"] else Decimal("18.00")
            thresh = Decimal("3.00")
            unit_cost = ing.cost_per_unit or Decimal("0.00")

            ist, created = IngredientStock.objects.get_or_create(
                branch=san_jose,
                ingredient=ing,
                defaults={
                    "quantity_available": init_qty,
                    "reorder_threshold": thresh,
                    "total_cost": (init_qty * unit_cost).quantize(Decimal("0.01")),
                    "expiry_date": now + timedelta(days=45),
                    "batch_number": f"SJ-ING-{ing.ingredient_ID}",
                },
            )
            if created:
                ing_created += 1
            elif ist.quantity_available <= ist.reorder_threshold or (ist.expiry_date and ist.expiry_date <= now):
                ist.quantity_available = init_qty
                ist.reorder_threshold = thresh
                ist.total_cost = (init_qty * unit_cost).quantize(Decimal("0.01"))
                ist.expiry_date = now + timedelta(days=45)
                ist.save()
                ing_updated += 1

            if not ConstraintParameter.objects.filter(branch=san_jose, ingredient=ing).exists():
                ConstraintParameter.objects.create(
                    branch=san_jose,
                    ingredient=ing,
                    lead_time_days=2,
                    min_order_quantity=Decimal("2.00"),
                    max_order_quantity=Decimal("25.00"),
                    production_limit=Decimal("25.00"),
                    capacity_limit=Decimal("80.00"),
                )
                cp_created += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"San Jose (branch_ID={san_jose.branch_ID}, main_hub={san_jose.main_hub}) updated: "
                f"MTO products assigned={len(mto_products)} (created={ps_created}, refreshed={ps_updated}), "
                f"BOM ingredients={len(seen_ing_ids)} (created={ing_created}, refreshed={ing_updated}), "
                f"constraints_created={cp_created}."
            )
        )
