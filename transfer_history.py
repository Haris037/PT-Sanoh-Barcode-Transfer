# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import UserError
from odoo.osv.expression import AND  # untuk menggabungkan domain

class StockTransferHistory(models.Model):
    _name = 'stock.transfer.history'
    _description = 'Stock Transfer History (QR1)'
    _order = 'create_date desc'
    _rec_name = 'barcode'

    rail_line_id = fields.Many2one('rail.line', string="Name", readonly=True, ondelete='set null')

    barcode = fields.Char(string='Barcode', readonly=True)
    sanohPN = fields.Char(string='SANOH Part Number', readonly=True)
    production_order = fields.Char(string='Production Order', readonly=True)
    lot = fields.Char(string="Lot/Serial", readonly=True)
    qty = fields.Float(string="Qty", digits='Product Unit of Measure', readonly=True)
    line_production_name = fields.Char(string="Line Production", readonly=True)
    date_finished_e_chutter = fields.Datetime(string='Date Finished E-Chutter', readonly=True)

    date_scanned = fields.Datetime(string='Date Scanned', readonly=True)

    status = fields.Selection([
        ('pending', 'Pending'),
        ('moved', 'Moved'),
        ('error', 'Error'),
    ], string='Status', default='moved', readonly=True)

    @api.model
    def _is_nylon_rail(self, rail_line):
        chutter = getattr(rail_line, 'chutter_id', False) or False
        product = chutter and chutter.product_id or False
        categ = product and product.categ_id or False
        return bool(categ and categ.name == 'Nylon P/N')

    def _extract_vals_from_rail(self, rail_line, qty=None, status='pending',
                                date_scanned=False, note=False):
        chutter = getattr(rail_line, 'chutter_id', False) or False
        product = chutter and chutter.product_id or False
        qty_val = float(qty if qty is not None else (
            getattr(rail_line, 'qty_production', 0.0)
            or getattr(rail_line, 'qty', 0.0) or 0.0
        ))

        finished_dt = getattr(rail_line, 'actual_date', False) or \
                      (chutter and chutter.actual_date) or False
        return {
            'rail_line_id': rail_line.id,
            'barcode': getattr(rail_line, 'qr_1', False),
            'sanohPN': (chutter and getattr(chutter, 'sanoh_partnumber', False)) or False,
            'production_order': (product and getattr(product, 'production_order', False)) or False,
            'lot': getattr(rail_line, 'lot_no', False) or False,
            'qty': qty_val,
            'line_production_name': (chutter and chutter.line_id and chutter.line_id.name) or False,
            'date_finished_e_chutter': finished_dt,
            'date_scanned': date_scanned or False,
            'status': status or 'pending',
        }

    @api.model
    def create_history(self, picking=False, move=False, rail_line=False, qty=0.0,
                       status='moved', date_scanned=False,
                       source_location=False, dest_location=False, note=False):
        """Buat atau update record history, hanya untuk Nylon P/N dan production_order terisi"""
        if not rail_line or not getattr(rail_line, 'qr_1', False):
            return False
        if not self._is_nylon_rail(rail_line):
            return False

        vals = self._extract_vals_from_rail(
            rail_line=rail_line,
            qty=qty,
            status=status,
            date_scanned=date_scanned or (fields.Datetime.now() if status == 'moved' else False),
            note=note,
        )
        if not vals.get('production_order'):
            return False

        barcode = vals.get('barcode')
        existing = self.sudo().search([('barcode', '=', barcode)], limit=1, order='id desc')
        if existing:
            existing.sudo().write(vals)
            return existing
        return self.sudo().create(vals)

    @api.model
    def _ensure_pending_from_rail(self):
        """Pastikan setiap rail Nylon dengan production_order terisi punya history pending"""
        self.env.cr.execute(f"SELECT barcode FROM {self._table} WHERE barcode IS NOT NULL")
        existing = {row[0] for row in self.env.cr.fetchall() if row and row[0]}

        Rails = self.env['rail.line'].sudo().search([
            ('qr_1', '!=', False),
            ('chutter_id.product_id.categ_id.name', '=', 'Nylon P/N'),
        ])

        to_create = []
        for rail in Rails:
            if not self._is_nylon_rail(rail):
                continue
            vals = self._extract_vals_from_rail(rail_line=rail, status='pending', date_scanned=False)
            if not vals.get('production_order'):
                continue
            bc = vals.get('barcode')
            if bc and bc not in existing:
                to_create.append(vals)

        if to_create:
            self.sudo().create(to_create)

    # -------------------------------------------------------------------------
    @api.model
    def search(self, args, offset=0, limit=None, order=None):
        self._ensure_pending_from_rail()
        only_nylon = [
            ('rail_line_id.chutter_id.product_id.categ_id.name', '=', 'Nylon P/N'),
            ('production_order', '!=', False),
            ('production_order', '!=', ''),
        ]
        args = AND([args or [], only_nylon])
        return super(StockTransferHistory, self).search(args, offset=offset, limit=limit, order=order)

    @api.model
    def read_group(self, domain, fields, groupby, offset=0, limit=None,
                   orderby=False, lazy=True):
        self._ensure_pending_from_rail()
        only_nylon = [
            ('rail_line_id.chutter_id.product_id.categ_id.name', '=', 'Nylon P/N'),
            ('production_order', '!=', False),
            ('production_order', '!=', ''),
        ]
        domain = AND([domain or [], only_nylon])
        return super(StockTransferHistory, self).read_group(
            domain, fields, groupby, offset=offset, limit=limit, orderby=orderby, lazy=lazy
        )


class RailLineAutoSync(models.Model):
    _inherit = 'rail.line'

    def _is_nylon_category(self):
        self.ensure_one()
        product = getattr(self, 'chutter_id', False) and self.chutter_id.product_id or False
        categ = product and product.categ_id or False
        return bool(categ and categ.name == 'Nylon P/N')

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        History = self.env['stock.transfer.history'].sudo()
        for rec in records:
            if not rec.qr_1 or not rec._is_nylon_category():
                continue
            product = rec.chutter_id and rec.chutter_id.product_id or False
            if not product or not getattr(product, 'production_order', False):
                continue

            exist = History.search([('barcode', '=', rec.qr_1)], limit=1)
            if exist:
                if exist.status != 'moved':
                    exist.write(
                        History._extract_vals_from_rail(
                            rail_line=rec, status='pending', date_scanned=False
                        )
                    )
            else:
                History.create_history(
                    rail_line=rec, status='pending', date_scanned=False
                )
        return records

    def write(self, vals):
        res = super().write(vals)
        History = self.env['stock.transfer.history'].sudo()

        for rec in self:
            if not rec.qr_1 or not rec._is_nylon_category():
                continue
            product = rec.chutter_id and rec.chutter_id.product_id or False
            if not product or not getattr(product, 'production_order', False):
                continue

            exist = History.search([('barcode', '=', rec.qr_1)], limit=1)
            if exist:
                if exist.status != 'moved':
                    exist.write(
                        History._extract_vals_from_rail(
                            rail_line=rec, status='pending', date_scanned=False
                        )
                    )
            else:
                History.create_history(
                    rail_line=rec, status='pending', date_scanned=False
                )
        return res
