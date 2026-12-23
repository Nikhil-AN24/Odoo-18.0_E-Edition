import logging

from odoo import _, api, models
from odoo.addons.auth_signup.models.res_partner import SignupError

_logger = logging.getLogger(__name__)


class ResUsers(models.Model):
    _inherit = 'res.users'

    @api.model
    def _get_signup_invitation_scope(self):
        """Never offer public sign-up.

        Odoo reads this to decide whether to show the "Don't have an
        account?" link and whether /web/signup is served at all: with 'b2b'
        the link is hidden and /web/signup without a token answers 404.
        """
        return 'b2b'

    @api.model
    def _signup_create_user(self, values):
        """Refuse every sign-up that does not come from an invitation.

        An invited sign-up (token from "Grant portal access" or a user
        invitation) carries the invited partner in ``values``; anything else
        is a public sign-up. This check does not depend on the "Customer
        Account" setting, so switching it back to "Free sign up" from the
        Settings screen does not reopen sign-up.
        """
        if 'partner_id' not in values:
            _logger.warning(
                "Blocked uninvited sign-up attempt for login %r",
                values.get('login'))
            raise SignupError(_('Signup is not allowed for uninvited users'))
        return super()._signup_create_user(values)

    @api.model
    def _augmont_enforce_invitation_only(self):
        """Put the "Customer Account" setting back to "On invitation".

        Called from data/enforce_invitation_only.xml on every install and
        upgrade, so the Settings screen shows what the code enforces. When
        Website is installed each website has its own copy of the setting,
        and that copy takes precedence over the global one.
        """
        ICP = self.env['ir.config_parameter'].sudo()
        if ICP.get_param('auth_signup.invitation_scope') != 'b2b':
            ICP.set_param('auth_signup.invitation_scope', 'b2b')
            _logger.info(
                "Customer Account set to 'On invitation' "
                "(auth_signup.invitation_scope = b2b)")

        if 'website' in self.env and \
                'auth_signup_uninvited' in self.env['website']._fields:
            websites = self.env['website'].sudo().search(
                [('auth_signup_uninvited', '!=', 'b2b')])
            if websites:
                websites.write({'auth_signup_uninvited': 'b2b'})
                _logger.info(
                    "Customer Account set to 'On invitation' on website(s): %s",
                    ", ".join(websites.mapped('name')))
