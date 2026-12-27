"""Database space and daily data backup.

* storage_info(): how full the database is (the Supabase free plan holds 500 MB).
* build_backup_xlsx(): one Excel workbook with everything needed to rebuild the
  warehouse by hand: catalog, balances, site custody, every movement line, work
  orders and the daily issue-book pages. Page images are not included.
* shrink_stored_files(): one-off compression of files uploaded before
  compression existed (admin only)."""
import base64
import hmac
import io
import logging
import os

import xlsxwriter

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from ..tools import media
from ..tools.xlsx_utils import safe_cell
from .common import riyadh_today

_logger = logging.getLogger(__name__)

FOOTER = "Project Manager | Eng. Ahmed Zahran"
DEFAULT_LIMIT_MB = 500
BACKUP_URL_DEFAULT = "https://iltizamsmart.netlify.app/.netlify/functions/backups"


def backup_key():
    return (os.environ.get("ALWABRN_BACKUP_KEY") or "").strip()


def check_backup_key(given):
    """Constant-time check; the export is closed when no key is configured."""
    key = backup_key()
    return bool(key) and bool(given) and hmac.compare_digest(key, str(given).strip())


class AlwabrnMaintenance(models.AbstractModel):
    _name = "alwabrn.maintenance"
    _description = "مساحة قاعدة البيانات والنسخ الاحتياطي"

    # ------------------------------------------------------------- storage
    @api.model
    def storage_info(self):
        cr = self.env.cr
        cr.execute("SELECT pg_database_size(current_database())")
        used = cr.fetchone()[0] or 0
        cr.execute("SELECT COALESCE(SUM(octet_length(db_datas)), 0), COUNT(*) FROM ir_attachment "
                   "WHERE db_datas IS NOT NULL")
        files_bytes, files_count = cr.fetchone()
        try:
            limit_mb = int(self.env["ir.config_parameter"].sudo().get_param("alwabrn.db_limit_mb") or DEFAULT_LIMIT_MB)
        except ValueError:
            limit_mb = DEFAULT_LIMIT_MB
        used_mb = used / 1048576.0
        pct = round(100.0 * used_mb / limit_mb, 1) if limit_mb else 0.0
        tone = "bad" if pct >= 85 else ("warn" if pct >= 70 else "good")
        return {"used_mb": round(used_mb, 1), "limit_mb": limit_mb, "pct": pct, "tone": tone,
                "files_mb": round((files_bytes or 0) / 1048576.0, 1), "files_count": files_count or 0,
                "display": "%s م.ب من %s (%s٪)" % (round(used_mb), limit_mb, pct)}

    # -------------------------------------------------------------- backup
    def _sheets(self):
        """[(sheet name, columns, rows)] built from the same report engine the users see."""
        eng = self.env["alwabrn.report.engine"].sudo()
        since = {"date_from": "2000-01-01", "date_to": str(riyadh_today())}
        sheets = []
        P = self.env["product.product"].sudo()
        mats = P.search([("alw_is_material", "=", True)], order="alw_sec_code")
        sheets.append(("المواد", [("sec", "كود SEC", "text"), ("desc", "الوصف", "text"), ("uom", "الوحدة", "text"),
                                  ("categ", "الفئة", "text")],
                       [{"sec": p.alw_sec_code or p.default_code or "", "desc": p.name, "uom": p.uom_id.name,
                         "categ": p.categ_id.name} for p in mats]))
        f = eng._f({})
        cols, rows, _s = eng._balance_rows(f)
        sheets.append(("رصيد المستودع", cols, rows))
        cols, rows, _s = eng._r_custody(f)
        sheets.append(("عهد المواقع", cols, rows))
        cols, rows, _s = eng._tx_rows(eng._f(since))
        sheets.append(("الحركات المرحلة", cols, rows))
        sheets.append(self._pending_sheet())
        cols, rows, _s = eng._r_work_order(eng._f({}))
        sheets.append(("مواد أوامر العمل", cols, rows))
        WO = self.env["alwabrn.work.order"].sudo()
        stages = dict(WO._fields["stage"]._description_selection(self.env))
        sheets.append(("أوامر العمل", [("wo", "أمر العمل", "text"), ("stage", "المرحلة", "text"),
                                       ("type", "النوع", "text"), ("contractor", "المقاول", "text"),
                                       ("location", "الموقع", "text"), ("status", "الموقف", "text")],
                       [{"wo": w.name, "stage": stages.get(w.stage, w.stage or ""), "type": w.type_summary or "",
                         "contractor": w.contractor or "", "location": w.location or "",
                         "status": w.status_note or ""} for w in WO.search([], order="name")]))
        sheets.append(self._issue_book_sheet())
        return sheets

    def _pending_sheet(self):
        labels = dict(self.env["alwabrn.transaction"]._fields["tx_type"]._description_selection(self.env))
        states = dict(self.env["alwabrn.transaction"]._fields["state"]._description_selection(self.env))
        Line = self.env["alwabrn.transaction.line"].sudo()
        lines = Line.search([("transaction_id.state", "not in", ("posted", "reversed"))], order="id")
        cols = [("name", "رقم الحركة", "text"), ("type", "النوع", "text"), ("state", "الحالة", "text"),
                ("wo", "أمر العمل", "text"), ("sec", "كود SEC", "text"), ("desc", "الوصف", "text"),
                ("qty", "الكمية", "qty"), ("uom", "الوحدة", "text")]
        rows = [{"name": l.transaction_id.name, "type": labels.get(l.transaction_id.tx_type, ""),
                 "state": states.get(l.transaction_id.state, ""),
                 "wo": l.transaction_id.work_order_id.name or l.transaction_id.work_order or "",
                 "sec": l.product_id.alw_sec_code or "", "desc": l.product_id.name or "",
                 "qty": l.quantity, "uom": l.uom_id.name or ""} for l in lines]
        return ("حركات غير معتمدة", cols, rows)

    def _issue_book_sheet(self):
        Line = self.env["alwabrn.issue.book.line"].sudo()
        states = dict(self.env["alwabrn.issue.book.page"]._fields["state"]._description_selection(self.env))
        cols = [("date", "يوم الدفتر", "date"), ("page", "الصفحة", "int"), ("form", "رقم النموذج", "text"),
                ("wo", "أمر العمل", "text"), ("state", "حالة الصفحة", "text"), ("code", "الكود كما كُتب", "text"),
                ("sec", "كود SEC", "text"), ("qty", "الكمية", "qty"), ("uom", "الوحدة", "text"),
                ("received", "المستلم", "text")]
        rows = [{"date": l.page_id.book_date, "page": l.page_id.sequence, "form": l.page_id.form_no or "",
                 "wo": l.page_id.wo_number or "", "state": states.get(l.page_id.state, ""),
                 "code": l.code_raw or "", "sec": l.sec_code or "", "qty": l.quantity,
                 "uom": l.uom_id.name or "", "received": l.page_id.received_by or ""}
                for l in Line.search([], order="page_id, sequence, id")]
        return ("دفتر الخروج", cols, rows)

    @api.model
    def build_backup_xlsx(self):
        sheets = self._sheets()
        now = fields.Datetime.context_timestamp(self.with_context(tz="Asia/Riyadh"), fields.Datetime.now())
        buf = io.BytesIO()
        wb = xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False})
        title = wb.add_format({"bold": True, "font_size": 14, "align": "center", "bg_color": "#0B5345",
                               "font_color": "white"})
        head = wb.add_format({"bold": True, "bg_color": "#1F4E78", "font_color": "white", "border": 1,
                              "align": "center", "valign": "vcenter", "text_wrap": True})
        label = wb.add_format({"bold": True, "border": 1, "bg_color": "#F2F2F2"})
        fmts = {"text": wb.add_format({"border": 1}), "qty": wb.add_format({"border": 1, "num_format": "#,##0.###"}),
                "money": wb.add_format({"border": 1, "num_format": "#,##0.00"}),
                "int": wb.add_format({"border": 1, "num_format": "0"}),
                "date": wb.add_format({"border": 1, "num_format": "yyyy-mm-dd"}),
                "datetime": wb.add_format({"border": 1, "num_format": "yyyy-mm-dd hh:mm"})}
        ws = wb.add_worksheet("الملخص")
        ws.right_to_left()
        ws.set_column(0, 0, 34)
        ws.set_column(1, 1, 40)
        ws.merge_range(0, 0, 0, 1, "نسخة احتياطية — IltizamSMART", title)
        info = [("تاريخ النسخة", now.strftime("%Y-%m-%d %H:%M")), ("قاعدة البيانات", self.env.cr.dbname)]
        info += [("عدد صفوف «%s»" % name, len(rows)) for name, _c, rows in sheets]
        info.append(("ملاحظة", "صور صفحات الدفاتر غير مضمّنة؛ تبقى داخل النظام."))
        for r, (k, v) in enumerate(info, start=2):
            ws.write(r, 0, k, label)
            if isinstance(v, int):
                ws.write_number(r, 1, v, fmts["int"])
            else:
                ws.write_string(r, 1, str(v), fmts["text"])
        ws.write(len(info) + 4, 0, FOOTER)
        for name, cols, rows in sheets:
            sh = wb.add_worksheet(name[:31])
            sh.right_to_left()
            widths = []
            for c, (_k, lbl, _t) in enumerate(cols):
                sh.write(0, c, lbl, head)
                widths.append(len(lbl) + 4)
            for i, row in enumerate(rows, start=1):
                for c, (key, _lbl, typ) in enumerate(cols):
                    v = row.get(key)
                    if v is None or v is False or v == "":
                        sh.write_blank(i, c, None, fmts["text"])
                    elif typ in ("qty", "money", "int") and isinstance(v, (int, float)):
                        sh.write_number(i, c, v, fmts[typ])
                    elif typ in ("date", "datetime") and hasattr(v, "year"):
                        sh.write_datetime(i, c, v, fmts[typ])
                        widths[c] = max(widths[c], 17)
                    else:
                        s = str(safe_cell(str(v)))
                        sh.write_string(i, c, s, fmts["text"])
                        widths[c] = max(widths[c], min(len(s) + 2, 60))
            for c, w in enumerate(widths):
                sh.set_column(c, c, w)
            sh.freeze_panes(1, 0)
            if cols:
                sh.autofilter(0, 0, max(len(rows), 1), len(cols) - 1)
            sh.write(len(rows) + 2, 0, FOOTER)
        wb.close()
        return buf.getvalue()

    @api.model
    def backup_filename(self):
        return "iltizamsmart-backup-%s.xlsx" % riyadh_today()

    # --------------------------------------------------- one-off compression
    @api.model
    def shrink_stored_files(self, limit=300):
        """Compress large photos and issue-book scans uploaded before compression existed."""
        if not self.env.user.has_group("alwabrn_warehouse.group_alw_admin"):
            raise AccessError(_("هذا الإجراء لمدير النظام فقط."))
        Doc = self.env["alwabrn.source.document"].sudo()
        book_docs = self.env["alwabrn.issue.book"].sudo().search([]).document_ids
        done = saved = 0
        candidates = Doc.search([("file_size", ">", media.IMAGE_SHRINK_FROM),
                                 ("mimetype", "in", ("image/jpeg", "image/png", "image/webp", "image/heic",
                                                     "image/heif", "application/pdf"))], order="file_size desc")
        for doc in candidates[:limit]:
            raw = doc._raw()
            if doc.mimetype == "application/pdf":
                if doc not in book_docs or len(raw) <= media.PDF_SHRINK_FROM:
                    continue  # other PDFs keep their text layer for OCR
                small, mime = media.shrink_pdf(raw), "application/pdf"
            else:
                small, mime = media.shrink_image(raw), "image/jpeg"
            if not small:
                continue
            doc.write({"datas": base64.b64encode(small), "mimetype": mime, "file_size": len(small),
                       "original_size": doc.original_size or len(raw)})
            done += 1
            saved += len(raw) - len(small)
        _logger.info("alwabrn: compressed %s stored files, saved %.1f MB", done, saved / 1048576.0)
        return {"files": done, "saved_mb": round(saved / 1048576.0, 1)}


class AlwabrnBackupWizard(models.TransientModel):
    _name = "alwabrn.backup.wizard"
    _description = "النسخ الاحتياطي ومساحة قاعدة البيانات"

    storage_text = fields.Char("المساحة المستخدمة", compute="_compute_storage")
    storage_pct = fields.Float("النسبة المستخدمة %", compute="_compute_storage")
    files_text = fields.Char("الملفات والصور المحفوظة", compute="_compute_storage")
    remote_configured = fields.Boolean(compute="_compute_storage")
    remote_line_ids = fields.One2many("alwabrn.backup.wizard.line", "wizard_id", "النسخ المحفوظة على الخادم الاحتياطي")
    message = fields.Text("النتيجة", readonly=True)
    file = fields.Binary("الملف", attachment=False, readonly=True)
    filename = fields.Char()

    def _compute_storage(self):
        info = self.env["alwabrn.maintenance"].storage_info()
        for w in self:
            w.storage_text = info["display"]
            w.storage_pct = info["pct"]
            w.files_text = "%s ملف — %s م.ب" % (info["files_count"], info["files_mb"])
            w.remote_configured = bool(backup_key())

    def _download(self, data, name):
        self.write({"file": base64.b64encode(data), "filename": name})
        return {"type": "ir.actions.act_url", "target": "self",
                "url": "/web/content?model=%s&id=%s&field=file&filename_field=filename&download=true"
                       % (self._name, self.id)}

    def action_download_now(self):
        self.ensure_one()
        M = self.env["alwabrn.maintenance"]
        return self._download(M.build_backup_xlsx(), M.backup_filename())

    def _remote(self, params):
        import requests
        url = self.env["ir.config_parameter"].sudo().get_param("alwabrn.backup_url") or BACKUP_URL_DEFAULT
        if not backup_key():
            raise AccessError(_("النسخ الاحتياطي اليومي غير مفعّل على الخادم بعد (ALWABRN_BACKUP_KEY)."))
        res = requests.get(url, params=params, headers={"X-Backup-Key": backup_key()}, timeout=20)
        if res.status_code != 200:
            raise AccessError(_("تعذر الوصول إلى النسخ المحفوظة (رمز %s).") % res.status_code)
        return res

    def action_load_remote(self):
        self.ensure_one()
        items = self._remote({"list": "1"}).json().get("items", [])
        self.remote_line_ids = [(5, 0, 0)] + [(0, 0, {
            "name": i.get("name"), "size_kb": int((i.get("size") or 0) / 1024),
            "uploaded": (i.get("uploadedAt") or "")[:16].replace("T", " ")}) for i in items]
        self.message = "عدد النسخ المحفوظة: %s" % len(items)
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new"}

    def action_shrink(self):
        self.ensure_one()
        res = self.env["alwabrn.maintenance"].shrink_stored_files()
        self.message = "تم ضغط %s ملف ووفّر حوالي %s م.ب. المساحة المحررة تُستخدم للملفات الجديدة." % (
            res["files"], res["saved_mb"])
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id,
                "view_mode": "form", "target": "new"}


class AlwabrnBackupWizardLine(models.TransientModel):
    _name = "alwabrn.backup.wizard.line"
    _description = "نسخة احتياطية محفوظة"
    _order = "name desc"

    wizard_id = fields.Many2one("alwabrn.backup.wizard", required=True, ondelete="cascade")
    name = fields.Char("الملف", readonly=True)
    size_kb = fields.Integer("الحجم (ك.ب)", readonly=True)
    uploaded = fields.Char("وقت الحفظ (UTC)", readonly=True)

    def action_download(self):
        self.ensure_one()
        res = self.wizard_id._remote({"file": self.name})
        return self.wizard_id._download(res.content, self.name)
