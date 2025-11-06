# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import UserError
import logging

_logger = logging.getLogger(__name__)

class BarcodeStockTransfer(models.Model):
    _name = 'barcode.stock.transfer'
    _description = 'QR1 Internal Transfer (Rail Line)'

    scanned_qr = fields.Char(string="Scan QR1", help="Scan QR1 dari Label WIP/FG")

    rail_line_id = fields.Many2one('rail.line', string="Name", readonly=True)
    product_id   = fields.Many2one('product.product', string="Product", readonly=True)
    lot_no       = fields.Char(string="Lot/Serial", readonly=True)
    default_qty  = fields.Float(string="Default Qty", readonly=True, digits='Product Unit of Measure')

    source_location_id = fields.Many2one(
        'stock.location', string="Source Location", required=True,
        domain="[('usage', '=', 'internal')]"
    )
    dest_location_id = fields.Many2one(
        'stock.location', string="Destination Location", required=True,
        domain="[('usage', '=', 'internal')]"
    )

    line_ids = fields.One2many('barcode.stock.transfer.line', 'transfer_id', string="Lines")

    def _notif(self, message, level='success', sticky=False):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Information'),
                'message': message,
                'type': level,
                'sticky': sticky,
            }
        }

    def _warn(self, message, title=None):
        return {
            'warning': {
                'title': title or _('Information'),
                'message': message,
            }
        }

    def _already_in_lines(self, rail_line):
        self.ensure_one()
        if not rail_line:
            return False
        return any(l.rail_line_id.id == rail_line.id for l in self.line_ids)

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        picking_type = self.env['stock.picking.type'].search([
            ('code', '=', 'internal'),
            ('warehouse_id', '!=', False)
        ], limit=1)
        if picking_type:
            if picking_type.default_location_src_id:
                res.setdefault('source_location_id', picking_type.default_location_src_id.id)
            if picking_type.default_location_dest_id:
                res.setdefault('dest_location_id', picking_type.default_location_dest_id.id)
        return res

    @api.onchange('scanned_qr')
    def _onchange_scanned_qr(self):
        if not self.scanned_qr:
            return

        rail_line = self.env['rail.line'].search([('qr_1', '=', self.scanned_qr)], limit=1)
        if not rail_line:
            qr_display = self.scanned_qr
            self.scanned_qr = False
            return self._warn(_("QR1 %s tidak ditemukan pada rail.line.") % qr_display)

        product = getattr(rail_line, 'chutter_id', False) and rail_line.chutter_id.product_id or False
        if not product:
            self.scanned_qr = False
            return self._warn(_("Rail Line ditemukan, tapi Product kosong/relasi tidak tersedia."))

        qty = 0.0
        for attr in ('qty_finish', 'qty_production', 'qty'):
            if hasattr(rail_line, attr) and getattr(rail_line, attr):
                qty = float(getattr(rail_line, attr))
                break
        if not qty:
            snp = product.packaging_ids[:1].qty if product.packaging_ids else 1.0
            qty = float(snp)

        self.rail_line_id = rail_line
        self.product_id   = product
        self.lot_no       = getattr(rail_line, 'lot_no', False) or getattr(rail_line, 'lot_number', False) or False
        self.default_qty  = qty

        if self._already_in_lines(rail_line):
            self.scanned_qr = False
            return self._warn(_("QR ini sudah discan di daftar. Duplikat tidak diizinkan."))

        History = self.env['stock.transfer.history'].sudo()
        if rail_line.qr_1:
            moved = History.search([('barcode', '=', rail_line.qr_1), ('status', '=', 'moved')], limit=1)
            if moved:
                self.scanned_qr = False
                return self._warn(_("QR %s sudah berstatus 'Moved' di Transfer History. Tidak bisa ditransfer lagi.") % rail_line.qr_1)

        same_key_line = False
        for line in self.line_ids:
            if line.product_id.id == product.id and (line.lot_no or '') == (self.lot_no or ''):
                same_key_line = line
                break

        if same_key_line:
            same_key_line.quantity += qty
            same_key_line.rail_line_id = same_key_line.rail_line_id or rail_line
        else:
            self.line_ids = [(0, 0, {
                'rail_line_id': rail_line.id,
                'product_id'  : product.id,
                'lot_no'      : self.lot_no,
                'quantity'    : qty,
                'date_scanned': fields.Datetime.now(),
            })]

        self.scanned_qr = False

    def action_transfer(self):
        self.ensure_one()
        if not self.source_location_id or not self.dest_location_id:
            raise UserError(_("Source/Destination Location wajib diisi."))

        if self.source_location_id.id == self.dest_location_id.id:
            return self._notif(_("Source dan Destination tidak boleh sama."), level='warning')

        if not self.line_ids:
            return self._notif(_("Daftar scan kosong."), level='warning')

        History = self.env['stock.transfer.history'].sudo()
        already_moved = []
        for line in self.line_ids:
            if line.rail_line_id and line.rail_line_id.qr_1:
                moved = History.search([('barcode', '=', line.rail_line_id.qr_1), ('status', '=', 'moved')], limit=1)
                if moved:
                    already_moved.append(line.rail_line_id.qr_1)
        if already_moved:
            return self._notif(
                _("Beberapa QR sudah berstatus 'Moved' di Transfer History dan diblokir: %s") % (", ".join(already_moved)),
                level='warning',
                sticky=False
            )

        # Quant = self.env['stock.quant'].sudo()
        history_model = self.env['stock.transfer.history'].sudo()

        for line in self.line_ids:
            if not line.product_id or line.quantity <= 0:
                raise UserError(_("Baris dengan data tidak valid (produk kosong / qty ≤ 0)."))
            ctx = {'location': self.source_location_id.id}
            available = line.product_id.with_context(ctx).qty_available
            if available < line.quantity:
                raise UserError(_(
                    "Stok tidak cukup untuk %s di %s. Tersedia: %s, diminta: %s."
                ) % (line.product_id.display_name, self.source_location_id.display_name, available, line.quantity))

        for line in self.line_ids:
            qty = float(line.quantity)
            # lot = False

            # Quant._update_available_quantity(line.product_id, self.source_location_id, -qty, lot_id=lot)
            # Quant._update_available_quantity(line.product_id, self.dest_location_id,  qty, lot_id=lot)

            try:
                if line.rail_line_id and line.rail_line_id.qr_1:
                    existing = history_model.search([('barcode', '=', line.rail_line_id.qr_1)], limit=1)
                    if existing:
                        existing.sudo().write({
                            'status': 'moved',
                            'date_scanned': fields.Datetime.now(),
                        })
                    else:
                        history_model.create_history(
                            picking=False,
                            move=False,
                            rail_line=line.rail_line_id,
                            qty=qty,
                            status='moved',
                            date_scanned=fields.Datetime.now(),
                        )
            except Exception as e:
                _logger.warning("Gagal update history untuk %s: %s", line.rail_line_id.qr_1, e)

        msg = _("Berhasil memindahkan %s baris dari %s ➜ %s.") % (
            len(self.line_ids),
            self.source_location_id.display_name,
            self.dest_location_id.display_name
        )

        self.write({
            'rail_line_id': False,
            'product_id': False,
            'lot_no': False,
            'default_qty': 0.0,
            'line_ids': [(5, 0, 0)],
        })
        
        action = self.env.ref('pramadya_ekanban.action_stock_transfer_history_list', raise_if_not_found=False)
        if action:
            action = action.read()[0]
            action.update({
                'target': 'current',
                'view_mode': 'list,form',
                'name': _('Transfer History'),
            })
            notif = self._notif(msg, level='success')
            notif['params']['next'] = action
            return action

        return self._notif(msg, level='success')


class BarcodeStockTransferLine(models.Model):
    _name = 'barcode.stock.transfer.line'
    _description = 'QR1 Internal Transfer Lines (Rail)'

    transfer_id  = fields.Many2one('barcode.stock.transfer', string="Transfer", ondelete='cascade')
    rail_line_id = fields.Many2one('rail.line', string="Rail Line", readonly=True)
    product_id   = fields.Many2one('product.product', string="Product", required=True, readonly=True)
    lot_no       = fields.Char(string="Lot/Serial")
    quantity     = fields.Float(string="Qty", default=1.0, digits='Product Unit of Measure')
    date_scanned = fields.Datetime(string="Date Scanned")
