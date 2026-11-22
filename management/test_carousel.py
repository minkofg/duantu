from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import Client, TestCase
from django.urls import reverse

from catalog.media import PLACE_PHOTOS

from .carousel import GalleryForm
from .gallery import GALLERY
from .models import HomeSlide


class HomeCarouselTests(TestCase):
    def setUp(self):
        user = get_user_model()
        self.staff = user.objects.create_user("manager", is_staff=True)
        self.visitor = user.objects.create_user("visitor")
        self.inactive_staff = user.objects.create_user("inactive", is_staff=True, is_active=False)
        self.list_url = reverse("management:home_slides")
        self.create_url = reverse("management:home_slide_create")

    def slide_url(self, action, slide):
        return reverse(f"management:home_slide_{action}", args=[slide.pk])

    def test_seed_order_and_home_fallback(self):
        response = self.client.get("/")
        self.assertEqual(
            [(s.image_key, s.name, s.position, s.enabled) for s in response.context["slides"]],
            [("changsha", "长沙夜景", 10, True), ("academy", "书院", 20, True), ("museum", "博物馆", 30, True)],
        )
        self.assertContains(response, "data-carousel-prev")
        self.assertContains(response, "data-carousel-next")
        self.assertNotContains(response, "data-carousel-toggle")

        HomeSlide.objects.filter(image_key="museum").update(position=10)
        HomeSlide.objects.filter(image_key="academy").update(enabled=False)
        response = self.client.get("/")
        self.assertEqual([s.image_key for s in response.context["slides"]], ["changsha", "museum"])

        HomeSlide.objects.filter(image_key="changsha").update(enabled=False)
        response = self.client.get("/")
        self.assertContains(response, 'src="/static/travel/home-carousel/museum.webp"')
        self.assertNotContains(response, "data-carousel-prev")
        self.assertNotContains(response, "data-slide-url")

        HomeSlide.objects.update(enabled=False)
        for empty in (False, True):
            if empty:
                HomeSlide.objects.all().delete()
            with self.subTest(empty=empty):
                response = self.client.get("/")
                self.assertContains(response, 'src="/static/travel/home-carousel/changsha.webp"')
                self.assertNotContains(response, "data-carousel-prev")
                self.assertNotContains(response, "data-slide-url")

    def test_gallery_lists_all_34_approved_static_images(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.create_url)
        self.assertEqual(set(GALLERY), {"changsha", "academy", "museum"} | set(PLACE_PHOTOS))
        self.assertEqual(len(GALLERY), 34)
        self.assertEqual(len({photo.path for photo in GALLERY.values()}), 34)
        self.assertContains(response, 'name="image_key"', count=34)
        for key, photo in GALLERY.items():
            with self.subTest(key=key):
                self.assertIsNotNone(finders.find(photo.path))
                self.assertContains(response, photo.url)
                self.assertContains(response, f'value="{key}"')
                self.assertTrue(GalleryForm({"name": photo.name, "image_key": key}).is_valid())
        self.assertNotContains(response, 'type="file"')

    def test_unlisted_identifiers_rejected_on_add_and_replace(self):
        self.client.force_login(self.staff)
        slide = HomeSlide.objects.first()
        for url in (self.create_url, self.slide_url("replace", slide)):
            for value in ("", "CS-REAL-31", "../../outside.webp", GALLERY["museum"].path, "https://example.com/photo"):
                with self.subTest(url=url, value=value):
                    response = self.client.post(url, {"name": "非法图片", "image_key": value})
                    self.assertIn("image_key", response.context["form"].errors)
        slide.refresh_from_db()
        self.assertEqual(slide.image_key, "changsha")
        self.assertEqual(slide.name, "长沙夜景")
        self.assertEqual(HomeSlide.objects.count(), 3)
        self.assertEqual(self.client.get("/media/home-carousel/old.webp").status_code, 404)

    def test_staff_only_and_csrf_on_all_writes(self):
        slide = HomeSlide.objects.first()
        write_urls = [self.create_url] + [self.slide_url(action, slide) for action in ("settings", "replace", "delete")]
        for actor in (None, self.visitor, self.inactive_staff):
            if actor:
                self.client.force_login(actor)
            for url in (self.list_url, *write_urls):
                with self.subTest(actor=actor, url=url):
                    self.assertEqual(self.client.get(url).status_code, 302)
                    self.assertEqual(self.client.post(url).status_code, 302)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)
        self.assertContains(csrf_client.get(reverse("management:overview")), self.list_url)
        for url in write_urls:
            self.assertEqual(csrf_client.post(url).status_code, 403)
        self.assertEqual(csrf_client.post(self.list_url).status_code, 403)

    def test_seed_and_added_slides_can_be_replaced_edited_and_removed(self):
        self.client.force_login(self.staff)
        self.assertRedirects(self.client.post(self.create_url, {
            "name": "新图片", "image_key": "CS-REAL-04", "enabled": "on", "position": 0,
        }), self.list_url)
        added = HomeSlide.objects.get(name="新图片")
        self.assertFalse(added.enabled)
        self.assertEqual(added.position, 10)
        self.assertNotContains(self.client.get("/"), added.url)

        original = HomeSlide.objects.get(image_key="changsha")
        for slide, key in ((original, "CS-REAL-32"), (added, "CS-REAL-01")):
            with self.subTest(slide=slide.pk):
                replace = self.slide_url("replace", slide)
                delete = self.slide_url("delete", slide)
                settings = self.slide_url("settings", slide)
                original_file = Path(finders.find(slide.gallery_image.path))
                new_file = Path(finders.find(GALLERY[key].path))
                self.assertEqual(self.client.get(replace).context["form"].initial["image_key"], slide.image_key)
                self.assertRedirects(self.client.post(replace, {
                    "name": "图库新图", "image_key": key, "position": 99,
                }), self.list_url)
                slide.refresh_from_db()
                self.assertEqual((slide.name, slide.image_key, slide.position, slide.enabled),
                                 ("图库新图", key, 10, slide.pk == original.pk))
                self.assertTrue(original_file.is_file())

                self.assertRedirects(self.client.post(settings, {
                    "name": "首页首图", "position": 0, "enabled": "on", "image_key": "museum",
                }), self.list_url)
                slide.refresh_from_db()
                self.assertEqual((slide.name, slide.image_key, slide.position, slide.enabled), ("首页首图", key, 0, True))
                self.assertContains(self.client.get("/"), f'src="{slide.url}"')
                self.assertEqual(self.client.get(delete).status_code, 404)

                self.assertRedirects(self.client.post(settings, {"name": slide.name, "position": 0}), self.list_url)
                self.assertNotContains(self.client.get("/"), slide.url)
                confirm = self.client.get(delete)
                self.assertContains(confirm, "确认移出轮播")
                self.assertContains(self.client.post(delete, {"confirm": "invalid"}), "确认已失效")
                self.assertTrue(HomeSlide.objects.filter(pk=slide.pk).exists())
                before = new_file.read_bytes()
                self.assertRedirects(self.client.post(delete, {"confirm": confirm.context["confirmation"]}), self.list_url)
                self.assertFalse(HomeSlide.objects.filter(pk=slide.pk).exists())
                self.assertEqual(new_file.read_bytes(), before)

    def test_confirmation_rechecks_enabled_and_rejects_changed_image(self):
        self.client.force_login(self.staff)
        slide = HomeSlide.objects.get(image_key="museum")
        HomeSlide.objects.filter(pk=slide.pk).update(enabled=False)
        delete = self.slide_url("delete", slide)
        token = self.client.get(delete).context["confirmation"]
        HomeSlide.objects.filter(pk=slide.pk).update(enabled=True)
        self.assertEqual(self.client.post(delete, {"confirm": token}).status_code, 404)
        HomeSlide.objects.filter(pk=slide.pk).update(enabled=False, image_key="CS-REAL-32")
        self.assertContains(self.client.post(delete, {"confirm": token}), "确认已失效")
        self.assertTrue(HomeSlide.objects.filter(pk=slide.pk).exists())
