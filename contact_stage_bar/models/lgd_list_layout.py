from odoo import api, fields, models
_MAX_KEY_LEN = 200
_MAX_COLUMNS = 300
_MAX_NAME_LEN = 100


class LgdListLayout(models.Model):
    """One user's column layout for one embedded list (e.g. Order Lines).

    Odoo keeps its column show/hide choices in the browser's local storage,
    so they are lost when browser data is cleared and are shared by everyone
    who uses the same browser. This stores them per user in the database,
    together with the column order the user dragged them into.
    """
    _name = 'lgd.list.layout'
    _description = 'LGD per-user list column layout'
    _rec_name = 'view_key'

    user_id = fields.Many2one(
        'res.users', required=True, index=True, ondelete='cascade',
        default=lambda self: self.env.user)
    view_key = fields.Char(
        required=True,
        help="Identifies the list: model, view mode, view id and field.")
    optional_columns = fields.Json(
        help="Optional column name -> shown (true) or hidden (false).")
    column_order = fields.Json(
        help="Column names in the order the user arranged them.")

    _sql_constraints = [
        ('lgd_list_layout_user_key_uniq', 'unique(user_id, view_key)',
         'Each user has one layout per list.'),
    ]

    @api.model
    def _lgd_find(self, view_key):
        if not isinstance(view_key, str) or not view_key \
                or len(view_key) > _MAX_KEY_LEN:
            return None
        return self.search([
            ('user_id', '=', self.env.uid),
            ('view_key', '=', view_key),
        ], limit=1)

    @api.model
    def get_layout(self, view_key):
        """The current user's layout for this list, or False if none."""
        layout = self._lgd_find(view_key)
        if not layout:
            return False
        return {
            'optional_columns': layout.optional_columns or None,
            'column_order': layout.column_order or [],
        }

    @api.model
    def save_layout(self, view_key, optional_columns=None, column_order=None):
        """Create or update the current user's layout for this list."""
        if self._lgd_find(view_key) is None:
            return False
        vals = {}
        if optional_columns is not None:
            if not isinstance(optional_columns, dict):
                return False
            vals['optional_columns'] = {
                str(name)[:_MAX_NAME_LEN]: bool(shown)
                for name, shown in list(optional_columns.items())[:_MAX_COLUMNS]
            }
        if column_order is not None:
            if not isinstance(column_order, list):
                return False
            vals['column_order'] = [
                str(name)[:_MAX_NAME_LEN]
                for name in column_order[:_MAX_COLUMNS]
            ]
        if not vals:
            return True
        layout = self._lgd_find(view_key)
        if layout:
            layout.write(vals)
        else:
            self.create(dict(vals, view_key=view_key, user_id=self.env.uid))
        return True

    @api.model
    def reset_layout(self, view_key):
        """Forget the current user's layout: the list goes back to default."""
        layout = self._lgd_find(view_key)
        if layout:
            layout.unlink()
        return True
