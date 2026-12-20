from rest_framework import permissions
from django.utils import timezone
from django.db.models import Q
from datetime import timedelta


def user_has_admin_permission(user, *perms):
    if not (
        user
        and user.is_authenticated
        and user.is_active
    ):
        return False
    if user.is_superuser:
        return True

    try:
        admin_profile = user.admin_profile_rel
    except AttributeError:
        return False
    return admin_profile.is_active and admin_profile.has_any_permission(perms)


def has_current_member_visibility(user):
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser or user.is_staff or user.is_admin_user:
        return True
    return (
        user.is_verified
        and not user.renewal_pending
        and user.visibility_expires_at is not None
        and user.visibility_expires_at >= timezone.now()
    )


class HasCurrentMemberVisibility(permissions.BasePermission):
    message = "Your profile must be approved and have an active renewal to view member profiles."

    def has_permission(self, request, view):
        return has_current_member_visibility(request.user)


class IsAdminUser(permissions.BasePermission):
    """Check if user is an authenticated admin user"""
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated or not user.is_active:
            return False
        if user.is_superuser:
            return True

        try:
            return user.admin_profile_rel.is_active
        except AttributeError:
            return False


class HasAdminPermission(permissions.BasePermission):
    """Check if admin user has specific permission"""
    # Default permissions - can be overridden by subclasses
    required_permissions = []
    
    def has_permission(self, request, view):
        return user_has_admin_permission(
            request.user,
            *self.get_required_permissions(request, view),
        )

    def get_required_permissions(self, request, view):
        return self.required_permissions


class VerificationActionPermission(HasAdminPermission):
    def get_required_permissions(self, request, view):
        action_permissions = {
            "approve": "verifications.approve",
            "reject": "verifications.reject",
        }
        permission = action_permissions.get(request.data.get("action"))
        return [permission] if permission else []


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
    Also supports firstname_lastname format for staff users.
    """
    def authenticate(self, request, username=None, password=None, **kwargs):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        
        user = None
        
        # Try email first (for superusers and admins with email)
        try:
            user = User.objects.get(
                Q(email__iexact=username)
                & Q(is_active=True)
                & (Q(is_admin_user=True) | Q(is_superuser=True))
            )
        except User.DoesNotExist:
            pass
        
        # If not found, try staff_username (firstname_lastname format)
        if not user:
            try:
                user = User.objects.get(staff_username__iexact=username, is_admin_user=True)
            except User.DoesNotExist:
                pass
        
        # If still not found, try firstname_lastname format for staff users
        if not user and '_' in username:
            # Check if it matches firstname_lastname pattern
            parts = username.split('_')
            if len(parts) >= 2:
                first_name = parts[0]
                last_name = '_'.join(parts[1:])  # Handle cases like firstname1_lastname
                try:
                    user = User.objects.get(
                        first_name__iexact=first_name,
                        last_name__iexact=last_name,
                        is_admin_user=True
                    )
                except User.DoesNotExist:
                    pass
                except User.MultipleObjectsReturned:
                    # If multiple matches, fall through to email check
                    pass
        
        if not user:
            return None

        if not user.is_active:
            return None

        # Django-created superusers do not have an AdminUser profile.
        try:
            admin_profile = user.admin_profile_rel
        except AttributeError:
            return user if user.is_superuser and user.check_password(password) else None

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