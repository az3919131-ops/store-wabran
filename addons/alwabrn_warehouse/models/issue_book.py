"""Daily material-issue book (دفتر خروج المواد اليومي).

Every working day the storekeeper photographs / scans the paper "MATERIAL ISSUE
FORM" pages. Each upload is filed under the day's book, split into one record
per page with its image kept permanently, and every page is reviewed against
its image before it becomes a *draft* issue movement (issue_site) linked to the
work order. Nothing is posted automatically: the movement still follows the
normal approval workflow, and lines that are unclear, unknown or have no
quantity block the page until a person fixes them.
"""
import base64
import datetime
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile

import pytz

from odoo import api, fields, models
from odoo.exceptions import UserError

from .common import riyadh_today

_logger = logging.getLogger(__name__)

RIYADH = pytz.timezone("Asia/Riyadh")
PAGE_STATES = [("review", "بانتظار المراجعة"), ("done", "أُنشئت حركة الخروج"), ("skipped", "مستبعدة")]
BOOK_STATES = [("empty", "لم يُرفع بعد"), ("review", "بانتظار المراجعة"), ("done", "مكتمل")]
METER_WORDS = ("m", "mtr", "mt", "meter", "metre", "م", "متر")
KM_WORDS = ("km", "كم")


def parse_qty(raw):
    """'47m' -> (47.0, 'm'); '2' -> (2.0, None); '207+111=318m' -> (318.0, 'm')."""
    text = (raw or "").strip().lower().replace(",", ".")
    if not text:
        return 0.0, None
    if "=" in text:
        text = text.split("=")[-1].strip()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([a-z؀-ۿ]*)", text)
    if not m:
        return 0.0, None
    unit = m.group(2) or None
    if unit in METER_WORDS:
        unit = "m"
    elif unit in KM_WORDS:
        unit = "km"
    elif unit:
        unit = "?"
    return float(m.group(1)), unit


def normalize_code(raw):
    """Issue forms often omit the leading '90' of the 9-digit SEC code."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 7:
        return "90" + digits
    return digits


def split_to_images(raw, mimetype):
    """Return a list of JPEG bytes, one per page (PDF) or the image itself."""
    if mimetype == "application/pdf":
        if not shutil.which("pdftoppm"):
            raise UserError("أداة تقسيم ملفات PDF غير مثبتة على الخادم (poppler-utils).")
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "book.pdf")
            with open(src, "wb") as f:
                f.write(raw)
            subprocess.run(["pdftoppm", "-jpeg", "-jpegopt", "quality=72", "-r", "110", src,
                            os.path.join(tmp, "p")], check=True, capture_output=True, timeout=600)
            names = sorted((n for n in os.listdir(tmp) if n.endswith(".jpg")),
                           key=lambda n: int(re.sub(r"\D", "", n) or 0))
            out = []
            for n in names:
                with open(os.path.join(tmp, n), "rb") as f:
                    out.append(f.read())
            return out
    if (mimetype or "").startswith("image/"):
        from PIL import Image, ImageOps
        if "hei" in mimetype:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
        if max(img.size) > 2000:  # phone photos: keep them readable but light
            ratio = 2000 / max(img.size)
            img = img.resize((int(img.width * ratio), int(img.height * ratio)))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=75)
        return [buf.getvalue()]
    raise UserError("يُقبل ملف PDF أو صورة فقط لدفتر الخروج.")


class AlwabrnIssueBook(models.Model):
    _name = "alwabrn.issue.book"
    _description = "دفتر خروج المواد اليومي"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "date desc"
    _rec_name = "name"

    name = fields.Char("الدفتر", compute="_compute_name", store=True)
    date = fields.Date("اليوم", required=True, index=True, default=lambda s: riyadh_today())
    page_ids = fields.One2many("alwabrn.issue.book.page", "book_id", "الصفحات")
    document_ids = fields.Many2many("alwabrn.source.document", string="الملفات المرفوعة", readonly=True)
    page_count = fields.Integer("عدد الصفحات", compute="_compute_counts", store=True)
    review_count = fields.Integer("بانتظار المراجعة", compute="_compute_counts", store=True)
    done_count = fields.Integer("أُنشئت حركاتها", compute="_compute_counts", store=True)
    tx_count = fields.Integer("حركات الخروج", compute="_compute_counts", store=True)
    state = fields.Selection(BOOK_STATES, "الحالة", compute="_compute_counts", store=True, index=True)
    reminder_sent = fields.Boolean("أُرسل تذكير", readonly=True, copy=False)
    note = fields.Text("ملاحظات")
    company_id = fields.Many2one("res.company", default=lambda s: s.env.company, required=True)

    _date_company_uniq = models.Constraint("unique(date, company_id)", "يوجد دفتر خروج لهذا اليوم بالفعل.")

    @api.depends("date")
    def _compute_name(self):
        for b in self:
            b.name = "دفتر خروج المواد %s" % (b.date.strftime("%Y-%m-%d") if b.date else "")

    @api.depends("page_ids.state", "page_ids.transaction_id")
    def _compute_counts(self):
        for b in self:
            pages = b.page_ids
            b.page_count = len(pages)
            b.review_count = len(pages.filtered(lambda p: p.state == "review"))
            b.done_count = len(pages.filtered(lambda p: p.state == "done"))
            b.tx_count = len(pages.mapped("transaction_id"))
            b.state = "empty" if not pages else ("review" if b.review_count else "done")

    @api.model
    def get_or_create(self, date):
        date = fields.Date.to_date(date)
        return self.search([("date", "=", date), ("company_id", "=", self.env.company.id)], limit=1) \
            or self.create({"date": date})

    # ------------------------------------------------------------ upload
    def add_file(self, raw, filename, mimetype=None, channel=None):
        """Archive the uploaded file and create one page per image."""
        self.ensure_one()
        Doc = self.env["alwabrn.source.document"]
        mimetype = mimetype or ("application/pdf" if (filename or "").lower().endswith(".pdf") else "image/jpeg")
        channel = channel or ("pdf" if mimetype == "application/pdf" else "image")
        # pages are archived as images below, so the scanned original can be stored compressed
        doc = Doc.with_context(alw_shrink_pdf=True).create({
            "name": filename or "issue-book", "datas": base64.b64encode(raw), "channel": channel})
        if doc.duplicate_of_id:
            raise UserError("هذا الملف رُفع من قبل (%s). لم تُضف صفحات مكررة." % doc.duplicate_of_id.name)
        images = split_to_images(raw, doc.mimetype or mimetype)
        start = len(self.page_ids)
        Page = self.env["alwabrn.issue.book.page"]
        pages = Page.browse()
        for idx, img in enumerate(images, start=1):
            pages |= Page.create({
                "book_id": self.id, "sequence": start + idx, "document_id": doc.id,
                "image": base64.b64encode(img), "image_name": "%s-p%02d.jpg" % (self.date, start + idx),
                "form_date": self.date, "source": "manual",
            })
        self.document_ids = [(4, doc.id)]
        pages._auto_read()
        self.message_post(body="رُفع الملف «%s»: %s صفحة." % (doc.name, len(images)))
        return pages

    def action_upload(self):
        return {"type": "ir.actions.act_window", "name": "رفع صفحات دفتر الخروج",
                "res_model": "alwabrn.issue.book.upload.wizard", "view_mode": "form", "target": "new",
                "context": {"default_date": (self[:1].date or riyadh_today())}}

    def action_open_pages(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": self.name, "res_model": "alwabrn.issue.book.page",
                "view_mode": "kanban,list,form", "domain": [("book_id", "=", self.id)],
                "context": {"default_book_id": self.id}}

    def action_start_review(self):
        """Open the first page waiting for review in full screen."""
        self.ensure_one()
        page = self.page_ids.filtered(lambda p: p.state == "review")[:1] or self.page_ids[:1]
        if not page:
            raise UserError("لا توجد صفحات في هذا الدفتر بعد. ارفع صفحات اليوم أولًا.")
        return page.action_open_form()

    def action_open_transactions(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "name": "حركات الخروج — %s" % self.name,
                "res_model": "alwabrn.transaction", "view_mode": "list,form",
                "domain": [("id", "in", self.page_ids.mapped("transaction_id").ids)]}

    def action_create_all(self):
        """Create draft movements for every page already checked against its image."""
        done, errors = 0, []
        for page in self.mapped("page_ids").filtered(lambda p: p.state == "review" and p.checked):
            try:
                with self.env.cr.savepoint():
                    page.action_create_transaction()
                    done += 1
            except UserError as e:
                errors.append("صفحة %s (نموذج %s): %s" % (page.sequence, page.form_no or "-", e.args[0]))
        msg = "أُنشئت %s حركة خروج (مسودات للاعتماد)." % done
        if errors:
            msg += "\nصفحات تحتاج تصحيح:\n" + "\n".join(errors[:20])
        if not done and not errors:
            msg = "لا توجد صفحات مطابَقة جاهزة. افتح كل صفحة وقارنها بالصورة ثم ضع علامة «تمت المطابقة»."
        return {"type": "ir.actions.client", "tag": "display_notification",
                "params": {"title": "دفتر الخروج", "message": msg, "sticky": bool(errors),
                           "type": "warning" if errors else "success",
                           "next": {"type": "ir.actions.client", "tag": "soft_reload"}}}

    # ------------------------------------------------------------ daily
    @api.model
    def cron_daily(self):
        """Open today's book every day and remind the warehouse if nothing was uploaded."""
        today = riyadh_today()
        book = self.get_or_create(today)
        now_riyadh = datetime.datetime.now(RIYADH)
        if today.weekday() == 4:  # Friday: no reminder
            return book
        if now_riyadh.hour >= 16 and not book.page_ids and not book.reminder_sent:
            users = self.env.ref("alwabrn_warehouse.group_alw_employee").all_user_ids.filtered(
                lambda u: u.active and not u.share)
            for user in users[:20]:
                book.activity_schedule(
                    "mail.mail_activity_data_todo", date_deadline=today, user_id=user.id,
                    summary="ارفع صفحات دفتر خروج المواد لليوم",
                    note="لم تُرفع صور دفتر خروج المواد ليوم %s بعد." % today)
            book.reminder_sent = True
        return book


class AlwabrnIssueBookPage(models.Model):
    _name = "alwabrn.issue.book.page"
    _description = "صفحة دفتر خروج المواد"
    _inherit = ["mail.thread"]
    _order = "book_id desc, sequence, id"

    book_id = fields.Many2one("alwabrn.issue.book", "الدفتر", required=True, ondelete="cascade", index=True)
    book_date = fields.Date(related="book_id.date", store=True, string="يوم الدفتر")
    sequence = fields.Integer("رقم الصفحة", default=1)
    image = fields.Binary("صورة الصفحة", attachment=True)
    image_name = fields.Char()
    document_id = fields.Many2one("alwabrn.source.document", "الملف الأصلي", readonly=True, ondelete="set null")
    source = fields.Selection([("manual", "إدخال من الصورة"), ("ai", "قراءة آلية"),
                               ("transcribed", "نسخة رقمية مُعدة مسبقًا")], "مصدر البيانات",
                              default="manual", readonly=True)
    form_no = fields.Char("رقم النموذج", tracking=True, index=True)
    form_date = fields.Date("تاريخ النموذج", tracking=True)
    wo_number = fields.Char("رقم أمر العمل", tracking=True, index=True)
    wo_number2 = fields.Char("أمر عمل ثانٍ مكتوب بالصفحة")
    wo_uncertain = fields.Boolean("رقم أمر العمل غير واضح")
    job_text = fields.Char("نص الموقع/العمل كما كُتب")
    work_order_id = fields.Many2one("alwabrn.work.order", "أمر العمل", compute="_compute_work_order",
                                    store=True, readonly=False, index=True)
    site_id = fields.Many2one("alwabrn.site", "الموقع (عند عدم وجود أمر عمل)")
    issued_by = fields.Char("صُرف بواسطة")
    issued_badge = fields.Char("رقمه الوظيفي")
    approved_by = fields.Char("اعتمد بواسطة")
    received_by = fields.Char("استلم بواسطة")
    received_badge = fields.Char("رقم المستلم")
    line_ids = fields.One2many("alwabrn.issue.book.line", "page_id", "المواد", copy=True)
    line_count = fields.Integer("عدد المواد", compute="_compute_status")
    problem_count = fields.Integer("بنود تحتاج تصحيح", compute="_compute_status")
    checked = fields.Boolean("تمت مطابقة البيانات مع الصورة", tracking=True)
    state = fields.Selection(PAGE_STATES, "الحالة", default="review", required=True, tracking=True, index=True)
    transaction_id = fields.Many2one("alwabrn.transaction", "حركة الخروج", readonly=True, copy=False)
    duplicate_page_id = fields.Many2one("alwabrn.issue.book.page", "نفس رقم النموذج في صفحة أخرى",
                                        compute="_compute_duplicate")
    note = fields.Text("ملاحظات")

    @api.depends("wo_number")
    def _compute_work_order(self):
        WO = self.env["alwabrn.work.order"]
        for p in self:
            num = re.sub(r"\D", "", p.wo_number or "")
            p.work_order_id = WO.search([("name", "=", num)], limit=1) if num else False

    @api.depends("line_ids.status")
    def _compute_status(self):
        for p in self:
            p.line_count = len(p.line_ids)
            p.problem_count = len(p.line_ids.filtered(lambda l: l.status != "ok"))

    @api.depends("form_no")
    def _compute_duplicate(self):
        for p in self:
            dup = False
            if p.form_no and p.id:
                dup = self.search([("form_no", "=", p.form_no), ("id", "!=", p.id),
                                   ("state", "!=", "skipped")], limit=1)
            p.duplicate_page_id = dup

    def _check_editable(self):
        if self.filtered(lambda p: p.state == "done"):
            raise UserError("أُنشئت حركة خروج لهذه الصفحة؛ عدّل الحركة نفسها أو اعكسها.")

    # ------------------------------------------------------------ actions
    def action_create_transaction(self):
        self.ensure_one()
        self._check_editable()
        if self.state == "skipped":
            raise UserError("الصفحة مستبعدة.")
        if not self.checked:
            raise UserError("قارن بيانات الصفحة بالصورة أولًا ثم ضع علامة «تمت مطابقة البيانات مع الصورة».")
        if not self.form_date:
            raise UserError("أدخل تاريخ النموذج.")
        if not self.line_ids:
            raise UserError("لا توجد مواد في الصفحة.")
        bad = self.line_ids.filtered(lambda l: l.status != "ok")
        if bad:
            raise UserError("بنود تحتاج تصحيح: %s" % "، ".join(
                "%s (%s)" % (l.code_raw or "-", dict(l._fields["status"].selection)[l.status]) for l in bad[:8]))
        if self.wo_uncertain:
            raise UserError("رقم أمر العمل معلّم «غير واضح». صححه ثم أزل العلامة.")
        if self.duplicate_page_id and self.duplicate_page_id.state == "done":
            raise UserError("رقم النموذج %s أُنشئت له حركة من صفحة أخرى (%s)." % (
                self.form_no, self.duplicate_page_id.book_id.name))
        wo = self.work_order_id
        num = re.sub(r"\D", "", self.wo_number or "")
        if not wo and num:
            if len(num) < 9:
                raise UserError("رقم أمر العمل «%s» غير مكتمل." % self.wo_number)
            wo = self.env["alwabrn.work.order"].create({"name": num, "source": "manual"})
            self.work_order_id = wo
        site = wo._ensure_site() if wo else self.site_id
        if not site:
            raise UserError("حدد أمر العمل، أو الموقع إذا كانت الصفحة صيانة بدون رقم أمر.")
        # 09:00 Riyadh on the form date
        when = RIYADH.localize(datetime.datetime.combine(self.form_date, datetime.time(9, 0))) \
            .astimezone(pytz.utc).replace(tzinfo=None)
        doc = self.env["alwabrn.source.document"].create({
            "name": self.image_name or "issue-form-%s.jpg" % (self.form_no or self.id),
            "datas": self.image, "channel": "image"}) if self.image else self.env["alwabrn.source.document"]
        vals = {
            "tx_type": "issue_site", "date": when, "site_id": site.id,
            "document_ref": "نموذج صرف %s" % (self.form_no or "-"),
            "note": "من دفتر خروج المواد %s — صفحة %s. المستلم: %s %s" % (
                self.book_id.date, self.sequence, self.received_by or "-", self.received_badge or ""),
            "line_ids": [(0, 0, {"product_id": l.product_id.id, "quantity": l.quantity,
                                 "uom_id": l.uom_id.id, "note": "كما كُتب: %s %s" % (l.code_raw, l.qty_raw)})
                         for l in self.line_ids],
            "source_document_ids": [(6, 0, (doc | self.document_id).ids)],
        }
        if wo:
            vals["work_order_id"] = wo.id
            vals["work_order"] = wo.name
        tx = self.env["alwabrn.transaction"].create(vals)
        self.write({"transaction_id": tx.id, "state": "done"})
        self.env["alwabrn.approval"].log(tx, "import", note="من صفحة دفتر الخروج %s" % self.display_name)
        return {"type": "ir.actions.act_window", "res_model": "alwabrn.transaction", "res_id": tx.id,
                "view_mode": "form", "name": tx.name}

    def action_open_form(self):
        self.ensure_one()
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": self.id, "view_mode": "form",
                "views": [(self.env.ref("alwabrn_warehouse.view_issue_page_form").id, "form")],
                "target": "current", "name": self.display_name}

    def action_skip(self):
        self._check_editable()
        self.write({"state": "skipped"})

    def action_reopen(self):
        self.filtered(lambda p: p.state == "skipped").write({"state": "review"})

    def action_rotate(self):
        from PIL import Image
        for p in self.filtered("image"):
            p._check_editable()
            img = Image.open(io.BytesIO(base64.b64decode(p.image))).rotate(-90, expand=True)
            buf = io.BytesIO()
            img.convert("RGB").save(buf, format="JPEG", quality=80)
            p.image = base64.b64encode(buf.getvalue())

    def action_next_page(self):
        self.ensure_one()
        nxt = self.search([("state", "=", "review"), "|", ("book_id.date", ">", self.book_id.date),
                           "&", ("book_id", "=", self.book_id.id), ("sequence", ">", self.sequence)],
                          order="book_date, sequence", limit=1)
        if not nxt:
            return {"type": "ir.actions.client", "tag": "display_notification",
                    "params": {"message": "لا توجد صفحات أخرى بانتظار المراجعة.", "type": "success"}}
        return nxt.action_open_form()

    @api.depends("book_id", "sequence", "form_no")
    def _compute_display_name(self):
        for p in self:
            p.display_name = "%s — صفحة %s%s" % (p.book_id.date or "", p.sequence,
                                                (" — نموذج %s" % p.form_no) if p.form_no else "")

    # ------------------------------------------------------------ AI reading
    def _auto_read(self):
        """Optional: read handwritten pages with the AI vision provider when the admin
        configured it. Results stay in review; uncertain values are flagged."""
        Ocr = self.env["alwabrn.ocr.extraction"]
        if Ocr.provider_code() != "anthropic":
            return
        key = self.env["alwabrn.integration.account"].sudo().get_secret("ai", "api_key")
        if not key:
            return
        for page in self.filtered("image"):
            try:
                data = page._ai_read(key)
                page._apply_read(data, source="ai")
            except Exception as e:  # never block the upload on the reader
                _logger.warning("AI read failed for page %s: %s", page.id, e)
                page.note = (page.note or "") + "\nتعذرت القراءة الآلية: %s" % e

    def _ai_read(self, key):
        import requests
        model = self.env["ir.config_parameter"].sudo().get_param("alwabrn.ai_model", "claude-sonnet-5-5")
        prompt = (
            "This is a handwritten 'MATERIAL ISSUE FORM'. Return ONLY JSON: {\"form_no\":str, \"date\":\"YYYY-MM-DD\", "
            "\"wo\":str, \"wo2\":str, \"job\":str, \"issued_by\":str, \"issued_badge\":str, \"received_by\":str, "
            "\"received_badge\":str, \"lines\":[[material_no, qty_as_written, uncertain_bool]]}. Dates are D/M/YY. "
            "Copy digits exactly as written; skip crossed-out rows; if a digit is unclear set uncertain true. "
            "Never invent values.")
        resp = requests.post(
            "https://api.anthropic.com/v1/messages", timeout=120,
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": 2000, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": self.image.decode() if isinstance(self.image, bytes) else self.image}},
                {"type": "text", "text": prompt}]}]})
        resp.raise_for_status()
        text = "".join(b.get("text", "") for b in resp.json().get("content", []))
        return json.loads(text[text.find("{"): text.rfind("}") + 1])

    def _apply_read(self, data, source="transcribed"):
        """Fill a page from extracted/transcribed data. Everything stays in review."""
        self.ensure_one()
        date = data.get("date")
        vals = {
            "form_no": data.get("form") or data.get("form_no") or False,
            "wo_number": data.get("wo") or False, "wo_number2": data.get("wo2") or False,
            "wo_uncertain": bool(data.get("wo_uncertain")), "job_text": data.get("job") or False,
            "issued_by": data.get("issued") or data.get("issued_by") or False,
            "issued_badge": data.get("ib") or data.get("issued_badge") or False,
            "received_by": data.get("received") or data.get("received_by") or False,
            "received_badge": data.get("rb") or data.get("received_badge") or False,
            "approved_by": data.get("approved") or False, "source": source,
            "note": data.get("note") or False,
            "line_ids": [(5, 0, 0)] + [(0, 0, {
                "sequence": i, "code_raw": l[0], "qty_raw": l[1] if len(l) > 1 else "",
                "uncertain": len(l) > 2 and bool(l[2]) and l[2] not in ("", "0", 0, False),
            }) for i, l in enumerate(data.get("lines") or [], start=1)],
        }
        if date:
            vals["form_date"] = fields.Date.to_date(date)
        self.write(vals)


class AlwabrnIssueBookLine(models.Model):
    _name = "alwabrn.issue.book.line"
    _description = "بند في صفحة دفتر الخروج"
    _order = "page_id, sequence, id"

    page_id = fields.Many2one("alwabrn.issue.book.page", required=True, ondelete="cascade", index=True)
    sequence = fields.Integer(default=10)
    code_raw = fields.Char("الكود كما كُتب")
    product_id = fields.Many2one("product.product", "المادة", compute="_compute_product", store=True,
                                 readonly=False, domain=[("alw_is_material", "=", True)])
    sec_code = fields.Char(related="product_id.alw_sec_code", string="كود SEC")
    qty_raw = fields.Char("الكمية كما كُتبت")
    quantity = fields.Float("الكمية", compute="_compute_qty", store=True, readonly=False, digits="Product Unit")
    uom_id = fields.Many2one("uom.uom", "الوحدة", compute="_compute_qty", store=True, readonly=False)
    product_uom_id = fields.Many2one(related="product_id.uom_id", string="وحدة المادة")
    uncertain = fields.Boolean("غير واضح", help="علّم البند إذا لم تكن متأكدًا من الرقم؛ لا يُنشأ له حركة حتى يُصحح.")
    status = fields.Selection([("ok", "سليم"), ("unknown", "كود غير موجود بالكتالوج"),
                               ("uncertain", "غير واضح — راجع الصورة"), ("no_qty", "بدون كمية"),
                               ("bad_uom", "وحدة غير متوافقة")], "التحقق", compute="_compute_status", store=True)

    @api.depends("code_raw")
    def _compute_product(self):
        Tmpl = self.env["product.template"]
        for l in self:
            code = normalize_code(l.code_raw)
            l.product_id = Tmpl.alw_find_by_sec(code) if code else False

    @api.depends("qty_raw", "product_id")
    def _compute_qty(self):
        meter = self.env.ref("uom.product_uom_meter", raise_if_not_found=False)
        km = self.env.ref("uom.product_uom_km", raise_if_not_found=False)
        for l in self:
            qty, unit = parse_qty(l.qty_raw)
            l.quantity = qty
            uom = l.product_id.uom_id
            if unit == "m" and meter:
                uom = meter
            elif unit == "km" and km:
                uom = km
            l.uom_id = uom

    @api.depends("product_id", "quantity", "uom_id", "uncertain")
    def _compute_status(self):
        for l in self:
            if not l.product_id:
                l.status = "unknown"
            elif l.uncertain:
                l.status = "uncertain"
            elif l.quantity <= 0:
                l.status = "no_qty"
            elif l.uom_id and l.product_id.uom_id and not l.uom_id._has_common_reference(l.product_id.uom_id):
                l.status = "bad_uom"
            else:
                l.status = "ok"


class AlwabrnIssueBookUploadWizard(models.TransientModel):
    _name = "alwabrn.issue.book.upload.wizard"
    _description = "رفع صفحات دفتر خروج المواد"

    date = fields.Date("يوم الدفتر", required=True, default=lambda s: riyadh_today())
    attachment_ids = fields.Many2many("ir.attachment", string="ملفات PDF أو صور (عدة ملفات)")
    camera_image = fields.Binary("تصوير بكاميرا الجوال")
    camera_name = fields.Char()

    def action_upload(self):
        self.ensure_one()
        if not self.attachment_ids and not self.camera_image:
            raise UserError("اختر ملف PDF أو صورة، أو صوّر الصفحة بالكاميرا.")
        book = self.env["alwabrn.issue.book"].get_or_create(self.date)
        total = 0
        for att in self.attachment_ids:
            total += len(book.add_file(base64.b64decode(att.datas), att.name, att.mimetype))
        if self.camera_image:
            total += len(book.add_file(base64.b64decode(self.camera_image), self.camera_name or "camera.jpg",
                                       None, channel="camera"))
        self.attachment_ids.unlink()
        return {"type": "ir.actions.act_window", "res_model": "alwabrn.issue.book", "res_id": book.id,
                "view_mode": "form", "name": book.name}
