"""Browser + actual Votemera API integration against a mocked Yandex API."""
import os,sys,tempfile,subprocess,time
from pathlib import Path
import httpx
from playwright.sync_api import sync_playwright,expect
ROOT=Path(__file__).resolve().parents[1]
BASE='http://127.0.0.1:8767'
SID='a'*24
STUB=r"""
import yandex_forms as yf
import app,uvicorn,os
from pathlib import Path
SID='a'*24
def request(org,token,path,params=None):
    if org!='bpf2c65rqcl8abcdefgh' or token!='mock-token-123':raise yf.FormsError('Нет доступа')
    if path=='/v1/users/me/':return {'id':1}
    if path=='/v1/surveys':return {'result':[{'id':SID,'name':'Тестовая форма','is_published':True}]}
    if path.endswith('/questions'):return {'pages':[{'items':[{'id':10,'label':'Используете ИИ?','type':'enum','widget':'checkbox','modify_choices':'shuffle','items':[{'label':'Да'},{'label':'Нет'}]+[{'label':f'Вариант {i}'} for i in range(3,15)]},{'id':11,'label':'ФИО','type':'string'},{'id':12,'label':'Один вариант','type':'enum','widget':'radio','modify_choices':'natural','items':[{'label':'А'},{'label':'Б'}]},{'id':13,'label':'Один пункт','type':'enum','widget':'radio','items':[{'label':'Единственный'}]}]}]}
    if '/answers' in path:
        mode=Path(os.environ['YF_TEST_MODE']).read_text().strip()
        rows=[] if mode=='empty' else [{'id':1,'data':[{'value':['Да','Нет']}]},{'id':2,'data':[{'value':['Да','Вариант 14']}]}]
        if mode=='new':rows.append({'id':3,'data':[{'value':['Вариант 9']}]})
        wanted=[int(x) for x in params.get('questions','10').split(',')] if params and params.get('questions') else [10]
        if wanted!=[10]:
            rows=[{'id':r['id'],'data':[r['data'][0] if q==10 else {'value':'А' if q==12 else 'Единственный'} for q in wanted]} for r in rows]
        return {'columns':[{'id':q} for q in wanted],'answers':rows}
    raise AssertionError(path)
yf.request=request
uvicorn.run(app.app,host='127.0.0.1',port=8767)
"""
with tempfile.TemporaryDirectory() as d:
    mode=Path(d)/'response-mode';mode.write_text('empty')
    env={**os.environ,'YF_TEST_MODE':str(mode),'VOTEMERA_DB':str(Path(d)/'data.db'),'VOTEMERA_ADMIN_PASSWORD':'test-secret','VOTEMERA_TERMINAL_KEY':'test-key'}
    server=subprocess.Popen([sys.executable,'-c',STUB],cwd=ROOT,env=env)
    try:
        for i in range(50):
            try:
                if httpx.get(BASE+'/health',timeout=.5).is_success:break
            except httpx.HTTPError:pass
            time.sleep(.2)
        else:raise AssertionError('Mock server did not start')
        with sync_playwright() as p:
            b=p.chromium.launch(executable_path=os.getenv('CHROMIUM') or None,args=['--no-sandbox'])
            a=b.new_page(viewport={'width':1366,'height':768})
            errors=[];a.on('pageerror',lambda e:errors.append(str(e)))
            a.goto(BASE+'/admin')
            a.get_by_label('Пароль администратора').fill('test-secret')
            a.get_by_role('button',name='Войти').click()
            a.get_by_role('button',name='Интеграции',exact=True).click()
            a.get_by_label('ID организации').fill('bpf2c65rqcl8abcdefgh')
            expect(a.get_by_text('Yandex Identity Hub · X-Cloud-Org-Id',exact=True)).to_be_visible()
            a.get_by_label('OAuth-токен').fill('mock-token-123')
            a.get_by_role('button',name='Проверить и подключить').click()
            expect(a.get_by_text('Подключение сохранено · организация bpf2c65rqcl8abcdefgh')).to_be_visible()
            expect(a.get_by_label('OAuth-токен')).to_have_value('')
            a.get_by_role('button',name='Загрузить формы').click()
            expect(a.get_by_label('Название импортируемого опроса')).to_have_value('Тестовая форма')
            expect(a.get_by_role('checkbox',name='ФИО')).to_be_disabled()
            expect(a.get_by_role('checkbox',name='Один вариант',exact=True)).to_be_enabled()
            expect(a.get_by_role('checkbox',name='Один пункт',exact=True)).to_be_enabled()
            expect(a.get_by_text('Неподдерживаемый тип вопроса · тип API: string',exact=False)).to_be_visible()
            a.get_by_role('checkbox',name='Используете ИИ?').check()
            a.get_by_role('button',name='Создать из формы').click()
            expect(a.locator('[data-section=integrations] .management-row').filter(has_text='Тестовая форма')).to_be_visible()
            a.get_by_role('button',name='Мероприятия',exact=True).click()
            a.locator('.management-row').filter(has_text='Тестовая форма').get_by_role('button',name='Выбрать',exact=True).click()
            expect(a.get_by_role('heading',name='Яндекс Формы · управление показом')).to_be_visible()
            a.locator('[data-section=overview] [data-display-mode=live]').click()
            display=b.new_page();display.on('pageerror',lambda e:errors.append(str(e)));display.goto(BASE+'/display')
            expect(display.get_by_text('Пока нет выбранных вариантов.',exact=False)).to_be_visible(timeout=15000)
            expect(display.locator('.metric')).to_have_count(0)
            mode.write_text('base')
            expect(display.locator('.total-number')).to_have_text('2',timeout=20000)
            expect(display.locator('.metric')).to_have_count(3)
            expect(display.locator('.metric-label span')).to_have_text(['Да','Нет','Вариант 14'])
            expect(display.locator('.metric').filter(has_text='Вариант 14').locator('.count')).to_have_text('1')
            expect(display.locator('.metric').filter(has_text='Вариант 3')).to_have_count(0)
            expect(a.locator('.overview-long-options .overview-metric')).to_have_count(3,timeout=10000)
            mode.write_text('new')
            expect(display.locator('.total-number')).to_have_text('3',timeout=20000)
            expect(display.locator('.metric').filter(has_text='Вариант 9').locator('.count')).to_have_text('1')
            expect(display.locator('.metric')).to_have_count(4)
            expect(display.locator('.metric-label span')).to_have_text(['Да','Нет','Вариант 9','Вариант 14'])
            expect(a.locator('.overview-long-options .overview-metric')).to_have_count(4,timeout=10000)
            a.get_by_role('button',name='Экран результатов',exact=True).click()
            expect(a.get_by_label('Скрывать варианты без голосов в длинных списках')).to_be_checked()
            a.get_by_label('Скрывать варианты без голосов в длинных списках').uncheck()
            a.get_by_label('Автопереключение, секунд (0 — вручную)').fill('0')
            a.get_by_role('button',name='Сохранить оформление').click()
            expect(display.locator('.option-page-label')).to_contain_text('из 14')
            a.get_by_role('button',name='Обзор',exact=True).click()
            expect(display.get_by_text('Множественный выбор · доля ответивших')).to_be_visible()
            expect(display.locator('.option-page-label')).to_contain_text('из 14')
            for _ in range(7):
                if display.locator('.metric').filter(has_text='Вариант 14').count():break
                previous=display.locator('.option-page-label').inner_text()
                display.get_by_role('button',name='Следующая страница').click()
                expect(display.locator('.option-page-label')).not_to_have_text(previous)
            last=display.locator('.metric').filter(has_text='Вариант 14')
            expect(last.locator('.count')).to_have_text('1')
            expect(a.locator('.overview-long-options')).to_contain_text('Вариант 14')
            display.set_viewport_size({'width':390,'height':844})
            # Wait for the responsive page plan, not the pre-resize DOM.
            expect(display.locator('.display-nav')).to_contain_text('/ 4')
            expect(display.locator('.option-page-label')).to_contain_text('из 14')
            assert display.locator('.metric').count()<=4
            for _ in range(7):
                if display.locator('.metric').filter(has_text='Вариант 14').count():break
                previous=display.locator('.option-page-label').inner_text()
                display.get_by_role('button',name='Следующая страница').click()
                expect(display.locator('.option-page-label')).not_to_have_text(previous)
            expect(display.locator('.metric').filter(has_text='Вариант 14').locator('.count')).to_have_text('1')
            display.set_viewport_size({'width':1280,'height':720})
            expect(a.locator('.overview-kpi').filter(has_text='Получено анкет').locator('strong')).to_have_text('3')
            a.get_by_role('button',name='Экран результатов',exact=True).click()
            expect(a.get_by_role('heading',name='Какие вопросы показывать')).to_be_visible()
            expect(a.get_by_label('Скрывать варианты без голосов в длинных списках')).not_to_be_checked()
            a.get_by_label('Скрывать варианты без голосов в длинных списках').check()
            a.get_by_label('Длинный список — от вариантов').fill('15')
            a.get_by_role('button',name='Сохранить оформление').click()
            expect(display.locator('.option-page-label')).to_contain_text('из 14')
            a.get_by_label('Длинный список — от вариантов').fill('7')
            a.get_by_role('button',name='Сохранить оформление').click()
            expect(display.locator('.metric')).to_have_count(4)
            expect(a.locator('.display-preview')).to_contain_text('скрыто без голосов: 10')
            a.get_by_label('Вид диаграммы').select_option('donut')
            expect(a.locator('.display-preview')).to_contain_text('Для множественного выбора')
            a.get_by_role('button',name='Сохранить порядок и сценарий').click()
            expect(a.get_by_role('heading',name='Какие вопросы показывать')).to_be_visible()
            a.get_by_role('button',name='Обзор',exact=True).click()
            vote=b.new_page();vote.goto(BASE+'/vote')
            expect(vote.get_by_role('link',name='Открыть Яндекс Форму')).to_have_attribute('href','https://forms.yandex.ru/cloud/u/'+SID+'/')
            a.locator('[data-section=overview] [data-display-mode=hidden]').click()
            expect(display.get_by_role('heading',name='Результаты пока скрыты')).to_be_visible()
            a.get_by_role('button',name='Мероприятия',exact=True).click()
            a.locator('.management-row').filter(has_text='Тестовая форма').get_by_role('button',name='Обновить из формы',exact=True).click()
            dialog=a.get_by_role('dialog')
            expect(dialog.get_by_role('heading',name='Обновить мероприятие из формы')).to_be_visible()
            expect(dialog.get_by_role('checkbox',name='Используете ИИ?')).to_be_checked()
            expect(dialog.get_by_role('checkbox',name='Один вариант',exact=True)).not_to_be_checked()
            dialog.get_by_role('checkbox',name='Один вариант',exact=True).check()
            dialog.get_by_role('button',name='Обновить мероприятие',exact=True).click()
            expect(dialog).to_have_count(0,timeout=15000)
            a.get_by_role('button',name='Обзор',exact=True).click()
            expect(a.locator('.overview-question h3')).to_have_text(['Используете ИИ?','Один вариант'])
            expect(a.locator('.overview-kpi').filter(has_text='Получено анкет').locator('strong')).to_have_text('3')
            a.get_by_text('Перекрёстный анализ',exact=True).click()
            expect(a.locator('.external-cross-panel')).to_contain_text('Связанных анкет: 3')
            a.get_by_label('Визуализация').select_option('heatmap')
            a.get_by_role('button',name='Сохранить пару вопросов').click()
            a.locator('[data-section=overview] [data-display-mode=analysis]').click()
            expect(display.get_by_role('heading',name='Связь ответов')).to_be_visible()
            expect(display.locator('.cross-table')).to_be_visible()
            expect(display.locator('.external-cross-panel')).to_contain_text('Один участник может входить в несколько групп')
            a.get_by_role('button',name='Экран результатов',exact=True).click()
            a.get_by_label('Режим отображения').select_option('projector')
            a.get_by_role('button',name='Сохранить оформление').click()
            expect(display.locator('body')).to_have_attribute('data-display-style','projector')
            expect(display.locator('.cross-table')).to_be_visible()
            assert display.locator('.cross-table tbody tr').count()<=3
            assert display.locator('.cross-table thead th').count()<=4
            assert display.locator('.heat-cell strong').first.evaluate('(e)=>parseFloat(getComputedStyle(e).fontSize)')>=28
            expect(display.locator('footer')).not_to_be_visible()
            a.get_by_label('Режим отображения').select_option('standard')
            a.get_by_role('button',name='Сохранить оформление').click()
            expect(display.locator('body')).to_have_attribute('data-display-style','standard')
            expect(display.locator('footer')).to_be_visible()
            a.get_by_role('button',name='Обзор',exact=True).click()
            a.locator('[data-section=overview] [data-display-mode=hidden]').click()
            expect(display.get_by_role('heading',name='Результаты пока скрыты')).to_be_visible()
            assert not errors,errors
            b.close()
        print('Yandex Forms browser + mocked upstream integration: OK')
    finally:
        server.terminate()
        try:server.wait(timeout=10)
        except subprocess.TimeoutExpired:server.kill();server.wait()
