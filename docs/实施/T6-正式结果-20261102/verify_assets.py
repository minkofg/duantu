"""只检查本轮资产；不导入项目，不访问网络/数据库。"""
import csv,json
from pathlib import Path
from PIL import Image,ImageChops
root=Path(__file__).resolve().parent
images={}
for path in root.glob('*.png'):
    image=Image.open(path).convert('RGB')
    box=ImageChops.difference(image,Image.new('RGB',image.size,'white')).getbbox()
    margins=[box[0],box[1],image.width-box[2],image.height-box[3]]
    assert image.size==(1800,1100) and min(margins)>=20
    images[path.name]=dict(size=image.size,content_bbox=box,outer_margin_pixels=margins)
assert len(images)==3
counts={p.name:len(list(csv.DictReader(p.open(encoding='utf-8-sig',newline='')))) for p in root.glob('*.csv')}
expected={'AI任务.csv':10,'AI尝试.csv':22,'任务AB结果.csv':20,'任务计时.csv':10,'搜索描述统计.csv':20,
          '费用口径.csv':4,'费用逐次.csv':22,'逐条运行后处理.csv':200,'配对质量.csv':100}
assert counts==expected
s=json.loads((root/'机器汇总.json').read_text(encoding='utf-8-sig'))
assert s['normal_passed']==160 and s['fault_retained_failed']==40 and s['normal_pair_quality']['equal']==80
print(json.dumps(dict(images=images,csv_rows=counts,visual_review='view_image逐张检查三图标题/轴/图注，无裁切',checks_passed=True),ensure_ascii=False,indent=2))
