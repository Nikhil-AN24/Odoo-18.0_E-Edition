from odoo import models, fields,api,_
from odoo.addons.contact_stage_bar.models.lgd_api_log import (
    IN, OUT, log_api)
from markupsafe import Markup
from datetime import datetime, timedelta
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.osv import expression
from odoo.tools import float_compare
import requests
import json
import re
import time
import psycopg2
from markupsafe import Markup
from lxml import etree

import  logging
_logger = logging.getLogger(__name__)

from .lgd_api_auth import lgd_api_auth_headers

from .lgd_inventory_sale_line import (
    LGD_DEAD_STATUSES, LINE_STATUS_TO_AUGMONT, lgd_carat_value,
    lgd_group_slip_rows)

LGD_REPLACEABLE_STATUSES = ('not_available', 'qc_fail')
# Which line types Replace Stone is offered on. Single stones only.
# A MELEE parcel was in here for a while, on the reasoning that Procurement
# still has to source a substitute when one is not available - but Replace
# Stone swaps ONE stone for ONE stone, and a parcel is a weight of many,
# so there is nothing for the wizard to match a replacement against. A melee
# parcel that cannot be supplied is cancelled or re-sourced on the parcel,
# not replaced stone-for-stone.
LGD_REPLACEABLE_LINE_TYPES = ('lgd',)

LGD_MANUAL_AVAILABILITY = [
    ('diamond_booked', 'Diamond Booked'),
    ('confirmed', 'Confirmed'),
    ('not_available', 'Not available'),
    ('cancelled', 'Cancelled'),
]

LGD_PAYMENT_TERMS = [
    ('advance', 'Advance'),
    ('upon_delivery', 'Upon Delivery'),
    ('7_days', '7 Days'),
]
_LGD_DEAD_LINE_STATUSES = (
    'cancelled', 'not_available', 'replaced', 'memo_returned')


#: "Payment Pending" -> "Dispatched" is ours, not stock: goods can leave before
#: payment clears, and a memo ships unpaid by definition.
ALLOWED_AUGMONT_STATUS_TRANSITIONS = {
    "Diamond Booked": ["Confirmed", "Not available", "In QC process",
                       "Cancelled"],
    "Confirmed": ["In QC process", "Not available", "Cancelled"],
    "Not available": ["Cancelled", "Replaced"],
    "In QC process": ["Payment Pending", "QC Fail", "Returned from memo",
                      "Cancelled"],
    "QC Fail": ["Cancelled", "Replaced", "In QC process"],
    "Replaced": ["Not available", "QC Fail", "Cancelled"],
    "Payment Pending": ["Payment Completed", "Cancelled", "Dispatched"],
    "Payment Completed": ["Dispatched", "Delivered", "Order Completed"],
    "Dispatched": ["Delivered", "Return of Order", "Returned from memo",
                   "Re - Dispatched", "In QC process", "Order Completed"],
    "Return of Order": ["Re - Dispatched", "Delivered", "Order Completed"],
    "Re - Dispatched": ["Delivered", "Return of Order", "Returned from memo",
                        "Order Completed"],
    "Delivered": ["Order Completed", "Return of Order", "Returned from memo",
                  "Re - Dispatched", "In QC process"],
    "Returned from memo": ["In QC process", "Cancelled"],
    "Cancelled": [],
    "Order Completed": [],
}

class SaleOrder(models.Model):
    _inherit = 'sale.order'

    # Which carat columns the Order Lines list shows: "Quantity (ct)" when
    # the order has single stones, "Size" when it has melee parcels.
    lgd_has_single_lines = fields.Boolean(compute='_compute_lgd_line_kinds')
    lgd_has_melee_lines = fields.Boolean(compute='_compute_lgd_line_kinds')

    @api.depends('order_line.line_type', 'order_line.display_type')
    def _compute_lgd_line_kinds(self):
        for order in self:
            kinds = set(order.order_line.filtered(
                lambda l: not l.display_type).mapped('line_type'))
            order.lgd_has_melee_lines = 'melee' in kinds
            order.lgd_has_single_lines = bool(kinds - {'melee'})
    email = fields.Char(related='partner_id.email', string="Email")

    # Count of certified lines currently Not available drives the Replace Stone banner.
    replacement_alert_count = fields.Integer(
        compute='_compute_replacement_alert_count')

    @api.depends('order_line.availability_status', 'order_line.line_type')
    def _compute_replacement_alert_count(self):
        for order in self:
            order.replacement_alert_count = len(order.order_line.filtered(
                lambda l: l.line_type in LGD_REPLACEABLE_LINE_TYPES
                and l.availability_status in LGD_REPLACEABLE_STATUSES))

    # True when any line has been replaced used to show the "Replaced"
    # Availability column only on orders that actually have a replacement.
    has_replaced_line = fields.Boolean(compute='_compute_has_replaced_line')

    @api.depends('order_line.is_replaced')
    def _compute_has_replaced_line(self):
        for order in self:
            order.has_replaced_line = any(order.order_line.mapped('is_replaced'))

    # ── Cancellation-approval workflow ────────────────────────────────────────
    # LGD Sales cannot hard-cancel a sale.order — the cancel cascade hits
    # purchase.order (an ACL they do not have). Instead they file a request
    # here, and LGD Sales Manager approves or rejects; approval runs the real
    # cancel under sudo so the purchase.order side effects go through.
    cancel_request_state = fields.Selection(
        [('none', 'None'),
         ('pending', 'Pending Approval'),
         ('approved', 'Approved'),
         ('rejected', 'Rejected')],
        string='Cancellation Request',
        default='none', copy=False, tracking=True,
    )
    cancel_reason_ids = fields.Many2many(
        'customer.rfq.cancel.reason',
        'sale_order_cancel_reason_rel', 'order_id', 'reason_id',
        string='Cancellation Reason', copy=False, tracking=True,
    )
    cancel_comment = fields.Text(string='Cancellation Comment', copy=False)
    cancel_requested_by_id = fields.Many2one(
        'res.users', string='Cancellation Requested By',
        readonly=True, copy=False)
    cancel_requested_on = fields.Datetime(
        string='Cancellation Requested On', readonly=True, copy=False)
    cancel_approved_by_id = fields.Many2one(
        'res.users', string='Cancellation Approved By',
        readonly=True, copy=False,
        help='Set on approval OR rejection — this is who acted on the request.')
    cancel_approved_on = fields.Datetime(
        string='Cancellation Decided On', readonly=True, copy=False)
    cancel_rejection_reason = fields.Text(
        string='Rejection Reason', readonly=True, copy=False)

# Dynamic Selection field to show Flag + Name + Code
    @api.model
    def _get_country_code_selection(self):
        countries = self.env['res.country'].sudo().search([])
        selection = []
        for c in countries:
            flag = ''
            if c.code and len(c.code) == 2:
                # Convert ISO country code to Unicode Emoji Flag
                try:
                    flag = chr(ord(c.code[0].upper()) + 127397) + chr(ord(c.code[1].upper()) + 127397)
                except Exception:
                    flag = ''
            phone_code = f" (+{c.phone_code})" if c.phone_code else ""
            name = f"{flag} {c.name}{phone_code}"
            selection.append((str(c.id), name))
        return selection

    country_code = fields.Selection(
        selection='_get_country_code_selection',
        string="Country Code",
    )

    @api.onchange('partner_id')
    def _onchange_country_code_custom(self):
        for order in self:
            if order.partner_id and order.partner_id.country_id:
                order.country_code = str(order.partner_id.country_id.id)
            else:
                order.country_code = False

    # ── AUTO-SALESPERSON ASSIGNMENT ON CUSTOMER CHANGE ───────────────────────
    @api.onchange('partner_id')
    def _onchange_partner_id_auto_salesperson(self):
        for order in self:
            if order.partner_id and order.partner_id.user_id:
                sp = order.partner_id.user_id
                if sp.active:
                    order.user_id = sp
                    _logger.info(
                        "🧑‍💼 [AUTO-SALESPERSON] Order for customer '%s' → "
                        "pre-assigned salesperson: '%s' (from partner.user_id)",
                        order.partner_id.name, sp.name
                    )
                else:
                    _logger.warning(
                        "⚠️ [AUTO-SALESPERSON] Salesperson '%s' on customer '%s' "
                        "is inactive/archived. Leaving user_id unchanged.",
                        sp.name, order.partner_id.name
                    )

    # ── AUTO-FETCH GST / EIN FROM THE ACCOUNT ────────────────────────────────
    @api.onchange('partner_id')
    def _onchange_partner_id_fetch_kyc(self):
        """Pull GST Number (GSTIN, stored in res.partner.vat) and EIN Number
        from the selected Account so Sales doesn't retype what the Account
        already holds. Offline orders — created in code, which does not fire
        onchange — populate the same two fields in
        custom.sale.order._create_sale_order."""
        for order in self:
            if order.partner_id:
                order.vat = order.partner_id.vat or False
                order.ein_number = order.partner_id.ein_number or False
            else:
                order.vat = False
                order.ein_number = False

    # ── Who may still touch Order Lines after confirmation ──────────────
    can_edit_line_availability = fields.Boolean(
        compute='_compute_can_edit_line_availability',
        help="Mirrors sale.order.line.can_edit_availability at order level so "
             "the Order Lines grid can stay editable for the roles that are "
             "allowed to change Availability after the order is confirmed.")

    def _compute_can_edit_line_availability(self):
        user = self.env.user
        allowed = (
            user.has_group('base.group_system')
            or user.has_group('contact_stage_bar.group_lgd_superadmin')
            or user.has_group('contact_stage_bar.group_lgd_procurement')
            or user.has_group('contact_stage_bar.group_lgd_procurement_manager')
        )
        for order in self:
            order.can_edit_line_availability = allowed

    lgd_has_printable_lines = fields.Boolean(
        string="Has a live stone",
        compute='_compute_lgd_has_printable_lines',
        help="At least one stone on this order is still alive - not "
             "cancelled, replaced, unavailable, QC-failed or returned from "
             "memo. The Order Slip prints only the live stones, so an order "
             "with none of them has nothing to print, and the Print an Order "
             "Slip button is hidden.")

    @api.depends('order_line.availability_status', 'order_line.product_id',
                 'order_line.display_type')
    def _compute_lgd_has_printable_lines(self):
        for order in self:
            order.lgd_has_printable_lines = bool(order.order_line.filtered(
                lambda line: line.product_id and not line.display_type
                and line.availability_status not in LGD_DEAD_STATUSES))

    def _lgd_slip_rows(self, lines, usd_rate=0.0):
        return lgd_group_slip_rows(lines, usd_rate)

    def _lgd_check_printable_before_print(self):
        for order in self:
            if order.lgd_has_printable_lines:
                continue
            raise UserError(_(
                "Every stone on %(order)s is cancelled, replaced, "
                "unavailable, QC-failed or returned from memo, so there is "
                "nothing to put on an Order Slip.\n\n"
                "Printing one would produce a sheet with no diamond details "
                "and a total of 0.00. If a stone on this order should still "
                "be live, correct its Availability in Order Lines first."
            ) % {'order': order.lgd_oc_number or order.sdk_augmont_number
                 or order.name})

    def _lgd_check_usd_rate_before_print(self):
        for order in self:
            if order.lgd_show_usd_rate and not order.lgd_usd_rate:
                raise UserError(_(
                    "%(order)s is priced in dollars, so the Order Slip "
                    "cannot be printed until Current $ Rate is filled in.\n\n"
                    "The rate is normally seeded from Accounting's currency "
                    "rates; it is blank here, so type the rate actually "
                    "agreed into Current $ Rate and save, then print."
                ) % {'order': order.lgd_oc_number or order.name})

    def action_print_the_invoice(self):
        """Create the invoice (if not already created) and hand back the
        Order Confirmation Slip PDF, in one click.

        Replaces the standard "Create Invoice" button, which is hidden on this
        view: the business wants a single "Print an Order Slip" action rather
        than the advance-payment wizard's regular/down-payment choice.
        """
        self.ensure_one()
        self._lgd_check_printable_before_print()
        self._lgd_check_usd_rate_before_print()
        try:
            self._create_invoices()
        except Exception:
            pass
        return self.env.ref(
            'contact_stage_bar.action_report_augmont_tax_invoice'
        ).report_action(self, config=False)

    mobile_number = fields.Char(related='partner_id.phone', string="Mobile Number")
    shipping_charges = fields.Float(string="Shipping Charges", digits=(16, 2))

    # --- CUSTOM SHIPPING MATH OVERRIDES ---
    @api.depends('order_line.price_subtotal', 'order_line.price_tax', 'order_line.price_total', 'shipping_charges')
    def _compute_amounts(self):
        super(SaleOrder, self)._compute_amounts()
        for order in self:
            if order.shipping_charges:
                order.amount_untaxed += order.shipping_charges
                order.amount_total += order.shipping_charges

    @api.depends('order_line.tax_id', 'order_line.price_unit', 'amount_total', 'amount_untaxed', 'currency_id', 'shipping_charges')
    def _compute_tax_totals(self):
        super(SaleOrder, self)._compute_tax_totals()
        for order in self:
            if order.shipping_charges and order.tax_totals:
                tax_totals = order.tax_totals.copy() if isinstance(order.tax_totals, dict) else order.tax_totals
                if isinstance(tax_totals, dict):
                    if 'base_amount_currency' in tax_totals:
                        tax_totals['base_amount_currency'] += order.shipping_charges
                        tax_totals['formatted_amount_untaxed'] = order.currency_id.format(tax_totals['base_amount_currency'])
                        
                    if 'total_amount_currency' in tax_totals:
                        tax_totals['total_amount_currency'] += order.shipping_charges
                        tax_totals['formatted_amount_total'] = order.currency_id.format(tax_totals['total_amount_currency'])
                    
                    if 'amount_untaxed' in tax_totals:
                        tax_totals['amount_untaxed'] += order.shipping_charges
                    if 'amount_total' in tax_totals:
                        tax_totals['amount_total'] += order.shipping_charges
                    
                    if 'subtotals' in tax_totals:
                        for subtotal in tax_totals['subtotals']:
                            if 'amount' in subtotal:
                                subtotal['amount'] += order.shipping_charges
                                subtotal['formatted_amount'] = order.currency_id.format(subtotal['amount'])
                            if 'base_amount_currency' in subtotal:
                                subtotal['base_amount_currency'] += order.shipping_charges
                            
                    order.tax_totals = tax_totals

    payment_count = fields.Integer(string="Payment Count", compute="_compute_payment_count", store=True)
    gst_treatment = fields.Selection([
        ('within_maharashtra', 'Within Maharashtra'),
        ('outside_maharashtra', 'Outside Maharashtra'),
    ], string='GST Treatment',
        compute='_compute_gst_treatment', store=True, readonly=False,
        precompute=True)

    @api.depends('partner_id', 'partner_id.state_id', 'company_id')
    def _compute_gst_treatment(self):

        for order in self:
            customer_state = order.partner_id.state_id
            company_state = order.company_id.state_id or order.company_id.partner_id.state_id
            if not customer_state or not company_state:
                order.gst_treatment = order.gst_treatment
                continue
            order.gst_treatment = ('within_maharashtra'
                                   if customer_state == company_state
                                   else 'outside_maharashtra')
    
    payment_ids = fields.Many2many(
        'account.payment',
        string="Payments",
        readonly=True,
    )
    state = fields.Selection([
        ('draft', 'Draft Order'),
        ('sent', 'Verification Email Sent'),
        ('sale', 'Confirmed Order'),
        ('cancel', 'Cancelled'),
    ], string='Status', readonly=True, copy=False, tracking=True)
    vat = fields.Char(string="GST Number")
    ein_number = fields.Char(string="EIN Number")
    location = fields.Selection([('mumbai', 'India'), ('surat', 'USA')], string='Location')
    sdk_augmont_number = fields.Char(string="Invoice Number")
    # ── Statutory numbering (see models/lgd_doc_series.py) ────────────
    lgd_oc_number = fields.Char(
        string="Order Confirmation No.", copy=False, readonly=True,
        index=True, tracking=True,
        help="ON-OC/2627/00001 style number, issued by Odoo when the order "
             "is confirmed. Not a GST document - it is the commercial "
             "document every later document on this order quotes.")
    shipping_address = fields.Text(string="Shipping Address")
    billing_address = fields.Text(string="Billing Address")
    default_qc_requirements = fields.Char(string="Default QC Requirements")
    item_notes = fields.Char(string="General Order Notes")

    # ── Payment Terms, as printed ─────────────────────────────────────
    lgd_payment_terms = fields.Selection(
        LGD_PAYMENT_TERMS, string="Payment Terms",
        default='advance', required=True, tracking=True,
        help="The payment term printed on the Order Slip and every later "
             "document. Defaults to Advance on every order, website or "
             "offline. Separate from the accounting Payment Terms, which "
             "drives invoice due dates.")

    def _lgd_payment_terms_label(self):
        """The Payment Terms as the documents print it ("Upon Delivery").

        The reports need the label, not the stored key, and a QWeb template
        is the wrong place to unpack a selection - so it is done once here
        and both templates call this.
        """
        self.ensure_one()
        labels = dict(
            self._fields['lgd_payment_terms']._description_selection(self.env))
        return labels.get(self.lgd_payment_terms) or ''

    is_website = fields.Boolean(string="Is Website Order", default=False)
    order_source = fields.Selection(
        [('website', 'Website'), ('offline', 'Offline')],
        string="Order Source", copy=False,
        help="Where this order originated. Website orders sync status to the "
             "Augmont website API; offline orders are handled entirely in Odoo.")
    sdk_augmont_status = fields.Selection([
        ('Order Received', 'Order Received'),
        ('Diamond Booked', 'Diamond Booked'), 
        ('Confirmed', 'Confirmed'),
        ('Order Confirmed', 'Order Confirmed'), 
        ('Not available', 'Not available'),
        ('Cancelled', 'Cancelled'),
        ('Confirmation Pending', 'Confirmation Pending'),
        ('Availability Check', 'Availability Check'),
        ('In QC process', 'In QC process'),
        ('QC Fail', 'QC Fail'),
        ('Payment Pending', 'Payment Pending'),
        ('Payment Completed', 'Payment Completed'),
        ('Dispatched', 'Dispatched'),
        ('Return of Order', 'Return of Order'),
        ('Re - Dispatched', 'Re - Dispatched'),
        ('Delivered', 'Delivered'),
        ('Order Completed', 'Order Completed'),
    ], string='Order Status', compute='_compute_order_status_from_lines', store=True, 
       readonly=False, tracking=True, default='Order Received')
    
    is_fully_paid = fields.Boolean(string="Fully Paid", compute="_compute_is_fully_paid", store=True,default=False)

    #   1. Hide the {Save} button once the user has finalised all line statuses.
    #   2. Freeze the Availability column so no further edits are possible.
    all_lines_final = fields.Boolean(
        string='All Lines Final',
        compute='_compute_all_lines_final',
        store=True,
    )

    @api.depends('order_line.availability_status')
    def _compute_all_lines_final(self):
        """True when every order line with a product is 'confirmed' or 'cancelled'.
        MELEE child parcel lines (those with melee_parent_line_id set) are excluded
        from this check — only the parent summary line represents the MELEE request.
        """
        for order in self:
            # Exclude MELEE child parcel lines; only parent lines and LGD lines count
            lines = order.order_line.filtered(lambda l: l.product_id and not l.melee_parent_line_id)
            if not lines:
                order.all_lines_final = False
            else:
                order.all_lines_final = all(
                    l.availability_status in ('confirmed', 'cancelled', 'replaced')
                    for l in lines
                )

    utr_number = fields.Char('UTR Number', tracking=True)
    courier_partner_name = fields.Char('Courier Partner Name', tracking=True)
    tracking_number = fields.Char('Tracking Number', tracking=True)
    tracking_url = fields.Char(string='Tracking Url' , tracking=True)
    
    @api.depends('order_line.availability_status', 'state')
    def _compute_order_status_from_lines(self):
        """
        Compute Invoice-level Order Status from order line availability_status values.
        PRIORITY (highest → lowest):
          C1   Delivered / Order Completed – C1-active ⊆ {delivered,
               order_completed}; 'Delivered' when any line is still merely
               delivered, 'Order Completed' once none is.
          C2   Dispatched – at least 1 in {dispatched, re_dispatched,
               return_of_order}. All three mean goods are with the courier,
               so the invoice reads 'Dispatched' for any of them; which of
               the three a given stone is at stays on the LINE.
          C3   Payment Completed – C3-active == {payment_completed}
          C4   In QC process    – at least 1 in_qc_process
          C5   Availability Check – at least 1 not_available OR at least 1 qc_fail
          C6   Order Confirmed  – at least 1 payment_pending AND at least 1 confirmed
          C7   Payment Pending  – C7-active == {payment_pending}
          C8   Confirmation Pending – at least 1 confirmed AND at least 1 diamond_booked
          C9   Order Confirmed  – C9-active == {confirmed}
          C10  Order Received   – at least 1 diamond_booked
          C11  Cancelled        – all statuses == {cancelled}

        ANTI-RECURSION GUARD (_in_compute_augmont_status)
        ─────────────────────────────────────────────────
        Assigning order.sdk_augmont_status triggers SaleOrder.write(), which
        normally calls _safe_write_augmont_status() and re-syncs lines, which
        triggers this compute again → infinite recursion.
        We run with _in_compute_augmont_status=True so write() takes a
        fast SQL-only path and skips the line sync.
        """

        # C1 (Order Completed) only skips lines that can never move again.
        # Anything still in flight or still needing a decision MUST keep the
        # invoice out of Order Completed — an invoice carrying a QC Fail line
        # was reading as complete because qc_fail was skipped here.
        # Blocking: not_available, in_qc_process, qc_fail, payment_pending,
        # dispatched, re_dispatched, return_of_order (the last was already
        # absent from this set, so it already blocked).
        # 'cancelled' stays skipped: 'replaced' is normalised to it below, and
        # a replaced line is the normal resolution of a QC Fail, so blocking it
        # would mean no replaced order could ever complete.
        C1_IGNORE = frozenset([
            'diamond_booked', 'confirmed', 'cancelled', 'payment_completed',
        ])
        # C3: ignore diamond_booked / confirmed / qc_fail / not_available / cancelled
        C3_IGNORE = frozenset([
            'diamond_booked', 'confirmed', 'qc_fail', 'not_available', 'cancelled',
        ])
        # C7: ignore cancelled / not_available / qc_fail / diamond_booked / confirmed
        # 'delivered' and 'order_completed' are ignored here too: now that C1 no
        # longer swallows payment_pending, a part-delivered part-unpaid invoice
        # reaches C7, and without them it fell through to the Order Received
        # fallback instead of reading Payment Pending.
        C7_IGNORE = frozenset([
            'cancelled', 'not_available', 'qc_fail', 'diamond_booked', 'confirmed',
            'payment_completed', 'delivered', 'order_completed',
        ])
        # C9: ignore everything except confirmed (and diamond_booked)
        C9_IGNORE = frozenset([
            'not_available', 'cancelled', 'in_qc_process', 'qc_fail',
            'payment_completed', 'dispatched', 'return_of_order',
            're_dispatched', 'delivered', 'order_completed', 'diamond_booked',
        ])
        # Logistics statuses used in C2
        LOGISTICS = frozenset(['dispatched', 'return_of_order', 're_dispatched'])

        for order in self.with_context(_in_compute_augmont_status=True):

            if isinstance(order.id, int):
                order.env.cr.execute(
                    "SELECT sdk_augmont_status FROM sale_order WHERE id = %s",
                    (order.id,)
                )
                _row = order.env.cr.fetchone()

                _db_old_status = _row[0] if _row else False
            else:
                _db_old_status = False

            # MELEE child parcel lines (those with melee_parent_line_id set) are excluded
            # from invoice-level status computation. Only the parent MELEE summary line
            # (is_melee_parent=True) represents the full MELEE request for status purposes.
            lines = order.order_line.filtered(lambda l: l.availability_status and not l.melee_parent_line_id)
            if not lines:
                order.sdk_augmont_status = 'Order Received'
                _logger.info("📊 Order %s: no lines → Order Received", order.name)
                continue

            # A 'replaced' line is inactive exactly like a 'cancelled' one, so
            # normalise it to 'cancelled' here — every rule below already keys on
            # 'cancelled', so no rule needs to know about 'replaced'.
            #
            # 'memo_returned' is normalised the same way, and for the same
            # reason: it is a terminal status (it is in _LGD_DEAD_LINE_STATUSES
            # alongside 'cancelled' and 'replaced'), the stone has gone back to
            # the vault and that line can never move again. Without this, an
            # order whose other lines were all Order Completed fell through
            # every rule — 'memo_returned' is in none of the C*_IGNORE sets, so
            # C1's active set was {order_completed, memo_returned}, which is not
            # a subset of {delivered, order_completed} — and landed on the
            # 'Order Received' fallback, which also meant no green ribbon.
            _LGD_INACTIVE_AS_CANCELLED = ('replaced', 'memo_returned')

            def _norm(s):
                return 'cancelled' if s in _LGD_INACTIVE_AS_CANCELLED else s
            all_statuses = {_norm(s) for s in lines.mapped('availability_status')}
            all_statuses.discard(False)

            if not all_statuses:
                order.sdk_augmont_status = 'Order Received'
                continue

            # ── Derived active sets ───────────────────────────────────────
            def active_set(ignore):
                """Return set of unique statuses after filtering out ignore-set."""
                return {
                    _norm(l.availability_status) for l in lines
                    if _norm(l.availability_status) not in ignore
                } - {False}

            c1_active = active_set(C1_IGNORE)   # only delivered / order_completed remain
            c3_active = active_set(C3_IGNORE)   # payment flow 
            c7_active = active_set(C7_IGNORE)   # payment_pending + in-flight only
            c9_active = active_set(C9_IGNORE)   # only confirmed remains

            _logger.info(
                "📊 Order %s: All=%s | C1=%s | C3=%s | C7=%s | C9=%s",
                order.name, all_statuses, c1_active, c3_active, c7_active, c9_active
            )

            # ── Odoo cancel early exit ────────────────────────────────────
            if order.state == 'cancel':
                order.sdk_augmont_status = 'Cancelled'
                _logger.info("❌ Odoo cancel state → Cancelled")
                continue

            # ── C1: Delivered / Order Completed ───────────────────────────
            # Every line that can still move has arrived. Which of the two
            # end states it is depends on how far the last line got:
            #   'delivered'       - the stones are with the customer.
            #   'order_completed' - the order is closed out behind that.
            # They used to collapse into a single 'Order Completed', so an
            # order whose lines all read Delivered announced itself as
            # completed. Delivered is now reported in its own right (and
            # carries its own ribbon); Order Completed is kept for the case
            # where nothing is merely delivered any more.
            if c1_active and c1_active <= {'delivered', 'order_completed'}:
                if 'delivered' in c1_active:
                    order.sdk_augmont_status = 'Delivered'
                    _logger.info("✅ C1: Delivered")
                else:
                    order.sdk_augmont_status = 'Order Completed'
                    _logger.info("✅ C1: Order Completed")

            # ── C2: logistics ─────────────────────────────────────────────
            elif all_statuses & LOGISTICS:
                order.sdk_augmont_status = 'Dispatched'
                _logger.info("✅ C2: Dispatched")

            # ── C3: Payment Completed ─────────────────────────────────────
            # All payment-flow lines = payment_completed
            elif c3_active and c3_active == {'payment_completed'}:
                order.sdk_augmont_status = 'Payment Completed'
                _logger.info("✅ C3: Payment Completed")

            # ── C4: In QC process ─────────────────────────────────────────
            # At least one line is still in QC — takes priority over C5-C11.
            # Invoice stays "In QC process" until every QC line moves forward.
            elif 'in_qc_process' in all_statuses:
                order.sdk_augmont_status = 'In QC process'
                _logger.info("✅ C4: In QC process")

            # ── C5: Availability Check ────────────────────────────────────
            # At least one not_available OR at least one qc_fail
            elif 'not_available' in all_statuses or 'qc_fail' in all_statuses:
                order.sdk_augmont_status = 'Availability Check'
                _logger.info("✅ C5: Availability Check (not_available/qc_fail present)")

            # ── C6: Order Confirmed (mixed payment_pending + confirmed) ────
            # At least 1 payment_pending AND at least 1 confirmed
            elif 'payment_pending' in all_statuses and 'confirmed' in all_statuses:
                order.sdk_augmont_status = 'Order Confirmed'
                _logger.info("✅ C6: Order Confirmed (payment_pending + confirmed mix)")

            # ── C7: Payment Pending ───────────────────────────────────────
            # All active  = payment_pending
            elif c7_active and c7_active == {'payment_pending'}:
                order.sdk_augmont_status = 'Payment Pending'
                _logger.info("✅ C7: Payment Pending")

            # ── C8: Confirmation Pending ──────────────────────────────────
            # At least 1 confirmed AND at least 1 diamond_booked
            elif 'confirmed' in all_statuses and 'diamond_booked' in all_statuses:
                order.sdk_augmont_status = 'Confirmation Pending'
                _logger.info("✅ C8: Confirmation Pending (confirmed + diamond_booked)")

            # ── C9: Order Confirmed ───────────────────────────────────────
            # After ignoring all non-confirmed/non-diamond statuses, only confirmed remains
            # (covers: all-confirmed, or confirmed + cancelled, or confirmed + not_available)
            elif c9_active and c9_active == {'confirmed'}:
                order.sdk_augmont_status = 'Order Confirmed'
                _logger.info("✅ C9: Order Confirmed (all active = confirmed)")

            # ── C10: Order Received ───────────────────────────────────────
            # At least 1 diamond_booked (and nothing triggers earlier conditions)
            elif 'diamond_booked' in all_statuses:
                order.sdk_augmont_status = 'Order Received'
                _logger.info("✅ C10: Order Received (diamond_booked present)")

            # ── C11: Cancelled ────────────────────────────────────────────
            # Every single line is cancelled
            elif all_statuses == {'cancelled'}:
                order.sdk_augmont_status = 'Cancelled'
                _logger.info("✅ C11: Cancelled (all lines cancelled)")

            # ── Fallback ──────────────────────────────────────────────────
            else:
                order.sdk_augmont_status = 'Order Received'
                _logger.info("⚠️ Fallback → Order Received (unmatched: %s)", all_statuses)

            _logger.info("   📊 Final Status: %s", order.sdk_augmont_status)

            # ── Odoo → Website sync from within compute ───────────────────
            # Uses _db_old_status read at the TOP of this loop iteration
            # (before any assignment could overwrite the DB value).
            if (not order.env.context.get('from_website_api')
                    and not order.env.context.get('no_recompute')
                    and not order.env.context.get('dispatch_validation')
                    and not order.env.context.get('skip_api_sync')
                    and not order.env.context.get('install_mode')
                    and isinstance(order.id, int)):
                try:
                    new_status = order.sdk_augmont_status
                    if new_status and new_status != _db_old_status:
                        _logger.info(
                            "🌐 [COMPUTE→WEBSITE] Order %s: %s → %s",
                            order.name, _db_old_status, new_status
                        )
                        order._call_augmont_status_api(new_status, _db_old_status)
                except Exception as _api_err:
                    _logger.error(
                        "❌ [COMPUTE→WEBSITE] API sync error for %s: %s",
                        order.name, _api_err
                    )

        
    def action_update_utr_to_augmont(self):
        """
        Send UTR number to Augmont API
        """
        for order in self:
            if not order.sdk_augmont_number:
                raise UserError(f"No Augmont invoice number found for order {order.name}")
            
            if not order.utr_number:
                raise UserError(f"No UTR number to update for order {order.name}")
    
            Param = self.env['ir.config_parameter'].sudo()
            url = (Param.get_param('base_augmont_url') or '').rstrip('/')
            url = f"{url}/api/v1/odoo/utr-tracking/update"
            headers = lgd_api_auth_headers(self.env)
            
            current_user = self.env.user
            if order.sdk_augmont_status == "Payment Completed":
                payload = {
                    "invoiceNumber": order.sdk_augmont_number,
                    "trackingUpdates": {
                        "utrNumber": order.utr_number
                    },
                    "user": {
                        "firstName": current_user.partner_id.name.split()[0] if current_user.partner_id.name else "Admin",
                        "lastName": current_user.partner_id.name.split()[-1] if len(current_user.partner_id.name.split()) > 1 else "User",
                        "email": current_user.email or "admin@example.com",
                        "mobileNumber": current_user.partner_id.phone or "9876543210"
                    }
                }
            
            elif order.sdk_augmont_status == "Dispatched" or "Re - Dispatched":
                payload = {
                    "invoiceNumber": order.sdk_augmont_number,
                    "trackingUpdates": {
                        "courierPartnerName": order.courier_partner_name,
                        "trackingNumber": order.tracking_number,
                    },
                    "user": {
                        "firstName": current_user.partner_id.name.split()[0] if current_user.partner_id.name else "Admin",
                        "lastName": current_user.partner_id.name.split()[-1] if len(current_user.partner_id.name.split()) > 1 else "User",
                        "email": current_user.email or "admin@example.com",
                        "mobileNumber": current_user.partner_id.phone or "9876543210"
                    }
                }
            
            _logger.info("Updating UTR %s for invoice %s", order.utr_number, order.sdk_augmont_number)
            
            try:
                log_api(OUT, "POST %s" % url, payload, headers=headers,
                        env=self.env)
                response = requests.post(url,headers=headers, json=payload, timeout=15)
                log_api(OUT, "POST %s" % url, payload, env=self.env,
                        response=getattr(response, "text", None),
                        status=getattr(response, "status_code", None))
                
                if response.status_code == 200:
                    res_json = response.json()
                    _logger.info("UTR updated successfully: %s", res_json)
                    order.message_post(
                        body=f"UTR number {order.utr_number} successfully sent to Augmont",
                        subject="UTR Update Success"
                    )
                    return res_json
                else:
                    error_msg = f"API error: {response.status_code} - {response.text}"
                    _logger.error(error_msg)
                    raise UserError(error_msg)
                    
            except requests.RequestException as e:
                error_msg = f"Failed to update UTR: {str(e)}"
                _logger.exception(error_msg)
                raise UserError(error_msg)
    
    # The fiscal position each GST treatment implies. It is what actually
    # swaps CGST + SGST for IGST: the treatment flag only labels the slip.
    LGD_GST_FISCAL_POSITIONS = {
        'within_maharashtra': 'Within Maharashtra',
        'outside_maharashtra': 'Inter State',
    }

    def _lgd_gst_fiscal_position(self):
        self.ensure_one()
        FiscalPosition = self.env['account.fiscal.position'].sudo()
        name = self.LGD_GST_FISCAL_POSITIONS.get(self.gst_treatment)
        fiscal_position = FiscalPosition.search([
            ('name', '=', name),
            ('company_id', '=', self.company_id.id),
        ], limit=1) if name else FiscalPosition.browse()
        if name and not fiscal_position:
            _logger.warning(
                "Order %s: no fiscal position named %r exists for "
                "company %s, so its taxes stay unmapped and an "
                "inter-state sale will book CGST+SGST.",
                self.name, name, self.company_id.display_name)
        return fiscal_position

    def _lgd_apply_gst_fiscal_position(self):
        for order in self:
            order.fiscal_position_id = order._lgd_gst_fiscal_position().id or False
            order._lgd_remap_line_taxes()

    @api.depends('gst_treatment')
    def _compute_fiscal_position_id(self):
        super()._compute_fiscal_position_id()
        for order in self:
            customer = order.partner_id.commercial_partner_id
            if not (order.gst_treatment and customer.country_id.code == 'IN'):
                continue
            company_order = order.with_company(order.company_id)
            if (company_order.partner_id.property_account_position_id
                    or company_order.partner_shipping_id.property_account_position_id):
                continue
            fiscal_position = order._lgd_gst_fiscal_position()
            if fiscal_position:
                order.fiscal_position_id = fiscal_position

    def _lgd_remap_line_taxes(self):
        """Put the fiscal position's taxes back on the lines.

        Setting fiscal_position_id alone does not move an existing line off
        1.5% GST: tax_id is stored and already written, so Odoo does not
        recompute it. The line then keeps CGST + SGST while the order header
        says Inter State, and the invoice made from it books the intra-state
        split - which is what printed CGST/SGST on an out-of-Maharashtra Tax
        Invoice while the Order Slip, reading gst_treatment, said IGST.

        Taxes are rebuilt from the product rather than mapped from whatever
        the line holds, so switching the treatment back and forth lands on
        the same answer each way.
        """
        for order in self:
            # A cancelled or locked order is not ours to re-price, and a line
            # already on an invoice must keep the tax that invoice booked.
            if order.state == 'cancel' or order.locked:
                continue
            company = order.company_id
            fiscal_position = order.fiscal_position_id
            for line in order.order_line:
                if line.display_type or not line.product_id:
                    continue
                if line.qty_invoiced:
                    continue
                taxes = line.product_id.taxes_id.filtered(
                    lambda t: t.company_id == company)
                mapped = fiscal_position.map_tax(taxes) if fiscal_position else taxes
                if set(mapped.ids) != set(line.tax_id.ids):
                    line.tax_id = [(6, 0, mapped.ids)]

    @api.onchange('gst_treatment')
    def _onchange_gst_treatment(self):
        self._lgd_apply_gst_fiscal_position()
    
    
    def action_open_add_product_wizard(self):
        self.ensure_one()
        return {
            'name': "Add Product by Number",
            'type': 'ir.actions.act_window',
            'res_model': 'sale.order.add.product.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_order_id': self.id,
                'default_name': '[NEW]',
                'default_is_storable': True,
                'default_route_ids': [(6, 0, [1, 5])],
            },
        }
    
    def _track_subtype(self, init_values):
        price_only_fields = {'amount_total', 'amount_untaxed', 'amount_tax'}
        if init_values and set(init_values.keys()) <= price_only_fields:
            return False  # suppress the amount tracking message
        return super()._track_subtype(init_values)

    def _lock_order_lines_or_raise(self):
        """Take a row-level lock on this order's lines so two Cancel operations
        (or any concurrent status change) cannot interleave. NOWAIT => fail fast
        with a friendly message instead of blocking the request."""
        self.ensure_one()
        try:
            self.env.cr.execute(
                "SELECT id FROM sale_order_line WHERE order_id = %s FOR UPDATE NOWAIT",
                (self.id,),
            )
        except psycopg2.OperationalError:
            # LockNotAvailable (someone else holds the lock)
            raise UserError(_(
                "This order is being updated by another user right now. "
                "Please wait a moment and try again."
            ))

    def _relevant_status_lines(self):
        """Lines the order-status compute considers (skip MELEE child parcels
        and lines with no availability status)."""
        return self.order_line.filtered(
            lambda l: l.availability_status and not l.melee_parent_line_id
        )

    def action_cancel_unavailable_lines(self):
        """Header 'Cancel' button (draft only).

        Every order line must be 'Diamond Booked' or 'Not available', else we
        refuse. Augmont's API rejects a direct Diamond Booked -> Cancelled
        transition, so we go in two committed steps:

          1. Diamond Booked -> Not available, then flush + commit. The commit
             persists the change so the status recompute fires the Augmont API
             ('Not available') AND the chatter records this as its own stage.
          2. Not available -> Cancelled for every line, then flush + commit,
             firing the Augmont API ('Cancelled') and a second chatter stage.
          3. Cancel the order itself, so state becomes 'cancel' and the
             statusbar reads Cancelled rather than staying on Draft Order.

        Race handling: because each cr.commit() releases row locks, we (re)take
        a FOR UPDATE lock on the lines and (re)validate their statuses from the
        DB before every write. If a concurrent process changed a line in
        between, we abort cleanly instead of pushing an invalid transition.
        """
        self.ensure_one()

        # ── Guard: only from draft (view hides it elsewhere; block direct calls) ──
        if self.state != 'draft':
            raise UserError(_("Cancel is only available while the order is in Draft."))

        # ── Lock + validate the starting state ──
        self._lock_order_lines_or_raise()
        lines = self._relevant_status_lines()
        # 'cancelled' belongs here too: a line the user has already set to
        # Cancelled is ALREADY at the destination, and refusing it left the
        # only route to cancelling the order closed - the order sat in draft
        # for ever with Order Status reading Cancelled. The step-1 re-check
        # below has always tolerated 'cancelled'; this guard simply never agreed with it.
        if not lines or any(
            l.availability_status not in
            ('diamond_booked', 'not_available', 'cancelled')
            for l in lines
        ):
            raise UserError(_(
                "Cancel is only allowed when ALL order lines are "
                "'Diamond Booked', 'Not available' or already 'Cancelled'."
                "\n\nThis order has line(s) in another status, so it cannot "
                "be cancelled."
            ))

        # ── Step 1: Diamond Booked -> Not available (a transition Augmont accepts) ──
        diamond_lines = lines.filtered(
            lambda l: l.availability_status == 'diamond_booked'
        )
        if diamond_lines:
            diamond_lines.write({'availability_status': 'not_available'})
            self.env.flush_all()
            # Line writes suppress the automatic push ("API via {Save} only"),
            # so push the intermediate 'Not available' to Augmont explicitly —
            # this is the transition Augmont accepts from 'Diamond Booked'.
            self.invalidate_recordset(['sdk_augmont_status'])
            self._call_augmont_status_api(self.sdk_augmont_status)
            self.env.cr.commit()   # persist the intermediate 'Not available' step
            # commit released our lock — re-lock and re-read fresh DB state.
            self.env.invalidate_all()
            self._lock_order_lines_or_raise()
            lines = self._relevant_status_lines()
            # After step 1 every relevant line should be 'not_available'. If a
            # concurrent process moved one somewhere else (e.g. re-booked), abort
            # rather than firing a wrong transition. Already-'cancelled' lines are
            # fine and simply skipped below.
            unexpected = lines.filtered(
                lambda l: l.availability_status not in ('not_available', 'cancelled', 'replaced')
            )
            if unexpected:
                raise UserError(_(
                    "The order changed while it was being cancelled "
                    "(a line is no longer 'Not available'). No further changes "
                    "were made — please review and try again."
                ))

        # ── Step 2: Not available -> Cancelled ──
        to_cancel = lines.filtered(lambda l: l.availability_status == 'not_available')
        if to_cancel:
            to_cancel.write({'availability_status': 'cancelled'})
            self.env.flush_all()
            # Explicitly push the final 'Cancelled' status to Augmont.
            self.invalidate_recordset(['sdk_augmont_status'])
            self._call_augmont_status_api(self.sdk_augmont_status)
            self.env.cr.commit()

        # ── Step 3: cancel the ORDER itself ──
        # Steps 1 and 2 only move the LINES. Odoo's own state is a separate
        # thing and nothing here touched it, so the order stayed in draft:
        # the statusbar still read "Draft Order", the Confirm button was
        # still live, and the only sign of the cancellation was the ribbon.
        # action_cancel is the existing override - it writes state='cancel'
        # through super() and pins sdk_augmont_status - so this reuses it
        # rather than writing the state by hand. Its result is returned
        # because Odoo answers with a wizard action when the order has a
        # posted invoice, and that has to reach the user.
        return self.action_cancel()

    def _lgd_check_destinations(self):
        """Refuse to confirm when a live stone's effective
        delivery destination has neither a street nor a city. Every failing
        stone is collected first (R6): the error lists them all, one pass,
        rather than stopping at the first."""
        problems = []
        for order in self:
            live_lines = order.order_line.filtered(
                lambda l: l.product_id
                and l.availability_status not in LGD_DEAD_STATUSES)
            for line in live_lines:
                dest = line.lgd_ship_address_eff
                if not (dest.street or dest.city):
                    problems.append(line._lgd_label())
        if problems:
            # Name the destination that is actually empty. The order form
            # shows a populated-looking "Shipping Address" even when the
            # platform sent something unusable (a bare company name, say),
            # so "no delivery address" reads as nonsense unless the message
            # says WHICH record is blank and where to go and fill it.
            blank = self.order_line.filtered(
                lambda l: l.product_id
                and l.availability_status not in LGD_DEAD_STATUSES
                and not (l.lgd_ship_address_eff.street
                         or l.lgd_ship_address_eff.city)
            ).mapped('lgd_ship_address_eff')
            where = ', '.join(blank.mapped('display_name')) or _('the customer')
            raise UserError(_(
                "These stones have no delivery address: %(stones)s.\n\n"
                "%(where)s has neither a street nor a city. Add one there, "
                "or set a delivery address on the order or on each stone.",
                stones=', '.join(problems), where=where))

    def _lgd_assign_oc_number(self):
        Series = self.env['lgd.doc.series']
        for order in self:
            if order.lgd_oc_number:
                continue
            order.sudo().lgd_oc_number = Series._lgd_next_number(
                'order_confirmation', order)

    def action_confirm(self):
        self._lgd_check_destinations()
        # The Order Confirmation number is issued here and nowhere else:
        # confirmation is the moment the channel is fixed, and every
        # later document on this order inherits that channel. Drawn
        # inside the same transaction as the confirmation itself, so a
        # confirmation that rolls back leaves no gap in the series.
        self._lgd_assign_oc_number()
        import time
        import datetime as _dt
        start_time = time.time()
        _logger.info(
            "=" * 70 + "\n"
            "✅ [SO CONFIRM] action_confirm called | %s | Orders: %s",
            _dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            ', '.join(o.name for o in self),
        )
        _logger.info("🔹 Starting action_confirm for %d sale orders", len(self))

        _logger.info("🔹 {Confirm} called — skipping status forcing")

        parent_start = time.time()
        # Pass skip_api_sync=True so that Odoo's internal state change (draft → sale)
        # does NOT trigger _compute_order_status_from_lines() → API call with
        # intermediate/wrong statuses (e.g. "Availability Check", "Order Received").
        # The API will be called exactly ONCE at the end of this method with "Confirmed".
        res = super(SaleOrder, self.with_context(skip_api_sync=True)).action_confirm()
        parent_time = time.time() - parent_start
        _logger.info("⏱ Parent action_confirm took %.2fs", parent_time)

        # Preload references once (avoid repeated env.ref lookups)
        ref_start = time.time()
        delivery_group = self.env.ref("__export__.res_groups_80_412e5ec9", raise_if_not_found=False)
        procurement_group = self.env.ref("__export__.res_groups_79_862f912f", raise_if_not_found=False)
        activity_type = self.env.ref("mail.mail_activity_data_todo")
        _logger.info("⏱ Reference loading took %.2fs", time.time() - ref_start)

        delivery_recipients, procurement_recipients = [], []
        delivery_partners, procurement_partners = [], []

        if delivery_group:
            delivery_partners = delivery_group.users.mapped("partner_id")
            delivery_recipients = [e for e in delivery_partners.mapped("email") if e]

        if procurement_group:
            procurement_partners = procurement_group.users.mapped("partner_id")
            procurement_recipients = [e for e in procurement_partners.mapped("email") if e]

        for order in self:
            order_start = time.time()
            _logger.info("⚙️ Processing Sale Order %s", order.name)

            # Send Custom Order Confirmation (PDF Only) Email to Customer
            template = self.env['mail.template'].search([
                ('name', '=', 'Custom Order Confirmation (PDF Only)'),
                ('model_id.model', '=', 'sale.order')
            ], limit=1)
            
            if template:
                try:
                    # ⚠️ CRITICAL: DO NOT add recipient_ids here.
                    email_values = {
                        'email_to': order.partner_id.email,
                        'email_from': self.env.user.email or self.env.company.email,
                    }
                    
                    # 1. Generate the email record in Odoo and capture its ID
                    mail_id = template.send_mail(order.id, force_send=False, email_values=email_values)
                    
                    if mail_id:
                        # 2. Instantly push ONLY this specific email to the SMTP server
                        self.env['mail.mail'].sudo().browse(mail_id).send()
                        _logger.info("✉️ Auto-Confirmation Email sent successfully to %s for Order: %s", order.partner_id.email, order.name)
                        
                except Exception as e:
                    _logger.error("❌ Failed to send Auto-Confirmation Email for Order: %s. Error: %s", order.name, str(e))

            order.action_send_product_to_api()
            # skip_api_sync is set by callers that confirm an order as a side
            # effect of something else - the auto-QC cascade and the
            # auto-confirm in the line write both do. They have already pushed,
            # or are about to, and honouring the flag here is what stops the same status going out twice.
            if self.env.context.get('skip_api_sync'):
                _logger.info(
                    "🔕 [CONFIRM] Status push skipped for %s (skip_api_sync)",
                    order.name)
            else:
                _logger.info("🌐 [CONFIRM] Sending current statuses to API for order %s", order.name)
                try:
                    order._call_augmont_status_api(order.sdk_augmont_status)
                except Exception as _api_err:
                    _logger.error(
                        "❌ [action_confirm] Augmont API call failed for %s: %s",
                        order.name, _api_err
                    )

            pickings = (order.picking_ids
                        if 'picking_ids' in order._fields
                        else self.env['stock.picking'])

            # 1️⃣ Assign picking type
            picking_start = time.time()
            picking_type_map = {"mumbai": 2, "surat": 14}
            picking_type_id = picking_type_map.get(order.location)
            # These are hardcoded picking-type IDs. Only apply the override when
            # the type actually belongs to the order's company (or is shared);
            # otherwise a stale/cross-company id (e.g. a type on an archived
            # duplicate company) raises a multi-company AccessError on confirm.
            # In that case keep the delivery's own warehouse picking type.
            pt = self.env['stock.picking.type'].sudo().browse(picking_type_id).exists() \
                if picking_type_id else False
            if pt and (not pt.company_id or pt.company_id.id == order.company_id.id):
                valid_pickings = pickings.filtered(lambda p: p.state not in ("done", "cancel"))
                valid_pickings.write({'picking_type_id': picking_type_id})
                for picking in valid_pickings:
                    _logger.info(
                        "✅ Updated picking %s to operation type %s for SO %s",
                        picking.name, picking_type_id, order.name
                    )
            elif picking_type_id:
                _logger.warning(
                    "⏭️ Skipping picking-type override for %s: type %s is not in "
                    "the order's company %s — keeping the warehouse default.",
                    order.name, picking_type_id, order.company_id.id)
            _logger.info("⏱ Picking type assignment took %.2fs", time.time() - picking_start)

            # 2️⃣ Remove unwanted moves
            moves_start = time.time()
            unwanted_moves = pickings.move_ids_without_package.filtered(
                lambda m: m.sale_line_id and m.sale_line_id.is_not_available
            )
            if unwanted_moves:
                move_ids = unwanted_moves.ids
                _logger.info("🗑 Removing %d unwanted stock moves for SO %s", len(move_ids), order.name)
                unwanted_moves._action_cancel()
                unwanted_moves.unlink()
            _logger.info("⏱ Unwanted moves removal took %.2fs", time.time() - moves_start)

            # 3️⃣ Notify delivery team (async mail queue)
            delivery_start = time.time()
            if delivery_recipients:
                subject = _("Sale Order %s confirmed — Follow up on material outward") % order.name
                body_html = Markup(f"""
                    <p>Dear Delivery Team,</p>
                    <p>The sale order <strong>{order.name}</strong> has been confirmed.</p>
                    <p>Please follow up on the material outward process.</p>
                """)

                if pickings:
                    first_picking = pickings[0]
                    first_picking.message_post(
                        subject=subject, 
                        body=body_html,
                        subtype_xmlid='mail.mt_note' 
                    )

            # 4️⃣ Handle zero stock products
            stock_start = time.time()
            zero_stock_products = order.order_line.filtered(
                lambda l: l.product_id.type == "consu" and l.product_id.qty_available <= 0
            ).mapped("product_id")

            if zero_stock_products and procurement_recipients:
                product_info = "".join(
                    f"<li><strong>{p.display_name}</strong> — Qty: {p.qty_available}</li>"
                    for p in zero_stock_products
                )
                body_html = Markup(f"""
                    <p>Dear Procurement Team,</p>
                    <p>The following products have zero or insufficient stock:</p>
                    <ul>{product_info}</ul>
                """)
                subject = "⚠️ Stock Alert: Zero On-hand Quantity"

    
                order.message_post(
                    subject=subject, 
                    body=body_html,
                    subtype_xmlid='mail.mt_note'
                )

            _logger.info("⏱ Zero stock handling took %.2fs", time.time() - stock_start)

            # Raise a vendor PO for each available (confirmed) stone line from
            # the line's own vendor — a PO is generated on confirm without needing
            # the standard MTO route or per-product vendor setup.
            order._auto_create_confirm_pos()

            _logger.info("⏱ Finished SO %s in %.2fs", order.name, time.time() - order_start)

        total_time = time.time() - start_time
        _logger.info("✅ Completed action_confirm for %d SOs in %.2fs", len(self), total_time)
        
        # Log if there's a significant time difference
        if total_time > 5:
            _logger.warning("⚠️ action_confirm took longer than expected. Check for:")
            _logger.warning("   - Database commit time")
            _logger.warning("   - Other workflow triggers")
            _logger.warning("   - Automated actions")
        
        return res

    @api.model
    def _lgd_inr_currency_id(self):
        """The INR currency id vendor POs are always raised in INR."""
        inr = self.env.ref('base.INR', raise_if_not_found=False) \
            or self.env['res.currency'].search([('name', '=', 'INR')], limit=1)
        return inr.id if inr else False

    def _auto_create_confirm_pos(self):
        """On confirm, raise a vendor PO for each available (confirmed) stone line
        from the line's own ``vendor_id`` — the same direct-create pattern the
        Replacement flow uses, so a PO is generated without the standard MTO route
        or per-product vendor pricing. One PO per vendor; idempotent (a product
        already on a live PO for this order+vendor is skipped)."""
        self.ensure_one()
        # Raising the vendor PO is a system action; run it sudo so it works no
        # matter who confirms the order (e.g. LGD Sales has no purchase access).
        PO = self.env['purchase.order'].sudo()
        POL = self.env['purchase.order.line'].sudo()
        has_sale_link = 'sale_line_id' in POL._fields
        lines = self.order_line.filtered(
            lambda l: l.availability_status == 'confirmed'
            and l.vendor_id and l.product_id and not l.display_type
            and not l.is_replaced and (l.product_uom_qty or 0) > 0)
        if not lines:
            return
        # One PO per vendor, created within THIS run. We must NOT match existing
        # POs by origin=name: order names are reused in this DB, so an old order's
        # PO with the same name would wrongly satisfy the dedup and suppress this
        # order's PO. Dedup precisely by the sale line instead.
        po_by_vendor = {}
        for line in lines:
            vendor = line.vendor_id
            if has_sale_link:
                already = POL.search([
                    ('sale_line_id', '=', line.id),
                    ('order_id.state', '!=', 'cancel'),
                ], limit=1)
            else:
                already = POL.search([
                    ('order_id.origin', '=', self.name),
                    ('order_id.partner_id', '=', vendor.id),
                    ('order_id.state', '!=', 'cancel'),
                    ('product_id', '=', line.product_id.id),
                ], limit=1)
            if already:
                continue
            po = po_by_vendor.get(vendor.id)
            if not po:
                po = PO.create({
                    'partner_id': vendor.id,
                    'origin': self.name,
                    'location': self.location,
                    'order_number': self.sdk_augmont_number,
                    # Raise the PO in the Sale Order's own currency (the RFQ
                    # currency for offline orders — USD or INR), so a USD-priced
                    # order shows Currency = USD and reveals the Bank Rate. Falls
                    # back to INR if the SO has no currency.
                    'currency_id': self.currency_id.id or self._lgd_inr_currency_id(),
                })
                po_by_vendor[vendor.id] = po
            cost = (line.product_id.standard_price
                    or line.product_template_id.final_price
                    or line.price_unit)
            po_vals = {
                'order_id': po.id,
                'product_id': line.product_id.id,
                'name': line.product_id.name,
                'product_qty': line.product_uom_qty or 1,
                'price_unit': cost,
                'date_planned': fields.Datetime.now(),
                'stone_type': line.product_template_id.stone_type or line.stone_type,
                'stone_certification_type': line.stone_certification_type,
            }
            # Seed the PO's "Per ct. Rate" from the Sale line's Procurement
            # Price/carat (set by Procurement on the order before confirming).
            ppc = getattr(line, 'procurement_price_per_carat', 0.0)
            if ppc:
                po_vals['rate_usd'] = ppc
            if has_sale_link:
                po_vals['sale_line_id'] = line.id
            po_line = POL.create(po_vals)
            discount, days = po_line._get_vendor_terms(vendor)
            po_line.write({'discount_percent': discount, 'payment_days': days})
        for vendor_id, po in po_by_vendor.items():
            # No vendor name, and the entry is hidden from the Sales roles
            # (lgd_mail_message_price_audit_rule): Sales must not learn which vendor supplies the stones.
            message = self.message_post(body=_(
                "Purchase order %(po)s raised.", po=po.name))
            if message:
                # sudo: the confirming user may be in a Sales role, and the rule would stop them flagging their own entry.
                message.sudo().write({'lgd_is_price_audit': True})

    def action_mark_not_available(self):
        """
        Mark order as 'Not available' when products cannot be procured.
        Allowed from: Diamond Booked, Confirmed
        Result: Status changes to 'Not available', then auto-cancels
        """
        for order in self:
            _logger.info(
                "⚠️ Marking as Not available | Order: %s | Current: %s",
                order.name,
                order.sdk_augmont_status
            )
            
            # Validate current status
            if order.sdk_augmont_status not in ['Diamond Booked', 'Confirmed']:
                raise UserError(
                    _(
                        "Cannot mark as 'Not available'\n\n"
                        "Current status: %s\n\n"
                        "This action is only allowed from:\n"
                        "  • Diamond Booked\n"
                        "  • Confirmed"
                    ) % order.sdk_augmont_status
                )
            
            # Update to Not available
            order.write({'sdk_augmont_status': 'Not available'})
            
            order.message_post(
                body=_("Order marked as <b>Not available</b> by %s<br/>Reason: Products cannot be procured") % self.env.user.name,
                subject="Order Not Available"
            )
            
            # Sync with API
            try:
                order._call_augmont_status_api('Not available')
                _logger.info("✅ Augmont API synced | Order: %s | Status: Not available", order.name)
            except Exception as e:
                _logger.error(
                    "❌ Augmont API sync failed | Order: %s | Status: Not available | Error: %s",
                    order.name, e
                )
                # Create retry record
                self.env['augmont.api.retry'].create({
                    'sale_order_id': order.id,
                    'status': 'Not available',
                    'error_message': str(e),
                })
            
            # Auto-cancel after marking as not available
            _logger.info("🔄 Auto-cancelling order after 'Not available' | Order: %s", order.name)
            order.write({'sdk_augmont_status': 'Cancelled'})
            
            order.message_post(
                body=_("Order automatically <b>Cancelled</b> as products are not available"),
                subject="Order Cancelled"
            )
            
            try:
                order._call_augmont_status_api('Cancelled')
                _logger.info("✅ Augmont API synced | Order: %s | Status: Cancelled", order.name)
            except Exception as e:
                _logger.error("❌ Augmont API sync failed | Order: %s | Status: Cancelled | Error: %s", order.name, e)
        
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Order Marked as Not Available'),
                'message': _('The order has been marked as not available and cancelled.'),
                'type': 'warning',
                'sticky': False,
            }
        }

    def action_cancel(self):
        """
        Override action_cancel to:
        1. Update ALL order line availability_status to 'cancelled'
        2. Call Odoo parent cancel (sets state to 'cancel')
        3. Set sdk_augmont_status to 'Cancelled'
        
        NOTE: In Odoo 18, clicking Cancel button calls sale.order/action_cancel directly
        (no wizard). This override handles that path.
        """
        for order in self:
            _logger.info("🚨 CANCEL ACTION TRIGGERED for order %s", order.name)
            
            # Update ALL line statuses to 'cancelled'
            for line in order.order_line:
                old_status = line.availability_status
                line.write({'availability_status': 'cancelled'})
                _logger.info(
                    "❌ CANCEL: Line %s | %s → 'cancelled'",
                    line.order_number or line.product_id.name,
                    old_status
                )
        
        # Call parent to handle Odoo's cancel logic (sets state → 'cancel')
        result = super(SaleOrder, self).action_cancel()

        for order in self:
            if order.state != 'cancel':
                _logger.info(
                    "⏸️ CANCEL: Order %s is still %r - Odoo asked for the "
                    "cancellation wizard, so the status is left alone until "
                    "it comes back confirmed.", order.name, order.state)
                continue
            # Use invalidate + direct write to ensure compute doesn't overwrite
            order.invalidate_recordset(['sdk_augmont_status'])
            order.write({'sdk_augmont_status': 'Cancelled'})
            _logger.info("❌ CANCEL: Order %s → sdk_augmont_status: Cancelled", order.name)

        return result

    def _cancellation_can_be_requested(self):
        self.ensure_one()
        if self.state == 'cancel':
            raise UserError(_("This order is already cancelled."))
        if self.cancel_request_state == 'pending':
            raise UserError(_(
                "A cancellation request is already pending approval for this "
                "order. Ask a Sales Manager to review it."))
        if self.cancel_request_state == 'approved':
            raise UserError(_(
                "This order's cancellation was already approved."))

    def action_open_cancel_request_wizard(self):
        """Sales button: open the reasons-and-comment prompt."""
        self.ensure_one()
        self._cancellation_can_be_requested()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Request Cancellation'),
            'res_model': 'sale.order.cancel.request.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_order_id': self.id},
        }

    def _apply_cancel_request(self, reasons, comment):
        """Record the request and notify the Sales Manager group.
        Called by the request wizard; not from the UI directly."""
        self.ensure_one()
        self._cancellation_can_be_requested()
        if not reasons:
            raise UserError(_("Select at least one cancellation reason."))
        self.sudo().write({
            'cancel_request_state': 'pending',
            'cancel_reason_ids': [(6, 0, reasons.ids)],
            'cancel_comment': comment or False,
            'cancel_requested_by_id': self.env.uid,
            'cancel_requested_on': fields.Datetime.now(),
            # Wipe any previous decision fields so a rejected-then-refiled
            # request does not still show the old approver/rejection.
            'cancel_approved_by_id': False,
            'cancel_approved_on': False,
            'cancel_rejection_reason': False,
        })
        body = _("Cancellation requested - %s") % ', '.join(reasons.mapped('name'))
        if comment:
            body += Markup("<br/>") + comment
        self.sudo().message_post(body=body)
        self._notify_cancel_approvers(reasons, comment)
        return True

    def _notify_cancel_approvers(self, reasons, comment):
        """Send a chatter message + activity to LGD Sales Manager users so a
        pending request never sits unseen."""
        self.ensure_one()
        manager_group = self.env.ref(
            'contact_stage_bar.group_lgd_sales_manager',
            raise_if_not_found=False)
        if not manager_group:
            return
        managers = manager_group.users
        if not managers:
            return
        partners = managers.mapped('partner_id')
        body = Markup(
            "<p>Cancellation approval requested for <strong>%s</strong>.</p>"
            "<p><strong>Reasons:</strong> %s</p>"
        ) % (self.name, ', '.join(reasons.mapped('name')))
        if comment:
            body += Markup("<p><strong>Comment:</strong> %s</p>") % comment
        self.sudo().message_post(
            body=body,
            subject=_("Cancellation approval requested — %s") % self.name,
            message_type='notification',
            subtype_xmlid='mail.mt_comment',
            partner_ids=partners.ids,
        )
        activity_type = self.env.ref('mail.mail_activity_data_todo',
                                     raise_if_not_found=False)
        if not activity_type:
            return
        summary = _("Review cancellation request from %s") % (
            self.cancel_requested_by_id.name or self.env.user.name)
        note = Markup(
            "<p>Reasons: %s</p>"
        ) % ', '.join(reasons.mapped('name'))
        if comment:
            note += Markup("<p>Comment: %s</p>") % comment
        for mgr in managers:
            self.sudo().activity_schedule(
                'mail.mail_activity_data_todo',
                summary=summary,
                note=note,
                user_id=mgr.id,
            )

    def _check_cancel_approver(self):
        """Approve/Reject are Sales-Manager-or-admin only."""
        self.ensure_one()
        u = self.env.user
        if u.has_group('base.group_system') \
           or u.has_group('contact_stage_bar.group_lgd_sales_manager'):
            return
        raise UserError(_(
            "Only LGD Sales Manager (or an administrator) can act on a "
            "cancellation request."))

    def action_approve_cancellation(self):
        """Manager button: approve → hard cancel under sudo."""
        self.ensure_one()
        self._check_cancel_approver()
        if self.cancel_request_state != 'pending':
            raise UserError(_("No pending cancellation request to approve."))
        self.sudo().write({
            'cancel_request_state': 'approved',
            'cancel_approved_by_id': self.env.uid,
            'cancel_approved_on': fields.Datetime.now(),
            'cancel_rejection_reason': False,
        })
        self.sudo().message_post(body=_("Cancellation approved by %s.")
                                 % self.env.user.name)
        # Close the manager's pending Todo, if any.
        self._close_cancel_approval_activities()

        self.sudo().with_context(
            skip_availability_check=True,
        ).action_cancel()
        return True

    def action_open_cancel_reject_wizard(self):
        """Manager button: open the reject prompt."""
        self.ensure_one()
        self._check_cancel_approver()
        if self.cancel_request_state != 'pending':
            raise UserError(_("No pending cancellation request to reject."))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Reject Cancellation Request'),
            'res_model': 'sale.order.cancel.reject.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_order_id': self.id},
        }

    def _apply_cancel_rejection(self, rejection_reason):
        """Record the rejection. Called by the reject wizard; not from the UI."""
        self.ensure_one()
        self._check_cancel_approver()
        if self.cancel_request_state != 'pending':
            raise UserError(_("No pending cancellation request to reject."))
        if not (rejection_reason or '').strip():
            raise UserError(_("Enter a rejection reason."))
        self.sudo().write({
            'cancel_request_state': 'rejected',
            'cancel_approved_by_id': self.env.uid,
            'cancel_approved_on': fields.Datetime.now(),
            'cancel_rejection_reason': rejection_reason,
        })
        body = Markup(_("Cancellation request rejected by %s.")) % self.env.user.name
        body += Markup("<br/>") + rejection_reason
        self.sudo().message_post(body=body)
        self._close_cancel_approval_activities()
        return True

    def _close_cancel_approval_activities(self):
        """Mark the Sales Manager Todo activities as done once we act."""
        self.ensure_one()
        acts = self.sudo().activity_ids.filtered(
            lambda a: a.summary and a.summary.startswith('Review cancellation request'))
        if acts:
            acts.action_feedback(feedback=_("Handled by %s") % self.env.user.name)

    @api.depends('payment_ids')
    def _compute_payment_count(self):
        for order in self:
            order.payment_count = len(order.payment_ids)
    
    @api.depends('payment_ids.state', 'payment_ids.amount', 'amount_total')
    def _compute_is_fully_paid(self):
        for order in self:
            paid_payments = order.payment_ids.sudo().filtered(
                lambda p: p.state == 'in_process') 
            total_paid = sum(paid_payments.mapped('amount'))
            order.is_fully_paid = total_paid >= order.amount_total and bool(paid_payments)
            print(order.is_fully_paid,"order.is_fully_paid")
    
    def create_sale_payment(self):
        for order in self:
            payment_vals = {
                'partner_id': order.partner_id.id,
                'amount': order.amount_total,
                'payment_type': 'inbound',
                'payment_method_id': order.env.ref('account.account_payment_method_manual_in').id,
                'partner_type': 'customer',
                'journal_id': order.env['account.journal'].search([('type', '=', 'bank')], limit=1).id,
                'date': fields.Date.today(),
                'sale_order_id': order.id,
            }
            print(payment_vals,"payment_vals")
            payment = self.env['account.payment'].create(payment_vals)
            print(payment,"payment")
            # payment.action_post()
            order.write({'payment_ids': [(4, payment.id)]})
            print(order.payment_ids)
    
    def action_view_payments(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Payments',
            'res_model': 'account.payment',
            'view_mode': 'list,form',
            'domain': [('id', 'in', self.payment_ids.ids)],
            'context': {'default_partner_id': self.partner_id.id}
        }
        

    def action_update_kyc_gst(self):
        """
        Update KYC (GST Update) via API
        """
        self.ensure_one()

        Param = self.env['ir.config_parameter'].sudo()
        url = (Param.get_param('base_augmont_url') or '').rstrip('/')

        if not url:
            raise UserError(_('KYC API Base URL is not configured. Please configure it in System Parameters with key: kyc_api.base_url'))
        
        # Validate invoice number
        if not self.name:
            raise UserError(_('Sale Order number is required for KYC update.'))
        
        # Prepare GST update data
        # gst_updates = self._prepare_gst_updates()
        ###################################################

        """
        Prepare GST updates data with validation
        Only send GST (SGST/CGST) OR IGST, not both
        Sends tax rates, not tax amounts
        """
        self.ensure_one()
        
        gst_updates = {}
        # Get GST tax rates from order lines
        sgst_rate = 0.0
        cgst_rate = 0.0
        igst_rate = 0.0
        
        for line in self.order_line:
            for tax in line.tax_id:
                tax_name = tax.description.upper()
                
                if 'GST' in tax_name:
                    sgst_rate = tax.amount / 2
                    cgst_rate = tax.amount /2 

                # elif 'GST' in tax_name: 
                elif 'IGST' in tax_name:
                    igst_rate = tax.amount

                else:
                    pass
            
            # Break after finding taxes (assuming same tax rate for all lines)
            if sgst_rate or cgst_rate or igst_rate:
                break
        
        # Get country code from partner
        country_code = self.partner_id.country_id.phone_code or "91"
               
        # If IGST is present, send only IGST rate
        if igst_rate > 0:
            gst_updates["igst"] = round(igst_rate, 2)
            gst_updates["countryCode"] = country_code
            _logger.info(f"Sending IGST rate: {igst_rate}% for inter-state transaction")
        
        # If SGST/CGST is present, send only GST rates
        elif sgst_rate > 0 or cgst_rate > 0:
            gst_updates["sgst"] = round(sgst_rate, 2)
            gst_updates["cgst"] = round(cgst_rate, 2)
            gst_updates["igst"] = 0
            gst_updates["countryCode"] = country_code
            _logger.info(f"Sending SGST rate: {sgst_rate}%, CGST rate: {cgst_rate}% for intra-state transaction")
        
        else:
            # No GST applicable
            gst_updates["sgst"] = 0
            gst_updates["cgst"] = 0
            gst_updates["igst"] = 0
            gst_updates["countryCode"] = country_code
            _logger.warning(f"No GST rates found for Sale Order: {self.name}")
        
        # return gst_updates
        
        # Prepare user data
        # user_data = self._prepare_user_data()

        """
        Prepare user data from partner information
        """
        # self.ensure_one()
        
        # Fetch current logged-in user and partner
        current_user = self.env.user
        partner = current_user.partner_id

        user_data = {
            "firstName": current_user.name or "N/A",
            "lastName": "",
            "email": current_user.login or "noreply@example.com",
            # "email": "john.doe@example.com",
            "mobileNumber": current_user.partner_id.mobile or current_user.partner_id.phone or "",
            "idNumber": current_user.operator_user_id or "",
            
        }
        
        # return user_data
        
        # Prepare request payload
        payload = {
            "invoiceNumber": self.sdk_augmont_number,
            "gstUpdates": gst_updates,
            "user": user_data
        }
        
        _logger.info(f"Sending KYC GST Update for Sale Order: {self.sdk_augmont_number}")
        _logger.info(f"Payload>>>>>>>>>: {payload}")
        
        try:
            # Make API call
            endpoint = f"{url}/api/v1/odoo/gst/update"
            headers = lgd_api_auth_headers(self.env)
            
            log_api(OUT, "POST %s" % endpoint, payload, headers=headers,
                    env=self.env)
            response = requests.post(endpoint, json=payload, headers=headers, timeout=30)
            log_api(OUT, "POST %s" % endpoint, payload, env=self.env,
                    response=getattr(response, "text", None),
                    status=getattr(response, "status_code", None))
            
            # Handle response
            if response.status_code == 200:
                response_data = response.json()
                _logger.info(f"GST Response Data: {response_data}")

                # self._handle_success_response(response_data)
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': _('Success'),
                        'message': _('KYC GST updated successfully!'),
                        'type': 'success',
                        'sticky': False,
                    }
                }
            else:
                # self._handle_error_response(response)
                raise UserError(_(f'API Error: {response.status_code} - {response.text}'))
                
        except requests.exceptions.RequestException as e:
                raise ValidationError(f"API connection failed: {str(e)}")
    
    def action_send_product_to_api(self):
        Param = self.env['ir.config_parameter'].sudo()
        url = (Param.get_param('base_augmont_url') or '').rstrip('/')

        if not url:
            _logger.warning(
                "Augmont product push skipped for %s: base_augmont_url is not set.",
                ', '.join(self.mapped('name')) or '(none)')
            return
        url = f"{url}/api/v1/odoo/product/add"
        _logger.info(f"🔹URL: {url}")
        headers = lgd_api_auth_headers(self.env)
        current_user = self.env.user


        for order in self:
            if not order.order_line:
                raise ValidationError(_("No order lines found."))

            # Separate lines by is_custom_product flag (only active lines: diamond_booked or confirmed)
            #
            # order_number is the website's own orderUniqueId, so a line that
            # has one is ALREADY on the platform and must not be added again.
            # A replacement stone is the case that bites: the replacement push
            # creates it on the website and stores the id it comes back with,
            # and then confirming the order offered the very same stone to
            # product/add as if it were new. The platform refused the whole
            # payload ("stockNum is required; country is required") because the
            # Odoo-side product carries none of the identifiers the website had
            # just generated for it.
            def _needs_adding(line):
                return (line.availability_status in ('diamond_booked', 'confirmed')
                        and line.is_custom_product
                        and not line.order_number)

            normal_lines = order.order_line.filtered(
                lambda l: _needs_adding(l) and l.product_template_id.website_product_id)
            custom_lines = order.order_line.filtered(
                lambda l: _needs_adding(l) and not l.product_template_id.website_product_id)
            _logger.info(f"🔹normal_linesssss: {normal_lines}")
            _logger.info(f"🔹custom_linesssss: {custom_lines}")


            # -------------------------
            # PAYLOAD 1 → Existing Products (is_custom_product = False)
            # -------------------------
            payload1_data = []
            for line in normal_lines:
                if not line.product_id.website_product_id:
                    raise ValidationError(_("Website product ID not found for line: %s") % (line.product_id.display_name))
                payload1_data.append({
                    "id": str(line.product_id.website_product_id),
                })

            # -------------------------
            # PAYLOAD 2 → Custom Products (is_custom_product = True)
            # -------------------------
            def _country_for(line):
                own = line.product_id.country_id.name
                if own:
                    return own
                fallback = order.company_id.country_id.name
                _logger.warning(
                    "Augmont product push %s: stone '%s' has no Country set; "
                    "sending the company's %s instead. Set a Country on the "
                    "product to send the real one.",
                    order.sdk_augmont_number or order.name,
                    line.product_id.display_name, fallback or '(none)')
                return fallback or ""

            payload2_data = []
            for line in custom_lines:
                payload2_data.append({
                    "stockNum": line.stock_number or "",
                    # "stockCertNum": "",
                    "certNumber": line.certificate or "",
                    "shape": line.shapes or "",
                    "weight": float(line.carat_weight or 0),
                    "clarity": line.clarity or "",
                    "cut": line.cut or "",
                    "color": line.color or "",
                    "pricePerCarat": float(line.final_price or 0),
                    "finalPrice": float(line.price_unit or 0),
                    "lab": line.product_id.labs or "",
                    # The website rejects an empty country outright. Fall back
                    # to the company's, the same way the offline push does for
                    # its own country field, and say so - a stone that reaches
                    # here with no Country set is a data gap worth fixing at
                    # the source rather than silently papering over.
                    "country": _country_for(line),
                })

            # -------------------------
            # Combine both product lists in a single payload
            # -------------------------
            product_data_list = payload1_data + payload2_data

            if not product_data_list:
                # raise ValidationError(_("No valid product data found to send."))
                return

            payload = {
                "invoiceNumber": order.sdk_augmont_number,
                "productData": product_data_list,
                "user": {
                   "firstName": order.partner_id.name or "",
                    "lastName": "",
                     "email": order.partner_id.email or "",
                      "mobileNumber": order.partner_id.phone or "",
                },
                "customer": {
                   "firstName": order.partner_id.name or "",
                    "lastName": "",
                     "email": order.partner_id.email or "",
                      "mobileNumber": order.partner_id.phone or "",
                },
            }

            # raise ValidationError(str(payload))
            try:
                _logger.info(f"🔹 Sending Augmont product payload: {json.dumps(payload)}")
                log_api(OUT, "POST %s" % url, payload, headers=headers,
                        env=self.env)
                response = requests.post(url, headers=headers, data=json.dumps(payload), timeout=20)
                log_api(OUT, "POST %s" % url, payload, env=self.env,
                        response=getattr(response, "text", None),
                        status=getattr(response, "status_code", None))

                if response.status_code == 200:
                    response_data = response.json()
                    _logger.info(f"✅ API Success for order {order.name}: {response_data}")

                    # ✅ Extract all line-level orderUniqueIds
                    data_list = response_data.get("data", {}).get("data", [])
                    if data_list and isinstance(data_list, list):
                        for item in data_list:
                            order_unique_id = item.get("orderUniqueId")
                            product_details = item.get("productDetails", {})

                            pricePerCaratMargin = product_details.get("pricePerCaratMargin")
                            finalPriceMargin = product_details.get("finalPriceMargin")
                            _logger.info("pricePerCaratMargin>>>" ,pricePerCaratMargin)
                            _logger.info("finalPriceMargin>>>" ,finalPriceMargin)

                            
                            stock_num = item.get("productDetails", {}).get("stockNum")

                            # Match each API item with Odoo line item (based on your field)
                            line = order.order_line.filtered(lambda l: l.stock_number == stock_num)
                            if line and order_unique_id:
                                if not line.order_number:
                                    line.order_number = str(order_unique_id)
                                    line.price_unit = finalPriceMargin
                                    line.final_price = pricePerCaratMargin 

                                    _logger.info(f"🔸 Stored orderUniqueId {order_unique_id} for line {line.name}")

                    _logger.info(f"✅ API Success for order {order.name}: {response.text}")
                    order.message_post(
                        body="✅ Product data successfully sent to Augmont API.",
                        subject=f"API Response: {response.text}",
                    )
                else:
                    _logger.error(f"❌ API Error {response.status_code}: {response.text}")
                    order._lgd_note_product_add_failure(
                        '%s %s' % (response.status_code, response.text))

            except requests.exceptions.RequestException as e:
                _logger.error("product/add could not reach %s: %s", url, e)
                order._lgd_note_product_add_failure(str(e))

        return True

    def _lgd_note_product_add_failure(self, detail):
        """Record a failed product/add without undoing the confirmation.

        This used to `raise ValidationError`, which aborts the transaction -
        so an unreachable or unauthenticated website silently rolled the
        Confirm back and the order stayed in Draft. The replacement push
        already took the opposite view, in as many words: "Procurement has
        made this change and a website outage must not undo it." Two paths,
        one platform, opposite answers; this one now matches.

        The order is confirmed either way. What the platform has not been
        told is written to the chatter so somebody can see it and re-send,
        rather than the whole action vanishing behind a dialog.
        """
        self.ensure_one()
        self.message_post(body=Markup(
            "<p><b>%s</b></p><p>%s</p><p>%s</p>"
        ) % (
            _("The new stones on this order were not sent to the website."),
            _("The order is confirmed in Odoo. The website has not been told "
              "about the stones it did not already know, so they carry no "
              "order id there yet."),
            _("Response: %s", detail),
        ))

    @api.depends('state', 'invoice_status', 'payment_ids.state')
    def _compute_sdk_augmont_status(self):
        for order in self:
            old_status = order.sdk_augmont_status
            status = False

            # delivery_status and picking_ids come from the sale_stock module,
            # present on production/Enterprise but possibly absent on a plain
            # community DB. Read them safely so the status still computes there
            # (the stock-driven branches simply don't apply without pickings).
            has_stock = 'delivery_status' in order._fields
            delivery = order.delivery_status if has_stock else False
            pickings = order.picking_ids if has_stock else self.env['stock.picking']

            # Define status based on conditions (order matters - most specific first)
            if order.state == 'cancel':
                status = 'Cancelled'
            elif order.state == 'draft':
                status = 'Diamond Booked'
            elif order.invoice_status == 'invoiced' and delivery == 'full':
                status = 'Order Completed'
            elif pickings and any(pick.return_id for pick in pickings):
                status = 'Return of Order'
            elif delivery == 'full':
                status = 'Delivered'

            elif order.payment_ids and any(payment.state == 'paid' for payment in order.payment_ids.sudo()):
                status = 'Payment Completed'
            elif order.payment_ids and any(payment.state in ['draft', 'in_process'] for payment in order.payment_ids.sudo()):
                status = 'Payment Pending'
            elif delivery == 'started':
                status = 'In QC process'
            elif order.state == 'sale':
                status = 'Confirmed'
            
            # Update status
            order.sdk_augmont_status = status
            
            # Trigger API call if status changed
            if old_status and old_status != status:
                # order.previous_sdk_augmont_status = old_status
                order._call_augmont_status_api(status)
    
 
    #: Used when a status change has no human behind it. Overridable per database via the lgd_system_email system parameter.
    _LGD_SYSTEM_EMAIL_DEFAULT = 'odoo-system@augmont.com'

    def _lgd_system_email(self):
        """The address to name when nobody in particular made the change."""
        return (self.env['ir.config_parameter'].sudo().get_param(
            'lgd_system_email') or '').strip() or self._LGD_SYSTEM_EMAIL_DEFAULT

    def _lgd_status_user_block(self, user):

        partner = user.partner_id
        company = self.company_id.partner_id
        salesperson = self.user_id.partner_id if self.user_id else None

        def _first(label, *candidates):
            for source, value in candidates:
                text = (value or '').strip()
                if text:
                    if source != 'user':
                        _logger.warning(
                            "[STATUS PUSH] Order %s: %s has no %s; sending "
                            "the %s's instead. Set it on their contact to "
                            "send the real one.",
                            self.name, user.display_name, label, source)
                    return text
            _logger.error(
                "[STATUS PUSH] Order %s: no %s available from %s, the "
                "salesperson or %s. The website requires it and will refuse "
                "this update with a 400.",
                self.name, label, user.display_name,
                company.display_name or 'the company')
            return ''

        mobile = _first(
            'phone number',
            ('user', partner.mobile or partner.phone),
            ('salesperson', salesperson and (salesperson.mobile
                                             or salesperson.phone)),
            ('company', company.mobile or company.phone))

        email = _first(
            'email address',
            ('user', partner.email),
            ('user', user.login if '@' in (user.login or '') else ''),
            ('salesperson', salesperson and salesperson.email),
            ('company', company.email),
            ('service account', self._lgd_system_email()))

        # A one-word name leaves lastName empty, and the website refuses that
        # too - it already rejected an order over buyer.lastName. Repeat the
        # single word rather than lose the update over a surname.
        parts = (user.name or '').split()
        if not parts:
            first = last = 'Odoo'
        elif len(parts) == 1:
            first = last = parts[0]
        else:
            first, last = parts[0], ' '.join(parts[1:])

        block = {
            "firstName": first,
            "lastName": last,
            "email": email,
            "mobileNumber": mobile,
        }

        id_number = self._lgd_status_user_id_number(user)
        if id_number:
            block["idNumber"] = id_number
        return block

    def _lgd_status_user_id_number(self, user):
        if 'hr.employee' not in self.env:
            return ''
        employee = self.env['hr.employee'].sudo().search(
            [('user_id', '=', user.id)], limit=1)
        for candidate in (employee.identification_id, employee.barcode):
            if (candidate or '').strip():
                return candidate.strip()
        return ''

    #: Statuses that bring a fact into existence. A field is sent when the
    #: status that produces it has happened, and left out entirely otherwise -
    #: an empty string is not "not applicable", it asserts the value is blank,
    #: and on a QC event nobody has a UTR or a tracking number yet.
    _LGD_UTR_STATUSES = ('Payment Completed',)
    _LGD_COURIER_STATUSES = ('Dispatched', 'Re - Dispatched')

    def _prepare_augmont_status_data(self, status, comment=None,
                                     order_number=None, line=None):
        """One status update wrapped as a complete request body.

        Kept because a retry row stores its payload and re-sends it alone:
        each row must be valid by itself even though the live call batches.
        """
        return {"ordersStatus": [
            self._lgd_status_entry(status, comment, order_number, line)]}

    def _lgd_status_entry(self, status, comment=None,
                          order_number=None, line=None):
        """One status update, in the shape the website accepts.

        Only facts that exist at this point in the order's life are included.
        The alternative - sending every key always, padded with empty strings -
        makes the payload unreadable and tells the website that a stone in QC
        has a blank courier rather than no courier at all.

        `line` carries the stone, which is where the certificate comes from.
        It is optional so the older call style still works, but without it the
        certificate cannot be sent.
        """
        self.ensure_one()
        user = self.env.user

        entry = {
            # Integer, and snake_case, per the website's contract. Every
            # order_number we hold is numeric; a non-numeric one would be a
            # website-side format change, so it is passed through untouched
            # and logged rather than silently mangled by int().
            "order_unique_id": self._lgd_status_unique_id(order_number),
            "status": status,
            "comment": comment or f"Order status updated to {status} by Odoo system",
            "user": self._lgd_status_user_block(user),
        }

        cert_number = (
            line.product_template_id._lgd_cert_block()['certNumber']
            if line else '')
        if cert_number:
            entry["certNumber"] = cert_number

        # ── Replacement chain ────────────────────────────────────────────
        # Without these two the website receives a stone going "Replaced" and
        # an unrelated stone going "Diamond Booked", and cannot tell they are
        # the same swap. Only sent when the partner line carries its own
        # order id: pointing at the id we are already sending under tells
        # them nothing, and a blank id is worse than no key at all.
        if line:
            if line.replaced_by_line_id:
                partner_id = line.replaced_by_line_id.order_number
                if partner_id and str(partner_id) != str(order_number or ''):
                    entry["replacedByOrderUniqueId"] = \
                        self._lgd_status_unique_id(partner_id)
            if line.replaces_line_id:
                partner_id = line.replaces_line_id.order_number
                if partner_id and str(partner_id) != str(order_number or ''):
                    entry["replacesOrderUniqueId"] = \
                        self._lgd_status_unique_id(partner_id)

        if status in self._LGD_UTR_STATUSES:
            utr = str(self.utr_number).strip() if self.utr_number else ''
            if utr:
                entry["utr"] = utr
            else:
                _logger.warning(
                    "[STATUS PUSH] Order %s reached %s with no UTR recorded; "
                    "sending the status without one.", self.name, status)

        if status in self._LGD_COURIER_STATUSES:
            courier = (self.courier_partner_name or '').strip()
            tracking = (self.tracking_number or '').strip()
            if courier:
                entry["courierPartnerName"] = courier
            if tracking:
                entry["trackingNumber"] = tracking
            # The website requires BOTH on a dispatch and refuses the update
            # without them. Odoo deliberately does not force either at
            # hand-over - a parcel is often prepared before the courier gives
            # a number, and blocking that would stop goods leaving. So say
            # plainly what is missing, or the 400 that follows looks like the
            # website rejecting us for no reason.
            missing = [name for name, value in
                       (('courier', courier), ('tracking number', tracking))
                       if not value]
            if missing:
                _logger.warning(
                    "[STATUS PUSH] Order %s reached %s with no %s recorded. "
                    "The website requires both and will refuse this update.",
                    self.name, status, ' and no '.join(missing))

        return entry

    def _lgd_drop_already_pushed(self, entries):
        """Drop entries already sent for the same line and status in this
        transaction.

        Two paths push the same change: sale.order.line.write() pushes
        automatically through _lgd_push_status_changes, and the {Save} button
        pushes again in action_save_statuses. Clicking {Save} after editing an
        availability runs BOTH - Odoo saves the record, then calls the button
        method - so the website received the same status twice and refused the
        second with "Status transition from 'X' to 'X' is not allowed".

        Guarded here rather than by removing one of the two call sites:
        _call_augmont_status_api has around twenty callers across sale_order
        and stock_picking, and any pair of them firing in one transaction has
        the same effect. The key includes the status, so a line genuinely
        moving twice in one transaction (confirmed, then in_qc_process) still
        sends both.
        """
        self.ensure_one()
        cr = self.env.cr
        seen = getattr(cr, '_lgd_pushed_statuses', None)
        if seen is None:
            seen = set()
            cr._lgd_pushed_statuses = seen

        fresh = []
        for item in entries:
            key = (self.id, str(item['order_number'] or ''),
                   item['final_status'])
            if key in seen:
                _logger.info(
                    "🔕 [ALREADY PUSHED] Order %s: %s → %s was already sent in "
                    "this transaction; not sending it again.",
                    self.name, item['order_number'], item['final_status'])
                continue
            fresh.append(item)
        return fresh

    def _lgd_push_key(self, item):
        return (self.id, str(item['order_number'] or ''), item['final_status'])

    def _lgd_drop_unchanged_on_website(self, entries):
        """Drop entries whose status the website already holds.

        The platform rejects a no-op transition AND rejects the entire
        payload with it, so one unchanged line takes every genuine update
        batched beside it down. A MELEE line sat at Diamond Booked through
        two batches for exactly this reason: both carried an unchanged line
        that the platform refused, and its own Confirmed was never applied.
        """
        fresh = []
        for item in entries:
            line = item['line']
            # Once replace-product has given the new stone its website id,
            # the website has already closed the original - as Cancelled,
            # which nothing moves out of - and a "Replaced" for it is refused
            # along with everything batched beside it.
            if (item['final_status'] == 'Replaced'
                    and line.replaced_by_line_id.order_number):
                _logger.info(
                    "🔕 [UNCHANGED] Order %s: %s was replaced by %s on the "
                    "website, which closed it already; not sending Replaced.",
                    self.name, item['order_number'],
                    line.replaced_by_line_id.order_number)
                continue
            if line.lgd_last_pushed_status \
                    and line.lgd_last_pushed_status == item['final_status']:
                _logger.info(
                    "🔕 [UNCHANGED] Order %s: %s is already %s on the website; "
                    "leaving it out of this call.",
                    self.name, item['order_number'], item['final_status'])
                continue
            fresh.append(item)
        return fresh

    def _lgd_mark_pushed(self, entries):
        """Record what the website now holds. Called ONLY after a 200.

        Marking at build time instead was how the MELEE line was lost: its
        one attempt failed inside a rejected batch, yet it was recorded as
        sent and suppressed from every later batch in the transaction.

        Written in SQL: the ORM write would run the sale.order.line override
        and its auto-confirm path for a field that is pure bookkeeping.
        """
        cr = self.env.cr
        seen = getattr(cr, '_lgd_pushed_statuses', None)
        if seen is None:
            seen = set()
            cr._lgd_pushed_statuses = seen
        for item in entries:
            seen.add(self._lgd_push_key(item))
        by_status = {}
        for item in entries:
            by_status.setdefault(item['final_status'], []).append(item['line'].id)
        for status, ids in by_status.items():
            cr.execute(
                "UPDATE sale_order_line SET lgd_last_pushed_status = %s "
                "WHERE id IN %s", (status, tuple(ids)))
        self.env['sale.order.line'].browse(
            [i['line'].id for i in entries]
        ).invalidate_recordset(['lgd_last_pushed_status'])

    def _lgd_status_entries_deduped(self, entries):
        """One entry per order_unique_id, keeping the ORIGINAL stone's.

        Two lines share an order id only while the website has not allocated
        one for the replacement - a procurement-raised swap it has not been
        told about, or a replace-product push that failed. In that state the
        line the website holds under that id IS the original stone, and the
        only truthful thing to say about it is "Replaced": a word their
        transition table accepts from both Not available and QC Fail.

        Sending the replacement's "Diamond Booked" instead claims the
        ORIGINAL stone was freshly booked. It is rejected - QC Fail ->
        Diamond Booked is not a transition they allow - and it would be
        wrong even if it were accepted. The new stone starts reporting for
        itself once replace-product returns an id of its own.
        """
        self.ensure_one()
        by_id = {}
        for item in entries:
            key = str(item['order_number'] or '')
            kept = by_id.get(key)
            if kept is None:
                by_id[key] = item
                continue
            # The replaced line wins: it is the one the website knows.
            winner = item if item['line'].is_replaced else kept
            by_id[key] = winner
            dropped = kept if winner is item else item
            _logger.info(
                "🔕 [DEDUPE] Order %s: order_unique_id %s is on lines %s (%s) "
                "and %s (%s) because the website has no id for the "
                "replacement yet. Sending '%s' from line %s; dropping '%s'.",
                self.name, key,
                kept['line'].id, kept['final_status'],
                item['line'].id, item['final_status'],
                winner['final_status'], winner['line'].id,
                dropped['final_status'])
        return [item for item in entries
                if by_id.get(str(item['order_number'] or '')) is item]

    def _lgd_status_unique_id(self, order_number):
        """The website's line id, as the integer its contract specifies."""
        raw = (order_number or '')
        if isinstance(raw, int):
            return raw
        raw = str(raw).strip()
        if raw.isdigit():
            return int(raw)
        _logger.warning(
            "[STATUS PUSH] Order %s: order_number %r is not numeric, so it "
            "cannot be sent as an integer. Sending it as text.",
            self.name, raw)
        return raw

    def _call_augmont_status_api(self, new_status, old_status=None):
        self.ensure_one()
        if self.order_source == 'offline' and not any(
                line.order_number for line in self.order_line):
            _logger.info(
                "🔕 [API SKIP] Order: %s | offline order not yet pushed to the "
                "website — no status sync",
                self.name
            )
            return

        # Every word the website knows. A status missing from here is dropped
        # by the per-line guard below and never sent at all, which is how a
        # new status on their side goes silently unreported on ours.
        AUGMONT_VALID_API_STATUSES = frozenset(
            ALLOWED_AUGMONT_STATUS_TRANSITIONS)
        if not new_status:
            _logger.info(
                "🔕 [API SKIP] Order: %s | Empty status — nothing to send",
                self.name
            )
            return
        # Log a note when the aggregate is internal (informational only — do NOT return)
        if new_status not in AUGMONT_VALID_API_STATUSES:
            _logger.info(
                "📊 [API NOTE] Order: %s | Aggregate '%s' is Odoo-internal. "
                "Proceeding with per-line status updates so every order_number "
                "gets its own correct status sent to the website.",
                self.name, new_status
            )

        # ── LINE-STATUS → AUGMONT API STATUS MAP ────────────────────────────────
        # The shared map - see LINE_STATUS_TO_AUGMONT. The offline push
        # uses the same one so a line is created on the website under the
        # same word it is later updated with.
        _LINE_TO_AUGMONT = LINE_STATUS_TO_AUGMONT

        sale_order_lines = self.order_line.filtered(lambda l: l.order_number)
        if not sale_order_lines:
            _logger.info(
                "[API SKIP] Order: %s | No order lines with order_number",
                self.name
            )
            return

        # A grouped melee parcel has ONE id-holder, so what that line reports
        # must be the parcel's status - the least advanced live stone - not
        # its own: a holder that failed QC would otherwise cancel the whole
        # parcel on the website while its sibling stones live on.
        group_status = self._lgd_offline_group_status_map()

        # Declared before the try so the exception handler can still say which
        # lines were affected when the failure lands before the batch is built.
        entries = []
        headers = {}

        try:
            Param = self.env['ir.config_parameter'].sudo()
            base_url = (Param.get_param('base_augmont_url') or '').rstrip('/')
            api_url = f"{base_url}/api/v1/odoo/orderStatusUpdate"

            headers = lgd_api_auth_headers(self.env)

            _logger.info("=" * 70)
            _logger.info(
                "▶▶ ODOO → WEBSITE | %s | STATUS UPDATE | Order: %s | "
                "Invoice: %s | Aggregate: %s → %s",
                datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                self.name,
                self.sdk_augmont_number or 'N/A',
                old_status or 'None',
                new_status,
            )

            # ── Build every line's entry, then send them as ONE call ──────
            entries = []
            for line in sale_order_lines:
                order_number = line.order_number

                # ── Derive per-line Augmont status from the LINE's own availability ──
                mapped = _LINE_TO_AUGMONT.get(
                    group_status.get(line.id, line.availability_status))
                if mapped:
                    final_status = mapped
                    _logger.info(
                        "  └─ Line %s: line.availability_status='%s' → API='%s'",
                        order_number, line.availability_status, final_status
                    )
                else:
                    # line.availability_status is unrecognised (edge case); use
                    # the explicitly passed new_status as the fallback only if it
                    # is a valid API status — otherwise skip this line.
                    if new_status in AUGMONT_VALID_API_STATUSES:
                        final_status = new_status
                        _logger.info(
                            "  └─ Line %s: no mapping for '%s' — using passed status '%s'",
                            order_number, line.availability_status, final_status
                        )
                    else:
                        _logger.info(
                            "🔕 [LINE SKIP] Line %s | availability_status='%s' has no mapping "
                            "and fallback '%s' is also internal — skipping this line",
                            order_number, line.availability_status, new_status
                        )
                        continue

                # ── PER-LINE GUARD: Skip lines whose final status is internal ──────
                if final_status not in AUGMONT_VALID_API_STATUSES:
                    _logger.info(
                        "🔕 [LINE SKIP] Line %s | final_status='%s' not a valid API status — skipping",
                        order_number, final_status
                    )
                    continue

                entries.append({
                    'line': line,
                    'order_number': order_number,
                    'final_status': final_status,
                    'entry': self._lgd_status_entry(
                        final_status, order_number=order_number, line=line),
                })

            entries = self._lgd_status_entries_deduped(entries)
            entries = self._lgd_drop_unchanged_on_website(entries)
            entries = self._lgd_drop_already_pushed(entries)

            if not entries:
                _logger.info(
                    "🔕 [API SKIP] Order: %s | No line had a sendable status",
                    self.name)
                return

            data = {"ordersStatus": [item['entry'] for item in entries]}

            _logger.info(
                "▶▶ ODOO → WEBSITE | %s line(s) in one call: %s",
                len(entries),
                ', '.join('%s → %s' % (i['order_number'], i['final_status'])
                          for i in entries))
            _logger.info(
                "   METHOD: POST | URL: %s | Payload: %s",
                api_url, json.dumps(data))

            log_api(OUT, "POST %s" % api_url, data, headers=headers,
                    env=self.env)
            response = requests.post(api_url, json=data, headers=headers, timeout=30)
            log_api(OUT, "POST %s" % api_url, data, env=self.env,
                    response=getattr(response, "text", None),
                    status=getattr(response, "status_code", None))

            if response.status_code == 200:
                response_data = response.json()
                _logger.info(
                    "▶▶ ODOO → WEBSITE | STATUS UPDATE RESPONSE | %s line(s) | HTTP 200 ✅ | Response: %s",
                    len(entries), json.dumps(response_data)
                )
                _logger.info("=" * 70)

                rows = Markup('').join(
                    Markup("<li>Line <b>%s</b>: %s</li>") % (
                        item['order_number'],
                        ("%s → %s" % (old_status, item['final_status']))
                        if old_status else item['final_status'])
                    for item in entries)
                self.message_post(
                    body=Markup("<p>Augmont status updated:</p><ul>%s</ul>"
                                "<p>Response: %s</p>") % (
                        rows, response_data.get('message', 'Success')),
                    subject="Augmont Status Update"
                )
                self._lgd_mark_pushed(entries)
            else:
                _logger.error(
                    "▶▶ ODOO → WEBSITE | STATUS UPDATE RESPONSE | %s line(s) | HTTP %s ❌ | Response: %s",
                    len(entries), response.status_code, response.text
                )
                _logger.info("=" * 70)
                error_text = response.text or ""

                def _is_noise(item):
                    same = ("Status transition from" in error_text
                            and "is not allowed" in error_text
                            and "from '%s' to '%s'" % (item['final_status'],
                                                       item['final_status']) in error_text)
                    echo = (item['final_status'] == "Diamond Booked"
                            and (not old_status or old_status == "Diamond Booked"))
                    return same or echo

                if all(_is_noise(item) for item in entries):
                    _logger.info(
                        "🔕 [SKIP] Order %s: suppressed — same-status / initial echo",
                        self.name)
                else:

                    for item in entries:
                        retry_rec = self.env["augmont.api.retry"].create({
                            "order_id": self.id,
                            "order_line_id": item['line'].id,
                            "sdk_augmont_number": self.sdk_augmont_number,
                            "order_number": item['order_number'],
                            "payload_json": json.dumps(
                                {"ordersStatus": [item['entry']]}),
                            "headers_json": json.dumps(headers),
                            "old_status": old_status or "",
                            "new_status": item['final_status'],
                            "error_message": response.text,
                            "status_code": response.status_code,
                            "state": "pending",
                        })
                        _logger.info(
                            "🔄 [RETRY CREATED] ID: %s | Line: %s",
                            retry_rec.id, item['order_number'])

                    self._lgd_post_status_failure(
                        entries, response.status_code, response.text)
        except Exception as e:
            _logger.error(
                "💥 [API EXCEPTION] Order: %s | Error: %s",
                self.name,
                str(e)
            )

            # One retry row per line, each independently re-sendable. The
            # batch may have failed before it was built (an unreachable
            # website, a bad URL), so fall back to the lines themselves
            # rather than assuming `entries` exists.
            pending = entries or [
                {'line': l, 'order_number': l.order_number,
                 'final_status': new_status or '', 'entry': None}
                for l in sale_order_lines
            ]
            for item in pending:
                payload = ({"ordersStatus": [item['entry']]}
                           if item.get('entry') else {})
                retry_rec = self.env["augmont.api.retry"].create({
                    "order_id": self.id,
                    "order_line_id": item['line'].id,
                    "sdk_augmont_number": self.sdk_augmont_number,
                    "order_number": item['order_number'],
                    "payload_json": json.dumps(payload),
                    "headers_json": json.dumps(headers),
                    "old_status": old_status or "",
                    "new_status": item['final_status'] or new_status or "",
                    "error_message": str(e),
                    "status_code": "EXCEPTION",
                    "state": "pending",
                })
                _logger.info(
                    "[AUGMONT RETRY CREATED FROM EXCEPTION] ID: %s | Line: %s",
                    retry_rec.id, item['order_number'])

            self.message_post(
                body=Markup(
                    "<p style='color:red;'><b>Augmont API EXCEPTION</b></p>"
                    "<p>%s line(s) affected</p><p>Status: %s → %s</p>"
                    "<p>Error: %s</p>") % (
                    len(pending), old_status or 'None', new_status, str(e)),
                subject="Augmont API Connection Error"
            )

    def _lgd_post_status_failure(self, entries, status_code, error):
        """The website's refusal, in its own words, with the stones it was about."""
        self.ensure_one()
        headline, fields_hit, hint = self._lgd_explain_push_error(
            error, status_code)
        stones = Markup('').join(
            Markup("<li>%s → %s</li>") % (
                item['order_number'] or item['line'].display_name,
                item['final_status'])
            for item in entries)
        body = Markup(
            "<p style='color:#A8322B;'><b>%s</b></p><p>%s</p>"
            "<p>%s</p><ul>%s</ul>") % (
            _("The website refused this status update (HTTP %s)") % status_code,
            headline or error or _("No message returned."),
            _("Stones in the refused update:"), stones)
        if fields_hit:
            body += Markup("<p>%s</p><ul>%s</ul>") % (
                _("Fields the website refused:"),
                Markup('').join(Markup("<li>%s</li>") % f for f in fields_hit))
        if self.env['augmont.api.retry']._is_permanent_failure(
                error, str(status_code or '')):
            tail = _("Nothing changed on the website for these stones, and "
                     "this will not be retried: fix the cause and change the "
                     "status again.")
        else:
            tail = _("Nothing changed on the website for these stones yet. "
                     "The retry job will send it again.")
        body += Markup("<p style='color:#76838F;font-size:90%%;'>%s</p>") % tail
        self.message_post(body=body, subject=_("Website status update refused"))

    def action_retry_augmont_failed(self):
        for order in self:
            retry_records = self.env["augmont.api.retry"].search([
                ("order_id", "=", order.id),
                ("state", "=", "pending")
            ])

            if not retry_records:
                order.message_post(body="<p>No pending Augmont retry records.</p>")
                continue

            _logger.info(f"[MANUAL RETRY] Triggered from Sale Order {order.name}")

            retry_records.retry_api_call()

            order.message_post(
                body=Markup(f"<p>Manual Augmont retry triggered for {len(retry_records)} records.</p>")
            )
    
    def action_update_augmont_status_manually(self):
        """Manual action to update status in Augmont"""
        self.ensure_one()
        if self.sdk_augmont_status:
            self._call_augmont_status_api(self.sdk_augmont_status)  # old_status not passed → treated as manual resend

    def action_confirm_wrapper(self):

        self.ensure_one()
        # Block confirmation when ANY line is still in
        # [Diamond Booked] OR [Not available] status.
        blocked_lines = self.order_line.filtered(
            lambda l: l.availability_status in ('diamond_booked', 'not_available')
        )
        if blocked_lines:
            order_numbers = ', '.join(
                l.order_number or '(no number)' for l in blocked_lines
            )
            raise UserError(
                f"Cannot confirm order {self.name}.\n\n"
                f"The following order number(s) are still in "
                f"[Diamond Booked] or [Not available] status:\n"
                f"{order_numbers}\n\n"
                f"Please update each order number to [Confirmed] or "
                f"[Cancelled] and click {{Save}} before confirming."
            )
        # Nothing left to confirm. The view hides the button once Order
        # Status reads Cancelled; this is the same rule server-side, and it
        # also covers the all-dead combinations that do not aggregate to
        # Cancelled (every stone replaced, QC-failed, returned from memo).
        # Placed AFTER the check above so that its more specific advice -
        # "set each one to Confirmed or Cancelled" - still wins for a line the user can simply correct.
        stone_lines = self.order_line.filtered(
            lambda l: l.product_id and not l.display_type)
        if stone_lines and not self.lgd_has_printable_lines:
            raise UserError(_(
                "Cannot confirm order %(order)s.\n\n"
                "Every stone on it is cancelled, replaced, unavailable, "
                "QC-failed or returned from memo, so there is nothing to "
                "confirm. Confirming would still issue an Order Confirmation "
                "number for a sale with no stones on it.\n\n"
                "If a stone here should still be live, correct its "
                "Availability in Order Lines first.",
                order=self.lgd_oc_number or self.sdk_augmont_number or self.name))

        # Offline orders: Procurement must fill Vendor Company AND Procurement
        # Price/carat on every confirmed stone line before the order can be
        # confirmed (these are the vendor + rate the PO is raised against).
        if self.order_source == 'offline':
            incomplete = self.order_line.filtered(
                lambda l: not l.display_type
                and not l.is_melee_parent
                and l.availability_status == 'confirmed'
                and (not l.vendor_id
                     or not getattr(l, 'procurement_price_per_carat', 0.0))
            )
            if incomplete:
                raise UserError(
                    f"Cannot confirm order {self.name}.\n\n"
                    f"Vendor Company required on every confirmed stone line."
                )

        if self.lgd_show_usd_rate and not self.lgd_usd_rate:
            raise UserError(
                f"Cannot confirm order {self.name}.\n\n"
                f"Current $ Rate is required on an order priced in dollars."
            )
        # Sanctioned action. Procurement has only availability write access, so
        # the confirm cascade (state change, PO creation, reads on system models)
        # is run elevated for them; Sales/admin keep their normal (attributed) run.
        target = self.sudo() if self._lgd_proc_needs_elevation() else self
        return target.with_context(lgd_proc_action=True).action_confirm()

    def _lgd_proc_needs_elevation(self):
        """True for a plain LGD Procurement user (not admin/manager). Used to run
        sanctioned workflow buttons past their availability-only field guard."""
        u = self.env.user
        return (not self.env.su
                and u.has_group('contact_stage_bar.group_lgd_procurement')
                and not u.has_group('base.group_system')
                and not u.has_group('base.group_erp_manager'))

    def action_save_statuses(self):
        self.ensure_one()

        if self._lgd_proc_needs_elevation():
            self = self.sudo()
        self = self.with_context(lgd_proc_action=True)

        # ── Auto-QC: Check for lines needing confirmed → in_qc_process flow ──
        if not self.env.context.get('skip_auto_procurement'):
            lines_for_qc = self.order_line.filtered(
                lambda l: l.availability_status == 'in_qc_process'
                and l.vendor_id
                and not self.env['purchase.order'].search([
                    ('origin', '=', self.name),
                    ('partner_id', '=', l.vendor_id.id),
                    ('order_line.product_id', '=', l.product_id.id),
                ], limit=1)
            )
            if lines_for_qc:
                _logger.info(
                    "🔄 [AUTO-QC via Save] %d line(s) at in_qc_process without PO — "
                    "triggering auto-procurement for order %s",
                    len(lines_for_qc), self.name
                )
                lines_for_qc.with_context(
                    skip_auto_procurement=True,
                )._auto_create_procurement_for_qc()

        # This used to be the only path that pushed availability_status to the
        # website; the line write() override now pushes real changes on its
        # own. Both still run when {Save} is clicked on an edited line - Odoo
        # saves the record first, then calls this - so the duplicate is
        # dropped by _lgd_drop_already_pushed rather than by removing either
        # call. This one still earns its place: it re-sends the current status
        # when nothing changed, which is the manual re-sync operators rely on
        # after a website outage.
        # The native Odoo {Save manually} (floppy icon) only persists to the
        # Odoo database and does NOT call the website API.
        _logger.info(
            "🖱️ [SAVE BUTTON] {Save} button clicked for order %s | "
            "Pushing status '%s' to website API.",
            self.name, self.sdk_augmont_status
        )
        if self.sdk_augmont_status:
            try:
                self._call_augmont_status_api(self.sdk_augmont_status)
            except Exception as e:
                _logger.error(
                    "❌ [SAVE BUTTON] API call failed for %s: %s — "
                    "status changes are saved locally but NOT synced to website",
                    self.name, e
                )

        # When the admin manually sets ALL lines to [Cancelled] in the
        # Procurement module and clicks {Save}, the Order Status becomes
        # 'Cancelled' (computed by C11).  At that point Odoo's stage bar
        # should automatically advance to the "Cancelled" stage by calling
        # action_cancel() — exactly as it does via the {Cancel} button.
        #
        # Guard conditions:
        #  - sdk_augmont_status must be 'Cancelled'   (all lines are cancelled)
        #  - state must NOT already be 'cancel'       (avoid double-cancel)
        #  - state must NOT be 'done'                 (completed orders untouched)
        # ─────────────────────────────────────────────────────────────────────
        if (self.sdk_augmont_status == 'Cancelled'
                and self.state not in ('cancel', 'done')):
            try:
                _logger.info(
                    "🔄 [AUTO-CANCEL via Save] Order %s: all lines Cancelled → "          "calling action_cancel() to advance stage bar.",
                    self.name
                )
                self.sudo().with_context(from_website_api=False).action_cancel()
                _logger.info(
                    "✅ [AUTO-CANCEL via Save] Order %s: state → %s | "                   "Stage bar moved to Cancelled.",
                    self.name, self.state
                )
            except Exception as e:
                _logger.error(
                    "❌ [AUTO-CANCEL via Save] Failed to auto-cancel %s: %s",
                    self.name, e
                )

    @api.model_create_multi
    def create(self, vals_list):
        """Override create to set initial status.
        Do NOT call the API when the order is created from the
        website (is_website=True or from_website_api context).  The website
        ALREADY has the 'Diamond Booked' status — calling the API to set it
        again causes:
          HTTP 400 "Status transition from 'Diamond Booked' to 'Diamond Booked'
                    is not allowed for order order_unique_id <id>"
        and creates a spurious retry record that the cron then replays every
        5 minutes forever.
        """
        # ── AUTO-SALESPERSON: Pre-fill user_id from partner's existing Salesperson field ──
        for vals in vals_list:
            if not vals.get('user_id') and vals.get('partner_id'):
                partner = self.env['res.partner'].browse(vals['partner_id'])
                sp = partner.user_id
                if sp and sp.active:
                    vals['user_id'] = sp.id
                    _logger.info(
                        "🧑‍💼 [AUTO-SALESPERSON/CREATE] Injecting salesperson '%s' "
                        "from partner.user_id for customer '%s' into new order vals.",
                        sp.name, partner.name
                    )

        orders = super().create(vals_list)
        for order, vals in zip(orders, vals_list):
            from_website = (
                self.env.context.get('from_website_api')
                or vals.get('is_website', False)
            )
            if order.sdk_augmont_status and order.sdk_augmont_number and not from_website:
                _logger.info(
                    "🌐 [CREATE] Calling API for new order %s | Status: %s",
                    order.name, order.sdk_augmont_status
                )
                order._call_augmont_status_api(order.sdk_augmont_status)
            elif from_website:
                _logger.info(
                    "⏭️ [CREATE] Skipping API call for website-originated order %s "
                    "(website already has the status — no need to echo it back)",
                    order.name
                )
        return orders


    def _safe_write_augmont_status(self, new_status, skip_api=False, old_status=None):
        """
        Write sdk_augmont_status to the DB via direct SQL (bypasses the
        Odoo 18 sale_stock pre_order_line_qty UnboundLocalError).

        old_status can be:
          - a string: used for all orders in self
          - a dict {order.id: status}: per-order old status (from write() method)
          - None: reads current value from DB

        Also:
        - Updates corresponding line availability_status values (so the
          Availability column in Procurement always reflects the Order Status).
        - Calls the Augmont website API unless skip_api=True.
        """
        # Mapping: Order Status → individual line availability_status
        ORDER_TO_LINE_STATUS = {
            'Confirmed':          'confirmed',
            'Not available':      'not_available',
            'In QC process':      'in_qc_process',
            'QC Fail':            'qc_fail',
            'Payment Pending':    'payment_pending',
            'Payment Completed':  'payment_completed',
            'Dispatched':         'dispatched',
            'Return of Order':    'return_of_order',
            'Re - Dispatched':    're_dispatched',
            'Delivered':          'delivered',
            'Order Completed':    'order_completed',
            'Cancelled':          'cancelled',
        }

        # Workflow order used to prevent regressing lines to an earlier status
        STATUS_WORKFLOW_ORDER = [
            'diamond_booked', 'confirmed', 'in_qc_process', 'payment_pending',
            'payment_completed', 'dispatched', 're_dispatched',
            'return_of_order', 'delivered', 'order_completed',
        ]
        # Statuses that must never be overwritten by a forward progression
        TERMINAL_LINE_STATUSES = {'cancelled', 'not_available', 'qc_fail'}

        from_website_api = self.env.context.get('from_website_api', False)

        for order in self:
            # Resolve old status for this order
            if isinstance(old_status, dict):
                _old = old_status.get(order.id) or order.sdk_augmont_status
            elif old_status is not None:
                _old = old_status
            else:
                _old = order.sdk_augmont_status

            # ── 1. Write sdk_augmont_status directly via SQL ─────────────────
            self.env.cr.execute(
                "UPDATE sale_order SET sdk_augmont_status = %s WHERE id = %s",
                (new_status, order.id)
            )
            order.invalidate_recordset(['sdk_augmont_status'])
            _logger.info(
                "💾 [SAFE STATUS] Order %s: %s → %s (SQL direct write)",
                order.name, _old, new_status
            )

            CYCLIC_LOGISTICS = frozenset(['dispatched', 're_dispatched', 'return_of_order'])

            target_line_status = ORDER_TO_LINE_STATUS.get(new_status)
            if target_line_status:
                if target_line_status in CYCLIC_LOGISTICS:
                    # For logistics cycle: update any line currently in the cycle
                    lines_to_update = order.order_line.filtered(
                        lambda l: (
                            l.availability_status not in TERMINAL_LINE_STATUSES
                            and l.availability_status in CYCLIC_LOGISTICS
                        )
                    )
                    _logger.info(
                        "🔄 [SAFE STATUS] Cyclic logistics update | "
                        "Target: '%s' | %d line(s) eligible (from %s) for order %s",
                        target_line_status, len(lines_to_update), CYCLIC_LOGISTICS, order.name
                    )
                else:
                    target_idx = (
                        STATUS_WORKFLOW_ORDER.index(target_line_status)
                        if target_line_status in STATUS_WORKFLOW_ORDER else -1
                    )
                    lines_to_update = order.order_line.filtered(
                        lambda l: (
                            l.availability_status not in TERMINAL_LINE_STATUSES
                            and (
                                target_idx == -1
                                or (
                                    l.availability_status in STATUS_WORKFLOW_ORDER
                                    and STATUS_WORKFLOW_ORDER.index(l.availability_status) < target_idx
                                )
                            )
                        )
                    )

                if lines_to_update:
                    _logger.info(
                        "🔄 [SAFE STATUS] Syncing %d line(s) → '%s' for order %s",
                        len(lines_to_update), target_line_status, order.name
                    )
                    lines_to_update.with_context(
                        from_quality_module=True,   # prevent auto-confirm loop
                        skip_api_sync=True,         # API called at order level below
                    ).write({'availability_status': target_line_status})

            # ──  Call the website API ──────────────────────────────────────
            if not skip_api and not from_website_api and _old != new_status:
                try:
                    order._call_augmont_status_api(new_status, _old)
                except Exception as _api_err:
                    _logger.error(
                        "❌ [SAFE STATUS] API sync failed | Order: %s | %s → %s | %s",
                        order.name, _old, new_status, _api_err
                    )

    _LGD_PROC_SO_WRITE_ALLOWLIST = {
        'order_line', 'procurement_line_ids', 'sdk_augmont_status',
        'lgd_usd_rate'}

    def write(self, vals):

        if (
            vals and not self.env.su
            and self.env.user.has_group('contact_stage_bar.group_lgd_procurement')
            and not self.env.user.has_group('base.group_system')
            and not self.env.user.has_group('base.group_erp_manager')
            # Sanctioned workflow actions (Confirm / Save) set this flag so their
            # cascading writes pass; ad-hoc form field edits still don't.
            and not self.env.context.get('lgd_proc_action')
        ):
            bad = set(vals) - self._LGD_PROC_SO_WRITE_ALLOWLIST
            if bad:
                raise AccessError(_(
                    "Procurement users may only update availability-related fields "
                    "on a Sale Order. Blocked fields: %s"
                ) % ', '.join(sorted(bad)))

        # ── Current $ Rate: editable until the first line is paid ─────────────
        if 'lgd_usd_rate' in vals:
            new_rate = float(vals.get('lgd_usd_rate') or 0.0)
            for order in self:
                current = order.lgd_usd_rate or 0.0
                if not current or not order.lgd_usd_rate_locked:
                    continue
                if float_compare(current, new_rate, precision_digits=4) != 0:
                    raise UserError(_(
                        "The Current $ Rate on %(order)s cannot be changed: "
                        "this order is priced at %(rate).4f.\n\n"
                        "It is locked because at least one of its lines has "
                        "reached Payment Completed, and the payment was taken "
                        "at that rate."
                    ) % {'order': order.name, 'rate': current})

        in_compute_ctx = self.env.context.get('_in_compute_augmont_status', False)
        if in_compute_ctx:
            # Safe path: read from DB to avoid triggering ORM recompute
            ids = [o.id for o in self if isinstance(o.id, int)]
            if ids:
                self.env.cr.execute(
                    "SELECT id, sdk_augmont_status FROM sale_order WHERE id = ANY(%s)",
                    (ids,)
                )
                old_statuses = {row[0]: row[1] for row in self.env.cr.fetchall()}
            else:
                old_statuses = {}
        else:
            old_statuses = {order.id: order.sdk_augmont_status for order in self}
        from_website_api = self.env.context.get('from_website_api', False)
        skip_api_sync   = self.env.context.get('skip_api_sync', False)

        # ── Extract sdk_augmont_status from vals (prevents sale_stock crash) ──
        sdk_status_new = vals.pop('sdk_augmont_status', None)

        # ── UTR → auto payment_completed line update ─────────────────────────
        if 'utr_number' in vals and vals.get('utr_number') and not from_website_api:
            for order in self:
                _logger.info(
                    "💳 [UTR ENTERED] Order: %s | UTR: %s",
                    order.name, vals['utr_number']
                )
                payment_pending_lines = order.order_line.filtered(
                    lambda l: l.availability_status == 'payment_pending'
                )
                if payment_pending_lines:
                    _logger.info(
                        "💳 [UTR] Updating %d lines: payment_pending → payment_completed",
                        len(payment_pending_lines)
                    )
                    payment_pending_lines.with_context(from_pack_wizard=True).write({
                        'availability_status': 'payment_completed'
                    })
                    order._compute_order_status_from_lines()
                    _logger.info(
                        "💳 [UTR] Order Status after UTR: %s",
                        order.sdk_augmont_status
                    )
                    # ── Push "Payment Completed" to the connected website ─────
                    # SaleOrderLine.write() always calls _compute with
                    # skip_api_sync=True, so the compute path never fires the
                    # website API.  _compute_order_status_from_lines() above also
                    # skips it (_db_old_status == new_status after SQL update).
                    # We must call explicitly here so UTR-triggered Payment
                    # Completed status reaches the website immediately.
                    try:
                        order._call_augmont_status_api('Payment Completed')
                        _logger.info(
                            "✅ [UTR API] 'Payment Completed' pushed to website | Order: %s",
                            order.name
                        )
                    except Exception as _api_err:
                        _logger.error(
                            "❌ [UTR API] Failed to push 'Payment Completed' for %s: %s",
                            order.name, _api_err
                        )
                else:
                    _logger.warning(
                        "💳 [UTR] No payment_pending lines found for order: %s", order.name
                    )

        # ── Log status transition (non-blocking) ─────────────────────────────
        if sdk_status_new is not None:
            bypass_validation = self.env.context.get('bypass_status_validation', False)
            qc_statuses = ['In QC process', 'QC Fail', 'Payment Pending', 'Payment Completed']
            for order in self:
                old_st = old_statuses.get(order.id) or order.sdk_augmont_status
                if (not bypass_validation and old_st
                        and old_st in ALLOWED_AUGMONT_STATUS_TRANSITIONS):
                    allowed = ALLOWED_AUGMONT_STATUS_TRANSITIONS[old_st]
                    if old_st in qc_statuses or sdk_status_new in qc_statuses:
                        _logger.info(
                            "🔓 Flexible QC transition | Order: %s | %s → %s",
                            order.name, old_st, sdk_status_new
                        )
                    elif sdk_status_new not in allowed:
                        _logger.warning(
                            "[STATUS TRANSITION] Order: %s | %s → %s | Not in allowed map | Logged only",
                            order.name, old_st, sdk_status_new
                        )
                _logger.info(
                    "✅ Status transition | Order: %s | %s → %s",
                    order.name, old_st or 'None', sdk_status_new
                )

        # ── Capture line statuses BEFORE write for auto-QC detection ───────────
        _line_statuses_before = {}
        if 'order_line' in vals and not self.env.context.get('skip_auto_procurement'):
            for order in self:
                for line in order.order_line:
                    _line_statuses_before[line.id] = line.availability_status

        # ── Call super().write() only if there are remaining vals ─────────────
        # This avoids calling sale_stock's write() unnecessarily when the only
        # thing being written was sdk_augmont_status (which we extracted above).
        result = True
        if vals:
            result = super().write(vals)

        # ── AUTO-SALESPERSON: Sync manual salesperson change back to customer ──
        if 'user_id' in vals and vals.get('user_id') and \
                not self.env.context.get('skip_salesperson_sync'):
            for order in self:
                if order.partner_id and order.user_id:
                    try:
                        order.partner_id.with_context(skip_salesperson_sync=True).write({
                            'user_id': order.user_id.id
                        })
                        _logger.info(
                            "🔄 [AUTO-SALESPERSON] Customer '%s' → partner.user_id "
                            "updated to '%s' (triggered by Order: %s)",
                            order.partner_id.name, order.user_id.name, order.name
                        )
                    except Exception as e:
                        _logger.error(
                            "❌ [AUTO-SALESPERSON] Failed to update partner.user_id "
                            "for customer '%s': %s",
                            order.partner_id.name, e
                        )

        if _line_statuses_before and not self.env.context.get('skip_auto_procurement'):
            lines_needing_procurement = self.env['sale.order.line']
            for order in self:
                for line in order.order_line:
                    old_st = _line_statuses_before.get(line.id)
                    if old_st in ('diamond_booked', 'confirmed') and line.availability_status == 'in_qc_process':
                        lines_needing_procurement |= line
            if lines_needing_procurement:
                _logger.info(
                    "🔄 [AUTO-QC] Detected %d line(s) changed confirmed → in_qc_process via SO save",
                    len(lines_needing_procurement)
                )
                lines_needing_procurement.with_context(
                    skip_auto_procurement=True,
                )._auto_create_procurement_for_qc()

        # ── POST-WRITE: Invoice payment memo ──────────────────────────────────
        for order in self:
            for invoice in order.sudo().invoice_ids:
                memo = f"Payment for Invoice {invoice.name}"
                for payment in invoice.payment_ids:
                    if payment.memo != memo:
                        payment.memo = memo

        # ── POST-WRITE: Mark activities done when state=done ──────────────────
        if 'state' in vals and vals['state'] == 'done':
            for order in self:
                activities = self.env['mail.activity'].search([
                    ('res_model', '=', 'sale.order'),
                    ('res_id', '=', order.id),
                    ('activity_type_id', '=',
                     self.env.ref('mail.mail_activity_data_todo').id),
                ])
                for act in activities:
                    act.action_done()


        if sdk_status_new is not None:
            in_compute = self.env.context.get('_in_compute_augmont_status', False)
            if in_compute:
                # PATH A: fast SQL-only persist, no line sync, no API
                _logger.info(
                    "⚡ [WRITE FAST PATH] Compute-triggered sdk_augmont_status write "
                    "(skipping _safe_write_augmont_status to prevent recursion)"
                )
                for order in self:
                    self.env.cr.execute(
                        "UPDATE sale_order SET sdk_augmont_status = %s WHERE id = %s",
                        (sdk_status_new, order.id)
                    )
                    order.invalidate_recordset(['sdk_augmont_status'])
            else:
                # PATH B: full helper — syncs lines + calls API
                self._safe_write_augmont_status(
                    sdk_status_new,
                    skip_api=skip_api_sync,
                    old_status=old_statuses, 
                )

        return result
            
    def _prepare_procurement_values(self, group_id=False):
        values = super()._prepare_procurement_values(group_id)
        print("working sale values")
        # Override dates
        values.update({
            'date_order': self.order_id.date_order,
            'date_planned': datetime.datetime.now() + timedelta(days=2),
            # 'date_planned': self.order_id.expected_date or self.order_id.date_order,
        })
        return values

    def action_export_order_lines_csv(self):
        """Return a download URL for a CSV export of this order's lines."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_url',
            'url': '/sale_order/%s/export_order_lines_csv' % self.id,
            'target': 'self',
        }

    _PROCUREMENT_ORDER_SEGMENTS = {
        'lab_grown_certified': ('lab_grown', 'certified'),
        'lab_grown_melee': ('lab_grown', 'non_certified'),
        'natural_certified': ('natural', 'certified'),
        'natural_melee': ('natural', 'non_certified'),
    }
    _PROCUREMENT_ORDER_SEGMENT_LABELS = {
        'lab_grown_certified': 'LabGrown Certified',
        'lab_grown_melee': 'LabGrown Melee',
        'natural_certified': 'Natural Certified',
        'natural_melee': 'Natural Melee',
    }

    stone_list_names = fields.Char(
        string="Stone Lists", compute='_compute_stone_list_names', store=True)

    @api.depends('order_line.stone_type', 'order_line.stone_certification_type')
    def _compute_stone_list_names(self):
        for order in self:
            kinds = {(line.stone_type, line.stone_certification_type)
                     for line in order.order_line}
            order.stone_list_names = ', '.join(
                self._PROCUREMENT_ORDER_SEGMENT_LABELS[segment]
                for segment, kind in self._PROCUREMENT_ORDER_SEGMENTS.items()
                if kind in kinds
            ) or False

    lgd_shape_names = fields.Char(
        string="Shape", compute='_compute_lgd_shape_names')

    @api.depends('order_line.shapes', 'order_line.is_replaced')
    def _compute_lgd_shape_names(self):
        """Each shape on the order once, in line order. The website sends them
        as 'round' or 'sq_cushion' ('Sq. cushion' here) and a melee parcel can hold several."""
        for order in self:
            shapes = {}
            for line in order.order_line:
                if line.is_replaced:
                    continue
                for shape in (line.shapes or '').split(','):
                    name = ' '.join(re.split(r'[\s_.]+', shape)).strip().title()
                    if name:
                        shapes[name] = True
            order.lgd_shape_names = ', '.join(shapes) or False

    # A Procurement user limited to some stone lists sees only those lines of
    # an order. This is on screen only: the form shows procurement_line_ids,
    # a filtered view of the same lines, while business logic (order status,
    # PO auto-confirm, Augmont sync) keeps reading every line via order_line.
    is_stone_restricted = fields.Boolean(compute='_compute_is_stone_restricted')
    procurement_line_ids = fields.One2many(
        'sale.order.line', 'order_id', string="Order Lines",
        domain=lambda self: self._procurement_visible_line_domain())

    @api.depends_context('uid')
    def _compute_is_stone_restricted(self):
        restricted = self._is_stone_restricted_user()
        for order in self:
            order.is_stone_restricted = restricted

    @api.model
    def _is_stone_restricted_user(self):
        user = self.env.user
        return (user.has_group('contact_stage_bar.group_lgd_procurement')
                and not user.has_group('contact_stage_bar.group_lgd_procurement_manager')
                and not user.has_group('contact_stage_bar.group_lgd_procurement_all_orders')
                and not user.has_group('base.group_system'))

    @api.model
    def _procurement_visible_line_domain(self):
        """Lines a restricted user may see: the stone lists ticked on their
        user form (LGD Procurement — Stone Access). Section/note lines always
        show; with no list ticked, no stone line does."""
        if not self._is_stone_restricted_user():
            return []
        allowed = [
            [('stone_type', '=', stone_type), ('stone_certification_type', '=', certification)]
            for segment, (stone_type, certification) in self._PROCUREMENT_ORDER_SEGMENTS.items()
            if self.env.user.has_group('contact_stage_bar.group_lgd_procurement_' + segment)
        ]
        return expression.OR([[('display_type', '!=', False)]] + (allowed or [[('id', '=', 0)]]))

    @api.model
    def _procurement_orders_action(self, action_xmlid, name, segment=None):
        """Build the sale.order list action behind Procurement > Orders.

        Every list applies the same group-aware visibility; ``segment`` (a key
        of _PROCUREMENT_ORDER_SEGMENTS) narrows it to orders holding that kind
        of stone.
        """
        action_vals = dict(self.env.ref('sale.action_orders').sudo().read()[0])
        # Point at the calling server action so the breadcrumb shows its own
        # name instead of "Sales".
        action_vals['id'] = self.env.ref(action_xmlid).id
        action_vals['name'] = name
        action_vals['display_name'] = name
        action_vals.pop('path', None)
        action_vals.pop('xml_id', None)
        # menu's own groups govern access (e.g. view-only LGD Accounting).
        action_vals.pop('groups_id', None)
        action_vals['context'] = {'create': False, 'hide_cog_menu': True}

        user = self.env.user
        if (user.has_group('base.group_system')
                or user.has_group('contact_stage_bar.group_lgd_accounting')):
            # Admin and view-only Accounting see every order.
            domain = []
        elif (user.has_group('contact_stage_bar.group_lgd_procurement')
                or user.has_group('contact_stage_bar.group_lgd_sales_manager')):
            # LGD Procurement and Sales Manager see ALL orders EXCEPT those
            # belonging to Ankit and Aarav.
            domain = ['|', ('user_id', '=', False), ('user_id.login', 'not in', ['ankit.mehta@augmont.com', 'aarav.bafna@augmont.com'])]
        else:
            # Standard salesperson sees ONLY their own records.
            domain = [('user_id', '=', self.env.uid)]

        if segment:
            stone_type, certification = self._PROCUREMENT_ORDER_SEGMENTS[segment]
            domain = expression.AND([domain, [('order_line', 'any', [
                ('stone_type', '=', stone_type),
                ('stone_certification_type', '=', certification),
            ])]])

        action_vals['domain'] = domain
        return action_vals

    # Roles that do not see Expiration or the order date on the order form.
    _LGD_HIDE_ORDER_DATES_GROUPS = (
        'contact_stage_bar.group_lgd_procurement',
        'contact_stage_bar.group_lgd_procurement_manager',
        'contact_stage_bar.group_lgd_sales',
        'contact_stage_bar.group_lgd_sales_manager',
        'contact_stage_bar.group_lgd_regional_sales_head',
        'contact_stage_bar.group_lgd_superadmin',
    )

    @api.model
    def get_view(self, view_id=None, view_type='form', **options):
        result = super().get_view(view_id, view_type, **options)
        if view_type != 'form':
            return result
        user = self.env.user
        procurement_only = (
            user.has_group('contact_stage_bar.group_lgd_procurement')
            and not user.has_group('contact_stage_bar.group_lgd_sales')
            and not user.has_group('base.group_system'))
        hide_dates = any(user.has_group(group)
                         for group in self._LGD_HIDE_ORDER_DATES_GROUPS)
        if not (procurement_only or hide_dates):
            return result
        arch = etree.fromstring(result['arch'])
        if procurement_only:
            chatters = arch.xpath('//chatter')
            for node in chatters:
                node.getparent().remove(node)
            if chatters:
                arch.set('class', ' '.join(
                    filter(None, [arch.get('class'), 'o_lgd_form_full_width'])))
        if hide_dates:
            # Hide Expiration and the order date (labelled Quotation Date or
            # Order Date by state). Invisible, not removed, so modifiers that read these fields still work.
            for node in arch.xpath(
                    "//field[@name='validity_date' or @name='date_order'][not(ancestor::field)]"
                    " | //label[@for='validity_date' or @for='date_order'][not(ancestor::field)]"):
                node.set('invisible', '1')
                parent = node.getparent()
                if node.tag == 'label' and 'o_td_label' in (parent.get('class') or ''):
                    parent.set('invisible', '1')
        result['arch'] = etree.tostring(arch, encoding='unicode')
        return result

class SaleOrderCancelInherited(models.TransientModel):
    _inherit = 'sale.order.cancel'

    def action_cancel(self):
        self.ensure_one()
        order = self.env['sale.order'].browse(self._context.get('active_id'))
        
        if order:
            _logger.info("🚨 CANCEL ACTION TRIGGERED for order %s", order.name)
            
            # First: Update ALL line statuses to 'cancelled'
            for line in order.order_line:
                old_status = line.availability_status
                line.write({'availability_status': 'cancelled'})
                _logger.info(
                    "❌ CANCEL: Line %s | %s → 'cancelled'",
                    line.order_number or line.product_id.name,
                    old_status
                )
            
            # Second: Call parent to handle Odoo's cancel logic
            result = super(SaleOrderCancelInherited, self).action_cancel()
            
            # Third: Explicitly update order status
            order.write({'sdk_augmont_status': 'Cancelled'})
            _logger.info("❌ CANCEL: Order %s → Status: Cancelled", order.name)
            
            # Fourth: Force recompute to ensure consistency
            order._compute_order_status_from_lines()
            _logger.info("✅ CANCEL: Recompute complete for %s", order.name)
            
            return result
        
        return {'type': 'ir.actions.act_window_close'}

class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'
    
    translated_product_name = fields.Char(string="Translated Product Name")

    order_number = fields.Char(string="Order Number")
    is_custom_product = fields.Boolean()

    # ── Stone replacement links ──────────────────────
    # On the ORIGINAL (unavailable) line once its replacement completes.
    replaced_by_line_id = fields.Many2one(
        'sale.order.line', string="Replaced By", copy=False, index=True)
    # On the NEW (replacement) line, pointing back at the stone it replaces.
    replaces_line_id = fields.Many2one(
        'sale.order.line', string="Replaces", copy=False, index=True)
    lgd_pre_replacement_status = fields.Char(
        string="Status Before Replacement", copy=False)

    # True on the original once replaced — drives the "Replaced" badge.
    is_replaced = fields.Boolean(
        string="Is Replaced", compute='_compute_is_replaced', store=True)
    # Set on a replacement line that still needs Sales confirmation
    # Cleared on Confirm, the line stays otherwise.
    replacement_pending_sales = fields.Boolean(
        string="Replacement Pending Sales", copy=False)

    # ── Where the replacement came from ──────────────────────────────
    # The links above say WHICH stone replaced which. These say WHO asked
    # and WHY, which only the website knows: a customer-raised replacement
    # and a procurement-raised one are indistinguishable without them, and
    # the reason never reaches Odoo any other way.
    lgd_replacement_source = fields.Selection(
        [('odoo', 'Odoo (Procurement)'), ('website', 'LGD Website')],
        string="Replacement Raised By", copy=False)
    # The website's own id for the replacement event. Unique, so a retried
    # POST cannot create a second replacement for the same request.
    lgd_replacement_request_id = fields.Char(
        string="Website Replacement ID", copy=False, index=True)
    lgd_replacement_reason_code = fields.Char(
        string="Replacement Reason Code", copy=False)
    lgd_replacement_reason_label = fields.Char(
        string="Replacement Reason", copy=False)
    lgd_replacement_reason_note = fields.Text(
        string="Replacement Comment", copy=False)
    lgd_replacement_requested_by = fields.Char(
        string="Replacement Requested By", copy=False)
    lgd_replacement_requested_email = fields.Char(
        string="Requester Email", copy=False)
    lgd_replacement_requested_role = fields.Char(
        string="Requester Role", copy=False)
    # The website's timestamp, not Odoo's: the two clocks differ and the
    # customer's own record of when they asked is the one that matters.
    lgd_replacement_requested_at = fields.Datetime(
        string="Replacement Requested At", copy=False)

    _sql_constraints = [
        ('lgd_replacement_request_id_uniq',
         'UNIQUE(lgd_replacement_request_id)',
         'This website replacement request has already been processed.'),
    ]

    @api.depends('replaced_by_line_id')
    def _compute_is_replaced(self):
        for line in self:
            line.is_replaced = bool(line.replaced_by_line_id)

    @api.model
    def _lgd_backfill_replaced_status(self):
        """One-time: older replaced lines were stored as 'cancelled'. Now that
        'replaced' is a real status shown as "Replaced", move them over. Runs on
        upgrade; idempotent."""
        lines = self.sudo().search([
            ('replaced_by_line_id', '!=', False),
            ('availability_status', '=', 'cancelled'),
        ])
        if lines:
            lines.with_context(from_replacement_engine=True).write(
                {'availability_status': 'replaced'})
        return len(lines)

    @api.model
    def _lgd_backfill_offline_line_type(self):
        lines = self.sudo().search([
            ('line_type', '=', 'lgd'),
            ('stone_certification_type', '=', 'non_certified'),
            ('order_id.order_source', '=', 'offline'),
        ])
        if lines:
            _logger.info(
                "[MELEE] filing %d offline non-certified line(s) as MELEE: "
                "%s%s", len(lines), lines.ids[:20],
                ' ...' if len(lines) > 20 else '')
            lines.write({'line_type': 'melee'})
        return len(lines)

    @api.model
    def _lgd_clear_dead_replacement_pending(self):

        lines = self.sudo().search([
            ('replacement_pending_sales', '=', True),
            ('availability_status', 'in',
             list(self._LGD_REPLACEMENT_DEAD_STATUSES)),
        ])
        if lines:
            _logger.info(
                "[REPLACEMENT] clearing stale pending-confirmation flag on "
                "%d dead line(s): %s", len(lines), lines.ids)
            lines.write({'replacement_pending_sales': False})
        return len(lines)

    # Availability shown in lists: a replaced line stays 'cancelled' underneath
    # (so order-status/amount logic is unchanged) but reads "Replaced" for the
    # user. Non-replaced lines show their normal availability label.
    availability_display = fields.Char(
        string="Availability", compute='_compute_availability_display')

    @api.depends('availability_status', 'is_replaced')
    def _compute_availability_display(self):
        labels = dict(self._fields['availability_status'].selection)
        for line in self:
            if line.is_replaced:
                line.availability_display = _("Replaced")
            else:
                line.availability_display = labels.get(line.availability_status, '')

    @staticmethod
    def _replacement_origin(line):
        """The line's stone origin (lab_grown / natural). Prefer the product's
        own stone_type (real data set from IGI or manual entry); fall back to
        the line-level classification for website stones that predate it."""
        return line.product_template_id.stone_type or line.stone_type

    @api.constrains('replaces_line_id')
    def _check_replacement_origin(self):
        """Hard block lab-grown can never replace natural and vice
        versa. Enforced as a model constraint so it cannot be bypassed via RPC,
        not only in the Replace Stone wizard."""
        for line in self:
            original = line.replaces_line_id
            if not original:
                continue
            orig_origin = self._replacement_origin(original)
            new_origin = self._replacement_origin(line)
            if orig_origin and new_origin and orig_origin != new_origin:
                labels = {'lab_grown': 'Lab Grown', 'natural': 'Natural'}
                raise ValidationError(_(
                    "A %s stone cannot replace a %s stone. The replacement's "
                    "origin must match the original.",
                    labels.get(new_origin, new_origin),
                    labels.get(orig_origin, orig_origin),
                ))

    # Manual Stone Replacement — reusable logic 
    # Kept on the model, not inside the wizard, so the deferred
    # Replacement Engine can call the same code. The wizard only collects input and calls these.

    @api.model
    def _replacement_resolve_product(self, vals):
        """Find an existing product by certificate / vendor / LGD stock number
        else create one from the given spec vals. Used for both the
        IGI-filled and the manually typed stone."""
        Product = self.env['product.template']
        if (vals.get('certificate') or '').strip() and \
                not vals.get('website_product_id'):
            vals = {**vals, **Product._lgd_platform_stone(vals['certificate'])}
        pairs = [
            ('certificate', (vals.get('certificate') or '').strip()),
            ('stock_number', (vals.get('stock_number') or '').strip()),
            ('lgd_stock_number', (vals.get('lgd_stock_number') or '').strip()),
        ]
        domain = [(f, '=', v) for f, v in pairs if v]
        product = Product
        if domain:
            product = Product.search(['|'] * (len(domain) - 1) + domain, limit=1)
        if product:

            fill = {}
            if not product.treatments:
                fill['treatments'] = vals.get('treatments') or 'None'
            if not product.fluorescence_intensity:
                fill['fluorescence_intensity'] = (
                    vals.get('fluorescence_intensity') or 'None')
            if not product.fluorescence_color:
                fill['fluorescence_color'] = (
                    vals.get('fluorescence_color') or 'None')
            # Identity and grading the record is missing but the caller
            # supplied. The match above can land on a product found by stock
            # number alone - one created earlier with no certificate - and
            # returning it untouched then fails the certified-replacement
            # check with a certificate that WAS sent sitting in the payload,
            # unread. Only blanks are filled: what the record already holds
            # is the stone as Odoo knows it, and must not be rewritten.
            for field in ('certificate', 'certificate_type', 'labs',
                          'stock_number', 'lgd_stock_number', 'shapes',
                          'color', 'clarity', 'cut', 'polish', 'symmetry',
                          'weight_carat', 'measurements', 'table_pct',
                          'depth_pct', 'stone_type',
                          'website_product_id', 'final_price',
                          'final_price_margin'):
                supplied = vals.get(field)
                if supplied and not product[field]:
                    fill[field] = supplied
            if fill:
                product.write(fill)
                _logger.info(
                    "[REPLACEMENT] Filled %s on existing product %s from the "
                    "payload.", ', '.join(sorted(fill)), product.id)
            return product
        create_vals = dict(vals)
        create_vals.setdefault('name', '[NEW]')
        product = Product.create(create_vals)
        composed = product._name_from_self()
        if composed:
            product.name = composed
        return product

    @api.model
    def _replacement_check_duplicate(self, certificate, exclude_line=None):
        if not certificate:
            return
        bare = certificate.strip()
        if bare[:2].upper() == 'LG':
            bare = bare[2:].strip()
        if not bare:
            return
        pattern = bare.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        domain = [
            '|',
            ('certificate', '=ilike', pattern),
            ('certificate', '=ilike', 'LG' + pattern),
            ('availability_status', 'not in', ('cancelled', 'not_available', 'replaced')),
        ]
        if exclude_line:
            domain.append(('id', '!=', exclude_line.id))
        dup = self.env['sale.order.line'].sudo().search(domain, limit=1)
        if dup:
            raise UserError(_(
                "Certificate %s is already on order %s. A stone cannot be used "
                "on two open orders.", certificate, dup.order_id.name))

    # Cut-quality words that ride along with a shape name; stripped so the
    # website's short form ("round") matches IGI's full form ("Round Brilliant").
    _SHAPE_NOISE_WORDS = {'brilliant', 'cut', 'modified', 'step', 'mixed', 'old'}

    _SHAPE_CUTTING_STYLES = (
        (('cornered', 'square', 'step'), 'asscher'),
        (('cornered', 'step'), 'emerald'),
        (('square', 'emerald'), 'asscher'),
        (('sq.', 'emerald'), 'asscher'),
        (('cornered', 'square'), 'radiant'),
        (('cornered', 'rectangular'), 'radiant'),
        (('square', 'modified', 'brilliant'), 'princess'),
        (('rectangular', 'modified', 'brilliant'), 'princess'),
    )

    @staticmethod
    def _normalize_shape(shape):
        """Canonical shape token for matching: lower-cased core words with the
        cut-quality descriptors removed, so 'Round Brilliant', 'round' and
        'ROUND BRILLIANT CUT' all compare equal - and a report's formal
        cutting style mapped to its trade name, so IGI's 'Cut-Cornered
        Rectangular Modified Brilliant' compares equal to 'Radiant'."""
        if not shape:
            return ''
        cleaned = shape.strip().lower().replace('_', ' ').replace('-', ' ')
        words = cleaned.split()
        for required, trade_name in SaleOrderLine._SHAPE_CUTTING_STYLES:
            if all(w in words for w in required):
                return trade_name
        words = [w for w in words
                 if w not in SaleOrderLine._SHAPE_NOISE_WORDS]
        return ' '.join(words)

    def _replacement_check_hard_rules(self, product):
        """Wizard-time hard checks against the original line.
        Origin is also enforced by the _check_replacement_origin constraint, so
        it holds even against a raw RPC write."""
        self.ensure_one()
        labels = {'lab_grown': 'Lab Grown', 'natural': 'Natural'}
        orig_origin = self._replacement_origin(self)
        new_origin = product.stone_type
        if orig_origin and new_origin and orig_origin != new_origin:
            raise UserError(_(
                "A %s stone cannot replace a %s stone.",
                labels.get(new_origin, new_origin),
                labels.get(orig_origin, orig_origin)))
        if self.stone_certification_type == 'certified':
            # Tested against the certificate the ORIGINAL actually holds, not
            # the classification alone. The rule exists to stop a certified
            # stone being swapped for an uncertified one; where the original
            # carries no certificate there is nothing to protect, and
            # demanding one of the replacement only blocks a legitimate swap.
            # A spec-based line whose stone is not sourced yet is exactly
            # that case.
            if (self.certificate or '').strip() and not product.certificate:
                raise UserError(_(
                    "The original stone is certified (%(orig)s), so the "
                    "replacement needs a certificate number too. The "
                    "replacement stone sent (%(new)s) has none — check that "
                    "productDetails.certNumber is set.",
                    orig=self.certificate,
                    new=(product.lgd_stock_number or product.stock_number
                         or product.name or 'no identifier')))
            orig_shape = self._normalize_shape(self.shapes)
            new_shape = self._normalize_shape(product.shapes)
            if orig_shape and new_shape and orig_shape != new_shape:
                raise UserError(_(
                    "Shape must match: the original is %s, the replacement is %s.",
                    self.shapes, product.shapes))

    def _replacement_customer_price(self, product, gross_total):
        """Replacement customer price. Platform stones use the
        website sell price; IGI / manual stones use gross x (1 + margin band %).
        Never falls back to vendor cost."""
        self.ensure_one()
        if product.website_product_id and product.final_price_margin > 0:
            # The website's sell price is in USD; an INR order charges it at
            # the order's own rate rather than reading dollars as rupees.
            price = product.final_price_margin
            if (self.order_id.currency_id.name or 'USD') != 'USD':
                price *= self.order_id._lgd_offline_inr_rate() or 1.0
            return price
        margin_pct = self.env['lgd.margin']._get_margin_pct_for_carat(
            product.carat_value)
        return gross_total * (1 + margin_pct / 100.0)

    def _replacement_price_outcome(self, product, gross_total):
        """Compare replacement vs original customer price and decide whether
        Sales must confirm. Server-side; the caller shows
        each figure only to the right audience."""
        self.ensure_one()
        original_price = self.price_unit  #never subtotal / total
        replacement_price = self.order_id.currency_id.round(
            self._replacement_customer_price(product, gross_total))
        increase_pct = 0.0
        if original_price:
            increase_pct = (replacement_price - original_price) / original_price * 100.0
        threshold = self.env['lgd.margin']._get_replacement_threshold_pct()
        within_threshold = increase_pct <= threshold
        lab_changed = ((self.labs or '').strip().upper()
                       != (product.labs or '').strip().upper())
        reasons = []
        if not within_threshold:
            reasons.append(_("price is %.2f%% above the original (limit %.2f%%)",
                             increase_pct, threshold))
        if lab_changed:
            reasons.append(_("the lab differs from the original"))

        final_price_unit = (min(original_price, replacement_price)
                            if within_threshold else replacement_price)
        return {
            'original_price': original_price,
            'replacement_price': replacement_price,
            'increase_pct': increase_pct,
            'threshold': threshold,
            'within_threshold': within_threshold,
            'needs_sales': bool(reasons),
            'reasons': reasons,
            'final_price_unit': final_price_unit,
        }

    def _replacement_create_po(self, product, vendor, gross_total, sale_line,
                               price_per_carat=None):
        """Raise the vendor PO for the replacement: origin,
        order_number and location like the Add Product wizard, priced at gross
        cost, with vendor terms filled from the stone classification.

        sale_line is the replacement order line this PO exists to buy. It is
        required, not optional: without sale_line_id the PO line never reaches
        Logistics' Expected Stones, so the replacement stone is ordered from
        the vendor and then silently drops out of the flow (§10.3, P10)."""
        self.ensure_one()
        order = self.order_id
        po = self.env['purchase.order'].create({
            'partner_id': vendor.id,
            'origin': order.name,
            'location': order.location,
            'order_number': order.sdk_augmont_number,
            # Match the Sale Order's currency (USD/INR) so the Bank Rate shows
            # for USD orders; fall back to INR when the SO has no currency.
            'currency_id': order.currency_id.id or order._lgd_inr_currency_id(),
        })
        po_line = self.env['purchase.order.line'].create({
            'order_id': po.id,
            'product_id': product.product_variant_id.id,
            'name': product.name,
            'product_qty': 1,
            'price_unit': gross_total,
            'date_planned': fields.Datetime.now(),
            'stone_type': product.stone_type or self.stone_type,
            'stone_certification_type': self.stone_certification_type,
            'sale_line_id': sale_line.id,
            # "Procurement Price/carat" on the PO line. Without this only the
            # gross total survived the wizard and the per-carat rate the buyer
            # actually agreed was lost.
            'rate_usd': price_per_carat or 0.0,
        })
        discount, days = po_line._get_vendor_terms(vendor)
        po_line.write({'discount_percent': discount, 'payment_days': days})
        return po

    def _create_replacement(self, product, vendor, gross_total, price_outcome,
                            price_per_carat=None, new_order_number=None,
                            provenance=None):
        """Create the replacement line and its PO, then complete immediately or
        leave it pending Sales confirmation.

        `new_order_number` is the website's id for the REPLACEMENT line. The
        website knows it when the customer picked the stone there, and sends
        it; a procurement-raised replacement has none and is left WITHOUT an
        id until replace-product returns one.

        It used to inherit the original's id so the stone was "still
        reportable", but it never actually was: two lines under one id are
        deduped in _lgd_status_entries_deduped and the ORIGINAL always wins,
        so the replacement's status was dropped every time. All the copy
        achieved was showing an id on a stone the website has never heard
        of - the same number on both rows of the order. A line with no
        order_number is simply skipped by the status push, which is the
        truthful behaviour: there is nothing on the website to update yet.

        `provenance` carries who asked and why, for a website-raised request.
        """
        self.ensure_one()
        order = self.order_id
        needs_sales = price_outcome['needs_sales']
        # Procurement Price/carat is a stored compute seeded from the RFQ price
        vendor_price_vals = {}
        if price_per_carat and 'procurement_price_per_carat' in self._fields:
            vendor_price_vals['procurement_price_per_carat'] = price_per_carat
        new_line = self.env['sale.order.line'].with_context(
            from_replacement_engine=True,
        ).create({
            'order_id': order.id,
            'is_custom_product': True,
            'product_id': product.product_variant_id.id,
            'product_template_id': product.id,
            'name': product.name,
            'product_uom_qty': 1,
            'price_unit': price_outcome['final_price_unit'],
            'vendor_id': vendor.id,
            'order_number': (str(new_order_number).strip()
                             if new_order_number else False),
            'availability_status': 'diamond_booked',
            'replaces_line_id': self.id,
            'replacement_pending_sales': needs_sales,
            'lgd_replacement_source': (provenance or {}).get(
                'source', 'odoo'),
            **{k: v for k, v in (provenance or {}).items() if k != 'source'},
            **vendor_price_vals,
        })

        if product.list_price != price_outcome['final_price_unit']:
            product.sudo().list_price = price_outcome['final_price_unit']

        if not new_line:
            # Belt and braces behind the exemption above. Carrying on here is
            # what turned a blocked insert into lost data: a PO with no
            # sale_line_id that can never reach Logistics, a Sales approval
            # activity for a line that does not exist, and the original stone
            # closed as Replaced with replaced_by_line_id empty.
            raise UserError(_(
                "The replacement line could not be created for %(stone)s, so "
                "nothing was changed. Nothing has been replaced — please "
                "report this with the order number (%(order)s)."
            ) % {
                'stone': self.product_template_id.display_name or self.id,
                'order': order.name,
            })
        # Tell the website about a replacement IT did not ask for. Only an
        # Odoo-raised one: a website-raised replacement arrives with its own
        # order id already allocated, and pushing it back would be telling
        # them what they just told us. Never allowed to raise - Procurement
        # has made this change and a website outage must not undo it.
        if (provenance or {}).get('source', 'odoo') == 'odoo':
            try:
                order._lgd_push_replacement(self, new_line)
            except Exception as exc:
                _logger.error(
                    "[REPLACEMENT PUSH] Order %s: %s. The replacement is "
                    "saved in Odoo; the retry queue will re-send it.",
                    order.name, exc)
        self._replacement_create_po(product, vendor, gross_total, new_line,
                                    price_per_carat=price_per_carat)
        # Mark the original "Replaced" immediately on Submit — both paths.
        # When the change still needs Sales sign-off we ALSO raise the activity;
        # a later rejection reverts the original back to Not available.
        self._replacement_complete(new_line)
        if needs_sales:
            self._replacement_request_sales_confirmation(new_line, price_outcome)
        return new_line

    def _replacement_complete(self, new_line):
        """Link the pair and close the original: the old line goes
        not_available or qc_fail -> replaced (a dedicated status shown as
        "Replaced" and treated as cancelled by the status/API logic); the new
        line stays diamond_booked. The status it came from is kept in
        lgd_pre_replacement_status so a rejection can put it back."""
        self.ensure_one()
        self.replaced_by_line_id = new_line.id
        if new_line.replaces_line_id.id != self.id:
            new_line.replaces_line_id = self.id
        self.with_context(from_replacement_engine=True).write({
            'lgd_pre_replacement_status': self.availability_status,
            'availability_status': 'replaced',
        })
        self.order_id.message_post(body=_(
            "Stone replaced: %(old)s -> %(new)s.",
            old=self.product_template_id.display_name or self.id,
            new=new_line.product_template_id.display_name or new_line.id))

    def _replacement_request_sales_confirmation(self, new_line, price_outcome):
        """Assign a Sales activity. Sales sees the spec change and
        the proposed customer price only — never vendor or cost."""
        self.ensure_one()
        order = self.order_id
        note = _(
            "Replacement pending your confirmation on %(invoice)s.<br/>"
            "Original: %(orig)s<br/>Replacement: %(repl)s<br/>"
            "Proposed price: %(price).2f (was %(was).2f)<br/>Reason: %(reasons)s"
        ) % {
            'invoice': order.sdk_augmont_number or order.name,
            'orig': self.product_template_id.display_name,
            'repl': new_line.product_template_id.display_name,
            'price': price_outcome['replacement_price'],
            'was': price_outcome['original_price'],
            'reasons': '; '.join(price_outcome['reasons']),
        }
        order.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=_("Confirm stone replacement"),
            note=note,
            user_id=(order.user_id.id or self.env.user.id))

    def _replacement_close_activity(self, feedback=None):
        """Mark the Sales confirmation activity done."""
        order = (self.replaces_line_id.order_id or self.order_id)
        acts = self.env['mail.activity'].search([
            ('res_model', '=', 'sale.order'),
            ('res_id', '=', order.id),
            ('summary', '=', 'Confirm stone replacement'),
        ])
        for act in acts:
            act.action_feedback(feedback=feedback or '')

    def action_replacement_confirm(self):
        """Sales confirms a pending replacement. The original was already marked
        Replaced at Submit time, so confirmation only clears the pending flag and
        closes the activity."""
        self.ensure_one()
        if not self.replacement_pending_sales:
            raise UserError(_("This line is not pending replacement confirmation."))
        self.replacement_pending_sales = False
        self._replacement_close_activity(feedback="Confirmed")

    def action_replacement_reject(self):
        """Open the reject-reason wizard."""
        self.ensure_one()
        if not self.replacement_pending_sales:
            raise UserError(_("This line is not pending replacement confirmation."))
        return {
            'type': 'ir.actions.act_window',
            'name': _("Reject Replacement"),
            'res_model': 'stone.replacement.reject',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_line_id': self.id},
        }

    def action_open_replace_stone(self):
        """Open the Replace Stone wizard for this unavailable line
        Operations roles only — enforced by the
        wizard's ACL and by the button's group on the view."""
        self.ensure_one()
        # Two separate reasons, said separately: a melee user told their
        # parcel is the wrong availability goes and changes the availability,
        # and is refused again for a reason nobody named.
        if self.line_type not in LGD_REPLACEABLE_LINE_TYPES:
            raise UserError(_(
                "Replace Stone is for a single certified stone. This line is "
                "a MELEE parcel - a weight of many stones - so there is no "
                "one stone to swap. Cancel the parcel line or re-source it "
                "instead."))
        if self.availability_status not in LGD_REPLACEABLE_STATUSES:
            raise UserError(_(
                "Replace Stone applies only to a stone line whose "
                "availability is Not available or QC Fail."))
        return {
            'type': 'ir.actions.act_window',
            'name': _("Replace Stone"),
            'res_model': 'stone.replacement',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_sale_line_id': self.id},
        }

    def _replacement_do_reject(self, reason):
        """Reject a pending replacement. Cancel the replacement line and revert
        the original — marked Replaced at Submit time — back to Not available so
        it can be replaced again or cancelled. Draft POs are cleaned up by the
        cancel write."""
        self.ensure_one()
        original = self.replaces_line_id
        self.replacement_pending_sales = False
        self.with_context(from_replacement_engine=True).write(
            {'availability_status': 'cancelled'})
        # Undo the "Replaced" state on the original: unlink the pair and put it
        # back to Not available.
        if original:
            original.with_context(from_replacement_engine=True).write({
                'replaced_by_line_id': False,
                'availability_status': (
                    original.lgd_pre_replacement_status or 'not_available'),
                'lgd_pre_replacement_status': False,
            })
        self._replacement_close_activity(feedback=reason)
        if original:
            original.order_id.message_post(body=_(
                "Replacement for %(stone)s was rejected by Sales; the stone "
                "is back on the replacement list. Reason: %(reason)s",
                stone=original.product_template_id.display_name or original.id,
                reason=reason or _("(none given)")))
    # Editable so the (i) popup can enter a Certificate Number and Fetch from
    # IGI (writes through to the product). The order-line lists show it with an
    # explicit readonly="1", so they stay read-only.
    certificate = fields.Char(related='product_template_id.certificate', string="Certificate Number", readonly=False)
    carat_weight = fields.Char(
        string="Carat Weight",
        compute='_compute_carat_weight', store=True, readonly=False,
        help="Carat weight of the stone on this line.")

    @api.depends('product_template_id.weight_carat')
    def _compute_carat_weight(self):
        """Default to the product's weight, but let the line keep its own.

        This was a plain related field on product_template_id.weight_carat,
        which works while one product is one stone - true for a certified
        line, where the product is created for that stone alone.

        It is not true offline. There a whole RFQ's worth of lines share one
        generic product ("Non-Certified - Pear"), so the product carries no
        weight and the related field could only ever read blank; worse, being
        related it was read-only, so the per-stone weight the RFQ had already
        worked out was silently discarded on the way to the sale order.

        Stored and writable, so a line that was given a weight keeps it, and
        one that was not still falls back to its product.
        """
        for line in self:
            if not line.carat_weight:
                line.carat_weight = line.product_template_id.weight_carat or False
    polish = fields.Char(string='Polish', related='product_template_id.polish')
    symmetry = fields.Char(string='Symmetry', related='product_template_id.symmetry')
    color = fields.Char(related='product_template_id.color', string="Color")
    clarity = fields.Char(related='product_template_id.clarity', string="Clarity")
    shapes = fields.Char(related='product_template_id.shapes', string="Shapes")
    cut = fields.Char(string='Cut',related='product_template_id.cut')
    # image_augmont = fields.Char(related='product_template_id.image_augmont', string="Image", store=True)
    final_price = fields.Float(related='product_template_id.final_price',string="Vendor Price" ) 
    final_price_margin = fields.Float(related='product_template_id.final_price_margin', string="Final Price")
    stock_number = fields.Char(related='product_template_id.stock_number', string="Vendor SKU")
    # ── LGD SKU: per LINE, not per product ────────────────────────────────
    lgd_own_stock_number = fields.Char(
        string="Line LGD SKU", copy=False, readonly=True, index=True,
        help="SKU minted for this specific line, used when the product record "
             "is shared across several lines.")

    lgd_stock_number = fields.Char(
        string="LGD SKU", compute='_compute_lgd_stock_number',
        store=True, readonly=True,
        help="The SKU that identifies the goods on this line.")

    @api.depends('lgd_own_stock_number', 'product_template_id.lgd_stock_number')
    def _compute_lgd_stock_number(self):
        for line in self:
            line.lgd_stock_number = (
                line.lgd_own_stock_number
                or line.product_template_id.lgd_stock_number)

    def _lgd_assign_own_stock_numbers(self):
        Product = self.env['product.template']
        for line in self:
            if line.display_type or line.lgd_own_stock_number:
                continue
            template = line.product_template_id
            if not template or template.certificate:
                continue

            if template.website_product_id:
                continue
            if not template.lgd_stock_number:
                # Natural stones get no SKU at all - nothing to make unique.
                continue
            number = Product._lgd_next_offline_stock_number()
            if number:
                line.lgd_own_stock_number = number
    vendor_id = fields.Many2one(
        'res.partner', string="Vendor Company",
        domain="[('partner_kind', '=', 'supplier')]")
    can_edit_vendor = fields.Boolean(compute='_compute_can_edit_vendor')
    lgd_can_edit_stone_classification = fields.Boolean(
        compute='_compute_lgd_can_edit_stone_classification')

    _LGD_CLOSED_LINE_STATUSES = ('not_available', 'cancelled', 'qc_fail')

    # Statuses that make a pending Sales confirmation moot. Confirm / Reject
    # asks "do you accept this replacement stone?" - once the stone has been
    # cancelled, replaced again, or has gone back on the unavailable pile,
    # there is nothing left to accept. Reject is the dangerous half: it
    # reverts the ORIGINAL line to Not available, which on a cancelled order
    # resurrects a dead stone inside it.
    _LGD_REPLACEMENT_DEAD_STATUSES = (
        'cancelled', 'replaced', 'not_available', 'qc_fail')

    lgd_line_closed = fields.Boolean(
        compute='_compute_lgd_line_closed', string="Line closed")

    @api.depends('availability_status')
    def _compute_lgd_line_closed(self):
        for line in self:
            origin = line._origin
            saved = (origin.availability_status if origin
                     else line.availability_status)
            line.lgd_line_closed = saved in self._LGD_CLOSED_LINE_STATUSES

    @api.depends_context('uid')
    @api.depends('lgd_line_closed')
    def _compute_can_edit_vendor(self):
        user = self.env.user
        allowed = (
            user.has_group('base.group_system')
            or user.has_group('contact_stage_bar.group_lgd_superadmin')
            or user.has_group('contact_stage_bar.group_lgd_procurement')
        )
        for line in self:
            # Availability itself is NOT gated here: a QC Fail line still has
            # to be movable to Cancelled, which is can_edit_availability's job.
            line.can_edit_vendor = allowed and not line.lgd_line_closed

    @api.depends_context('uid')
    @api.depends('lgd_line_closed')
    def _compute_lgd_can_edit_stone_classification(self):
        user = self.env.user
        allowed = (
            user.has_group('base.group_system')
            or user.has_group('contact_stage_bar.group_lgd_superadmin')
            or user.has_group('contact_stage_bar.group_lgd_procurement')
        )

        for line in self:
            line.lgd_can_edit_stone_classification = (
                allowed and not line.lgd_line_closed)

    # Who may change the Availability selection on the Sale Order: Admin /
    # LGD SuperAdmin / LGD Procurement / LGD Procurement Manager (the last two
    # via the group_lgd_procurement membership). Everyone else — the Sales
    # family and any other internal group — sees it read-only.
    can_edit_availability = fields.Boolean(compute='_compute_can_edit_availability')

    #: Statuses a person may still set by hand on a CONFIRMED order.
    #: Everything omitted here is in flight or terminal — its status is owned
    #: by the pack, dispatch and delivery steps, so it must not be re-typed
    #: (that was the original complaint about Payment Pending). The pre-flight
    #: Deliberately the minimum: diamond_booked is here only because a
    #: replacement stone is born at that status on an already-confirmed order,
    #: and Procurement must be able to move it on. Once it reaches confirmed it
    #: locks like any other line.
    _LGD_HAND_EDITABLE_STATUSES = (
        'qc_fail',          # retire a stone QC rejected
        'diamond_booked',   # a replacement, so Procurement can confirm it
        'dispatched',
        'return_of_order',
        're_dispatched',
        'delivered',
    )

    @api.depends_context('uid')
    @api.depends('availability_status', 'order_id.state')
    def _compute_can_edit_availability(self):
        """Who may change Availability, and on which lines.

        Before the order is confirmed the grid works as it always has: the
        Procurement roles set Diamond Booked / Confirmed / Not available while
        the quotation is being built.

        Once the order is confirmed, only the pre-flight statuses in
        _LGD_HAND_EDITABLE_STATUSES stay open. A Payment Pending or Dispatched
        line must not be re-typed by hand — its status is owned by the pack,
        dispatch and delivery steps. A replacement stone is born at
        diamond_booked on an already-confirmed order, so those stay editable
        or the replacement could never be moved on to confirmed.
        """
        user = self.env.user
        allowed_role = (
            user.has_group('base.group_system')
            or user.has_group('contact_stage_bar.group_lgd_superadmin')
            or user.has_group('contact_stage_bar.group_lgd_procurement')
            or user.has_group('contact_stage_bar.group_lgd_procurement_manager')
        )
        for line in self:
            if not allowed_role:
                line.can_edit_availability = False
            elif line.order_id.state == 'draft':
                line.can_edit_availability = True
            else:
                # Judge on the SAVED status, never the one being typed.
                # Reading line.availability_status here flips this field to
                # readonly the instant the user picks Cancelled — and Odoo
                # omits readonly fields from the save payload, so the edit
                # disappears on save with no error at all. _origin is the
                # database-backed record, so the gate stays stable for the
                # whole edit and only re-evaluates once the change is stored.
                origin = line._origin
                saved = (origin.availability_status if origin
                         else line.availability_status)
                line.can_edit_availability = (
                    saved in self._LGD_HAND_EDITABLE_STATUSES)

    vendor_city = fields.Char(string="Vendor City",related='vendor_id.city')
    is_block = fields.Boolean(string="Block", default=False,readonly=True)
    is_available = fields.Boolean(string="Pass Check",default=False,copy=False)
    is_not_available = fields.Boolean(string="Fail Check",default=False,copy=False)
    fluorescence_color = fields.Char(string="Fluorescence Color",related='product_template_id.fluorescence_color', readonly=False)
    fluorescence_intensity = fields.Char(string="Fluorescence Intensity",related='product_template_id.fluorescence_intensity', readonly=False)
    treatments = fields.Char(string='Treatments',related='product_template_id.treatments', readonly=False)
    # Added for the Order Lines CSV export (Procurement > Orders)
    # These already existed on product.template but were not yet related onto the order line, so they're added here.
    labs = fields.Char(string="Lab", related='product_template_id.labs', readonly=False)
    lgd_certificate_display = fields.Char(
        string="Certificate Number", compute='_compute_lgd_cert_display')
    lgd_lab_display = fields.Char(
        string="Lab", compute='_compute_lgd_cert_display')

    def _lgd_prints_non_certified(self):
        self.ensure_one()
        return (self.line_type == 'melee'
                or self.stone_certification_type == 'non_certified')

    @api.depends('certificate', 'labs', 'line_type', 'stone_certification_type')
    def _compute_lgd_cert_display(self):
        for line in self:
            if line._lgd_prints_non_certified():
                line.lgd_certificate_display = _("Non-Certified")
                line.lgd_lab_display = _("Non-Certified")
            else:
                line.lgd_certificate_display = line.certificate or False
                line.lgd_lab_display = line.labs or False

    # One carat figure, shown under two headings: "Quantity (ct)" for a
    # single stone, "Size" for a melee parcel. A list column has one header
    # for every row, so each heading is its own column, filled only on its
    # own kind of line (see views/sale_order.xml).
    def _lgd_info_popup_context(self):
        """Context keys for the General Information popup opened for this
        stone: its own carats and pieces, for a non-certified or melee line
        whose template is shared and so cannot hold them."""
        line = self[:1]
        if not line or not line._lgd_prints_non_certified():
            return {}
        return {'lgd_row_carats': line.lgd_qty_carats,
                'lgd_row_pieces': line.lgd_pieces}

    lgd_qty_carats = fields.Float(
        string="Quantity (ct)", digits=(16, 3),
        compute='_compute_lgd_qty_pieces')
    lgd_melee_size = fields.Float(
        string="Carat", digits=(16, 3),
        compute='_compute_lgd_qty_pieces')
    lgd_pieces = fields.Integer(
        string="Pieces", compute='_compute_lgd_qty_pieces')

    @api.depends('display_type', 'carat_weight', 'product_uom_qty',
                 'line_type', 'stone_certification_type',
                 'product_template_id.carat_value',
                 'melee_parcel_qty_carats', 'melee_parcel_quantity',
                 'melee_parcel_avg_carat')
    def _compute_lgd_qty_pieces(self):
        for line in self:
            if line.display_type:
                line.lgd_qty_carats = 0.0
                line.lgd_melee_size = 0.0
                line.lgd_pieces = 0
                continue
            if line.melee_parcel_qty_carats or line.melee_parcel_quantity:
                carats = line.melee_parcel_qty_carats
                pieces = int(round(line.melee_parcel_quantity or 0.0))
                if not pieces and carats and line.melee_parcel_avg_carat:
                    pieces = int(round(carats / line.melee_parcel_avg_carat))
                if not carats and pieces and line.melee_parcel_avg_carat:
                    carats = pieces * line.melee_parcel_avg_carat
            else:
                qty = line.product_uom_qty or 0.0
                carats = (lgd_carat_value(line.carat_weight)
                          or line.product_template_id.carat_value or 0.0) * qty
                pieces = 0
                if line._lgd_prints_non_certified():
                    pieces = line.order_id._lgd_offline_line_pieces(line, carats)
                pieces = pieces or int(round(qty))
            line.lgd_qty_carats = carats
            line.lgd_melee_size = carats if line.line_type == 'melee' else 0.0
            line.lgd_pieces = pieces
    measurements =fields.Char(string="Measurement", related='product_template_id.measurements', readonly=False)
    luster = fields.Char(string="Luster", related='product_template_id.luster', readonly=False)
    shade = fields.Char(string="Shade", related='product_template_id.shade', readonly=False)
    lgd_can_edit_product_specs = fields.Boolean(
        compute='_compute_lgd_can_edit_product_specs',
        help="True while this stone is still Diamond Booked. It is what "
             "unlocks the General Information page on the (i) popup, for "
             "every role - no stone has been bought, inspected or shipped "
             "at that point, so its specs are still being captured.")

    @api.depends('availability_status')
    def _compute_lgd_can_edit_product_specs(self):
        for line in self:
            line.lgd_can_edit_product_specs = (
                line.availability_status == 'diamond_booked')

    length = fields.Float(string="Length", related='product_template_id.length', readonly=False)
    width = fields.Float(string="Width", related='product_template_id.width', readonly=False)
    depth = fields.Float(string="Depth", related='product_template_id.depth', readonly=False)
    table_pct = fields.Float(string="Table %", related='product_template_id.table_pct', readonly=False)
    depth_pct = fields.Float(string="Depth %", related='product_template_id.depth_pct', readonly=False)
    eye_clean = fields.Char(string="Eye Clean", related='product_template_id.eye_clean', readonly=False)
    order_specific = fields.Char(string="Order Specific Notes", related='product_template_id.order_specific', readonly=False)
    customer_reference_note = fields.Char(string="Customer Reference Note", related='product_template_id.customer_reference_note', readonly=False)
    popup_item_notes = fields.Char(string="General Order Notes", related='product_template_id.item_notes', readonly=False)
    popup_default_qc_requirements = fields.Char(string="Default Qc Requirements", related='product_template_id.default_qc_requirements', readonly=False)
    sieve_size = fields.Char(
        string="Size", related='product_template_id.sieve_size')
    # ── Added for the Order Lines CSV export column reorder ──
    vendor_sku = fields.Char(string="Vendor SKU", related='product_template_id.stock_number')
    vendor_per_carat_price = fields.Float(string="Vendor Per Carat Price", related='product_template_id.price_per_carat')

    # ── "Copy Details": the stone as text for a WhatsApp message to the vendor ──
    lgd_vendor_copy_text = fields.Text(string="Copy Details", compute='_compute_lgd_vendor_copy_text')

    # Offline-order fields from custom_sale_order, read when that module is installed.
    _LGD_COPY_OPTIONAL_FIELDS = ('procurement_price_per_carat', 'vendor_total_price',
                                 'rfq_currency_id', 'lgd_parcel_measurement')

    @api.depends(lambda self: (
        'line_type', 'stone_type', 'stone_certification_type', 'stock_number',
        'shapes', 'carat_weight', 'lgd_pieces', 'measurements', 'color', 'clarity',
        'cut', 'polish', 'symmetry', 'fluorescence_intensity', 'fluorescence_color',
        'treatments', 'table_pct', 'depth_pct', 'eye_clean', 'luster', 'shade',
        'sieve_size', 'labs', 'certificate', 'vendor_per_carat_price', 'final_price',
    ) + tuple(f for f in self._LGD_COPY_OPTIONAL_FIELDS if f in self._fields))
    def _compute_lgd_vendor_copy_text(self):
        """The stone as a WhatsApp message for its vendor: a header, then the
        specs, certificate and price sections, each holding only the fields
        that are filled. Grades use the trade short codes (Excellent -> EX)."""
        short = self.env['product.template']._IGI_GRADE_SHORT
        kinds = {name: dict(self._fields[name]._description_selection(self.env))
                 for name in ('stone_type', 'stone_certification_type')}

        def up(val):
            return (val or '').strip().upper()

        def opt(line, name):
            return line[name] if name in line._fields else False

        def grade(val):
            return short.get(up(val), up(val))

        def carat(val):
            try:
                val = float(val or 0)
            except ValueError:
                return val.strip()
            return '%.3f CT' % val if val else ''

        def pct(val):
            return '%g%%' % val if val else ''

        def price(line, product_price, line_price):
            """The product's vendor price, which the platform sends in USD, else
            the line's own (offline) price, in its RFQ's currency."""
            if product_price:
                return 'USD %.2f' % product_price
            val = opt(line, line_price)
            currency = opt(line, 'rfq_currency_id')
            return '%s %.2f' % (currency.name if currency else 'USD', val) if val else ''

        for line in self:
            fluor = up(line.fluorescence_intensity)
            if fluor not in ('', 'NONE') and up(line.fluorescence_color) not in ('', 'NONE'):
                fluor += ' ' + up(line.fluorescence_color)
            growth = up(line.treatments)  # where the growth method is kept
            sections = (
                (None, (
                    ("Vendor SKU", (line.stock_number or '').strip()),
                    ("Shape", up(line.shapes)),
                    ("Carat", carat(line.carat_weight)),
                    ("Pieces", line.line_type == 'melee' and line.lgd_pieces or ''),
                    ("Measurement", (line.measurements
                                     or opt(line, 'lgd_parcel_measurement') or '').strip()),
                    ("Colour", up(line.color)),
                    ("Clarity", up(line.clarity)),
                    ("Cut", grade(line.cut)),
                    ("Polish", grade(line.polish)),
                    ("Symmetry", grade(line.symmetry)),
                    ("Fluorescence", fluor),
                    ("Growth Method", '' if growth == 'NONE' else growth),
                    ("Table", pct(line.table_pct)),
                    ("Depth", pct(line.depth_pct)),
                    ("Eye Clean", {'TRUE': 'YES', 'FALSE': 'NO'}.get(up(line.eye_clean), up(line.eye_clean))),
                    ("Luster", up(line.luster)),
                    ("Shade", up(line.shade)),
                    ("Sieve Size", up(line.sieve_size)),
                )),
                ("Certificate", (
                    ("LAB", up(line.labs)),
                    ("Certificate No.", (line.certificate or '').strip()),
                )),
                ("Price", (
                    # The product's vendor prices, else the line's own: Procurement
                    # Price/carat and Vendor Total Price (rate x carat), which offline lines carry because their product has no vendor prices.
                    ("Vendor Price Per Carat", price(
                        line, line.vendor_per_carat_price, 'procurement_price_per_carat')),
                    ("Vendor Final Price", price(
                        line, line.final_price, 'vendor_total_price')),
                )),
            )
            blocks = []
            for title, rows in sections:
                body = ["%s: %s" % (label, value) for label, value in rows if value]
                if body:
                    blocks.append("\n".join((["*%s*" % title] if title else []) + body))
            if not blocks:
                line.lgd_vendor_copy_text = False
                continue
            kind = " · ".join(filter(None, (
                kinds['stone_type'].get(line.stone_type),
                kinds['stone_certification_type'].get(line.stone_certification_type))))
            header = "*STONE DETAILS*" + ("\n_%s_" % kind if kind else "")
            line.lgd_vendor_copy_text = "\n\n".join([header] + blocks)

    # ── Added for the "Sale Price per carat" export column ──
    sale_price_per_carat = fields.Float(string="Sale Price per carat", related='product_id.lst_price')

    # ─────────────────────────────────────────────────────────────────────────
    # MELEE (Non-Certified / Parcel) line fields
    # Used when the website sends orders with lineType = "MELEE".
    # The parent MELEE line represents the overall meleeDiamondRequest.
    # Each child parcel line represents one entry in meleeDiamondRequest.parcels.
    # ─────────────────────────────────────────────────────────────────────────

    line_type = fields.Selection([
        ('lgd', 'LGD (Certified)'),
        ('melee', 'MELEE (Non-Certified)'),
    ], string="Line Type", default='lgd',
       help="LGD = certified individual stone; MELEE = non-certified parcel order.")

    # Lab Grown / Natural and Certified / Non-Certified on every stone line,
    # so Procurement can work each kind of stone in its own list. Keys match customer.rfq and purchase.order.line.
    stone_type = fields.Selection(
        [('lab_grown', 'Lab Grown'), ('natural', 'Natural')],
        string="Stone Type", compute='_compute_stone_classification',
        store=True, index=True)
    stone_certification_type = fields.Selection(
        [('certified', 'Certified'), ('non_certified', 'Non-Certified')],
        string="Certification", compute='_compute_stone_classification',
        store=True, index=True)

    stone_list_name = fields.Char(
        string="Stone List", compute='_compute_stone_list_name')

    @api.depends('stone_type', 'stone_certification_type')
    def _compute_stone_list_name(self):
        Order = self.env['sale.order']
        by_kind = {kind: Order._PROCUREMENT_ORDER_SEGMENT_LABELS[segment]
                   for segment, kind
                   in Order._PROCUREMENT_ORDER_SEGMENTS.items()}
        for line in self:
            line.stone_list_name = by_kind.get(
                (line.stone_type, line.stone_certification_type)) or False

    # What the WEBSITE currently holds for this line, as an Augmont status
    # word. Written only when the platform has confirmed it: at intake from
    # the payload it sent us, and after a push it answered 200 to.
    #
    # Without it every push re-sent the status of every line on the order,
    # changed or not. The platform refuses a no-op ("Status transition from
    # 'Confirmed' to 'Confirmed' is not allowed") and refuses the WHOLE
    # payload with it, so one unchanged line silently destroyed the genuine updates batched alongside it.
    lgd_last_pushed_status = fields.Char(
        string="Status on website", copy=False, readonly=True)

    def _lgd_is_non_certified(self):
        """True when this line belongs in one of the Melee lists.

        The platform has three line types and Odoo has four Procurement
        lists, and the agreed mapping between them runs on lineType alone:

            LGD     -> LabGrown Certified
            MELEE   -> LabGrown Melee
            NATURAL -> Natural Certified

        (Natural Melee has no lineType yet; the list stays for when it
        does.) So MELEE is the only inbound signal that means Melee.

        A middle period also treated lab "Non-Cert" on an ordinary LGD line
        as non-certified, because a replacement was once refused with "the
        original stone is certified - the replacement needs a certificate
        number" for a stone that never carried one. That is no longer this
        method's job to prevent: the replacement check tests the
        certificate the original ACTUALLY holds rather than its
        classification, so a Non-Cert LGD stone passes it on its own. Were
        the clause kept, those stones would sit in LabGrown Melee, which is
        a parcel list they do not belong to.

        is_non_certified_source stays: it is set only from a Customer RFQ,
        where a human chose Non-Certified explicitly, and offline orders
        have no lineType to go on.
        """
        self.ensure_one()
        if self.line_type == 'melee':
            return True
        return self.product_template_id.is_non_certified_source

    @api.model
    def _lgd_reclassify_certification(self):
        """Recompute certification over lines stored under the old rule.

        Odoo does not re-run a stored compute just because its code changed,
        so without this every stone already filed as Certified stays that
        way - including the non-certified single stones this fixes. Runs on
        upgrade; idempotent.
        """
        lines = self.sudo().search([('display_type', '=', False)])
        wrong = lines.filtered(
            lambda l: l.stone_certification_type != (
                'non_certified' if l._lgd_is_non_certified() else 'certified'))
        if wrong:
            wrong._compute_stone_classification()
            _logger.info(
                "Certification backfill: %s of %s line(s) reclassified.",
                len(wrong), len(lines))
        else:
            _logger.info(
                "Certification backfill: nothing to change (%s line(s) "
                "checked).", len(lines))
        return len(wrong)

    @api.depends('display_type', 'line_type',
                 'product_template_id.stone_type',
                 'product_template_id.is_non_certified_source')
    def _compute_stone_classification(self):
        """Website orders come from the Augmont LGD platform, which sells only
        lab-grown stones. custom_sale_order extends this to read both values
        from the Customer RFQ on offline orders. Section and note lines carry
        no stone."""
        for line in self:
            if line.display_type:
                line.stone_type = False
                line.stone_certification_type = False
            else:
                # The stone's own origin wins. 'lab_grown' used to be forced
                # on every line because the website sells only lab-grown
                # stones, which made a Natural stone on a mixed invoice
                # report as Lab Grown and left the two indistinguishable.
                # The default still applies when the product says nothing,
                # so a website order with no origin behaves as before.
                line.stone_type = line.product_template_id.stone_type or 'lab_grown'
                line.stone_certification_type = (
                    'non_certified' if line._lgd_is_non_certified()
                    else 'certified')

    # True only on the summary/parent line that groups all parcel child-lines.
    is_melee_parent = fields.Boolean(
        string="Is MELEE Parent",
        default=False,
        help="Marks the top-level summary line for a MELEE (non-certified) request.",
    )

    # Child parcel lines point back to their parent MELEE summary line.
    melee_parent_line_id = fields.Many2one(
        'sale.order.line',
        string="MELEE Parent Line",
        ondelete='cascade',
        index=True,
        help="Links a parcel child-line to its parent MELEE summary line.",
    )

    # Reverse relation: parent line → all its parcel child-lines.
    melee_child_line_ids = fields.One2many(
        'sale.order.line',
        'melee_parent_line_id',
        string="MELEE Parcel Lines",
    )

    # ── MELEE parent-level data (stored on the parent summary line) ──────────

    # Unique request identifier from the website (e.g. "SR-4919416555")
    melee_request_number = fields.Char(string="Request Number")

    # Human-readable title (e.g. "purple VVS1 Princess Excellent")
    melee_summary_title = fields.Char(string="MELEE Summary")

    # Unit in which the total quantity is expressed "CARAT"
    melee_unit = fields.Char(string="MELEE Unit")

    # Total quantity (carats) for the entire MELEE request
    melee_total_qty = fields.Float(
        string="Total Qty (Carats)",
        digits=(16, 4),
    )

    # Accepted quote ID for this request
    melee_quote_id = fields.Char(string="Quote ID")

    # Growth/treatment type of the MELEE stones (e.g. "HPHT", "CVD")
    melee_treatment = fields.Char(string="MELEE Treatment")

    # Requested shape(s) (e.g. "Princess")
    melee_shapes = fields.Char(string="MELEE Shapes")

    # Requested clarity grade(s) (e.g. "VVS1")
    melee_clarities = fields.Char(string="MELEE Clarities")

    # Requested cut grade(s) (e.g. "Excellent")
    melee_cuts = fields.Char(string="MELEE Cuts")

    # Fancy colour (e.g. "purple"); blank for white/colourless stones
    melee_fancy_color = fields.Char(string="Fancy Color")

    # ── MELEE parcel-level data (stored on each child parcel line) ───────────

    # Sort order of this parcel within the parent request (1, 2, 3 …)
    melee_parcel_sort_order = fields.Integer(string="Parcel #")

    # Unit type for the parcel quantity ("PIECE", "CARAT", etc.)
    melee_parcel_unit_type = fields.Char(string="Parcel Unit")

    # Number of stones (pieces) in this parcel
    melee_parcel_quantity = fields.Float(string="Parcel Pieces", digits=(16, 2))

    # Physical dimensions of each stone in the parcel (in mm)
    melee_parcel_length_mm = fields.Float(string="Length (mm)", digits=(16, 2))
    melee_parcel_width_mm  = fields.Float(string="Width (mm)",  digits=(16, 2))
    melee_parcel_depth_mm  = fields.Float(string="Depth (mm)",  digits=(16, 2))

    # Average carat weight per individual stone in the parcel
    melee_parcel_avg_carat = fields.Float(
        string="Avg Carat/Stone",
        digits=(16, 6),
    )

    # Total quoted weight (carats) for this parcel line
    melee_parcel_qty_carats = fields.Float(
        string="Qty (Carats)",
        digits=(16, 6),
    )

    melee_parcel_pieces_text = fields.Char(
        string="Melee Pieces", compute='_compute_melee_parcel_text')
    melee_parcel_carats_text = fields.Char(
        string="Melee Carats", compute='_compute_melee_parcel_text')

    @api.depends('melee_parcel_quantity', 'melee_parcel_qty_carats',
                 'is_melee_parent')
    def _compute_melee_parcel_text(self):
        def _plain(value):
            """A number with no trailing zeros: 0.100000 -> 0.1, 18.0 -> 18."""
            if not value:
                return False
            text = ('%.6f' % value).rstrip('0').rstrip('.')
            return text or False

        for line in self:
            if not line.is_melee_parent:
                line.melee_parcel_pieces_text = False
                line.melee_parcel_carats_text = False
                continue
            line.melee_parcel_pieces_text = _plain(line.melee_parcel_quantity)
            line.melee_parcel_carats_text = _plain(line.melee_parcel_qty_carats)

    # Quoted price per carat for this parcel line
    melee_parcel_price_per_carat = fields.Float(string="Price/Carat")

    availability_status = fields.Selection([
        ('diamond_booked', 'Diamond Booked'),
        ('confirmed', 'Confirmed'),
        ('not_available', 'Not available'),
        ('cancelled', 'Cancelled'),
        ('replaced', 'Replaced'),
        ('in_qc_process', 'In QC process'),
        ('qc_fail', 'QC Fail'),
        ('payment_pending', 'Payment Pending'),
        ('payment_completed', 'Payment Completed'),
        ('dispatched', 'Dispatched'),
        ('return_of_order', 'Return of Order'),
        ('re_dispatched', 'Re - Dispatched'),
        ('delivered', 'Delivered'),
        ('memo_returned', 'Returned from memo'),
        ('order_completed', 'Order Completed'),
    ], string='Availability', copy=False, required=False, tracking=True)


    @api.onchange('product_template_id')
    def onchange_product_template_id(self):
        if self.product_template_id:
            self.vendor_id = self.product_template_id.seller_ids[0].partner_id if self.product_template_id.seller_ids else False

    def action_open_product_popup(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'product.template',
            'view_mode': 'form',
            'views': [(self.env.ref(
                'contact_stage_bar.view_product_popup_general_info').id, 'form')],
            'res_id': self.product_id.product_tmpl_id.id,
            'target': 'new',  # popup instead of new page
        }

    @api.depends(
        'product_uom_qty', 'price_unit', 'tax_id',
        'currency_id', 'product_id', 'order_id',
        'availability_status',      
    )
    def _compute_amount(self):

        zero_lines = self.filtered(
            lambda l: l.availability_status in ('cancelled', 'not_available', 'replaced')
        )
        # Hard-zero all monetary fields for cancelled / not-available / replaced lines.
        zero_lines.update({
            'price_subtotal': 0.0,
            'price_tax':      0.0,
            'price_total':    0.0,
        })

        # Standard Odoo computation for every other line.
        active_lines = self - zero_lines
        if active_lines:
            super(SaleOrderLine, active_lines)._compute_amount()

    @api.onchange('availability_status')
    def _onchange_availability_status(self):
        """qty sync — sets product_uom_qty to 0 or 1 based on the new status.
        (The status-transition guard was removed: Procurement / Admin may move
        Availability to any status freely, so no reset/warning here anymore.)"""
        if self.availability_status in ['not_available', 'cancelled', 'replaced']:
            self.product_uom_qty = 0
        elif self.availability_status in ['diamond_booked', 'confirmed']:
            self.product_uom_qty = 1

    # ── Server-side guard: only 3 values allowed from the UI ─────────────────
    @api.model_create_multi
    def create(self, vals_list):
        IN_FLIGHT_STATUSES = {
            'in_qc_process', 'qc_fail', 'payment_pending', 'payment_completed',
            'dispatched', 're_dispatched', 'return_of_order', 'delivered', 'order_completed',
        }

        filtered_vals = []
        for vals in vals_list:
            order_id = vals.get('order_id')
            new_status = vals.get('availability_status', 'diamond_booked')
            has_order_number = bool(vals.get('order_number'))

            # Only apply the guard to diamond_booked lines with no order_number.
            # Lines created from the website API always have order_number set, so
            # they will always pass through correctly.
            # The replacement engine is a legitimate creator, not a stray
            # duplicate: _create_replacement already flags itself with
            # from_replacement_engine, and a line that replaces another always
            # carries replaces_line_id. Without this exemption the guard eats
            # the replacement line on any order that has a stone in flight —
            # which is exactly when a stone gets replaced — leaving the
            # original marked Replaced with nothing to replace it.
            is_replacement = (
                self.env.context.get('from_replacement_engine')
                or vals.get('replaces_line_id')
            )
            if (order_id and new_status == 'diamond_booked'
                    and not has_order_number and not is_replacement):
                order = self.env['sale.order'].browse(order_id)
                # Check if ANY line on this order has already moved past 'confirmed'
                in_flight_lines = order.order_line.filtered(
                    lambda l: l.availability_status in IN_FLIGHT_STATUSES
                )
                if in_flight_lines:
                    _logger.warning(
                        "🛡️ Prevented creation of spurious 'diamond_booked' "
                        "line (no order_number) for order %s. "
                        "Order already has %d in-flight line(s): %s. "
                        "This was a duplicate record that would appear under the Invoice "
                        "in the Procurement module.",
                        order.name,
                        len(in_flight_lines),
                        list(in_flight_lines.mapped('availability_status'))
                    )
                    continue  

            filtered_vals.append(vals)

        if not filtered_vals:
            # All lines were spurious — return empty recordset
            _logger.info(
                "🛡️ All %d line(s) in this create() call were blocked as spurious.",
                len(vals_list)
            )
            return self.env['sale.order.line']

        lines = super(SaleOrderLine, self).create(filtered_vals)
        lines._lgd_assign_own_stock_numbers()
        return lines

    def _cancel_or_reduce_related_rfq(self):
        """
        When a SO line is cancelled/not_available:
        - Single source document (only this SO in RFQ origin) → cancel entire RFQ
        - Multi source document (multiple SOs merged in one RFQ) → unlink/reduce only
          this SO's PO line, keep other SOs' lines intact
        Only acts on draft/sent RFQs (not confirmed POs).
        """
        self.ensure_one()
        order = self.order_id
        if not order:
            return

        purchase_orders = self.env['purchase.order'].search([
            ('state', 'in', ['draft', 'sent']),
            ('origin', 'ilike', order.name),
        ])

        POL = self.env['purchase.order.line']
        has_sale_link = 'sale_line_id' in POL._fields
        has_sale_order = 'sale_order_id' in POL._fields

        for po in purchase_orders:
            origin_names = [n.strip() for n in (po.origin or '').split(',') if n.strip()]
            if order.name not in origin_names:
                continue

            # Find PO lines for this SO line (prefer the sale_line_id link).
            if has_sale_link:
                po_lines_for_so_line = po.order_line.filtered(
                    lambda pl: (
                        (pl.sale_line_id and pl.sale_line_id.id == self.id)
                        or (not pl.sale_line_id
                            and pl.product_id.id == self.product_id.id
                            and (not has_sale_order
                                 or (pl.sale_order_id and pl.sale_order_id.id == order.id)))
                    )
                )
            else:
                po_lines_for_so_line = po.order_line.filtered(
                    lambda pl: pl.product_id.id == self.product_id.id
                )
            # Fallback when origin is single-SO and no sale_line_id link
            if not po_lines_for_so_line and len(origin_names) == 1:
                po_lines_for_so_line = po.order_line.filtered(
                    lambda pl: pl.product_id.id == self.product_id.id
                )
            if not po_lines_for_so_line:
                continue

            # Scenario A: cancel the whole RFQ only when nothing on it is
            # still wanted. "Single source document" is NOT enough on its own:
            # an order with three stones has three lines on one RFQ, and
            # cancelling one of them used to cancel the RFQ — killing the
            # procurement for the two siblings that were still live.
            if len(origin_names) == 1 and origin_names[0] == order.name:
                other_so_lines = po.order_line.filtered(
                    lambda pl: pl.sale_order_id and pl.sale_order_id.id != order.id
                ) if has_sale_order else POL
                remaining = po.order_line - po_lines_for_so_line
                if has_sale_link:
                    live_siblings = remaining.filtered(
                        lambda pl: (not pl.sale_line_id
                                    or pl.sale_line_id.availability_status
                                    not in _LGD_DEAD_LINE_STATUSES)
                    )
                else:
                    live_siblings = remaining
                if live_siblings:
                    _logger.info(
                        "[AUTO-RFQ-CANCEL] Keeping RFQ %s: %d line(s) on it are "
                        "still live for %s; reducing instead of cancelling.",
                        po.name, len(live_siblings), order.name
                    )
                if not other_so_lines and not live_siblings:
                    _logger.info(
                        "🚫 [AUTO-RFQ-CANCEL] Cancelling RFQ %s (single source: %s)",
                        po.name, order.name
                    )
                    try:
                        po.button_cancel()
                    except Exception as e:
                        _logger.error(
                            "❌ [AUTO-RFQ-CANCEL] Failed to cancel %s: %s", po.name, e
                        )
                    continue

            # Scenario B: Multi-source RFQ → reduce/unlink this SO's lines
            _logger.info(
                "✂️ [AUTO-RFQ-REDUCE] Removing %s from RFQ %s (multi-source: %s)",
                self.product_id.display_name, po.name, po.origin
            )
            try:
                qty_to_remove = self.product_uom_qty or 1
                for pl in po_lines_for_so_line:
                    new_qty = (pl.product_qty or 0) - qty_to_remove
                    if new_qty <= 0:
                        pl.unlink()
                    else:
                        pl.product_qty = new_qty

                still_here = po.order_line.filtered(
                    lambda pl: pl.sale_line_id
                    and pl.sale_line_id.order_id.id == order.id
                ) if has_sale_link else POL
                if not still_here:
                    remaining_origins = [n for n in origin_names if n != order.name]
                    po.origin = ', '.join(remaining_origins) if remaining_origins else False

                # ── Re-trigger auto-QC if remaining SO lines are now all in_qc_process ──
                # Handles case: B → In QC (RFQ stays draft), then A cancelled — now
                # remaining RFQ has only B which is already in_qc_process → should confirm
                if po.exists() and po.state in ('draft', 'sent') and po.order_line:
                    in_qc_lines = self.env['sale.order.line']
                    for so_name in [n for n in origin_names if n != order.name] + [order.name]:
                        rel_so = self.env['sale.order'].search([('name', '=', so_name)], limit=1)
                        if rel_so:
                            for sol in rel_so.order_line:
                                if (sol.availability_status == 'in_qc_process'
                                        and sol.product_id.id in po.order_line.mapped('product_id.id')):
                                    in_qc_lines |= sol
                    if in_qc_lines:
                        _logger.info(
                            "🔁 [AUTO-RFQ-REDUCE] Re-triggering auto-QC for %d line(s) "
                            "after removing cancelled lines from RFQ %s",
                            len(in_qc_lines), po.name
                        )
                        in_qc_lines.with_context(
                            skip_auto_procurement=True,
                        )._auto_create_procurement_for_qc()
            except Exception as e:
                _logger.error(
                    "❌ [AUTO-RFQ-REDUCE] Failed for RFQ %s: %s", po.name, e
                )

    def _auto_create_procurement_for_qc(self):
        """
        Auto-QC flow when lines move from 'confirmed' to 'in_qc_process'.

        Steps:
        1. Confirm the SO (action_confirm) — this creates RFQ + Dispatch via standard Odoo
        2. Find the RFQ created for each line's vendor, confirm it
        3. Validate the Logistics receipt (loc 4→18)
        4. This triggers existing button_validate logic which creates QC picking (loc 18→10)
        """
        if not self:
            return

        # Group lines by order
        orders = set(self.mapped('order_id'))

        for order in orders:
            order_lines = self.filtered(lambda l: l.order_id == order)
            _logger.info(
                "🔄 [AUTO-QC] Starting for order %s | %d line(s)",
                order.name, len(order_lines)
            )

            # ── Step 1: Confirm the SO if still draft ──────────────────
            if order.state == 'draft':
                _logger.info("🔄 [AUTO-QC] Confirming SO %s...", order.name)
                order.with_context(
                    skip_auto_procurement=True,
                    skip_api_sync=True,
                ).action_confirm()
                _logger.info(
                    "✅ [AUTO-QC] SO confirmed: %s | State: %s",
                    order.name, order.state
                )

            # ── Step 2: Find RFQs created by action_confirm, confirm them ──
            purchase_orders = self.env['purchase.order'].search([
                ('origin', 'like', order.name),
                ('state', 'in', ['draft', 'sent']),
            ])
            for po in purchase_orders:
                # Only auto-confirm if ALL PO products have their SO lines
                # at 'in_qc_process'. This handles sequential API calls where
                # Line 1 was changed earlier and Line 2 is changed now.
                po_product_ids = po.order_line.mapped('product_id.id')
                all_ready = True
                for pid in po_product_ids:
                    so_line = order.order_line.filtered(
                        lambda l: l.product_id.id == pid
                    )[:1]
                    if not so_line or so_line.availability_status != 'in_qc_process':
                        all_ready = False
                        break
                if all_ready:
                    # Set PO line prices from SO line prices
                    for po_line in po.order_line:
                        so_line = order.order_line.filtered(
                            lambda l: l.product_id.id == po_line.product_id.id
                        )[:1]
                        if so_line and so_line.price_unit:
                            po_line.price_unit = so_line.price_unit

                    _logger.info(
                        "🔄 [AUTO-QC] Confirming PO %s (Vendor: %s)...",
                        po.name, po.partner_id.name
                    )
                    po.with_context(
                        skip_auto_procurement=True,
                    ).button_confirm()
                    _logger.info(
                        "✅ [AUTO-QC] PO confirmed: %s | State: %s",
                        po.name, po.state
                    )

                    # ── Step 3: Find and validate Logistics receipt ────
                    receipt = po.picking_ids.filtered(
                        lambda p: p.location_id.id == 4
                        and p.location_dest_id.id == 18
                        and p.state not in ('done', 'cancel')
                    )[:1]

                    if receipt:
                        for move in receipt.move_ids_without_package:
                            move.quantity = move.product_uom_qty
                        _logger.info(
                            "🔄 [AUTO-QC] Validating Logistics receipt: %s",
                            receipt.name
                        )
                        receipt.with_context(
                            skip_auto_procurement=True,
                        ).button_validate()
                        _logger.info(
                            "✅ [AUTO-QC] Logistics receipt validated: %s | State: %s",
                            receipt.name, receipt.state
                        )
                    else:
                        _logger.warning(
                            "⚠️ [AUTO-QC] No receipt found for PO %s",
                            po.name
                        )

            # Log in SO chatter
            product_names = ', '.join(order_lines.mapped('product_id.display_name'))
            order.message_post(
                body=Markup(
                    "Auto-QC flow triggered:<br/>"
                    "• SO confirmed<br/>"
                    "• RFQ(s) confirmed and Logistics receipt(s) validated<br/>"
                    "• QC picking(s) created for Quality team<br/>"
                    "• Products: <b>%s</b>"
                ) % product_names,
                subject="Auto QC Flow"
            )

    _LGD_PROC_SOL_WRITE_ALLOWLIST = {
        'availability_status',
        'product_uom_qty',
        # Procurement fills these on the offline order (gated in the view by
        # can_edit_vendor: Procurement / Procurement Manager / Admin / SuperAdmin),
        # so their form save must be allowed past this guard.
        'vendor_id',
        'procurement_price_per_carat',
        # Certificate Number is entered by Procurement in the (i) info popup so
        # they can Fetch from IGI (it writes through to the product).
        'certificate',
        # Odoo recomputes these when qty flips to 0 (line auto-blanks on
        # not_available / cancelled). Included so procurement's status change
        # can save without tripping the guard on ORM-supplied side-effects.
        'price_unit',
        'technical_price_unit',
        'price_subtotal',
        'price_tax',
        'price_total',
        'discount',
    }

    def write(self, vals):
        """
        Override write to:
        1. Save availability_status changes
        2. Recompute order status IMMEDIATELY (UI updates)
        3. Trigger auto-confirm ONLY for draft orders becoming confirmed (NOT for status updates)

        Prevent auto-confirm from running when updating payment_pending → payment_completed
        This was causing duplicate purchase orders to be created when UTR was entered.
        """
        if (
            vals and not self.env.su
            and self.env.user.has_group('contact_stage_bar.group_lgd_procurement')
            and not self.env.user.has_group('base.group_system')
            and not self.env.user.has_group('base.group_erp_manager')
            # Sanctioned workflow actions (Confirm / Save) set this flag so their
            # cascading line writes pass; ad-hoc form field edits still don't.
            and not self.env.context.get('lgd_proc_action')
        ):
            bad = set(vals) - self._LGD_PROC_SOL_WRITE_ALLOWLIST
            if bad:
                raise AccessError(_(
                    "Procurement users may only update availability-related fields "
                    "on a Sale Order line. Blocked fields: %s"
                ) % ', '.join(sorted(bad)))

        # Save the old status before write
        old_statuses = {line.id: line.availability_status for line in self if line.id}
        
        # Check if this is coming from Quality module or Pack wizard
        from_quality_module = self.env.context.get('from_quality_module', False)
        from_pack_wizard = self.env.context.get('from_pack_wizard', False)
        from_website_api = self.env.context.get('from_website_api', False)
        dispatch_validation = self.env.context.get('dispatch_validation', False)

        # Perform the write
        result = super(SaleOrderLine, self).write(vals)
        
        # If availability_status changed, handle post-save logic
        if 'availability_status' in vals:
            # Log every changed line for traceability
            for line in self:
                if not line.order_id:
                    continue
                old_status = old_statuses.get(line.id)
                new_status = line.availability_status
                _logger.info(
                    "📝 Line %s (Order: %s): %s → %s | from_quality=%s, from_pack=%s",
                    line.order_number or 'N/A', line.order_id.name, old_status, new_status,
                    from_quality_module, from_pack_wizard
                )

            # ── A dead line cannot be pending Sales confirmation ──────────
            # Confirm and Reject were the only two things that ever cleared
            # this flag, so a replacement the website later cancelled kept it
            # and the list view kept offering both buttons on a Cancelled
            # row. Clear it here, where every status change passes. sudo
            # because the flag is not on the Procurement write allowlist and
            # the status change that kills it is usually theirs.
            dead = self.filtered(
                lambda l: l.replacement_pending_sales
                and l.availability_status
                in self._LGD_REPLACEMENT_DEAD_STATUSES)
            if dead:
                dead.sudo().write({'replacement_pending_sales': False})
                labels = dict(self._fields['availability_status'].selection)
                for order in dead.order_id:
                    if order.order_line.filtered('replacement_pending_sales'):
                        # Another replacement on the same order is still
                        # waiting. The activity is order-scoped, not
                        # line-scoped, so closing it now would answer for
                        # that one too.
                        continue
                    here = dead.filtered(lambda l: l.order_id == order)
                    here[:1].sudo()._replacement_close_activity(
                        feedback=_("Replacement line closed as %s - no "
                                   "confirmation needed.")
                        % labels.get(here[0].availability_status, ''))

            # ── Zero out qty for cancelled/not_available (mirrors onchange for API calls) ──
            for line in self:
                if line.availability_status in ('not_available', 'cancelled', 'replaced') and line.product_uom_qty != 0:
                    line.product_uom_qty = 0

            # ── Auto-cancel/reduce RFQ when line → cancelled/not_available ──
            if not self.env.context.get('skip_auto_procurement'):
                for line in self:
                    old_status = old_statuses.get(line.id)
                    if (old_status not in ('cancelled', 'not_available')
                            and line.availability_status in ('cancelled', 'not_available')
                            and line.order_id):

                        line.with_context(
                            skip_auto_procurement=True,
                        ).sudo()._cancel_or_reduce_related_rfq()

            # ── Auto-QC sync: mark QC moves as pass/fail when SO line status changes ──
            for line in self:
                if line.availability_status in ('qc_fail', 'payment_pending') and line.order_id:
                    old_status = old_statuses.get(line.id)
                    _logger.info(
                        "🔍 [AUTO-QC-SYNC] Checking line %s (Product: %s) | "
                        "old=%s → new=%s | Order: %s",
                        line.order_number or line.id,
                        line.product_id.display_name,
                        old_status, line.availability_status,
                        line.order_id.name
                    )
                    if old_status == line.availability_status:
                        continue  # no change
                    locs = self.env['stock.picking']._get_augmont_locations()
                    # Clear cache to ensure fresh data after previous writes in same transaction
                    self.env['stock.move'].invalidate_model(['qc_status', 'is_pass', 'is_fail'])
                    # Find QC pickings for this SO (by sale_id or origin)
                    qc_pickings = self.env['stock.picking'].search([
                        '|',
                        ('sale_id', '=', line.order_id.id),
                        ('origin', '=', line.order_id.name),
                        ('location_id', '=', locs['quality_control']),
                        ('location_dest_id', '=', locs['inventory']),
                        ('state', 'not in', ['done', 'cancel']),
                    ])
                    qc_moves = self.env['stock.move']
                    if qc_pickings:
                        qc_moves = self.env['stock.move'].search([
                            ('product_id', '=', line.product_id.id),
                            ('picking_id', 'in', qc_pickings.ids),
                            ('qc_status', '=', False),
                        ])
                    if qc_moves:
                        if line.availability_status == 'qc_fail':
                            qc_moves.write({
                                'is_fail': True,
                                'is_pass': False,
                                'is_order_specific': True,
                                'is_item_notes': True,
                                'is_default_qc_requirements': True,
                                'is_weight_carat': True,
                            })
                            _logger.info(
                                "❌ [AUTO-QC-FAIL] Marked %d QC move(s) as failed for %s "
                                "(Order: %s, transition: %s → qc_fail)",
                                len(qc_moves), line.product_id.display_name,
                                line.order_id.name, old_status
                            )
                        elif line.availability_status == 'payment_pending':
                            qc_moves.write({
                                'is_pass': True,
                                'is_fail': False,
                                'is_order_specific': True,
                                'is_item_notes': True,
                                'is_default_qc_requirements': True,
                                'is_weight_carat': True,
                            })
                            _logger.info(
                                "✅ [AUTO-QC-PASS] Marked %d QC move(s) as passed for %s "
                                "(Order: %s, transition: %s → payment_pending)",
                                len(qc_moves), line.product_id.display_name,
                                line.order_id.name, old_status
                            )
                    else:
                        _logger.warning(
                            "⚠️ [AUTO-QC-FAIL] No QC moves found for %s (Order: %s) "
                            "— QC picking may not exist or already decided",
                            line.product_id.display_name, line.order_id.name
                        )
                    # ── Auto-validate QC picking if all moves are decided ──
                    if qc_pickings:
                        for qc_pick in qc_pickings:
                            undecided = qc_pick.move_ids_without_package.filtered(
                                lambda m: not m.qc_status and m.state not in ('done', 'cancel')
                            )
                            if not undecided:
                                _logger.info(
                                    "🔄 [AUTO-QC-VALIDATE] All moves decided in %s — auto-validating",
                                    qc_pick.name
                                )
                                try:
                                    for move in qc_pick.move_ids_without_package:
                                        if move.state not in ('done', 'cancel'):
                                            move.quantity = move.product_uom_qty
                                    qc_pick.with_context(
                                        skip_auto_procurement=True,
                                    ).button_validate()
                                    _logger.info(
                                        "✅ [AUTO-QC-VALIDATE] %s validated | State: %s",
                                        qc_pick.name, qc_pick.state
                                    )
                                except Exception as e:
                                    _logger.error(
                                        "❌ [AUTO-QC-VALIDATE] Failed to validate %s: %s",
                                        qc_pick.name, e
                                    )

            # ── Auto-create procurement for → in_qc_process ──
            if not self.env.context.get('skip_auto_procurement'):
                lines_needing_procurement = self.env['sale.order.line']
                for line in self:
                    old_status = old_statuses.get(line.id)
                    if (old_status in ('diamond_booked', 'confirmed')
                            and line.availability_status == 'in_qc_process'):
                        lines_needing_procurement |= line
                if lines_needing_procurement and from_website_api:

                    try:
                        with self.env.cr.savepoint():
                            lines_needing_procurement.with_context(
                                skip_auto_procurement=True,
                            )._auto_create_procurement_for_qc()
                    except Exception as error:
                        _logger.exception(
                            "[AUTO-QC] Procurement automation failed for %s; "
                            "the website's status is kept and the failure is "
                            "posted on the order.",
                            ', '.join(sorted(set(
                                lines_needing_procurement.mapped(
                                    'order_id.name')))))
                        for order in lines_needing_procurement.mapped('order_id'):
                            try:
                                order.sudo().message_post(
                                    body=Markup(
                                        "<p><b>%s</b></p><p>%s</p>") % (
                                        _("QC procurement could not be "
                                          "created automatically"),
                                        str(error)),
                                    subject=_("Auto-QC failed"))
                            except Exception:
                                _logger.exception(
                                    "Could not post the Auto-QC failure to "
                                    "%s's chatter.", order.name)
                elif lines_needing_procurement:
                    lines_needing_procurement.with_context(
                        skip_auto_procurement=True,
                    )._auto_create_procurement_for_qc()

            affected_orders = self.filtered(lambda l: l.order_id).mapped('order_id')
            for order in affected_orders:
                _logger.info(
                    "💾 [LINE WRITE] Order %s: availability_status recomputed. "
                    "Any real status change is pushed below.",
                    order.name
                )
                order.order_line.invalidate_recordset(['availability_status'])
                order.with_context(
                    from_website_api=from_website_api,
                    _in_compute_augmont_status=True,  # anti-recursion guard
                    skip_api_sync=True,               # API via {Save} only
                )._compute_order_status_from_lines()
                new_order_status = order.sdk_augmont_status

                _logger.info(
                    "🔄 [RECOMPUTE] Order: %s → sdk_augmont_status: %s",
                    order.name, new_order_status
                )
                
                if new_order_status:
                    self.env.cr.execute(
                        "UPDATE sale_order SET sdk_augmont_status = %s WHERE id = %s",
                        (new_order_status, order.id)
                    )
                    # Clear ORM cache so subsequent reads see the freshly written value
                    order.invalidate_recordset(['sdk_augmont_status'])
                    _logger.info(
                        "💾 [SQL PERSIST] Order %s sdk_augmont_status → %s (bypassing the sale_stock write)",
                        order.name, new_order_status
                    )


                if vals.get('availability_status') in ('cancelled', 'not_available', 'replaced'):
                    # Step 1 — refresh price_subtotal / price_tax on all lines
                    #           (our override zeros cancelled/not_available/replaced ones)
                    order.order_line._compute_amount()

                    # Step 2 — sum the freshly-computed line values
                    lines = order.order_line
                    new_untaxed = sum(lines.mapped('price_subtotal')) + (order.shipping_charges or 0.0)
                    new_tax     = sum(lines.mapped('price_tax'))
                    new_total   = new_untaxed + new_tax

                    # Step 3 — persist directly to DB 
                    self.env.cr.execute(
                        """
                        UPDATE sale_order
                           SET amount_untaxed = %s,
                               amount_tax     = %s,
                               amount_total   = %s
                         WHERE id = %s
                        """,
                        (new_untaxed, new_tax, new_total, order.id)
                    )

                    # Step 4 — drop stale ORM cache so next read hits the DB
                    order.invalidate_recordset(
                        ['amount_untaxed', 'amount_tax', 'amount_total']
                    )

                    _logger.info(
                        "💰 [TOTAL RECOMPUTE] Order %s → "
                        "untaxed: %.2f | tax: %.2f | total: %.2f",
                        order.name, new_untaxed, new_tax, new_total,
                    )


            if not from_pack_wizard and not from_quality_module and not from_website_api and not dispatch_validation:
                orders_to_confirm = set()
                for line in self:
                    if (line.order_id and 
                        line.order_id.sdk_augmont_status == 'Confirmed' and 
                        line.order_id.state == 'draft' and
                        line.order_id.id not in orders_to_confirm):
                        orders_to_confirm.add(line.order_id.id)
                
                # Now confirm all orders that need it
                for order_id in orders_to_confirm:
                    order = self.env['sale.order'].browse(order_id)
                    _logger.info(f"🔄 Auto-confirming {order.name} (after availability update)")
                    try:

                        order.with_context(
                            no_recompute=True,
                            skip_api_sync=True,
                        ).action_confirm()
                    except Exception as e:
                        _logger.error(f"Failed to auto-confirm {order.name}: {e}")
            else:
                _logger.info(
                    "⏭️ Skipping auto-confirm (from_quality=%s, from_pack=%s, from_website_api=%s, dispatch_validation=%s)",
                    from_quality_module, from_pack_wizard, from_website_api, dispatch_validation
                )

        self._lgd_push_status_changes(old_statuses, from_website_api)

        return result

    def _lgd_push_status_changes(self, old_statuses, from_website_api):

        if from_website_api or self.env.context.get('skip_api_sync'):
            return
        if self.env.context.get('_in_compute_augmont_status'):
            return

        changed = self.filtered(
            lambda l: l.id in old_statuses
            and l.availability_status
            and l.availability_status != old_statuses[l.id]
            and l.order_number
            and l.order_id)
        if not changed:
            return

        for order in changed.mapped('order_id'):
            moves = ', '.join(
                '%s: %s -> %s' % (line.order_number, old_statuses[line.id],
                                  line.availability_status)
                for line in changed if line.order_id == order)
            _logger.info(
                "🔔 [AUTO STATUS PUSH] Order %s | %s", order.name, moves)
            try:
                order._call_augmont_status_api(order.sdk_augmont_status)
            except Exception as exc:
                _logger.error(
                    "❌ [AUTO STATUS PUSH] Order %s: %s. The status is saved in "
                    "Odoo; the retry queue will re-send it.", order.name, exc)
                
    def _action_launch_stock_rule(self, previous_product_uom_qty=False):
        """
        Only launch stock rules (create deliveries) for eligible order lines.

        PREVENTION — THREE-LAYER DEFENCE:

        Layer 1 — dispatch_validation context:
            When validating a Dispatch picking (loc 20/21 → Customer loc 5),
            super().button_validate() is called with dispatch_validation=True.
            This immediately blocks all procurement in that cycle.

        Layer 2 — confirmed-only filter:
            Only lines at 'confirmed' status ever trigger new stock rules.
            Lines at any in-flight status (payment_pending, payment_completed,
            dispatched, delivered, etc.) are always blocked here.

        Layer 3 — in-flight order check:
            If ANY line on the same order has already progressed beyond
            'confirmed', we skip stock rule launch entirely for the whole
            order. This prevents a rare race condition where the engine
            picks up a 'confirmed' line on an order that is already mid-flow.
        """
        IN_FLIGHT_STATUSES = {
            'in_qc_process', 'qc_fail', 'payment_pending', 'payment_completed',
            'dispatched', 're_dispatched', 'return_of_order', 'delivered', 'order_completed',
        }

        # -------------------------------------------------------
        # LAYER 1: dispatch_validation / no_recompute context check
        # -------------------------------------------------------
        if self.env.context.get('dispatch_validation') or self.env.context.get('no_recompute'):
            _logger.info(
                "⏭️ Skipping stock rule launch — "
                "dispatch_validation/no_recompute context active (%d lines blocked)",
                len(self)
            )
            return self.env['stock.move']

        # -------------------------------------------------------
        # LAYER 2: Only 'confirmed' lines trigger new procurement
        # -------------------------------------------------------
        if self.env.context.get('skip_auto_procurement'):
            # Auto-QC flow: also allow in_qc_process lines (they were just changed)
            allowed_lines = self.filtered(
                lambda l: l.availability_status in ['confirmed', 'in_qc_process']
            )
        else:
            allowed_lines = self.filtered(
                lambda l: l.availability_status in ['confirmed']
            )

        _logger.info(
            "🔍 Stock Rule Filter: Total lines=%d, Eligible (confirmed only)=%d",
            len(self), len(allowed_lines)
        )

        if not allowed_lines:
            _logger.info("⏭️ No 'confirmed' lines — skipping stock rule launch")
            return self.env['stock.move']

        # -------------------------------------------------------
        # LAYER 3: Skip if the order already has ANY in-flight line
        # This is a belt-and-suspenders guard against race conditions
        # Bypassed during auto-QC flow (skip_auto_procurement context)
        # -------------------------------------------------------
        if self.env.context.get('skip_auto_procurement'):
            final_lines = allowed_lines
        else:
            final_lines = self.env['sale.order.line']
            for line in allowed_lines:
                order = line.order_id
                if order:
                    in_flight = order.order_line.filtered(
                        lambda l: l.availability_status in IN_FLIGHT_STATUSES
                    )
                    if in_flight:
                        _logger.warning(
                            "⏭️ Skipping confirmed line '%s' on order %s — "
                            "order has %d in-flight line(s) (%s). "
                            "Procurement blocked to prevent duplicate record creation.",
                            line.product_id.name, order.name,
                            len(in_flight),
                            list(in_flight.mapped('availability_status'))
                        )
                        continue
                final_lines |= line
        final_lines = self.env['sale.order.line']
        for line in allowed_lines:
            order = line.order_id
            if order:
                in_flight = order.order_line.filtered(
                    lambda l: l.availability_status in IN_FLIGHT_STATUSES
                )
                if in_flight:
                    _logger.warning(
                        "⏭️ Skipping confirmed line '%s' on order %s — "
                        "order has %d in-flight line(s) (%s). "
                        "Procurement blocked to prevent duplicate record creation.",
                        line.product_id.name, order.name,
                        len(in_flight),
                        list(in_flight.mapped('availability_status'))
                    )
                    continue
            final_lines |= line

        if not final_lines:
            _logger.info(
                "⏭️ All %d confirmed line(s) blocked — "
                "their orders already have in-flight lines",
                len(allowed_lines)
            )
            return self.env['stock.move']

        for line in (self - final_lines):
            _logger.info(
                "🚫 Blocked line %s (Order: %s) - Availability: %s",
                line.product_id.name, line.order_number, line.availability_status
            )

        return super(SaleOrderLine, final_lines)._action_launch_stock_rule(previous_product_uom_qty)
        
class AccountPayment(models.Model):
    _inherit = "account.payment"

    sale_order_id = fields.Many2one('sale.order',  string="Sale Order")