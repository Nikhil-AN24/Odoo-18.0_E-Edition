# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo.addons.contact_stage_bar.models.lgd_inventory_sale_line import (
    lgd_carat_value)


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    # Back-link to the offline order this sale.order was created from.
    # Defined here (not in contact_stage_bar) because custom_sale_order loads
    # after contact_stage_bar, so the custom.sale.order comodel is available.
    custom_sale_order_id = fields.Many2one(
        'custom.sale.order', string='Offline Order',
        copy=False, readonly=True, index=True)

    @api.depends('custom_sale_order_id.customer_rfq_id.currency_id', 'order_source')
    def _compute_currency_id(self):
        """Offline orders inherit the currency from their Customer RFQ (whose
        prices they carry) instead of falling back to the company currency.
        The RFQ can be USD or INR (Procurement's choice), so the order — and its
        list Total — matches the figures the RFQ actually holds. Website orders
        keep the standard pricelist/company behaviour."""
        super()._compute_currency_id()
        for order in self:

            rfq = order.custom_sale_order_id.sudo().customer_rfq_id
            if order.order_source == 'offline' and rfq and rfq.currency_id:
                order.currency_id = rfq.currency_id

    @api.model
    def _backfill_offline_order_currency(self):
        """One-time (idempotent) alignment of EXISTING offline orders to their
        RFQ currency, so their list Total shows the right symbol. Skips any
        order that already has a posted invoice — changing an invoiced order's
        currency would clash with the posted move."""
        offline = self.sudo().search([
            ('order_source', '=', 'offline'),
            ('custom_sale_order_id.customer_rfq_id', '!=', False),
        ])
        safe = offline.filtered(
            lambda o: not o.invoice_ids.filtered(lambda m: m.state == 'posted'))
        fixed = safe.filtered(
            lambda o: o.custom_sale_order_id.customer_rfq_id.currency_id
            and o.currency_id != o.custom_sale_order_id.customer_rfq_id.currency_id)
        for order in fixed:
            order.currency_id = order.custom_sale_order_id.customer_rfq_id.currency_id
        return len(fixed)


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    lgd_show_sales_tab = fields.Boolean(compute='_compute_lgd_popup_tabs')
    lgd_show_purchase_tab = fields.Boolean(compute='_compute_lgd_popup_tabs')

    @api.depends_context('uid')
    def _compute_lgd_popup_tabs(self):
        user = self.env.user
        is_sales = user.has_group('contact_stage_bar.group_lgd_sales')
        is_procurement = user.has_group('contact_stage_bar.group_lgd_procurement')
        sees_all = (user.has_group('base.group_system')
                    or user.has_group('contact_stage_bar.group_lgd_superadmin'))
        self.lgd_show_sales_tab = sees_all or is_sales or not is_procurement
        self.lgd_show_purchase_tab = sees_all or is_procurement or not is_sales

    # ── RFQ-derived pricing, surfaced on the (offline) Sale Order lines ──────
    # Offline orders are raised from a Customer RFQ, which holds the pricing the
    # salesperson worked with. These read straight from that RFQ via the
    # offline-order back-link, so the Sale Order lines can show the same three
    # figures the RFQ shows. Empty for website orders (no RFQ link). Computed
    # (not related) because the RFQ's Procurement Price/carat is a Float while
    # these are Monetary — related fields require the exact same type.
    # Stored so the editable Procurement Price/carat below has a reliable
    # currency to round against.
    rfq_currency_id = fields.Many2one(
        'res.currency', string='RFQ Currency', readonly=True, store=True,
        related='order_id.custom_sale_order_id.customer_rfq_id.currency_id')
    # Procurement Price/carat is SEEDED from the RFQ but EDITABLE by Procurement
    # (store=True + readonly=False): the compute fills it from the RFQ on create
    # (and backfills existing rows on upgrade), then Procurement can override it.
    # Because the compute depends only on the RFQ price — which doesn't change
    # after the offline order exists — a manual edit is not overwritten. The
    # view gates who may edit it (can_edit_vendor: Procurement / Procurement
    # Manager / Admin / SuperAdmin).
    procurement_price_per_carat = fields.Monetary(
        string='Procurement Price/carat', currency_field='rfq_currency_id',
        compute='_compute_procurement_price_per_carat',
        store=True, readonly=False)
    sales_price_per_carat = fields.Monetary(
        string='Sales Price/carat', readonly=True,
        currency_field='rfq_currency_id', compute='_compute_rfq_pricing')

    sales_price_per_stone = fields.Monetary(
        string='Sales Price/Stone', readonly=True,
        currency_field='lgd_price_display_currency_id',
        compute='_compute_rfq_pricing')

    lgd_sales_price_per_stone_usd = fields.Monetary(
        string='$ Sales Price/Stone', readonly=True,
        currency_field='rfq_currency_id',
        compute='_compute_rfq_pricing')
    lgd_price_display_currency_id = fields.Many2one(
        'res.currency', compute='_compute_lgd_price_display_currency',
        readonly=True)


    lgd_sales_price_per_stone_conv = fields.Monetary(
        string='Sales Price/Stone (Converted)', readonly=True,
        currency_field='lgd_price_display_currency_id',
        compute='_compute_lgd_sales_price_converted')

    @api.depends('sales_price_per_stone')
    def _compute_lgd_sales_price_converted(self):
        for line in self:
            line.lgd_sales_price_per_stone_conv = line.sales_price_per_stone

    @api.depends('rfq_currency_id', 'order_id.currency_id',
                 'order_id.company_id.currency_id',
                 'order_id.lgd_show_usd_rate')
    def _compute_lgd_price_display_currency(self):
        for line in self:
            if not line.rfq_currency_id:
                line.lgd_price_display_currency_id = line.order_id.currency_id
                continue
            line.lgd_price_display_currency_id = (
                line.order_id.company_id.currency_id
                if line.order_id.lgd_show_usd_rate
                else line.rfq_currency_id)
    # Whole-quote value from the RFQ, surfaced on the order-line info popup.
    order_total = fields.Monetary(
        string='Order Total', readonly=True, currency_field='rfq_currency_id',
        related='order_id.custom_sale_order_id.customer_rfq_id.order_total')
    vendor_total_price = fields.Monetary(
        string='Vendor Total Price', currency_field='rfq_currency_id',
        compute='_compute_vendor_total_price',
        store=True, readonly=False)

    @api.depends('procurement_price_per_carat', 'carat_weight', 'final_price')
    def _compute_vendor_total_price(self):
        for line in self:
            rfq = line.order_id.custom_sale_order_id.sudo().customer_rfq_id
            if not rfq:
                line.vendor_total_price = (
                    line.vendor_total_price or line.final_price or 0.0)
                continue
            try:
                carat = float(line.carat_weight) if line.carat_weight else 0.0
            except (TypeError, ValueError):
                carat = 0.0
            line.vendor_total_price = (line.procurement_price_per_carat or 0.0) * carat

    def _ensure_isolated_product(self):
        """Offline orders create N lines that all point to ONE product. Editing
        that product (certificate / IGI fetch) would change every line sharing
        it. So before such an edit, if this line's product is shared by other
        order lines, replace it with a private copy — the edit then affects only
        this stone. Runs sudo (cloning a product is a system action)."""
        for line in self.filtered(lambda l: l.product_template_id):
            tmpl = line.product_template_id
            shared = self.env['sale.order.line'].sudo().search_count([
                ('product_template_id', '=', tmpl.id), ('id', '!=', line.id)])
            if shared:
                # The LGD SKU names one stone and a unique index enforces
                # that, so the copy must not inherit the parcel's number.
                # The line already carries its own; where it has none,
                # create() mints a fresh one.
                new_tmpl = tmpl.sudo().copy({
                    'name': tmpl.name,
                    'lgd_stock_number': line.lgd_own_stock_number or False,
                })
                line.sudo().write({
                    'product_template_id': new_tmpl.id,
                    'product_id': new_tmpl.product_variant_id.id,
                })

    _LGD_PRODUCT_WRITE_THROUGH_FIELDS = frozenset({
        'certificate', 'labs', 'measurements', 'luster', 'shade',
        'fluorescence_color', 'fluorescence_intensity', 'treatments',
        'length', 'width', 'depth', 'table_pct', 'depth_pct', 'eye_clean',
        'order_specific',
        'customer_reference_note', 'popup_item_notes',
        'popup_default_qc_requirements',
    })

    def write(self, vals):
        if self._LGD_PRODUCT_WRITE_THROUGH_FIELDS & set(vals):
            self._ensure_isolated_product()
        return super().write(vals)

    def action_line_fetch_from_igi(self):
        """(i) popup — Fetch from IGI for this line's product. Delegates to the
        product's own IGI fetch (which reads its Certificate Number and self-
        guards on an empty number / non-IGI lab). On success we reload the popup
        so the freshly-fetched specs appear in the (related) General Information
        fields; a warning (not found / unavailable) is surfaced to the user.
        Restricted in the view to Procurement / Manager / Admin / SuperAdmin."""
        self.ensure_one()
        if not self.product_template_id:
            raise UserError(_("There is no product on this line to fetch."))
        # Ensure this line owns its product so the fetch only affects this stone.
        self._ensure_isolated_product()
        res = self.product_template_id.action_fetch_igi_data()
        params = res.get('params', {}) if isinstance(res, dict) else {}
        if params.get('type') == 'success':
            # Carat is the line's own field, not a related one: a line keeps
            # the weight it was given (_compute_carat_weight), so the fetched
            # weight has to be carried across explicitly. lgd_proc_action: a
            # sanctioned action, past the Procurement line-write guard.
            if self.product_template_id.weight_carat:
                self.with_context(lgd_proc_action=True).carat_weight = (
                    self.product_template_id.weight_carat)
            # Returning nothing makes the web client re-read this line, so the
            # related product-spec fields refresh with the fetched values.
            return True
        # not found / unavailable → show the warning notification as-is.
        return res

    def action_open_product_popup(self):
        """(i) button — order-aware info popup on the order line itself, so the
        Sales tab can show this line's Sales Price/carat and the order's Order
        Total (order/RFQ values a bare product cannot carry)."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'sale.order.line',
            'view_mode': 'form',
            'views': [(self.env.ref(
                'custom_sale_order.view_sale_order_line_info_popup').id, 'form')],
            'res_id': self.id,
            'target': 'new',
        }

    #: The RFQ size-line this order line was expanded from, carried over
    #: from custom.sale.order.line. Without it a line cannot say which of
    #: an RFQ's several costings is its own.
    rfq_size_line_id = fields.Many2one(
        'customer.rfq.size.line', string='RFQ Size Line',
        ondelete='set null', index=True, copy=False)
    # Not `measurements`: that one is the product's, and every row of a
    # Non-Certified RFQ shares one product.
    lgd_parcel_measurement = fields.Char(
        string='Parcel Measurement', compute='_compute_lgd_parcel_measurement',
        compute_sudo=True,
        help="A parcel line's Measurement: its Customer RFQ size row's, or "
             "the website parcel's L x W x D.")

    @api.depends('rfq_size_line_id.description', 'melee_parcel_length_mm',
                 'melee_parcel_width_mm', 'melee_parcel_depth_mm')
    def _compute_lgd_parcel_measurement(self):
        for line in self:
            dims = " × ".join(f"{v:g}" for v in (
                line.melee_parcel_length_mm, line.melee_parcel_width_mm,
                line.melee_parcel_depth_mm) if v)
            line.lgd_parcel_measurement = (
                line.rfq_size_line_id.description
                or (dims and _("%s mm") % dims) or False)

    @api.depends('order_id.custom_sale_order_id.customer_rfq_id.price',
                 'order_id.custom_sale_order_id.customer_rfq_id.different_prices',
                 'rfq_size_line_id.costing')
    def _compute_procurement_price_per_carat(self):
        """The procurement rate per carat for this line.

        An RFQ prices in one of two ways. Normally one rate covers the whole
        request and lives in rfq.price. With Different Prices on, each size
        line is costed separately and rfq.price stays 0 - this used to read
        rfq.price regardless, so every line of a different-prices RFQ showed
        0 while the real costings sat unread on the size lines.
        """
        for line in self:
            rfq = line.order_id.custom_sale_order_id.sudo().customer_rfq_id
            if not rfq:
                line.procurement_price_per_carat = (
                    line.procurement_price_per_carat or 0.0)
                continue
            size_line = line.rfq_size_line_id
            if rfq.different_prices and size_line:
                line.procurement_price_per_carat = size_line.costing or 0.0
            else:
                line.procurement_price_per_carat = rfq.price or 0.0

    @api.depends(
        'order_id.custom_sale_order_id.customer_rfq_id.sale_rate_per_carat',
        'order_id.custom_sale_order_id.customer_rfq_id.sale_price_per_stone',
        'order_id.lgd_usd_rate', 'order_id.lgd_show_usd_rate',
        'product_template_id.list_price',
        'product_template_id.final_price_margin',
        'replaces_line_id', 'price_unit', 'carat_weight')
    def _compute_rfq_pricing(self):
        for line in self:
            rfq = line.order_id.custom_sale_order_id.sudo().customer_rfq_id
            template = line.product_template_id
            if not rfq and template.website_product_id:
                line.sales_price_per_carat = template.list_price or 0.0
                line.sales_price_per_stone = template.final_price_margin or 0.0
                line.lgd_sales_price_per_stone_usd = (
                    template.final_price_margin or 0.0)
                continue

            if line.replaces_line_id:
                per_stone = line.price_unit or 0.0
                carat = lgd_carat_value(line.carat_weight)

                line.sales_price_per_carat = (
                    per_stone / carat) if carat > 0 else 0.0
            else:
                # An ordinary line used to report the RFQ's HEADER figures
                # verbatim, so every line on an order showed the same Sales
                # Price/Stone whatever it was actually priced at: $122.40
                # against a $250.00 line, and $0.00 wherever the header had
                # never been filled in. The line knows its own price - that
                # is what price_unit is - and the header is only the
                # fallback for a line that has none.
                #
                # Per-carat follows the same rule as the replacement branch
                # above: derived from the line where the line knows both its
                # price and its weight, so Rate x CTS still equals Amount;
                # the RFQ's agreed rate where it does not.
                per_stone = line.price_unit or (
                    rfq.sale_price_per_stone if rfq else 0.0)
                carat = lgd_carat_value(line.carat_weight)
                line.sales_price_per_carat = (
                    (per_stone / carat)
                    if (carat > 0 and line.price_unit)
                    else (rfq.sale_rate_per_carat if rfq else 0.0))

            line.lgd_sales_price_per_stone_usd = per_stone

            if line.order_id.lgd_show_usd_rate and line.order_id.lgd_usd_rate:
                per_stone *= line.order_id.lgd_usd_rate
            line.sales_price_per_stone = per_stone

    @api.depends('order_id.custom_sale_order_id.customer_rfq_id.stone_type',
                 'order_id.custom_sale_order_id.customer_rfq_id.stone_certification_type')
    def _compute_stone_classification(self):
        """Offline orders are raised from a Customer RFQ, which records the
        stone type and certification Sales asked for, so take both from there
        instead of the website's lab-grown default."""
        super()._compute_stone_classification()
        for line in self.filtered(lambda l: not l.display_type):
            rfq = line.order_id.custom_sale_order_id.sudo().customer_rfq_id
            if rfq:
                line.stone_type = rfq.stone_type
                line.stone_certification_type = rfq.stone_certification_type