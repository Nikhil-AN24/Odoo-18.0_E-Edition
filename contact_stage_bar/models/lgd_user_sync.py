# -*- coding: utf-8 -*-
import json
import logging
import requests

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from .lgd_api_auth import lgd_api_auth_headers
from .lgd_api_log import OUT, log_api

_logger = logging.getLogger(__name__)

LGD_USER_PUSH_PATH_PARAM = 'lgd_user_push_path'
LGD_USER_PUSH_DEFAULT_PATH = '/api/v1/odoo/user/create'
LGD_USER_UPDATE_PATH_PARAM = 'lgd_user_update_path'
LGD_USER_UPDATE_DEFAULT_PATH = '/api/v1/odoo/user/update'
_LGD_USER_SYNC_FIELDS = frozenset({
    'name', 'login', 'email', 'mobile', 'phone', 'country_id', 'state_id',
    'groups_id', 'lgd_user_sales_head_id'})
_LGD_PARTNER_SYNC_FIELDS = frozenset({
    'name', 'email', 'mobile', 'phone', 'country_id'})

def _lgd_vals_touch_user_sync(vals):
    # The Access Rights tab writes roles as in_group_* / sel_groups_* keys.
    return bool(_LGD_USER_SYNC_FIELDS & set(vals)) or any(
        key.startswith(('in_group_', 'sel_groups_')) for key in vals)
_WEBSITE_USER_ID_KEYS = ('websiteUserId', 'userId', 'id', '_id')
# Unreachable / 5xx / 408 / 429 stay pending; this many tries and it stops.
LGD_USER_PUSH_MAX_ATTEMPTS = 20

#: Role code on the wire -> the LGD group it stands for. Both directions use
#: it. LGD SuperAdmin is deliberately absent: the website can never grant it, and holding it alone does not make a user sync.
LGD_ROLE_GROUPS = {
    'sales_user': 'contact_stage_bar.group_lgd_sales',
    'sales_head': 'contact_stage_bar.group_lgd_sales_manager',
    'regional_sales_head': 'contact_stage_bar.group_lgd_regional_sales_head',
    'procurement': 'contact_stage_bar.group_lgd_procurement',
    'procurement_manager': 'contact_stage_bar.group_lgd_procurement_manager',
    'logistics': 'contact_stage_bar.group_lgd_logistics',
    'shipment': 'contact_stage_bar.group_lgd_shipment',
    'accounting': 'contact_stage_bar.group_lgd_accounting',
    'hr': 'contact_stage_bar.group_lgd_hr',
    'marketing': 'contact_stage_bar.group_lgd_marketing',
    'quality': 'contact_stage_bar.group_lgd_quality',
    'inventory': 'contact_stage_bar.group_lgd_inventory',
}

# Roles that lead a Sales Team.
_LGD_HEAD_ROLES = {'sales_head', 'regional_sales_head'}

class ResUsers(models.Model):
    _inherit = 'res.users'

    lgd_website_user_id = fields.Char(
        string="Website User ID", copy=False, index=True,
        help="The LGD website's id for this user. Set when the website "
             "creates the user here, or when Odoo sends a user created here "
             "to the website.")
    lgd_website_user_sync_state = fields.Selection([
        ('pending', 'Waiting to send'),
        ('synced', 'On the website'),
        ('failed', 'Failed'),
    ], string="Website User Sync", copy=False, readonly=True,
        help="Empty for users without an LGD role, and for users that "
             "existed before the sync (send those with Action > Send to LGD "
             "website).")
    lgd_website_user_sync_error = fields.Text(
        string="Website User Sync Error", copy=False, readonly=True)
    lgd_website_user_sync_attempts = fields.Integer(copy=False, readonly=True)

    # Not lgd_sales_head_id: res.users inherits res.partner's fields, and the partner already has one (a buyer's Sales Head).
    lgd_user_sales_head_id = fields.Many2one(
        'res.users', string="Sales Head", copy=False, index=True,
        ondelete='restrict',
        domain=lambda self: [
            ('share', '=', False),
            ('groups_id', 'in', self.env.ref(
                'contact_stage_bar.group_lgd_sales_manager').ids)],
        help="The Sales Head this Sales User reports to. Required for an "
             "LGD Sales user: it is sent to the LGD website with the user, "
             "and a new user joins the Sales Team this Sales Head leads.")
    is_lgd_sales_user = fields.Boolean(compute='_compute_is_lgd_sales_user')

    _sql_constraints = [
        ('lgd_website_user_id_unique', 'unique(lgd_website_user_id)',
         "Another user already has this Website User ID."),
    ]

    # ------------------------------------------------------------------
    # Roles
    # ------------------------------------------------------------------
    def _lgd_role_codes(self):
        """The role codes this user holds, without the ones implied by a
        higher role they also hold: a Sales Manager is sent as sales_head alone, not sales_head + sales_user."""
        self.ensure_one()
        held = {}
        for code, xmlid in LGD_ROLE_GROUPS.items():
            group = self.env.ref(xmlid, raise_if_not_found=False)
            if group and group in self.sudo().groups_id:
                held[code] = group
        implied = set()
        for group in held.values():
            implied |= set((group.trans_implied_ids - group).ids)
        return [code for code, group in held.items()
                if group.id not in implied]

    def _lgd_is_syncable_user(self):
        self.ensure_one()
        return (self.active and not self.share
                and bool(self._lgd_role_codes()))

    @api.depends('groups_id')
    def _compute_is_lgd_sales_user(self):
        """A plain LGD Sales user: LGD Sales without the Sales Head role (or a role above it). Read live on the form to require a Sales Head."""
        sales = self.env.ref('contact_stage_bar.group_lgd_sales')
        head = self.env.ref('contact_stage_bar.group_lgd_sales_manager')
        for user in self:
            # Compare ids: on an unsaved form the groups are new-record
            # wrappers, which `in` on the recordset never matches.
            ids = (user.groups_id | user.groups_id.trans_implied_ids).ids
            user.is_lgd_sales_user = sales.id in ids and head.id not in ids

    @api.model
    def _get_view(self, view_id=None, view_type='form', **options):
        """Odoo draws each role as an in_group_<id> checkbox without
        on_change, so ticking one never reaches the server and nothing that
        depends on the roles (Sales Head required, the Procurement stone
        access) updates until the user is saved. Mark the LGD ones."""
        arch, view = super()._get_view(view_id, view_type, **options)
        if view_type == 'form':
            lgd_ids = {group.id for group in (
                self.env.ref(xmlid, raise_if_not_found=False)
                for xmlid in LGD_ROLE_GROUPS.values()) if group}
            for node in arch.xpath("//field[starts-with(@name, 'in_group_')]"):
                suffix = node.get('name')[len('in_group_'):]
                if suffix.isdigit() and int(suffix) in lgd_ids:
                    node.set('on_change', '1')
        return arch, view

    @api.onchange('state_id')
    def _onchange_lgd_state_id(self):
        """State comes first on the form; it fills in its country."""
        if self.state_id and self.state_id.country_id != self.country_id:
            self.country_id = self.state_id.country_id

    @api.onchange('country_id')
    def _onchange_lgd_country_id(self):
        if self.state_id and self.state_id.country_id != self.country_id:
            self.state_id = False

    def _lgd_user_sales_head(self):
        """(head, why) for a Sales User: the Sales Head set on the user, else
        the leader of their Sales Team, as before the field existed."""
        self.ensure_one()
        if self.lgd_user_sales_head_id:
            return self.lgd_user_sales_head_id, None
        return self.env['res.partner']._lgd_team_leader(self)

    def _lgd_join_user_sales_head_team(self):

        Member = self.env['crm.team.member'].sudo()
        for user in self.filtered('lgd_user_sales_head_id'):
            if Member.search_count([('user_id', '=', user.id)]):
                continue
            head = user.lgd_user_sales_head_id
            teams = self.env['crm.team'].sudo().search(
                [('user_id', '=', head.id)])
            if len(teams) != 1:
                _logger.warning(
                    "[USER SYNC] %s: Sales Head %s leads %s Sales Teams, so "
                    "the user was put in none; add them by hand.",
                    user.name, head.name, len(teams))
                continue
            Member.create({'crm_team_id': teams.id, 'user_id': user.id})

    # ------------------------------------------------------------------
    # Contact details the website needs
    # ------------------------------------------------------------------
    def _lgd_check_contact_details(self):
        """An internal user with an LGD role needs a mobile number, a country
        and, when the country has states, a state, before it is saved: Odoo
        sends the user to the website at once, and the website refuses one
        without a mobile number. Users the website itself sent are skipped; the website decides what it requires of them."""
        if self.env.context.get('lgd_from_website'):
            return
        for user in self:
            if user.share or not user._lgd_role_codes():
                continue
            contact = user.partner_id
            missing = []
            if not (contact.mobile or contact.phone):
                missing.append(_("Mobile"))
            if not contact.country_id:
                missing.append(_("Country"))
            elif contact.country_id.state_ids and not contact.state_id:
                missing.append(_("State"))
            # The website refuses a sales_user without a salesHead.
            if 'sales_user' in user._lgd_role_codes() \
                    and not user._lgd_user_sales_head()[0]:
                missing.append(_("Sales Head"))
            if missing:
                raise ValidationError(_(
                    "%(user)s has an LGD role, so %(fields)s must be filled "
                    "in: the LGD website needs them.",
                    user=user.name, fields=", ".join(missing)))

    @api.constrains('groups_id', 'partner_id', 'lgd_user_sales_head_id')
    def _check_lgd_contact_details(self):
        self._lgd_check_contact_details()

    # ------------------------------------------------------------------
    # Marking new LGD users for the push
    # ------------------------------------------------------------------
    @api.model_create_multi
    def create(self, vals_list):
        users = super().create(vals_list)
        if self.env.context.get('lgd_from_website'):
            return users
        users._lgd_join_user_sales_head_team()
        users._lgd_queue_new_lgd_users()
        return users

    def write(self, vals):
        if self.env.context.get('lgd_from_website'):
            return super().write(vals)
        # A user who had no LGD role and is given one is new to the website:
        # that is their creation there.
        before = {user.id: bool(user._lgd_role_codes()) for user in self}
        # Users the website already knows (or was sent) get an update when
        # what it holds changes; so do the Sales Users of a Sales Head whose
        # own details change, since their payload carries that Sales Head.
        snapshot = (self._lgd_sync_snapshot()
                    if _lgd_vals_touch_user_sync(vals) else {})
        res = super().write(vals)
        if 'lgd_user_sales_head_id' in vals:
            self._lgd_join_user_sales_head_team()
        self.filtered(lambda u: not before.get(u.id))._lgd_queue_new_lgd_users()
        if snapshot:
            self._lgd_queue_changed_users(snapshot)
        return res

    # ------------------------------------------------------------------
    # Noticing changes the website must get
    # ------------------------------------------------------------------
    def _lgd_sync_signature(self):
        """What the website holds for this user, as one comparable value."""
        self.ensure_one()
        payload = self._lgd_website_user_payload()
        payload.pop('odooUserId', None)
        payload.pop('websiteUserId', None)
        return json.dumps(payload, sort_keys=True, default=str)

    def _lgd_followed_users(self):
        """Users the sync already deals with: on the website, or sent (or
        tried). LGD users from before the sync join when their own details
        are edited (see _lgd_sync_snapshot) or with Send to LGD website."""
        return self.sudo().filtered(
            lambda u: not u.share and (u.lgd_website_user_id
                                       or u.lgd_website_user_sync_state))

    def _lgd_sales_dependants(self):
        """Followed Sales Users whose Sales Head is one of these users: set
        on them, or (when not set) the leader of their Sales Team."""
        if not self.ids:
            return self.browse()
        Users = self.env['res.users'].sudo().with_context(active_test=False)
        explicit = Users.search([('lgd_user_sales_head_id', 'in', self.ids)])
        in_team = self.env['crm.team.member'].sudo().search([
            ('crm_team_id.user_id', 'in', self.ids)]).user_id \
            .filtered(lambda u: not u.lgd_user_sales_head_id)
        return ((explicit | in_team) - self)._lgd_followed_users() \
            .filtered(lambda u: 'sales_user' in u._lgd_role_codes())

    def _lgd_sync_snapshot(self):
        # The users being edited are included even when the website does not
        # have them yet (LGD users from before the sync): an edit to what the
        # website holds is when such a user gets sent. Their Sales Users are only resent if already on the website.
        unlinked = self.sudo().filtered(
            lambda u: u.id and u._lgd_is_syncable_user())
        users = (self._lgd_followed_users() | self._lgd_sales_dependants()
                 | unlinked)
        return {user.id: user._lgd_sync_signature() for user in users}

    def _lgd_queue_changed_users(self, snapshot):
        users = self.env['res.users'].sudo().browse(list(snapshot)).exists()
        changed = users.filtered(
            lambda u: u._lgd_sync_signature() != snapshot[u.id])
        if not changed:
            return
        changed.with_context(lgd_from_website=True).write({
            'lgd_website_user_sync_state': 'pending',
            'lgd_website_user_sync_error': False,
            'lgd_website_user_sync_attempts': 0,
        })
        _logger.info("[USER SYNC] Queued %s changed user(s) for the "
                     "website: %s", len(changed), changed.ids)
        changed._lgd_push_user_after_commit()

    def _lgd_queue_new_lgd_users(self):
        to_send = self.filtered(
            lambda u: not u.lgd_website_user_id
            and not u.lgd_website_user_sync_state
            and u._lgd_is_syncable_user())
        if to_send:
            to_send.sudo().with_context(lgd_from_website=True).write({
                'lgd_website_user_sync_state': 'pending',
                'lgd_website_user_sync_attempts': 0,
            })
            _logger.info("[USER SYNC] Queued %s new LGD user(s) for the "
                         "website: %s", len(to_send), to_send.ids)
            to_send._lgd_push_user_after_commit()

    def _lgd_push_user_after_commit(self):
        if not self.ids:
            return
        queue = self.env.cr.postcommit.data.setdefault(
            'lgd_user_push_ids', set())
        first = not queue
        queue.update(self.ids)
        if not first:
            return
        dbname, uid = self.env.cr.dbname, self.env.uid
        context = dict(self.env.context)

        def push():
            from odoo.modules.registry import Registry
            ids = sorted(queue)
            try:
                with Registry(dbname).cursor() as cr:
                    env = api.Environment(cr, uid, context)
                    users = env['res.users'].sudo().browse(ids).exists() \
                        .filtered(lambda u: u.lgd_website_user_sync_state
                                  == 'pending')
                    users._lgd_push_user_to_website(timeout=8)
            except Exception:
                _logger.exception("[USER SYNC] Instant send of %s failed; "
                                  "the cron will retry.", ids)

        self.env.cr.postcommit.add(push)

    # ------------------------------------------------------------------
    # Odoo -> Website
    # ------------------------------------------------------------------
    @api.model
    def _lgd_website_user_url(self, op='create'):
        """The website endpoint for op 'create' or 'update', or ''."""
        Param = self.env['ir.config_parameter'].sudo()
        base = (Param.get_param('base_augmont_url') or '').rstrip('/')
        if not base:
            return ''
        if op == 'update':
            path = (Param.get_param(LGD_USER_UPDATE_PATH_PARAM)
                    or LGD_USER_UPDATE_DEFAULT_PATH).strip()
        else:
            path = (Param.get_param(LGD_USER_PUSH_PATH_PARAM)
                    or LGD_USER_PUSH_DEFAULT_PATH).strip()
        return base + '/' + path.lstrip('/')

    def _lgd_website_user_email(self):
        self.ensure_one()
        email = (self.email or '').strip()
        if not email and '@' in (self.login or ''):
            email = self.login.strip()
        return email

    def _lgd_website_user_payload(self):
        self.ensure_one()
        Partner = self.env['res.partner']
        person = Partner._lgd_salesperson_block(self) or {}
        roles = self._lgd_role_codes()
        sales_head = None
        # Only a plain Sales User reports to someone: the Sales Head set on
        # the user, else the leader of their Sales Team.
        if 'sales_user' in roles:
            head, _why = self._lgd_user_sales_head()
            sales_head = Partner._lgd_salesperson_block(head)
        return {
            'odooUserId': self.id,
            'websiteUserId': self.lgd_website_user_id or '',
            'name': self.name or '',
            'email': self._lgd_website_user_email(),
            'mobileNumber': person.get('mobile') or '',
            'countryIsoCode': person.get('country') or '',
            'roles': roles,
            'salesHead': sales_head,
        }

    @staticmethod
    def _lgd_extract_website_user_id(data):
        for scope in (data, (data or {}).get('data')
                      if isinstance(data, dict) else None):
            if not isinstance(scope, dict):
                continue
            for key in _WEBSITE_USER_ID_KEYS:
                value = scope.get(key)
                if value not in (None, '', False):
                    return str(value)
        return ''

    @staticmethod
    def _lgd_reply_code(response):
        """The 'code' a JSON reply carries, top level or under data/error."""
        try:
            data = response.json()
        except ValueError:
            return ''
        if not isinstance(data, dict):
            return ''
        for scope in (data, data.get('data'), data.get('error')):
            if isinstance(scope, dict) and scope.get('code'):
                return str(scope['code'])
        return ''

    def _lgd_push_user_to_website(self, timeout=20):
        """Send each user to the website: create when the website does not
        have them yet (no Website User ID), update when it does. Sales Heads
        go before Sales Users, so an update that changes a Sales Head reaches
        the website before the Sales Users that point to them. True when all went."""
        users = self.sudo().with_context(lgd_from_website=True)
        order = sorted(users, key=lambda u: (
            'sales_user' in u._lgd_role_codes(), u.id))
        ok = True
        for user in order:
            ok = user._lgd_push_one_user(timeout) and ok
        return ok

    def _lgd_push_one_user(self, timeout, op=None):
        self.ensure_one()
        user = self
        op = op or ('update' if user.lgd_website_user_id else 'create')
        if op == 'create' and not user._lgd_is_syncable_user():
            # Lost its LGD role (or was archived) before the website ever
            # had it: nothing to create.
            user.write({'lgd_website_user_sync_state': False,
                        'lgd_website_user_sync_error': False,
                        'lgd_website_user_sync_attempts': 0})
            return True
        if not user._lgd_website_user_email():
            user.write({'lgd_website_user_sync_error': _(
                "Waiting for an email address: the website identifies "
                "users by email.")})
            return False
        url = self._lgd_website_user_url(op)
        if not url:
            user._lgd_user_sync_fail(
                _("base_augmont_url is not set, so there is nowhere to "
                  "send the user."), permanent=False)
            return False
        payload = user._lgd_website_user_payload()
        attempt = user.lgd_website_user_sync_attempts + 1
        headers = lgd_api_auth_headers(self.env)
        log_api(OUT, "POST %s" % url, payload, headers=headers, env=self.env)
        try:
            response = requests.post(
                url, json=payload, timeout=timeout, headers=headers)
            log_api(OUT, "reply from %s" % url, None, env=self.env,
                    response=response.text, status=response.status_code)
        except requests.exceptions.RequestException as err:
            user.write({'lgd_website_user_sync_error': _(
                "Website unreachable, will retry: %s") % err})
            return False

        code = response.status_code
        if 200 <= code < 300:
            vals = {'lgd_website_user_sync_state': 'synced',
                    'lgd_website_user_sync_error': False,
                    'lgd_website_user_sync_attempts': attempt}
            if op == 'update':
                user.write(vals)
                _logger.info("[USER SYNC] %s updated on the website.",
                             user.name)
                return True
            try:
                data = response.json()
            except ValueError:
                data = {}
            website_id = self._lgd_extract_website_user_id(data)
            if website_id:
                clash = self.with_context(active_test=False).search([
                    ('lgd_website_user_id', '=', website_id),
                    ('id', '!=', user.id)], limit=1)
                if clash:
                    user._lgd_user_sync_fail(
                        _("The website answered with user id %(id)s, "
                          "which is already on %(other)s.") % {
                            'id': website_id, 'other': clash.name},
                        permanent=True, attempt=attempt)
                    return False
                vals['lgd_website_user_id'] = website_id
            else:
                _logger.warning(
                    "[USER SYNC] %s accepted by the website (HTTP %s) "
                    "but no user id came back: %s",
                    user.name, code, response.text[:500])
            user.write(vals)
            _logger.info("[USER SYNC] %s created on the website; website "
                         "id %s", user.name, website_id or '(none returned)')
            return True

        if code == 404:
            if op == 'update' \
                    and self._lgd_reply_code(response) == 'user_not_found':
                # The website lost (or never kept) the user: create it again
                # and take the id it answers with.
                _logger.info("[USER SYNC] %s: the website does not have "
                             "website user %s; creating it instead.",
                             user.name, user.lgd_website_user_id)
                user.write({'lgd_website_user_id': False})
                return user._lgd_push_one_user(timeout, op='create')
            user.write({'lgd_website_user_sync_error': _(
                "The website has no user %(op)s endpoint at %(url)s yet "
                "(HTTP 404). Waiting; it will be sent once the endpoint "
                "exists.") % {'op': op, 'url': url}})
            return False
        transient = code >= 500 or code in (408, 429)
        user._lgd_user_sync_fail(
            _("Website refused the user %(op)s with HTTP %(code)s: "
              "%(body)s") % {'op': op, 'code': code,
                             'body': response.text[:1000]},
            permanent=not transient, attempt=attempt)
        return False

    def _lgd_user_sync_fail(self, message, permanent, attempt=None):
        self.ensure_one()
        attempt = attempt or self.lgd_website_user_sync_attempts
        give_up = permanent or attempt >= LGD_USER_PUSH_MAX_ATTEMPTS
        self.sudo().with_context(lgd_from_website=True).write({
            'lgd_website_user_sync_state': 'failed' if give_up else 'pending',
            'lgd_website_user_sync_error': message,
            'lgd_website_user_sync_attempts': attempt,
        })
        _logger.warning("[USER SYNC] %s: %s%s", self.name, message,
                        '' if not give_up else ' (stopped retrying)')

    def action_lgd_send_user_to_website(self):
        """Send (or resend) users to the website: create the ones it does
        not have, update the ones it has. Also how users that existed before
        the sync are sent, one batch at a time from the list."""
        users = self.filtered(lambda u: not u.share and (
            u.lgd_website_user_id or u._lgd_is_syncable_user()))
        users.sudo().with_context(lgd_from_website=True).write({
            'lgd_website_user_sync_state': 'pending',
            'lgd_website_user_sync_error': False,
            'lgd_website_user_sync_attempts': 0,
        })
        users._lgd_push_user_to_website()
        return True

    @api.model
    def _cron_lgd_push_users(self, limit=50):
        pending = self.sudo().search(
            [('lgd_website_user_sync_state', '=', 'pending')],
            order='id asc', limit=limit)
        if pending:
            _logger.info("[USER SYNC] Sending %s pending user(s).",
                         len(pending))
            pending._lgd_push_user_to_website()

    # ------------------------------------------------------------------
    # Website -> Odoo
    # ------------------------------------------------------------------
    @api.model
    def _lgd_create_from_website(self, data, company):
        """Create the Odoo user the website made, once. Returns
        (http_status, body). A user that already exists, by website id or
        by email, is linked and reported, never changed."""
        Users = self.sudo().with_context(active_test=False)
        website_id = str(data.get('websiteUserId') or '').strip()
        email = (data.get('email') or '').strip()
        name = (data.get('name') or ' '.join(filter(None, [
            (data.get('firstName') or '').strip(),
            (data.get('lastName') or '').strip()]))).strip()
        roles = data.get('roles')
        if isinstance(roles, str):
            roles = [roles]

        missing = [k for k, v in (('websiteUserId', website_id),
                                  ('email', email), ('name', name),
                                  ('roles', roles)) if not v]
        if missing:
            return 400, {'status': 'error', 'code': 'missing_fields',
                         'message': "Required: %s." % ', '.join(missing),
                         'fields': missing}
        if not isinstance(roles, list) \
                or not all(isinstance(r, str) for r in roles):
            return 400, {'status': 'error', 'code': 'invalid_roles',
                         'message': "roles must be a list of role codes.",
                         'allowedRoles': sorted(LGD_ROLE_GROUPS)}
        roles = [r.strip().lower() for r in roles if r.strip()]
        # A role code Odoo has no group for (a website-only role, or one the
        # website adds before Odoo does) does not refuse the user: they are
        # created as a basic internal user, and an admin adds Odoo roles.
        unknown_roles = [r for r in roles if r not in LGD_ROLE_GROUPS]
        roles = [r for r in roles if r in LGD_ROLE_GROUPS]

        existing = Users.search([('lgd_website_user_id', '=', website_id)],
                                limit=1)
        if not existing:
            existing = Users.search(['|', ('login', '=ilike', email),
                                     ('email', '=ilike', email)], limit=2)
            if len(existing) > 1:
                return 409, {'status': 'error', 'code': 'email_ambiguous',
                             'message': "Email %s matches %s Odoo users."
                             % (email, len(existing)),
                             'odooUserIds': existing.ids}
            if existing.share:
                return 409, {'status': 'error', 'code': 'email_is_portal_user',
                             'message': "Email %s belongs to a portal or "
                             "public login in Odoo, not an employee." % email,
                             'odooUserId': existing.id}
            if existing.lgd_website_user_id \
                    and existing.lgd_website_user_id != website_id:
                return 409, {'status': 'error', 'code': 'email_conflict',
                             'message': "Email %s already belongs to Odoo user "
                             "%s, linked to website user %s." % (
                                 email, existing.id,
                                 existing.lgd_website_user_id),
                             'odooUserId': existing.id,
                             'existingWebsiteUserId':
                                 existing.lgd_website_user_id}
            if existing:
                existing.with_context(lgd_from_website=True).write({
                    'lgd_website_user_id': website_id,
                    'lgd_website_user_sync_state': 'synced',
                    'lgd_website_user_sync_error': False,
                })
        if existing:
            _logger.info("[USER API] %s already exists as Odoo user %s; "
                         "linked, nothing changed.", email, existing.id)
            return 200, dict(existing._lgd_website_user_reply(),
                             status='exists')

        groups = self.env.ref('base.group_user')
        for code in roles:
            groups |= self.env.ref(LGD_ROLE_GROUPS[code])
        country = self.env['res.country'].search(
            [('code', '=ilike', (data.get('countryIsoCode') or '').strip())],
            limit=1) if (data.get('countryIsoCode') or '').strip() else False
        vals = {
            'name': name,
            'login': email,
            'email': email,
            'mobile': (data.get('mobileNumber') or '').strip() or False,
            'groups_id': [(6, 0, groups.ids)],
            'company_id': company.id,
            'company_ids': [(6, 0, company.ids)],
            'lgd_website_user_id': website_id,
            'lgd_website_user_sync_state': 'synced',
        }
        if country:
            vals['country_id'] = country.id
        user = self.sudo().with_context(lgd_from_website=True).create(vals)
        _logger.info("[USER API] created Odoo user %s (%s) for website user "
                     "%s with roles %s", user.id, email, website_id, roles)
        if unknown_roles:
            _logger.warning(
                "[USER API] Odoo user %s (%s): role(s) %s have no Odoo "
                "group; created with %s. Add Odoo roles by hand.", user.id,
                email, ', '.join(unknown_roles),
                ', '.join(roles) if roles else "basic internal access only")

        sales_head_error = None
        if 'sales_user' in roles and not _LGD_HEAD_ROLES & set(roles):
            sales_head_error = user._lgd_join_sales_head_team(data)
        elif _LGD_HEAD_ROLES & set(roles):
            user._lgd_ensure_own_sales_team()
        return 201, dict(user._lgd_website_user_reply(), status='created',
                         salesHeadError=sales_head_error,
                         unknownRoles=unknown_roles)

    @api.model
    def _lgd_update_from_website(self, data):
        """Apply a website user's current details to its Odoo user. Returns
        (http_status, body). Only the user's LGD roles are replaced; other
        Odoo access is left alone. Saved with lgd_from_website, so nothing is sent back to the website."""
        Users = self.sudo().with_context(active_test=False)
        website_id = str(data.get('websiteUserId') or '').strip()
        email = (data.get('email') or '').strip()
        name = (data.get('name') or ' '.join(filter(None, [
            (data.get('firstName') or '').strip(),
            (data.get('lastName') or '').strip()]))).strip()
        mobile = str(data.get('mobileNumber') or '').strip()
        country_code = str(data.get('countryIsoCode') or '').strip()
        roles = data.get('roles')
        if isinstance(roles, str):
            roles = [roles]

        missing = [k for k, v in (('websiteUserId', website_id),
                                  ('name', name), ('email', email),
                                  ('mobileNumber', mobile),
                                  ('countryIsoCode', country_code),
                                  ('roles', roles)) if not v]
        if missing:
            return 400, {'status': 'error', 'code': 'missing_fields',
                         'message': "Required: %s." % ', '.join(missing),
                         'fields': missing}
        if not isinstance(roles, list) \
                or not all(isinstance(r, str) for r in roles):
            return 400, {'status': 'error', 'code': 'invalid_roles',
                         'message': "roles must be a list of role codes.",
                         'allowedRoles': sorted(LGD_ROLE_GROUPS)}
        roles = [r.strip().lower() for r in roles if r.strip()]
        unknown_roles = [r for r in roles if r not in LGD_ROLE_GROUPS]
        roles = [r for r in roles if r in LGD_ROLE_GROUPS]

        user = Users.search([('lgd_website_user_id', '=', website_id)],
                            limit=1)
        if not user:
            try:
                odoo_id = int(data.get('odooUserId') or 0)
            except (TypeError, ValueError):
                odoo_id = 0
            user = Users.browse(odoo_id).exists() if odoo_id else Users
            if not user:
                # Users the website knows but Odoo never linked (made in Odoo before the sync, or created here as a salesHead).
                by_email = Users.search([
                    ('share', '=', False),
                    ('lgd_website_user_id', 'in', [False, '']),
                    '|', ('login', '=ilike', email),
                    ('email', '=ilike', email)], limit=2)
                if len(by_email) == 1:
                    user = by_email
            if user and user.lgd_website_user_id \
                    and user.lgd_website_user_id != website_id:
                return 409, {'status': 'error', 'code': 'website_id_conflict',
                             'message': "Odoo user %s is linked to website "
                             "user %s, not %s." % (
                                 user.id, user.lgd_website_user_id,
                                 website_id),
                             'odooUserId': user.id}
        if not user or user.share:
            return 404, {'status': 'error', 'code': 'user_not_found',
                         'message': "No Odoo user has websiteUserId %s%s. "
                         "Use /api/lgd/user/create." % (
                             website_id, data.get('odooUserId') and
                             " or odooUserId %s" % data.get('odooUserId')
                             or '')}

        clash = Users.search(['&', ('id', '!=', user.id), '|',
                              ('login', '=ilike', email),
                              ('email', '=ilike', email)], limit=1)
        if clash:
            return 409, {'status': 'error', 'code': 'email_conflict',
                         'message': "Email %s already belongs to Odoo user "
                         "%s." % (email, clash.id),
                         'odooUserId': clash.id}
        country = self.env['res.country'].search(
            [('code', '=ilike', country_code)], limit=1)
        if not country:
            return 422, {'status': 'error', 'code': 'validation_error',
                         'message': "Unknown countryIsoCode %s." % country_code}

        # Replace the LGD roles only: drop every LGD role group (implied ones
        # included, or a former Sales Head would keep LGD Sales), then add
        # the roles sent, which bring back what they imply.
        lgd_groups = self.env['res.groups'].browse([
            g.id for g in (self.env.ref(x, raise_if_not_found=False)
                           for x in LGD_ROLE_GROUPS.values()) if g])
        group_cmds = [(3, g.id) for g in lgd_groups] + [
            (4, self.env.ref(LGD_ROLE_GROUPS[code]).id) for code in roles]
        vals = {
            'name': name,
            'login': email,
            'email': email,
            'mobile': mobile,
            'country_id': country.id,
            'groups_id': group_cmds,
            'lgd_website_user_id': website_id,
            'lgd_website_user_sync_state': 'synced',
            'lgd_website_user_sync_error': False,
        }
        if user.state_id and user.state_id.country_id != country:
            vals['state_id'] = False
        user = user.with_context(lgd_from_website=True)
        user.write(vals)

        sales_head_error = None
        role_codes = set(user._lgd_role_codes())
        if 'sales_user' in role_codes:
            sales_head_error = user._lgd_set_sales_head_from_website(data)
        else:
            # No longer a Sales User (e.g. made a Sales Head): no Sales Head
            # of their own, and out of the team of the one they reported to.
            if user.lgd_user_sales_head_id:
                user.write({'lgd_user_sales_head_id': False})
            user._lgd_leave_sales_head_teams()
            if role_codes & _LGD_HEAD_ROLES:
                user._lgd_ensure_own_sales_team()
        _logger.info("[USER API] updated Odoo user %s (%s) from website user "
                     "%s; roles %s", user.id, email, website_id, roles)
        if unknown_roles:
            _logger.warning(
                "[USER API] Odoo user %s (%s): role(s) %s have no Odoo group "
                "and were ignored.", user.id, email, ', '.join(unknown_roles))
        return 200, dict(user._lgd_website_user_reply(), status='updated',
                         salesHeadError=sales_head_error,
                         unknownRoles=unknown_roles)

    def _lgd_sales_head_from_website(self, data):
        """(head, error) for the salesHead in a website payload about this
        Sales User; both empty when none was sent. A Sales Head Odoo does not
        have yet is created from what the website sent (LGD Sales Manager
        role, this user's company), since the website already has them.
        Saved with lgd_from_website, so nothing is sent back."""
        self.ensure_one()
        from .lgd_salesperson_sync import lgd_salesperson_info
        from .lgd_phone_rule import lgd_phone_is_valid
        info = lgd_salesperson_info(data, 'salesHead')
        if not info:
            return self.browse(), None
        raw = data.get('salesHead')
        raw = raw if isinstance(raw, dict) else {}
        Users = self.env['res.users'].sudo().with_context(active_test=False)
        head_website_id = str(raw.get('websiteUserId') or '').strip()
        if head_website_id:
            head = Users.search([('lgd_website_user_id', '=', head_website_id),
                                 ('share', '=', False)], limit=1)
            if head:
                return head, None
        head, error = self.env['res.partner']._lgd_resolve_salesperson(
            info, _("Sales Head"))
        if head:
            return head, None
        email = info.get('email')
        if not email:
            # A name alone is not enough to make a login.
            return head, error
        taken = Users.search(['|', ('login', '=ilike', email),
                              ('email', '=ilike', email)])
        if taken:
            return self.browse(), _(
                "Sales Head email %(email)s belongs to Odoo user(s) "
                "%(users)s that are archived, portal or duplicated; fix "
                "them in Odoo first.") % {
                    'email': email,
                    'users': ', '.join('%s (%s)' % (u.name, u.id)
                                       for u in taken)}

        group_ids = [self.env.ref('base.group_user').id,
                     self.env.ref(LGD_ROLE_GROUPS['sales_head']).id]
        mobile = str(raw.get('mobileNumber') or raw.get('mobile') or '').strip()
        country_code = str(raw.get('countryIsoCode') or raw.get('country')
                           or '').strip()
        country = self.env['res.country'].search(
            [('code', '=ilike', country_code)], limit=1) \
            if country_code else self.env['res.country']
        company = self.company_id or self.env.company
        vals = {
            'name': info.get('name') or email,
            'login': email,
            'email': email,
            'groups_id': [(6, 0, group_ids)],
            'company_id': company.id,
            'company_ids': [(6, 0, company.ids)],
        }
        if mobile and lgd_phone_is_valid(mobile):
            vals['mobile'] = mobile
        if country:
            vals['country_id'] = country.id
        if head_website_id:
            vals.update(lgd_website_user_id=head_website_id,
                        lgd_website_user_sync_state='synced')
        head = Users.with_context(lgd_from_website=True).create(vals)
        _logger.info(
            "[USER API] Sales Head %s (%s) was not in Odoo; created as user "
            "%s for Sales User %s.", head.name, email, head.id, self.id)
        head._lgd_ensure_own_sales_team()
        return head, None

    def _lgd_set_sales_head_from_website(self, data):
        """Set the Sales Head the website sent on an existing Sales User.
        Returns why it was left unchanged, or None. Joins the Sales Head's
        team only when the user is in no team yet."""
        self.ensure_one()
        head, error = self._lgd_sales_head_from_website(data)
        if error:
            return error
        if not head:
            return _("No salesHead was sent; the Sales Head was left as it "
                     "was.")
        if head != self.lgd_user_sales_head_id:
            self.write({'lgd_user_sales_head_id': head.id})
        self._lgd_move_to_sales_head_team(head)
        return None

    def _lgd_leave_sales_head_teams(self, keep=None):
        """Archive this user's memberships of teams led by a Sales Head or
        Regional Sales Head (other than `keep`), as Odoo does when a member
        is removed. Teams with no leader, or another kind of leader, are left alone. Returns the memberships archived."""
        self.ensure_one()
        keep = keep or self.env['crm.team']
        leave = self.env['crm.team.member'].sudo().search([
            ('user_id', '=', self.id)]).filtered(
            lambda m: m.crm_team_id not in keep
            and m.crm_team_id.user_id and m.crm_team_id.user_id != self
            and _LGD_HEAD_ROLES & set(m.crm_team_id.user_id._lgd_role_codes()))
        if leave:
            leave.write({'active': False})
            _logger.info("[USER API] %s left Sales Team(s) %s.", self.name,
                         ', '.join(leave.crm_team_id.mapped('name')))
        return leave

    def _lgd_ensure_own_sales_team(self):
        self.ensure_one()
        Team = self.env['crm.team'].sudo().with_context(active_test=False)
        if Team.search_count([('user_id', '=', self.id)]):
            return Team.browse()
        team = Team.create({'name': "LGD – %s" % self.name,
                            'user_id': self.id})
        _logger.info("[USER API] Sales Team %s (%s) created for Sales Head "
                     "%s.", team.id, team.name, self.name)
        return team

    def _lgd_move_to_sales_head_team(self, head):
        """Make this Sales User a member of the one Sales Team `head` leads,
        leaving teams led by other Sales Heads (archived, as Odoo does when
        a member is removed). Teams with no leader, or a leader who is not a
        Sales Head, are left alone."""
        self.ensure_one()
        Team = self.env['crm.team'].sudo()
        Member = self.env['crm.team.member'].sudo().with_context(
            active_test=False)
        teams = Team.search([('user_id', '=', head.id)])
        if len(teams) != 1:
            _logger.warning(
                "[USER API] %s: Sales Head %s leads %s Sales Teams, so the "
                "user's team was not changed; set it by hand.",
                self.name, head.name, len(teams))
            return
        stay = Member.search([('user_id', '=', self.id),
                              ('crm_team_id', '=', teams.id)])
        joined = not stay.filtered('active')
        leave = self._lgd_leave_sales_head_teams(keep=teams)
        if joined and stay:
            stay[:1].write({'active': True})
        elif joined:
            Member.create({'crm_team_id': teams.id, 'user_id': self.id})
        if leave or joined:
            _logger.info(
                "[USER API] %s moved to Sales Team %s (Sales Head %s)%s.",
                self.name, teams.name, head.name,
                leave and ", leaving %s" % ', '.join(
                    leave.crm_team_id.mapped('name')) or '')

    def _lgd_join_sales_head_team(self, data):
        """Put a new Sales User in the Sales Team their Sales Head leads, so
        Odoo derives the same Sales Head for their buyers. Returns why not, or None."""
        self.ensure_one()
        head, error = self._lgd_sales_head_from_website(data)
        if error:
            return error
        if not head:
            return _("No salesHead was sent, so the user is in no Sales Team; "
                     "add them in Sales > Configuration > Sales Teams.")
        self.sudo().with_context(lgd_from_website=True).write(
            {'lgd_user_sales_head_id': head.id})
        teams = self.env['crm.team'].sudo().search(
            [('user_id', '=', head.id)])
        if len(teams) != 1:
            return _("%(head)s leads %(count)s Sales Teams, so the user was "
                     "put in none; add them by hand.") % {
                         'head': head.name, 'count': len(teams)}
        self.env['crm.team.member'].sudo().create({
            'crm_team_id': teams.id, 'user_id': self.id})
        return None

    def _lgd_website_user_reply(self):
        self.ensure_one()
        return {
            'odooUserId': self.id,
            'websiteUserId': self.lgd_website_user_id or '',
            'login': self.login,
            'email': self._lgd_website_user_email(),
            'active': self.active,
            'roles': self._lgd_role_codes(),
        }

class ResPartner(models.Model):
    _inherit = 'res.partner'

    def write(self, vals):
        # A user's name, email, mobile or country edited on their contact
        # (not the user form) must reach the website too.
        if self.env.context.get('lgd_from_website') \
                or not _LGD_PARTNER_SYNC_FIELDS & set(vals):
            return super().write(vals)
        users = self.sudo().with_context(active_test=False).user_ids
        snapshot = users._lgd_sync_snapshot() if users else {}
        res = super().write(vals)
        if snapshot:
            users._lgd_queue_changed_users(snapshot)
        return res

    # The same details edited later, on the user form or the user's contact:
    # they cannot be cleared while the user holds an LGD role.
    @api.constrains('mobile', 'phone', 'country_id', 'state_id')
    def _check_lgd_user_contact_details(self):
        self.with_context(active_test=False).user_ids \
            ._lgd_check_contact_details()
