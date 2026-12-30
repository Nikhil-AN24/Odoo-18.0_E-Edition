import math

from odoo import api, models
from odoo.tools.float_utils import float_round


def lgd_cents(value):
    """Round half-up to two decimals, as the website does."""
    return float_round(value or 0.0, precision_digits=2)


def lgd_inr_round_trip(amount, rate):
    """A rupee amount as the website ends up with it: to dollars in cents
    and back. `rate` is rupees per dollar; no rate leaves it unchanged."""
    if not rate:
        return amount
    return lgd_cents(lgd_cents(amount / rate) * rate)


def lgd_split(total, weights):
    """Split `total` across `weights` in whole cents, largest remainder
    first, so the parts always add back to the total exactly."""
    if not weights:
        return []
    sign = -1 if total < 0 else 1
    cents = int(round(abs(total) * 100))
    wsum = float(sum(weights))
    if not wsum:
        shares = [0] * len(weights)
        shares[0] = cents
    else:
        raw = [cents * w / wsum for w in weights]
        shares = [int(math.floor(r + 1e-9)) for r in raw]
        rest = cents - sum(shares)
        by_remainder = sorted(range(len(raw)),
                              key=lambda i: raw[i] - shares[i], reverse=True)
        for i in by_remainder[:rest]:
            shares[i] += 1
    return [sign * s / 100.0 for s in shares]


def lgd_website_gst(amounts, pct, inr_rate=0.0):
    """The website's GST on line `amounts` (document currency) at `pct` %.

    inr_rate: rupees per dollar on a rupee document - GST is then worked
    out on the dollar subtotal and converted back, as the website does.
    """
    if inr_rate:
        sub_usd = sum(lgd_cents(a / inr_rate) for a in amounts)
        return lgd_cents(lgd_cents(sub_usd * pct / 100.0) * inr_rate)
    return lgd_cents(sum(amounts) * pct / 100.0)


def lgd_website_tax_amounts(lines, amounts, leaf_taxes, inr_rate=0.0,
                            company_rate=0.0):
    """Odoo `manual_tax_amounts` for each of `lines`, carrying the website's
    GST, keyed by line.

    amounts:      each line's untaxed amount, document currency.
    leaf_taxes:   the percent taxes every line carries (CGST + SGST, or IGST).
    inr_rate:     rupees per dollar on a rupee document (see lgd_website_gst).
    company_rate: rupees per dollar on a dollar document booked in rupees;
                  the rupee GST is then round(GST$ × rate), split the same way.

    The order-level GST is split across the taxes by their rates, then each
    tax across the lines by their amounts, all in whole cents.
    """
    pct = sum(leaf_taxes.mapped('amount'))
    gst = lgd_website_gst(amounts, pct, inr_rate)
    tax_weights = [t.amount for t in leaf_taxes]
    per_tax = lgd_split(gst, tax_weights)
    per_tax_company = (lgd_split(lgd_cents(gst * company_rate), tax_weights)
                       if company_rate else None)

    result = {line: {} for line in lines}
    for t_index, tax in enumerate(leaf_taxes):
        doc_parts = lgd_split(per_tax[t_index], amounts)
        company_parts = (lgd_split(per_tax_company[t_index], amounts)
                         if per_tax_company else None)
        for l_index, line in enumerate(lines):
            values = {'tax_amount_currency': doc_parts[l_index]}
            if company_parts:
                values['tax_amount'] = company_parts[l_index]
            result[line][str(tax.id)] = values
    return result


def lgd_common_leaf_taxes(tax_sets):
    """The percent leaf taxes shared by every line, or an empty recordset
    when the lines differ, a tax is not a plain percentage, or there is no
    tax - the website rule is then not applied and Odoo's own stands."""
    if not tax_sets:
        return None
    leaves = tax_sets[0].flatten_taxes_hierarchy()
    for taxes in tax_sets[1:]:
        if set(taxes.flatten_taxes_hierarchy().ids) != set(leaves.ids):
            return leaves.browse()
    if not leaves or any(t.amount_type != 'percent' or t.price_include
                         for t in leaves):
        return leaves.browse()
    return leaves


# ── Where Odoo stores the money ──────────────────────────────────────────
# Odoo 18 lets a base line carry `manual_tax_amounts`: the tax engine keeps
# them through rounding and builds the order totals and the invoice's tax
# journal items from them. Giving each line its share of the website's GST
# that way makes the order, the invoice, the ledger, the payment check and
# every report read the same GST as the website - without touching the  tax definitions.


LGD_ZEROED_LINE_STATUSES = ('cancelled', 'not_available', 'replaced')
LGD_WEBSITE_SOURCES = ('website', 'offline')


class LgdWebsiteMoneySaleOrder(models.Model):
    _inherit = 'sale.order'

    def _lgd_website_inr_rate(self):
        """Rupees per dollar the website converts this rupee order at (the
        conversionRate the offline push sends), or 0.0 when the order is not
        a rupee LGD order."""
        self.ensure_one()
        if (self.order_source in LGD_WEBSITE_SOURCES
                and self.currency_id.name == 'INR'
                and self.company_id.currency_id == self.currency_id):
            rate = self._lgd_offline_inr_rate()
            if rate and rate != 1.0:
                return rate
        return 0.0

    def _lgd_website_tax_lines(self):
        """The lines the website charges GST on: live stones only."""
        self.ensure_one()
        return self.order_line.filtered(
            lambda l: not l.display_type
            and l.availability_status not in LGD_ZEROED_LINE_STATUSES)

    def _lgd_website_tax_amounts(self):
        """{line: manual_tax_amounts} carrying the website's GST, or {} when
        the website rule does not apply (not an LGD order, mixed or
        non-percentage taxes) and Odoo's own tax stands."""
        self.ensure_one()
        if self.order_source not in LGD_WEBSITE_SOURCES:
            return {}
        lines = self._lgd_website_tax_lines()
        if not lines:
            return {}
        leaves = lgd_common_leaf_taxes([line.tax_id for line in lines])
        if not leaves:
            return {}
        amounts = [lgd_cents(line.price_unit * line.product_uom_qty
                             * (1.0 - (line.discount or 0.0) / 100.0))
                   for line in lines]
        return lgd_website_tax_amounts(
            lines, amounts, leaves, inr_rate=self._lgd_website_inr_rate())


class LgdWebsiteMoneySaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    def _lgd_website_manual_taxes(self):
        self.ensure_one()
        if not self.order_id:
            return None
        return self.order_id._lgd_website_tax_amounts().get(self)

    def _prepare_base_line_for_taxes_computation(self, **kwargs):
        if 'manual_tax_amounts' not in kwargs and not self.display_type:
            manual = self._lgd_website_manual_taxes()
            if manual:
                kwargs['manual_tax_amounts'] = manual
        return super()._prepare_base_line_for_taxes_computation(**kwargs)

    # A line's share of the order's GST moves when any other line changes,
    # hence the order_id.order_line.* dependencies.
    @api.depends(
        'product_uom_qty', 'discount', 'price_unit', 'tax_id',
        'currency_id', 'product_id', 'order_id', 'availability_status',
        'order_id.order_line.price_unit', 'order_id.order_line.product_uom_qty',
        'order_id.order_line.discount', 'order_id.order_line.tax_id',
        'order_id.order_line.availability_status',
        'order_id.order_source', 'order_id.currency_id',
        'order_id.lgd_inr_rate',
    )
    def _compute_amount(self):
        super()._compute_amount()
        for line in self:
            if (line.display_type
                    or line.availability_status in LGD_ZEROED_LINE_STATUSES):
                continue
            manual = line._lgd_website_manual_taxes()
            if manual:
                tax = sum(v['tax_amount_currency'] for v in manual.values())
                line.price_tax = tax
                line.price_total = line.price_subtotal + tax


class LgdWebsiteMoneyAccountMove(models.Model):
    _inherit = 'account.move'

    def _lgd_website_order(self):
        """The LGD order this customer invoice bills, when it bills exactly
        one, in the order's own currency."""
        self.ensure_one()
        orders = self.env['sale.order']
        if self.move_type not in ('out_invoice', 'out_refund'):
            return orders
        so = self.invoice_line_ids.sale_line_ids.order_id
        if (len(so) != 1 or so.order_source not in LGD_WEBSITE_SOURCES
                or so.currency_id != self.currency_id):
            return orders
        return so

    def _lgd_website_usd_rate(self):
        """Current $ Rate of the order, when this is a dollar invoice booked
        in rupees - the rate the website converts at."""
        self.ensure_one()
        so = self._lgd_website_order()
        if (so and so.lgd_usd_rate
                and self.currency_id != self.company_currency_id
                and self.company_currency_id.name == 'INR'):
            return so.lgd_usd_rate
        return 0.0

    def _lgd_website_tax_amounts(self):
        self.ensure_one()
        so = self._lgd_website_order()
        if not so:
            return {}
        lines = (self.line_ids if self.id else self.invoice_line_ids).filtered(
            lambda l: l.display_type == 'product')
        if not lines:
            return {}
        leaves = lgd_common_leaf_taxes([line.tax_ids for line in lines])
        if not leaves:
            return {}
        amounts = [lgd_cents(line.price_unit * line.quantity
                             * (1.0 - (line.discount or 0.0) / 100.0))
                   for line in lines]
        inr_rate = (so._lgd_website_inr_rate()
                    if self.currency_id == self.company_currency_id else 0.0)
        return lgd_website_tax_amounts(
            lines, amounts, leaves, inr_rate=inr_rate,
            company_rate=self._lgd_website_usd_rate())

    def _prepare_product_base_line_for_taxes_computation(self, product_line):
        base_line = super()._prepare_product_base_line_for_taxes_computation(
            product_line)
        if (self.is_invoice(include_receipts=False)
                and not base_line.get('manual_tax_amounts')):
            manual = self._lgd_website_tax_amounts().get(product_line)
            if manual:
                base_line['manual_tax_amounts'] = manual
        return base_line

    # Book a dollar LGD invoice at the order's Current $ Rate, the rate the
    # website converts at, instead of Accounting's rate table.
    @api.depends('currency_id', 'company_currency_id', 'company_id',
                 'invoice_date', 'invoice_line_ids.sale_line_ids')
    def _compute_invoice_currency_rate(self):
        super()._compute_invoice_currency_rate()
        self._lgd_apply_website_usd_rate()

    def refresh_invoice_currency_rate(self):
        super().refresh_invoice_currency_rate()
        self._lgd_apply_website_usd_rate()

    def _lgd_apply_website_usd_rate(self):
        for move in self:
            if move.is_invoice(include_receipts=True):
                rate = move._lgd_website_usd_rate()
                if rate:
                    move.invoice_currency_rate = 1.0 / rate
