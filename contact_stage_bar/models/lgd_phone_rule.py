# -*- coding: utf-8 -*-
import re
from odoo import _, api, models
from odoo.exceptions import ValidationError

_LGD_PHONE_FIELDS = ('phone', 'mobile')
_LGD_PHONE_RE = re.compile(r'^\d{10}$')

def lgd_phone_is_valid(value):
    """True when the number passes the rule (or is empty)."""
    return not value or bool(_LGD_PHONE_RE.match(str(value)))

class ResPartner(models.Model):
    _inherit = 'res.partner'

    def _lgd_phone_rule_applies(self):
        """Buyers and the contacts of internal users."""
        self.ensure_one()
        if self.partner_kind == 'buyer':
            return True
        users = self.with_context(active_test=False).user_ids
        return any(not user.share for user in users)

    def _lgd_check_phone_digits(self):
        for partner in self:
            if not partner._lgd_phone_rule_applies():
                continue
            for fname in _LGD_PHONE_FIELDS:
                value = partner[fname]
                if not lgd_phone_is_valid(value):
                    raise ValidationError(_(
                        "%(field)s of %(name)s must be exactly 10 digits "
                        "(no +91, spaces or dashes). Got \"%(value)s\".",
                        field=partner._fields[fname].string,
                        name=partner.display_name or _("this contact"),
                        value=value))

    @api.constrains('phone', 'mobile', 'partner_kind')
    def _check_lgd_phone_digits(self):
        self._lgd_check_phone_digits()

    @api.onchange('phone', 'country_id', 'company_id')
    def _onchange_phone_validation(self):
        if self._lgd_phone_rule_applies():
            return
        return super()._onchange_phone_validation()

    @api.onchange('mobile', 'country_id', 'company_id')
    def _onchange_mobile_validation(self):
        if self._lgd_phone_rule_applies():
            return
        return super()._onchange_mobile_validation()


class ResUsers(models.Model):
    _inherit = 'res.users'

    # A new user's contact is created before the user exists, so the
    # contact's own check cannot tell it belongs to an internal user yet.
    @api.constrains('partner_id')
    def _check_lgd_phone_digits(self):
        self.partner_id._lgd_check_phone_digits()
