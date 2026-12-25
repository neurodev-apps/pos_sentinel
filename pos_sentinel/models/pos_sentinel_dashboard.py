# -*- coding: utf-8 -*-

import logging
from datetime import timedelta

import pytz

from odoo import api, fields, models
from odoo.exceptions import AccessError

from .pos_audit_event import CASHIER_GROUP, CASHIER_JOIN, CASHIER_NAME

_logger = logging.getLogger(__name__)


class PosSentinelDashboard(models.AbstractModel):
    _name = 'pos.sentinel.dashboard'
    _description = 'POS Sentinel Dashboard Data Provider'

    @api.model
    def get_dashboard_data(self, date_from=None, date_to=None):
        """Single RPC call to provide all dashboard data.

        Uses raw SQL for performance on large datasets.
        All queries are company-scoped to prevent multi-company data leaks.
        Requires POS Auditor or Security Manager group.
        """
        if not self.env.user.has_group('pos_sentinel.group_pos_auditor'):
            raise AccessError(
                "You need the POS Auditor or Security Manager role to access "
                "the POS Sentinel dashboard."
            )
        now = fields.Datetime.now()
        labels = {
            name: self.env['pos.audit.event']._get_labels(name) for name in ('event_type', 'risk_level')
        }

        def _parse_dt(value, fallback):
            """Accept both Odoo format ('YYYY-MM-DD HH:MM:SS') and ISO 8601
            ('YYYY-MM-DDTHH:MM:SS.fffZ') sent by JavaScript .toISOString()."""
            if not value:
                return fallback
            if isinstance(value, str):
                v = value.replace('T', ' ').rstrip('Z')
                if '.' in v:
                    v = v.split('.', 1)[0]
                try:
                    return fields.Datetime.from_string(v)
                except Exception:
                    return fallback
            return value

        dt_from = _parse_dt(date_from, now - timedelta(days=30))
        dt_to = _parse_dt(date_to, now)

        # Previous period of the same duration for delta comparisons
        dt_duration = dt_to - dt_from
        dt_prev_from = dt_from - dt_duration
        dt_prev_to = dt_from

        company_ids = self.env.companies.ids
        if not company_ids:
            return {
                'summary': {}, 'prev_summary': {}, 'by_type': [], 'by_risk': [],
                'by_day': [], 'by_user': [], 'top_products': [],
                'integrity': self._get_integrity_status(),
                'recent_critical': [],
                'heatmap': [], 'heatmap_users': [], 'heatmap_max': 1.0,
                'labels': labels,
            }

        heatmap_data = self._get_heatmap_data(dt_from, dt_to, company_ids)

        return {
            'summary': self._get_summary(dt_from, dt_to, company_ids),
            'prev_summary': self._get_summary(dt_prev_from, dt_prev_to, company_ids),
            'by_type': self._get_events_by_type(dt_from, dt_to, company_ids),
            'by_risk': self._get_events_by_risk(dt_from, dt_to, company_ids),
            'by_day': self._get_events_by_day(dt_from, dt_to, company_ids),
            'by_user': self._get_events_by_user(dt_from, dt_to, company_ids),
            'top_products': self._get_top_products(dt_from, dt_to, company_ids),
            'integrity': self._get_integrity_status(),
            'recent_critical': self._get_recent_critical(dt_from, dt_to, company_ids),
            'heatmap': heatmap_data['rows'],
            'heatmap_users': heatmap_data['users'],
            'heatmap_max': heatmap_data['max'],
            'labels': labels,
        }

    def _get_timezone(self):
        """Name of the timezone of the user: the database keeps the dates in UTC."""
        name = self.env.context.get('tz') or self.env.user.tz
        return name if name in pytz.all_timezones_set else 'UTC'

    def _get_summary(self, dt_from, dt_to, company_ids):
        """Summary cards: total events, by risk level, avg score."""
        self.env.cr.execute("""
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE risk_level = 'critical') AS critical,
                COUNT(*) FILTER (WHERE risk_level = 'high') AS high,
                COUNT(*) FILTER (WHERE risk_level = 'medium') AS medium,
                COUNT(*) FILTER (WHERE risk_level = 'low') AS low,
                COUNT(*) FILTER (WHERE risk_level = 'none') AS none_level,
                COUNT(*) FILTER (WHERE is_tampered = TRUE) AS tampered,
                COALESCE(AVG(risk_score), 0) AS avg_score
            FROM pos_audit_event
            WHERE create_date BETWEEN %s AND %s
              AND company_id IN %s
        """, (dt_from, dt_to, tuple(company_ids)))
        return self.env.cr.dictfetchone()

    def _get_events_by_type(self, dt_from, dt_to, company_ids):
        """Events grouped by event_type for doughnut chart."""
        self.env.cr.execute("""
            SELECT event_type, COUNT(*) AS count
            FROM pos_audit_event
            WHERE create_date BETWEEN %s AND %s
              AND company_id IN %s
            GROUP BY event_type
            ORDER BY count DESC
        """, (dt_from, dt_to, tuple(company_ids)))
        return self.env.cr.dictfetchall()

    def _get_events_by_risk(self, dt_from, dt_to, company_ids):
        """Events grouped by risk_level for horizontal bar chart."""
        self.env.cr.execute("""
            SELECT risk_level, COUNT(*) AS count,
                   COALESCE(AVG(risk_score), 0) AS avg_score
            FROM pos_audit_event
            WHERE create_date BETWEEN %s AND %s
              AND company_id IN %s
            GROUP BY risk_level
            ORDER BY
                CASE risk_level
                    WHEN 'critical' THEN 1
                    WHEN 'high' THEN 2
                    WHEN 'medium' THEN 3
                    WHEN 'low' THEN 4
                    ELSE 5
                END
        """, (dt_from, dt_to, tuple(company_ids)))
        return self.env.cr.dictfetchall()

    def _get_events_by_day(self, dt_from, dt_to, company_ids):
        """Events per day for line chart."""
        self.env.cr.execute("""
            SELECT
                to_char(create_date AT TIME ZONE 'UTC' AT TIME ZONE %s, 'YYYY-MM-DD') AS day,
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE risk_level IN ('high', 'critical')) AS risky
            FROM pos_audit_event
            WHERE create_date BETWEEN %s AND %s
              AND company_id IN %s
            GROUP BY day
            ORDER BY day
        """, (self._get_timezone(), dt_from, dt_to, tuple(company_ids)))
        return self.env.cr.dictfetchall()

    def _get_events_by_user(self, dt_from, dt_to, company_ids):
        """Top 10 cashiers by total risk score."""
        self.env.cr.execute(f"""
            SELECT
                {CASHIER_NAME} AS user_name,
                COUNT(*) AS event_count,
                COALESCE(SUM(pae.risk_score), 0) AS total_score,
                COALESCE(AVG(pae.risk_score), 0) AS avg_score
            FROM pos_audit_event pae{CASHIER_JOIN}
            WHERE pae.create_date BETWEEN %s AND %s
              AND pae.company_id IN %s
            GROUP BY {CASHIER_GROUP}
            ORDER BY total_score DESC
            LIMIT 10
        """, (dt_from, dt_to, tuple(company_ids)))
        return self.env.cr.dictfetchall()

    def _get_top_products(self, dt_from, dt_to, company_ids):
        """Top 10 products involved in risky events."""
        lang = self.env.lang or 'en_US'
        self.env.cr.execute("""
            SELECT
                COALESCE(
                    pt.name->>%s,
                    (SELECT value FROM jsonb_each_text(pt.name) LIMIT 1),
                    'Unknown'
                ) AS product_name,
                COUNT(*) AS event_count,
                COALESCE(SUM(pae.risk_score), 0) AS total_score
            FROM pos_audit_event pae
            JOIN product_product pp ON pae.product_id = pp.id
            JOIN product_template pt ON pp.product_tmpl_id = pt.id
            WHERE pae.create_date BETWEEN %s AND %s
              AND pae.company_id IN %s
              AND pae.product_id IS NOT NULL
              AND pae.risk_score > 0
            GROUP BY pt.name
            ORDER BY total_score DESC
            LIMIT 10
        """, (lang, dt_from, dt_to, tuple(company_ids)))
        return self.env.cr.dictfetchall()

    def _get_integrity_status(self):
        """Last integrity check results from ICP."""
        ICP = self.env['ir.config_parameter'].sudo()
        try:
            tampered_count = int(ICP.get_param('pos_sentinel.last_tampered_count', '0'))
        except (ValueError, TypeError):
            tampered_count = 0
        last_check = ICP.get_param('pos_sentinel.last_integrity_check', '')
        # It runs every week: past that, a green light would certify nothing.
        overdue = not last_check or (
            fields.Datetime.now() - fields.Datetime.to_datetime(last_check) > timedelta(days=8))
        return {
            'last_check': last_check,
            'is_overdue': overdue,
            'tampered_count': tampered_count,
        }

    def _get_recent_critical(self, dt_from, dt_to, company_ids):
        """Last 20 critical/high risk events for the activity feed."""
        self.env.cr.execute(f"""
            SELECT
                pae.id,
                pae.event_type,
                pae.risk_level,
                pae.risk_score,
                pae.amount,
                pae.create_date,
                {CASHIER_NAME} AS user_name,
                pae.details
            FROM pos_audit_event pae{CASHIER_JOIN}
            WHERE pae.create_date BETWEEN %s AND %s
              AND pae.company_id IN %s
              AND pae.risk_level IN ('high', 'critical')
            ORDER BY pae.create_date DESC
            LIMIT 20
        """, (dt_from, dt_to, tuple(company_ids)))
        rows = self.env.cr.dictfetchall()
        for row in rows:
            if row.get('create_date'):
                row['create_date'] = fields.Datetime.to_string(row['create_date'])
        return rows

    def _get_heatmap_data(self, dt_from, dt_to, company_ids):
        """Risk heatmap: top 8 cashiers × 24 hours."""
        self.env.cr.execute(f"""
            SELECT
                {CASHIER_NAME} AS user_name,
                EXTRACT(HOUR FROM pae.create_date AT TIME ZONE 'UTC' AT TIME ZONE %s)::int AS hour,
                COUNT(*) AS event_count,
                COALESCE(SUM(pae.risk_score), 0) AS risk_sum
            FROM pos_audit_event pae{CASHIER_JOIN}
            WHERE pae.create_date BETWEEN %s AND %s
              AND pae.company_id IN %s
            GROUP BY {CASHIER_GROUP}, hour
            ORDER BY user_name, hour
        """, (self._get_timezone(), dt_from, dt_to, tuple(company_ids)))
        rows = self.env.cr.dictfetchall()
        for row in rows:
            row['risk_sum'] = float(row['risk_sum'])
            row['hour'] = int(row['hour'])
        user_totals = {}
        for row in rows:
            user_totals[row['user_name']] = user_totals.get(row['user_name'], 0) + row['risk_sum']
        top_users = sorted(user_totals.keys(), key=lambda u: user_totals[u], reverse=True)[:8]
        filtered = [r for r in rows if r['user_name'] in top_users]
        heatmap_max = max((r['risk_sum'] for r in filtered), default=1)
        return {
            'rows': filtered,
            'users': top_users,
            'max': float(heatmap_max),
        }
