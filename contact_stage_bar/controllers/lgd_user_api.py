# -*- coding: utf-8 -*-
import json
import logging

from odoo import http
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.http import request, Response

from .lgd_api_auth import lgd_check_api_token
from .website_api_route import PartnerSyncController
from ..models.lgd_api_log import IN, log_api

_logger = logging.getLogger(__name__)
LGD_USER_API_REQUIRE_TOKEN_PARAM = 'lgd.user_api_require_token'


def _reply(body, status=200):
    _logger.info("[USER API] -> HTTP %s %s", status,
                 json.dumps(body, default=str)[:1000])
    return Response(json.dumps(body, default=str),
                    content_type='application/json', status=status)


class LgdUserApi(http.Controller):

    @http.route('/api/lgd/user/create', type='http', auth='public',
                methods=['POST'], csrf=False, save_session=False)
    def lgd_user_create(self, **_kw):
        # Users made by the website belong to the same company as its orders.
        return self._lgd_user_call(
            '/api/lgd/user/create', 'creating',
            lambda Users, data: Users._lgd_create_from_website(
                data, PartnerSyncController()._website_order_company()))

    @http.route('/api/lgd/user/update', type='http', auth='public',
                methods=['POST'], csrf=False, save_session=False)
    def lgd_user_update(self, **_kw):
        return self._lgd_user_call(
            '/api/lgd/user/update', 'updating',
            lambda Users, data: Users._lgd_update_from_website(data))

    def _lgd_user_call(self, path, doing, handler):
        log_api(IN, "POST %s" % path,
                request.httprequest.get_data(as_text=True),
                headers=dict(request.httprequest.headers), env=request.env)
        require = (request.env['ir.config_parameter'].sudo().get_param(
            LGD_USER_API_REQUIRE_TOKEN_PARAM) or '').strip().lower()
        if require in ('1', 'true', 'yes'):
            denied = lgd_check_api_token(request)
            if denied:
                return denied
        else:
            _logger.info("[USER API] token check off (%s not set); "
                         "accepting the call without one.",
                         LGD_USER_API_REQUIRE_TOKEN_PARAM)

        try:
            data = json.loads(request.httprequest.get_data(as_text=True) or '{}')
        except ValueError:
            return _reply({'status': 'error', 'code': 'invalid_json',
                           'message': "Body is not valid JSON."}, 400)
        if isinstance(data, dict) and isinstance(data.get('user'), dict):
            data = data['user']
        if not isinstance(data, dict):
            return _reply({'status': 'error', 'code': 'invalid_body',
                           'message': "Body must be a JSON object."}, 400)

        try:
            with request.env.cr.savepoint():
                status, body = handler(request.env['res.users'].sudo(), data)
        except (UserError, ValidationError, AccessError) as err:
            _logger.warning("[USER API] refused %s: %s",
                            data.get('email'), err)
            return _reply({'status': 'error', 'code': 'validation_error',
                           'message': str(err)}, 422)
        except Exception:
            _logger.exception("[USER API] failed for %s", data.get('email'))
            return _reply({'status': 'error', 'code': 'server_error',
                           'message': "Internal error while %s the user."
                                      % doing}, 500)
        return _reply(body, status)