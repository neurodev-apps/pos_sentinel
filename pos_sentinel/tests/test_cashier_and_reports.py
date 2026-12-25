# -*- coding: utf-8 -*-

import json
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import Form, tagged
from odoo.tools import file_path
from odoo.addons.point_of_sale.tests.common import TestPoSCommon
from odoo.addons.pos_sentinel import give_first_role


@tagged('post_install', '-at_install')
class TestCashierAndReports(TestPoSCommon):
    """Who did it and when, in the dashboard, the reports and the alerts."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Event = cls.env['pos.audit.event']
        cls.env.user.write({
            'tz': 'America/Santiago',
            'groups_id': [(4, cls.env.ref('pos_sentinel.group_pos_auditor').id)],
        })
        cls.env.company.partner_id.tz = 'America/Santiago'
        cls.ICP = cls.env['ir.config_parameter'].sudo()
        cls.ICP.set_param('pos_sentinel.after_hours_enabled', 'False')
        cls.morning, cls.evening = cls.env['hr.employee'].sudo().create([
            {'name': 'Morning cashier'}, {'name': 'Evening cashier'},
        ])

    def setUp(self):
        super().setUp()
        self.config = self.basic_config
        self.since = fields.Datetime.now() - timedelta(minutes=5)

    def _report(self, session):
        return self.env['pos.sentinel.shift.report.wizard'].create({
            'pos_session_id': session.id,
        })._get_shift_data()

    # ── Session ──────────────────────────────────────────────────

    def test_session_open_and_close_are_recorded_once(self):
        last = self.Event.search([], order='id desc', limit=1).id or 0
        session = self.open_new_session()
        session.open_frontend_cb()  # somebody comes back to an open till
        domain = [('id', '>', last), ('pos_session_id', '=', session.id)]
        self.assertEqual(self.Event.search(domain).mapped('event_type'), ['session_open'])
        session.action_pos_session_closing_control()
        self.assertEqual(session.state, 'closed')
        self.assertEqual(self.Event.search(domain, order='id').mapped('event_type'), ['session_open', 'session_close'])

    # ── Cashier ──────────────────────────────────────────────────

    def test_events_belong_to_the_employee_at_the_till(self):
        session = self.open_new_session()
        for employee, voids in ((self.morning, 1), (self.evening, 2)):
            self.Event.log_events_batch([{
                'event_type': 'void_line', 'pos_session_id': session.id,
                'employee_id': employee.id, 'amount': 10.0,
            }] * voids)
        voids = {row['uname']: row['voids'] for row in self._report(session)['by_cashier']}
        self.assertEqual(voids.get('Morning cashier'), 1)
        self.assertEqual(voids.get('Evening cashier'), 2)
        event = self.Event.search([('employee_id', '=', self.morning.id)])
        self.assertEqual(json.loads(event.details)['_employee_id'], self.morning.id)

        data = self.env['pos.sentinel.dashboard'].get_dashboard_data(
            fields.Datetime.to_string(self.since), fields.Datetime.to_string(fields.Datetime.now()))
        self.assertIn('Evening cashier', [row['user_name'] for row in data['by_user']])
        self.assertIn('Evening cashier', data['heatmap_users'])

    def test_one_cashier_does_not_pay_for_the_frequency_of_another(self):
        session = self.open_new_session()
        rule = self.env.ref('pos_sentinel.rule_void_line').sudo()
        values = {'pos_session_id': session.id, 'amount': 10.0}
        for _n in range(rule.frequency_threshold):
            self.Event.create_event('void_line', {**values, 'employee_id': self.morning.id})
        again = self.Event.create_event('void_line', {**values, 'employee_id': self.morning.id})
        first = self.Event.create_event('void_line', {**values, 'employee_id': self.evening.id})
        self.assertEqual(again.risk_score, rule.base_score * rule.frequency_multiplier)
        self.assertEqual(first.risk_score, rule.base_score)

    def test_worst_risk_of_a_cashier(self):
        session = self.open_new_session()
        values = {'pos_session_id': session.id, 'employee_id': self.morning.id}
        self.Event.create_event('order_complete', values)
        self.Event.create_event('negative_margin', values)
        worst = {row['uname']: row['worst_risk'] for row in self._report(session)['by_cashier']}
        self.assertEqual(worst['Morning cashier'], 'critical')

    def test_default_rules_cover_every_company(self):
        other = self.env['res.company'].sudo().create({'name': 'Another company'})
        event = self.Event.sudo().create_event('order_delete', {'company_id': other.id})
        self.assertEqual(event.company_id, other)
        self.assertGreater(event.risk_score, 0)

    def test_amounts_are_in_the_currency_of_the_till(self):
        self.config = self.other_currency_config
        session = self.open_new_session()
        event = self.Event.create_event('void_line', {'pos_session_id': session.id, 'amount': 10.0})
        self.assertNotEqual(session.currency_id, session.company_id.currency_id)
        self.assertEqual(event.currency_id, session.currency_id)

    # ── Clock ────────────────────────────────────────────────────

    def test_hours_and_days_are_those_of_the_user(self):
        event = self.Event.create_event('void_line', {'employee_id': self.evening.id})
        # 22:30 of the day before, in Santiago.
        self.env.cr.execute("UPDATE pos_audit_event SET create_date = '2026-01-15 01:30:00' WHERE id = %s", [event.id])
        event.invalidate_recordset()
        data = self.env['pos.sentinel.dashboard'].get_dashboard_data('2026-01-14 12:00:00', '2026-01-15 12:00:00')
        self.assertEqual([row['day'] for row in data['by_day']], ['2026-01-14'])
        self.assertEqual([row['hour'] for row in data['heatmap']], [22])

        # The whole 14th, as the user picks it.
        wizard = self.env['pos.sentinel.report.wizard'].create({
            'date_from': '2026-01-14 03:00:00', 'date_to': '2026-01-14 03:00:00',
        })
        self.assertEqual(wizard._get_events(), event)
        self.assertEqual(wizard._local(event.create_date), '2026-01-14 22:30:00')

    def test_the_administrator_starts_with_the_role(self):
        """Until the roles are given, nobody else would see the menus."""
        admin = self.env.ref('base.user_admin')
        manager = self.env.ref('pos_sentinel.group_pos_security_manager').sudo()
        roles = manager | self.env.ref('pos_sentinel.group_pos_auditor').sudo()
        menu = self.env.ref('pos_sentinel.menu_pos_sentinel_root')

        def sees_the_menu():
            return menu.id in self.env['ir.ui.menu'].with_user(admin)._visible_menu_ids()

        roles.users = [(5,)]
        self.assertFalse(sees_the_menu())
        give_first_role(self.env)
        self.assertTrue(sees_the_menu())

        # Once it is somebody else's, the administrator does not get it back.
        other = self.env['res.users'].sudo().create({'name': 'Other', 'login': 'pos_sentinel_other'})
        roles.users = [(5,)]
        manager.users = [(4, other.id)]
        give_first_role(self.env)
        self.assertFalse(sees_the_menu())

    def test_an_auditor_reads_everything_and_changes_nothing(self):
        """Without being a user of the point of sale, nor an administrator."""
        session = self.open_new_session()
        product = self.create_product('Audited product', self.categ_basic, 10.0)
        order_data = self.create_ui_order_data([(product, 1)])
        order = self.env['pos.order'].browse(
            self.env['pos.order'].create_from_ui([order_data])[0]['id'])
        self.Event.create_event('void_line', {
            'pos_session_id': session.id, 'pos_order_id': order.id, 'employee_id': self.evening.id,
            'product_id': product.id, 'amount': 10.0,
        })
        auditor = self.env['res.users'].sudo().create({
            'name': 'Auditor', 'login': 'pos_auditor_reports',
            'company_id': self.env.company.id, 'company_ids': [(6, 0, self.env.company.ids)],
            'groups_id': [(6, 0, [self.env.ref('pos_sentinel.group_pos_auditor').id])],
        })
        self.env.flush_all()
        reports = self.env['ir.actions.report'].with_user(auditor)
        for model, values in (('pos.sentinel.report.wizard', {}),
                              ('pos.sentinel.shift.report.wizard', {'pos_session_id': session.id})):
            wizard = self.env[model].with_user(auditor).create(values)
            self.env.flush_all()
            self.env.invalidate_all()
            self.assertIn('/web/content/', wizard.action_generate_xlsx()['url'])
            action = wizard.action_generate_pdf()
            # The web client only sends the ids when there is no data.
            self.assertFalse(action['data'])
            self.assertEqual(action['context']['active_ids'], wizard.ids)
            html = reports._render_qweb_html(action['report_name'], wizard.ids)[0].decode()
            self.assertIn('Evening cashier', html)
            # The PDF of this version gives it white letters, without the background.
            self.assertNotIn('table-dark', html)
        # The sale and the session behind an event can be opened, not changed.
        for record in (order, session):
            self.env.flush_all()
            self.env.invalidate_all()
            Form(record.with_user(auditor))
            with self.assertRaises(AccessError):
                record.with_user(auditor).write({'name': 'Changed'})

    def test_integrity_check_that_stopped_running(self):
        status = self.env['pos.sentinel.dashboard']._get_integrity_status
        self.Event._cron_verify_integrity()
        self.assertFalse(status()['is_overdue'])
        self.ICP.set_param('pos_sentinel.last_integrity_check', '2026-01-01 00:00:00')
        self.assertTrue(status()['is_overdue'])

    # ── Alerts ───────────────────────────────────────────────────

    def test_alert_leaves_after_the_sale_is_saved(self):
        self.ICP.set_param('pos_sentinel.alert_enabled', 'True')
        with patch.object(type(self.Event), '_dispatch_alert', autospec=True) as dispatch:
            self.Event.create_event('negative_margin', {'amount': 100.0})
            dispatch.assert_not_called()
            self.env.cr.postcommit.run()
            dispatch.assert_called_once()

    def _webhook(self, action, answer=Mock(status_code=200), fmt='generic', url='https://hooks.example.com/s3cret'):
        self.ICP.set_param('pos_sentinel.alert_webhook_url', url)
        self.ICP.set_param('pos_sentinel.alert_webhook_format', fmt)
        with patch.object(type(self.Event), '_is_safe_webhook_url', autospec=True, return_value=True), \
                patch('requests.post', side_effect=[answer]) as post:
            result = action()
        return result, post.call_args.kwargs['json']

    def test_alert_names_the_employee(self):
        event = self.Event.create_event('negative_margin', {'employee_id': self.evening.id})
        errors, sent = self._webhook(event._dispatch_alert)
        self.assertFalse(errors)
        self.assertIn('Evening cashier', sent['message'])

        mails = []
        self.ICP.set_param('pos_sentinel.alert_webhook_url', False)
        self.ICP.set_param('pos_sentinel.alert_email_to', 'owner@example.com')
        with patch.object(type(self.env['mail.mail']), 'send', autospec=True,
                          side_effect=lambda mail, **kwargs: mails.append((mail.email_to, mail.subject, mail.body_html))):
            self.assertFalse(event._dispatch_alert())
        [(email_to, subject, body)] = mails
        self.assertEqual(email_to, 'owner@example.com')
        self.assertIn('Negative Margin', subject)
        self.assertIn('Evening cashier', body)

    def test_telegram_gets_the_chat_and_plain_text(self):
        event = self.Event.create_event('negative_margin', {'employee_id': self.evening.id})
        _errors, sent = self._webhook(
            event._dispatch_alert, fmt='telegram', url='https://api.telegram.org/bot1:x/sendMessage?chat_id=-42')
        self.assertEqual(sent['chat_id'], '-42')
        self.assertNotIn('*', sent['text'])
        self.assertNotIn('parse_mode', sent)

    def test_the_test_alert_tells_the_truth(self):
        self.Event.create_event('negative_margin', {'employee_id': self.evening.id})
        test = self.Event.sudo()._send_test_alert
        self.assertTrue(self._webhook(test)[0])
        for answer in (Mock(status_code=404), Mock(status_code=302),
                       requests.ConnectionError('Max retries exceeded with url: /s3cret')):
            with self.assertRaises(UserError) as error, self.assertLogs(level='WARNING') as logs:
                self._webhook(test, answer)
            for text in (str(error.exception), ''.join(logs.output)):
                self.assertIn('hooks.example.com', text)
                self.assertNotIn('s3cret', text)

        self.ICP.set_param('pos_sentinel.alert_webhook_url', False)
        self.ICP.set_param('pos_sentinel.alert_email_to', 'owner@example.com')
        with patch.object(type(self.env['mail.mail']), 'send', autospec=True, side_effect=lambda mail, **kwargs: mail.write(
                {'state': 'exception', 'failure_reason': 'No mail server'})), \
                self.assertRaisesRegex(UserError, 'No mail server'), self.assertLogs(level='WARNING'):
            test()

    def test_the_screens_only_import_what_this_version_has(self):
        """One import that does not exist leaves the dashboard or the till out, and only the browser tells."""
        imported = set()
        for script in Path(file_path('pos_sentinel/static/src')).rglob('*.js'):
            imported.update(re.findall(r'from "@(web|mail|point_of_sale)/([^"]+)"', script.read_text(encoding='utf-8')))
        self.assertTrue(imported)
        for module, name in imported:
            self.assertTrue(file_path('%s/static/src/%s.js' % (module, name)))

    def test_the_till_only_patches_what_this_version_has(self):
        """A method with another name is never called: the till sells, and nobody logs it."""
        script = Path(file_path('pos_sentinel/static/src/js/shadow_logger.js')).read_text(encoding='utf-8')
        files = {
            name: path for names, path in re.findall(r'import ([^;]+?) from "@point_of_sale/([^"]+)"', script)
            for name in re.findall(r'\w+', names)
        }
        patches = re.split(r'(?m)^patch\((\w+)\.prototype', script)[1:]
        self.assertGreaterEqual(len(patches), 8)
        for name, body in zip(patches[::2], patches[1::2]):
            source = Path(file_path('point_of_sale/static/src/%s.js' % files[name])).read_text(encoding='utf-8')
            for method in set(re.findall(r'super\.(\w+)\(', body)):
                self.assertRegex(source, r'(?m)^    (?:async )?%s\(' % method)
