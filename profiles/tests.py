from datetime import date

from django.test import TestCase
from rest_framework.test import APIClient

from .models import AdminUser, CustomUser, IDProof, UserPhoto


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
