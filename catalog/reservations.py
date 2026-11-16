"""Official reservation destinations reviewed on 2026-11-11.

These links are presentation guidance. Visiting one never confirms a booking.
Keep booking links separate from immutable calculator data versions.
"""

OFFICIAL_RESERVATIONS = {
    "CS-REAL-04": {
        "url": "https://yuyues.hnmuseum.com/",
        "label": "去官网预约",
        "instruction": "选择参观日期和时段，按官网要求实名预约。",
        "source_url": "https://wwj.hunan.gov.cn/wwj/c100310/c100311/202307/t20230725_29409780.html",
    },
    "CS-REAL-07": {
        "url": "https://www.hndj.gov.cn/detail?id=21041290",
        "label": "查看官方联系方式",
        "instruction": "预约事宜请联系杨开慧纪念馆，0731-86430095。",
        "source_url": "https://www.hndj.gov.cn/detail?id=21041290",
    },
    "CS-REAL-21": {
        "url": "https://www.csm.hn.cn/cbo/page/home_bookingTicket.html",
        "label": "去官网预约",
        "instruction": "选择参观日期、时段和同行人，实名提交预约。",
        "source_url": "https://www.csm.hn.cn/cbo/page/home_bookingTicket.html",
    },
    "CS-REAL-22": {
        "url": "https://zrzyt.hunan.gov.cn/zrzyt/xxgk/tzgg/201904/t20190417_5316826.html",
        "label": "查看官方预约指引",
        "instruction": "微信搜索「湖南省地质博物馆」官方公众号，进入门票预约。",
        "source_url": "https://zrzyt.hunan.gov.cn/zrzyt/xxgk/tzgg/201904/t20190417_5316826.html",
    },
    "CS-REAL-24": {
        "url": "https://ylsy.hnu.edu.cn/wbly/cgdn/zxdp.htm",
        "label": "查看官方预约指引",
        "instruction": "微信搜索「岳麓书院」官方公众号，实名预约门票。",
        "source_url": "https://ylsy.hnu.edu.cn/wbly/cgdn/zxdp.htm",
    },
    "CS-REAL-26": {
        # Decoded from the ticketing_qrcode.png published on the official guide.
        "url": "https://www.hnmsg.net/default.php?mod=channel&channel_id=18&temp=card_list_18",
        "label": "去官网预约",
        "instruction": "在湖南美术馆官网选择展览和参观日期，按提示实名预约。",
        "source_url": "https://www.hnmsg.net/default.php?a=list&channel_id=18&mod=channel&sp=1&temp=channel_18",
    },
    "CS-REAL-30": {
        "url": "https://hn.rednet.cn/content/646849/83/13861124.html",
        "label": "查看景区预约指引",
        "instruction": "微信搜索「岳麓山 橘子洲旅游区」官方公众号，进入「景点预约」。",
        "source_url": "https://hn.rednet.cn/content/646849/83/13861124.html",
    },
}


def reservation_entry(place):
    if place.is_synthetic:
        return None
    return OFFICIAL_RESERVATIONS.get(place.code)
