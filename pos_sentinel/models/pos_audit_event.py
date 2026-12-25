# -*- coding: utf-8 -*-

import json
import logging
import secrets
from collections import deque
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import requests

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from .pos_audit_engine import (
    compute_event_hash, compute_event_hash_v2,
    HASH_VERSION_HMAC_CHAIN, _CHAIN_LOCK_KEY,
)

_logger = logging.getLogger(__name__)

# Module-level token — only code within this module can know it.
# Used to gate the context-flag bypass for hash writes and integrity marks.
_SENTINEL_WRITE_TOKEN = secrets.token_hex(16)

# Who was at the till, for raw SQL over "pos_audit_event pae": the employee that
# entered a PIN or, without them, the user.
CASHIER_JOIN = """
            JOIN res_users ru ON pae.user_id = ru.id
            LEFT JOIN res_partner rp ON ru.partner_id = rp.id
            LEFT JOIN hr_employee he ON pae.employee_id = he.id"""
CASHIER_NAME = "COALESCE(he.name, rp.name, ru.login)"
CASHIER_GROUP = "he.id, CASE WHEN he.id IS NULL THEN ru.id END, " + CASHIER_NAME

# Rows that the integrity check reads per query.
CHECK_BATCH = 1000

EVENT_TYPES = [
    ('void_line', 'Line Void'),
    ('price_override', 'Price Override'),
    ('discount', 'Discount Applied'),
    ('refund', 'Refund'),
    ('cash_in', 'Cash In'),
    ('cash_out', 'Cash Out'),
    ('order_delete', 'Order Deleted'),
    ('line_qty_change', 'Quantity Changed'),
    ('payment_change', 'Payment Modified'),
    ('session_open', 'Session Opened'),
    ('session_close', 'Session Closed'),
    ('order_complete', 'Order Completed'),
    ('manual_price', 'Manual Price Entry'),
    ('negative_qty', 'Negative Quantity'),
    ('post_payment_edit', 'Post-Payment Edit'),
    ('sequence_gap', 'Sequence Gap Detected'),
    ('negative_margin', 'Negative Margin'),
    ('low_margin', 'Low Margin'),
    ('other', 'Other'),
]

RISK_LEVELS = [
    ('none', 'None'),
    ('low', 'Low'),
    ('medium', 'Medium'),
    ('high', 'High'),
    ('critical', 'Critical'),
]


class PosAuditEvent(models.Model):
    _name = 'pos.audit.event'
    _description = 'POS Audit Event'
    _order = 'create_date DESC, id DESC'
    _rec_name = 'event_label'

    # ── Core fields ──────────────────────────────────────────────
    event_type = fields.Selection(
        EVENT_TYPES,
        string='Event Type',
        required=True,
        readonly=True,
        index=True,
    )
    risk_level = fields.Selection(
        RISK_LEVELS,
        string='Risk Level',
        default='none',
        readonly=True,
        index=True,
    )
    risk_score = fields.Float(
        string='Risk Score',
        digits=(6, 2),
        default=0.0,
        readonly=True,
    )

    # ── POS context ──────────────────────────────────────────────
    pos_session_id = fields.Many2one(
        'pos.session',
        string='POS Session',
        readonly=True,
        index=True,
        ondelete='set null',
    )
    pos_order_id = fields.Many2one(
        'pos.order',
        string='POS Order',
        readonly=True,
        index=True,
        ondelete='set null',
    )
    pos_config_id = fields.Many2one(
        'pos.config',
        string='POS Config',
        readonly=True,
        index=True,
        ondelete='set null',
    )
    user_id = fields.Many2one(
        'res.users',
        string='User',
        required=True,
        readonly=True,
        index=True,
        ondelete='restrict',
    )
    employee_id = fields.Many2one(
        'hr.employee',
        string='Employee',
        readonly=True,
        ondelete='set null',
    )
    signed_session_id = fields.Integer(
        string='Session ID (signed)',
        readonly=True,
        copy=False,
        help='Database ID of the session when the event happened. This is what the '
             'hash covers, so it stays even if the session is deleted later.',
    )
    signed_order_id = fields.Integer(
        string='Order ID (signed)',
        readonly=True,
        copy=False,
        help='Database ID of the order when the event happened. This is what the '
             'hash covers, so it stays even if the order is deleted later.',
    )

    # ── Event data ───────────────────────────────────────────────
    details = fields.Text(
        string='Event Details',
        readonly=True,
        help='JSON with event-specific data (old/new values, amounts, etc.)',
    )
    amount = fields.Monetary(
        string='Amount',
        currency_field='currency_id',
        readonly=True,
    )
    currency_id = fields.Many2one(
        'res.currency',
        string='Currency',
        readonly=True,
        ondelete='restrict',
    )
    product_id = fields.Many2one(
        'product.product',
        string='Product',
        readonly=True,
        ondelete='set null',
    )

    # ── Margin metrics (populated for negative_margin / low_margin) ──
    cost_at_sale = fields.Monetary(
        string='Cost at Sale',
        currency_field='currency_id',
        readonly=True,
        help='Standard cost of the product at the moment of the sale.',
    )
    selling_price = fields.Monetary(
        string='Selling Price (net)',
        currency_field='currency_id',
        readonly=True,
        help='Effective unit price after discount, before tax.',
    )
    margin_amount = fields.Monetary(
        string='Margin Amount',
        currency_field='currency_id',
        readonly=True,
        help='Total margin in money for this line (selling - cost) * qty.',
    )
    margin_pct = fields.Float(
        string='Margin %',
        digits=(6, 2),
        readonly=True,
        help='Percentage margin relative to the selling price.',
    )
    quantity = fields.Float(
        string='Quantity',
        digits=(12, 3),
        readonly=True,
        help='Quantity sold for this line (used for margin events).',
    )

    # ── Integrity ────────────────────────────────────────────────
    hash = fields.Char(
        string='Integrity Hash',
        size=64,
        readonly=True,
        copy=False,
        index=True,
        help='HMAC-SHA256 integrity hash over the full payload, chained to the '
             'previous event (v2). Tamper- and deletion-evident.',
    )
    previous_hash = fields.Char(
        string='Previous Hash',
        size=64,
        readonly=True,
        copy=False,
        help='Integrity hash of the preceding event. Links the chain so that '
             'deleting or reordering an intermediate record is detected (PS-CR-02).',
    )
    hash_version = fields.Integer(
        string='Hash Version',
        readonly=True,
        copy=False,
        help='Integrity algorithm. Empty/1 = legacy salted SHA-256; '
             '2 = chained HMAC-SHA256 over the full payload.',
    )
    is_tampered = fields.Boolean(
        string='Tampered',
        default=False,
        readonly=True,
        help='Set to True by the integrity verification cron if the hash does not match.',
    )

    # ── After-hours flag ─────────────────────────────────────────
    is_after_hours = fields.Boolean(
        string='After Hours',
        default=False,
        readonly=True,
        index=True,
        help='True if the event occurred outside the configured business hours '
             '(or on a weekend, when weekend-as-after-hours is enabled).',
    )

    # ── Forgiveness ──────────────────────────────────────────────
    is_justified = fields.Boolean(
        string='Justified',
        default=False,
        copy=False,
        index=True,
        help='Marked as justified by a Security Manager. Does not alter the hash.',
    )
    justification_note = fields.Text(
        string='Justification Note',
        copy=False,
        readonly=True,
    )
    justified_by_id = fields.Many2one(
        'res.users',
        string='Justified By',
        copy=False,
        readonly=True,
        ondelete='restrict',
    )
    justified_date = fields.Datetime(
        string='Justified On',
        copy=False,
        readonly=True,
    )

    # ── Multi-company ────────────────────────────────────────────
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        required=True,
        readonly=True,
        default=lambda self: self.env.company,
        index=True,
    )

    # ── Display ──────────────────────────────────────────────────
    event_label = fields.Char(
        string='Event Label',
        compute='_compute_event_label',
        store=True,
    )

    @api.depends('event_type', 'create_date', 'user_id', 'employee_id')
    def _compute_event_label(self):
        """Stored, to search by it: always in English."""
        for rec in self:
            rec.event_label = rec._describe(dict(EVENT_TYPES))

    @api.depends('event_type', 'create_date', 'user_id', 'employee_id')
    @api.depends_context('lang', 'tz')
    def _compute_display_name(self):
        """The same, in the language and with the clock of the reader."""
        labels = self._get_labels('event_type')
        for rec in self:
            rec.display_name = rec._describe(labels)

    def _describe(self, labels):
        date_str = (
            fields.Datetime.context_timestamp(self, self.create_date).strftime('%Y-%m-%d %H:%M')
            if self.create_date else ''
        )
        user_name = self.employee_id.name or self.user_id.name or ''
        return f"[{labels.get(self.event_type, '')}] {user_name} — {date_str}"

    # ── Immutability: triple-layer protection ────────────────────

    def unlink(self):
        """Prevent deletion of audit events.

        An unlink on an empty recordset is a legitimate no-op: Odoo core and
        other modules call ``model.browse().unlink()`` generically. Only block
        the operation when there is actually something to delete (PS-CR-07).
        """
        if not self:
            return True
        raise UserError(_(
            'POS audit events cannot be deleted. '
            'They are immutable for security and compliance purposes.'
        ))

    def copy(self, default=None):
        """Prevent duplication of audit events."""
        raise UserError(_(
            'POS audit events cannot be duplicated. '
            'Each entry is unique and immutable.'
        ))

    def write(self, vals):
        """Prevent modification of audit events.

        The only allowed write operations use a module-level secret token
        that external code cannot know without importing this module's
        private variable:
        - Setting the integrity hash immediately after creation.
        - Marking a record as tampered by the integrity cron.
        """
        ctx = self.env.context
        token = ctx.get('_sentinel_write_token')
        if token == _SENTINEL_WRITE_TOKEN:
            allowed_keys = set(vals.keys())
            _JUSTIFICATION_FIELDS = {
                'is_justified', 'justification_note',
                'justified_by_id', 'justified_date',
            }
            if (allowed_keys == {'hash'}
                    or allowed_keys == {'is_tampered'}
                    or allowed_keys <= _JUSTIFICATION_FIELDS):
                return super().write(vals)
        raise UserError(_(
            'POS audit events cannot be modified. '
            'They are immutable for security and compliance purposes.'
        ))

    # ── Hash recomputation ───────────────────────────────────────

    def _recompute_hash(self):
        """Recompute the integrity hash using the algorithm in ``hash_version``.

        v2 reproduces the chained HMAC over the full payload; legacy records
        (empty/1) reproduce the original salted SHA-256, so events created
        before the upgrade keep verifying. The chain link itself is checked by
        the integrity cron, not here.
        """
        self.ensure_one()
        if (self.hash_version or 1) >= 2:
            create_date_str = (
                self.create_date.strftime('%Y-%m-%d %H:%M:%S')
                if self.create_date else ''
            )
            return compute_event_hash_v2(self.env, {
                'user_id': self.user_id.id,
                'event_type': self.event_type,
                'pos_session_id': self.signed_session_id,
                'pos_order_id': self.signed_order_id,
                'company_id': self.company_id.id if self.company_id else False,
                'amount': self.amount,
                'risk_level': self.risk_level,
                'create_date': create_date_str,
                'details': self.details or '',
                'previous_hash': self.previous_hash or '',
            })
        # Legacy v1 salted SHA-256
        return compute_event_hash(
            self.env,
            user_id=self.user_id.id,
            event_type=self.event_type,
            pos_session_id=self.signed_session_id,
            pos_order_id=self.signed_order_id,
            create_date=self.create_date,
            details=self.details or '',
        )

    # ── Forgiveness ──────────────────────────────────────────────

    def _justify(self, note):
        """Mark this event as justified without altering the integrity hash."""
        self.ensure_one()
        self.with_context(_sentinel_write_token=_SENTINEL_WRITE_TOKEN).write({
            'is_justified': True,
            'justification_note': note,
            'justified_by_id': self.env.user.id,
            'justified_date': fields.Datetime.now(),
        })

    def action_open_justify_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Justify Event',
            'res_model': 'pos.sentinel.justify.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_event_id': self.id},
        }

    # ── Internal write helpers ───────────────────────────────────

    def _write_hash(self, hash_value):
        """Write hash using the module-level token. Internal use only."""
        return self.with_context(
            _sentinel_write_token=_SENTINEL_WRITE_TOKEN,
        ).write({'hash': hash_value})

    def _mark_tampered(self):
        """Mark records as tampered using the module-level token. Internal use only."""
        return self.with_context(
            _sentinel_write_token=_SENTINEL_WRITE_TOKEN,
        ).write({'is_tampered': True})

    # ── Event creation API ───────────────────────────────────────

    @api.model
    def create_event(self, event_type, vals):
        """Public API to create an immutable audit event.

        Args:
            event_type: One of the EVENT_TYPES selection keys.
            vals: dict with optional keys:
                - pos_session_id, pos_order_id, pos_config_id
                - employee_id, product_id
                - amount, currency_id
                - details (dict, will be JSON-serialized)
                - risk_score, risk_level

        Returns:
            The created pos.audit.event record.
        """
        details_raw = vals.get('details', {})
        if isinstance(details_raw, dict):
            details_json = json.dumps(details_raw, ensure_ascii=False, default=str)
        else:
            details_json = str(details_raw)

        # Always use current user — never trust user_id from caller
        user_id = self.env.uid

        # Sanitize Many2one IDs: in Odoo 18 the POS frontend sends local
        # string IDs like "pos.order_3" before backend sync. We only accept
        # real integer IDs; otherwise we store the local id in details for
        # forensic tracing and set the FK to False.
        def _safe_int_id(v):
            if isinstance(v, bool):
                return False
            if isinstance(v, str) and v.isdigit():
                v = int(v)
            return v if isinstance(v, int) and 0 < v < 2 ** 31 else False

        session_id_raw = vals.get('pos_session_id', False)
        order_id_raw = vals.get('pos_order_id', False)
        config_id_raw = vals.get('pos_config_id', False)
        product_id_raw = vals.get('product_id', False)
        employee_id_raw = vals.get('employee_id', False)

        session_id = _safe_int_id(session_id_raw)
        order_id = _safe_int_id(order_id_raw)
        config_id = _safe_int_id(config_id_raw)
        product_id = _safe_int_id(product_id_raw)
        employee_id = _safe_int_id(employee_id_raw)

        # The till reports a few seconds later: by then the order it deleted is
        # gone, and linking the event to it would fail. The signed ID keeps it.
        def _still_there(model, record_id):
            return bool(record_id) and self.env[model].sudo().browse(record_id).exists().id

        linked_session_id = _still_there('pos.session', session_id)
        linked_order_id = _still_there('pos.order', order_id)
        config_id = _still_there('pos.config', config_id)
        product_id = _still_there('product.product', product_id)
        employee_id = _still_there('hr.employee', employee_id)

        # Preserve original local IDs in details for forensic auditing, along with
        # the cashier: the details are part of the signature.
        extra = {}
        if isinstance(order_id_raw, str) and not order_id:
            extra['_local_pos_order_id'] = order_id_raw
        if employee_id:
            extra['_employee_id'] = employee_id
        if extra:
            try:
                details_dict = json.loads(details_json) if details_json else {}
                details_dict.update(extra)
            except Exception:
                details_dict = extra
            details_json = json.dumps(details_dict, ensure_ascii=False, default=str)

        # PS-CR-06: company of the AFFECTED record, not the user's active company.
        # Backend callers may pass company_id explicitly; otherwise derive it
        # from the order / session / config; fall back to env.company.
        company_id = vals.get('company_id')
        if not company_id and linked_order_id:
            company_id = self.env['pos.order'].browse(linked_order_id).company_id.id
        if not company_id and linked_session_id:
            company_id = self.env['pos.session'].browse(linked_session_id).company_id.id
        if not company_id and config_id:
            company_id = self.env['pos.config'].browse(config_id).company_id.id
        if not company_id:
            company_id = self.env.company.id

        # The till reports its amounts in its own currency.
        till = (self.env['pos.session'].sudo().browse(linked_session_id)
                or self.env['pos.config'].sudo().browse(config_id))
        currency = till.currency_id or self.env['res.company'].browse(company_id).currency_id

        create_vals = {
            'event_type': event_type,
            'user_id': user_id,
            'pos_session_id': linked_session_id,
            'pos_order_id': linked_order_id,
            'signed_session_id': session_id or 0,
            'signed_order_id': order_id or 0,
            'pos_config_id': config_id,
            'employee_id': employee_id,
            'product_id': product_id,
            'amount': vals.get('amount', 0.0),
            'currency_id': vals.get('currency_id') or currency.id,
            'details': details_json,
            'company_id': company_id,
        }

        # Margin metrics — populated for negative_margin / low_margin events
        if 'cost_at_sale' in vals:
            create_vals['cost_at_sale'] = vals.get('cost_at_sale', 0.0)
        if 'selling_price' in vals:
            create_vals['selling_price'] = vals.get('selling_price', 0.0)
        if 'margin_amount' in vals:
            create_vals['margin_amount'] = vals.get('margin_amount', 0.0)
        if 'margin_pct' in vals:
            create_vals['margin_pct'] = vals.get('margin_pct', 0.0)
        if 'quantity' in vals:
            create_vals['quantity'] = vals.get('quantity', 0.0)

        # ── Compute risk score via Neuro-Scoring Engine ──────────
        # With the rules and the clock of the company of the event.
        engine = self.env['pos.scoring.engine'].with_company(company_id)
        try:
            scoring = engine.compute_risk(
                event_type, {
                    'amount': vals.get('amount', 0.0),
                    'user_id': user_id,
                    'employee_id': employee_id,
                    'pos_session_id': session_id,
                }
            )
            create_vals['risk_score'] = scoring['risk_score']
            create_vals['risk_level'] = scoring['risk_level']
        except Exception as e:
            _logger.warning("POS Sentinel: scoring failed, defaulting to none: %s", e)
            create_vals['risk_score'] = 0.0
            create_vals['risk_level'] = 'none'

        # ── After-hours boost, on top of the score of the rules ──
        try:
            after_hours_info = engine._evaluate_after_hours_global()
            if after_hours_info['is_after_hours']:
                create_vals['is_after_hours'] = True
                boost = after_hours_info['boost']
                if boost > 0 and create_vals['risk_score'] > 0:
                    new_score = min(create_vals['risk_score'] + boost, 100.0)
                    create_vals['risk_score'] = round(new_score, 2)
                    create_vals['risk_level'] = engine._score_to_level(new_score)
        except Exception as e:
            _logger.warning("POS Sentinel: after-hours evaluation failed: %s", e)

        create_vals['hash'] = ''

        try:
            # The savepoint keeps a failure of the audit away from the sale: without
            # it, one failed query leaves the whole transaction unusable.
            with self.env.cr.savepoint():
                record = self._create_signed(create_vals)
        except Exception as e:
            _logger.critical("POS Sentinel: failed to create audit event: %s", e)
            return self.env['pos.audit.event']

        # Dispatch real-time alert for high/critical events
        if record.risk_level in ('high', 'critical'):
            try:
                record._maybe_dispatch_alert()
            except Exception as e:
                _logger.warning("POS Sentinel: alert dispatch failed: %s", e)
        return record

    def _chain_tail(self):
        """Take the chain lock and return the hash of the last event (PS-CR-02).

        The lock lasts until the transaction ends, so nobody else can add an event
        meanwhile. But this transaction may have started before the lock was granted,
        and it does not see what others committed since then: reading the tail only
        with its own cursor hangs two events from the same predecessor, and the check
        would report the second one as tampered.
        """
        last = 'SELECT id, hash FROM pos_audit_event ORDER BY id DESC LIMIT 1'
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s)', (_CHAIN_LOCK_KEY,))
        self.env.cr.execute(last)
        own = self.env.cr.fetchone() or (0, '')
        with self.env.registry.cursor() as fresh:
            fresh.execute(last)
            committed = fresh.fetchone() or (0, '')
        return max(own, committed, key=lambda row: row[0])[1] or ''

    def _create_signed(self, create_vals):
        """Insert an event as the next link of the chain, with its signature."""
        previous_hash = self._chain_tail()
        record = self.sudo().create({
            **create_vals,
            'previous_hash': previous_hash,
            'hash_version': HASH_VERSION_HMAC_CHAIN,
        })
        # PS-CR-01: HMAC-SHA256 over what was really stored. The database keeps the
        # amount rounded to the currency: signing the value received instead makes
        # the check fail on every sale by weight or with a percentage.
        record.flush_recordset()
        record.invalidate_recordset()
        record._write_hash(record._recompute_hash())
        # Raw-SQL readers (the integrity check) must always see the final value.
        record.flush_recordset(['hash', 'previous_hash', 'hash_version'])
        return record

    # ── Real-time Alerts (v1.5) ──────────────────────────────────

    def _maybe_dispatch_alert(self):
        """Dispatch alert via email and/or webhook if configured.

        Called from create_event when risk_level is 'high' or 'critical'.
        Reads ir.config_parameter for settings.

        The alert leaves once the event is committed. Before that, a slow mail
        server would keep the sale waiting, and with it all the other tills, that
        queue for the lock of the chain.
        """
        self.ensure_one()
        ICP = self.env['ir.config_parameter'].sudo()

        if ICP.get_param('pos_sentinel.alert_enabled') != 'True':
            return

        threshold = ICP.get_param('pos_sentinel.alert_threshold', 'critical')
        if threshold == 'critical' and self.risk_level != 'critical':
            return  # only critical alerts allowed

        registry, env_args = self.env.registry, (self.env.uid, self.env.context, self.env.su)

        @self.env.cr.postcommit.add
        def send_alert():
            try:
                with registry.cursor() as cr:
                    api.Environment(cr, *env_args)[self._name].browse(self.id)._dispatch_alert()
            except Exception as e:
                _logger.warning("POS Sentinel: alert dispatch failed: %s", e)

    def _dispatch_alert(self):
        """Send the alert by email and webhook.

        Errors are logged but never propagated — alerting is a best-effort
        side-effect that must never break the operation that caused it.

        Returns the list of what could not be delivered, for the test alert.
        """
        self.ensure_one()
        ICP = self.env['ir.config_parameter'].sudo()
        errors = []

        # Email
        email_to = ICP.get_param('pos_sentinel.alert_email_to', '')
        if email_to:
            try:
                errors.append(self._send_alert_email(email_to))
            except Exception as e:
                errors.append(_('Email: %s', e))

        # Webhook
        webhook_url = ICP.get_param('pos_sentinel.alert_webhook_url', '')
        if webhook_url:
            try:
                webhook_format = ICP.get_param(
                    'pos_sentinel.alert_webhook_format', 'generic',
                )
                errors.append(self._send_alert_webhook(webhook_url, webhook_format))
            except Exception as e:
                errors.append(_('Webhook: %s', type(e).__name__))

        errors = [error for error in errors if error]
        for error in errors:
            _logger.warning("POS Sentinel: alert of event %s not delivered. %s", self.id, error)
        return errors

    @api.model
    def _get_labels(self, field_name):
        """Names of the values of a selection, in the language of the reader."""
        return dict(self._fields[field_name]._description_selection(self.env))

    def _get_event_type_label(self):
        self.ensure_one()
        return self._get_labels('event_type').get(self.event_type, self.event_type)

    def _send_alert_email(self, email_to):
        """Send the alert email using the mail.template. Returns what went wrong."""
        self.ensure_one()
        template = self.env.ref(
            'pos_sentinel.email_template_pos_sentinel_alert',
            raise_if_not_found=False,
        )
        if not template:
            return _('Email: the template of the alert no longer exists.')
        mail_id = template.send_mail(
            self.id,
            force_send=True,
            email_values={'email_to': email_to},
        )
        # Once sent, the email deletes itself.
        mail = self.env['mail.mail'].sudo().browse(mail_id).exists()
        if mail.state == 'exception':
            return _('Email: %s', mail.failure_reason or mail.failure_type)

    @api.model
    def _is_safe_webhook_url(self, url):
        """PS-CR-05: allow only https URLs to public hosts (anti-SSRF).

        Rejects non-https schemes and any host that resolves to a private,
        loopback, link-local, reserved or cloud-metadata address. Fail-closed:
        if the host cannot be resolved/validated, the webhook is not sent.
        """
        import ipaddress
        import socket
        try:
            parsed = urlparse(url or '')
            if parsed.scheme != 'https' or not parsed.hostname:
                return False
            for res in socket.getaddrinfo(parsed.hostname, None):
                ip = ipaddress.ip_address(res[4][0])
                if (ip.is_private or ip.is_loopback or ip.is_link_local
                        or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                    return False
            return True
        except Exception:
            return False

    def _send_alert_webhook(self, url, fmt='generic'):
        """POST a JSON payload to the configured webhook.

        Supported formats: generic, slack, telegram, discord. The payload
        is shaped so that the most common bots/tools accept it as-is.

        Returns what went wrong.
        """
        self.ensure_one()
        # PS-CR-05: validate the destination before any network call.
        if not self._is_safe_webhook_url(url):
            return _('Webhook: the URL must be https and lead to a public host.')

        type_label = self._get_event_type_label()
        emoji = '🚨' if self.risk_level == 'critical' else '⚠️'
        title = f"{emoji} POS Sentinel — {self.risk_level.upper()}"
        message = (
            f"*{type_label}* by *{self.employee_id.name or self.user_id.name}* "
            f"at *{self.pos_config_id.name or 'POS'}*\n"
            f"Amount: {self.amount or 0:.2f} · Score: {self.risk_score}/100"
        )

        if fmt == 'slack':
            payload = {
                'text': title,
                'blocks': [
                    {'type': 'header', 'text': {'type': 'plain_text', 'text': title}},
                    {'type': 'section', 'text': {'type': 'mrkdwn', 'text': message}},
                ],
            }
        elif fmt == 'telegram':
            # sendMessage wants the chat, that comes in the URL (?chat_id=…). As plain
            # text: with Markdown it rejects any name that has an underscore.
            payload = {
                'text': f"{title}\n{message}".replace('*', ''),
                'chat_id': ''.join(parse_qs(urlparse(url).query).get('chat_id', [])[:1]),
            }
        elif fmt == 'discord':
            payload = {
                'content': title,
                'embeds': [{
                    'title': type_label,
                    'description': message,
                    'color': 15158332 if self.risk_level == 'critical' else 16489728,
                }],
            }
        else:  # generic
            payload = {
                'event_id': self.id,
                'event_type': self.event_type,
                'risk_level': self.risk_level,
                'risk_score': self.risk_score,
                'user': self.user_id.name,
                'employee': self.employee_id.name or '',
                'pos_config': self.pos_config_id.name,
                'amount': self.amount,
                'currency': self.currency_id.name,
                'create_date': fields.Datetime.to_string(self.create_date),
                'company': self.company_id.name,
                'message': f"{title} — {message}",
            }

        # PS-MD-01: name only the host. The path carries the webhook secret, and the
        # text of the exceptions of requests includes the whole URL.
        host = urlparse(url).hostname
        try:
            # PS-CR-05: don't follow redirects (could bounce to an internal host).
            response = requests.post(url, json=payload, timeout=5, allow_redirects=False)
        except requests.exceptions.RequestException as e:
            return _('Webhook: no connection with %(host)s (%(error)s).', host=host, error=type(e).__name__)
        if not 200 <= response.status_code < 300:
            return _('Webhook: %(host)s answered with error %(code)s.', host=host, code=response.status_code)

    @api.model
    def _send_test_alert(self):
        """Trigger a test alert with a dummy event for configuration testing."""
        # Build a transient (non-persisted) record-like object for the test
        ICP = self.env['ir.config_parameter'].sudo()
        email_to = ICP.get_param('pos_sentinel.alert_email_to', '')
        webhook_url = ICP.get_param('pos_sentinel.alert_webhook_url', '')

        if not email_to and not webhook_url:
            raise UserError(_(
                'Configure at least one alert channel '
                '(email or webhook) before sending a test.'
            ))

        # Find or create a sample critical event for the test
        sample = self.search([('risk_level', '=', 'critical')], limit=1)
        if not sample:
            sample = self.search([('risk_level', '=', 'high')], limit=1)
        if not sample:
            sample = self.search([], limit=1)
        if not sample:
            raise UserError(_(
                'No POS audit events exist yet. Create at least one event '
                'before sending a test alert.'
            ))

        errors = sample._dispatch_alert()
        if errors:
            raise UserError(_('The test alert was not delivered.\n\n%s', '\n'.join(errors)))
        return True

    # ── Batch event logging (called from OWL frontend) ─────────

    @api.model
    def log_events_batch(self, events):
        """Receive a batch of events from the POS frontend Shadow Logger.

        Called via orm.call() from the sentinel_service.js.

        Args:
            events: list of dicts with event_type and optional data.

        Returns:
            dict with 'created' count.
        """
        # PS-MD-02: bound the public RPC — cap batch size and per-event payload
        # to prevent log inflation / storage DoS from the POS client.
        MAX_BATCH = 200
        MAX_DETAILS = 16384  # 16 KB per event
        allowed_types = {t[0] for t in EVENT_TYPES}
        if not isinstance(events, (list, tuple)):
            return {'created': 0}
        created = 0
        for event_data in events[:MAX_BATCH]:
            if not isinstance(event_data, dict):
                continue
            event_type = event_data.get('event_type')
            if not event_type or event_type not in allowed_types:
                continue
            details = event_data.get('details')
            if isinstance(details, str) and len(details) > MAX_DETAILS:
                event_data = dict(event_data, details=details[:MAX_DETAILS])
            elif isinstance(details, dict):
                try:
                    if len(json.dumps(details, default=str)) > MAX_DETAILS:
                        event_data = dict(event_data, details={'_truncated': True})
                except Exception:
                    event_data = dict(event_data, details={})
            try:
                if self.create_event(event_type, event_data):
                    created += 1
            except Exception as e:
                _logger.warning(
                    "POS Sentinel: failed to log event %s: %s",
                    event_type, e,
                )
        return {'created': created}

    # ── Integrity verification cron ──────────────────────────────

    @api.model
    def _cron_verify_integrity(self):
        """Scheduled action: verify the signature and the chain of the audit events.

        Walks the table in id order with raw SQL, one query per page. A single long
        query does not work here: whatever else is read with the same cursor in
        between, such as the signing secret in a process that just started, discards
        the rows still pending. The check would end there and report that all is well.
        """
        # PS-MD-03: window configurable; 0 (default) = verify the FULL history.
        ICP = self.env['ir.config_parameter'].sudo()
        try:
            window_days = int(ICP.get_param('pos_sentinel.integrity_window_days', '0'))
        except (ValueError, TypeError):
            window_days = 0

        # No company filter: the hash chain is global, so the whole table is
        # walked in id order to verify chain continuity (PS-CR-02).
        last_id, last_hash = self._chain_link_before(window_days)
        recent = deque([last_hash], maxlen=CHECK_BATCH)
        total = 0
        tampered_ids = []

        while True:
            self.env.cr.execute("""
                SELECT id, user_id, event_type, pos_session_id, pos_order_id,
                       signed_session_id, signed_order_id, create_date, details,
                       hash, company_id, amount, risk_level, previous_hash, hash_version
                  FROM pos_audit_event
                 WHERE id > %s
                 ORDER BY id
                 LIMIT %s
            """, (last_id, CHECK_BATCH))
            rows = self.env.cr.dictfetchall()
            if not rows:
                break
            for row in rows:
                reason = self._find_tampering(row, recent)
                if reason:
                    tampered_ids.append(row['id'])
                    _logger.warning(
                        "POS SENTINEL INTEGRITY ALERT: pos.audit.event id=%s "
                        "%s mismatch", row['id'], reason,
                    )
                recent.append(row['hash'] or '')
            total += len(rows)
            last_id = rows[-1]['id']

        # Mark tampered records
        if tampered_ids:
            self.sudo().browse(tampered_ids)._mark_tampered()

        # Persist results for dashboard
        ICP.set_param(
            'pos_sentinel.last_integrity_check',
            fields.Datetime.to_string(fields.Datetime.now()),
        )
        ICP.set_param(
            'pos_sentinel.last_tampered_count',
            str(len(tampered_ids)),
        )

        _logger.info(
            "POS Sentinel: integrity check completed — %d events checked, "
            "%d tampered detected",
            total, len(tampered_ids),
        )

    def _chain_link_before(self, window_days):
        """Return the (id, hash) that the first event to verify hangs from."""
        if window_days <= 0:
            return 0, ''
        since = fields.Datetime.now() - timedelta(days=window_days)
        self.env.cr.execute("""
            SELECT id, hash
              FROM pos_audit_event
             WHERE id < COALESCE(
                       (SELECT MIN(id) FROM pos_audit_event WHERE create_date >= %s),
                       (SELECT MAX(id) + 1 FROM pos_audit_event))
             ORDER BY id DESC
             LIMIT 1
        """, (since,))
        last_id, last_hash = self.env.cr.fetchone() or (0, '')
        return last_id, last_hash or ''

    def _find_tampering(self, row, recent):
        """Compare a row with its signature. Return what does not match, or False.

        :param row: dict read from the table.
        :param recent: hashes of the rows right before it, the last one at the end.
        """
        signed = {
            'user_id': row['user_id'],
            'event_type': row['event_type'],
            'pos_session_id': row['signed_session_id'] or 0,
            'pos_order_id': row['signed_order_id'] or 0,
            'details': row['details'] or '',
        }
        if (row['hash_version'] or 1) >= 2:
            create_date = row['create_date']
            expected = compute_event_hash_v2(self.env, {
                **signed,
                'company_id': row['company_id'] or False,
                'amount': row['amount'] or 0.0,
                'risk_level': row['risk_level'] or '',
                'create_date': create_date.strftime('%Y-%m-%d %H:%M:%S') if create_date else '',
                'previous_hash': row['previous_hash'],
            })
            # The event before this one was deleted, or this one was moved. Hanging
            # from a slightly older event is not that: it is how versions before
            # 1.12 linked two events created at the same time.
            previous_hash = row['previous_hash'] or ''
            if previous_hash != recent[-1] and previous_hash not in recent:
                return 'chain'
        else:
            expected = compute_event_hash(self.env, create_date=row['create_date'], **signed)

        if row['hash'] != expected:
            return 'hash'
        # A deleted session or order leaves its link empty. Any other difference
        # means that somebody pointed the event to another one.
        if (row['pos_session_id'] or signed['pos_session_id']) != signed['pos_session_id'] \
                or (row['pos_order_id'] or signed['pos_order_id']) != signed['pos_order_id']:
            return 'link'
        return False

    # ── Cleanup cron ─────────────────────────────────────────────

    @api.model
    def _cron_cleanup_old_events(self):
        """Retention report: count audit events older than the configured period.

        Uses the system parameter ``pos_sentinel.retention_days`` (default 365).
        Events are NOT deleted — this cron only reports the count for awareness.
        Immutability is preserved.
        """
        ICP = self.env['ir.config_parameter'].sudo()
        try:
            retention_days = int(ICP.get_param('pos_sentinel.retention_days', '365'))
        except (ValueError, TypeError):
            retention_days = 365
        cutoff = fields.Datetime.now() - timedelta(days=retention_days)

        company_ids = self.env.companies.ids
        if not company_ids:
            return

        self.env.cr.execute("""
            SELECT COUNT(*)
            FROM pos_audit_event
            WHERE create_date < %s
              AND company_id IN %s
        """, (cutoff, tuple(company_ids)))
        count = self.env.cr.fetchone()[0]

        if count:
            _logger.info(
                "POS Sentinel: %d audit events older than %d days "
                "(retention policy — records preserved for compliance)",
                count, retention_days,
            )
