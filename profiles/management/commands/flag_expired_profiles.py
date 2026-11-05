"""
Management command to flag profiles with expired visibility as renewal_pending.
Run this periodically (e.g., daily via cron) to keep the renewal_pending flag up to date.

Usage:
    python manage.py flag_expired_profiles [--days-before 7]
"""

from django.core.management.base import BaseCommand
from django.utils import timezone
from datetime import timedelta

from profiles.models import CustomUser


class Command(BaseCommand):
    help = "Flag profiles with expired or soon-to-expire visibility as renewal_pending."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days-before",
            type=int,
            default=7,
            help="Flag profiles expiring within this many days (default: 7).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show what would be updated without making changes.",
        )

    def handle(self, *args, **options):
        days_before = options["days_before"]
        dry_run = options["dry_run"]

        now = timezone.now()
        cutoff = now + timedelta(days=days_before)

        # Find verified, non-superuser profiles that:
        # 1. Have visibility_expires_at set
        # 2. Expire within the cutoff window
        # 3. Are not already flagged as renewal_pending
        queryset = CustomUser.objects.filter(
            is_verified=True,
            is_superuser=False,
            visibility_expires_at__isnull=False,
            visibility_expires_at__lte=cutoff,
            renewal_pending=False,
        )

        count = queryset.count()

        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY-RUN] Would flag {count} profile(s) as renewal_pending."
                )
            )
            for user in queryset[:10]:  # Show first 10
                expiry = user.visibility_expires_at.strftime("%Y-%m-%d")
                days_left = (user.visibility_expires_at - now).days
                self.stdout.write(
                    f"  - {user.username} ({user.first_name} {user.last_name}): "
                    f"expires {expiry} ({days_left} days)"
                )
            if count > 10:
                self.stdout.write(f"  ... and {count - 10} more")
            return

        # Update the flag
        updated = queryset.update(renewal_pending=True)

        self.stdout.write(
            self.style.SUCCESS(
                f"Successfully flagged {updated} profile(s) as renewal_pending."
            )
        )
