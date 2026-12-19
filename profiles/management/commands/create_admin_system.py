from django.core.management.base import BaseCommand
from django.contrib.auth import get_user_model
from profiles.models import AdminGroup, AdminUser

User = get_user_model()

DEFAULT_PERMISSIONS = {
    "Super Admins": [
        "users.*", "photos.*", "verifications.*", "renewals.*", "reports.*",
        "analytics.*", "admin_users.*", "admin_groups.*", "settings.*", "audit_logs.*"
    ],
    "Profile Managers": [
        "users.view", "users.edit", "users.create", "users.verify", "users.renew", "users.hide",
        "photos.view", "photos.approve", "photos.delete", "photos.set_profile",
        "verifications.view", "verifications.approve", "verifications.reject", "verifications.bulk",
        "renewals.view", "renewals.approve", "renewals.reject", "renewals.bulk",
    ],
    "Moderators": [
        "photos.view", "photos.approve", "photos.delete",
        "reports.view", "reports.resolve", "reports.dismiss",
        "verifications.view", "verifications.approve",
    ],
    "Profile Approvers": [
        "users.view", "verifications.view", "verifications.approve", "verifications.reject",
    ],
    "Photo Approvers": [
        "users.view", "photos.view", "photos.approve",
    ],
    "Staff Managers": [
        "admin_users.view", "admin_users.create", "admin_users.edit",
        "admin_users.delete", "admin_users.assign_group", "admin_users.reset_password",
    ],
    "Group Managers": [
        "admin_groups.view", "admin_groups.create", "admin_groups.edit",
        "admin_groups.delete", "admin_groups.clone",
    ],
    "Viewers": [
        "users.view", "photos.view", "verifications.view", "renewals.view",
        "reports.view", "analytics.view",
    ],
    "Support Agents": [
        "users.view", "users.view_contact", "photos.view",
        "reports.view", "reports.resolve",
        "renewals.view", "renewals.approve",
    ],
    "Analytics Team": [
        "analytics.view", "analytics.export", "analytics.realtime",
        "users.view", "reports.view",
    ],
}

DEFAULT_GROUPS = [
    {
        "name": "Super Admins",
        "description": "Full system access - reserved for superusers",
        "is_system_group": True,
    },
    {
        "name": "Profile Managers",
        "description": "Manage user profiles, verifications, photos, and renewals",
        "is_system_group": True,
    },
    {
        "name": "Moderators",
        "description": "Content moderation - photos, reports, verifications",
        "is_system_group": True,
    },
    {
        "name": "Profile Approvers",
        "description": "Review and approve or reject profile verifications",
        "is_system_group": True,
    },
    {
        "name": "Photo Approvers",
        "description": "Review and approve or reject profile photos",
        "is_system_group": True,
    },
    {
        "name": "Staff Managers",
        "description": "Create, edit, assign groups, and manage staff accounts",
        "is_system_group": True,
    },
    {
        "name": "Group Managers",
        "description": "Create and manage non-superuser permission groups",
        "is_system_group": True,
    },
    {
        "name": "Viewers",
        "description": "Read-only access to all admin features",
        "is_system_group": True,
    },
    {
        "name": "Support Agents",
        "description": "Customer support focused - view users, contacts, handle reports and renewals",
        "is_system_group": True,
    },
    {
        "name": "Analytics Team",
        "description": "Data and reporting access",
        "is_system_group": True,
    },
]


class Command(BaseCommand):
    help = 'Create default admin groups and optionally create a superuser admin profile'

    def add_arguments(self, parser):
        parser.add_argument(
            '--create-superuser',
            action='store_true',
            help='Create admin profile for existing superuser',
        )
        parser.add_argument(
            '--email',
            type=str,
            help='Email of superuser to create admin profile for',
        )
        parser.add_argument(
            '--employee-id',
            type=str,
            default='ADM001',
            help='Employee ID for the superuser admin profile',
        )

    def handle(self, *args, **options):
        self.stdout.write("Creating default admin groups...")
        
        for group_data in DEFAULT_GROUPS:
            group_name = group_data["name"]
            permissions = DEFAULT_PERMISSIONS.get(group_name, [])
            
            group, created = AdminGroup.objects.get_or_create(
                name=group_name,
                defaults={
                    "description": group_data["description"],
                    "permissions": permissions,
                    "is_system_group": group_data["is_system_group"],
                }
            )
            
            if created:
                self.stdout.write(
                    self.style.SUCCESS(f"Created group: {group_name} with {len(permissions)} permissions")
                )
            else:
                # Update permissions if group already exists
                group.permissions = permissions
                group.description = group_data["description"]
                group.is_system_group = group_data["is_system_group"]
                group.save()
                self.stdout.write(
                    self.style.WARNING(f"Updated group: {group_name} with {len(permissions)} permissions")
                )
        
        # Create admin profile for superuser if requested
        if options['create_superuser']:
            email = options['email']
            if not email:
                # Try to find any superuser
                superuser = User.objects.filter(is_superuser=True).first()
                if superuser:
                    email = superuser.email
                else:
                    self.stdout.write(
                        self.style.ERROR("No superuser found. Please create a superuser first or provide --email")
                    )
                    return
            
            try:
                user = User.objects.get(email__iexact=email, is_superuser=True)
            except User.DoesNotExist:
                self.stdout.write(
                    self.style.ERROR(f"Superuser with email {email} not found")
                )
                return
            
            # Check if admin profile already exists
            if hasattr(user, 'admin_profile'):
                self.stdout.write(
                    self.style.WARNING(f"Admin profile already exists for {user.email}")
                )
                return
            
            # Create admin profile
            admin_user = AdminUser.objects.create(
                user=user,
                employee_id=options['employee_id'],
                department="Administration",
                is_active=True,
                created_by=user,
            )
            
            # Assign to Super Admins group
            super_admin_group = AdminGroup.objects.get(name="Super Admins")
            admin_user.groups.add(super_admin_group)
            
            # Mark user as admin
            user.is_admin_user = True
            user.save(update_fields=['is_admin_user'])
            
            self.stdout.write(
                self.style.SUCCESS(f"Created admin profile for {user.email} with employee ID {options['employee_id']}")
            )
        
        self.stdout.write(self.style.SUCCESS("Admin system setup complete!"))