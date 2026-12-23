from odoo import http
from odoo.http import request, Response
from markupsafe import Markup, escape
from .lgd_api_auth import lgd_check_api_token

import logging, json, re

from odoo.addons.contact_stage_bar.models.lgd_api_log import (
    IN, OUT, log_api)
from datetime import datetime
from odoo import models, fields, api, _
from odoo.tools import float_compare
from ..models.lgd_ship_address import GROUP_SALES
from ..models.lgd_inventory_sale_line import LINE_STATUS_TO_AUGMONT
from ..models.lgd_salesperson_sync import lgd_salesperson_info
from ..models.lgd_phone_rule import lgd_phone_is_valid

_logger = logging.getLogger(__name__)

LGD_STONE_TYPE_KEYS = (
    # lineType first: it is the field the website actually populates, and
    # the only one of these that has ever arrived in a real payload. Without
    # it every key below was absent, the origin came back "not stated", and
    # the sale line fell through to its 'lab_grown' default - so a NATURAL
    # stone on a mixed invoice was filed as Lab Grown and the two became indistinguishable.
    'lineType',
    'stoneType', 'stone_type', 'diamondType', 'growthType', 'type',
    'naturalOrLabGrown', 'isLabGrown', 'labGrown',
)

LGD_ORIGIN_AGNOSTIC_LINE_TYPES = frozenset(('melee', 'parcel'))

#: Values of those keys, normalised (lower-cased, letters only).
LGD_NATURAL_WORDS = frozenset(('natural', 'naturaldiamond', 'nat', 'earthmined',
                               'mined', 'false', 'no'))
LGD_LAB_GROWN_WORDS = frozenset((
    'labgrown', 'lab', 'labcreated', 'labgrowndiamond', 'lgd', 'synthetic',
    'cvd', 'hpht', 'true', 'yes'))


def lgd_stone_type_from_payload(details):
    """Natural vs lab-grown from the website's productDetails, or False.

    False means "not stated", which the caller leaves alone rather than
    guessing - a wrong origin is worse than an unset one, since it decides
    which Procurement list the stone lands in and whether a replacement is
    allowed to swap it.
    """
    for key in LGD_STONE_TYPE_KEYS:
        if key not in details:
            continue
        raw = details.get(key)
        if raw is None or raw == '':
            continue
        if isinstance(raw, bool):
            # isLabGrown / labGrown style flags.
            return 'lab_grown' if raw else 'natural'
        text = re.sub(r'[^a-z]', '', str(raw).lower())
        if text in LGD_NATURAL_WORDS:
            return 'natural'
        if text in LGD_LAB_GROWN_WORDS:
            return 'lab_grown'
        if key == 'lineType' and text in LGD_ORIGIN_AGNOSTIC_LINE_TYPES:
            # Says what kind of line this is, not what the stone is made of.
            continue
        _logger.warning(
            "   ⚠️  productDetails.%s is %r, which is neither Natural nor "
            "Lab Grown. Leaving the stone's origin unset.", key, raw)
    return False


ALLOWED_STATUSES = {
    'Diamond Booked',
    'Confirmed',
    'Not available',
    'In QC process',
    'QC Fail',  
    'Payment Pending',
    'Cancelled',
    'Confirmation Pending', 
    'Availability Check', 
    'Order Confirmed',  
    'Payment Completed',
    'Dispatched',
    'Return of Order',
    'Re - Dispatched',
    'Delivered',
    'Order Completed'
}

STATUS_MAP = {
    'Diamond Booked':    'diamond_booked',
    'Confirmed':         'confirmed',
    'Not available':     'not_available',
    'Cancelled':         'cancelled',
    'In QC process':     'in_qc_process',
    'QC Fail':           'qc_fail',
    'Payment Pending':   'payment_pending',
    'Payment Completed': 'payment_completed',
    'Dispatched':        'dispatched',
    'Return of Order':   'return_of_order',
    'Re - Dispatched':   're_dispatched',
    'Delivered':         'delivered',
    'Order Completed':   'order_completed',
}

def lgd_natural_stone_vals(product_details):

    pd = product_details or {}
    _KEYS = (
        ('mineOfOrigin',         'mine_of_origin'),
        ('mineToMarket',         'mine_to_market'),
        ('sustainability',       'sustainability'),
        ('inclusionSeverity',    'inclusion_severity'),
        ('inclusionTable',       'inclusion_table'),
        ('inclusionSides',       'inclusion_sides'),
        ('openInclusionTable',   'open_inclusion_table'),
        ('openInclusionSides',   'open_inclusion_sides'),
    )
    vals = {}
    for src, dest in _KEYS:
        if src in pd:
            vals[dest] = pd.get(src)


    if 'sustainabilityCerts' in pd:
        certs = pd.get('sustainabilityCerts')
        if isinstance(certs, (list, tuple)):
            certs = ', '.join(str(c) for c in certs if c)
        vals['sustainability_certs'] = certs or False

    # Both arrive as true/false/null. bool(None) is False, which is the
    # right reading here: a stone with no Tracr record and one that never said are both "not Tracr-backed".
    for src, dest in (('isCanadaMarkEligible', 'is_canada_mark_eligible'),
                      ('hasTracr', 'has_tracr')):
        if src in pd:
            vals[dest] = bool(pd.get(src))
    return vals


class PartnerSyncController(http.Controller):

    # Website orders always belong to this company, whichever user sends the
    # request: a call without a logged-in session runs as the Public user,
    # whose own company may differ and would hide the order from Procurement.
    _WEBSITE_ORDER_COMPANY_NAME = 'ANIRATH OVERSEAS LIMITED'
    _WEBSITE_STONE_TAX_NAME = '1.5% GST'
    _WEBSITE_STONE_TAX_ID = 112
    _WEBSITE_STONE_TAX_PARAM = 'lgd_website_stone_tax'

    #: Which company website orders belong to. Set per database, because
    #: localhost and UAT do not hold the same companies.
    _WEBSITE_ORDER_COMPANY_PARAM = 'lgd_website_order_company'

    def _website_order_company(self):
        Company = request.env['res.company'].sudo()
        configured = (request.env['ir.config_parameter'].sudo()
                      .get_param(self._WEBSITE_ORDER_COMPANY_PARAM) or '').strip()
        if configured:
            company = (Company.browse(int(configured)).exists()
                       if configured.isdigit()
                       else Company.search([('name', '=', configured)], limit=1))
            if company:
                return company
            _logger.warning(
                "[CART_ADD] %s is set to %r, which matches no company. "
                "Falling back.", self._WEBSITE_ORDER_COMPANY_PARAM, configured)

        company = Company.search(
            [('name', '=', self._WEBSITE_ORDER_COMPANY_NAME)], limit=1)
        if company:
            return company

        fallback = request.env.company
        _logger.warning(
            "[CART_ADD] No company configured for website orders and %r "
            "matches none, so this order goes to %r - whichever company the "
            "calling user happens to belong to. Set the %s system parameter "
            "to choose deliberately.",
            self._WEBSITE_ORDER_COMPANY_NAME, fallback.display_name,
            self._WEBSITE_ORDER_COMPANY_PARAM)
        return fallback

    def _website_conversion_rate(self, data, company):

        raw = data.get('conversionRate')
        if raw in (None, ''):
            _logger.info(
                "[RATE] Order %s: the platform sent no conversionRate, so "
                "Odoo will use its own currency table. The rupee figures on "
                "the two systems may not match.",
                data.get('invoiceNumber') or '(no invoice number)')
            return 0.0

        try:
            rate = float(raw)
        except (TypeError, ValueError):
            _logger.warning(
                "[RATE] Order %s: conversionRate %r is not a number, so it "
                "was ignored and Odoo's own rate used instead.",
                data.get('invoiceNumber') or '(none)', raw)
            return 0.0

        if rate <= 0:
            _logger.warning(
                "[RATE] Order %s: conversionRate %s is not positive, so it "
                "was ignored and Odoo's own rate used instead.",
                data.get('invoiceNumber') or '(none)', rate)
            return 0.0

        if rate < 1.0:
            _logger.error(
                "[RATE] Order %s: conversionRate %s is less than 1, which "
                "looks like the inverse rate (USD per unit, not units per "
                "USD). REFUSED - Odoo's own rate was used instead. The "
                "platform should send rupees per dollar, e.g. 94.8400.",
                data.get('invoiceNumber') or '(none)', rate)
            return 0.0

        # Advisory only: a mismatch here means their labels disagree with what
        # the number is being used for, which is worth seeing in the log, but
        # the rate itself is still the best figure available.
        sent_currency = (data.get('currency') or '').strip().upper()
        if sent_currency and sent_currency != 'USD':
            _logger.warning(
                "[RATE] Order %s: prices are labelled %s, not USD, but the "
                "rate is being stored in the USD rate field. Check with the "
                "platform before trusting the rupee figures.",
                data.get('invoiceNumber') or '(none)', sent_currency)

        rate_currency = (data.get('conversionRateCurrency') or '').strip().upper()
        company_currency = (company.currency_id.name or '').upper()
        if rate_currency and company_currency and rate_currency != company_currency:
            _logger.warning(
                "[RATE] Order %s: conversionRateCurrency is %s but this "
                "company reports in %s. Storing the rate as sent; it will be "
                "read as %s per USD.",
                data.get('invoiceNumber') or '(none)',
                rate_currency, company_currency, company_currency)

        _logger.info(
            "[RATE] Order %s: using the platform's rate, 1 USD = %.4f %s "
            "(as of %s).",
            data.get('invoiceNumber') or '(none)', rate,
            company_currency or '?',
            data.get('conversionRateAt') or 'unspecified')
        return rate

    def _website_stone_tax(self, company):
        Tax = request.env['account.tax'].sudo().with_context(active_test=False)

        def by_name(name):
            return Tax.search([
                ('name', '=', name),
                ('type_tax_use', '=', 'sale'),
                ('company_id', '=', company.id),
            ], order='active desc, id', limit=1)

        configured = (request.env['ir.config_parameter'].sudo()
                      .get_param(self._WEBSITE_STONE_TAX_PARAM) or '').strip()
        if configured:
            tax = (Tax.browse(int(configured)).exists()
                   if configured.isdigit() else by_name(configured))
            if tax and tax.company_id == company:
                return tax
            _logger.warning(
                "[CART_ADD] %s is set to %r, which matches no sale tax in "
                "%s. Falling back.", self._WEBSITE_STONE_TAX_PARAM,
                configured, company.display_name)

        tax = by_name(self._WEBSITE_STONE_TAX_NAME)
        if tax:
            return tax

        legacy = Tax.browse(self._WEBSITE_STONE_TAX_ID).exists()
        if legacy and legacy.company_id != company:
            legacy = Tax.search([
                ('name', '=', legacy.name),
                ('type_tax_use', '=', legacy.type_tax_use),
                ('company_id', '=', company.id),
            ], order='active desc, id', limit=1)
        _logger.warning(
            "[CART_ADD] %s has no sale tax named %r, so website stones fall "
            "back to %r - check it is the rate the platform charges, or set "
            "the %s system parameter.",
            company.display_name, self._WEBSITE_STONE_TAX_NAME,
            legacy.name if legacy else '(none)',
            self._WEBSITE_STONE_TAX_PARAM)
        return legacy

    def _website_line_taxes(self, sale_order, product, company):
        taxes = product.taxes_id.filtered(lambda t: t.company_id == company)
        fiscal_position = sale_order.fiscal_position_id
        return fiscal_position.map_tax(taxes) if fiscal_position else taxes

    def _lgd_vendor_from_order(self, seller, fallback_name):
        """The vendor named on an order line, through the one partner path.

        Looks up by NAME first, as this route always has: an order must
        attach to the vendor Procurement already knows, and switching the
        match to email would split existing suppliers in two. Only when no
        such vendor exists does it hand the payload to
        _lgd_upsert_from_website, so a vendor created here gets everything
        the platform sent - account type, address, GSTIN or EIN - instead of
        the five fields this route used to write.

        enforce_registration=False: a vendor is incidental to the order, and
        no order should fail because a supplier record is thin. The vendor
        simply does not reach Registered until its number arrives.
        """
        seller = seller or {}
        Partner = request.env['res.partner'].sudo()
        name = (seller.get('companyName') or '').strip() or fallback_name
        if not name:
            return Partner.browse()
        # Match by NAME, as this route always has: an order must attach to the
        # vendor Procurement already knows, and matching on email instead would split existing suppliers in two.
        existing = Partner.search(
            [('name', '=', name), ('supplier_rank', '>', 0)], limit=1)
        # An existing vendor is UPDATED, not merely reused. It used to be
        # returned untouched here, so a vendor was written once and never
        # again: a GSTIN or address added on the platform never arrived, and
        # vendors already in Odoo stayed incomplete for ever.
        payload = dict(seller, partyType='seller')
        payload.setdefault('companyName', name)
        # target=existing so the upsert writes to the vendor found by name.
        # Left to match on email it would create a second vendor whenever the
        # platform changed a seller's address.
        result = Partner._lgd_upsert_from_website(
            payload, enforce_registration=False, target=existing or None)
        if result.get('status') == 'error':
            _logger.warning("Vendor %s could not be created: %s",
                            name, result.get('message'))
            return existing or Partner.browse()
        vendor = Partner.browse(result.get('partner_id'))
        # supplier_rank is what the Vendors views and this lookup filter on.
        if vendor and not vendor.supplier_rank:
            vendor.supplier_rank = 1
        return vendor

    @http.route('/api/lgd/order/cart_add',
                type='json', auth='public', methods=['POST'], csrf=False)
    def add_to_cart(self):
        GRADE_SHORT_NAMES = {
            'Excellent': 'EX',
            'Very Good': 'VG',
            'Ideal': 'ID',
            'Good': 'G',
            'Fair': 'F',
            'Poor': 'P'
        }

        request.update_context(from_website_api=True)

        try:
            data = json.loads(request.httprequest.data)
            log_api(IN, "POST /api/lgd/order/cart_add", data,
                    headers=dict(request.httprequest.headers),
                    env=request.env)
            _logger.info("=" * 80)
            _logger.info("📥 CART_ADD REQUEST")
            _logger.info(f"   Invoice: {data.get('invoiceNumber')}")
            _logger.info(f"   Orders: {len(data.get('orders', []))}")
            _logger.info("=" * 80)

            orders = data.get('orders', [])
            if not orders:
                _logger.error("❌ No orders in payload")
                return {'status': 'error', 'message': 'No orders provided in payload'}

            _logger.info("Processing %d orders", len(orders))

            company = self._website_order_company()
            stone_tax = self._website_stone_tax(company)

            # Get common data
            order_invoice_number = data.get('invoiceNumber')

            # ── Channel ──────────────────────────────────────────────
            order_source = (data.get('orderSource') or 'website').strip().lower()
            if order_source not in ('website', 'offline'):
                return {'status': 'error',
                        'message': "orderSource must be 'website' or 'offline'."}

            buyer = data.get('buyerKyc', {})
            email = buyer.get('email')
            customer_name = f"{buyer.get('firstName', '')} {buyer.get('lastName', '')}".strip()

            buyer_country_code = data.get('orders', [{}])[0].get('buyer', {}).get('countryCode')
            kyc_info = buyer.get('kyc', {})

            gst_number = None
            ein_number = None

            if buyer_country_code == "91":
                gst_number = kyc_info.get('gstin')
            else:
                ein_number = kyc_info.get('einNumber')

            Partner = request.env['res.partner'].sudo()
            payload = dict(buyer, partyType='buyer', email=email)
            payload.setdefault('companyName', customer_name)
            # A buyer number the phone rule rejects must not fail the order:
            # leave it out, so a new buyer is saved without one and an existing buyer keeps the number it has.
            if not lgd_phone_is_valid(payload.get('mobileNumber')):
                _logger.warning(
                    "Order %s: buyer %s mobileNumber %r is not "
                    "exactly 10 digits; saving the order without it.",
                    data.get('orderInvoiceNumber'), email,
                    payload.get('mobileNumber'))
                payload.pop('mobileNumber')
            result = Partner._lgd_upsert_from_website(
                payload, enforce_registration=False)
            if result.get('status') == 'error':
                _logger.warning(
                    "Order %s: buyer %s could not be onboarded: %s",
                    data.get('orderInvoiceNumber'), email,
                    result.get('message'))
            partner = Partner.search([('email', '=', email)], limit=1)
            if not partner:
                return {'status': 'error',
                        'message': "Could not create the buyer for this order."}
            # The buyer's own salesperson, when the website sends one.
            buyer_salesperson = lgd_salesperson_info(buyer)
            buyer_head = lgd_salesperson_info(buyer, 'salesHead')
            if buyer_salesperson or buyer_head:
                partner._lgd_apply_website_salesperson(
                    buyer_salesperson, head_info=buyer_head or None)

            website_rate = self._website_conversion_rate(data, company)

            # Try to find existing draft sale order
            sale_order = request.env['sale.order'].sudo().search([
                ('partner_id', '=', partner.id),
                ('state', '=', 'draft'),
                ('sdk_augmont_number','=',order_invoice_number),
                ('company_id', '=', company.id),
            ], limit=1)

            if not sale_order:
                raw_order_date = orders[0].get('invoiceDate') if orders else None
                order_date = datetime.strptime(raw_order_date, "%Y-%m-%dT%H:%M:%S.%fZ") if raw_order_date else fields.Datetime.now()
                order_status = (orders[0].get('orderCurrentStatus') or {}).get("statusName", '') if orders else ''

                billing_address = shipping_address = ''
                if orders and 'orderAddress' in orders[0]:
                    addr = orders[0]['orderAddress'][0]
                    billing_address = addr.get('billingAddress', '')
                    shipping_address = addr.get('shippingAddress', '')

                order_vals = {
                    'partner_id': partner.id,
                    'state': 'draft',
                    'sdk_augmont_status': order_status,
                    'date_order': order_date,
                    'sdk_augmont_number': order_invoice_number,
                    'billing_address': billing_address,
                    'shipping_address': shipping_address,
                    'location': 'mumbai',
                    'is_website': order_source == 'website',
                    'order_source': order_source,
                    'company_id': company.id,
                    'vat': gst_number,
                    'ein_number': ein_number,
                }

                if website_rate:
                    order_vals['lgd_usd_rate'] = website_rate

                sale_order = request.env['sale.order'].sudo().create(order_vals)
                # The UI does this from an onchange, which a create() made by
                # this controller never fires. Without it a website order reached confirmation with no fiscal position at all, so nothing could map its taxes to IGST.
                sale_order._lgd_apply_gst_fiscal_position()

                if shipping_address:
                    ship_addr = request.env['res.partner']._lgd_match_or_create_address(
                        partner, shipping_address, order=sale_order)
                    sale_order.sudo().write({'partner_shipping_id': ship_addr.id})

                dest = sale_order.partner_shipping_id or sale_order.partner_id
                if not (dest.street or dest.city):
                    request.env['res.partner']._lgd_notify(
                        sale_order.sudo(),
                        _("Website order has no usable delivery address"),
                        _("The platform sent %(sent)s as the delivery "
                          "address, which has no street or city, so %(who)s "
                          "was used instead - and it has no address either. "
                          "This order cannot be confirmed until one is "
                          "added.",
                          sent=repr(shipping_address or ''),
                          who=dest.display_name),
                        request.env['res.partner']._lgd_responsible_user(
                            'lgd.sales_responsible_login', GROUP_SALES),
                    )

            # Process each order item
            for order in orders:

                # The website now sends both Certified (LGD) & Non-Certified
                # (MELEE / parcel) items inside the same orders array.

                order_line_type = order.get('lineType', 'LGD')
                # ── MELEE (Non-Certified / Parcel) order handling ─────────────
                if order_line_type == 'MELEE':
                    _logger.info("   🔷 Processing MELEE (non-certified) order item")

                    melee_request   = order.get('meleeDiamondRequest') or {}
                    product_details = order.get('productDetails') or {}
                    _is_new_fmt = bool(product_details) and not bool(melee_request)

                    _logger.info(
                        "   📋 MELEE payload format: %s",
                        "new/flat (productDetails)" if _is_new_fmt else "legacy (meleeDiamondRequest)",
                    )

                    if _is_new_fmt:
                        # All diamond attributes live directly in productDetails.
                        # Shapes / clarities / cuts arrive as single strings not lists in the new format
                        request_number  = product_details.get('requestNumber')
                        summary_title   = product_details.get('title') or request_number
                        treatment       = product_details.get('treatment', '')
                        melee_shapes_v  = product_details.get('shape', '')
                        melee_clarv     = product_details.get('clarity', '')
                        melee_cutsv     = product_details.get('cut', '')
                        color_type      = product_details.get('colorType', '')
                        fancy_color     = product_details.get('color', '') or '' 
                        final_price_val = float(
                            order.get('productPrice')
                            or order.get('finalPrice')
                            or 0
                        )
                        parcels         = []
                        pricing_map     = {}
                        melee_quote_id  = ''

                    # ── Field extraction — legacy format ──────────────────────
                    else:
                        request_number  = melee_request.get('requestNumber')
                        summary_title   = melee_request.get('summaryTitle') or request_number
                        treatment       = melee_request.get('treatment', '')
                        req_payload     = melee_request.get('payload', {})
                        melee_shapes_v  = ', '.join(req_payload.get('shapes', []))
                        melee_clarv     = ', '.join(req_payload.get('clarities', []))
                        melee_cutsv     = ', '.join(req_payload.get('cuts', []))
                        fancy_color     = req_payload.get('fancyColor', '') or ''
                        final_price_val = float(order.get('productPrice') or order.get('finalPrice') or 0)
                        parcels         = melee_request.get('parcels', [])
                        melee_quote_id  = order.get('meleeQuoteId', '')
                        # Legacy pricing map: meleeRequestQuotePricing → quoteParcelLines
                        _legacy_lines = (
                            order
                            .get('meleeRequestQuotePricing', {})
                            .get('quote', {})
                            .get('quoteParcelLines', [])
                        )
                        pricing_map = {
                            qpl.get('meleeDiamondRequestParcelId'): qpl
                            for qpl in _legacy_lines
                            if qpl.get('meleeDiamondRequestParcelId')
                        }

                    melee_unit_val  = order.get('meleeUnit', 'CARAT')
                    melee_qty_val   = float(order.get('meleeQty') or 0)

                    _mp = order.get('meleePricing') or {}

                    def _melee_num(key):
                        raw = _mp.get(key)
                        if raw in (None, '', 'null'):
                            return None
                        try:
                            return float(raw)
                        except (TypeError, ValueError):
                            return None

                    melee_carats_val = _melee_num('carats')
                    melee_pieces_val = _melee_num('pieces')
                    if melee_carats_val is None and melee_unit_val == 'CARAT':
                        melee_carats_val = melee_qty_val or None
                    if melee_pieces_val is None and melee_unit_val == 'PIECE':
                        melee_pieces_val = melee_qty_val or None

                    melee_vendor_ppc = (_melee_num('pricePerCaratOriginal')
                                        or _melee_num('pricePerCarat') or 0.0)
                    melee_order_qty = float(order.get('quantity') or 1)
                    order_number    = order.get('orderUniqueId')

                    melee_seller       = order.get('seller') or {}
                    melee_vendor_co    = melee_seller.get('companyName')
                    melee_vendor_full  = (
                        f"{melee_seller.get('firstName','').strip()} "
                        f"{melee_seller.get('lastName','').strip()}".strip()
                    )
                    melee_vendor_name  = melee_vendor_co or melee_vendor_full
                    if not melee_vendor_name:
                        melee_vendor_name = "Anirath"
                    melee_vendor = self._lgd_vendor_from_order(
                        melee_seller, melee_vendor_name)

                    melee_req_id = (
                        product_details.get('requestNumber')
                        if _is_new_fmt
                        else melee_request.get('id', '')
                    )
                    melee_product = request.env['product.template'].sudo().search([
                        ('website_product_id', '=', melee_req_id),
                    ], limit=1) if melee_req_id else None

                    melee_product_vals = {
                        'website_product_id': melee_req_id,
                        'name': summary_title,
                        'type': 'service',   # Non-certified = service product
                        'list_price': final_price_val,
                        'final_price': final_price_val,
                        'final_price_margin': final_price_val,
                        'treatments': treatment,
                        'shapes': melee_shapes_v,
                        'clarity': melee_clarv,
                        'cut': melee_cutsv,
                        'color': fancy_color,
                        'sdk_is_code_enabled': True,
                        'melee_unit': melee_unit_val or False,
                    }
                    # Only when known: a second order for the same parcel
                    # that omits meleePricing must not blank what the first
                    # one stored.
                    if melee_carats_val is not None:
                        melee_product_vals['melee_carats'] = melee_carats_val
                    if melee_pieces_val is not None:
                        melee_product_vals['melee_pieces'] = melee_pieces_val


                    for key, field in (('orderNote', 'order_specific'),
                                       ('generalNotes', 'item_notes'),
                                       ('customerReference',
                                        'customer_reference_note'),
                                       ('defaultQcRequirements',
                                        'default_qc_requirements')):
                        value = (order.get(key) or '').strip()
                        if value:
                            melee_product_vals[field] = value

                    _logger.info(
                        "   💠 MELEE quantity: %s pieces / %s carats (sold by %s)",
                        melee_pieces_val if melee_pieces_val is not None else '?',
                        melee_carats_val if melee_carats_val is not None else '?',
                        melee_unit_val or '?')

                    if not melee_product:
                        melee_product = request.env['product.template'].sudo().create(melee_product_vals)
                        _logger.info("   ✅ Created MELEE parent product: %s", summary_title)
                    else:
                        melee_product.sudo().write(melee_product_vals)
                        _logger.info("   ✅ Updated MELEE parent product: %s", summary_title)

                    melee_variant = melee_product.product_variant_id

                    _melee_status_raw  = (order.get('orderCurrentStatus') or {})
                    _melee_status_name = _melee_status_raw.get('statusName', '')
                    melee_avail_status = STATUS_MAP.get(_melee_status_name, False)
                    _logger.info(
                        "   📊 MELEE availability from payload: '%s' → '%s'",
                        _melee_status_name or '(none)', melee_avail_status or '(blank)',
                    )

                    # ── Create / find the parent MELEE sale order line ────────
                    # Search by order_number (orderUniqueId) to avoid collision when requestNumber is None
                    search_id = str(order_number) if order_number else request_number
                    existing_parent = request.env['sale.order.line'].sudo().search([
                        ('order_id', '=', sale_order.id), ('order_number', '=', search_id),
                        ('is_melee_parent', '=', True), ], limit=1)

                    if not existing_parent:
                        sale_order.sudo().write({
                            'order_line': [(0, 0, {
                                'product_id': melee_variant.id,
                                'product_uom_qty': melee_order_qty,
                                'price_unit': final_price_val,
                                'name': summary_title,
                                'order_number': str(order_number) if order_number else request_number,
                                'vendor_id': melee_vendor.id if melee_vendor else False,
                                'procurement_price_per_carat': melee_vendor_ppc,
                                'tax_id': [(6, 0, self._website_line_taxes(sale_order, melee_product, company).ids)],
                                # The platform just told us its own status for this
                                # line, so that IS what it holds. Recording it stops
                                # the next push re-sending it as a no-op, which the
                                # platform refuses along with the whole batch.
                                'lgd_last_pushed_status': LINE_STATUS_TO_AUGMONT.get(melee_avail_status),
                                'availability_status': melee_avail_status,
                                # MELEE-specific fields
                                'line_type': 'melee',
                                'is_melee_parent': True,
                                'melee_request_number': request_number,
                                'melee_summary_title': summary_title,
                                'melee_unit': melee_unit_val,
                                'melee_total_qty': melee_qty_val,
                                # The parcel seen both ways. melee_total_qty
                                # is only whichever number meleeUnit names,
                                # so on a CARAT parcel the piece count was
                                # lost and on a PIECE parcel the weight was.
                                # meleePricing carries both; keep both here,
                                # on the LINE, where this parcel's own
                                # numbers belong - the product is shared.
                                'melee_parcel_unit_type': melee_unit_val or False,
                                'melee_parcel_quantity': (
                                    melee_pieces_val if melee_pieces_val is not None else 0.0),
                                'melee_parcel_qty_carats': (
                                    melee_carats_val if melee_carats_val is not None else 0.0),
                                'melee_quote_id': melee_quote_id,
                                'melee_treatment': treatment,
                                'melee_shapes': melee_shapes_v,
                                'melee_clarities': melee_clarv,
                                'melee_cuts': melee_cutsv,
                                'melee_fancy_color': fancy_color,
                            })]
                        })
                        # Re-fetch the parent line we just created
                        melee_parent_line = request.env['sale.order.line'].sudo().search([
                            ('order_id', '=', sale_order.id),
                            ('order_number', '=', search_id),
                            ('is_melee_parent', '=', True),
                        ], limit=1)
                        _logger.info(
                            "   ✅ Created MELEE parent order line: %s (request: %s)",
                            summary_title, request_number,
                        )
                    else:
                        melee_parent_line = existing_parent
                        _logger.info(
                            "   ℹ️  MELEE parent order line already exists: %s", request_number
                        )

                    # Keep track of total price sum
                    total_parcel_price = 0.0

                    # ── Create child parcel lines ─────────────────────────────
                    for parcel in parcels:
                        parcel_id        = parcel.get('id', '')
                        sort_order       = parcel.get('sortOrder', 0)
                        unit_type        = parcel.get('unitType', 'PIECE')
                        parcel_qty       = float(parcel.get('quantity') or 0)
                        length_mm        = float(parcel.get('lengthMm') or 0)
                        width_mm         = float(parcel.get('widthMm') or 0)
                        depth_mm         = float(parcel.get('depthMm') or 0)
                        avg_carat        = float(parcel.get('avgCaratPerStone') or 0)

                        # Check if payload denotes CARAT or PIECE unit
                        is_carat = melee_unit_val.upper() == 'CARAT' or unit_type.upper() == 'CARAT'
                        
                        if is_carat:
                            qty_carats = parcel_qty
                            unit_display = "ct"
                            parcel_qty_display = f"{parcel_qty:g}" # Clean format, eg 3.000 -> 3
                        else:
                            qty_carats = round(parcel_qty * avg_carat, 6)
                            unit_display = "pcs"
                            parcel_qty_display = str(int(parcel_qty))

                        price_per_carat = float(
                            parcel.get('pricePerCarat')
                            or pricing_map.get(parcel_id, {}).get('pricePerCarat')
                            or 0
                        )
                        
                        # Calculate accurate parcel price and add to parent sum
                        parcel_line_price = float(parcel.get('parcelPrice'))
                        total_parcel_price += parcel_line_price

                        # Build a readable parcel product name using correct dynamic unit
                        parcel_name = (
                            f"\u21b3 Parcel {sort_order}: "
                            f"{parcel_qty_display}{unit_display} "
                            f"({length_mm} x {width_mm} x {depth_mm}mm)"
                        )

                        # Check whether this child parcel line already exists
                        existing_child = request.env['sale.order.line'].sudo().search([
                            ('order_id', '=', sale_order.id),
                            ('melee_parent_line_id', '=', melee_parent_line.id),
                            ('melee_parcel_sort_order', '=', sort_order),
                        ], limit=1)

                        if not existing_child:
                            parcel_product = request.env['product.template'].sudo().search([
                                ('website_product_id', '=', parcel_id),
                            ], limit=1) if parcel_id else None

                            parcel_product_vals = {
                                'website_product_id': parcel_id,
                                'name': parcel_name,
                                'type': 'service',
                                'list_price': price_per_carat,
                                'final_price': parcel_line_price,
                                'final_price_margin': parcel_line_price,
                                'sdk_is_code_enabled': True,
                            }

                            if not parcel_product:
                                parcel_product = request.env['product.template'].sudo().create(
                                    parcel_product_vals
                                )
                            else:
                                parcel_product.sudo().write(parcel_product_vals)

                            parcel_variant = parcel_product.product_variant_id

                            sale_order.sudo().write({
                                'order_line': [(0, 0, {
                                    'product_id': parcel_variant.id,
                                    'product_uom_qty': 1.0,
                                    'price_unit': 0,
                                    'final_price': parcel_line_price,
                                    'name': parcel_name,
                                    'order_number': str(order_number) if order_number else '',
                                    'vendor_id': melee_vendor.id if melee_vendor else False,
                                    'tax_id': [(6, 0, self._website_line_taxes(sale_order, melee_product, company).ids)],
                                    'lgd_last_pushed_status': LINE_STATUS_TO_AUGMONT.get(melee_avail_status),
                                    'availability_status': melee_avail_status,
                                    'line_type': 'melee',
                                    'is_melee_parent': False,
                                    'melee_parent_line_id': melee_parent_line.id,
                                    'melee_parcel_sort_order': sort_order,
                                    'melee_parcel_unit_type': unit_type,
                                    'melee_parcel_quantity': parcel_qty,
                                    'melee_parcel_length_mm': length_mm,
                                    'melee_parcel_width_mm': width_mm,
                                    'melee_parcel_depth_mm': depth_mm,
                                    'melee_parcel_avg_carat': avg_carat,
                                    'melee_parcel_qty_carats': qty_carats,
                                    'melee_parcel_price_per_carat': price_per_carat,
                                })]
                            })
                            _logger.info("   ✅ Created MELEE parcel child line: %s", parcel_name)
                        else:
                            _logger.info("   ℹ️  MELEE parcel child line already exists: Parcel %s", sort_order)

                    # Enforce parent summation over parcels
                    if total_parcel_price > 0 and (final_price_val == 0 or final_price_val != total_parcel_price):
                        melee_parent_line.sudo().write({
                            'price_unit': total_parcel_price,
                            'final_price': total_parcel_price,
                        })
                        if melee_product:
                            melee_product.sudo().write({
                                'list_price': total_parcel_price,
                                'final_price': total_parcel_price,
                                'final_price_margin': total_parcel_price,
                            })

                    # Skip the LGD (certified) block below for this iteration
                    continue
                product_details = order.get('productDetails', {})
                product_name = product_details.get('title')
                quantity = float(order.get('quantity', 1.0))
                order_price = order.get('productPrice')
                order_number = order.get('orderUniqueId')

                # Vendor
                seller = order.get('seller', {})
                vendor_company = seller.get('companyName')
                full_name = f"{seller.get('firstName', '').strip()} {seller.get('lastName', '').strip()}".strip()
                vendor_phone = seller.get('mobileNumber')
                vendor_email = seller.get('email')
                name = vendor_company or full_name
                if not name:
                    name = "Anirath"
                vendor = self._lgd_vendor_from_order(seller, name)

                input_country = product_details.get('country')
                country_id = False
                if input_country:
                    country = request.env['res.country'].sudo().search([('name', '=', input_country.title())], limit=1)
                    country_id = country.id if country else False

                certificate =  product_details.get('certNumber')
                stock_number = product_details.get('stockNum')
                lgd_stock_number =  product_details.get('lgdStockNum')
                
                # Certificate-led lookup: ANDing all three identifiers
                # missed stones whose payload carries no lgdStockNum (every
                # offline stone) and duplicated them. See product.template._lgd_find_stone.
                product = request.env['product.template'].sudo()._lgd_find_stone(
                    certificate=certificate,
                    stock_number=stock_number,
                    lgd_stock_number=lgd_stock_number,
                )
                
                buy = request.env.ref('purchase_stock.route_warehouse0_buy', raise_if_not_found=False)
                mto = request.env.ref('stock.route_warehouse0_mto', raise_if_not_found=False)
                routes = [r.id for r in (buy, mto) if r]
                warehouse = request.env['stock.warehouse'].sudo().search([], limit=1)

                product_vals = {
                    'website_product_id': product_details.get('id'),
                    'name': product_name,
                    'type': 'consu',
                    'list_price': product_details.get('pricePerCaratMargin'),
                    'standard_price': product_details.get('finalPrice'),
                    'final_price': product_details.get('finalPrice'),
                    'final_price_margin': product_details.get('finalPriceMargin'),
                    'price_per_carat': product_details.get('pricePerCarat'),
                    'labs': product_details.get('lab'),
                    'cut': product_details.get('cut'),
                    'clarity': product_details.get('clarity'),
                    'color': product_details.get('color'),
                    'shapes': product_details.get('shape'),
                    'weight_carat': product_details.get('weight'),
                    'shade': product_details.get('shade'),
                    'treatments': product_details.get('treatment'),
                    'measurements': product_details.get('measurements'),
                    'order_specific': order.get('orderNote'),
                    'item_notes': order.get('generalNotes'),
                    'customer_reference_note': order.get('customerReference', None),
                    'default_qc_requirements': order.get('defaultQcRequirements'),
                    'certificate': product_details.get('certNumber'),
                    'certificate_type': product_details.get('certType'),
                    'stock_number': product_details.get('stockNum'),
                    'lgd_stock_number': product_details.get('lgdStockNum'),
                    'video_360': product_details.get('diamondVideo360'),
                    'symmetry': product_details.get('symmetry'),
                    'image_augmont': product_details.get('diamondImage'),
                    'polish': product_details.get('polish'),
                    'country_id': country_id,
                    'barcode': product_details.get('certNumber'),
                    'length': product_details.get('length'),
                    'width': product_details.get('width'),
                    'depth': product_details.get('height'),
                    'eye_clean': product_details.get('eyeClean'),
                    'taxes_id': [(6, 0, stone_tax.ids)],
                    'supplier_taxes_id': [(6, 0, stone_tax.ids)],
                    'route_ids': [(6, 0, routes)],
                    'is_storable': True,
                    'fluorescence_color': product_details.get('fluorescenceColor'),
                    'fluorescence_intensity': product_details.get('fluorescenceIntensity'),
                    'warehouse_id': warehouse.id,
                    'sdk_is_code_enabled': True,
                }

                product_vals.update(lgd_natural_stone_vals(product_details))

                _lgd_origin = lgd_stone_type_from_payload(product_details)
                if _lgd_origin:
                    product_vals['stone_type'] = _lgd_origin

                _nat_markers = sorted(
                    k for k in ('mineOfOrigin', 'mineToMarket', 'hasTracr',
                                'isCanadaMarkEligible', 'sustainability',
                                'sustainabilityCerts')
                    if k in product_details)
                _logger.info(
                    "   💎 Origin for %s: %s | lineType=%r treatment=%r "
                    "lab=%r | natural-only keys present: %s",
                    product_details.get('certNumber')
                    or product_details.get('stockNum') or '(no id)',
                    _lgd_origin or "NOT STATED - defaulting to Lab Grown",
                    product_details.get('lineType'),
                    product_details.get('treatment'),
                    product_details.get('lab'),
                    ', '.join(_nat_markers) or 'none')
                _logger.info(f"product_vals>>>>>>>>>>>>>>>>>>>: {product_vals}")
                existing_seller = product.seller_ids.filtered(lambda s: s.partner_id.id == vendor.id)

                seller_vals = []
                if not existing_seller:
                    seller_vals = [(0, 0, {
                        'partner_id': vendor.id,
                        'min_qty': quantity,
                        'price': product_details.get('finalPriceMargin'),
                        'vendor_final_price': product_details.get('finalPriceMargin'),
                        'vendor_per_carat_price': product_details.get('pricePerCaratMargin'),
                    })]

                product_vals.update({
                    'seller_ids': seller_vals
                })
                if not product:
                    # Create product template
                    product = request.env['product.template'].sudo().create(product_vals)
                else:
                    # Update existing template
                    product.sudo().write(product_vals)

                # Ensure variant exists
                variant = product.product_variant_id
                if not variant:
                    variant = request.env['product.product'].sudo().create({
                        'product_tmpl_id': product.id,
                        'name': product.name,
                        'barcode': product.certificate,  # barcode = certificate
                    })
                

                existing_line = request.env['sale.order.line']
                if order_number:
                    existing_line = existing_line.sudo().search([
                        ('order_id', '=', sale_order.id),
                        ('order_number', '=', str(order_number)),
                    ], limit=1)

                if not existing_line:
                    # No orderUniqueId (or an older order that predates it):
                    # fall back to identifying the stone itself.
                    _line_domain = [
                        ('order_id', '=', sale_order.id),
                        ('certificate', '=', certificate),
                    ]
                    if lgd_stock_number:
                        _line_domain.append(
                            ('lgd_stock_number', '=', lgd_stock_number))
                    existing_line = request.env['sale.order.line'].sudo().search(
                        _line_domain, limit=1)

                if not existing_line:
                    # Fetch availability_status from this order item's
                    # orderCurrentStatus.statusName via the shared STATUS_MAP.
                    # Falls back to False (blank) when the key is absent or null identical to the MELEE handling above.
                    _lgd_status_raw  = (order.get('orderCurrentStatus') or {})
                    _lgd_status_name = _lgd_status_raw.get('statusName', '')
                    lgd_avail_status = STATUS_MAP.get(_lgd_status_name, False)

                    vendor_ppc = product_details.get('pricePerCarat')
                    if vendor_ppc in (None, ''):
                        vendor_ppc = product_details.get('pricePerCaratMargin')
                    try:
                        vendor_ppc = float(vendor_ppc or 0.0)
                    except (TypeError, ValueError):
                        vendor_ppc = 0.0
                    _logger.info(
                        "   💰 Vendor rate for %s: using %s | "
                        "pricePerCarat=%r pricePerCaratMargin=%r "
                        "finalPrice=%r finalPriceMargin=%r",
                        order_number, vendor_ppc,
                        product_details.get('pricePerCarat'),
                        product_details.get('pricePerCaratMargin'),
                        product_details.get('finalPrice'),
                        product_details.get('finalPriceMargin'))

                    sale_order.sudo().write({
                        'order_line': [(0, 0, {
                            'product_id': variant.id,
                            'product_uom_qty': quantity,
                            'price_unit': product.final_price_margin,
                            'final_price': product.final_price,
                            'name': product.name,
                            'order_number': order_number,
                            'vendor_id': vendor.id,
                            'procurement_price_per_carat': vendor_ppc,
                            'vendor_total_price': product.final_price,
                            'tax_id': [(6, 0, self._website_line_taxes(sale_order, product, company).ids)],
                            'lgd_last_pushed_status': LINE_STATUS_TO_AUGMONT.get(lgd_avail_status),
                            'availability_status': lgd_avail_status,
                        })]
                    })
                    _logger.info(
                        "   ✅ Created order line: %s (status: '%s')",
                        order_number, lgd_avail_status or '(blank)',
                    )

            order_salesperson = (lgd_salesperson_info(data)
                                 or lgd_salesperson_info(orders[0])
                                 or buyer_salesperson)
            order_head = (lgd_salesperson_info(data, 'salesHead')
                          or lgd_salesperson_info(orders[0], 'salesHead')
                          or buyer_head)
            salesperson_error = sale_order._lgd_apply_website_salesperson(
                order_salesperson, fallback=partner.user_id,
                head_info=order_head or None,
                fallback_head=partner.lgd_sales_head_id)
            order_blocks = sale_order._lgd_sales_blocks(
                sale_order.user_id, sale_order.lgd_sales_head_id)

            _logger.info("=" * 80)
            _logger.info(f"✅ CART_ADD SUCCESS")
            _logger.info(f"   Invoice: {sale_order.name} ({order_invoice_number})")
            _logger.info(f"   Customer: {partner.name}")
            _logger.info(f"   Lines: {len(sale_order.order_line)}")
            _logger.info(f"   Status: {sale_order.sdk_augmont_status}")
            _logger.info("=" * 80)

            stored_rate = sale_order.lgd_usd_rate or 0.0
            rate_source = (
                'website' if website_rate and float_compare(
                    stored_rate, website_rate, precision_digits=4) == 0
                else 'odoo')

            return {
                'status': 'success',
                'message': 'Order created/updated successfully',
                'data': {
                    'sale_order': sale_order.name,
                    'invoice_number': order_invoice_number,
                    'order_id': sale_order.id,
                    'customer': partner.name,
                    'order_count': len(orders),
                    'line_count': len(sale_order.order_line),
                    'invoice_status': sale_order.sdk_augmont_status,
                    'currency': sale_order.currency_id.name or '',
                    'conversion_rate': stored_rate,
                    'conversion_rate_source': rate_source,
                    # Mapped as buyer/create maps them.
                    'salesperson': order_blocks[0],
                    'salesHead': order_blocks[1],
                    'salesperson_error': salesperson_error,
                }
            }

        except Exception as e:
            _logger.exception("Error in /api/order/cart_add: %s", str(e))
            return {'error': str(e)}

    # Handles a single orderNumber or a bulk 'orders' list, with utr, courier, tracking and comment
    @http.route('/api/lgd/order/status',
                type='http', auth='public', methods=['POST'], csrf=False)
    def update_sale_order_status(self, **kwargs):

        STATUS_MAP = {
            'Diamond Booked':    'diamond_booked',
            'Confirmed':         'confirmed',
            'Not available':     'not_available',
            'Cancelled':         'cancelled',
            'In QC process':     'in_qc_process',
            'QC Fail':           'qc_fail',
            'Payment Pending':   'payment_pending',
            'Payment Completed': 'payment_completed',
            'Dispatched':        'dispatched',
            'Return of Order':   'return_of_order',
            'Re - Dispatched':   're_dispatched',
            'Delivered':         'delivered',
            'Order Completed':   'order_completed',
        }

        # ── Parse request body ────────────────────────────────────────────────
        try:
            data = json.loads(request.httprequest.data)
            log_api(IN, "POST /api/lgd/order/status", data,
                    headers=dict(request.httprequest.headers),
                    env=request.env)
        except (json.JSONDecodeError, Exception):
            return Response(
                json.dumps({'status': 'error',
                            'message': 'Invalid JSON format in request body',
                            'code': 400}),
                content_type='application/json', status=400
            )

        # ── Detect mode: single or bulk ───────────────────────────────────────
        #   Single: top-level "orderNumber" key is present
        #   Bulk:   top-level "orders" list is present
        
        is_bulk = 'orders' in data and isinstance(data.get('orders'), list)
        is_single = 'orderNumber' in data

        if not is_bulk and not is_single:
            return Response(
                json.dumps({
                    'status': 'error',
                    'message': (
                        'Payload must contain either "orderNumber" (single) '
                        'or "orders" (bulk list).'
                    ),
                    'code': 400
                }),
                content_type='application/json', status=400
            )

        # For single mode: wrap the flat fields into a one-item list so the
        # processing loop below is identical for both modes.
        # For bulk mode: use the "orders" list directly; shared fields (updated_by) live at the top level.
        
        updated_by_info = data.get('updated_by', {}) or data.get('updatedBy', {})

        if is_single:
            entries = [{
                'orderNumber':        data.get('orderNumber'),
                'status':             data.get('status'),
                'utr':                data.get('utr'),
                'courierPartnerName': data.get('courierPartnerName'),
                'trackingNumber':     data.get('trackingNumber'),
                'trackingUrl':        data.get('trackingUrl'),
                'comment':            data.get('comment'),
            }]
        else:
            entries = data.get('orders', [])

        if not entries:
            return Response(
                json.dumps({'status': 'error',
                            'message': '"orders" list must not be empty',
                            'code': 400}),
                content_type='application/json', status=400
            )

        _logger.info("=" * 80)
        _logger.info(
            "◀◀ WEBSITE → ODOO | %s | STATUS UPDATE | mode=%s | count=%d",
            fields.Datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'single' if is_single else 'bulk',
            len(entries),
        )

        # ── Shared processing loop ────────────────────────────────────────────
        results          = []
        processed        = 0
        failed           = 0
        last_sale_order  = None

        for entry in entries:
            order_number         = str(entry.get('orderNumber', '') or '').strip()
            new_status           = str(entry.get('status', '') or '').strip()
            utr_number           = entry.get('utr')
            courier_partner_name = entry.get('courierPartnerName')
            tracking_number      = entry.get('trackingNumber')
            tracking_url         = entry.get('trackingUrl')
            comment              = entry.get('comment', '')

            # ── Per-entry validation ──────────────────────────────────────────
            if not order_number or not new_status:
                results.append({
                    'orderNumber': order_number or '(missing)',
                    'status': 'error',
                    'message': 'Both "orderNumber" and "status" are required',
                })
                failed += 1
                continue

            if new_status not in STATUS_MAP:
                results.append({
                    'orderNumber': order_number,
                    'status': 'error',
                    'message': (
                        f'Invalid status: "{new_status}". '
                        f'Allowed: {sorted(STATUS_MAP.keys())}'
                    ),
                })
                failed += 1
                continue

            if new_status == 'Payment Completed' and not utr_number:
                results.append({
                    'orderNumber': order_number,
                    'status': 'error',
                    'message': 'UTR number is required for Payment Completed status',
                })
                failed += 1
                continue

            if new_status == 'Dispatched':
                if not tracking_number:
                    results.append({
                        'orderNumber': order_number,
                        'status': 'error',
                        'message': 'trackingNumber is required for Dispatched status',
                    })
                    failed += 1
                    continue
                if not courier_partner_name:
                    results.append({
                        'orderNumber': order_number,
                        'status': 'error',
                        'message': 'courierPartnerName is required for Dispatched status',
                    })
                    failed += 1
                    continue

            if new_status == 'Re - Dispatched':
                if not tracking_number:
                    _logger.warning('No tracking number for Re-Dispatched: %s', order_number)
                if not courier_partner_name:
                    _logger.warning('No courierPartnerName for Re-Dispatched: %s', order_number)

            # ── Find the order line ───────────────────────────────────────────
            order_line = request.env['sale.order.line'].sudo().search(
                [('order_number', '=', order_number)], limit=1
            )
            if not order_line:
                results.append({
                    'orderNumber': order_number,
                    'status': 'error',
                    'message': f'Order number "{order_number}" not found',
                    'code': 404,
                })
                failed += 1
                continue

            sale_order      = order_line.order_id
            last_sale_order = sale_order

            # ── Row-level lock: serialise writes to this sale_order row ───────
            # Prevents PostgreSQL SerializationFailure when the website sends
            # multiple concurrent requests for lines in the same invoice.
            request.env.cr.execute(
                "SELECT id FROM sale_order WHERE id = %s FOR UPDATE",
                (sale_order.id,)
            )
            # Flush ORM cache so compute reads freshly committed DB values.
            sale_order.order_line.invalidate_recordset(['availability_status'])
            sale_order.invalidate_recordset(['sdk_augmont_status'])

            availability_value = STATUS_MAP[new_status]

            _logger.info(
                "   [%s] orderNumber=%s | %s → %s",
                'SINGLE' if is_single else 'BULK',
                order_number, order_line.availability_status, availability_value,
            )
            _logger.info(
                "   Invoice: %s (%s) | Customer: %s",
                sale_order.name,
                sale_order.sdk_augmont_number,
                sale_order.partner_id.name,
            )

            try:
                old_line_status = order_line.availability_status

                # One website entry stands for a whole melee parcel, so its
                # status lands on every LIVE stone of that parcel. Never on a
                # dead one - a replaced or QC-failed stone does not come back
                # because the parcel moved on - and a dead id-holder passes
                # the update to its surviving siblings instead of itself.
                target_lines = order_line
                if sale_order.order_source == 'offline':
                    for _key, _head, members, kin in sale_order._lgd_offline_groups():
                        if order_line not in kin or len(kin) <= 1:
                            continue
                        if len(kin.filtered('order_number')) <= 1:
                            target_lines = members or order_line
                        break

                # ── Write the line status ─────────────────────────────────────
                target_lines.sudo().with_context(from_website_api=True).write({
                    # The platform is telling us its own status, so this is
                    # what it holds - record it so the next push does not send
                    # it straight back as a no-op and get the batch refused.
                    'lgd_last_pushed_status':
                        LINE_STATUS_TO_AUGMONT.get(availability_value),
                    'availability_status': availability_value,
                })
                _logger.info(
                    "   ✅ Line %s: %s → %s",
                    order_number, old_line_status, availability_value,
                )
                _logger.info(
                    "   ✅ Invoice Status (after recompute): %s",
                    sale_order.sdk_augmont_status,
                )

                # ── Optional order-level fields ───────────────────────────────
                update_vals = {}
                if new_status == 'Payment Completed' and utr_number:
                    update_vals['utr_number'] = utr_number
                if new_status in ['Dispatched', 'Re - Dispatched']:
                    if courier_partner_name:
                        update_vals['courier_partner_name'] = courier_partner_name
                    if tracking_number:
                        update_vals['tracking_number'] = tracking_number
                    if tracking_url:
                        update_vals['tracking_url'] = tracking_url
                if update_vals:
                    sale_order.sudo().with_context(from_website_api=True).write(update_vals)

                # ── Auto-confirm ──────────────────────────────────────────────
                if (sale_order.sdk_augmont_status == 'Order Confirmed'
                        and sale_order.state in ('draft', 'sent')):
                    try:
                        _logger.info(
                            "🔄 Auto-confirming %s (triggered by %s → %s)",
                            sale_order.name, order_number, availability_value,
                        )
                        sale_order.sudo().with_context(
                            from_website_api=True
                        ).action_confirm_wrapper()
                        _logger.info(
                            "✅ %s confirmed → state: %s",
                            sale_order.name, sale_order.state,
                        )
                    except Exception as _ce:
                        _logger.error("❌ Auto-confirm failed for %s: %s",
                                      sale_order.name, _ce)

                # ── Auto-cancel ───────────────────────────────────────────────
                if (availability_value == 'cancelled'
                        and sale_order.sdk_augmont_status == 'Cancelled'
                        and sale_order.state not in ['cancel', 'done']):
                    try:
                        _logger.info(
                            "🔄 Auto-cancelling %s (all lines cancelled via website)",
                            sale_order.name,
                        )

                        sale_order.sudo().with_context(
                            from_website_api=True,
                            disable_cancel_warning=True,
                        ).action_cancel()
                        _logger.info(
                            "✅ %s cancelled → state: %s",
                            sale_order.name, sale_order.state,
                        )
                    except Exception as _xe:
                        _logger.error("❌ Auto-cancel failed for %s: %s",
                                      sale_order.name, _xe)

                # ── Chatter ───────────────────────────────────────────────────
                # Every value below arrives in the request body. escape() each
                # one before it goes anywhere near Markup(): the comment, the
                # courier name and the updated_by fields are free text from
                # outside, and Markup tells Odoo the string is already safe to
                # render. Unescaped, anything posted here becomes live HTML in the order's chatter.
                def _row(label, value):
                    return Markup("<li><b>%s:</b> %s</li>") % (label, value)

                rows = [
                    _row("New Status", new_status),
                    _row("Order Number", order_number),
                ]
                if utr_number and new_status in ['Payment Completed', 'Payment Pending']:
                    rows.append(_row("UTR", utr_number))
                if new_status in ['Dispatched', 'Re - Dispatched']:
                    if tracking_number:
                        rows.append(_row("Tracking Number", tracking_number))
                    if courier_partner_name:
                        rows.append(_row("Courier Partner", courier_partner_name))
                    if tracking_url:
                        rows.append(_row("Tracking URL", tracking_url))
                if comment:
                    rows.append(_row("Comment", comment))
                if updated_by_info:
                    rows.append(_row("Updated By", "%s (%s)" % (
                        updated_by_info.get('name', 'Unknown'),
                        updated_by_info.get('email', ''))))
                msg = (Markup("<p><b>Status updated via API:</b></p><ul>")
                       + Markup("").join(rows) + Markup("</ul>"))
                sale_order.sudo().message_post(
                    body=msg,
                    subject="Status Update via API",
                    message_type='notification',
                )

                results.append({
                    'orderNumber':        order_number,
                    'status':             'success',
                    'line_status':        availability_value,
                    'line_status_display': new_status,
                    'invoice_status':     sale_order.sdk_augmont_status,
                })
                processed += 1

            except Exception as entry_err:
                _logger.exception(
                    "   ❌ ERROR processing orderNumber=%s: %s",
                    order_number, entry_err,
                )
                results.append({
                    'orderNumber': order_number,
                    'status': 'error',
                    'message': str(entry_err),
                })
                failed += 1

        # ── Build response ────────────────────────────────────────────────────
        final_invoice_status = (
            last_sale_order.sdk_augmont_status if last_sale_order else None
        )

        _logger.info(
            "◀◀ WEBSITE → ODOO | %s | COMPLETE | mode=%s | "
            "processed=%d failed=%d invoice_status=%s",
            fields.Datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'single' if is_single else 'bulk',
            processed, failed, final_invoice_status,
        )
        _logger.info("=" * 80)

        if is_single:
            # ── Single response: same format as before (backward-compatible) ──
            first = results[0] if results else {}
            if first.get('status') == 'success':
                r = first
                if updated_by_info:
                    updated_by_response = {
                        'id':    None,
                        'name':  updated_by_info.get('name'),
                        'login': updated_by_info.get('email'),
                        'email': updated_by_info.get('email'),
                    }
                else:
                    user = last_sale_order.write_uid if last_sale_order else None
                    updated_by_response = {
                        'id':    user.id    if user else None,
                        'name':  user.name  if user else None,
                        'login': user.login if user else None,
                        'email': user.email if user else None,
                    } if user else None

                response_data = {
                    'status': 'success',
                    'data': {
                        'invoice_number': (
                            last_sale_order.sdk_augmont_number
                            if last_sale_order and hasattr(last_sale_order, 'sdk_augmont_number')
                            else ''
                        ),
                        'order_number':        r['orderNumber'],
                        'line_status':         r['line_status'],
                        'line_status_display': r['line_status_display'],
                        'invoice_status':      r['invoice_status'],
                        'current_status':      r['line_status_display'],
                        'augmont_order_id': (
                            last_sale_order.augmont_order_unique_id
                            if last_sale_order and hasattr(last_sale_order, 'augmont_order_unique_id')
                            else None
                        ),
                        'utr_number': (
                            last_sale_order.utr_number
                            if last_sale_order and hasattr(last_sale_order, 'utr_number')
                            else None
                        ),
                        'tracking_number': (
                            last_sale_order.tracking_number
                            if last_sale_order and hasattr(last_sale_order, 'tracking_number')
                            else None
                        ),
                        'courier_partner_name': (
                            last_sale_order.courier_partner_name
                            if last_sale_order and hasattr(last_sale_order, 'courier_partner_name')
                            else None
                        ),
                        'updated_by':   updated_by_response,
                        'last_updated': (
                            last_sale_order.write_date.strftime('%Y-%m-%d %H:%M:%S')
                            if last_sale_order and last_sale_order.write_date
                            else None
                        ),
                    }
                }
                return Response(
                    json.dumps(response_data, ensure_ascii=False),
                    content_type='application/json', status=200
                )
            else:
                # single entry failed — return error preserving old format
                err_msg  = first.get('message', 'Update failed')
                err_code = first.get('code', 400)
                return Response(
                    json.dumps({'status': 'error', 'message': err_msg,
                                'code': err_code}),
                    content_type='application/json', status=err_code
                )

        else:
            # ── Bulk response ─────────────────────────────────────────────────
            overall = (
                'success'         if failed == 0 else
                'partial_success' if processed > 0 else
                'error'
            )
            return Response(
                json.dumps({
                    'status':         overall,
                    'processed':      processed,
                    'failed':         failed,
                    'invoice_status': final_invoice_status,
                    'results':        results,
                }, ensure_ascii=False, default=str),
                content_type='application/json',
                status=200 if failed == 0 else (207 if processed > 0 else 400)
            )