# -*- coding: utf-8 -*-
"""Organized DoniaLink App cards for the POS alerts (Telegram keeps its own text messages):
- the session closing: key figures, payments, cash drawer, every movement of the session in time order
  (expenses, deposits, discounts, cancelled and edited orders), the discount table, top products, the reports;
- a cancelled order, an edited open order.
The HTML uses only tags and classes the app styles (.dl-rep*), nothing the message sanitizer removes."""
import logging
import os
import re
import subprocess
import tempfile
from html import escape

from odoo import fields, models
from odoo.tools.misc import find_in_path
from odoo.tools.pdf import merge_pdf

_logger = logging.getLogger(__name__)

# emoji are not in the PDF fonts: removed from the printed report
_EMOJI = re.compile('[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u23E9-\u23FA]')

PDF_CSS = """
body { font-family: 'DejaVu Sans', sans-serif; color: #1d2433; font-size: 12.5px; margin: 0; }
.head { border-bottom: 3px solid #1f3a68; padding-bottom: 8px; margin-bottom: 10px; }
.head img { height: 46px; float: left; }
.head h1 { margin: 0; font-size: 20px; color: #1f3a68; }
.head .sub { color: #5b6475; font-size: 12px; margin-top: 3px; }
.dl-rep-lead { font-weight: bold; font-size: 14px; margin: 6px 0; }
.dl-rep-meta span { display: inline-block; border: 1px solid #c9ced8; border-radius: 10px; padding: 1px 8px; margin: 0 0 4px 4px; font-size: 11.5px; }
.dl-rep-kpis { margin: 6px 0; }
.dl-rep-kpi { display: inline-block; width: 31%; margin: 0 0 6px 1.5%; background: #f0f3f8; border-radius: 6px; padding: 6px 8px; box-sizing: border-box; vertical-align: top; }
.dl-rep-kpi small { display: block; color: #5b6475; font-size: 11px; }
.dl-rep-kpi b { font-size: 14px; }
.neg, .dl-rep-kpi.neg b { color: #b42318; }
.pos, .dl-rep-kpi.pos b { color: #18794e; }
.dl-rep-h { font-size: 14.5px; color: #1f3a68; margin: 14px 0 4px; border-bottom: 1px solid #dfe3ea; padding-bottom: 3px; page-break-after: avoid; }
table { width: 100%; border-collapse: collapse; margin: 2px 0 6px; }
tr { page-break-inside: avoid; }
th { background: #1f3a68; color: #fff; font-size: 12px; text-align: right; padding: 5px 6px; }
td { border-bottom: 1px solid #e3e7ee; padding: 4px 6px; vertical-align: top; text-align: right; }
tbody tr:nth-child(even) td { background: #f7f8fb; }
tfoot td { font-weight: bold; border-top: 2px solid #1f3a68; border-bottom: 0; background: #e9edf5; }
.num { text-align: left; white-space: nowrap; direction: ltr; }
small { color: #5b6475; font-size: 10.5px; }
.dl-rep-note { background: #fff4dc; border-radius: 4px; padding: 2px 6px; display: inline-block; margin: 2px 0; }
.dl-rep-foot { color: #5b6475; margin-top: 10px; }
"""


def esc(value):
    return escape(str(value if value not in (None, False) else ''), quote=True)


def table(head, rows, foot=None):
    """head: [label | (label, css)], rows: [[cell | (cell, css)]] -- cells already escaped HTML."""
    def cell(tag, value):
        if isinstance(value, tuple):
            return f'<{tag} class="{value[1]}">{value[0]}</{tag}>'
        return f'<{tag}>{value}</{tag}>'
    out = ['<div class="dl-rep-scroll"><table class="dl-rep-table">']
    if head:
        out.append('<thead><tr>' + ''.join(cell('th', h) for h in head) + '</tr></thead>')
    out.append('<tbody>' + ''.join('<tr>' + ''.join(cell('td', c) for c in row) + '</tr>' for row in rows) + '</tbody>')
    if foot:
        out.append('<tfoot><tr>' + ''.join(cell('td', c) for c in foot) + '</tr></tfoot>')
    out.append('</table></div>')
    return ''.join(out)


def section(title, content):
    return f'<h4 class="dl-rep-h">{esc(title)}</h4>{content}' if content else ''


def kpis(items):
    """[(label, value, tone)] tone: '' | 'neg' | 'pos'."""
    return '<div class="dl-rep-kpis">' + ''.join(
        f'<div class="dl-rep-kpi {tone}"><small>{esc(label)}</small><b>{esc(value)}</b></div>'
        for label, value, tone in items) + '</div>'


def chips(items):
    return '<p class="dl-rep-meta">' + ''.join(f'<span>{esc(i)}</span>' for i in items if i) + '</p>'


def card(lead, *parts):
    return f'<div class="dl-rep"><p class="dl-rep-lead">{esc(lead)}</p>' + ''.join(p for p in parts if p) + '</div>'


def signed(money, amount):
    return (esc(('+' if amount > 0 else '−') + money(abs(amount))), 'num ' + ('pos' if amount > 0 else 'neg'))


class PosSession(models.Model):
    _inherit = 'pos.session'

    def _dl_hour(self, value):
        return fields.Datetime.context_timestamp(self, value).strftime('%H:%M') if value else '--:--'

    def _dl_app_movements(self, orders, discounts):
        """Every movement of the session, in time order: (datetime, icon, type, details, signed amount).
        Other modules may add theirs (super() + their rows)."""
        rows = []
        prefix = f"{self.name}-"
        for line in self.statement_line_ids:
            label = line.payment_ref or ''
            if not label.startswith(prefix):
                continue   # the lines Odoo adds at closing (cash difference)
            text = label[len(prefix):].split('-', 1)[-1] or label
            rows.append((line.create_date, '💸' if line.amount < 0 else '📥',
                         'مصروف / سحب' if line.amount < 0 else 'إيداع', text, line.amount))
        by_ref = {order._dl_ref(): order for order in orders}
        for e in discounts:
            order = by_ref.get(e['ref'])
            details = ' · '.join(filter(None, [f"#{e['ref']}", e['table'] and f"طاولة {e['table']}", e['employee'],
                                               e['free'] and 'مجاني بالكامل']))
            rows.append((order.date_order if order else self.stop_at, '🏷', 'خصم', details, -e['total']))
        for order in self.order_ids.filtered(lambda o: o.state == 'cancel' and o.lines):
            info = order._dl_cancel_facts()
            details = ' · '.join(filter(None, [f"#{order._dl_ref()}", info['table'] and f"طاولة {info['table']}",
                                               info['by'], info['reason']]))
            rows.append((info['when'], '🚫', 'طلب ملغى', details, -order.amount_total))
        if 'pos.order.edit.log' in self.env:
            for log in self.env['pos.order.edit.log'].sudo().search([('session_id', '=', self.id)], order='date'):
                change = 'حذف' if not log.qty_after else f"{log.qty_before:g} ← {log.qty_after:g}"
                details = ' · '.join(filter(None, [f"#{log.order_id._dl_ref()}", f"{log.product_name}: {change}",
                                                   log.edited_by, log.reason]))
                rows.append((log.date, '✂️', 'تعديل طلب', details, -log.amount))
        return sorted(rows, key=lambda r: r[0] or fields.Datetime.now())

    def _dl_app_cash_entries(self):
        """The cash taken out of / put in the drawer during the session (not the closing difference lines),
        in time order: {when, out, reason, category, cashier, amount (signed)}. With expense_cash_control the
        category and the cashier of each move; "غير مصنّف" when it still has to be classified."""
        prefix = f"{self.name}-"
        moves = {}
        if 'pos.cash.move' in self.env:
            moves = {m.statement_line_id.id: m for m in self.env['pos.cash.move'].sudo().search(
                [('session_id', '=', self.id)])}
        entries = []
        for line in self.statement_line_ids.sorted(lambda l: (l.create_date or l.date, l.id)):
            label = line.payment_ref or ''
            if not label.startswith(prefix):
                continue
            move = moves.get(line.id)
            category = ''
            if move and 'category_id' in move._fields:
                category = move.category_id.name or ('غير مصنّف' if move.state == 'to_classify' else '')
            entries.append({
                'when': line.create_date, 'out': line.amount < 0, 'amount': line.amount,
                'reason': label[len(prefix):].split('-', 1)[-1] or label,
                'category': category, 'cashier': (move.user_id.name if move else '') or line.create_uid.name or '',
            })
        return entries

    def _dl_app_session_card(self, for_pdf=False):
        """(title, html) of the closing report for the app (``for_pdf``: the same, for the PDF report)."""
        self.ensure_one()
        money = self._telegram_money
        currency = self.currency_id or self.company_id.currency_id
        cash_control = self.config_id.cash_control
        orders = self.order_ids.filtered(lambda o: o.state in ['paid', 'done', 'invoiced'])
        sales = sum(orders.mapped('amount_total'))
        count = len(orders)
        discounts = self._compute_discount_entries(orders)
        discount_total = sum(e['total'] for e in discounts)
        moves = self._telegram_cash_moves() if cash_control else []
        cash_out = -sum(a for _label, a in moves if a < 0)
        cash_in = sum(a for _label, a in moves if a > 0)
        difference = (self.cash_register_balance_end_real - self.cash_register_balance_end) if cash_control else 0.0
        no_difference = currency.is_zero(difference)
        # card terminal closing (expense_cash_control, when installed): expected, counted, difference
        has_card = 'card_difference' in self._fields and self.has_card_methods
        card_diff = self.card_difference if has_card else 0.0

        lead = [f"المبيعات {money(sales)}", f"{count} طلب"]
        if discount_total:
            lead.append(f"خصومات {money(discount_total)}")
        if cash_out:
            lead.append(f"مصاريف {money(cash_out)}")
        if cash_control and not no_difference:
            lead.append(f"{'عجز' if difference < 0 else 'زيادة'} {money(abs(difference))}")
        if has_card and not currency.is_zero(card_diff):
            lead.append(f"{'عجز البطاقة' if card_diff < 0 else 'زيادة البطاقة'} {money(abs(card_diff))}")

        tiles = [('المبيعات', money(sales), ''), ('الطلبات', str(count), ''),
                 ('المتوسط', money(sales / count) if count else '—', ''),
                 ('الخصومات', money(discount_total), 'neg' if discount_total else '')]
        if cash_control:
            tiles.append(('المصاريف', money(cash_out), 'neg' if cash_out else ''))
            tiles.append(('فرق الصندوق', 'لا يوجد', 'pos') if no_difference else
                         ('عجز' if difference < 0 else 'زيادة', money(abs(difference)), 'neg' if difference < 0 else 'pos'))
        if has_card:
            tiles.append(('فرق البطاقة', 'لا يوجد', 'pos') if currency.is_zero(card_diff) else
                         ('عجز البطاقة' if card_diff < 0 else 'زيادة البطاقة', money(abs(card_diff)),
                          'neg' if card_diff < 0 else 'pos'))

        payments = {}
        for payment in orders.payment_ids:
            name = payment.payment_method_id.name
            payments[name] = payments.get(name, 0.0) + payment.amount
        payments_html = section('💳 الدفع', table(
            ['الطريقة', ('المبلغ', 'num')],
            [[esc(m), (esc(money(a)), 'num')] for m, a in sorted(payments.items(), key=lambda x: -x[1])],
            foot=['المجموع', (esc(money(sum(payments.values()))), 'num')])) if payments else ''

        drawer_html = ''
        if cash_control:
            rows = [['الافتتاح', (esc(money(self.cash_register_balance_start)), 'num')]]
            if cash_out:
                rows.append(['المصاريف (سحب)', signed(money, -cash_out)])
            if cash_in:
                rows.append(['إيداع', signed(money, cash_in)])
            rows += [['المتوقع', (esc(money(self.cash_register_balance_end)), 'num')],
                     ['المعدود', (esc(money(self.cash_register_balance_end_real)), 'num')]]
            foot = (['✅ لا يوجد فرق', ('0', 'num pos')] if no_difference else
                    ['🔴 عجز' if difference < 0 else '🟢 زيادة', signed(money, difference)])
            drawer_html = section('💵 الصندوق', table(None, rows, foot=foot))
        if has_card:
            foot = (['✅ لا يوجد فرق', ('0', 'num pos')] if currency.is_zero(card_diff) else
                    ['🔴 عجز' if card_diff < 0 else '🟢 زيادة', signed(money, card_diff)])
            drawer_html += section('💳 جهاز البطاقة', table(None, [
                ['المتوقع', (esc(money(self.card_expected_total)), 'num')],
                ['المعدود', (esc(money(self.card_counted_total)), 'num')]], foot=foot))
            if cash_control and not currency.is_zero(card_diff) and not no_difference:
                net = self.total_difference
                note = ' (فرقان باتجاهين معاكسين: ربما طلب نقدي سُجّل بطاقة أو العكس)' if self.differences_offset else ''
                drawer_html += (f'<p class="dl-rep-note">صافي الفرق (الصندوق + البطاقة): '
                                f'{esc(("+" if net > 0 else "−" if net < 0 else "") + money(abs(net)))}{esc(note)}</p>')

        expenses_html = ''
        entries = self._dl_app_cash_entries()
        if entries:
            out_total = -sum(e['amount'] for e in entries if e['out'])
            in_total = sum(e['amount'] for e in entries if not e['out'])
            show_category = any(e['category'] for e in entries)
            rows = []
            for e in entries:
                reason = f"<b>{esc(e['reason'])}</b>" + (f"<br/><small>{esc(e['cashier'])}</small>" if e['cashier'] else '')
                row = [(self._dl_hour(e['when']), 'num'), '💸 سحب' if e['out'] else '📥 إيداع', reason]
                if show_category:
                    row.append(esc(e['category']))
                row.append(signed(money, e['amount']))
                rows.append(row)
            head = [('الوقت', 'num'), 'النوع', 'السبب'] + (['التصنيف'] if show_category else []) + [('المبلغ', 'num')]
            pad = [''] * (len(head) - 2)
            foot_rows = [['المصاريف (سحب)'] + pad + [signed(money, -out_total)]] if out_total else []
            if in_total:
                foot_rows.append(['الإيداعات'] + pad + [signed(money, in_total)])
            expenses_html = section(f'💸 المصاريف والإيداعات ({len(entries)})', table(head, rows))
            totals = [[label, value] for label, *_pad, value in foot_rows]
            if out_total and in_total:
                totals.append(['الصافي', signed(money, in_total - out_total)])
            expenses_html += table(None, totals)
            if show_category:
                by_category = {}
                for e in entries:
                    if e['out']:
                        by_category[e['category'] or 'بدون تصنيف'] = by_category.get(e['category'] or 'بدون تصنيف', 0.0) - e['amount']
                if by_category:
                    expenses_html += section('📂 المصاريف حسب التصنيف', table(
                        ['التصنيف', ('المبلغ', 'num')],
                        [[esc(c), (esc(money(a)), 'num neg')] for c, a in sorted(by_category.items(), key=lambda x: -x[1])]))

        movements = self._dl_app_movements(orders, discounts)
        movements_html = section(f'🧭 حركات الجلسة ({len(movements)})', table(
            [('الوقت', 'num'), 'النوع', 'التفاصيل', ('المبلغ', 'num')],
            [[(self._dl_hour(when), 'num'), esc(f"{icon} {kind}"), esc(text), signed(money, amount)]
             for when, icon, kind, text, amount in movements])) if movements else ''

        discounts_html = ''
        if discounts:
            rows = []
            for e in discounts:
                details = ([f"خصم عام {e['global_pct']:.0f}%"] if e['global'] else []) + [
                    f"{i['qty']:g}× {i['name']} {i['percent']:g}%" for i in e['items']]
                note = e['global_note'] or e['order_note'] or next((i['note'] for i in e['items'] if i['note']), '')
                cell = '<br/>'.join(esc(d) for d in details)
                if note:
                    cell += f'<br/><small class="dl-rep-note">📝 {esc(note)}</small>'
                if e['free']:
                    cell += '<br/><b class="neg">🎁 مجاني بالكامل</b>'
                who = ' · '.join(filter(None, [e['table'] and f"طاولة {e['table']}", e['employee']]))
                order_cell = f"<b>#{esc(e['ref'])}</b>" + (f'<br/><small>{esc(who)}</small>' if who else '')
                if e['before']:
                    cell += f"<br/><small>قبل الخصم {esc(money(e['before']))} · المدفوع {esc(money(e['paid']))}</small>"
                rows.append([order_cell, cell, (esc(money(e['total'])), 'num neg')])
            discounts_html = section(f'🏷 جدول الخصومات ({len(discounts)})', table(
                ['الطلب', 'التفاصيل', ('الخصم', 'num')], rows,
                foot=['المجموع', f"<small>قبل الخصم {esc(money(sum(e['before'] for e in discounts)))}</small>",
                      (esc(money(discount_total)), 'num neg')]))

        top_html = ''
        if self.company_id.telegram_pos_close_top_products and orders:
            product_sales = {}
            for line in orders.lines.filtered('product_id'):
                product_sales[line.product_id.name] = product_sales.get(line.product_id.name, 0) + line.qty
            top = sorted(product_sales.items(), key=lambda x: -x[1])[:self.company_id.telegram_pos_close_top_count or 5]
            top_html = section('🏆 الأكثر مبيعاً', table(
                ['#', 'المنتج', ('الكمية', 'num')],
                [[str(i), esc(name), (f"{qty:,.0f}", 'num')] for i, (name, qty) in enumerate(top, 1)])) if top else ''

        reports = ['📄 تقرير الجلسة الكامل (PDF): كل هذه التفاصيل مع تقرير المبيعات، مرفق في الأسفل',
                   '🔗 الجلسة كاملة في أودو: زر الفتح في الأسفل']
        reports_html = '' if for_pdf else section(
            '📑 التقارير', '<ul class="dl-rep-list">' + ''.join(f'<li>{esc(r)}</li>' for r in reports) + '</ul>')
        state = '✅ تم إغلاق الجلسة' if self.state == 'closed' else f'📊 الحالة: {self.state}'

        html = card(' · '.join(lead),
                    chips([f"🏪 {self.config_id.name}", f"📋 {self.name}", f"👤 {self.user_id.name}",
                           f"🕐 {self._dl_hour(self.start_at)} ← {self._dl_hour(self.stop_at)}"]),
                    kpis(tiles), payments_html, drawer_html, expenses_html, movements_html, discounts_html, top_html,
                    reports_html,
                    f'<p class="dl-rep-foot">{esc(state)}</p>')
        return f"إغلاق الجلسة: {self.config_id.name} — {self.name}", html

    def _dl_app_session_pdf(self, sales_pdf=None):
        """ONE PDF with every detail of the session (the sections of the app card, printed) followed by Odoo's
        sales details pages. None when it can not be made (the message then carries the sales PDF alone)."""
        self.ensure_one()
        wkhtmltopdf = find_in_path('wkhtmltopdf')
        if not wkhtmltopdf:
            return None
        try:
            _title, body = self._dl_app_session_card(for_pdf=True)
            company = self.company_id
            logo = f'<img src="data:image/png;base64,{company.logo.decode()}"/>' if company.logo else ''
            printed = fields.Datetime.context_timestamp(self, fields.Datetime.now()).strftime('%Y-%m-%d %H:%M')
            page = (f'<!doctype html><html dir="rtl" lang="ar"><head><meta charset="utf-8"><style>{PDF_CSS}</style>'
                    f'</head><body><div class="head">{logo}<h1>تقرير إغلاق الجلسة</h1>'
                    f'<div class="sub">{esc(company.name)} · {esc(self.config_id.name)} · {esc(self.name)} · '
                    f'طُبع {esc(printed)}</div></div>{_EMOJI.sub("", body)}</body></html>')
            with tempfile.TemporaryDirectory() as tmp:
                src, out = os.path.join(tmp, 'session.html'), os.path.join(tmp, 'session.pdf')
                with open(src, 'w', encoding='utf-8') as f:
                    f.write(page)
                subprocess.run([wkhtmltopdf, '--quiet', '--encoding', 'utf-8', '--page-size', 'A4',
                                '--margin-top', '12mm', '--margin-bottom', '14mm', '--margin-left', '10mm',
                                '--margin-right', '10mm', '--footer-center', '[page] / [topage]',
                                '--footer-font-size', '8', src, out], check=True, timeout=120)
                with open(out, 'rb') as f:
                    report = f.read()
        except Exception:  # noqa: BLE001
            _logger.exception('DoniaLink App: the PDF report of session %s could not be made', self.name)
            return None
        if sales_pdf:
            try:
                return merge_pdf([report, sales_pdf])
            except Exception:  # noqa: BLE001
                _logger.warning('Session %s: the sales PDF could not be added to the report', self.name)
        return report


class PosOrder(models.Model):
    _inherit = 'pos.order'

    def _dl_ref(self):
        return (self.pos_reference or self.name or '').split('-')[-1]

    def _dl_money(self):
        return self.session_id._telegram_money if self.session_id else (lambda amount: f"{amount:,.2f}")

    def _dl_cancel_facts(self):
        """Plain (not escaped) facts of a cancelled order."""
        self.ensure_one()
        has = lambda name: name in self._fields and self[name]
        return {
            'when': has('cancel_date') or self.write_date or fields.Datetime.now(),
            'by': has('cancel_by') or (self.employee_id.name if has('employee_id') else '') or self.user_id.name,
            'reason': has('cancel_reason') or '',
            'table': str(self.table_id.table_number or '') if has('table_id') else '',
        }

    def _dl_app_cancel_card(self):
        self.ensure_one()
        money = self._dl_money()
        info = self._dl_cancel_facts()
        reason = info['reason'] or 'لم يتم إدخال سبب'
        html = card(
            f"طلب #{self._dl_ref()} · {money(self.amount_total)} · {reason}",
            chips([f"🏪 {self.config_id.name}", info['table'] and f"🪑 طاولة {info['table']}", f"👤 {info['by']}",
                   f"🕐 {fields.Datetime.context_timestamp(self, info['when']).strftime('%H:%M')}"]),
            kpis([('المبلغ', money(self.amount_total), 'neg'), ('المنتجات', str(len(self.lines)), '')]),
            section('🧾 المنتجات', table(
                [('الكمية', 'num'), 'المنتج', ('المبلغ', 'num')],
                [[(f"{line.qty:g}", 'num'), esc(line.full_product_name or line.product_id.name),
                  (esc(money(line.price_subtotal_incl)), 'num')] for line in self.lines],
                foot=['', 'المجموع', (esc(money(self.amount_total)), 'num neg')])),
            section('📝 السبب', f'<p class="dl-rep-note">{esc(reason)}</p>'))
        title = f"🚫 طلب ملغى #{self._dl_ref()}" + (f" — طاولة {info['table']}" if info['table'] else '')
        return title, html

    def _dl_app_edit_card(self, logs):
        self.ensure_one()
        money = self._dl_money()
        info = self._dl_cancel_facts()
        log = logs[0]
        removed = sum(logs.mapped('amount'))
        reasons = ' / '.join(sorted({item.reason for item in logs if item.reason})) or 'لم يتم إدخال سبب'
        html = card(
            f"طلب #{self._dl_ref()} · حُذف {money(removed)} · {reasons}",
            chips([f"🏪 {self.config_id.name}", info['table'] and f"🪑 طاولة {info['table']}",
                   f"👤 {log.edited_by or self.user_id.name}",
                   f"🕐 {fields.Datetime.context_timestamp(self, log.date).strftime('%H:%M')}"]),
            section('🧾 التغييرات', table(
                ['المنتج', ('قبل', 'num'), ('بعد', 'num'), ('المبلغ', 'num')],
                [[esc(item.product_name), (f"{item.qty_before:g}", 'num'),
                  ('حذف' if not item.qty_after else f"{item.qty_after:g}", 'num'), signed(money, -item.amount)]
                 for item in logs],
                foot=['المجموع', '', '', signed(money, -removed)])),
            section('📝 السبب', f'<p class="dl-rep-note">{esc(reasons)}</p>'))
        title = f"✂️ تعديل طلب #{self._dl_ref()}" + (f" — طاولة {info['table']}" if info['table'] else '')
        return title, html
