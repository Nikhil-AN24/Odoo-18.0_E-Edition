# -*- coding: utf-8 -*-
import logging
from odoo import _, api, fields, models

_logger = logging.getLogger(__name__)

# The LGD website assigns its Sales User and Sales Head per BUYER: every
# order of a buyer belongs to the buyer's. So they travel only with the
# buyer (buyer/create out, buyer/upsert and cart_add's buyer in), never with an order. 

# The website has two sales roles: Sales Head and Sales User. Odoo's LGD
# Sales Manager is the website's Sales Head; a plain LGD Sales user is its
# Sales User. A Regional Sales Head (above the managers) has no website role, so it is never sent.
LGD_SALES_HEAD_GROUP = 'contact_stage_bar.group_lgd_sales_manager'
LGD_REGIONAL_HEAD_GROUP = 'contact_stage_bar.group_lgd_regional_sales_head'

# Order statuses that are finished: a website change of the buyer's
# salesperson leaves these orders with the people they had.
LGD_CLOSED_ORDER_STATUSES = ('Delivered', 'Order Completed', 'Cancelled')


def lgd_salesperson_info(data, key='salesperson'):
    """{'email', 'name'} from a website payload, or {} when none was sent.

    Accepts "salesperson": {"email", "name"}, "salesperson": "Name", or
    flat salespersonEmail / salespersonName keys. `key` reads another
    person the same way: 'salesHead' for the Sales Head."""
    if not isinstance(data, dict):
        return {}
    raw = data.get(key)
    if isinstance(raw, str):
        raw = {'name': raw}
    raw = raw if isinstance(raw, dict) else {}
    email = (raw.get('email') or data.get(key + 'Email') or '')
    name = (raw.get('name') or data.get(key + 'Name') or '')
    email = email.strip() if isinstance(email, str) else ''
    name = name.strip() if isinstance(name, str) else ''
    return {k: v for k, v in (('email', email), ('name', name)) if v}


class LgdSalespersonMixin(models.AbstractModel):
    _name = 'lgd.salesperson.mixin'
    _description = 'LGD salesperson sync helpers'

    lgd_salesperson_error = fields.Char(
        string="Salesperson Sync Error", copy=False, readonly=True,
        help="Why the salesperson could not be taken from, or sent to, the "
             "LGD website. Empty once a salesperson is set.")

    lgd_sales_head_id = fields.Many2one(
        'res.users', string="Sales Head", tracking=True,
        domain="[('share', '=', False)]",
        help="The LGD Sales Manager this salesperson reports to, as the LGD "
             "website holds it. Filled from the salesperson's Sales Team "
             "(Sales > Configuration > Sales Teams) when the salesperson is "
             "changed in Odoo.")

    @api.model
    def _lgd_resolve_salesperson(self, info, label=None):
        """(res.users, error). Exactly one of the two is set."""
        label = label or _("Salesperson")
        if not info:
            return self.env['res.users'], _(
                "The website sent no %s.") % label.lower()
        Users = self.env['res.users'].sudo().with_context(active_test=True)
        internal = [('share', '=', False)]
        email = info.get('email')
        if email:
            found = Users.search(internal + ['|', ('login', '=ilike', email),
                                             ('email', '=ilike', email)])
            if len(found) == 1:
                return found, None
            if len(found) > 1:
                return Users, _(
                    "%(label)s email %(email)s matches %(count)s Odoo "
                    "users (%(names)s).") % {
                        'label': label, 'email': email, 'count': len(found),
                        'names': ', '.join(found.mapped('name'))}
        name = info.get('name')
        if name:
            found = Users.search(internal + [('name', '=ilike', name)])
            if len(found) == 1:
                return found, None
            if len(found) > 1:
                return Users, _(
                    "%(label)s name '%(name)s' matches %(count)s Odoo "
                    "users; send the email to pick one.") % {
                        'label': label, 'name': name, 'count': len(found)}
        return Users, _(
            "No Odoo user matches the %(label)s the website sent "
            "(%(who)s).") % {
                'label': label.lower(),
                'who': ', '.join('%s: %s' % kv for kv in info.items())}

    @api.model
    def _lgd_sales_role(self, user):
        """'regional', 'head' (an LGD Sales Manager), 'user', or False."""
        if not user:
            return False
        user = user.sudo()
        if user.has_group(LGD_REGIONAL_HEAD_GROUP):
            return 'regional'
        if user.has_group(LGD_SALES_HEAD_GROUP):
            return 'head'
        return 'user'

    @api.model
    def _lgd_team_leader(self, user):
        """(leader, why). The leader of the one Sales Team `user` is in;
        empty with the reason when there is none, or more than one."""
        Users = self.env['res.users']
        teams = self.env['crm.team.member'].sudo().search(
            [('user_id', '=', user.id)]).crm_team_id.filtered('active')
        leaders = teams.user_id - user
        if len(leaders) == 1:
            return leaders, None
        if not teams:
            return Users, _(
                "%s is in no Sales Team, so Odoo cannot tell their Sales "
                "Head (Sales > Configuration > Sales Teams).") % user.name
        if not leaders:
            return Users, _(
                "%(user)s's Sales Team (%(teams)s) has no leader.") % {
                    'user': user.name,
                    'teams': ', '.join(teams.mapped('name'))}
        return Users, _(
            "%(user)s is in Sales Teams led by %(leaders)s; set the Sales "
            "Head by hand.") % {
                'user': user.name,
                'leaders': ', '.join(leaders.mapped('name'))}

    @api.model
    def _lgd_default_sales_head(self, user):
        """The Sales Head a salesperson implies: a Sales Manager heads
        themselves, a Sales user gets the Sales Head set on their user (else
        their team's leader), anyone else none."""
        role = self._lgd_sales_role(user)
        if role == 'head':
            return user
        if role == 'user':
            return user.sudo()._lgd_user_sales_head()[0]
        return self.env['res.users']

    def _lgd_sales_head_vals(self, vals):
        """`vals` with the Sales Head added, when the salesperson is changed
        in Odoo and no Sales Head was given with it. Website-driven writes
        and the order -> buyer copy (skip_salesperson_sync) set their own."""
        ctx = self.env.context
        if 'user_id' not in vals or 'lgd_sales_head_id' in vals \
                or ctx.get('lgd_from_website') or ctx.get('from_website_api') \
                or ctx.get('skip_salesperson_sync'):
            return vals
        user = self.env['res.users'].browse(vals['user_id'] or [])
        return dict(vals, lgd_sales_head_id=(
            self._lgd_default_sales_head(user).id or False))

    def _lgd_fill_missing_sales_head(self, preferred=None):
        """After create: give a record with a salesperson and no Sales Head
        the one it implies. `preferred(record)` may return a head to use
        first (an order takes its buyer's when they share the salesperson)."""
        for record in self.filtered(
                lambda r: r.user_id and not r.lgd_sales_head_id):
            head = (preferred(record) if preferred else None) \
                or self._lgd_default_sales_head(record.user_id)
            if head:
                record.sudo().with_context(
                    lgd_from_website=True, skip_salesperson_sync=True).write(
                    {'lgd_sales_head_id': head.id})

    @api.onchange('user_id')
    def _onchange_user_id_lgd_sales_head(self):
        for record in self:
            record.lgd_sales_head_id = self._lgd_default_sales_head(
                record.user_id)

    def _lgd_record_salesperson_error(self, error):
        """Store `error` (or clear it) and post it once to the chatter."""
        for record in self.sudo():
            if (record.lgd_salesperson_error or False) == (error or False):
                continue
            record.with_context(lgd_from_website=True).write(
                {'lgd_salesperson_error': error or False})
            if error and hasattr(record, 'message_post'):
                record.message_post(body=_("Salesperson sync: %s") % error)
            if error:
                _logger.warning("[SALESPERSON] %s %s: %s", record._name,
                                record.display_name, error)

    def _lgd_apply_website_salesperson(self, info, fallback=None,
                                       head_info=None, fallback_head=None):
        """Set user_id and the Sales Head from what the website sent.

        Returns the error recorded, or None. The salesperson:
          * sent and matched      -> that user, no error
          * only a Sales Head     -> the Sales Head is the salesperson (a
                                     buyer with no Sales User)
          * nothing sent          -> keep the current salesperson (or take
                                     `fallback`, the buyer's, for an order);
                                     an error only if that leaves none
          * sent but not matched  -> same fallback, and the error is always
                                     recorded, so someone checks the name
        The Sales Head: the website's when it matches (a different Sales
        Team leader in Odoo is noted, not corrected); kept when it does not
        match; when none is sent, the one the salesperson implies.
        """
        self.ensure_one()
        Users = self.env['res.users']
        notes = []
        head = Users
        if head_info:
            head, head_error = self._lgd_resolve_salesperson(
                head_info, label=_("Sales Head"))
            if head_error:
                notes.append(head_error)

        user, error = self._lgd_resolve_salesperson(info)
        if not user:
            if not info and head:
                user, error = head, None
            else:
                user = self.user_id or fallback or user
                if not info:
                    error = None if user else _(
                        "The website sent no salesperson, and none is "
                        "assigned in Odoo.")
                elif user:
                    error = _("%(error)s Kept %(user)s.") % {
                        'error': error, 'user': user.name}
        if error:
            notes.insert(0, error)

        if head:
            new_head = head
            if self._lgd_sales_role(user) == 'user':
                leader = user.sudo()._lgd_user_sales_head()[0]
                if leader and leader != head:
                    notes.append(_(
                        "The website's Sales Head %(head)s is not "
                        "%(user)s's Sales Head in Odoo (%(leader)s). Kept "
                        "the website's.") % {'head': head.name,
                                             'user': user.name,
                                             'leader': leader.name})
        elif head_info:
            new_head = self.lgd_sales_head_id or fallback_head or Users
            if new_head:
                notes[-1] = _("%(error)s Kept %(user)s.") % {
                    'error': notes[-1], 'user': new_head.name}
        elif user == self.user_id and self.lgd_sales_head_id:
            new_head = self.lgd_sales_head_id
        elif fallback_head and user == fallback:
            new_head = fallback_head
        else:
            new_head = self._lgd_default_sales_head(user)

        vals = {}
        if user and self.user_id != user:
            vals['user_id'] = user.id
        if new_head != self.lgd_sales_head_id:
            vals['lgd_sales_head_id'] = new_head.id or False
        if vals:
            self.sudo().with_context(lgd_from_website=True,
                                     skip_salesperson_sync=True).write(vals)
        error = ' '.join(notes) or None
        self._lgd_record_salesperson_error(error)
        return error

    @staticmethod
    def _lgd_salesperson_block(user):
        """{name, email, mobile, country} as the website gets a person, or
        None. Mobile: the user's contact, else their employee record.
        Country: the 2-letter ISO code of their contact's country, or ''."""
        if not user:
            return None
        user = user.sudo()
        contact = user.partner_id
        mobile = contact.mobile or contact.phone or ''
        if not mobile and 'employee_ids' in user._fields:
            employee = user.employee_ids[:1]
            mobile = employee.mobile_phone or employee.work_phone or ''
        return {
            'name': user.name or '',
            'email': user.email or user.login or '',
            'mobile': mobile,
            'country': contact.country_id.code or '',
        }

    @api.model
    def _lgd_sales_blocks(self, user, head):
        """(salesperson, salesHead, note) as the website gets them.

          * LGD Sales user        -> salesperson = user, salesHead = head
                                     (their team leader if head is empty)
          * LGD Sales Manager     -> salesperson = null, salesHead = user
          * Regional Sales Head   -> both null, and a note to reassign
          * no salesperson        -> salesperson = null, salesHead = head
        """
        role = self._lgd_sales_role(user)
        if role == 'regional':
            return None, None, _(
                "Sent without a salesperson: %s is a Regional Sales Head, "
                "which the LGD website has no role for. Assign a Sales "
                "Manager or a Sales user.") % user.name
        if role == 'head':
            return None, self._lgd_salesperson_block(user), None
        if role == 'user':
            note = None
            if not head:
                # No Sales Head stored (a buyer assigned before the field
                # existed): send the salesperson's own Sales Head, else their
                # team leader. Nothing is written; the stored value stays as it is.
                head, why = user.sudo()._lgd_user_sales_head()
                if not head:
                    note = _("Sent without a Sales Head: %s") % why
            return (self._lgd_salesperson_block(user),
                    self._lgd_salesperson_block(head), note)
        return None, self._lgd_salesperson_block(head), None


def _lgd_clear_salesperson_error_on_manual_set(records, vals):
    """A salesperson picked in Odoo answers the sync error, so drop it.
    Website-driven writes (lgd_from_website) are skipped: that path records its own result right after."""
    if vals.get('user_id') and not records.env.context.get('lgd_from_website'):
        stale = records.filtered('lgd_salesperson_error')
        if stale:
            stale.sudo().with_context(lgd_from_website=True).write(
                {'lgd_salesperson_error': False})


class ResPartner(models.Model):
    _name = 'res.partner'
    _inherit = ['res.partner', 'lgd.salesperson.mixin']

    @api.model_create_multi
    def create(self, vals_list):
        partners = super().create(vals_list)
        partners._lgd_fill_missing_sales_head()
        return partners

    def write(self, vals):
        vals = self._lgd_sales_head_vals(vals)
        res = super().write(vals)
        _lgd_clear_salesperson_error_on_manual_set(self, vals)
        return res

    def _lgd_apply_website_salesperson(self, info, fallback=None,
                                       head_info=None, fallback_head=None):
        """A buyer's salesperson or Sales Head changed by the website moves
        the buyer's open orders with it: on the website every order belongs
        to the buyer's people. Orders that are delivered, completed or
        cancelled keep theirs."""
        before = (self.user_id, self.lgd_sales_head_id)
        error = super()._lgd_apply_website_salesperson(
            info, fallback=fallback, head_info=head_info,
            fallback_head=fallback_head)
        if (self.user_id, self.lgd_sales_head_id) != before:
            self._lgd_move_open_orders()
        return error

    def _lgd_move_open_orders(self):
        self.ensure_one()
        buyer = self.sudo()
        orders = self.env['sale.order'].sudo().search([
            ('partner_id', 'child_of', buyer.commercial_partner_id.id),
            ('state', '!=', 'cancel'),
            ('sdk_augmont_status', 'not in', LGD_CLOSED_ORDER_STATUSES),
        ]).filtered(lambda o: (o.user_id, o.lgd_sales_head_id)
                    != (buyer.user_id, buyer.lgd_sales_head_id))
        if not orders:
            return
        # The website made this change: nothing goes back to it, and the
        # order -> buyer copy is skipped (the buyer already has these people).
        orders.with_context(lgd_from_website=True,
                            skip_salesperson_sync=True).write({
            'user_id': buyer.user_id.id or False,
            'lgd_sales_head_id': buyer.lgd_sales_head_id.id or False,
        })
        _logger.info("[SALESPERSON] %s: website change moved open order(s) "
                     "%s to %s / %s.", buyer.display_name,
                     ', '.join(orders.mapped('name')),
                     buyer.user_id.name or '-',
                     buyer.lgd_sales_head_id.name or '-')


class SaleOrder(models.Model):
    _name = 'sale.order'
    _inherit = ['sale.order', 'lgd.salesperson.mixin']

    @api.model_create_multi
    def create(self, vals_list):
        orders = super().create(vals_list)
        # user_id is computed from the buyer (or defaults to the creator)
        # inside create, so the Sales Head is filled afterwards: the buyer's when the order has the buyer's salesperson.
        orders._lgd_fill_missing_sales_head(
            preferred=lambda o: o.partner_id.lgd_sales_head_id
            if o.partner_id.user_id == o.user_id else None)
        return orders

    def write(self, vals):
        vals = self._lgd_sales_head_vals(vals)
        ctx = self.env.context
        from_website = ctx.get('lgd_from_website') or ctx.get('from_website_api')
        res = super().write(vals)
        _lgd_clear_salesperson_error_on_manual_set(self, vals)
        # sale_order.py copies a salesperson picked here onto the buyer; the
        # Sales Head goes with it, so the buyer's default stays a pair. The
        # buyer change is what reaches the website (buyer/create).
        if not from_website and not ctx.get('skip_salesperson_sync') and (
                vals.get('user_id') or ('lgd_sales_head_id' in vals
                                        and 'user_id' not in vals)):
            for order in self.filtered('partner_id'):
                if order.partner_id.lgd_sales_head_id != order.lgd_sales_head_id:
                    order.partner_id.with_context(
                        skip_salesperson_sync=True).write(
                        {'lgd_sales_head_id': order.lgd_sales_head_id.id})
        return res
