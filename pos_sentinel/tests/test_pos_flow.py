# -*- coding: utf-8 -*-

from unittest.mock import patch

import odoo
from odoo.addons.point_of_sale.tests.common import TestPoSCommon


@odoo.tests.tagged('post_install', '-at_install')
class TestPosFlow(TestPoSCommon):
    """Sales, refunds and deletions as the point of sale really does them."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Event = cls.env['pos.audit.event'].sudo()
        cls.ICP = cls.env['ir.config_parameter'].sudo()
        cls.ICP.set_param('pos_sentinel.after_hours_enabled', 'False')

    def setUp(self):
        super().setUp()
        self.config = self.basic_config
        self.fair = self.create_product('Fair price', self.categ_basic, 100, 60)
        self.below_cost = self.create_product('Below cost', self.categ_basic, 30, 40)
        self.last = self.Event.search([], order='id desc', limit=1).id or 0

    def _sync(self, *orders):
        return self.env['pos.order'].sync_from_ui(list(orders))

    def _draft(self, lines):
        """An order the till saved without paying it, such as an open table."""
        data = self.create_ui_order_data(lines)
        data.update(state='draft', payment_ids=[], amount_paid=0, amount_return=0)
        return data

    def _margin_events(self):
        return self.Event.search([
            ('id', '>', self.last), ('event_type', 'in', ('negative_margin', 'low_margin')),
        ])

    def _tampered(self):
        self.Event._cron_verify_integrity()
        return int(self.ICP.get_param('pos_sentinel.last_tampered_count'))

    # ── Margins ──────────────────────────────────────────────────

    def test_sale_below_cost(self):
        self.open_new_session()
        self._sync(self.create_ui_order_data([(self.fair, 1), (self.below_cost, 2)]))
        event = self._margin_events()
        self.assertEqual(event.mapped('event_type'), ['negative_margin'])
        self.assertEqual(event.product_id, self.below_cost)
        self.assertEqual(event.margin_amount, -20)

    def test_refund_of_a_fair_sale_is_not_a_loss(self):
        self.open_new_session()
        self._sync(self.create_ui_order_data([(self.fair, 1)]))
        self._sync(self.create_ui_order_data([(self.fair, -1)]))
        self.assertFalse(self._margin_events())

    def test_an_order_is_judged_when_it_is_paid(self):
        self.open_new_session()
        opened = self._draft([(self.below_cost, 1)])
        self._sync(opened)
        self.assertFalse(self._margin_events(), "nothing has been sold yet")

        table = self._draft([(self.fair, 1)])
        self._sync(table)
        order = self.env['pos.order'].search([('uuid', '=', table['uuid'])])
        paid = self.create_ui_order_data([(self.below_cost, 1)], uuid=table['uuid'])
        paid['access_token'] = order.access_token
        self._sync(paid)
        self.assertEqual(order.state, 'paid')
        self.assertEqual(self._margin_events().product_id, self.below_cost)

    def test_cost_in_the_currency_of_the_till(self):
        # Sold at 50 of the other currency, worth 100 of the company's.
        self.config = self.other_currency_config
        self.open_new_session()
        self._sync(self.create_ui_order_data([(self.fair, 1)]))
        self.assertFalse(self._margin_events())

    # ── Amounts ──────────────────────────────────────────────────

    def test_amounts_with_more_decimals_than_the_currency(self):
        """A sale by weight: the database keeps the amount rounded."""
        event = self.Event.create_event('void_line', {'amount': 0.755 * 59.99})
        self.assertEqual(event.amount, 45.29)
        self.assertEqual(self._tampered(), 0)

    # ── Deleted orders ───────────────────────────────────────────

    def test_deleting_an_open_order_is_not_tampering(self):
        self.open_new_session()
        table = self._draft([(self.fair, 1)])
        self._sync(table)
        order = self.env['pos.order'].search([('uuid', '=', table['uuid'])])
        order_id = order.id
        event = self.Event.create_event('void_line', {
            'pos_order_id': order_id, 'pos_session_id': self.pos_session.id, 'amount': 100.0,
        })
        self.env['pos.order'].remove_from_ui([order_id])
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertFalse(event.pos_order_id)
        self.assertEqual(event.signed_order_id, order_id)
        self.assertEqual(event._recompute_hash(), event.hash)
        self.assertEqual(self._tampered(), 0)

    def test_pointing_an_event_to_another_order_is_tampering(self):
        self.open_new_session()
        self._sync(self.create_ui_order_data([(self.fair, 1)]), self.create_ui_order_data([(self.fair, 1)]))
        guilty, scapegoat = self.pos_session.order_ids
        event = self.Event.create_event('void_line', {'pos_order_id': guilty.id})
        self.env.cr.execute("UPDATE pos_audit_event SET pos_order_id = %s WHERE id = %s", [scapegoat.id, event.id])
        self.assertEqual(self._tampered(), 1)

    def test_the_deletion_itself_is_recorded(self):
        self.open_new_session()
        table = self._draft([(self.fair, 1)])
        self._sync(table)
        order_id = self.env['pos.order'].search([('uuid', '=', table['uuid'])]).id
        self.env['pos.order'].remove_from_ui([order_id])
        # The till sends its events a few seconds later.
        result = self.Event.log_events_batch([
            {'event_type': 'void_line', 'pos_session_id': self.pos_session.id, 'amount': 100},
            {'event_type': 'order_delete', 'pos_order_id': order_id, 'amount': 100},
            {'event_type': 'cash_out', 'pos_session_id': self.pos_session.id, 'amount': 50},
        ])
        self.assertEqual(result, {'created': 3})
        events = self.Event.search([('id', '>', self.last)], order='id')
        self.assertEqual(events.mapped('event_type')[-3:], ['void_line', 'order_delete', 'cash_out'])
        self.assertEqual(events[-2].signed_order_id, order_id)

    # ── Never in the way of a sale ───────────────────────────────

    def test_a_failure_of_the_audit_does_not_stop_the_sale(self):
        self.open_new_session()
        data = self.create_ui_order_data([(self.below_cost, 1)])

        def broken(env, values):
            env.cr.execute("SELECT * FROM this_table_does_not_exist")

        with patch('odoo.addons.pos_sentinel.models.pos_audit_event.compute_event_hash_v2', broken), \
                self.assertLogs('odoo.addons.pos_sentinel', 'CRITICAL'), \
                odoo.tools.mute_logger('odoo.sql_db'):
            self._sync(data)
        order = self.env['pos.order'].search([('uuid', '=', data['uuid'])])
        self.assertEqual(order.state, 'paid')
        self.assertFalse(self._margin_events())
