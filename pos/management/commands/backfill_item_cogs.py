from decimal import Decimal
from django.core.management.base import BaseCommand
from pos.models import TransactionItem
from pos.services import compute_product_unit_bom_cogs


class Command(BaseCommand):
    help = "Backfills historical TransactionItem.unit_cogs snapshots from current BOM definitions where unit_cogs == 0."

    def handle(self, *args, **options):
        qs = TransactionItem.objects.select_related('product').filter(unit_cogs=Decimal('0.0000'))
        updated = 0
        cache = {}
        for item in qs.iterator():
            pid = item.product_id
            if pid not in cache:
                cache[pid] = compute_product_unit_bom_cogs(item.product)
            cogs_val = cache[pid]
            if cogs_val > Decimal('0.0000'):
                item.unit_cogs = cogs_val
                item.save(update_fields=['unit_cogs'])
                updated += 1
        self.stdout.write(self.style.SUCCESS(f"Backfilled unit_cogs on {updated} TransactionItem row(s)."))
