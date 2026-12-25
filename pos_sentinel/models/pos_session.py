# -*- coding: utf-8 -*-

import logging
from odoo import models

_logger = logging.getLogger(__name__)


class PosSession(models.Model):
    _inherit = 'pos.session'

    def write(self, vals):
        """Capture when a session opens or closes, from the till or the back office."""
        state = vals.get('state')
        event_type = {'opened': 'session_open', 'closed': 'session_close'}.get(state)
        changed = self.filtered(lambda session: session.state != state) if event_type else self.browse()
        result = super().write(vals)
        for session in changed:
            try:
                self.env['pos.audit.event'].sudo().create_event(event_type, {
                    'pos_session_id': session.id,
                    'pos_config_id': session.config_id.id,
                    'details': {
                        # It is "/" until the session has a number.
                        'session_name': session.name.strip('/'),
                        'config_name': session.config_id.name,
                        'user': self.env.user.name,
                    },
                })
            except Exception as e:
                _logger.warning("POS Sentinel: failed to log %s: %s", event_type, e)
        return result

    def try_cash_in_out(self, _type, amount, reason, partner_id, extras):
        """Capture cash_in / cash_out events with actual amount and direction."""
        result = super().try_cash_in_out(_type, amount, reason, partner_id, extras)
        event_type = 'cash_in' if _type == 'in' else 'cash_out'
        try:
            self.env['pos.audit.event'].sudo().create_event(event_type, {
                'pos_session_id': self.id,
                'pos_config_id': self.config_id.id,
                'employee_id': (extras or {}).get('employee_id'),
                'amount': abs(amount),
                'details': {
                    'type': _type,
                    'amount': amount,
                    'reason': reason or '',
                    'session_name': self.name,
                },
            })
        except Exception as e:
            _logger.warning("POS Sentinel: failed to log %s: %s", event_type, e)
        return result
