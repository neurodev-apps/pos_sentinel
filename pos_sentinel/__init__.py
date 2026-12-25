# -*- coding: utf-8 -*-

import secrets

from . import models
from . import wizard


def post_init_hook(env):
    """Create the secret that signs the events before the first one arrives."""
    from .models.pos_audit_engine import SALT_PARAM

    ICP = env['ir.config_parameter'].sudo()
    if not ICP.get_param(SALT_PARAM):
        ICP.set_param(SALT_PARAM, secrets.token_hex(32))
    give_first_role(env)


def give_first_role(env):
    """The menus show up only for those who have a role, and at first nobody has one.

    The administrator starts with it, and hands out the others.
    """
    admin = env.ref('base.user_admin', raise_if_not_found=False)
    taken = env.ref('pos_sentinel.group_pos_auditor').all_user_ids.filtered('active')
    if admin and not taken:
        env.ref('pos_sentinel.group_pos_security_manager').user_ids = [(4, admin.id)]


def uninstall_hook(env):
    """Clean up system parameters on uninstall."""
    ICP = env['ir.config_parameter'].sudo()
    for key in [
        'pos_sentinel.hash_salt',
        'pos_sentinel.last_integrity_check',
        'pos_sentinel.last_tampered_count',
        'pos_sentinel.retention_days',
        'pos_sentinel.threshold_low',
        'pos_sentinel.threshold_medium',
        'pos_sentinel.threshold_high',
        'pos_sentinel.threshold_critical',
    ]:
        ICP.set_param(key, '')
