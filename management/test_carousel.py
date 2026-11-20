from io import BytesIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import HomeSlide


class HomeCarouselTests(TestCase):
    def setUp(self):
        media = TemporaryDirectory()
        self.addCleanup(media.cleanup)
        settings = override_settings(MEDIA_ROOT=media.name)
        settings.enable()
        self.addCleanup(settings.disable)
        user = get_user_model()
        self.staff = user.objects.create_user("manager", is_staff=True)
        self.visitor = user.objects.create_user("visitor")
        self.list_url = reverse("management:home_slides")
        self.upload_url = reverse("management:home_slide_upload")

    def picture(self, image_format="PNG"):
        stream = BytesIO()
        Image.new("RGB", (30, 20), "blue").save(stream, image_format)
        return SimpleUploadedFile("photo.png", stream.getvalue())

    def upload(self):
        self.assertRedirects(self.client.post(self.upload_url, {
            "name": "河畔", "image": self.picture(),
        }), self.list_url)
        return HomeSlide.objects.get(builtin="")

    def test_default_order_and_fallback(self):
        response = self.client.get("/")
        self.assertEqual([s.builtin for s in response.context["slides"]], ["changsha", "academy", "museum"])
        self.assertContains(response, "data-carousel-prev")
        self.assertContains(response, "data-carousel-next")
        self.assertContains(response, "data-carousel-toggle", count=0)
        HomeSlide.objects.filter(builtin="museum").update(position=10)
        HomeSlide.objects.filter(builtin="academy").update(enabled=False)
        response = self.client.get("/")
        self.assertEqual([s.builtin for s in response.context["slides"]], ["changsha", "museum"])
        HomeSlide.objects.filter(builtin="changsha").update(enabled=False)
        response = self.client.get("/")
        self.assertContains(response, 'src="/static/travel/home-carousel/museum.webp"')
        self.assertNotContains(response, "data-carousel-prev")
        self.assertNotContains(response, "data-slide-url")
        HomeSlide.objects.update(enabled=False)
        response = self.client.get("/")
        self.assertContains(response, 'src="/static/travel/home-carousel/changsha.webp"')
        self.assertNotContains(response, "data-carousel-prev")
        self.assertNotContains(response, "data-slide-url")

    def test_admin_permissions_and_csrf(self):
        pk = HomeSlide.objects.first().pk
        urls = (self.list_url, self.upload_url, *(
            reverse(f"management:home_slide_{action}", args=[pk])
            for action in ("settings", "replace", "delete")
        ))
        for user in (None, self.visitor):
            if user:
                self.client.force_login(user)
            for url in urls:
                self.assertEqual(self.client.get(url).status_code, 302)
                self.assertEqual(self.client.post(url).status_code, 302)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)
        self.assertEqual(csrf_client.post(self.upload_url).status_code, 403)
        self.assertContains(csrf_client.get(reverse("management:overview")), self.list_url)

    def test_upload_replace_and_delete(self):
        self.client.force_login(self.staff)
        slide = self.upload()
        old_file = slide.image.name
        storage = slide.image.storage
        replace = reverse("management:home_slide_replace", args=[slide.pk])
        delete = reverse("management:home_slide_delete", args=[slide.pk])
        settings = reverse("management:home_slide_settings", args=[slide.pk])
        self.assertFalse(slide.enabled)
        self.assertContains(self.client.get(self.list_url), slide.url)
        self.assertEqual(self.client.get(slide.url).status_code, 200)
        self.assertEqual(Client().get(slide.url).status_code, 404)
        self.assertNotContains(self.client.get("/"), slide.url)

        bad = SimpleUploadedFile("fake.jpg", b"<svg/>", content_type="image/jpeg")
        response = self.client.post(replace, {"name": "替换", "image": bad})
        self.assertTrue(response.context["form"].errors["image"])
        slide.refresh_from_db()
        self.assertEqual(slide.image.name, old_file)
        self.assertTrue(storage.exists(old_file))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(replace, {"name": "替换", "image": self.picture("JPEG")})
        self.assertRedirects(response, self.list_url)
        slide.refresh_from_db()
        self.assertFalse(storage.exists(old_file))
        self.assertTrue(storage.exists(slide.image.name))
        self.assertFalse(slide.enabled)

        confirm = self.client.get(delete)
        self.assertContains(confirm, "永久删除")
        token = confirm.context["confirmation"]
        self.assertEqual(self.client.post(delete).status_code, 200)
        self.assertRedirects(self.client.post(settings, {"position": 0, "enabled": "on"}), self.list_url)
        self.assertEqual(self.client.get("/").context["slides"][0].pk, slide.pk)
        self.assertEqual(Client().get(slide.url).status_code, 200)
        self.assertEqual(self.client.post(delete, {"confirm": token}).status_code, 404)

        self.client.post(settings, {"position": 0})
        self.assertNotContains(self.client.get("/"), slide.url)
        confirm = self.client.get(delete)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(delete, {"confirm": confirm.context["confirmation"]})
        self.assertRedirects(response, self.list_url)
        self.assertFalse(storage.exists(slide.image.name))
        self.assertFalse(HomeSlide.objects.filter(pk=slide.pk).exists())

    def test_upload_limits_and_webp_conversion(self):
        self.client.force_login(self.staff)
        pixels = BytesIO()
        Image.new("1", (5000, 5000)).save(pixels, "PNG")
        for invalid, message in (
            (SimpleUploadedFile("large.png", b"x" * (12 * 1024 * 1024 + 1)), "12 MB"),
            (SimpleUploadedFile("large.png", pixels.getvalue()), "2400 万像素"),
        ):
            response = self.client.post(self.upload_url, {"name": "超限图片", "image": invalid})
            self.assertIn(message, response.context["form"].errors["image"][0])
        self.assertEqual(HomeSlide.objects.count(), 3)
        response = self.client.post(self.upload_url, {"name": "WebP", "image": self.picture("WEBP")})
        self.assertRedirects(response, self.list_url)
        slide = HomeSlide.objects.get(builtin="")
        self.assertRegex(slide.image.name, r"^home-carousel/[a-f0-9]{32}\.webp$")
        with slide.image.open("rb") as stored, Image.open(stored) as image:
            self.assertEqual(image.format, "WEBP")
            self.assertEqual(image.size, (30, 20))

    def test_invalid_upload_and_builtin_protection(self):
        self.client.force_login(self.staff)
        upload = SimpleUploadedFile("broken.webp", b"broken")
        response = self.client.post(self.upload_url, {"name": "坏图", "image": upload})
        self.assertTrue(response.context["form"].errors["image"])
        self.assertEqual(HomeSlide.objects.count(), 3)
        slide = HomeSlide.objects.first()
        slide.enabled = False
        slide.save(update_fields=["enabled"])
        for operation in ("replace", "delete"):
            url = reverse(f"management:home_slide_{operation}", args=[slide.pk])
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(url, {"confirm": "yes"}).status_code, 404)
