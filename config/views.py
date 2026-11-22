"""首页与系统内使用指南。"""

from __future__ import annotations

from django.shortcuts import render

from catalog.presentation import active_real_catalog
from management.models import HomeSlide
from planning.saved_places import saved_codes


def home(request):
    catalog = active_real_catalog()
    saved = saved_codes(request.user)
    featured = []
    if catalog:
        for place in sorted(catalog["attractions"], key=lambda p: ({"CS-REAL-24": 0, "CS-REAL-04": 1, "CS-REAL-32": 2}.get(p.code, 3), p.code))[:3]:
            featured.append({"place": place, "version": place.latest_version(), "saved": place.code in saved})
    slides = list(HomeSlide.objects.filter(enabled=True))
    if not slides:
        slides = [HomeSlide(image_key="changsha", name="长沙夜景")]
    return render(request, "home.html", {"featured": featured, "slides": slides})


def guide(request):
    """系统内「如何试用」：只读展示，访客可见，不做任何写入或外部调用。"""

    catalog = active_real_catalog()
    by_code = {
        place.code: place
        for place in (catalog["attractions"] if catalog else [])
    }
    recommended = []
    if "CS-REAL-26" in by_code and "CS-REAL-32" in by_code:
        recommended = [by_code["CS-REAL-26"], by_code["CS-REAL-32"]]
    return render(
        request,
        "guide.html",
        {
            "recommended_real_places": recommended,
            "recommended_real_catalog": catalog,
        },
    )
