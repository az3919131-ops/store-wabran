from datetime import timedelta

from odoo import api, fields, models
from odoo.tools import float_round

from ..tools.text_parser import normalize
from .common import riyadh_day_end_utc, riyadh_day_start_utc, riyadh_today

# Every warehouse movement falls in exactly one column, so for each material:
# open + receipt - issue + ret - to_sec + other = close
KIND_TYPES = {
    "open": ("opening",),
    "receipt": ("receipt",),
    "issue": ("issue_site", "issue"),
    "ret": ("return_in", "return_legacy"),
    "to_sec": ("return_out",),
}
KIND_BY_TYPE = {t: kind for kind, types in KIND_TYPES.items() for t in types}
KINDS = ("open", "receipt", "issue", "ret", "to_sec", "other")
OUTGOING = ("issue", "to_sec")
PAGE = 100


class AlwabrnMovements(models.AbstractModel):
    """رصيد كل مادة بالمستودع مع حركاتها. قراءة فقط من كرت الصنف (حركات Odoo المرحّلة)."""
    _name = "alwabrn.movements"
    _description = "أرصدة وحركة المستودع"

    @api.model
    def _f(self, filters):
        f = dict(filters or {})
        today = riyadh_today()
        date_to = fields.Date.to_date(f.get("date_to")) or today
        date_from = fields.Date.to_date(f.get("date_from")) or date_to - timedelta(days=365)
        return {
            "date_from": date_from, "date_to": date_to,
            "dt_from": riyadh_day_start_utc(date_from), "dt_to": riyadh_day_end_utc(date_to),
            "material": normalize(f.get("material")).strip(),
            "work_order": normalize(f.get("work_order")).strip(),
            "kind": f.get("kind") if f.get("kind") in KINDS else False,
            "limit": max(1, min(int(f.get("limit") or PAGE), 2000)),
        }

    @api.model
    def _material_domain(self, f):
        if not f["material"]:
            return []
        return ["|", ("sec_code", "ilike", f["material"]), ("product_id.name", "ilike", f["material"])]

    @api.model
    def _kind_domain(self, kind):
        if not kind:
            return []
        if kind == "other":
            return ["|", ("tx_type", "=", False), ("tx_type", "not in", list(KIND_BY_TYPE))]
        return [("tx_type", "in", KIND_TYPES[kind])]

    @api.model
    def get_data(self, filters=None):
        f = self._f(filters)
        Card = self.env["alwabrn.stock.card.line"]
        base = [("delta_warehouse", "!=", 0)] + self._material_domain(f)
        period = [("date", ">=", f["dt_from"]), ("date", "<=", f["dt_to"])]
        wo = [("work_order", "ilike", f["work_order"])] if f["work_order"] else []

        # Signed quantities: a reversal lowers its own column instead of adding to it.
        totals = {}
        for product, tx_type, delta in Card._read_group(base + period + wo, ["product_id", "tx_type"],
                                                        ["delta_warehouse:sum"]):
            row = totals.setdefault(product, dict.fromkeys(KINDS, 0.0))
            kind = KIND_BY_TYPE.get(tx_type, "other")
            row[kind] += -delta if kind in OUTGOING else delta
        closing = {p: q for p, q in Card._read_group(
            base + [("date", "<=", f["dt_to"])], ["product_id"], ["delta_warehouse:sum"])}
        if not wo:
            # A work order has no balance of its own; the opening column is for the whole warehouse only.
            for product, qty in Card._read_group(base + [("date", "<", f["dt_from"])], ["product_id"],
                                                 ["delta_warehouse:sum"]):
                totals.setdefault(product, dict.fromkeys(KINDS, 0.0))["open"] += qty
            if f["material"]:
                # a searched material that never moved is shown with a zero balance, not hidden
                for product in self.env["product.product"].search([
                        ("alw_is_material", "=", True), "|", ("alw_sec_code", "ilike", f["material"]),
                        ("name", "ilike", f["material"])], limit=100):
                    totals.setdefault(product, dict.fromkeys(KINDS, 0.0))

        materials = []
        for product, row in totals.items():
            materials.append({
                "id": product.id, "sec": product.alw_sec_code or "", "name": product.name, "uom": product.uom_id.name,
                **{k: float_round(v, precision_digits=6) for k, v in row.items()},
                "close": float_round(closing.get(product, 0.0), precision_digits=6)})
        materials.sort(key=lambda r: (r["sec"], r["name"]))

        move_domain = base + period + wo + self._kind_domain(f["kind"])
        labels = dict(self.env["alwabrn.transaction"]._fields["tx_type"]._description_selection(self.env))
        local = self.with_context(tz="Asia/Riyadh")
        moves = [{
            "id": line.id, "tx_id": line.transaction_id.id, "tx": line.transaction_id.name or line.reference or "",
            "date": fields.Datetime.context_timestamp(local, line.date).strftime("%Y-%m-%d %H:%M"),
            "kind": KIND_BY_TYPE.get(line.tx_type, "other"),
            "type": labels.get(line.tx_type, "حركة Odoo مباشرة"),
            "reversal": bool(line.transaction_id.reversal_of_id),
            "sec": line.sec_code or "", "name": line.product_id.name, "uom": line.uom_id.name,
            "delta": float_round(line.delta_warehouse, precision_digits=6),
            "balance": float_round(line.balance_warehouse, precision_digits=6),
            "work_order": line.work_order or "", "site": line.site_id.display_name or "",
            "doc": line.document_ref or "",
        } for line in Card.search(move_domain, order="date desc, id desc", limit=f["limit"])]
        return {
            "date_from": str(f["date_from"]), "date_to": str(f["date_to"]), "work_order": f["work_order"],
            "materials": materials, "moves": moves, "moves_total": Card.search_count(move_domain),
            "pending": self.env["alwabrn.transaction"].search_count([("state", "in", ("draft", "pending"))]),
        }
