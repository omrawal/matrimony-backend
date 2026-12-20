from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model
from django.db.models import Q

User = get_user_model()

class OmniAuthBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        # Build query dynamically to avoid matching on None/empty phone_number
        query = Q(username__iexact=username) | Q(email__iexact=username)
        if username:
            query |= Q(staff_username__iexact=username, is_admin_user=True)
        
        # Only add phone_number to query if username looks like a phone number (10 digits)
        if username and username.isdigit() and len(username) == 10:
            query |= Q(phone_number=username)
        
        try:
            user = User.objects.get(query)
        except User.DoesNotExist:
            return None
        except User.MultipleObjectsReturned:
            # Fallback: try exact match on username first, then email
            try:
                user = User.objects.get(username__iexact=username)
            except User.DoesNotExist:
                try:
                    user = User.objects.get(email__iexact=username)
                except User.DoesNotExist:
                    return None
                except User.MultipleObjectsReturned:
                    return None
            except User.MultipleObjectsReturned:
                return None

        # If user exists, check if the password is correct
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
            
        return None