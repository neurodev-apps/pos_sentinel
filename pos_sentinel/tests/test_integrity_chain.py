# -*- coding: utf-8 -*-

from datetime import datetime, timedelta

from psycopg2.extras import execute_values

from odoo import api, fields
from odoo.tests.common import TransactionCase

from ..models import pos_audit_engine


class TestIntegrityChain(TransactionCase):
    """The weekly check must see every alteration, and accuse nobody who altered nothing."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Event = cls.env['pos.audit.event']
        cls.ICP = cls.env['ir.config_parameter'].sudo()
        cls.env['pos.scoring.rule'].search([]).write({'active': False})

    def _signed_rows(self, count, created=None, previous=None):
        """Insert signed events straight into the table and return their (id, hash)."""
        created = created or datetime(2026, 1, 5, 12, 0, 0)
        if previous is None:
            self.env.cr.execute("SELECT hash FROM pos_audit_event ORDER BY id DESC LIMIT 1")
            previous = (self.env.cr.fetchone() or [''])[0]
        rows = []
        for minute in range(count):
            when = created + timedelta(minutes=minute)
            digest = pos_audit_engine.compute_event_hash_v2(self.env, {
                'user_id': self.env.uid,
                'event_type': 'void_line',
                'company_id': self.env.company.id,
                'amount': 1000.0,
                'risk_level': 'low',
                'create_date': when.strftime('%Y-%m-%d %H:%M:%S'),
                'details': '{}',
                'previous_hash': previous,
            })
            rows.append((self.env.uid, 'void_line', self.env.company.id, 1000.0, 'low',
                         when, '{}', digest, previous, 2))
            previous = digest
        return execute_values(self.env.cr._obj, """
            INSERT INTO pos_audit_event (user_id, event_type, company_id, amount, risk_level,
                                         create_date, details, hash, previous_hash, hash_version)
            VALUES %s RETURNING id, hash
        """, rows, page_size=count, fetch=True)

    def _tampered(self):
        self.Event._cron_verify_integrity()
        return int(self.ICP.get_param('pos_sentinel.last_tampered_count'))

    def _marked(self):
        self.env.invalidate_all()
        return self.Event.search([('is_tampered', '=', True)]).ids

    # ── What the check has to find ───────────────────────────────

    def test_reviews_every_event_in_a_process_that_just_started(self):
        rows = self._signed_rows(1100)
        altered = rows[-1][0]
        self.env.cr.execute("UPDATE pos_audit_event SET amount = 1 WHERE id = %s", [altered])
        # Scheduled actions run in a process with nothing in memory yet.
        self.env.registry.clear_cache()
        self.assertEqual(self._tampered(), 1)
        self.assertEqual(self._marked(), [altered])

    def test_finds_a_deleted_event(self):
        rows = self._signed_rows(5)
        self.env.cr.execute("DELETE FROM pos_audit_event WHERE id = %s", [rows[2][0]])
        self.assertEqual(self._tampered(), 1)
        self.assertEqual(self._marked(), [rows[3][0]])

    def test_garbage_does_not_stop_the_check(self):
        rows = self._signed_rows(6)
        for (event_id, _hash), change in zip(rows[::2], (
                "hash = 'ñandú'", "details = 'not json'", "previous_hash = NULL, hash = NULL")):
            self.env.cr.execute("UPDATE pos_audit_event SET %s WHERE id = %%s" % change, [event_id])
        self.assertGreaterEqual(self._tampered(), 3)

    # ── What it must not call tampering ──────────────────────────

    def test_the_secret_outlives_an_operation_that_is_undone(self):
        self.env.cr.execute("DELETE FROM ir_config_parameter WHERE key = 'pos_sentinel.hash_salt'")
        self.env.registry.clear_cache()
        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            self.Event.create_event('void_line', {'amount': 10.0})
            1 / 0
        event = self.Event.create_event('void_line', {'amount': 20.0})
        self.env.registry.clear_cache()  # as another process would read it
        self.assertEqual(event._recompute_hash(), event.hash)

    def test_a_partial_window_opens_in_the_middle_of_the_chain(self):
        self._signed_rows(3, created=fields.Datetime.now() - timedelta(days=30))
        recent = self._signed_rows(3, created=fields.Datetime.now() - timedelta(hours=1))
        self.ICP.set_param('pos_sentinel.integrity_window_days', '7')
        self.assertEqual(self._tampered(), 0)
        self.env.cr.execute("UPDATE pos_audit_event SET amount = 1 WHERE id = %s", [recent[0][0]])
        self.assertEqual(self._tampered(), 1)

    def test_two_tills_at_once_share_one_chain(self):
        # From its first query on, a transaction does not see what others commit.
        self.env.cr.execute("SELECT count(*) FROM pos_audit_event")
        with self.registry.cursor() as cr:
            other_till = api.Environment(cr, self.env.uid, {})['pos.audit.event']
            first = other_till.create_event('void_line', {'amount': 10.0})
            first_id, first_hash = first.id, first.hash
        self.addCleanup(self._forget, first_id)
        second = self.Event.create_event('void_line', {'amount': 20.0})
        third = self.Event.create_event('void_line', {'amount': 30.0})
        self.assertEqual(second.previous_hash, first_hash)
        self.assertEqual(third.previous_hash, second.hash)

    def _forget(self, event_id):
        with self.registry.cursor() as cr:
            cr.execute("DELETE FROM pos_audit_event WHERE id = %s", [event_id])

    def test_events_signed_at_once_by_an_earlier_version(self):
        rows = self._signed_rows(3)
        # A second till that hung its event from the same predecessor.
        self._signed_rows(1, previous=rows[1][1])
        self._signed_rows(2)
        self.assertEqual(self._tampered(), 0)
