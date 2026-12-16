"""Audit logging for admin and participant activity.

Logs are stored in the database (AdminAuditLog table) rather than flat
files: the admin UI needs filtering/pagination by actor, action, resource
and date range, which a DB with indexes on (admin_user, -timestamp),
(action, -timestamp) and (resource_type, resource_id) serves directly.
"Daily rolling" is handled by the timestamp index + date-range filters —
rows are naturally partitioned by day via timestamp__date queries, and old
rows can be archived/purged by date without touching code.
"""
import logging

from .models import AdminAuditLog

logger = logging.getLogger(__name__)


def get_client_ip(request):
    if request is None:
        return None
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        return x_forwarded_for.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def _admin_profile(user):
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    try:
        return user.admin_profile_rel
    except AttributeError:
        return None


def log_admin_action(request, action, resource_type, resource_id='',
                     resource_repr='', changes=None, metadata=None):
    """Record one admin action. Never raises — auditing must not break the request."""
    try:
        user = getattr(request, 'user', None)
        profile = _admin_profile(user)
        meta = dict(metadata or {})
        if user is not None and getattr(user, 'is_authenticated', False):
            meta.setdefault('actor_username', user.username)
            meta.setdefault('actor_name', user.get_full_name() or user.username)
            meta.setdefault('actor_email', user.email)
            meta.setdefault(
                'actor_type',
                'admin' if profile or user.is_staff or user.is_superuser else 'participant',
            )
        AdminAuditLog.objects.create(
            admin_user=profile,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id or ''),
            resource_repr=(resource_repr or '')[:255],
            changes=changes or {},
            ip_address=get_client_ip(request),
            user_agent=(request.META.get('HTTP_USER_AGENT', '')[:1000] if request else ''),
            metadata=meta,
        )
    except Exception:
        logger.exception('Failed to write audit log: %s %s', action, resource_type)


def log_participant_action(request, action, resource_type, resource_id='',
                           resource_repr='', changes=None, metadata=None):
    """Record participant (member) activity; admin_user stays null, actor in metadata."""
    meta = dict(metadata or {})
    user = getattr(request, 'user', None)
    is_admin = (
        user is not None
        and getattr(user, 'is_authenticated', False)
        and (_admin_profile(user) or user.is_staff or user.is_superuser)
    )
    meta.setdefault('actor_type', 'admin' if is_admin else 'participant')
    log_admin_action(request, action, resource_type, resource_id,
                     resource_repr, changes, meta)
