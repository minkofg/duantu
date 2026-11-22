"""Short display copy; never changes source facts or planning conditions."""
from django import template

from catalog.media import place_photo

register = template.Library()
register.filter("place_photo", place_photo)

@register.filter
def travel_description(place):
    descriptions = {
        "CS-REAL-24": "走进岳麓书院，在古朴院落间感受长沙的书香与文化。",
        "CS-REAL-04": "把一天留给历史，在湖南博物院慢慢发现湖湘文化。",
        "CS-REAL-32": "在湖南烈士公园散步，安排一段亲近自然的城市闲暇。",
    }
    return place.summary or descriptions.get(place.code, "按自己的节奏探索这里，查看详情了解开放时间与参观安排。")

@register.filter
def destination_art(place):
    """Use the catalog categories to choose a decorative illustration."""
    if not place:
        return "forest"
    tags = {tag.slug for tag in place.tags.all()}
    if tags & {"主题娱乐", "亲子", "影像艺术"}:
        return "wheel"
    if tags & {"自然", "休闲", "园林", "湖景", "湿地", "动植物", "农业", "温泉休闲"}:
        return "forest"
    if tags & {"历史", "红色文化", "博物馆", "古镇文化", "教育文化", "宗教文化", "科普", "艺术"}:
        return "museum"
    return "forest"

@register.simple_tag
def route_atlas(payload):
    from maps.public_preview import build_public_preview

    return build_public_preview(payload, include_atlas=True)
