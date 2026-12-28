from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged

from ..models.common import riyadh_today
from .common import AlwCase


@tagged("post_install", "-at_install", "alwabrn")
class TestMovements(AlwCase):

    def data(self, user=None, **filters):
        return self.env["alwabrn.movements"].with_user(user or self.auditor).get_data(filters)

    def row(self, data, product):
        rows = [r for r in data["materials"] if r["id"] == product.id]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def assertBalanced(self, r):
        self.assertAlmostEqual(
            r["open"] + r["receipt"] - r["issue"] + r["ret"] - r["to_sec"] + r["other"], r["close"], places=6)

    def test_01_balance_is_receipts_minus_issues_plus_returns(self):
        p = self.ea
        self.tx("receipt", p, 30)
        self.tx("issue_site", p, 20, site=self.site)
        self.tx("return_in", p, 5, site=self.site)
        r = self.row(self.data(material=p.alw_sec_code), p)
        self.assertEqual((r["open"], r["receipt"], r["issue"], r["ret"], r["close"]), (0, 30, 20, 5, 15))
        self.assertEqual(r["close"], r["receipt"] - r["issue"] + r["ret"])
        self.assertEqual(r["close"], self.qty(p), "same balance as the official Odoo stock")

    def test_02_every_type_keeps_the_equation(self):
        p = self.base_scenario()                                    # 100 + 30 - 20 + 5
        self.tx("consume", p, 10, site=self.site)                   # at the site: no warehouse effect
        self.tx("issue", p, 3)
        self.tx("return_out", p, 4)
        self.tx("damaged", p, 2)
        self.tx("adj_plus", p, 6, reason="جرد")
        self.tx("adj_minus", p, 1, reason="جرد")
        self.tx("receipt", self.p1, 500, uom=self.m)                # 0.5 km
        d = self.data()
        r = self.row(d, p)
        self.assertEqual((r["open"], r["receipt"], r["issue"], r["ret"], r["to_sec"], r["other"]), (100, 30, 23, 5, 4, 3))
        self.assertAlmostEqual(self.row(d, self.p1)["receipt"], 0.5, places=6)
        for r in d["materials"]:
            self.assertBalanced(r)
            self.assertAlmostEqual(r["close"], self.qty(self.env["product.product"].browse(r["id"])), places=6)
        moves = [m for m in d["moves"] if m["sec"] == p.alw_sec_code]
        self.assertEqual(len(moves), 9, "the consumption at the site is not a warehouse movement")
        self.assertAlmostEqual(sum(m["delta"] for m in moves), self.qty(p), places=6)

    def test_03_reversed_issue_is_not_counted(self):
        p = self.ea
        self.tx("opening", p, 50)
        self.tx("issue_site", p, 20, site=self.site).with_user(self.manager).action_reverse()
        d = self.data(material=p.alw_sec_code)
        r = self.row(d, p)
        self.assertEqual((r["issue"], r["close"]), (0, 50))
        self.assertEqual([m["reversal"] for m in d["moves"]].count(True), 1)

    def test_04_date_filter_carries_the_opening_balance(self):
        p, now, today = self.ea, fields.Datetime.now(), riyadh_today()
        self.tx("receipt", p, 40, date=now - timedelta(days=20))
        self.tx("issue_site", p, 10, site=self.site, date=now - timedelta(days=10))
        self.tx("receipt", p, 7, date=now)
        d = self.data(material=p.alw_sec_code, date_from=str(today - timedelta(days=12)), date_to=str(today - timedelta(days=5)))
        r = self.row(d, p)
        self.assertEqual((r["open"], r["receipt"], r["issue"], r["close"]), (40, 0, 10, 30))
        self.assertEqual([(m["kind"], m["delta"], m["balance"]) for m in d["moves"]], [("issue", -10, 30)])
        # Riyadh calendar day, not UTC: 22:30 UTC belongs to the next day
        day = today - timedelta(days=30)
        self.tx("receipt", self.p2, 1, date=fields.Datetime.to_datetime("%s 22:30:00" % (day - timedelta(days=1))))
        self.assertEqual(self.data(material=self.p2.alw_sec_code, date_from=str(day), date_to=str(day))["moves_total"], 1)

    def test_05_work_order_and_material_filters(self):
        p = self.ea
        self.tx("opening", p, 100)
        WO = self.env["alwabrn.work.order"]
        a, b = WO.create({"name": "254099001"}), WO.create({"name": "254099002"})
        self.tx("issue_site", p, 30, site=a._ensure_site(), work_order_id=a.id)
        self.tx("return_in", p, 4, site=a._ensure_site(), work_order_id=a.id)
        self.tx("issue_site", p, 9, site=b._ensure_site(), work_order_id=b.id)
        self.tx("receipt", self.p1, 2)
        d = self.data(work_order="٢٥٤٠٩٩٠٠١")                      # Arabic digits are accepted
        self.assertEqual([m["id"] for m in d["materials"]], [p.id])
        r = self.row(d, p)
        self.assertEqual((r["open"], r["issue"], r["ret"], r["close"]), (0, 30, 4, 65))
        self.assertEqual({m["work_order"] for m in d["moves"]}, {"254099001"})
        self.assertEqual(self.data(work_order="000000000")["moves_total"], 0)
        d = self.data(material=self.p1.alw_sec_code)
        self.assertEqual({m["sec"] for m in d["moves"]}, {self.p1.alw_sec_code})
        # a material that never moved is shown with zero
        self.assertEqual(self.row(self.data(material=self.p2.alw_sec_code), self.p2)["close"], 0)

    def test_06_kind_filter_and_paging(self):
        p = self.base_scenario()
        for kind, qty in (("open", 100), ("receipt", 30), ("issue", -20), ("ret", 5)):
            d = self.data(material=p.alw_sec_code, kind=kind)
            self.assertEqual([m["delta"] for m in d["moves"]], [qty])
            self.assertEqual(self.row(d, p)["close"], 115, "the movement type never changes the balance")
        self.assertEqual(self.data(material=p.alw_sec_code, kind="other")["moves_total"], 0)
        d = self.data(material=p.alw_sec_code, limit=3)
        self.assertEqual((len(d["moves"]), d["moves_total"]), (3, 4))

    def test_07_drafts_and_permissions(self):
        self.tx("receipt", self.ea, 8, post=False)
        d = self.data(user=self.employee, material=self.ea.alw_sec_code)
        self.assertEqual((self.row(d, self.ea)["close"], d["moves_total"]), (0, 0))
        self.assertGreaterEqual(d["pending"], 1)
        with self.assertRaises(AccessError):
            self.data(user=self.supervisor)
