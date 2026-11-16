"""Read-only admin access to frozen experiment files; never executes a batch."""
import json
from pathlib import Path
from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import render

def batches():
    root=Path(settings.BASE_DIR)/'docs/实施/证据/T6-真实资料正式实验'
    return {p.name:p for p in root.iterdir() if p.is_dir() and not p.is_symlink()} if root.exists() else {}
def read(path):
    try:return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError,ValueError):raise Http404('批次记录不存在或不完整')
@staff_member_required
def index(request):
    rows=[]
    for name,path in batches().items():
        try:
            summary=read(path/'汇总.json');rows.append({'id':name,'summary':summary})
        except Http404:continue
    return render(request,'planning/validation_index.html',{'batches':rows})
@staff_member_required
def detail(request,batch_id):
    path=batches().get(batch_id)
    if path is None:raise Http404('批次不存在')
    step=read(path/'冻结-第一步-请求前.json');summary=read(path/'汇总.json')
    try:records=[json.loads(line) for line in (path/'逐条运行.jsonl').read_text(encoding='utf8').splitlines() if line.strip()]
    except (OSError,ValueError):raise Http404('运行记录不完整')
    rows=[r for r in records if r.get('kind')=='complete']
    tasks=sorted({r.get('task_id','') for r in rows}); task=request.GET.get('task','');seed=request.GET.get('seed','')
    if task:rows=[r for r in rows if r.get('task_id')==task]
    if seed:rows=[r for r in rows if str(r.get('seed'))==seed]
    pairs = {}
    for row in rows:
        pairs.setdefault((row.get('task_id'), str(row.get('seed'))), []).append(row)
    for pair in pairs.values():
        pair.sort(key=lambda row: {'random': 0, 'fixture': 1}.get(row.get('group'), 2))
    page = Paginator(list(pairs.values()), 10).get_page(request.GET.get('page', 1))
    query = request.GET.copy()
    query.pop('page', None)
    return render(request,'planning/validation_detail.html',{
        'batch_id':batch_id,'summary':summary,'step':step,'rows':rows,'tasks':tasks,'task':task,'seed':seed,
        'pair_page':page, 'pair_page_query':query.urlencode(),
    })
