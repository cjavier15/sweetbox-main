from datetime import datetime, date
from decimal import Decimal
from django.utils import timezone

EXPIRING_SOON_DAYS = 7


def to_local_date(val):
    """Safely convert a DateTimeField/DateField/str value into a local date."""
    if not val:
        return None
    if isinstance(val, datetime):
        if timezone.is_aware(val):
            return timezone.localtime(val).date()
        return val.date()
    if isinstance(val, date):
        return val
    try:
        return datetime.strptime(str(val).strip()[:10], '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None


def is_batch_expired(expiry_date, today=None, now=None):
    """
    Unified backend expiry check:
    Returns True when a batch has expired:
    - Date strictly before local today, OR
    - Aware/naive datetime at or before current timestamp (while 23:59:59 today remains valid for today).
    """
    if not expiry_date:
        return False
    if today is None:
        today = timezone.localdate()
    exp_date = to_local_date(expiry_date)
    if exp_date is None:
        return False
    if exp_date < today:
        return True
    if exp_date == today and isinstance(expiry_date, datetime):
        if now is None:
            now = timezone.now()
        cmp_dt = expiry_date
        if timezone.is_naive(cmp_dt):
            cmp_dt = timezone.make_aware(cmp_dt, timezone.get_current_timezone())
        return cmp_dt <= now
    return False


def compute_expiry_metadata(stock, qty, today=None, expiring_days=EXPIRING_SOON_DAYS):
    """
    Unified backend expiry classification:
    - Ignores depleted items (qty <= 0) or items without expiry_date.
    - Expired: qty > 0 and expiry_date is expired
    - Expiring Soon: qty > 0 and not expired and 0 <= days_until_expiry <= expiring_days
    """
    if today is None:
        today = timezone.localdate()

    raw_val = getattr(stock, 'expiry_date', None)
    exp_date = to_local_date(raw_val)
    raw_expiry = exp_date.strftime('%Y-%m-%d') if exp_date else ""
    expiry_display = raw_expiry if raw_expiry else "N/A"
    days_until_expiry = (exp_date - today).days if exp_date is not None else None

    if exp_date is None or float(qty) <= 0.0:
        return {
            "raw_expiry": raw_expiry,
            "expiry": expiry_display,
            "days_until_expiry": days_until_expiry,
            "is_expired": False,
            "is_expiring_soon": False,
            "expiry_status": "None",
        }

    is_expired = is_batch_expired(raw_val, today=today)
    is_expiring_soon = (not is_expired) and (0 <= days_until_expiry <= expiring_days)
    if is_expired:
        expiry_status = "Expired"
    elif is_expiring_soon:
        expiry_status = "Expiring Soon"
    else:
        expiry_status = "Fresh"

    return {
        "raw_expiry": raw_expiry,
        "expiry": expiry_display,
        "days_until_expiry": days_until_expiry,
        "is_expired": is_expired,
        "is_expiring_soon": is_expiring_soon,
        "expiry_status": expiry_status,
    }


def classify_stock_status(qty, threshold):
    """
    Complete non-overlapping inventory risk classification:
    1. Out of Stock: qty <= 0
    2. Critical: 0 < qty <= threshold * 0.5
    3. Low Stock: threshold * 0.5 < qty <= threshold
    4. High Stock: threshold > 0 and qty > threshold * 2
    5. In Stock: threshold < qty <= threshold * 2 (or > 0 when threshold <= 0)
    """
    q = float(qty)
    t = float(threshold)
    if q <= 0.0:
        return "Out of Stock"
    if q <= (t * 0.5):
        return "Critical"
    if q <= t:
        return "Low Stock"
    if t > 0.0 and q > (t * 2.0):
        return "High Stock"
    return "In Stock"


def convert_measurement_unit(req_qty, bom_unit, ing_unit):
    """
    Normalized unit converter across metric weight/volume/count units:
    g <-> kg (1000), mg <-> g (1000), mL <-> L (1000), pcs/pc/piece/pieces (1).
    """
    b_unit = (bom_unit or '').strip().lower()
    i_unit = (ing_unit or '').strip().lower()
    val = Decimal(str(req_qty))

    alias_map = {
        'g': 'g', 'gram': 'g', 'grams': 'g',
        'kg': 'kg', 'kilogram': 'kg', 'kilograms': 'kg',
        'mg': 'mg', 'milligram': 'mg', 'milligrams': 'mg',
        'ml': 'ml', 'milliliter': 'ml', 'milliliters': 'ml',
        'l': 'l', 'liter': 'l', 'liters': 'l', 'litre': 'l', 'litres': 'l',
        'pc': 'pcs', 'pcs': 'pcs', 'piece': 'pcs', 'pieces': 'pcs',
    }
    b_norm = alias_map.get(b_unit, b_unit)
    i_norm = alias_map.get(i_unit, i_unit)

    if b_norm == i_norm:
        return val
    if b_norm == 'mg' and i_norm == 'g':
        return val / Decimal('1000')
    if b_norm == 'g' and i_norm == 'mg':
        return val * Decimal('1000')
    if b_norm == 'mg' and i_norm == 'kg':
        return val / Decimal('1000000')
    if b_norm == 'kg' and i_norm == 'mg':
        return val * Decimal('1000000')
    if b_norm == 'g' and i_norm == 'kg':
        return val / Decimal('1000')
    if b_norm == 'kg' and i_norm == 'g':
        return val * Decimal('1000')
    if b_norm == 'ml' and i_norm == 'l':
        return val / Decimal('1000')
    if b_norm == 'l' and i_norm == 'ml':
        return val * Decimal('1000')
    return val
