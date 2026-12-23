# -*- coding: utf-8 -*-
import re
from odoo import _, api, models
from odoo.exceptions import ValidationError

_LGD_PHONE_FIELDS = ('phone', 'mobile')
# Ignored when counting digits: spaces, +, dashes and brackets.
_LGD_PHONE_IGNORE_RE = re.compile(r'[\s+\-()]')
# 10 digits, with or without the country code: 91 (India) or 1 (US).
_LGD_PHONE_RE = re.compile(r'^(?:91|1)?\d{10}$')
# Any other country, only when typed with a +: lengths differ by country, so
# 8 to 15 digits (the international maximum) including the country code.
_LGD_PHONE_INTL_RE = re.compile(r'^(?!91|1)\d{8,15}$')

def lgd_phone_is_valid(value):
    """True when the number has 10 digits, or is an international number
    starting with + (or is empty). Only the check ignores the formatting: the number itself is kept as typed."""
    if not value:
        return True
    text = str(value).strip()
    digits = _LGD_PHONE_IGNORE_RE.sub('', text)
    return bool(_LGD_PHONE_RE.match(digits)
                or (text.startswith('+') and _LGD_PHONE_INTL_RE.match(digits)))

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
                        "%(field)s of %(name)s must have exactly 10 digits, "
                        "or start with + and the country code "
                        "(spaces, dashes and brackets are ignored). Got \"%(value)s\".",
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
