from datetime import date, timedelta
from types import SimpleNamespace
from django.utils import timezone
from django.test import TestCase
from rest_framework.test import APIClient

from .models import AdminAuditLog, AdminGroup, AdminUser, CustomUser, IDProof, UserPhoto
from .views import AdminAuditLogListView, AdminAuditLogSerializer


class IDProofPersistenceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.candidate = CustomUser.objects.create_user(
            username="candidate",
            password="password123",
            first_name="Test",
            last_name="Candidate",
            gender="female",
            date_of_birth=date(1995, 1, 1),
        )

    def test_onboarding_saves_id_proofs_separately_from_profile_photos(self):
        self.client.force_authenticate(self.candidate)

        response = self.client.post(
            "/api/complete-onboarding/",
            {
                "photos": ["https://example.com/profile.jpg"],
                "id_proofs": ["https://example.com/id-proof.jpg"],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(self.candidate.id_proofs.values_list("image_url", flat=True)),
            ["https://example.com/id-proof.jpg"],
        )
        self.assertEqual(
            list(self.candidate.photos.values_list("image_url", flat=True)),
            ["https://example.com/profile.jpg"],
        )

    def test_admin_user_list_includes_saved_id_proofs(self):
        admin = CustomUser.objects.create_user(
            username="test-admin",
            password="password123",
            email="test-admin@example.com",
            first_name="Test",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="TEST-ADMIN")
        self.candidate.is_verified = True
        self.candidate.save(update_fields=["is_verified"])
        IDProof.objects.create(
            user=self.candidate, image_url="https://example.com/id-proof.jpg"
        )

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/manage-users/")

        self.assertEqual(response.status_code, 200)
        candidate = next(user for user in response.data if user["id"] == self.candidate.id)
        self.assertEqual(candidate["id_proofs"], ["https://example.com/id-proof.jpg"])

    def test_admin_can_move_misfiled_photo_to_private_id_proofs(self):
        admin = CustomUser.objects.create_user(
            username="test-admin",
            password="password123",
            email="test-admin@example.com",
            first_name="Test",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="TEST-ADMIN")
        image_url = "https://example.com/misfiled-id.jpg"
        photo = UserPhoto.objects.create(
            user=self.candidate, image_url=image_url, is_profile_pic=True
        )
        self.client.force_authenticate(admin)

        response = self.client.post(
            f"/api/admin/manage-users/{self.candidate.id}/photos/move-to-id-proof/",
            {"url": image_url},
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(UserPhoto.objects.filter(pk=photo.pk).exists())
        self.assertTrue(
            IDProof.objects.filter(user=self.candidate, image_url=image_url).exists()
        )


class ProfileWorkflowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = CustomUser.objects.create_user(
            username="profile-owner",
            password="password123",
            first_name="Profile",
            last_name="Owner",
            email="owner@example.com",
            gender="female",
            date_of_birth=date(1995, 1, 1),
            is_verified=True,
        )
        self.viewer = CustomUser.objects.create_user(
            username="profile-viewer",
            password="password123",
            first_name="Profile",
            last_name="Viewer",
            email="viewer@example.com",
            gender="male",
            date_of_birth=date(1994, 1, 1),
        )

    def test_registration_sets_180_day_visibility_and_records_milestone(self):
        response = self.client.post(
            "/api/users/",
            {
                "password": "password123",
                "email": "new-member@example.com",
                "first_name": "New",
                "last_name": "Member",
                "phone_number": "9876543210",
                "date_of_birth": "01/01/1995",
                "gender": "female",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        user = CustomUser.objects.get(pk=response.data["id"])
        expected_expiry = user.date_joined + timedelta(days=180)
        self.assertLessEqual(
            abs((user.visibility_expires_at - expected_expiry).total_seconds()), 2
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(user.pk),
                metadata__event_type="profile_registered",
            ).exists()
        )

    def test_pending_photos_are_not_public_and_cannot_be_selected_as_main(self):
        pending = UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/pending.jpg",
            public_id="pending-photo",
            is_profile_pic=True,
        )
        self.client.force_authenticate(self.viewer)
        response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["profile_picture"])
        self.assertEqual(response.data["album"], [])

        self.client.force_authenticate(self.owner)
        response = self.client.post(
            "/api/me/photos/set-profile/",
            {"url": pending.image_url},
            format="json",
        )
        self.assertEqual(response.status_code, 400)

        pending.moderation_status = "approved"
        pending.save(update_fields=["moderation_status"])
        response = self.client.post(
            "/api/me/photos/set-profile/",
            {"url": pending.image_url},
            format="json",
        )
        self.assertEqual(response.status_code, 200)

    def test_expired_profiles_are_not_available_to_members(self):
        self.owner.visibility_expires_at = timezone.now() - timedelta(days=1)
        self.owner.save(update_fields=["visibility_expires_at"])
        self.client.force_authenticate(self.viewer)

        response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(response.status_code, 404)

        response = self.client.get("/api/users/")
        visible_ids = [profile["id"] for profile in response.data]
        self.assertNotIn(self.owner.pk, visible_ids)

    def test_profile_views_and_member_edits_are_audited(self):
        self.client.force_authenticate(self.viewer)
        view_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(view_response.status_code, 200)
        edit_response = self.client.patch(
            "/api/me/",
            {"bio": "Updated by member"},
            format="json",
        )
        self.assertEqual(edit_response.status_code, 200)

        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_view",
            ).exists()
        )
        profile_view = AdminAuditLog.objects.get(
            resource_id=str(self.owner.pk),
            metadata__event_type="profile_view",
        )
        self.assertEqual(profile_view.metadata["target_username"], self.owner.username)
        self.assertEqual(profile_view.metadata["target_name"], self.owner.get_full_name())
        self.assertEqual(profile_view.metadata["actor_username"], self.viewer.username)
        serialized = AdminAuditLogSerializer(profile_view).data
        self.assertEqual(
            serialized["actor_display_name"],
            f"{self.viewer.get_full_name()} ({self.viewer.username})",
        )
        self.assertEqual(
            serialized["target_label"],
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.viewer.pk),
                metadata__event_type="profile_edited",
            ).exists()
        )

    def test_shortlist_add_and_remove_are_profile_milestones(self):
        self.client.force_authenticate(self.viewer)

        added_response = self.client.post(f"/api/users/{self.owner.pk}/shortlist/")
        self.assertEqual(added_response.status_code, 200)
        self.assertEqual(added_response.data["status"], "added")
        added_log = AdminAuditLog.objects.get(
            resource_id=str(self.owner.pk),
            metadata__event_type="profile_shortlisted",
        )
        self.assertEqual(added_log.metadata["actor_username"], self.viewer.username)
        self.assertEqual(added_log.metadata["target_username"], self.owner.username)
        self.assertEqual(
            added_log.resource_repr,
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )

        removed_response = self.client.post(f"/api/users/{self.owner.pk}/shortlist/")
        self.assertEqual(removed_response.status_code, 200)
        self.assertEqual(removed_response.data["status"], "removed")
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_unshortlisted",
            ).exists()
        )

    def test_legacy_shortlist_api_logs_appear_in_milestones(self):
        legacy_log = AdminAuditLog.objects.create(
            action="create",
            resource_type="shortlist",
            resource_id=str(self.owner.pk),
            resource_repr=f"shortlist {self.owner.pk}",
            metadata={
                "actor_type": "participant",
                "actor_username": self.viewer.username,
            },
        )
        view = AdminAuditLogListView()
        view.request = SimpleNamespace(query_params={"scope": "milestones"})

        self.assertIn(legacy_log, view.get_queryset())
        self.assertEqual(
            AdminAuditLogSerializer(legacy_log).data["target_label"],
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )

    def test_legacy_profile_view_log_resolves_names_without_showing_email(self):
        legacy_log = AdminAuditLog.objects.create(
            action="view",
            resource_type="profile",
            resource_id=str(self.owner.pk),
            resource_repr=f"{self.owner.username} ({self.owner.email})",
            metadata={
                "event_type": "profile_view",
                "actor_type": "participant",
                "actor_username": self.viewer.username,
            },
        )

        serialized = AdminAuditLogSerializer(legacy_log).data

        self.assertEqual(
            serialized["actor_display_name"],
            f"{self.viewer.get_full_name()} ({self.viewer.username})",
        )
        self.assertEqual(
            serialized["target_label"],
            f"{self.owner.get_full_name()} ({self.owner.username})",
        )
        self.assertNotIn(self.owner.email, serialized["target_label"])

    def test_admin_can_edit_full_profile_fields_and_change_visibility(self):
        admin = CustomUser.objects.create_user(
            username="manage-admin",
            password="password123",
            email="manage-admin@example.com",
            first_name="Manage",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="MANAGE-ADMIN")
        self.client.force_authenticate(admin)

        response = self.client.patch(
            f"/api/admin/manage-users/{self.owner.pk}/",
            {
                "gender": "female",
                "date_of_birth": "1994-02-03",
                "preferences": "Family-oriented",
                "mother_contact": "9876543210",
                "father_contact": "9876543211",
                "address": "123 Test Street",
                "mother_occupation": "Teacher",
                "family_location": "Mumbai",
                "is_hidden": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.preferences, "Family-oriented")
        self.assertEqual(self.owner.mother_contact, "9876543210")
        self.assertEqual(self.owner.address, "123 Test Street")
        self.assertTrue(self.owner.is_hidden)
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_visibility_changed",
            ).exists()
        )

    def test_admin_renewal_defaults_to_180_days_and_is_audited(self):
        admin = CustomUser.objects.create_user(
            username="renew-admin",
            password="password123",
            email="renew-admin@example.com",
            first_name="Renew",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="RENEW-ADMIN")
        self.owner.visibility_expires_at = timezone.now() - timedelta(days=4)
        self.owner.renewal_pending = True
        self.owner.save(update_fields=["visibility_expires_at", "renewal_pending"])
        self.client.force_authenticate(admin)

        response = self.client.post(f"/api/admin/renew-user/{self.owner.pk}/", {}, format="json")
        self.assertEqual(response.status_code, 200)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.renewal_pending)
        self.assertLessEqual(
            abs((self.owner.visibility_expires_at - (timezone.now() + timedelta(days=180))).total_seconds()),
            2,
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_renewed",
            ).exists()
        )

    def test_admin_photo_moderation_lists_owner_and_moderates_pending_upload(self):
        admin = CustomUser.objects.create_user(
            username="photo-admin",
            password="password123",
            email="photo-admin@example.com",
            first_name="Photo",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="PHOTO-ADMIN")
        group = AdminGroup.objects.create(
            name="Photo approver",
            permissions=["photos.approve"],
        )
        admin_profile.groups.add(group)
        photo = UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/moderation.jpg",
            public_id="moderation-photo",
        )
        self.client.force_authenticate(admin)

        response = self.client.get("/api/admin/photos/pending/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["image_url"], photo.image_url)
        self.assertEqual(response.data[0]["user_full_name"], "Profile Owner")
        self.assertEqual(response.data[0]["user_email"], self.owner.email)

        response = self.client.post(
            f"/api/admin/photos/{photo.pk}/moderate/",
            {"action": "approve"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        photo.refresh_from_db()
        self.assertEqual(photo.moderation_status, "approved")

        response = self.client.get("/api/admin/photos/pending/?status=approved")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["id"], photo.pk)

    def test_initial_profile_photos_are_reviewed_with_profile_not_content_queue(self):
        admin = CustomUser.objects.create_user(
            username="verification-admin",
            password="password123",
            email="verification-admin@example.com",
            first_name="Verification",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="VERIFY-ADMIN")
        candidate = CustomUser.objects.create_user(
            username="new-candidate",
            password="password123",
            first_name="New",
            last_name="Candidate",
            email="new-candidate@example.com",
            gender="female",
            date_of_birth=date(1995, 1, 1),
        )
        IDProof.objects.create(
            user=candidate,
            image_url="https://example.com/candidate-id.jpg",
        )
        selected = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/selected.jpg",
            public_id="selected",
            is_profile_pic=True,
        )
        unselected = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/unselected.jpg",
            public_id="unselected",
        )
        self.client.force_authenticate(admin)

        response = self.client.get("/api/admin/photos/pending/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

        response = self.client.get("/api/admin/pending-verifications/")
        self.assertEqual(response.status_code, 200)
        candidate_data = next(item for item in response.data if item["id"] == candidate.pk)
        self.assertEqual(
            set(candidate_data["profile_photos"]),
            {selected.image_url, unselected.image_url},
        )

        response = self.client.post(
            f"/api/admin/verify-user/{candidate.pk}/",
            {
                "action": "approve",
                "approved_photos": [selected.image_url],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        candidate.refresh_from_db()
        selected.refresh_from_db()
        self.assertTrue(candidate.is_verified)
        self.assertEqual(selected.moderation_status, "approved")
        self.assertFalse(UserPhoto.objects.filter(pk=unselected.pk).exists())

        response = self.client.post(
            f"/api/admin/verify-user/{candidate.pk}/",
            {"action": "approve", "approved_photos": [selected.image_url]},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(UserPhoto.objects.filter(pk=selected.pk).exists())

        updated_photo = UserPhoto.objects.create(
            user=candidate,
            image_url="https://example.com/updated.jpg",
            public_id="updated",
        )
        response = self.client.get("/api/admin/photos/pending/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.data], [updated_photo.pk])

    def test_admin_audit_view_defaults_to_profile_milestones(self):
        admin = CustomUser.objects.create_user(
            username="log-admin",
            password="password123",
            email="log-admin@example.com",
            first_name="Log",
            last_name="Admin",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="LOG-ADMIN")
        group = AdminGroup.objects.create(
            name="Audit viewer",
            permissions=["audit_logs.view"],
        )
        admin_profile.groups.add(group)
        AdminAuditLog.objects.create(
            action="view",
            resource_type="profile",
            resource_id=str(self.owner.pk),
            metadata={"event_type": "profile_view", "actor_type": "participant"},
        )
        AdminAuditLog.objects.create(
            action="view",
            resource_type="admin_users",
            resource_id="",
            metadata={"method": "GET"},
        )

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/audit-logs/")
        self.assertEqual(response.status_code, 200)
        default_logs = (
            response.data.get("results", [])
            if isinstance(response.data, dict)
            else response.data
        )
        self.assertEqual(len(default_logs), 1)

        response = self.client.get("/api/admin/audit-logs/?scope=all")
        self.assertEqual(response.status_code, 200)
        all_logs = (
            response.data.get("results", [])
            if isinstance(response.data, dict)
            else response.data
        )
        self.assertEqual(len(all_logs), 2)
