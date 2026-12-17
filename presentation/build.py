"""Local build of the Russian project defence. Run with presentation/build.sh."""
import io, json, math, sys, os, subprocess, zipfile, re
from pathlib import Path
from functools import lru_cache
from PIL import Image, ImageFont
from lxml import etree as ET
from pptx import Presentation
from pptx.util import Pt
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE, MSO_CONNECTOR
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR, MSO_AUTO_SIZE

P = Path(__file__).resolve().parent
L = P.parent/'.local'/'slides'
OUT = L/'test-build' if '--test' in sys.argv else P
OUT.mkdir(exist_ok=True)
data = json.loads((OUT/'data.json').read_text())
arc,live,checks = (data[k] for k in ('archive','live','checks'))
arc.setdefault('pairs',[])
arc.setdefault('comparable',False)
for fld in ['warm_s','p95_ms','errors_pct','up_s','down_s','segments','new_pod_bytes']:arc.setdefault(fld,None)
if isinstance(arc['new_pod_bytes'],dict):
    arc['new_pod_bytes']=sum(arc['new_pod_bytes'].values()) if arc['new_pod_bytes'] else None
arc['timeline']=[[r['t'],r['desired'],r['ready']] if isinstance(r,dict) else r for r in arc.get('timeline',[])]
live.setdefault('comparable',False)
live.setdefault('method','')
for fld in ['samples','p50_s','p95_s','start_s','stalls_pct']:live.setdefault(fld,None)
pairs,runs = arc['pairs'],live.get('runs',[])
if runs and 'p95Ms' in runs[0]:
    live['method']='timer'
    runs=[dict(profile='ll',p50_s=r['p50Ms']/1000,p95_s=r['p95Ms']/1000,
               start_s=r['startupMs']/1000,stalls_pct=r['stallPct']) for r in runs]
if (runs or pairs) and not (live.get('source') if runs else arc.get('source')):
    raise ValueError('Укажите источник для серии прогонов')

ui = (OUT/'ui.png' if '--test' in sys.argv and (OUT/'ui.png').exists() else L.parent/'ui.png')
for block in (arc,live):
    if any(v is not None and v != '' and v != [] and v is not False for k,v in block.items() if k not in ('source','method')):
        if not block.get('source'): raise ValueError('Укажите источник замеров в source')
for k,status in checks.items():
    if status not in ('pass','fail','not-run'): raise ValueError(k)
    if status!='not-run' and not data['evidence'].get(k) and not (arc if k in ['playback','restart','hpa','cooling','metrics_loss'] else live)['source']:
        raise ValueError(f'Нет источника для {k}')
def num(v,d=2):
    if v is None: return '—'
    return f'{v:.{d}f}'.rstrip('0').rstrip('.').replace('.',',') if d else str(round(v))
def delta(p):
    return 100*(1-p['dynamic_cpu_req_s']/p['static_cpu_req_s'])
def verdict(done,ok):
    return ('pass' if ok else 'fail') if done else 'not-run'
av=verdict(len(pairs)>=3 and arc['comparable'],all(
    p.get('scaling_verified',True) and p.get('static_slo_pass',True) and p.get('dynamic_slo_pass',True) and delta(p)>=20-1e-8 and max(p['static_p95_ms'],p['dynamic_p95_ms'])<=1000 and
    max(p['static_errors_pct'],p['dynamic_errors_pct'])<=1 for p in pairs))
profiles=['hls4','hls1','ll']
lv=verdict(live['method']=='optical' and live['comparable'] and
           all(sum(r['profile']==k for r in runs)>=3 for k in profiles),
           all((r['p95_s']>10 if r['profile']=='hls4' else
               r['p95_s']<=5 and r['start_s']<=3 and r['stalls_pct']<=1 if r['profile']=='ll' else True) for r in runs))
prs=Presentation()
prs.slide_width,prs.slide_height=Pt(960),Pt(540)
prs.core_properties.author='Ковалев Богдан, Максимов Артём, Потапов Матвей, Рабецкий Валерий'
prs.core_properties.title='Распределённый стриминговый архив'
prs.core_properties.subject='Эфир · EPIC-01 · группа 26227'
prs.core_properties.comments=''
navy='101B30'; sea='006858'; mint='57E6BC'; coral='FF805E'; red='BB3F22'
white='FFFFFF'; paper='F6F7F2'; ink='101B30'; gray='465568'; line='C8D1CF'
dull='BDC9D9'; rail='374760'; dark='182942'; soft='D9F5E9'; peach='FFE5D9'
def rgb(c): return RGBColor.from_string(c)
def style(shape,fill=None,stroke=None,sw=1):
    if fill: shape.fill.solid(); shape.fill.fore_color.rgb=rgb(fill)
    else: shape.fill.background()
    if stroke: shape.line.color.rgb=rgb(stroke);shape.line.width=Pt(sw)
    else: shape.line.fill.background()
    shape.shadow.inherit=False
    return shape
def box(x,y,w,h,fill,stroke=None,sw=1,kind=MSO_SHAPE.RECTANGLE):
    return style(s.shapes.add_shape(kind,Pt(x),Pt(y),Pt(w),Pt(h)),fill,stroke,sw)
def dot(x,y,r,fill,stroke=None,sw=1):
    return box(x-r,y-r,2*r,2*r,fill,stroke,sw,MSO_SHAPE.OVAL)
def path(points,c=None,stroke=None,sw=1,closed=True):
    a,b=points[0]
    f=s.shapes.build_freeform(Pt(a),Pt(b))
    f.add_line_segments([(Pt(x),Pt(y)) for x,y in points[1:]],close=closed)
    return style(f.convert_to_shape(),c,stroke,sw)
def rule(x,y,u,v,c=line,sw=1):
    a=s.shapes.add_connector(MSO_CONNECTOR.STRAIGHT,Pt(x),Pt(y),Pt(u),Pt(v))
    a.line.color.rgb=rgb(c);a.line.width=Pt(sw)
def arr(x,y,w,c=sea):
    rule(x,y,x+w-5,y,c,1.8)
    path([(x+w,y),(x+w-7,y-4),(x+w-7,y+4)],c)
def group(start,name):
    objs=list(s.shapes)[start:]
    if len(objs)>1: s.shapes.add_group_shape(objs).name=name
def triangle(x,y,r,c):
    path([(x-r*.55,y-r),(x-r*.55,y+r),(x+r,y)],c)
def logo(x,y,c):
    n=len(s.shapes)
    for i,dy in enumerate([4,8,11,7,3]): box(x+5*i,y-dy,2.7,dy*2,c)
    group(n,'Знак «Эфир»')
@lru_cache(None)
def font(b):return ImageFont.truetype(str(L/'fonts'/('Bold.ttf' if b else 'Regular.ttf')),1000)
def t(x,y,w,value,size=16,c=ink,b=False,align='l',spacing=1.27):
    value=str(value)
    lines=value.split('\n')
    extent=max(font(b).getlength(v) for v in lines)/1000
    fs=min(size,round(w/max(extent,0.01)*0.964,1))
    if fs<size*.89: print(f'Подбор кегля {len(prs.slides)}: {size} -> {fs} {lines[0][:70]}')
    h=fs*(spacing*len(lines)+0.25)
    a=s.shapes.add_textbox(Pt(x),Pt(y),Pt(w),Pt(h))
    a.name=value.replace('\n',' ')[:80]
    f=a.text_frame
    f.auto_size=MSO_AUTO_SIZE.NONE; f.word_wrap=False; f.vertical_anchor=MSO_ANCHOR.TOP
    f.margin_top=f.margin_left=f.margin_right=f.margin_bottom=0
    for i,txt in enumerate(lines):
        p=f.add_paragraph() if i else f.paragraphs[0]
        p.alignment={'l':PP_ALIGN.LEFT,'r':PP_ALIGN.RIGHT,'c':PP_ALIGN.CENTER}[align]
        p.space_before=p.space_after=Pt(0); p.line_spacing=Pt(fs*spacing)
        r=p.add_run();r.text=txt;r.font.name='Manrope';r.font.size=Pt(fs)
        r.font.color.rgb=rgb(c);r.font.bold=b
        r._r.get_or_add_rPr().set('lang','ru-RU')
    return a
def page(section='',heading='',is_dark=False,footer='',app=False):
    global s,fg,sub,ac,hot,grid,bg
    s=prs.slides.add_slide(prs.slide_layouts[6])
    fg,sub,ac,hot,grid,bg=(white,dull,mint,coral,rail,navy) if is_dark else (ink,gray,sea,red,line,paper)
    s.background.fill.solid();s.background.fill.fore_color.rgb=rgb(bg)
    if not section:return
    logo(44,34,ac)
    t(77,23,80,'ЭФИР',14,fg,True)
    t(153,25,650,section.upper(),11.4,sub,True)
    i=len(prs.slides)
    t(810,22,106,f'А{i-12:02}' if app else f'{i:02}  /  12',13,sub,True,'r')
    t(43,60,875,heading,31,fg,True)
    rule(44,490,916,490,grid,.85)
    t(44,500,871,footer,11.3,sub,False)
def notes(txt):s.notes_slide.notes_text_frame.text=txt
def pic(file,x,y,w,h):
    with Image.open(file) as im: a,b=im.size
    scale=min(w/a,h/b)
    s.shapes.add_picture(str(file),Pt(x+(w-a*scale)/2),Pt(y+(h-b*scale)/2),Pt(a*scale),Pt(b*scale))
def state(x,y,w,status):
    col={'pass':ac,'fail':hot,'not-run':sub}[status]
    dot(x+4,y+11,3.8,col if status!='not-run' else None,col,1.4)
    t(x+16,y,w-16,status,14,col,True)
def source(block):
    return 'Данные · '+block['source'] if block.get('source') else ''
def stack(cx,cy,scale=1):
    n=len(s.shapes)
    def quad(i):
        x=cx+i*6*scale; y=cy-i*3.2*scale
        return [(x+u*scale,y+v*scale) for u,v in [(-116,-85),(69,-139),(69,87),(-116,141)]]
    for i in range(22,-1,-1):
        col=''.join(f'{round(a+(b-a)*i/22):02X}' for a,b in zip((83,230,187),(74,103,166)))
        path(quad(i),navy,col,1.3)
    path(quad(0),mint)
    path([(cx+u*scale,cy+v*scale) for u,v in [(-54,-55),(-54,63),(22,-18)]],navy)
    dot(cx+107*scale,cy-159*scale,16*scale,coral)
    group(n,'Архив и прямой эфир')

page(is_dark=True)
logo(47,48,mint)
t(82,34,168,'ЭФИР',18,white,True)
t(640,36,275,'EPIC-01     /     ГРУППА 26227',13,dull,True,'r')
stack(704,266,0.94)
t(43,110,526,'Распределённый\nстриминговый\nархив',51,white,True,spacing=1.14)
t(46,318,506,'Как выдавать записи по спросу\nи сократить задержку прямого эфира',21,mint,False)
rule(45,422,915,422,rail)
for j,name in enumerate(['Ковалев Богдан','Максимов Артём','Потапов Матвей','Рабецкий Валерий']):
    t(45+j*221,452,206,name,16,white,True)
notes('Мы показываем один сервис глазами двух зрителей. Первый открывает запись, которую давно никто не смотрел. Второй смотрит прямой эфир. У первого есть цена прогрева, у второго каждый лишний фрагмент в буфере увеличивает отставание от события.')

page('Постановка задачи','Что проверяем в архиве и в прямом эфире',footer='Пороговые значения заданы до эксперимента. Для архива оцениваем выдачу сегментов, для эфира — показ кадра на экране.')
for x,color,tag,query,big,desc,detail in [
 (44,ac,'ГИПОТЕЗА 1   /   АРХИВ','Можно ли освободить ресурсы,\nкогда интерес к записи падает?','≥ 20 %','снижения резерва CPU для выдачи','База — три пода на активную запись.\nВ обоих режимах p95 загрузки сегмента\nдо 1 с, доля ошибок до 1 %.'),
 (509,hot,'ГИПОТЕЗА 2   /   ЭФИР','Как сократить задержку эфира\nбез частых остановок у зрителя?','≤ 5 с','для p95 задержки от камеры до экрана','При LL-HLS ожидаем остановки до 1 %\nвремени и старт за 3 с или быстрее.\nДля HLS с сегментом 4 с ожидаем p95 > 10 с.')]:
    t(x,132,405,tag,13,color,True)
    t(x,164,407,query,19.5,fg,True)
    t(x,223,400,big,58,color,True)
    t(x,308,407,desc,17.2,fg,True)
    rule(x,354,x+401,354,grid)
    t(x,372,414,detail,16,sub)
rule(474,127,474,456,grid)
notes('По первой гипотезе мы меняем число подов только для активных записей. Считаем резерв CPU за весь период работы. По второй гипотезе проверяем задержку на готовом плеере. Даже если архив масштабируется идеально, это ничего не говорит о задержке трансляции.')

page('Обоснование решений','Что мы взяли из исследований',footer='[1–4] Полные ссылки в приложении. Наблюдения за короткими роликами на YouTube нельзя напрямую переносить на архив трансляций.')
for x,w,val in [(44,205,'ИСТОЧНИК'),(272,265,'НАБЛЮДЕНИЕ'),(592,325,'НАШЕ РЕШЕНИЕ')]: t(x,131,w,val,12,sub,True)
for j,(who,year,obs,decision) in enumerate([
    ('Cheng и соавт.','[2]   Замеры YouTube, 2013','Популярность роликов\nменяется со временем.','Выделяем ресурсы отдельно\nдля каждой записи.'),
    ('Lorido-Botrán и соавт.','[1]   Обзор, 2014','Реакция на порог нагрузки\nможет вызвать колебания.','Перед сокращением числа подов\nвыдерживаем паузу.'),
    ('Bentaleb и соавт.','[3]   Обзор, 2025','Плеер может получить часть\nсегмента до его завершения.','Сравниваем обычный HLS\nи LL-HLS с короткими частями.'),
    ('Seufert и соавт.','[4]   Обзор, 2015','Пауза во время просмотра\nособенно заметна зрителю.','Измеряем остановки отдельно\nот времени запуска плеера.')]):
    y=160+j*79
    rule(44,y,916,y,grid)
    t(44,y+13,211,who,16,fg,True)
    t(44,y+40,214,year,12.3,sub)
    t(272,y+13,260,obs,15.7,fg)
    arr(540,y+36,29,ac if j<2 else hot)
    t(592,y+13,327,decision,16.3,ac if j<2 else hot,True)
notes('Работа Cheng мотивирует неравномерную нагрузку. Мы не воспроизводим историческое распределение просмотров. Обзор автоскейлинга подсказывает простой пороговый способ управления. Из исследований эфира и качества просмотра следует, что уменьшать задержку без учёта остановок рискованно.')


page('Архитектура','Один плеер, два пути доставки',True,
     'Локальный стенд · Один узел Kubernetes, общий том origin в режиме чтения для подов выдачи. MediaMTX работает на хосте.')
def node(x,y,w,title,caption,color):
    n=len(s.shapes)
    box(x,y,w,74,dark)
    box(x,y,w,2.4,color)
    t(x+10,y+11,w-20,title,17,white,True,'c')
    t(x+9,y+40,w-18,caption,13.2,dull,False,'c')
    group(n,title)
for j,(y,label,color,blocks) in enumerate([
    (153,'АРХИВ   /   KUBERNETES',mint,[('Origin','HLS на томе'),('Поды выдачи','копия после SHA-256'),('Шлюз на Go','маршрут по ID')]),
    (325,'ПРЯМОЙ ЭФИР   /   БЕЗ ПРОМЕЖУТОЧНОГО КЭША',coral,[('FFmpeg','источник видео'),('MediaMTX','приём по RTMP'),('LL-HLS','сегменты и части')])]):
    t(44,y-29,610,label,12.5,color,True)
    for k,(title,desc) in enumerate(blocks):
        x=[44,266,488][k]
        node(x,y,180,title,desc,color)
        arr(x+185,y+37,32,color)
box(710,153,206,246,'1D3249')
box(710,153,206,3,mint);box(710,396,206,3,coral)
dot(813,229,35,mint);triangle(812,229,16,navy)
t(721,278,184,'«Эфир»',22,white,True,'c')
t(721,313,184,'hls.js в браузере',14.3,dull,False,'c')
t(44,238,640,'Go управляет прогревом. PostgreSQL хранит каталог и состояние операций.',14,dull)
t(44,420,871,'После завершения публикации Go-обработчик собирает HLS VOD и регистрирует видео.',16,white,True)
t(44,450,871,'Архивный HPA управляет подами выдачи записей. Эфир идёт напрямую с MediaMTX.',14.4,dull)
notes('Сверху показано движение видеоданных. Сервис на Go принимает запрос зрителя, управляет подготовкой записи и маршрутизирует сегменты. В пилоте поды читают файлы с общего постоянного тома. Это ограничивает опыт одним узлом. Внизу отдельный путь прямого эфира. Выбрали MediaMTX за встроенную выдачу LL-HLS и возможность записи fMP4.')

page('Демонстрация   /   Архив','Первый запрос запускает прогрев записи',footer='Ошибка проверки переводит запись в ERROR. После устранения причины оператор может повторить прогрев.')
if ui.exists():
    pic(ui,44,112,525,334)
    t(44,451,525,'«Эфир»    /    Плеер, каталог и состояние подов',13,sub,True)
else:
    for j,(id,title) in enumerate(zip('abc',['Северное сияние','Орбита','Прибой'])):
        file=L/(id+'.jpg')
        if not file.exists():
            subprocess.run(['ffmpeg','-loglevel','error','-i',str(L.parent/'fixtures'/id/'seg004.ts'),'-frames:v','1','-q:v','2',str(file)],check=True)
        if j==0: pic(file,44,126,444,250)
        else: pic(file,44,384,146,82) if j==1 else pic(file,198,384,146,82)
        x,y=[(56,335),(51,436),(205,436)][j]
        box(x,y,194 if j==0 else 106,29 if j==0 else 23,navy)
        t(x+7,y+3,180 if j==0 else 94,id.upper()+'   '+title,14 if j==0 else 11.6,white,True)
    t(357,390,136,'«Эфир»',19,ac,True)
    t(357,422,137,'HLS · 720p\nпо 60 секунд',12.6,sub)
xx=610 if ui.exists() else 548
for i,(state_name,desc) in enumerate([
    ('COLD', 'В каталоге есть запись.\nПоды выдачи ещё не нужны.'),
    ('WARMING', 'Копируем файлы с тома\nи сверяем SHA-256.'),
    ('HOT', 'После сигнала Ready плеер\nполучает плейлист и сегменты.'),
    ('COOLING', 'После простоя удаляем копии.\nИсходник остаётся в архиве.')]):
    yy=121+i*89
    if i<3: rule(xx,yy+15,xx,yy+103,'A3C9C0',1.8)
    dot(xx,yy+13,6,mint if i==2 else paper,ac,1.8)
    t(xx+21,yy,300,state_name,15.2,ac,True)
    t(xx+21,yy+25,891-xx,desc,15.3,fg)
notes('Открываем «Орбиту». Пока под готовит данные, API возвращает 202 и предлагает повторить запрос. Время прогрева считаем до получения первого сегмента. Показываем начало и конец записи, затем повторное открытие после охлаждения. При рестарте управления отдельно проверяем сохранность каталога и доступность видео.')

page('Динамический режим','Как Kubernetes подбирает число копий',footer=('При паузе Prometheus все три пода оставались готовы через 86 с, дольше порога простоя 75 с. Данные в приложении.' if checks['metrics_loss']=='pass' else 'При потере метрик нельзя считать спрос нулевым.'))
t(44,119,855,'В динамическом режиме у каждой активной записи свой Horizontal Pod Autoscaler (HPA).',17,sub)
for i,(x,w,title,desc) in enumerate([
    (44,240,'Шлюз','Считает запросы сегментов\nотдельно по каждой записи.'),
    (351,244,'Custom Metrics API','Передаёт суммарное число\nзапросов в секунду по ID.'),
    (662,254,'HPA','Сравнивает нагрузку с целью\nна под через AverageValue.')]):
    rule(x,179,x+w,179,ac,2)
    t(x,194,w,title,19,fg,True)
    t(x,231,w,desc,15.5,sub)
    if i!=2:arr(x+w+12,216,40,ac)
box(44,306,872,111,navy)
for x,name,desc,ct in [(64,'Холодная запись','Контроллер удаляет выдачу',0),(349,'Активная · static','Политика задаёт три пода',3),(631,'Активная · dynamic','HPA управляет 1–3 подами',1)]:
    t(x,318,262,name,16,white,True)
    for k in range(3):
        if ct==0: rule(x+k*24,364,x+17+k*24,364,rail,3)
        else: box(x+k*24,355,17,17,mint if k<ct else None,mint,1.3)
    t(x,383,260,desc,13.7,dull)
t(44,438,871,'В демо цель HPA равна 5 запросам/с на под. Для трёх пар выбрали 6 запросов/с.',16.7,ac,True)
notes('Контроллер создаёт ресурсы для активной записи и удаляет их при охлаждении. В динамическом режиме только Kubernetes HPA записывает число реплик. В объектной метрике Service передаём суммарный поток запросов, делим ровно один раз. Фиксируем desired, Ready, сегменты и байты на новой реплике. При ровном спросе получаем 5 запросов в секунду на запись. В парных опытах задаём цель на 20% выше. Удвоенный пик в 30 запросов в секунду выдержал и один под. Цель 6 задаёт политику, предел пропускной способности мы не нашли. Данные в reports/v10/calibration/calibration.json.')

# The short run and the paired validation protocol are distinct experiments.
page('Пилот   /   Нагрузка на архив','Как проверяем масштабирование «Орбиты»',footer='Условия пилота · HTTP через kubectl port-forward на 127.0.0.1. Генератор и кластер делят ресурсы хоста, что влияет на задержку.')
if not (L/'b.jpg').exists():
    subprocess.run(['ffmpeg','-loglevel','error','-i',str(L.parent/'fixtures/b/seg004.ts'),'-frames:v','1','-q:v','2',str(L/'b.jpg')],check=True)
pic(L/'b.jpg',44,132,403,226.69)
t(44,374,396,'B   /   «Орбита»',21,fg,True)
t(44,414,423,'Синтетическая запись HLS, 720p.\nК началу нагрузки готова одна реплика.',15.5,sub)
for j,(title,desc) in enumerate([
    ('30 клиентов на 60 секунд','Каждый запрашивает один сегмент раз в 2 с.\nВсе клиенты смотрят одну запись.'),
    ('Нативный HPA от 1 до 3 подов','Демонстрационная цель — 5 запросов в секунду\nна под. Проверяем трафик на новых репликах.'),
    ('Один узел k3d на этом компьютере','На хосте 12 потоков CPU и 15 GiB памяти.\nГенератор нагрузки запущен на том же хосте.')]):
    y=128+117*j
    rule(490,y,916,y,grid)
    t(490,y+11,423,title,19.5,ac,True)
    t(490,y+49,425,desc,15.2,fg)
notes('Нагрузку подаём на запись B «Орбита». Число клиентов и частота запросов задают профиль, фактическое число ответов определяем по журналу. Проверяем изменение числа готовых подов и наличие медиатрафика на новых репликах. В ускоренном показе стабилизация сокращения занимает 20 секунд, в парных опытах 120 секунд.')

def timeline(points):
    # Step lines use the real, potentially irregular timestamps.
    xs=[r[0] for r in points]
    if len(xs)<2 or any(a>=b for a,b in zip(xs,xs[1:])): raise ValueError('Нужны возрастающие отметки времени')
    def X(v):return 78+449*(v-xs[0])/(xs[-1]-xs[0])
    def Y(v):return 375-54*v
    start,end=arc.get('peak_start_s'),arc.get('peak_end_s')
    if start is not None and end is not None and xs[0]<=start<end<=xs[-1]:
        a,b=X(start),X(end)
        box(a,196,b-a,179,'203B4C')
        for x in (a,b): rule(x,196,x,375,'80A7BC',1)
        t(a,175,b-a,'Нагрузка',12.3,dull,True,'c')
    for i in range(4):
        t(42,Y(i)-10,24,i,12,dull,True,'r')
        rule(78,Y(i),527,Y(i),rail,.9)
    for i,v in enumerate([xs[0],(xs[0]+xs[-1])/2,xs[-1]]):
        t(X(v)-33,385,66,num(v,1)+' с',12,dull,False,'c')
    for idx,col,sw in [(1,coral,5),(2,mint,2.5)]:
        pts=[(X(xs[0]),Y(points[0][idx]))]
        for j,r in enumerate(points[1:]):
            pts.extend([(X(r[0]),Y(points[j][idx])),(X(r[0]),Y(r[idx]))])
        path(pts,None,col,sw,False)
        dot(*pts[-1],3.7,col)
    for x,color,name in [(44,coral,'Запрошено (desired)'),(298,mint,'Готово (Ready)')]:
        rule(x,161,x+22,161,color,3.8); t(x+31,150,191,name,14,white,True)
pilot=any(arc.get(k)!=None for k in ['p95_ms','errors_pct','segments','up_s','down_s','new_pod_bytes','warm_s']) or bool(arc['timeline'])
page('Эксперимент 1   /   Оценка','Как менялась выдача «Орбиты»' if pilot else ('Резерв CPU в парных прогонах' if pairs else 'Когда можно говорить об экономии'),True,
     (('¹ От начала нагрузки.   ² От окончания нагрузки.     /     '+source(arc)) if pilot else source(arc)) or 'Резерв CPU показывает, какую ёмкость можно освободить внутри кластера. Фактическое потребление CPU и стоимость считаем отдельно.')
if pilot:
    if arc['timeline']: timeline(arc['timeline'])
    else:
        t(44,147,445,'ПИЛОТНЫЙ ПРОГОН',13,mint,True)
        t(44,195,456,'30 клиентов смотрят\nодну запись в течение\n60 секунд.',31,fg,True)
        t(44,354,465,'Для вывода об экономии нужны сопоставимые\nпарные прогоны static и dynamic.',15.3,dull)
    if arc['timeline'] and all(arc.get(k) is None for k in ('warm_s','segments','p95_ms','errors_pct','up_s','down_s','new_pod_bytes')):
        t(570,177,349,'Максимум готовых подов',17,dull)
        t(570,216,349,max(v[2] for v in arc['timeline']),45,mint,True)
        t(570,303,351,'Для проверки выдачи на новой реплике\nсмотрим её счётчик байтов.',14,dull)
    row=0
    for label,k,u in [('Прогрев','warm_s',' с'),('Сегменты','segments',''),('p95 сегмента','p95_ms',' мс'),('Ошибки','errors_pct',' %'),('Рост¹','up_s',' с'),('Спад²','down_s',' с'),('Новые поды','new_pod_bytes',' Б')]:
        if arc[k] is None:continue
        y=146+row*39;row+=1
        rule(570,y,916,y,rail)
        t(571,y+6,161,label,15,dull)
        val=f"{arc[k]:,}".replace(',', ' ') if k=='new_pod_bytes' else num(arc[k],3)
        t(740,y+4,176,val+u,17,white,True,'r')
    t(44,438,722,'Проверка HPA  ·  рост, выдача сегментов новыми подами и спад',16,fg,True)
    state(793,439,120,checks['hpa'])
elif pairs:
    t(44,132,846,'Экономия резерва CPU на подах выдачи относительно static',19,dull)
    for j,p in enumerate(pairs[:3]):
        x=44+j*292
        t(x,200,246,f'ПАРА {j+1}',14,dull,True)
        t(x,235,264,num(delta(p))+' %',47,ac if delta(p)>=20-1e-8 else hot,True)
        t(x,325,264,'static  /  dynamic, vCPU·с',13.5,dull)
        t(x,350,264,num(p['static_cpu_req_s'])+'  /  '+num(p['dynamic_cpu_req_s']),17,white,True)
    t(44,432,677,'Все пары и качество выдачи в P1 приведены в приложении.',16,fg,True)
    state(793,432,120,av)
else:
    t(44,134,435,'РЕЗЕРВ ПОДОВ ВЫДАЧИ',13,mint,True)
    t(44,181,412,'CPU request',33,white,True)
    t(44,235,412,'× время жизни пода',27,mint,True)
    t(44,300,425,'Суммируем по всем подам в окне замера,\nвключая прогрев и завершение работы.\nЕдиница измерения — vCPU·с.',15.3,dull)
    rule(480,132,480,392,rail)
    for i,(tag,caption) in enumerate([('Сопоставимая работа','Сверяем успешные байты, запросы и ошибки.'),('Качество в обоих режимах','В P1 p95 сегмента ≤ 1 с и ошибки ≤ 1 %.'),('Снижение резерва от 20 %','Проверяем каждую из трёх пар прогонов.')]):
        y=131+i*90
        t(515,y,396,tag,18,white,True)
        t(515,y+32,404,caption,15,dull)
    rule(44,411,916,411,rail)
    t(44,435,692,'Парное сравнение static и dynamic',17,fg,True)
    state(791,437,125,av)
notes('Делим разность резервов static и dynamic на резерв static и выражаем результат в процентах. Для прозрачности проверяем критерий на каждой паре. Считаем время жизни пода целиком. Ready отражает готовность к обслуживанию, а сам факт выдачи подтверждают запросы и байты на новых подах. Вывод о цене требует отдельной модели тарификации.')


def show_protocol(appendix=False):
    page('Приложение   /   Протокол V-10' if appendix else 'Эксперимент 1   /   Архив','Сравниваем режимы при одинаковой нагрузке',footer='Протокол V-10 · Для каждой пары фиксируем расписание, seed, начальное состояние, версию и ресурсы подов. Порядок режимов чередуем.',app=appendix)
    t(44,120,870,'Протокол трёх пар прогонов. В обоих режимах A и B прогреты, запись C ждёт первого обращения.',15.8,sub)
    for j,(x,w,phase,title,dur,clients,caption) in enumerate([
        (44,163,'P1','Ровный спрос','300 с','10 / 10','Проверяем p95\nи долю ошибок.'),
        (220,163,'P2','Пик у A','180 с','30 / 2','Следим за ростом\nтолько у A.'),
        (396,163,'P3','Спад','300 с','2 / 2','Ждём сокращения\nчисла подов.'),
        (572,163,'P4','Простой','240 с','0 / 0','Проверяем полное\nохлаждение.'),
        (748,168,'P5','Запуск C','до 120 с','1','Измеряем время\nдо сегмента.')]):
        color=ac if j!=4 else hot
        rule(x,179,x+w,179,color,2)
        t(x,190,49,phase,13,color,True)
        t(x+51,190,w-53,dur,13,sub,True,'r')
        t(x,221,w,title,17,fg,True)
        t(x,254,w,clients,30,color,True)
        t(x,301,w,'зрителей A / B' if j<4 else 'зритель у C',13,sub)
        t(x,338,w,caption,14.4,fg)
    box(44,409,872,53,soft)
    t(61,423,838,'Сегмент каждые 2 с на клиента. Качество в P1 и ошибки при переходах учитываем раздельно.',15.3,ac,True)
    notes('Каждый клиент циклически смотрит одну запись. Вместе с контрольным режимом сравнение занимает не менее 102 минут для первых четырёх фаз. Пятая фаза измеряет запуск ранее холодной записи. Сокращённый показ не заменяет полную серию. Если профиль не вызывает масштабирования, сохраняем этот результат, а повышенную нагрузку проверяем отдельным прогоном.')


has_series=bool(len(pairs)==3 and arc.get('observations'))
if has_series:
    observations=arc['observations']
    series_block={'source':arc['series_source']}
    page('Эксперимент 1   /   Архив','Резерв CPU при одинаковой нагрузке',footer=source(series_block)+'   /   Окно P1–P5. Начальный прогрев A и B посчитан отдельно.')
    t(44,117,860,'Для каждой пары повторили одно расписание. В статике работают три пода на активную запись.',15.2,sub)
    top=max(p[k+'_cpu_req_s'] for k in ['static','dynamic'] for p in pairs)
    for x,label,col in [(44,'Статика',navy),(171,'HPA',sea)]:
        box(x,172,14,14,col)
        t(x+21,167,83,label,14,fg,True)
    t(288,167,200,'Резерв выдачи, vCPU·с',14,sub)
    t(492,167,96,'Снижение',14,sub,True,'r')
    for j,p in enumerate(pairs):
        y=207+74*j
        t(44,y+8,78,f'Пара {j+1}',15,fg,True)
        for k,name in enumerate(['static','dynamic']):
            val=p[name+'_cpu_req_s']
            width=305*val/top
            box(121,y+k*24,width,19,[navy,sea][k])
            t(130+width,y+k*24-1,86,num(val,1),13.5,fg,True)
        t(496,y+10,92,num(delta(p),1)+' %',16.5,ac,True,'r')
    box(623,162,293,267,navy)
    t(642,181,255,'Качество выдачи',17,mint,True)
    for ix,(label,val) in enumerate([
        ('Максимальный p95 в P1',num(max(r['p95_ms'] for r in observations),2)+' мс'),
        ('Макс. доля ошибок в P1',num(max(r['errors_pct'] for r in observations),3)+' %'),
        ('Запросов за все фазы',str(observations[0]['attempts']))]):
        y=229+ix*60
        rule(642,y-7,896,y-7,rail)
        t(642,y,250,label,12.5,dull)
        t(642,y+16,250,val,19,white,True)
    t(44,446,745,'Гипотеза · Резерв снижается минимум на 20 % при выполнении порогов качества.',15,fg,True)
    state(809,446,110,av)
    notes('В фиксированном режиме три копии на каждую активную запись. В динамическом от одной до трёх. Порядок чередовали. В P1 каждый клиент запрашивал один сегмент в две секунды, всего 10 клиентов A и 10 клиентов B. Для каждой пары сравнили байты, расписание и клиентские ошибки. Показана полная серия на ревизии 9a78c13. В первой серии один запрос завершился с HTTP 503. В приложении приведены обе серии. Порог HPA равен 6 запросам в секунду на под. Сравнение ограничено одним хостом и выбранной базой в три копии. Зарезервированная ёмкость и фактический расход различаются.')
else:
    show_protocol()

page('Эксперимент 2   /   Эфир','Как LL-HLS сокращает ожидание сегмента',footer='По три повтора на профиль или больше. Учитываем сеть, плеер, GOP и фактическую длину сегментов и частей по EXTINF и EXT-X-PART.')
t(44,118,871,'Сравниваем три способа передать один и тот же фрагмент прямого эфира длиной 4 секунды.',16.2,sub)
for j,(name,detail,count) in enumerate([('HLS  ·  4 с','целый сегмент',1),('HLS  ·  1 с','короткие сегменты',4),('LL-HLS  ·  1 с','части по 200 мс',20)]):
    y=180+j*74
    t(44,y-1,211,name,18,fg,True)
    t(44,y+25,211,detail,13.7,sub)
    for k in range(count):
        w=640/count
        box(272+k*w,y+4,w-(6 if count==4 or (k+1)%5==0 else 2),39,
            [navy,'456682',coral][j])
        if count<=4: t(272+k*w,y+12,w-6,'4 с' if j==0 else '1 с',14,white,True,'c')
    if j==2:
        for i in range(4):rule(272+160*i,y+50,426+160*i,y+50,hot,1.3)
t(44,412,865,'Чем меньше буфер, тем выше риск остановки при задержке сети.',19,hot,True)
t(44,448,869,'Отдельно измеряем задержку кадра, время запуска плеера и долю остановок.',15,fg)
notes('Один и тот же временной интервал показан в одинаковом масштабе. По плану сначала сокращаем длину полного сегмента. Потом при той же длине выделяем части. Это позволяет различить эффект короткого сегмента и эффект LL-HLS. Длина части по настройке сама по себе не равна задержке эфира. На неё также влияют кодирование, доставка и буфер плеера.')

delivery=live.get('delivery')
if delivery:
    page('Эксперимент 2   /   Эфир','Сколько времени кадр идёт до браузера',
         footer='Один компьютер · H.264, 720p, 30 кадров/с · Источник данных — reports/live-comparison/profiles.csv')
    t(44,118,872,'Один RTMP-поток, четыре плеера Chromium одновременно. Каждый раунд длится 60 секунд.',15.8,sub)
    cols=[(44,165),(217,130),(358,130),(499,130),(643,133),(785,131)]
    for (x,w),label in zip(cols,['Профиль','p95 №1, мс','p95 №2, мс','p95 №3, мс','Макс. старт, мс','Остановки, %']):
        t(x,169,w,label,13.3,sub,True,'l' if x==44 else 'r')
    for j,(key,label) in enumerate([('hls4','HLS 4 с'),('hls1','HLS 1 с'),('ll','LL-HLS'),('rtc','WebRTC')]):
        group_runs=delivery[key]
        y=200+42*j
        if key=='rtc':box(37,y-3,886,42,soft)
        rule(44,y-3,916,y-3,grid)
        vals=[label]+[num(v['p95_ms'],1) for v in group_runs]+[num(max(v['start_ms'] for v in group_runs),1),num(max(v['stall_pct'] for v in group_runs),2)]
        for (x,w),val in zip(cols,vals):
            t(x,y+5,w,val,17.4,ac if key=='rtc' else fg,x==44 or key=='rtc','l' if x==44 else 'r')
    t(44,395,870,'Метка ставится перед кодированием. Браузер считывает её из пикселей кадра.',16.4,fg,True)
    t(44,432,870,'Время захвата камерой и физического вывода на экран в этот замер не входит.',15.4,hot)
    notes('Во всех раундах один кодировщик передавал поток четырём локальным экземплярам MediaMTX. Один и тот же кадр содержал метку времени с контрольной суммой. После считывания из пикселей мы вычитали время источника. Старт — время до первого запланированного показа. В двух последних колонках максимумы по трём раундам. Сверили и кадры, которые дошли до всех плееров. Измерение ограничено одним компьютером, без внешнего канала и физического дисплея.')
else:
    def clockface(x,y,r,color):
        n=len(s.shapes)
        dot(x,y,r,None,color,2)
        for i in range(12):
            a=math.pi*i/6
            rule(x+math.cos(a)*(r-8),y+math.sin(a)*(r-8),x+math.cos(a)*(r-4),y+math.sin(a)*(r-4),color,1.5)
        rule(x,y,x-9,y-12,color,2);rule(x,y,x+13,y-9,color,2);dot(x,y,2.4,color)
        group(n,'Секундомер')
    measured=any(live[k] is not None for k in ['p95_s','p50_s','samples','start_s','stalls_pct'])
    page('Эксперимент 2   /   Метод измерения','Пилот LL-HLS и проверка сквозной задержки' if runs or measured else 'Как измерить задержку от камеры до экрана',footer=(('Программная оценка на одном хосте, без камеры и дисплея.   /   '+source(live)) if (measured or runs) and live['method']!='optical' else source(live)) or 'Программный таймер пропускает захват камерой. Метка PROGRAM-DATE-TIME относится к медиасэмплу. Оба способа дают приближение.')
    if not measured and runs and live['method']!='optical':
        box(44,130,422,311,navy)
        t(65,147,376,'LL-HLS  /  Программная оценка',19,mint,True)
        for x,w,label in [(65,75,'Прогон'),(150,80,'p95, мс'),(242,81,'Старт, мс'),(335,111,'Остановки')]:
            t(x,201,w,label,13,dull,True)
        for j,r in enumerate(runs[:3]):
            y=233+j*43
            rule(65,y,446,y,rail)
            for x,w,val in [(65,75,j+1),(150,80,num(1000*r['p95_s'],1)),(242,81,num(1000*r['start_s'],1)),(335,111,num(r['stalls_pct'],3)+' %')]:
                t(x,y+7,w,val,16,white,True)
        rtc=live.get('webrtc')
        if rtc:
            t(65,370,380,'WebRTC отдельно  ·  p95 '+num(rtc['p95Ms'],1)+' мс',15.8,mint,True)
            t(65,398,381,f"{rtc['seconds']} с, {rtc['validFrames']} меток, пропущено кадров: {rtc['dropped']}.",13.6,dull)
        else:
            t(65,377,380,'Источник и плеер работают на одном хосте.\nВнешнюю сеть в пилоте не проверяли.',13.9,dull)
    elif not measured:
        box(44,130,422,287,navy)
        t(65,148,380,'ОДИН КАДР ВНЕШНЕЙ КАМЕРЫ',12,mint,True)
        clockface(142,259,40,mint)
        box(133,207,18,6,mint)
        box(263,194,163,120,None,white,2)
        clockface(344,254,36,coral)
        rule(344,314,344,326,white,2);rule(315,326,373,326,white,2)
        t(72,344,140,'Оригинал',15.8,white,True,'c')
        t(234,344,209,'Экран зрителя',15.8,white,True,'c')
        t(53,434,406,'Задержка = разность показаний в кадре',15,ac,True,'c')
    else:
        box(44,130,422,311,navy)
        name={'optical':'Оптический замер','timer':'Таймер в видео · оценка','pdt':'Метка плейлиста · оценка','player':'Отставание плеера · оценка'}.get(live['method'],'Пилотный замер')
        t(64,148,386,name,20,mint,True)
        row=0
        for label,k,u in [('Выборки','samples',''),('Медиана','p50_s',' с'),('p95','p95_s',' с'),('Старт','start_s',' с'),('Остановки','stalls_pct',' %')]:
            if live[k] is None:continue
            y=200+row*43;row+=1
            rule(64,y,444,y,rail)
            t(64,y+8,174,label,15,dull)
            t(245,y+5,199,num(live[k],3)+u,18,white,True,'r')
    for j,(title,desc) in enumerate([
        ('Снять оба показания','Внешняя камера видит секундомер\nи его изображение на экране зрителя.'),
        ('Вычесть время в одном кадре','Берём кадры с фиксированным шагом.\nЗаписываем частоту съёмки и число замеров.'),
        ('Сопоставить прогоны','Считаем медиану и p95. Отдельно измеряем\nстарт и долю времени без воспроизведения.')]):
        y=130+j*96
        t(499,y,39,'0'+str(j+1),15,hot,True)
        t(537,y-2,382,title,17.4,fg,True)
        t(537,y+28,382,desc,14.4,sub)
    rule(499,413,916,413,grid)
    t(499,429,282,'Сравнение трёх профилей',15.3,fg,True)
    state(811,429,104,lv)
    notes(('WebRTC проверили один раз через WHEP на том же компьютере. Схема подключения и длительность отличаются, поэтому прямого сравнения протоколов пока нет. Данные в reports/live/README.md. ' if live.get('webrtc') else '')+'Мы различаем время от нажатия Play до первого кадра и сквозное отставание уже идущего эфира. Оптический метод включает захват камерой, кодирование и показ кадра. Программные приближения полезны для диагностики, но не закрывают сквозной опыт. Для оценки масштабирования live нужен отдельный HTTP-сервис и собственный HPA при одинаковом скачке зрителей.')

def conclusion(status,yes,no,wait):return {'pass':yes,'fail':no,'not-run':wait}[status]
page('Выводы','Что показали локальные эксперименты',True,'Один узел, синтетическое видео и программный таймер. Для проверки glass-to-glass нужны камера и экран зрителя.')
proved=checks['hpa']=='pass' and arc.get('segments') and runs and live.get('method')=='timer'
if proved:
    count=arc["segments"]
    worst=max(r["p95_s"] for r in runs)*1000
    best=min(r["p95_s"] for r in runs)*1000
    t(44,119,860,'Мы можем освобождать поды невостребованной записи и снова запускать выдачу.\nВремя старта и задержку эфира измеряем по отдельности.',18.5,dull)
    rows=[
        ('Архив', '1 → 3 → 1 → 0', f'{count} запросов сегментов, ошибки {num(arc["errors_pct"])} %.',
          f'Новые поды получили трафик. p95 ответа составил {num(arc["p95_ms"])} мс.'),
        ('Прямой эфир',f'{num(best,1)}–{num(worst,1)} мс',f'Диапазон p95 в {len(runs)} прогонах LL-HLS.',
         'От метки кадра до ожидаемого показа в браузере.'),
        ('Следующий опыт','≥ 20 %','Проверить гипотезу об экономии резерва CPU.',
         'Провести три пары static и dynamic с одинаковой нагрузкой.')]
    if delivery:
        def spread(id):
            vals=[r['p95_ms'] for r in delivery[id]]
            return num(min(vals),1)+'–'+num(max(vals),1)+' мс'
        rows[1]=('Эфир · p95 WebRTC',spread('rtc'),'LL-HLS · p95 '+spread('ll')+'.',
                 'Три раунда от метки до считывания кадра в браузере.')
    if len(pairs)==3 and arc['comparable']:
        savings=[delta(p) for p in pairs]
        cpu_detail='Фактическое потребление CPU измеряли отдельно.'
        if has_series:
            def cpu_change(key):
                def total(mode):
                    return sum(v[key] for v in observations if v['mode']==mode)
                pct=100*(total('dynamic')/total('static')-1)
                return ('+' if pct>=0 else '−')+num(abs(pct),1)+' %'
            cpu_detail=f'Время CPU по счётчикам · выдача {cpu_change("cpu_actual_s")}, весь namespace {cpu_change("system_cpu_actual_s")}.'
        rows[-1]=('Снижение резерва CPU',f'{num(min(savings),1)}–{num(max(savings),1)} %',
                  'Порог достигнут во всех трёх парах.' if av=='pass' else 'Гипотеза не подтверждена во всех парах.',
                  cpu_detail)
    for i,(label,value,head,detail) in enumerate(rows):
        y=193+95*i
        rule(44,y,916,y,rail)
        t(44,y+11,300,label,13,dull,True)
        t(44,y+32,317,value,23,mint if i!=1 else coral,True)
        t(367,y+13,547,head,16.2,white,True)
        t(367,y+42,547,detail,14.2,dull)
else:
    for i,(label,result,goal) in enumerate([('Резерв CPU',av,'Сравнение трёх пар static и dynamic'),('Задержка эфира',lv,'Оптическое измерение для трёх профилей'),('Масштабирование эфира',checks['live_hpa'],'Отдельный HPA для выдачи эфира')]):
        y=155+100*i
        rule(44,y,916,y,rail)
        t(44,y+16,250,label,16.3,mint,True)
        t(300,y+16,496,goal,15.2,white,True)
        state(809,y+15,106,result)
notes(('В каждой паре мы умножили 0,1 vCPU на суммарное время жизни подов выдачи в окне P1–P5. Фактический расход процессора по счётчикам показан в приложении. ' if pairs else '')+'Сейчас мы управляем ресурсами отдельно для каждой записи. В пилоте проверили рост числа копий, передачу реальных данных и возврат в холодное состояние. После завершения короткого эфира каталог пополняется автоматически. Следующие шаги — оптический замер с камерой и отдельный эксперимент с масштабированием самого эфира.')

control_rows=[
('playback','Открытие записи','Прогрев, SHA-256, начало и конец просмотра'),
('restart','Рестарт управления','Каталог и воспроизведение после рестарта'),
('hpa','Архивный HPA','Рост, трафик на новом поде и спад'),
('cooling','Охлаждение','Удаление копий и повторный прогрев'),
('metrics_loss','Потеря метрик','При паузе Prometheus сохраняются все реплики'),
('ll_hls','Прямой эфир','RTMP, LL-HLS и воспроизведение в браузере'),
('srt','Второй вход','Приём потока по SRT'),
('recording','Запись эфира','Полный VOD и регистрация в каталоге'),
('live_hpa','Масштабирование эфира','Отдельная выдача с HPA и без него'),
('webrtc','WebRTC','Дополнительный опыт за пределами MVP')]
page('Приложение   /   Проверки','Какие сценарии проверены',False,'pass — критерий выполнен     /     fail — обнаружено нарушение     /     not-run — нет результата полной проверки',True)
for x,val in [(44,'СЦЕНАРИЙ'),(306,'КРИТЕРИЙ'),(803,'СТАТУС')]:t(x,118,250 if x!=803 else 111,val,11.8,sub,True)
for i,(k,name,desc) in enumerate(control_rows):
    y=145+i*33.5
    rule(44,y,916,y,grid,.8)
    t(44,y+5,254,name,14.3,ac if i<5 else hot,True)
    t(306,y+5,474,desc,14.2,fg)
    state(803,y+5,111,checks[k])
notes('Архивные испытания основаны на плане V-01–V-10. Эфир — расширение задачи. Для автоматической архивации завершаем запись fMP4, собираем полный HLS VOD, проверяем файлы и регистрируем запись. Тег EXT-X-ENDLIST отмечает конец плейлиста. Поддержку SRT проверяем отдельно от RTMP.\n'+'\n'.join(f'{k} — {v}' for k,v in data['evidence'].items()))

page('Приложение   /   Выбор технологий','Почему мы выбрали MediaMTX и HLS',False,'[5] RFC 8216, разделы 4.3.3.4–4.3.3.5. EXT-X-ENDLIST завершает плейлист. Для архива требуется полная запись со всеми сегментами.',True)
for j,(name,desc) in enumerate([
    ('MediaMTX','Принимает RTMP, выдаёт LL-HLS и пишет fMP4. Для пилота\nиспользуем готовый сервер и отдельный FFmpeg.'),
    ('Альтернативы','У OvenMediaEngine есть встроенное транскодирование. Для SRS\nи nginx-rtmp в сравнении не подтверждена поддержка LL-HLS.'),
    ('Плеер hls.js','Одним плеером воспроизводим эфир и записи HLS VOD.\nWebRTC проверяем отдельно через WHEP.'),
    ('Из эфира в архив','Завершаем fMP4, собираем HLS VOD и сверяем файлы. Затем\nрегистрируем запись. Это проверено на RTMP и SRT.')]):
    y=125+j*88
    rule(44,y,916,y,grid)
    t(44,y+18,238,name,18.3,ac,True)
    t(295,y+16,620,desc,16,fg)
notes('RTMP выбран первым входом. Приём по SRT проверили отдельным запуском. LL-HLS идёт напрямую с MediaMTX без кэширования плейлистов. Перепаковка без повторного кодирования возможна только при совместимых кодеках и подходящей структуре ключевых кадров. Источники сравнения — документация bluenviron/mediamtx, ossrs/srs, OvenMediaLabs/OvenMediaEngine и arut/nginx-rtmp-module.')

if checks.get('recording')=='pass':
    page('Приложение   /   Архивация','Как публикация становится записью',True,
         'Данные · reports/recording/events.json, reports/long-replay/session.json и check/result.json · H.264, 720p.',True)
    pic(P.parent/'reports/recording/replay.png',44,129,497,321)
    for j,(step,head,body) in enumerate([
        ('01','Публикация','MediaMTX сохраняет эфир в fMP4.\nИсточник отключается через 20 с.'),
        ('02','Регистрация','Go запускает сборку HLS VOD, проверяет\n10 сегментов и добавляет видео в каталог.'),
        ('03','Воспроизведение','Первый зритель запускает выдачу.\nПроверены перемотка и повторный импорт.')]):
        y=138+106*j
        t(564,y,37,step,14,mint,True)
        t(599,y-3,318,head,18,white,True)
        t(599,y+25,318,body,13.2,dull)
    if live.get('long_replay'):
        long_run=live['long_replay']
        t(44,447,872,f"Второй опыт · {long_run['seconds']//60} минут эфира, {long_run['segments']} сегментов. До регистрации после записи — {num(long_run['delay_s'],1)} с.",15.4,mint,True)
    notes('Прямая трансляция доступна по пути session через RTMP или SRT. Непрерывный тестовый эфир live служит источником короткой публикации. В браузере нажимаем «Сохранить 20 с эфира». В нашем тесте от нажатия кнопки до появления карточки прошло 22,896 секунды, включая саму запись. Плейлист и все сегменты проверили после рестарта контроллера. Дополнительно проверили более длинный сеанс. Время регистрации отсчитываем от последней записи данных в исходный MP4.')
if has_series:
    show_protocol(True)

if has_series and arc.get('paired_trace'):
    page('Приложение   /   Динамический режим','Как менялось число готовых подов у A и B',True,
         'Данные · reports/v10/series/02-dynamic/metrics.jsonl и events.jsonl   /   Первая пара · интервал наблюдения около 2 с.',True)
    trace=arc['paired_trace']
    def tx(sec): return 132+775*sec/1020
    for left,right,label in [(0,300,'P1   /   10 и 10'), (300,480,'P2   /   30 и 2'),
                             (480,780,'P3   /   2 и 2'), (780,1020,'P4   /   0 и 0')]:
        if left==300:box(tx(left),165,tx(right)-tx(left),235,'203B4C')
        t(tx(left),125,tx(right)-tx(left),label,13.8,mint if left==300 else dull,True,'c')
    t(44,125,85,'Зрители',13.5,dull)
    for when in (0,300,480,780,1020):
        x=tx(when)
        rule(x,165,x,400,rail,1)
        t(x-41,404,82,str(when)+' с',12.2,dull,False,'c')
    for idx,base,col,name in [(1,258,mint,'A'),(2,395,coral,'B')]:
        t(44,base-62,50,name,27,col,True)
        def ty(n): return base-29*n
        for n in range(4):
            rule(tx(0),ty(n),tx(1020),ty(n),rail,.8)
            t(92,ty(n)-9,24,str(n),11.8,dull,False,'r')
        pts=[(tx(0),ty(trace[0][idx]))]
        for prev,cur in zip(trace,trace[1:]):
            pts.extend([(tx(cur[0]),ty(prev[idx])),(tx(cur[0]),ty(cur[idx]))])
        path(pts,None,col,3,False)
    t(44,449,875,'Цель HPA — 6 запросов/с на под. При 30 зрителях у A нагрузка достигает 15 запросов/с.',15.5,white,True)
    notes('Это первый динамический прогон. В P2 число клиентов у A выросло до 30, у B упало до двух. Для A видны ступени от одного до трёх подов. Для B хватило одного пода. После прекращения обращений оба набора подов удалены. Для этого опыта стабилизация сокращения составляет 120 секунд и таймер простоя 180 секунд. Отсчёт начинается с P1, пятая фаза с другой записью за пределами графика.')

page('Приложение   /   Литература','Источники и цитируемость публикаций',False,'Срез по материалам EPIC-01 v4 от 05.11.2026. Числа справа показывают количество цитирований в двух индексах.',True)
t(44,119,630,'АВТОРЫ, НАЗВАНИЕ И DOI',11.7,sub,True)
t(703,119,98,'Crossref',12.4,sub,True,'r');t(806,119,109,'OpenAlex',12.4,sub,True,'r')
for j,(authors,title,doi,count) in enumerate([
 ('Lorido-Botrán, Miguel-Alonso, Lozano  ·  2014','A Review of Auto-scaling Techniques for Elastic Applications in Cloud Environments','10.1007/s10723-014-9314-7',(605,729)),
 ('Cheng, Liu, Dale  ·  2013','Understanding the Characteristics of Internet Short Video Sharing: A YouTube-Based Measurement Study','10.1109/TMM.2013.2265531',(213,516)),
 ('Bentaleb, Lim, Akcay, Begen, Hammoudi, Zimmermann  ·  2025','Toward One-Second Latency: Evolution of Live Media Streaming','10.1109/COMST.2025.3555514',(31,44)),
 ('Seufert, Egger, Slanina, Zinner, Hoßfeld, Tran-Gia  ·  2015','A Survey on Quality of Experience of HTTP Adaptive Streaming','10.1109/COMST.2014.2360940',(721,847)),
 ('Pantos, May  ·  2017','HTTP Live Streaming  ·  RFC 8216','10.17487/RFC8216',None)]):
    y=141+j*68.7
    rule(44,y,916,y,grid,.75)
    t(44,y+5,35,'['+str(j+1)+']',14,ac,True)
    t(85,y+4,617,authors,14,fg,True)
    t(85,y+25,625,title,12.1,fg)
    t(85,y+43,600,'DOI  '+doi,11.1,ac)
    if count:
        for x,v in zip([712,826],count):t(x,y+17,89,v,18,fg,True,'r')
    else:t(701,y+20,215,'Спецификация HLS',13,sub,True,'r')
notes('Цитируемость относится к публикации на указанную дату. Crossref и OpenAlex различаются покрытием, поэтому сохраняем оба индекса отдельно. У Bentaleb и соавторов мы опираемся также на открытую версию arXiv:2310.03256v2. Для требований к плейлисту используем RFC 8216.')


def report(title,rows,labels,starts,block,desc):
    limit=8 if 'Архив' in title else 9
    for first in range(0,len(rows),limit):
        page('Приложение   /   Измерения',title,False,source(block),True)
        t(44,118,872,desc,14,sub)
        for i,row in enumerate([labels]+rows[first:first+limit]):
            y=158+31.7*i
            for x,end,val in zip(starts,starts[1:]+[925],row):
                t(x,y,end-x-9,val,13.4,ac if not i else fg,not i or x==starts[0])
            rule(44,y+25.5,916,y+25.5,grid,.7)
        notes(desc+'\n'+source(block))
pair_rows=[]
for i,p in enumerate(pairs):
    for mode in ('static','dynamic'):
        pair_rows.append([str(i+1),mode,num(p[mode+'_cpu_req_s']),num(p[mode+'_p95_ms'],3),num(p[mode+'_errors_pct'],3),num(delta(p))+' %' if mode=='dynamic' else 'база'])
report('Архив по парам прогонов',pair_rows,['Пара','Режим','Резерв, vCPU·с','p95 в P1, мс','Ошибки P1, %','Экономия'],[44,113,253,436,609,790],series_block if has_series else arc,'В каждой паре проверяем снижение резерва от 20 % и оба порога качества в P1.')
if has_series:
    usage_rows=[[r['index'],r['mode'],num(r['pod_s'],1),num(r['cpu_actual_s'],2),
                 num(r['cpu_coverage_pct'],1),num(r['memory_max_bytes']/2**20,1),num(r['warm_s'],2)] for r in observations]
    report('Фактическая нагрузка подов выдачи',usage_rows,
           ['№','Режим','Под·с','CPU, с','Покрытие, %','Пик, МиБ','Старт С, с'],
           [44,89,222,358,489,652,783],series_block,
           'CPU по приращению счётчиков. Покрытие показывает долю времени подов с доступными показаниями.')
    def totals(key):
        return ' → '.join(num(sum(r[key] for r in observations if r['mode']==mode),2) for mode in ('static','dynamic'))
    box(44,393,872,75,soft)
    t(61,403,833,'Сумма за три прогона каждого режима, статика → HPA',14,ac,True)
    t(61,431,833,'CPU выдачи, с     '+totals('cpu_actual_s')+'            CPU всех подов в archive, с     '+totals('system_cpu_actual_s'),14.8,fg,True)
if arc.get("initial_series"):
    page('Приложение   /   Проверка при спаде','Почему мы повторили все три пары', False,
         'Данные · reports/v10/initial/comparison.csv, 06-dynamic/scale-down.txt и reports/v10/drain.txt',True)
    t(44,119,872,'Первая серия на версии 893eb7b. Один запрос в фазе P3 вернул HTTP 503 во время удаления двух подов.',15.2,sub)
    for i,vals in enumerate([('Пара','Статика, vCPU·с','HPA, vCPU·с','Сопоставимость')]+[
        (str(k+1),num(v['static_cpu_req_s']),num(v['dynamic_cpu_req_s']),'Объём совпал' if v['comparable'] else 'Разница в один сегмент')
        for k,v in enumerate(arc['initial_series'])]):
        y=168+36*i
        for x,w,val in zip((44,140,374,588),(82,218,191,326),vals):
            t(x,y,w,val,14.7,ac if not i else hot if i==3 else fg,i in (0,3))
        rule(44,y+27,916,y+27,grid)
    box(44,332,872,133,soft)
    t(61,348,836,'Изменили порядок остановки пода',18,ac,True)
    t(61,385,836,'Теперь под снимает готовность и ещё 5 с отвечает на запросы по старому маршруту.\nШесть обращений к тому же сегменту после SIGTERM прошли сверку SHA-256.\nПовторная серия на версии 9a78c13 включает все шесть прогонов с прежней нагрузкой.',14.7,fg)
    notes('В старой версии под сразу закрывал слушающий сокет. За секунду до неуспешного запроса Kubernetes начал сокращать число реплик. В то же время пробы готовности получили отказ в соединении. Это согласуется с отставанием обновления маршрутов, но трассировки конкретного запроса до пода нет. Мы не заменяли один замер в первой серии и не смешивали данные версий.')
run_rows=[]
for i,r in enumerate(runs):
    run_rows.append([str(i+1),{'ll':'LL-HLS','hls4':'HLS 4 с','hls1':'HLS 1 с'}[r['profile']],num(r.get('p50_s'),4),num(r['p95_s'],4),num(r['start_s'],4),num(r['stalls_pct'],3)])
report('Первый пилот LL-HLS · 17 декабря',run_rows,['Опыт','Профиль','p50, с','p95, с','Старт, с','Остановки, %'],[44,135,308,451,588,751],live,
       ('Оптический метод' if live['method']=='optical' else 'До планового показа кадра · 45 с на прогон')+' · Доля остановок рассчитана по времени просмотра.')
if live.get('load'):
    test=live['load']
    page('Приложение   /   Число зрителей','Что изменилось при росте нагрузки на LL-HLS',True,
         'Данные · reports/live-comparison/audience.csv и load/summary.json · Один сервер MediaMTX, без HPA прямого эфира.',True)
    t(44,118,872,'Один браузер проигрывал эфир две минуты. В середине к нему на минуту подключили ещё 12 клиентов.',15.2,dull)
    pic(P.parent/'reports/live-comparison/series/round-1/ll.png',44,175,396,223)
    t(44,411,395,'Кадр из первого раунда сравнения',12.6,dull)
    for i,(label,row) in enumerate(zip(['До · 1 клиент','Пик · 13 клиентов','После · 1 клиент'],test['phases'])):
        y=177+58*i
        rule(478,y,916,y,rail)
        t(478,y+13,200,label,16.3,dull,True)
        t(675,y+9,241,'p95  '+num(float(row['p95_ms']),1)+' мс',19,mint if i==1 else white,True,'r')
    rule(478,351,916,351,rail)
    t(478,371,438,f"{test['parts']} частей  ·  {num(test['size']/1e6,1)} МБ  ·  ошибок {test['errors']}",17.3,mint,True)
    t(478,408,438,'Дополнительные клиенты загружали части без декодирования.\nЗадержку измерял один и тот же браузер.',13.1,dull)
    notes('У каждого из двенадцати клиентов была отдельная сессия LL-HLS. Считаем только полностью полученные тела частей. Замер у основного зрителя продолжается до подключения, во время него и после отключения. Один опыт характеризует этот сценарий на локальной машине. Для установления предельной нагрузки и влияния масштабирования нужен отдельный стенд.')
evidence_rows=[[name,checks[k],data['evidence'].get(k) or (arc if i<5 else live)['source']] for i,(k,name,_) in enumerate(control_rows) if checks[k]!='not-run']
report('Материалы проверок',evidence_rows,['Сценарий','Итог','Локальный источник'],[44,306,416],{'source':'Протоколы испытаний'},'В таблице приведены проведённые проверки, включая отрицательные результаты.')

def save():
    stream=io.BytesIO()
    prs.save(stream)
    with zipfile.ZipFile(stream) as z: content={n:z.read(n) for n in z.namelist()}
    def modify(fname):return ET.fromstring(content[fname])
    def put(fname,elem):content[fname]=ET.tostring(elem,encoding='UTF-8',xml_declaration=True,standalone=True)
    # Avoid default Office shadow effects on rules and connectors.
    for file in list(content):
        if file.startswith('ppt/theme/theme') and file.endswith('.xml'):
            theme=modify(file)
            for effect in theme.findall('.//{*}effectLst'):
                effect.clear()
            put(file,theme)
    name='ppt/presentation.xml'; rel='ppt/_rels/presentation.xml.rels'; mime='[Content_Types].xml'
    root=modify(name);rels=modify(rel);types=modify(mime)
    p='{'+root.nsmap['p']+'}';r='{'+root.nsmap['r']+'}'
    root.set('embedTrueTypeFonts','1');root.set('saveSubsetFonts','0')
    font_list=ET.Element(p+'embeddedFontLst')
    after=root.find(p+'notesSz')
    after.addnext(font_list)
    family=ET.SubElement(font_list,p+'embeddedFont')
    ET.SubElement(family,p+'font',typeface='Manrope',charset='0')
    for i,tag in enumerate(['Regular','Bold']):
        fn=f'fonts/font{i+1}.fntdata';rid=f'rIdFont{i+1}'
        content['ppt/'+fn]=(L/'fonts'/(tag+'.fntdata')).read_bytes()
        ET.SubElement(family,p+tag.lower(),{r+'id':rid})
        ET.SubElement(rels,'{'+rels.nsmap[None]+'}Relationship',Id=rid,Type=root.nsmap['r']+'/font',Target=fn)
    types.insert(0,ET.Element('{'+types.nsmap[None]+'}Default',Extension='fntdata',ContentType='application/x-fontdata'))
    put(name,root);put(rel,rels);put(mime,types)
    with zipfile.ZipFile(OUT/'archive.pptx','w',zipfile.ZIP_DEFLATED) as z:
        for n,v in content.items():z.writestr(n,v)
save()
print(f'{len(prs.slides)} слайдов · UI {ui.exists()} · архив {av} · эфир {lv}')
