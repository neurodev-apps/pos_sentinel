# -*- coding: utf-8 -*-

from psycopg2.extras import Json

from odoo import SUPERUSER_ID, api
from odoo.addons.pos_sentinel import give_first_role

# Texts of the alert email that change: the name of the employee at the till, the time
# of the user and the readable name of the event.
TEMPLATE_FIXES = [
    ("object.user_id.name or '—'", "object.employee_id.name or object.user_id.name or '—'"),
    ('t-out="object.create_date"', 't-out="format_datetime(object.create_date, tz=object.user_id.tz or \'UTC\')"'),
    ("dict(object._fields['event_type'].selection).get(object.event_type, object.event_type)",
     'object._get_event_type_label()'),
    ('{{ object.event_type }}', '{{ object._get_event_type_label() }}'),
]


def _fixed(translations):
    for lang, text in (translations or {}).items():
        for wrong, right in TEMPLATE_FIXES:
            if right not in text:
                text = text.replace(wrong, right)
        translations[lang] = text
    return Json(translations) if translations else None


def migrate(cr, version):
    # Give the events already signed the IDs that their signature covers. Until now
    # they were read from the links to the session and the order, which become empty
    # when the session or the order is deleted.
    cr.execute("""
        UPDATE pos_audit_event
           SET signed_session_id = COALESCE(pos_session_id, 0),
               signed_order_id = COALESCE(pos_order_id, 0)
         WHERE signed_order_id IS NULL
    """)

    # The default rules belonged to the first company, and the events of the others
    # had no score. Now they are global, unless another company has rules of its own.
    cr.execute("""
        UPDATE pos_scoring_rule rule
           SET company_id = NULL
          FROM ir_model_data data
         WHERE data.module = 'pos_sentinel'
           AND data.model = 'pos.scoring.rule'
           AND data.res_id = rule.id
           AND NOT EXISTS (SELECT 1
                             FROM pos_scoring_rule other
                            WHERE other.company_id != rule.company_id)
    """)

    # Odoo leaves the template alone when it updates the module, and so do we with
    # whatever else the customer changed in it.
    cr.execute("""
        SELECT template.id, template.subject, template.body_html
          FROM mail_template template
          JOIN ir_model_data data ON data.model = 'mail.template' AND data.res_id = template.id
         WHERE data.module = 'pos_sentinel'
           AND data.name = 'email_template_pos_sentinel_alert'
    """)
    for template_id, subject, body in cr.fetchall():
        cr.execute(
            "UPDATE mail_template SET subject = %s, body_html = %s WHERE id = %s",
            [_fixed(subject), _fixed(body), template_id],
        )

    env = api.Environment(cr, SUPERUSER_ID, {})
    give_first_role(env)

    # Odoo turns off a scheduled action that fails several times in a row, whatever the
    # reason. The update turns the integrity check on again.
    cron = env.ref('pos_sentinel.cron_verify_integrity', raise_if_not_found=False)
    if cron and not cron.active:
        cron.active = True
