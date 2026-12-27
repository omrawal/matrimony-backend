from django.db import models
from django.utils import timezone
from django.contrib.auth.models import AbstractUser
from django.conf import settings
from django.core.validators import RegexValidator
from datetime import date, timedelta


class CustomUser(AbstractUser):
    GENDER_CHOICES = [
        ("male", "Male"),
        ("female", "Female"),
    ]
    COMPLEXION_CHOICES = [
        ("Fair", "Fair"),
        ("Wheatish", "Wheatish"),
        ("Dusky", "Dusky"),
        ("Dark", "Dark"),
    ]
    phone_regex = RegexValidator(
        regex=r"^\d{10}$", message="Phone number must be exactly 10 digits."
    )
    phone_number = models.CharField(
        validators=[phone_regex], max_length=10, unique=True, null=True, blank=True
    )

    # Override email to make it nullable for staff users
    email = models.EmailField(blank=True, null=True, unique=True)

    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    date_of_birth = models.DateField(null=True, blank=True)

    # --- Physical Attributes ---
    height = models.CharField(max_length=10, null=True, blank=True)  # e.g., "5'8"
    weight = models.IntegerField(null=True, blank=True)  # kg
    complexion = models.CharField(
        max_length=20, choices=COMPLEXION_CHOICES, null=True, blank=True
    )

    cast = models.CharField(max_length=100, null=True, blank=True)
    location = models.CharField(max_length=255, null=True, blank=True)
    gender = models.CharField(
        max_length=10, choices=GENDER_CHOICES, null=True, blank=True
    )

    pref_age_min = models.IntegerField(default=18)
    pref_age_max = models.IntegerField(default=40)
    pref_location = models.CharField(max_length=255, default="Any", blank=True)
    pref_cast = models.CharField(max_length=255, default="Any", blank=True)
    preferences = models.TextField(null=True, blank=True)  # Open text expectations

    bio = models.TextField(null=True, blank=True)
    is_verified = models.BooleanField(default=False)
    is_hidden = models.BooleanField(default=False)

    # --- Visibility Expiry Fields ---
    visibility_expires_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Profile will be hidden from search once this date passes. Admin can renew."
    )
    renewal_pending = models.BooleanField(
        default=False,
        help_text="Flagged when visibility has expired and is awaiting admin renewal."
    )

    time_of_birth = models.TimeField(null=True, blank=True)
    place_of_birth = models.CharField(max_length=255, null=True, blank=True)
    astrology = models.CharField(
        max_length=50, null=True, blank=True
    )  # e.g., Manglik, Shani
    diet = models.CharField(max_length=50, null=True, blank=True)  # e.g., Veg, Non-Veg
    drink = models.CharField(
        max_length=50, null=True, blank=True
    )  # e.g., Never, Occasionally
    mother_name = models.CharField(max_length=150, null=True, blank=True)
    father_name = models.CharField(max_length=150, null=True, blank=True)
    mother_occupation = models.CharField(max_length=150, null=True, blank=True)
    father_occupation = models.CharField(max_length=150, null=True, blank=True)
    siblings = models.CharField(max_length=255, null=True, blank=True)
    family_type = models.CharField(max_length=50, null=True, blank=True)
    family_values = models.CharField(max_length=50, null=True, blank=True)
    family_location = models.CharField(max_length=255, null=True, blank=True)
    mother_tongue = models.CharField(max_length=100, null=True, blank=True)

    mother_contact = models.CharField(max_length=15, null=True, blank=True)
    father_contact = models.CharField(max_length=15, null=True, blank=True)
    address = models.TextField(null=True, blank=True)

    education = models.CharField(max_length=255, null=True, blank=True)
    profession = models.CharField(max_length=255, null=True, blank=True)

    # Horoscope fields
    manglik = models.CharField(max_length=50, null=True, blank=True, default='any')
    shani = models.CharField(max_length=50, null=True, blank=True, default='any')

    # Physical attributes
    body_type = models.CharField(max_length=50, null=True, blank=True)
    marital_status = models.CharField(max_length=50, null=True, blank=True, default='never_married')

    # --- Consent ---
    terms_accepted_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Timestamp when the user accepted the Terms of Service and Privacy Policy."
    )

    # --- Admin User Fields ---
    is_admin_user = models.BooleanField(default=False)  # Distinguishes admin from candidate
    must_change_password = models.BooleanField(
        default=False,
        help_text="When True, the user must pick a new password on next login (temp-password flow).",
    )
    staff_username = models.CharField(
        max_length=150,
        null=True,
        blank=True,
        unique=True,
        help_text="Username in firstname_lastname format for staff login (e.g., john_doe, john_doe1)"
    )
    admin_profile = models.OneToOneField(
        'AdminUser',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='custom_admin_user'  # Changed related_name to resolve conflict
    )

    @property
    def age(self):
        """Dynamically calculates age based on DOB"""
        if self.date_of_birth:
            today = date.today()
            return (
                today.year
                - self.date_of_birth.year
                - (
                    (today.month, today.day)
                    < (self.date_of_birth.month, self.date_of_birth.day)
                )
            )
        return None

    def save(self, *args, **kwargs):
        is_new_user = self.pk is None

        if is_new_user and self.is_superuser:
            super().save(*args, **kwargs)
            return

        if is_new_user and not self.visibility_expires_at:
            self.visibility_expires_at = timezone.now() + timedelta(days=180)

        if is_new_user and not self.username:
            self.username = "TEMP_USER"

        if is_new_user and self.date_of_birth:
            calculated_age = self.age
            if calculated_age:
                self.pref_age_min = max(18, calculated_age - 5)
                self.pref_age_max = calculated_age + 5

        super().save(*args, **kwargs)

        if is_new_user and not self.is_superuser:
            self.username = f"BSS{self.pk:04d}"
            super().save(update_fields=["username"])

    def renew_visibility(self, days=180):
        expiry_base = max(self.visibility_expires_at or timezone.now(), timezone.now())
        self.visibility_expires_at = expiry_base + timedelta(days=days)
        self.renewal_pending = False
        self.save(update_fields=["visibility_expires_at", "renewal_pending"])
        return self.visibility_expires_at

    def __str__(self):
        f_name = self.first_name or ""
        l_name = self.last_name or ""
        name_str = f" ({f_name} {l_name})".strip()
        return f"{self.username}{name_str if f_name or l_name else ''}"


class ContactViewLog(models.Model):
    viewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contacts_viewed",
    )
    viewed_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="contact_viewers",
    )
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-timestamp"]


class ProfileViewLog(models.Model):
    visitor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="views_performed",
    )
    host = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="views_received",
    )
    # Changed from auto_now_add=True to explicit default for updates
    timestamp = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-timestamp"]
        # Enforces uniqueness at the database level
        constraints = [
            models.UniqueConstraint(
                fields=["visitor", "host"], name="unique_visitor_host_pair"
            )
        ]

    def __str__(self):
        return f"{self.visitor.username} viewed {self.host.username} last at {self.timestamp}"


class UserPhoto(models.Model):
    MODERATION_STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    
    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="photos"
    )
    image_url = models.URLField(max_length=500)
    public_id = models.CharField(
        max_length=255
    )  # Required to delete images from Cloudinary later
    is_profile_pic = models.BooleanField(default=False)
    moderation_status = models.CharField(
        max_length=20,
        choices=MODERATION_STATUS_CHOICES,
        default='pending'
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = [
            "-is_profile_pic",
            "-uploaded_at",
        ]  # Profile pic always appears first

    def __str__(self):
        return f"{self.user.username} - Photo"


class IDProof(models.Model):
    user = models.ForeignKey(
        CustomUser, related_name="id_proofs", on_delete=models.CASCADE
    )
    image_url = models.URLField(max_length=500, blank=True)
    public_id = models.CharField(max_length=255, blank=True)
    is_submitted = models.BooleanField(default=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"ID Proof for {self.user.email}"


class Shortlist(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="shortlisted_profiles",
    )
    shortlisted_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="shortlisted_by",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "shortlisted_user")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} shortlisted {self.shortlisted_user.username}"


class Interest(models.Model):
    STATUS_PENDING = "pending"
    STATUS_ACCEPTED = "accepted"
    STATUS_IGNORED = "ignored"
    STATUS_WITHDRAWN = "withdrawn"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_ACCEPTED, "Accepted"),
        (STATUS_IGNORED, "Ignored"),
        (STATUS_WITHDRAWN, "Withdrawn"),
    ]

    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="interests_sent",
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="interests_received",
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "recipient"],
                name="unique_interest_sender_recipient",
            )
        ]

    def __str__(self):
        return f"{self.sender.username} -> {self.recipient.username} ({self.status})"


class Report(models.Model):
    """User reports for inappropriate content/behavior"""
    REPORT_TYPES = [
        ('inappropriate_photos', 'Inappropriate Photos'),
        ('fake_profile', 'Fake Profile'),
        ('harassment', 'Harassment'),
        ('spam', 'Spam'),
        ('other', 'Other'),
    ]
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('reviewed', 'Reviewed'),
        ('resolved', 'Resolved'),
        ('dismissed', 'Dismissed'),
    ]
    
    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='reports_made'
    )
    reported_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='reports_received'
    )
    report_type = models.CharField(max_length=30, choices=REPORT_TYPES)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    admin_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reports_reviewed'
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Report by {self.reporter.username} on {self.reported_user.username}"


class SystemSetting(models.Model):
    """System-wide settings"""
    key = models.CharField(max_length=100, unique=True)
    value = models.JSONField()
    description = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='settings_updated'
    )

    class Meta:
        ordering = ['key']

    def __str__(self):
        return self.key


# =============================================================================
# RBAC Models (Admin Groups, Admin Users, Audit Logs)
# =============================================================================

class AdminGroup(models.Model):
    """IAM-like group for admin users"""
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    permissions = models.JSONField(default=list)  # List of permission strings
    is_system_group = models.BooleanField(default=False)  # Protected from deletion
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        'CustomUser', 
        on_delete=models.SET_NULL, 
        null=True, 
        related_name='created_admin_groups'
    )

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class AdminUser(models.Model):
    """Internal admin users (NOT matrimony candidates)"""
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='admin_profile_rel'  # Changed related_name to resolve conflict with CustomUser.admin_profile field
    )
    employee_id = models.CharField(max_length=50, unique=True)
    department = models.CharField(max_length=100, blank=True)
    groups = models.ManyToManyField(AdminGroup, related_name='admin_users', blank=True)
    is_active = models.BooleanField(default=True)
    last_login_ip = models.GenericIPAddressField(null=True, blank=True)
    password_changed_at = models.DateTimeField(null=True, blank=True)
    failed_login_attempts = models.IntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        'CustomUser',
        on_delete=models.SET_NULL,
        null=True,
        related_name='created_admin_users'
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} ({self.employee_id})"

    def get_all_permissions(self):
        """Get all permissions from assigned groups"""
        perms = set()
        for group in self.groups.all():
            perms.update(group.permissions)
        return list(perms)

    def has_permission(self, perm):
        """Check if user has specific permission"""
        return perm in self.get_all_permissions()

    def has_any_permission(self, perms):
        """Check if user has any of the permissions (supports wildcards)"""
        user_perms = set(self.get_all_permissions())
        # Check exact matches first
        if bool(user_perms.intersection(set(perms))):
            return True
        # Check wildcard matches
        for perm in perms:
            for user_perm in user_perms:
                if user_perm.endswith('.*'):
                    prefix = user_perm[:-2]  # Remove '.*'
                    if perm.startswith(prefix):
                        return True
        return False


class AdminAuditLog(models.Model):
    """Audit trail for all admin actions"""
    ACTION_TYPES = [
        ('create', 'Create'),
        ('update', 'Update'),
        ('delete', 'Delete'),
        ('view', 'View'),
        ('export', 'Export'),
        ('login', 'Login'),
        ('logout', 'Logout'),
        ('password_reset', 'Password Reset'),
        ('permission_change', 'Permission Change'),
        ('group_assignment', 'Group Assignment'),
    ]

    admin_user = models.ForeignKey(
        AdminUser,
        on_delete=models.SET_NULL,
        null=True,
        related_name='audit_logs'
    )
    action = models.CharField(max_length=30, choices=ACTION_TYPES)
    resource_type = models.CharField(max_length=50)  # e.g., 'user', 'photo', 'admin_group'
    resource_id = models.CharField(max_length=100, blank=True)
    resource_repr = models.CharField(max_length=255, blank=True)  # Human-readable
    changes = models.JSONField(default=dict, blank=True)  # Before/after diff
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['admin_user', '-timestamp']),
            models.Index(fields=['resource_type', 'resource_id']),
            models.Index(fields=['action', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.admin_user} - {self.action} - {self.resource_type}:{self.resource_id}"


class Event(models.Model):
    """Gallery events with photos - admin managed, public display"""
    event_date = models.DateField(help_text="Date of the event")
    event_title = models.CharField(max_length=200, help_text="Title of the event")
    description = models.TextField(blank=True, help_text="Optional description of the event")

    # Cloudinary URLs - up to 5 photos per event
    photo_urls = models.JSONField(
        default=list, blank=True, help_text="List of up to 5 Cloudinary photo URLs"
    )

    # Admin-selected thumbnail URL (falls back to first photo when empty)
    thumbnail_url = models.URLField(
        max_length=500, blank=True, help_text="Selected thumbnail photo URL"
    )

    # Soft delete
    is_active = models.BooleanField(default=True, help_text="False for soft delete")

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-event_date', '-created_at']
        verbose_name = "Event"
        verbose_name_plural = "Events"

    def __str__(self):
        return f"{self.event_title} - {self.event_date}"

    def get_thumbnail_url(self):
        """Get the thumbnail URL or first photo URL if no thumbnail selected"""
        if self.thumbnail_url:
            return self.thumbnail_url
        if self.photo_urls:
            return self.photo_urls[0]
        return None


class SuccessStory(models.Model):
    """Success stories of marriages - admin managed, public display"""
    date = models.DateField(help_text="Date of marriage/engagement")
    male_name = models.CharField(max_length=150, help_text="Male candidate name")
    male_title = models.CharField(max_length=200, help_text="Male candidate's profession/title")
    female_name = models.CharField(max_length=150, help_text="Female candidate name")
    female_title = models.CharField(max_length=200, help_text="Female candidate's profession/title")

    # Couple photo URL
    photo_url = models.URLField(
        max_length=500, blank=True, help_text="Couple photo URL"
    )

    # Photo type
    PHOTO_TYPE_CHOICES = [
        ('engagement', 'Engagement'),
        ('wedding', 'Wedding'),
    ]
    photo_type = models.CharField(max_length=20, choices=PHOTO_TYPE_CHOICES,
                                help_text="Type of ceremony shown in photo")

    # Soft delete
    is_active = models.BooleanField(default=True, help_text="False for soft delete")

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date', '-created_at']
        verbose_name = "Success Story"
        verbose_name_plural = "Success Stories"

    def __str__(self):
        return f"{self.male_name} & {self.female_name} - {self.date}"
