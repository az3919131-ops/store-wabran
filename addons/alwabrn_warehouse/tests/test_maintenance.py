import base64
import hashlib
import io
import os
import random
import shutil
from unittest.mock import patch

import openpyxl

from odoo.exceptions import AccessError
from odoo.tests import HttpCase, tagged

from .common import AlwCase
from ..models.maintenance import check_backup_key
from ..tools import media


def _noisy_image(w, h, fmt="JPEG", seed=1):
    """A photo-like image that does not compress well (so it is big)."""
    from PIL import Image
    rnd = random.Random(seed)
    im = Image.frombytes("RGB", (w, h), bytes(rnd.getrandbits(8) for _ in range(w * h * 3)))
    buf = io.BytesIO()
    im.save(buf, format=fmt, quality=95) if fmt == "JPEG" else im.save(buf, format=fmt)
    return buf.getvalue()


def _big_scan_pdf(pages=2):
    from PIL import Image
    rnd = random.Random(7)
    imgs = [Image.frombytes("RGB", (1240, 1754), bytes(rnd.getrandbits(8) for _ in range(1240 * 1754 * 3)))
            for _ in range(pages)]
    buf = io.BytesIO()
    imgs[0].save(buf, format="PDF", save_all=True, append_images=imgs[1:], resolution=150, quality=95)
    return buf.getvalue()


@tagged("alwabrn", "post_install", "-at_install")
class TestStorageAndBackup(AlwCase):

    def doc(self, raw, name, ctx=None):
        return self.env["alwabrn.source.document"].with_context(**(ctx or {})).create(
            {"name": name, "datas": base64.b64encode(raw), "channel": "image"})

    def test_01_big_photo_is_stored_compressed(self):
        raw = _noisy_image(3000, 2200)
        self.assertGreater(len(raw), media.IMAGE_SHRINK_FROM)
        d = self.doc(raw, "phone.png")
        self.assertLess(d.file_size, len(raw))
        self.assertEqual(d.original_size, len(raw))
        self.assertEqual(d.mimetype, "image/jpeg")
        self.assertEqual(d.name, "phone.jpg")
        # the fingerprint is the original file's, so re-uploading it is still caught
        self.assertEqual(d.file_hash, hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.doc(raw, "again.jpg").duplicate_of_id, d)
        from PIL import Image
        stored = Image.open(io.BytesIO(d._raw()))
        self.assertLessEqual(max(stored.size), media.IMAGE_MAX_SIDE)

    def test_02_small_files_untouched(self):
        raw = _noisy_image(200, 150, fmt="PNG")
        d = self.doc(raw, "small.png")
        self.assertEqual(d._raw(), raw)
        self.assertEqual(d.mimetype, "image/png")
        self.assertEqual(d.file_size, d.original_size)

    def test_03_issue_book_scan_is_compressed_pages_kept(self):
        if not shutil.which("pdftoppm"):
            self.skipTest("pdftoppm not installed")
        raw = _big_scan_pdf(2)
        self.assertGreater(len(raw), media.PDF_SHRINK_FROM)
        book = self.env["alwabrn.issue.book"].get_or_create("2026-12-20")
        pages = book.add_file(raw, "book.pdf", "application/pdf")
        self.assertEqual(len(pages), 2)
        doc = book.document_ids
        self.assertEqual(doc.mimetype, "application/pdf")
        self.assertLess(doc.file_size, len(raw))
        self.assertEqual(doc.original_size, len(raw))
        self.assertTrue(all(p.image for p in pages))

    def test_04_storage_info(self):
        info = self.env["alwabrn.maintenance"].storage_info()
        self.assertGreater(info["used_mb"], 0)
        self.assertEqual(info["limit_mb"], 500)
        self.env["ir.config_parameter"].sudo().set_param("alwabrn.db_limit_mb", "1")
        info = self.env["alwabrn.maintenance"].storage_info()
        self.assertEqual(info["tone"], "bad")

    def test_05_backup_workbook(self):
        self.tx("receipt", self.p1, 2.5, work_order="WO-BK-1")
        data = self.env["alwabrn.maintenance"].build_backup_xlsx()
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
        for name in ("الملخص", "المواد", "رصيد المستودع", "عهد المواقع", "الحركات المرحلة",
                     "حركات غير معتمدة", "مواد أوامر العمل", "أوامر العمل", "دفتر الخروج"):
            self.assertIn(name, wb.sheetnames)
        moves = [r for r in wb["الحركات المرحلة"].iter_rows(values_only=True)]
        self.assertTrue(any(self.p1.alw_sec_code in [str(c) for c in r] for r in moves))
        stock = [r for r in wb["رصيد المستودع"].iter_rows(values_only=True)]
        self.assertTrue(any(self.p1.alw_sec_code in [str(c) for c in r] for r in stock))

    def test_06_backup_key(self):
        with patch.dict(os.environ, {"ALWABRN_BACKUP_KEY": ""}):
            self.assertFalse(check_backup_key("anything"))
        with patch.dict(os.environ, {"ALWABRN_BACKUP_KEY": "s3cret-key"}):
            self.assertFalse(check_backup_key(None))
            self.assertFalse(check_backup_key("wrong"))
            self.assertTrue(check_backup_key("s3cret-key"))

    def test_07_home_screen_modes(self):
        D = self.env["alwabrn.dashboard"]
        emp = D.with_user(self.employee).get_data({})
        self.assertTrue(emp["simple_default"])
        self.assertIsNone(emp["storage"])
        self.assertNotIn("db_storage", [k["key"] for k in emp["kpis"]])
        mgr = D.with_user(self.manager).get_data({})
        self.assertFalse(mgr["simple_default"])
        self.assertIn("db_storage", [k["key"] for k in mgr["kpis"]])

    def test_08_compress_old_files_admin_only(self):
        raw = _noisy_image(2800, 2000)
        d = self.doc(raw, "old.jpg", {"alw_keep_original": True})
        self.assertEqual(d.file_size, len(raw))
        with self.assertRaises(AccessError):
            self.env["alwabrn.maintenance"].with_user(self.manager).shrink_stored_files()
        res = self.env["alwabrn.maintenance"].with_user(self.env.ref("base.user_admin")).shrink_stored_files()
        self.assertGreaterEqual(res["files"], 1)
        d.invalidate_recordset()
        self.assertLess(d.file_size, len(raw))
        self.assertEqual(d.original_size, len(raw))

    def test_09_backup_screen_download(self):
        w = self.env["alwabrn.backup.wizard"].with_user(self.manager).create({})
        self.assertTrue(w.storage_text)
        act = w.action_download_now()
        self.assertEqual(act["type"], "ir.actions.act_url")
        self.assertTrue(w.file)
        self.assertTrue(w.filename.endswith(".xlsx"))


@tagged("alwabrn", "post_install", "-at_install")
class TestBackupHttp(HttpCase):

    def test_export_route(self):
        url = "/alwabrn/backup/export"
        with patch.dict(os.environ, {"ALWABRN_BACKUP_KEY": ""}):
            self.assertEqual(self.url_open(url, data=b"go", headers={"X-Backup-Key": "x"}).status_code, 403)
        with patch.dict(os.environ, {"ALWABRN_BACKUP_KEY": "k-123"}):
            self.assertEqual(self.url_open(url, data=b"go").status_code, 403)
            self.assertEqual(self.url_open(url, data=b"go", headers={"X-Backup-Key": "bad"}).status_code, 403)
            r = self.url_open(url, data=b"go", headers={"X-Backup-Key": "k-123"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.content.startswith(b"PK"))
