from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from django.core.files.storage import default_storage
from django.utils import timezone
from django.test import TestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from matrimony.settings import database_config_from_url, resolve_media_environment
from .models import (
    AdminAuditLog,
    AdminGroup,
    AdminUser,
    CustomUser,
    IDProof,
    Interest,
    ProfileViewLog,
    Shortlist,
    UserPhoto,
)
from .id_proofs import cloudinary_public_id
from .media_storage import private_id_proof_storage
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

    def test_database_urls_select_different_supported_engines(self):
        sqlite = database_config_from_url("sqlite:///db/dev.sqlite3")
        postgres = database_config_from_url(
            "postgresql://test-user:p%40ss@db.example:5432/matrimony?sslmode=require"
        )
        mysql = database_config_from_url("mysql://test-user:pass@db.example:3306/matrimony")

        self.assertEqual(sqlite["ENGINE"], "django.db.backends.sqlite3")
        self.assertEqual(postgres["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(postgres["PASSWORD"], "p@ss")
        self.assertEqual(postgres["OPTIONS"], {"sslmode": "require"})
        self.assertEqual(mysql["ENGINE"], "django.db.backends.mysql")

    def test_media_environment_is_independent_from_database_environment(self):
        self.assertEqual(resolve_media_environment("uat", "dev"), "uat")
        self.assertEqual(resolve_media_environment(None, "dev"), "local")
        self.assertEqual(resolve_media_environment(None, "uat"), "uat")

    def test_cloudinary_public_id_parser_handles_transformations_and_versions(self):
        image_url = (
            "https://res.cloudinary.com/demo/image/upload/c_fill,w_300/"
            "v1234567890/matrimony_profiles/id-card.jpg"
        )

        self.assertEqual(
            cloudinary_public_id(image_url, "demo"),
            "matrimony_profiles/id-card",
        )

    def test_onboarding_saves_id_proofs_separately_from_profile_photos(self):
        proof = IDProof.objects.create(
            user=self.candidate,
            public_id="matrimony_id_proofs/candidate-proof",
        )
        self.client.force_authenticate(self.candidate)

        response = self.client.post(
            "/api/complete-onboarding/",
            {
                "photos": ["/media/profiles/profile.jpg"],
                "id_proofs": [proof.pk],
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(self.candidate.id_proofs.values_list("public_id", flat=True)),
            ["matrimony_id_proofs/candidate-proof"],
        )
        proof.refresh_from_db()
        self.assertTrue(proof.is_submitted)
        profile_response = self.client.get("/api/me/")
        self.assertEqual(profile_response.data["verification_status"], "pending")
        self.assertEqual(
            list(self.candidate.photos.values_list("image_url", flat=True)),
            ["/media/profiles/profile.jpg"],
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="id_proof_submitted",
                resource_id=str(proof.pk),
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(metadata__event_type="profile_photo_uploaded").exists()
        )

    @patch(
        "cloudinary.uploader.upload",
        return_value={"public_id": "matrimony_id_proofs/candidate-proof"},
    )
    @override_settings(MEDIA_STORAGE="cloudinary", CLOUDINARY_ID_PROOF_FOLDER="matrimony_uat/id_proofs")
    def test_id_proof_upload_stores_private_asset_without_returning_public_url(self, upload):
        self.client.force_authenticate(self.candidate)

        response = self.client.post(
            "/api/cloudinary-upload/",
            {
                "file": SimpleUploadedFile(
                    "id-proof.jpg",
                    b"image-bytes",
                    content_type="image/jpeg",
                ),
                "purpose": "id_proof",
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, 201)
        upload.assert_called_once()
        self.assertEqual(upload.call_args.kwargs["type"], "authenticated")
        proof = IDProof.objects.get(user=self.candidate)
        self.assertEqual(response.data, {"id_proof_id": proof.pk})
        self.assertEqual(proof.public_id, "matrimony_id_proofs/candidate-proof")
        self.assertEqual(proof.image_url, "")
        self.assertFalse(proof.is_submitted)
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(proof.pk),
                metadata__event_type="id_proof_uploaded",
            ).exists()
        )

    def test_dev_uploads_use_local_public_and_private_storage(self):
        with TemporaryDirectory() as media_root, TemporaryDirectory() as private_root:
            with override_settings(
                MEDIA_STORAGE="local",
                MEDIA_ROOT=media_root,
                PRIVATE_ID_PROOFS_ROOT=Path(private_root),
            ):
                self.client.force_authenticate(self.candidate)
                proof_response = self.client.post(
                    "/api/cloudinary-upload/",
                    {
                        "file": SimpleUploadedFile(
                            "proof.png",
                            b"private-image",
                            content_type="image/png",
                        ),
                        "purpose": "id_proof",
                    },
                    format="multipart",
                )
                photo_response = self.client.post(
                    "/api/cloudinary-upload/",
                    {
                        "file": SimpleUploadedFile(
                            "profile.png",
                            b"profile-image",
                            content_type="image/png",
                        ),
                    },
                    format="multipart",
                )

                proof = IDProof.objects.get(pk=proof_response.data["id_proof_id"])
                self.assertEqual(proof_response.status_code, 201)
                self.assertTrue(private_id_proof_storage().exists(proof.public_id))
                self.assertFalse(default_storage.exists(proof.public_id))
                self.assertTrue(photo_response.data["secure_url"].startswith(
                    "http://testserver/media/profiles/"
                ))
                self.assertTrue(default_storage.exists(photo_response.data["public_id"]))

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
        proof = IDProof.objects.create(
            user=self.candidate,
            public_id="matrimony_id_proofs/candidate-proof",
        )

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/manage-users/")

        self.assertEqual(response.status_code, 200)
        candidate = next(user for user in response.data if user["id"] == self.candidate.id)
        self.assertEqual(
            candidate["id_proofs"],
            [{"id": proof.pk, "url": f"/api/admin/id-proofs/{proof.pk}/image/"}],
        )

    @patch(
        "profiles.views.cloudinary.utils.cloudinary_url",
        return_value=("https://cloudinary.example/authenticated-image", {}),
    )
    @patch("profiles.views.requests.get")
    @override_settings(MEDIA_STORAGE="cloudinary")
    def test_private_id_proof_image_requires_admin_access(self, get_image, cloudinary_url):
        proof = IDProof.objects.create(
            user=self.candidate,
            public_id="matrimony_id_proofs/candidate-proof",
        )
        image_response = Mock(
            ok=True,
            content=b"private-image",
            headers={"Content-Type": "image/jpeg"},
        )
        get_image.return_value = image_response
        image_path = f"/api/admin/id-proofs/{proof.pk}/image/"
        admin = CustomUser.objects.create_user(
            username="proof-admin",
            password="password123",
            email="proof-admin@example.com",
            first_name="Proof",
            last_name="Admin",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="PROOF-ADMIN")

        self.client.force_authenticate(self.candidate)
        denied = self.client.get(image_path)
        self.assertEqual(denied.status_code, 403)
        get_image.assert_not_called()

        self.client.force_authenticate(admin)
        allowed = self.client.get(image_path)

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.content, b"private-image")
        self.assertEqual(allowed["Cache-Control"], "private, no-store")
        cloudinary_url.assert_called_once_with(
            proof.public_id,
            resource_type="image",
            type="authenticated",
            secure=True,
            sign_url=True,
        )
        get_image.assert_called_once_with(
            "https://cloudinary.example/authenticated-image",
            timeout=(3, 20),
        )

    def test_opposite_gender_profile_view_does_not_expose_id_proofs(self):
        proof_url = "https://example.com/private-id-proof.jpg"
        IDProof.objects.create(user=self.candidate, image_url=proof_url)
        self.candidate.is_verified = True
        self.candidate.visibility_expires_at = timezone.now() + timedelta(days=180)
        self.candidate.save(update_fields=["is_verified", "visibility_expires_at"])
        viewer = CustomUser.objects.create_user(
            username="male-viewer",
            password="password123",
            email="male-viewer@example.com",
            first_name="Male",
            last_name="Viewer",
            gender="male",
            date_of_birth=date(1994, 1, 1),
        )
        self.client.force_authenticate(viewer)

        response = self.client.get(f"/api/users/{self.candidate.pk}/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id_proofs"], [])
        self.assertNotIn(proof_url, response.data.values())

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

        with (
            override_settings(MEDIA_STORAGE="cloudinary"),
            patch("profiles.views.cloudinary_public_id", return_value="source-photo"),
            patch(
                "cloudinary.uploader.upload",
                return_value={"public_id": "matrimony_id_proofs/moved-photo"},
            ),
            patch("cloudinary.uploader.destroy", return_value={"result": "ok"}),
        ):
            response = self.client.post(
                f"/api/admin/manage-users/{self.candidate.id}/photos/move-to-id-proof/",
                {"url": image_url},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(UserPhoto.objects.filter(pk=photo.pk).exists())
        self.assertTrue(
            IDProof.objects.filter(
                user=self.candidate,
                public_id="matrimony_id_proofs/moved-photo",
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="id_proof_uploaded",
                metadata__target_user_id=self.candidate.pk,
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="profile_photo_moved_to_id_proof",
                metadata__target_user_id=self.candidate.pk,
            ).exists()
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

    def test_admin_analytics_returns_live_profile_and_engagement_counts(self):
        admin = CustomUser.objects.create_user(
            username="analytics-admin",
            password="password123",
            is_admin_user=True,
        )
        AdminUser.objects.create(user=admin, employee_id="ANALYTICS-1")

        self.owner.visibility_expires_at = timezone.now() + timedelta(days=5)
        self.owner.cast = "Brahmin"
        self.owner.save(update_fields=["visibility_expires_at", "cast"])
        UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/pending.jpg",
            public_id="pending-photo",
            moderation_status="pending",
        )
        Shortlist.objects.create(user=self.viewer, shortlisted_user=self.owner)
        ProfileViewLog.objects.create(visitor=self.viewer, host=self.owner)

        self.client.force_authenticate(admin)
        response = self.client.get("/api/admin/analytics/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total_profiles"], 2)
        self.assertEqual(response.data["verified_profiles"], 1)
        self.assertEqual(response.data["visible_profiles"], 1)
        self.assertEqual(response.data["pending_verifications"], 1)
        self.assertEqual(response.data["pending_photos"], 1)
        self.assertEqual(response.data["renewals_due"], 1)
        self.assertEqual(response.data["active_shortlists"], 1)
        self.assertEqual(response.data["unique_profile_visitors"], 1)
        self.assertEqual(response.data["community_distribution"][0]["community"], "Brahmin")
        self.assertEqual(len(response.data["user_growth"]), 12)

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
        replacement = UserPhoto.objects.create(
            user=self.owner,
            image_url="https://example.com/approved-replacement.jpg",
            public_id="approved-replacement",
            moderation_status="approved",
        )
        response = self.client.post(
            "/api/me/photos/set-profile/",
            {"url": replacement.image_url},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            AdminAuditLog.objects.filter(
                metadata__event_type="profile_picture_changed",
                metadata__target_user_id=self.owner.pk,
            ).exists()
        )

    def test_photo_completion_counts_are_actual_and_private_to_profile_owner(self):
        self.owner.visibility_expires_at = timezone.now() + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])
        for index, photo_status in enumerate(("approved", "pending", "rejected"), start=1):
            UserPhoto.objects.create(
                user=self.owner,
                image_url=f"https://example.com/photo-{index}.jpg",
                public_id=f"photo-{index}",
                moderation_status=photo_status,
            )

        self.client.force_authenticate(self.owner)
        own_profile = self.client.get("/api/me/")
        self.assertEqual(
            own_profile.data["photo_summary"],
            {"approved": 1, "pending": 1, "rejected": 1, "total": 3},
        )

        self.client.force_authenticate(self.viewer)
        public_profile = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(public_profile.status_code, 200)
        self.assertNotIn("photo_summary", public_profile.data)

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

    def test_profile_deletion_is_audited_before_the_user_is_removed(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.delete(f"/api/users/{self.viewer.pk}/")

        self.assertEqual(response.status_code, 204)
        deletion_log = AdminAuditLog.objects.get(
            metadata__event_type="profile_deleted",
        )
        self.assertEqual(deletion_log.metadata["target_user_id"], self.viewer.pk)
        self.assertEqual(deletion_log.metadata["target_name"], "Profile Viewer")

    def test_contact_views_are_logged_once_and_visible_in_admin_milestones(self):
        self.owner.visibility_expires_at = timezone.now() + timedelta(days=30)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.viewer)
        first_response = self.client.get(f"/api/users/{self.owner.pk}/contact/")
        second_response = self.client.get(f"/api/users/{self.owner.pk}/contact/")
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            AdminAuditLog.objects.filter(metadata__event_type="contact_view").count(),
            1,
        )

        admin = CustomUser.objects.create_user(
            username="contact-audit-admin",
            password="password123",
            is_admin_user=True,
        )
        admin_profile = AdminUser.objects.create(user=admin, employee_id="CONTACT-1")
        audit_group = AdminGroup.objects.create(
            name="Contact audit viewer",
            permissions=["audit_logs.view"],
        )
        admin_profile.groups.add(audit_group)

        self.client.force_authenticate(admin)
        audit_response = self.client.get(
            "/api/admin/audit-logs/?event_type=contact_view"
        )

        self.assertEqual(audit_response.status_code, 200)
        logs = (
            audit_response.data.get("results", [])
            if isinstance(audit_response.data, dict)
            else audit_response.data
        )
        self.assertEqual(len(logs), 1)
        self.assertEqual(
            logs[0]["actor_display_name"],
            f"Profile Viewer ({self.viewer.username})",
        )
        self.assertEqual(
            logs[0]["target_label"],
            f"Profile Owner ({self.owner.username})",
        )

    def test_shortlist_add_and_remove_are_profile_milestones(self):
        self.owner.visibility_expires_at = timezone.now() + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])
        self.client.force_authenticate(self.viewer)

        added_response = self.client.post(f"/api/users/{self.owner.pk}/shortlist/")
        self.assertEqual(added_response.status_code, 200)
        self.assertEqual(added_response.data["status"], "added")
        profile_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertEqual(profile_response.status_code, 200)
        self.assertTrue(profile_response.data["is_shortlisted"])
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
        profile_response = self.client.get(f"/api/users/{self.owner.pk}/")
        self.assertFalse(profile_response.data["is_shortlisted"])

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
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(self.owner.pk),
                metadata__event_type="profile_edited_by_admin",
            ).exists()
        )

    def test_interest_acceptance_creates_mutual_match_and_audit_events(self):
        now = timezone.now()
        self.viewer.is_verified = True
        self.viewer.visibility_expires_at = now + timedelta(days=180)
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        self.owner.visibility_expires_at = now + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.viewer)
        sent = self.client.post(f"/api/users/{self.owner.pk}/interest/", {}, format="json")
        self.assertEqual(sent.status_code, 201)
        self.assertTrue(sent.data["created"])
        sent_again = self.client.post(f"/api/users/{self.owner.pk}/interest/", {}, format="json")
        self.assertEqual(sent_again.status_code, 200)
        self.assertFalse(sent_again.data["created"])

        self.client.force_authenticate(self.owner)
        reverse_sent = self.client.post(
            f"/api/users/{self.viewer.pk}/interest/",
            {},
            format="json",
        )
        self.assertEqual(reverse_sent.status_code, 201)
        received = self.client.get("/api/me/interests/received/")
        self.assertEqual(received.status_code, 200)
        self.assertEqual(len(received.data), 1)
        self.assertEqual(received.data[0]["sender_details"]["id"], self.viewer.pk)

        accepted = self.client.post(
            f"/api/interests/{sent.data['id']}/respond/",
            {"action": "accept"},
            format="json",
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(accepted.data["mutual_match"])
        self.assertEqual(
            Interest.objects.filter(status=Interest.STATUS_ACCEPTED).count(),
            2,
        )

        for participant, counterpart in (
            (self.owner, self.viewer),
            (self.viewer, self.owner),
        ):
            self.client.force_authenticate(participant)
            matches = self.client.get("/api/me/interests/matches/")
            self.assertEqual(matches.status_code, 200)
            self.assertEqual([match["id"] for match in matches.data], [counterpart.pk])

        self.assertEqual(
            AdminAuditLog.objects.filter(metadata__event_type="interest_sent").count(),
            2,
        )
        accepted_log = AdminAuditLog.objects.get(metadata__event_type="interest_accepted")
        self.assertEqual(accepted_log.metadata["target_user_id"], self.viewer.pk)
        generic_log = AdminAuditLog.objects.create(
            action="view",
            resource_type="admin_users",
            metadata={"method": "GET"},
        )
        view = AdminAuditLogListView()
        view.request = SimpleNamespace(query_params={"scope": "milestones"})
        milestone_logs = view.get_queryset()
        self.assertIn(accepted_log, milestone_logs)
        self.assertNotIn(generic_log, milestone_logs)

    def test_ignored_interest_can_be_resent_and_is_audited(self):
        now = timezone.now()
        self.viewer.is_verified = True
        self.viewer.visibility_expires_at = now + timedelta(days=180)
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        self.owner.visibility_expires_at = now + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.owner)
        sent = self.client.post(f"/api/users/{self.viewer.pk}/interest/", {}, format="json")
        self.assertEqual(sent.status_code, 201)

        self.client.force_authenticate(self.viewer)
        ignored = self.client.post(
            f"/api/interests/{sent.data['id']}/respond/",
            {"action": "ignore"},
            format="json",
        )
        self.assertEqual(ignored.status_code, 200)
        self.assertEqual(ignored.data["status"], Interest.STATUS_IGNORED)
        self.assertEqual(self.client.get("/api/me/interests/received/").data, [])

        self.client.force_authenticate(self.owner)
        sent_list = self.client.get("/api/me/interests/sent/")
        self.assertEqual(sent_list.status_code, 200)
        self.assertEqual(sent_list.data[0]["status"], Interest.STATUS_IGNORED)
        state = self.client.get(f"/api/users/{self.viewer.pk}/interest/")
        self.assertEqual(state.data["status"], Interest.STATUS_IGNORED)

        resent = self.client.post(f"/api/users/{self.viewer.pk}/interest/", {}, format="json")
        self.assertEqual(resent.status_code, 201)
        self.assertTrue(resent.data["created"])
        self.assertEqual(
            Interest.objects.get(sender=self.owner, recipient=self.viewer).status,
            Interest.STATUS_PENDING,
        )
        self.assertEqual(AdminAuditLog.objects.filter(metadata__event_type="interest_sent").count(), 2)
        self.assertTrue(
            AdminAuditLog.objects.filter(metadata__event_type="interest_ignored").exists()
        )

    def test_withdrawing_interest_removes_it_from_recipient_inbox_and_is_audited(self):
        now = timezone.now()
        self.viewer.is_verified = True
        self.viewer.visibility_expires_at = now + timedelta(days=180)
        self.viewer.save(update_fields=["is_verified", "visibility_expires_at"])
        self.owner.visibility_expires_at = now + timedelta(days=180)
        self.owner.save(update_fields=["visibility_expires_at"])

        self.client.force_authenticate(self.viewer)
        sent = self.client.post(f"/api/users/{self.owner.pk}/interest/", {}, format="json")
        self.assertEqual(sent.status_code, 201)

        withdrawn = self.client.delete(f"/api/interests/{sent.data['id']}/")
        self.assertEqual(withdrawn.status_code, 204)
        self.assertEqual(
            Interest.objects.get(pk=sent.data["id"]).status,
            Interest.STATUS_WITHDRAWN,
        )

        self.client.force_authenticate(self.owner)
        self.assertEqual(self.client.get("/api/me/interests/received/").data, [])
        self.assertTrue(
            AdminAuditLog.objects.filter(metadata__event_type="interest_withdrawn").exists()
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
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(photo.pk),
                metadata__event_type="profile_photo_approved",
            ).exists()
        )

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
            public_id="matrimony_id_proofs/candidate-id",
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
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(selected.pk),
                metadata__event_type="profile_photo_approved",
            ).exists()
        )
        self.assertTrue(
            AdminAuditLog.objects.filter(
                resource_id=str(unselected.pk),
                metadata__event_type="profile_photo_rejected",
            ).exists()
        )
        self.assertTrue(
            IDProof.objects.filter(
                user=candidate,
                public_id="matrimony_id_proofs/candidate-id",
            ).exists()
        )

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
