from rest_framework import permissions
from django.utils import timezone
from datetime import timedelta


class IsAdminUser(permissions.BasePermission):
    """Check if user is an authenticated admin user"""
    def has_permission(self, request, view):
        return (
            request.user and 
            request.user.is_authenticated and 
            hasattr(request.user, 'admin_profile_rel') and
            request.user.admin_profile_rel.is_active
        )


class HasAdminPermission(permissions.BasePermission):
    """Check if admin user has specific permission"""
    # Default permissions - can be overridden by subclasses
    required_permissions = []
    
    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        
        try:
            admin_profile = request.user.admin_profile_rel
        except AttributeError:
            return False

        if not admin_profile.is_active:
            return False

        return admin_profile.has_any_permission(self.required_permissions)


def has_admin_permission(*perms):
    """Factory function to create a permission class with specific permissions"""
    class DynamicHasAdminPermission(HasAdminPermission):
        required_permissions = list(perms)
    return DynamicHasAdminPermission


class IsSuperUser(permissions.BasePermission):
    """Only superusers can manage admin groups/users"""
    def has_permission(self, request, view):
        return request.user and request.user.is_superuser


class AdminAuthenticationBackend:
    """
    Separate authentication for admin users.
    Uses email + password, checks AdminUser.is_active, handles lockout.
    """
    def authenticate(self, request, username=None, password=None, **kwargs):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        
        try:
            # Admin users login with email
            user = User.objects.get(email__iexact=username, is_admin_user=True)
        except User.DoesNotExist:
            return None

        # Check admin profile exists and is active
        try:
            admin_profile = user.admin_profile_rel
        except AttributeError:
            return None

        if not admin_profile.is_active:
            return None

        # Check lockout
        if admin_profile.locked_until and admin_profile.locked_until > timezone.now():
            return None

        if user.check_password(password):
            # Reset failed attempts on success
            admin_profile.failed_login_attempts = 0
            admin_profile.locked_until = None
            admin_profile.last_login_ip = self.get_client_ip(request)
            admin_profile.save(update_fields=[
                'failed_login_attempts', 'locked_until', 'last_login_ip'
            ])
            return user

        # Increment failed attempts
        admin_profile.failed_login_attempts += 1
        if admin_profile.failed_login_attempts >= 5:
            admin_profile.locked_until = timezone.now() + timedelta(minutes=30)
        admin_profile.save(update_fields=['failed_login_attempts', 'locked_until'])
        return None

    def get_client_ip(self, request):
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            return x_forwarded_for.split(',')[0].strip()
        return request.META.get('REMOTE_ADDR')