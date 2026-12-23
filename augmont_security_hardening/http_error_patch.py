"""Remove the Python traceback from error responses sent to outsiders.

Odoo 18 puts the full traceback (``traceback.format_exc()``) into the
``debug`` field of every serialized error (``odoo/http.py``,
``serialize_exception``), whoever the caller is. A failed login on
/web/session/authenticate therefore shows install paths, module names and
line numbers to anonymous visitors.

This wraps ``odoo.http.serialize_exception`` so the ``debug`` field is
emptied unless the caller is a logged-in internal user. Internal users keep
the traceback for the "See details" box of error dialogs. The key is kept
(as an empty string) because the web client reads it.

Every caller looks the function up as ``http.serialize_exception`` /
module global at call time (JsonRPCDispatcher.handle_error, the export,
report and stock controllers), so replacing the module attribute covers them
all. The patch is applied when this addon is imported, which happens when
the registry of a database that has it installed is loaded.
"""
import logging
from odoo import http
_logger = logging.getLogger(__name__)

def _caller_is_internal_user():
    request = http.request
    if not request:
        # No HTTP request (cron, shell, tests): nothing is sent to a browser.
        return True
    try:
        if not request.db or not request.session.uid:
            return False
        return request.env.user._is_internal()
    except Exception:
        # Error handling must never fail; when in doubt, hide the traceback.
        return False


def _patch_serialize_exception():
    original = http.serialize_exception
    if getattr(original, '_augmont_hides_traceback', False):
        return 

    def serialize_exception(exception):
        data = original(exception)
        if not _caller_is_internal_user():
            data['debug'] = ''
        return data

    serialize_exception._augmont_hides_traceback = True
    http.serialize_exception = serialize_exception
    _logger.info("Tracebacks hidden from error responses for callers who "
                 "are not logged-in internal users")

_patch_serialize_exception()