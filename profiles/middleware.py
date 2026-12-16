"""Audit middleware: records every admin-panel request and key participant
actions into AdminAuditLog, so the Audit Logs page shows complete activity
by every employee and every participant without per-view boilerplate.
"""
from .audit import log_admin_action

# Admin API prefixes -> (resource_type, action-by-method)
ADMIN_PREFIX = '/api/admin/'
# Participant actions worth auditing (method, path fragment)
PARTICIPANT_RULES = [
    ('POST', '/login/', 'login', 'auth'),
    ('POST', '/logout/', 'logout', 'auth'),
    ('POST', '/complete-onboarding/', 'update', 'user'),
    ('GET', '/contact/', 'view', 'contact'),
]


def _resource_from_path(path):
    parts = [p for p in path.split('/') if p]
    # ['api', 'admin', '<resource>', ...]
    if len(parts) >= 3:
        return parts[2].replace('-', '_')
    return 'admin'


def _action_for(method, path):
    if 'audit-logs' in path:
        return 'view'
    if 'export' in path:
        return 'export'
    if 'reset-password' in path:
        return 'password_reset'
    if 'change-password' in path:
        return 'password_reset'
    if 'unlock' in path:
        return 'update'
    if 'verify' in path or 'renew' in path or 'moderate' in path or 'resolve' in path:
        return 'update'
    if 'clone' in path:
        return 'create'
    if 'auth/login' in path:
        return 'login'
    if 'auth/logout' in path:
        return 'logout'
    return {'GET': 'view', 'POST': 'create', 'PUT': 'update',
            'PATCH': 'update', 'DELETE': 'delete'}.get(method, 'view')


class AuditLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        try:
            self._maybe_log(request, response)
        except Exception:
            pass  # auditing must never break a response
        return response

    def _maybe_log(self, request, response):
        path = request.path
        method = request.method
        user = getattr(request, 'user', None)
        if user is None or not getattr(user, 'is_authenticated', False):
            return
        if response.status_code >= 400:
            return

        if path.startswith(ADMIN_PREFIX):
            # Skip pure reads of the audit log itself to avoid noise loops,
            # but still record exports/filters usage via action=view below.
            if path.rstrip('/').endswith('audit-logs') and method == 'GET':
                return
            resource_type = _resource_from_path(path)
            action = _action_for(method, path)
            parts = [p for p in path.split('/') if p]
            resource_id = parts[3] if len(parts) > 3 and parts[3].isdigit() else ''
            log_admin_action(
                request, action, resource_type, resource_id,
                resource_repr=f'{resource_type} {resource_id}'.strip(),
                metadata={'method': method, 'path': path,
                          'status': response.status_code},
            )
            return

        for rule_method, fragment, action, resource_type in PARTICIPANT_RULES:
            if method == rule_method and fragment in path:
                parts = [p for p in path.split('/') if p]
                resource_id = ''
                for p in parts:
                    if p.isdigit():
                        resource_id = p
                        break
                if resource_type == 'user' and not resource_id:
                    resource_id = str(user.pk)
                log_admin_action(
                    request, action, resource_type, resource_id,
                    resource_repr=f'{resource_type} {resource_id}'.strip(),
                    metadata={'method': method, 'path': path,
                              'status': response.status_code,
                              **({'event_type': 'profile_edited'}
                                 if fragment == '/complete-onboarding/' else {}),
                              'actor_type': 'participant'},
                )
                return
