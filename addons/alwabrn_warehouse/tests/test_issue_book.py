import base64
import io

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import AlwCase
from ..hooks import load_issue_book_seed
from ..models.issue_book import normalize_code, parse_qty


def _pdf(pages=2):
    from PIL import Image, ImageDraw
    imgs = []
    for i in range(pages):
        im = Image.new("RGB", (600, 850), "white")
        ImageDraw.Draw(im).text((40, 40), "MATERIAL ISSUE FORM %s" % i, fill="black")
        imgs.append(im)
    buf = io.BytesIO()
    imgs[0].save(buf, format="PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


@tagged("alwabrn", "post_install", "-at_install")
class TestIssueBook(AlwCase):

    def test_01_parsers(self):
        self.assertEqual(parse_qty("47m"), (47.0, "m"))
        self.assertEqual(parse_qty("2"), (2.0, None))
        self.assertEqual(parse_qty("207+111=318m"), (318.0, "m"))
        self.assertEqual(parse_qty("1.5 KM"), (1.5, "km"))
        self.assertEqual(parse_qty(""), (0.0, None))
        self.assertEqual(normalize_code("8202086"), "908202086")
        self.assertEqual(normalize_code("908202086"), "908202086")

    def test_02_upload_pdf_keeps_page_images(self):
        book = self.env["alwabrn.issue.book"].with_user(self.employee).get_or_create("2026-11-20")
        raw = _pdf(2)
        pages = book.add_file(raw, "book.pdf", "application/pdf")
        self.assertEqual(len(pages), 2)
        self.assertTrue(all(p.image for p in pages))
        self.assertEqual(book.page_count, 2)
        self.assertEqual(book.state, "review")
        self.assertEqual(len(book.document_ids), 1)
        with self.assertRaises(UserError):  # same file twice
            book.add_file(raw, "book.pdf", "application/pdf")

    def test_03_page_to_draft_issue_movement(self):
        Book = self.env["alwabrn.issue.book"].with_user(self.employee)
        book = Book.get_or_create("2026-11-21")
        page = book.add_file(_pdf(1), "p.pdf", "application/pdf")
        code7 = self.p1.alw_sec_code[2:]  # written without the leading 90
        page.write({"form_no": "0901", "form_date": "2026-11-21", "wo_number": "264099001",
                    "line_ids": [(0, 0, {"code_raw": code7, "qty_raw": "47m"}),
                                 (0, 0, {"code_raw": "8999999", "qty_raw": "1"})]})
        ok, unknown = page.line_ids
        self.assertEqual(ok.product_id, self.p1)
        self.assertEqual(ok.uom_id, self.env.ref("uom.product_uom_meter"))
        self.assertEqual(ok.status, "ok")
        self.assertEqual(unknown.status, "unknown")
        with self.assertRaises(UserError):  # not checked against the image yet
            page.action_create_transaction()
        page.checked = True
        with self.assertRaises(UserError):  # unknown code
            page.action_create_transaction()
        unknown.unlink()
        ok.uncertain = True
        with self.assertRaises(UserError):  # uncertain line
            page.action_create_transaction()
        ok.uncertain = False
        page.action_create_transaction()
        tx = page.transaction_id
        self.assertEqual(page.state, "done")
        self.assertEqual(tx.state, "draft")  # never posted automatically
        self.assertEqual(tx.tx_type, "issue_site")
        self.assertEqual(tx.work_order_id.name, "264099001")
        self.assertTrue(tx.site_id)
        self.assertAlmostEqual(tx.line_ids.qty_product_uom, 0.047, places=6)
        self.assertTrue(tx.source_document_ids)
        self.assertEqual(book.state, "done")
        with self.assertRaises(UserError):
            page.action_create_transaction()

    def test_04_maintenance_page_needs_site_and_duplicate_form(self):
        book = self.env["alwabrn.issue.book"].get_or_create("2026-11-22")
        p1, p2 = book.add_file(_pdf(2), "m.pdf", "application/pdf")
        p1.write({"form_no": "0950", "checked": True, "job_text": "Maintenance",
                  "line_ids": [(0, 0, {"code_raw": self.ea.alw_sec_code, "qty_raw": "2"})]})
        with self.assertRaises(UserError):
            p1.action_create_transaction()
        p1.site_id = self.site
        p1.action_create_transaction()
        self.assertEqual(p1.transaction_id.site_id, self.site)
        p2.write({"form_no": "0950", "checked": True,
                  "line_ids": [(0, 0, {"code_raw": self.ea.alw_sec_code, "qty_raw": "1"})], "site_id": self.site.id})
        self.assertEqual(p2.duplicate_page_id, p1)
        with self.assertRaises(UserError):
            p2.action_create_transaction()
        p2.action_skip()
        self.assertEqual(p2.state, "skipped")

    def test_05_daily_cron_and_seed_loader(self):
        Book = self.env["alwabrn.issue.book"]
        book = Book.cron_daily()
        self.assertTrue(book.exists())
        self.assertEqual(Book.cron_daily(), book)  # one book per day
        data = {"version": "test-v1", "filename": "seed.pdf", "pages": [
            {"page": 1, "form": "0801", "date": "2026-11-06", "wo": "264066054",
             "lines": [[self.p1.alw_sec_code[2:], "47m"], ["8888888", "1", "?"]]},
            {"page": 2, "form": "0802", "date": "2026-11-07", "wo": "", "job": "Maintenance", "lines": []},
        ]}
        res = load_issue_book_seed(self.env, data, _pdf(2))
        self.assertEqual(res["pages"], 2)
        page = self.env["alwabrn.issue.book.page"].search([("form_no", "=", "0801")])
        self.assertEqual(page.source, "transcribed")
        self.assertEqual(page.state, "review")
        self.assertEqual(page.line_ids[0].status, "ok")
        self.assertEqual(page.line_ids[1].status, "unknown")
        self.assertFalse(page.transaction_id)
        self.assertTrue(page.image)
        self.assertEqual(load_issue_book_seed(self.env, data, _pdf(2)), {"skipped": True})
