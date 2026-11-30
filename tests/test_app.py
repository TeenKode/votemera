import os
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient

os.environ['VOTEMERA_DB']=str(Path(tempfile.mkdtemp())/'initial.db')
os.environ['VOTEMERA_ADMIN_PASSWORD']='test-secret'
os.environ['VOTEMERA_TERMINAL_KEY']='test-key'
import app as a

AUTH={}
KEY={'X-Terminal-Key':'test-key'}

def admin_headers(c, password='test-secret'):
    response = c.post('/api/admin/login', json={'password': password})
    assert response.is_success, response.text
    c.cookies.clear()
    return {'Cookie': a.sessions.COOKIE + '=' + response.cookies[a.sessions.COOKIE]}

def device_headers(c, v):
    device = v['terminal']
    with c.test_key_lock:
        if device not in c.test_keys:
            response = c.post('/api/admin/keys', headers=AUTH, json={'label': device})
            assert response.is_success, response.text
            c.test_keys[device] = {'X-Terminal-Key': response.json()['key']}
        return c.test_keys[device]

@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setattr(a,'DB',tmp_path/'test.db'); a.init()
    c = TestClient(a.app)
    a.AUTH_FAILURES.clear()
    AUTH.clear()
    AUTH.update(admin_headers(c))
    c.test_keys = {}
    c.test_key_lock = threading.Lock()
    return c
def activate(c,opened=True,display='live',idx=0):
    s=c.get('/api/admin/state',headers=AUTH).json(); e=s['event']; r=e['rounds'][idx]
    assert c.post('/api/admin/control',headers=AUTH,json=dict(event=e['id'],round=r['id'],opened=opened,display=display)).is_success
    return c.get('/api/admin/live',headers=AUTH).json()
def payload(s,choice=0,terminal=None):
    return dict(round=s['round'],epoch=s['epoch'],choice=choice,nonce=uuid.uuid4().hex,terminal=terminal or uuid.uuid4().hex)
def submit(c,v):return c.post('/api/vote',json=v,headers=device_headers(c,v))
def submit_ballot(c,v):return c.post('/api/ballot',json=v,headers=device_headers(c,v))
def test_auth(client):
    assert client.get('/api/admin/state').status_code==401
    assert client.post('/api/vote',json=payload(activate(client))).status_code==403
    assert client.get('/health').json()['status']=='ok'

def test_admin_session_security(client):
    assert client.get('/api/admin/state',headers={'Authorization':'Bearer test-secret'}).status_code==401
    with TestClient(a.app, base_url='https://testserver') as https:
        login = https.post('/api/admin/login', json={'password':'test-secret'})
        assert login.is_success
        cookie = login.headers['set-cookie']
        assert 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=strict' in cookie
        assert https.get('/api/admin/state').is_success
        assert https.patch('/api/admin/live', json={'display':'hidden'}, headers={'Origin':'https://another.example'}).status_code==403
        assert https.post('/api/admin/logout', headers={'Origin':'https://testserver'}).is_success
        assert https.get('/api/admin/state').status_code==401
    with a.access_db(True) as c:
        c.execute('UPDATE access_sessions SET expires=0')
    assert client.get('/api/admin/state', headers=AUTH).status_code==401
def test_votes_idempotent_cooldown(client):
    s=activate(client); v=payload(s)
    assert submit(client,v).status_code==200
    assert submit(client,v).json()['duplicate']
    assert submit(client,payload(s,1,v['terminal'])).status_code==429
    assert submit(client,payload(s,1)).status_code==200
    assert client.get('/api/state').json()['event']['rounds'][0]['counts']==[1,1]
def test_switch_stale_and_reopen(client):
    s=activate(client); v=payload(s); s2=activate(client,idx=1)
    assert submit(client,v).status_code==409
    assert submit(client,payload(s2)).status_code==200
    activate(client,False,idx=1); s3=activate(client,idx=1)
    assert submit(client,payload(s2)).status_code==409
    assert submit(client,payload(s3)).status_code==200
    assert s2['epoch']!=s3['epoch']
def test_hidden_and_compare(client):
    s=activate(client,display='hidden'); assert submit(client,payload(s)).status_code==200
    assert all('counts' not in r for r in client.get('/api/state').json()['event']['rounds'])
    assert client.get('/api/admin/state',headers=AUTH).json()['event']['rounds'][0]['total']==1
    activate(client,display='compare',idx=1)
    assert [r['total'] for r in client.get('/api/state').json()['event']['rounds']]==[1,0]
    assert all('counts' not in r for r in client.get('/api/state?view=vote').json()['event']['rounds'])
def test_concurrent(client):
    s=activate(client)
    with ThreadPoolExecutor(max_workers=12) as ex:
        results=list(ex.map(lambda i:submit(client,payload(s,i%2)).status_code,range(40)))
    assert results==[200]*40
    assert client.get('/api/state').json()['event']['rounds'][0]['counts']==[20,20]
def test_export_clear_and_edit(client):
    s=activate(client); e=s['event']; v=payload(s)
    assert submit(client,v).status_code==200
    assert client.delete(f'/api/admin/round/{s["round"]}/votes',headers=AUTH).status_code==409
    assert 'Голоса' in client.get(f'/api/admin/export/{e["id"]}',headers=AUTH).text
    new=dict(title='Тест',question='Вопрос',rounds=['А','Б'],options=e['options'])
    assert client.put(f'/api/admin/event/{e["id"]}',headers=AUTH,json=new).status_code==409
    activate(client,False)
    assert client.delete(f'/api/admin/round/{s["round"]}/votes',headers=AUTH).status_code==200
    assert client.put(f'/api/admin/event/{e["id"]}',headers=AUTH,json=new).status_code==200
    assert client.get('/api/admin/state',headers=AUTH).json()['event']['question']=='Вопрос'
def test_validation(client):
    s=activate(client); assert submit(client,payload(s,5)).status_code==422
    new=dict(title='Тест',question='Вопрос',rounds=['А','А'],options=s['event']['options'])
    assert client.post('/api/admin/event',headers=AUTH,json=new).status_code==422
    assert client.get('/vote').status_code==200
    assert client.get('/display').status_code==200

def multi(c):
    e=c.get('/api/admin/state',headers=AUTH).json()['event']
    opts=e['options']; qs=[{'question':'Первый вопрос','options':opts},{'question':'Второй вопрос','options':opts+[{'label':'Не знаю','color':'#123456'}]}]
    r=c.post('/api/admin/event',headers=AUTH,json={'title':'Анкета','rounds':['До','После'],'questions':qs})
    assert r.status_code==200
    data=r.json()
    assert c.post('/api/admin/control',headers=AUTH,json={'event':data['id'],'round':data['round'],'opened':True,'display':'live'}).is_success
    return c.get('/api/admin/live',headers=AUTH).json()

def test_multi_ballot(client):
    s=multi(client); v=payload(s);v.pop('choice');v['choices']=[0,2]
    assert submit_ballot(client,v).status_code==200
    assert submit_ballot(client,v).json()['duplicate']
    assert submit_ballot(client,{**v,'choices':[1,2]}).status_code==409
    assert submit(client,payload(s)).status_code==409
    r=client.get('/api/state').json()['event']['rounds'][0]
    assert r['results']==[{'counts':[1,0],'total':1},{'counts':[0,0,1],'total':1}]
    assert 'Второй вопрос' in client.get('/api/admin/export/'+str(s['event']['id']),headers=AUTH).text
    assert 'results' not in client.get('/api/state?view=vote').json()['event']['rounds'][0]

def test_multi_invalid_atomic_and_stale(client):
    s=multi(client); v=payload(s);v.pop('choice');v['choices']=[0,4]
    assert submit_ballot(client,v).status_code==422
    assert client.get('/api/state').json()['event']['rounds'][0]['total']==0
    assert submit_ballot(client,{**v,'choices':[0]}).status_code==422
    activate(client,idx=1)
    assert submit_ballot(client,{**v,'choices':[0,1]}).status_code==409

def test_multi_concurrent(client):
    s=multi(client)
    def go(i):
        v=payload(s);v.pop('choice');v['choices']=[i%2,i%3]
        return submit_ballot(client,v).status_code
    with ThreadPoolExecutor(max_workers=12) as ex: assert list(ex.map(go,range(40)))==[200]*40
    assert client.get('/api/state').json()['event']['rounds'][0]['results']==[{'counts':[20,20],'total':40},{'counts':[14,13,13],'total':40}]

def test_migrate_legacy(client,monkeypatch,tmp_path):
    import sqlite3,json
    path=tmp_path/'legacy.db'; c=sqlite3.connect(path)
    c.executescript('CREATE TABLE events(id INTEGER PRIMARY KEY,title TEXT NOT NULL,question TEXT NOT NULL,options TEXT NOT NULL,created REAL NOT NULL); CREATE TABLE rounds(id INTEGER PRIMARY KEY,event_id INTEGER NOT NULL,name TEXT NOT NULL,position INTEGER NOT NULL); CREATE TABLE votes(id INTEGER PRIMARY KEY,round_id INTEGER NOT NULL,choice INTEGER NOT NULL,nonce TEXT NOT NULL UNIQUE,terminal TEXT NOT NULL,created REAL NOT NULL); CREATE TABLE settings(id INTEGER PRIMARY KEY,data TEXT NOT NULL,active_event INTEGER,active_round INTEGER,opened INTEGER NOT NULL DEFAULT 0,epoch TEXT NOT NULL DEFAULT "",display TEXT NOT NULL DEFAULT "live");')
    c.execute('INSERT INTO events VALUES(1,?,?,?,0)',('Старое','Вопрос',json.dumps([{'label':'Да','color':'#123456'},{'label':'Нет','color':'#654321'}])))
    c.execute('INSERT INTO rounds VALUES(1,1,"До",0)');c.execute('INSERT INTO votes VALUES(1,1,0,"nonce","terminal",0)');c.execute('INSERT INTO settings(id,data,active_event,active_round) VALUES(1,"{}",1,1)');c.commit();c.close()
    monkeypatch.setattr(a,'DB',path);a.init();a.init()
    assert client.get('/api/state').json()['event']['rounds'][0]['results']==[{'counts':[1,0],'total':1}]

def send_ballot(c,s,choices):
    v=payload(s);v.pop('choice');v['choices']=choices
    assert submit_ballot(c,v).status_code==200
    return v

def test_cross_exact_pairs_and_visibility(client):
    s=multi(client); eid=s['event']['id']
    for choices in [[0,0],[0,0],[0,2],[1,1],[1,2]]: send_ballot(client,s,choices)
    assert 'cross' not in client.get('/api/state').json()['event']['rounds'][0]
    assert client.put(f'/api/admin/analysis/{eid}',json={'first':0,'second':1}).status_code==401
    assert client.put(f'/api/admin/analysis/{eid}',headers=AUTH,json={'first':0,'second':0}).status_code==422
    assert client.put(f'/api/admin/analysis/{eid}',headers=AUTH,json={'first':0,'second':3}).status_code==422
    activate(client,display='analysis')
    r=client.get('/api/state').json()['event']['rounds'][0]
    assert r['cross']=={'matrix':[[2,0,1],[0,1,1]],'totals':[3,2],'total':5,'unpaired':0}
    assert all('cross' not in x for x in client.get('/api/state?view=vote').json()['event']['rounds'])
    activate(client,display='hidden')
    assert all('cross' not in x for x in client.get('/api/state').json()['event']['rounds'])
    assert client.put(f'/api/admin/analysis/{eid}',headers=AUTH,json={'first':1,'second':0,'chart':'heatmap'}).status_code==200
    s=activate(client,display='analysis_compare',idx=1)
    send_ballot(client,s,[1,0]); result=client.get('/api/state').json()['event']
    assert result['analysis']=={'first':1,'second':0,'chart':'heatmap'}
    assert [r['cross']['matrix'] for r in result['rounds']]==[[[2,0],[0,1],[1,1]],[[0,1],[0,0],[0,0]]]
    activate(client,False,display='analysis_compare',idx=1)
    assert client.delete(f'/api/admin/round/{s["round"]}/votes',headers=AUTH).status_code==200
    assert client.get('/api/state').json()['event']['rounds'][1]['cross']['total']==0

def test_cross_migrate_exact_ballot_nonces(client):
    s=multi(client)
    send_ballot(client,s,[0,2]);send_ballot(client,s,[1,1])
    with a.db(True) as c:
        c.execute('PRAGMA user_version=0');c.execute('DROP INDEX votes_ballot');c.execute('ALTER TABLE votes DROP COLUMN ballot_id')
        # Same terminal/time is not enough to match a deliberately corrupted old nonce.
        c.execute('UPDATE votes SET nonce=? WHERE question_index=1 AND choice=1',(uuid.uuid4().hex,))
    a.init();a.init();activate(client,display='analysis')
    d=client.get('/api/state').json()['event']['rounds'][0]['cross']
    assert d=={'matrix':[[0,0,1],[0,0,0]],'totals':[1,0],'total':1,'unpaired':1}

def test_question_and_display_settings(client):
    s=client.get('/api/admin/state',headers=AUTH).json(); e=s['event'];cfg=s['settings']
    cfg.update(display_page_size=2,display_rotate=0,vote_layout='list')
    assert client.put('/api/admin/settings',headers=AUTH,json=cfg).status_code==200
    assert client.get('/api/state').json()['settings']['vote_layout']=='list'
    assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'display_page_size':3}).status_code==422
    q={'question':'Тест','description':'Пояснение','confirm':True,'options':e['options']}
    assert client.put(f'/api/admin/event/{e["id"]}',headers=AUTH,json={'title':'Новый','rounds':['До','После'],'questions':[q]}).status_code==200
    assert client.get('/api/state?view=vote').json()['event']['questions']==[q]

def test_motion_settings_compatible(client):
    cfg=client.get('/api/admin/state',headers=AUTH).json()['settings']
    assert cfg.pop('motion')=='full'
    # Clients from previous versions can still save their settings.
    assert client.put('/api/admin/settings',headers=AUTH,json=cfg).status_code==200
    for motion in ('subtle','off','full'):
        assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'motion':motion}).status_code==200
        for view in ('vote','display'):
            assert client.get('/api/state',params={'view':view}).json()['settings']['motion']==motion
    assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'motion':'invalid'}).status_code==422

def test_maintenance_update_and_backup(client,monkeypatch,tmp_path):
    status=tmp_path/'status'; request=tmp_path/'request'
    monkeypatch.setattr(a,'UPDATE_STATUS',status);monkeypatch.setattr(a,'UPDATE_REQUEST',request)
    assert client.post('/api/admin/update',headers=AUTH).status_code==503
    status.write_text('idle')
    assert client.post('/api/admin/update').status_code==401
    activate(client)
    assert client.post('/api/admin/update',headers=AUTH).status_code==409
    activate(client,False)
    assert client.post('/api/admin/update',headers=AUTH).status_code==200
    assert request.exists()
    assert client.get('/api/admin/update',headers=AUTH).json()['status']=='queued'
    assert client.post('/api/admin/update',headers=AUTH).status_code==409
    s=client.get('/api/admin/state',headers=AUTH).json()
    assert client.post('/api/admin/control',headers=AUTH,json=dict(event=s['event']['id'],round=s['round'],opened=True,display='live')).status_code==409
    assert client.get('/api/admin/backup').status_code==401
    assert client.get('/api/admin/backup',headers=AUTH).content.startswith(b'SQLite format 3')
def test_cross_export(client):
    s=multi(client);send_ballot(client,s,[0,2])
    r=client.get('/api/admin/cross-export/'+str(s['event']['id']),headers=AUTH)
    assert r.status_code==200 and 'Размер группы' in r.text
def test_admin_rate_limit(client):
    a.AUTH_FAILURES.clear()
    try:
        for i in range(10): assert client.post('/api/admin/login',json={'password':'wrong'}).status_code==401
        assert client.post('/api/admin/login',json={'password':'test-secret'}).status_code==429
    finally: a.AUTH_FAILURES.clear()

def test_terminal_monitor_and_idle_timeout(client):
    a.TERMINALS.clear()
    t=uuid.uuid4().hex
    assert client.post('/api/terminal/heartbeat',json={'terminal':t}).status_code==403
    hb = client.post('/api/terminal/heartbeat',headers=KEY,json={'terminal':t})
    assert hb.status_code==200
    t = hb.json()['device_id']
    assert client.get('/api/admin/terminals').status_code==401
    r=client.get('/api/admin/terminals',headers=AUTH).json()
    assert r['online']==1 and r['terminals'][0]['id']==t[-8:]
    cfg=client.get('/api/admin/state',headers=AUTH).json()['settings']
    assert cfg['idle_timeout']==90
    cfg['idle_timeout']=15
    assert client.put('/api/admin/settings',headers=AUTH,json=cfg).status_code==200
    assert client.get('/api/state?view=vote').json()['settings']['idle_timeout']==15
    cfg['idle_timeout']=601
    assert client.put('/api/admin/settings',headers=AUTH,json=cfg).status_code==422

def test_presentation_and_rehearsal(client):
    s=multi(client);eid=s['event']['id']
    send_ballot(client,s,[0,2])
    config=dict(order=[1,0],slides=[{'mode':'compare','question':1},{'mode':'analysis'}],seconds=10)
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json={**config,'order':[]}).is_success
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json=config).status_code==200
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json={**config,'order':[1,1]}).status_code==422
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json={**config,'order':[0]}).status_code==422
    activate(client,display='presentation')
    public=client.get('/api/state').json()['event']
    assert public['presentation']['order']==[1,0]
    assert all('results' in r and 'cross' in r for r in public['rounds'])
    rehearsal=client.post(f'/api/admin/rehearsal/{eid}',headers=AUTH).json()
    assert rehearsal['id']!=eid
    copy=client.get(f'/api/admin/event/{rehearsal["id"]}',headers=AUTH).json()
    assert copy['title'].startswith('[Репетиция]') and copy['questions']==s['event']['questions']
    control=client.post('/api/admin/control',headers=AUTH,json=dict(event=rehearsal['id'],round=rehearsal['round'],opened=False,display='live')).json()
    assert set(control)=={'event_id','round','opened','display','deadline','epoch'}
    result=client.get('/api/admin/live',headers=AUTH).json()
    assert 'events' not in result
    assert all(r['total']==0 for r in result['event']['rounds'])
    assert result['event']['presentation']['order']==[1,0]

def test_conditional_questions(client):
    s=client.get('/api/admin/state',headers=AUTH).json(); opts=s['event']['options']
    qs=[dict(question='Первый',options=opts),dict(question='Только если нет',options=opts,show_if={'question':0,'choice':1}),dict(question='Третий',options=opts)]
    d=dict(title='Условная анкета',rounds=['До','После'],questions=qs)
    bad={**d,'questions':[dict(qs[0],show_if={'question':0,'choice':0}),*qs[1:]]}
    assert client.post('/api/admin/event',headers=AUTH,json=bad).status_code==422
    eid=client.post('/api/admin/event',headers=AUTH,json=d).json()
    s=client.post('/api/admin/control',headers=AUTH,json=dict(event=eid['id'],round=eid['round'],opened=True,display='live')).json()
    v=send_ballot(client,s,[0,None,1])
    assert submit_ballot(client,v).json()['duplicate']
    assert submit_ballot(client,{**v,'choices':[0,0,1]}).status_code==409
    send_ballot(client,s,[1,0,1])
    invalid={**payload(s),'choices':[1,None,0]};invalid.pop('choice')
    assert submit_ballot(client,invalid).status_code==422
    r=client.get('/api/state').json()['event']['rounds'][0]
    assert r['total']==2 and r['results'][1]['total']==1
    activate(client,display='analysis')
    cross=client.get('/api/state').json()['event']['rounds'][0]['cross']
    assert cross['total']==1 and cross['unpaired']==1

def test_restore_backup(client):
    s=activate(client)
    assert submit(client,payload(s)).status_code==200
    backup=client.get('/api/admin/backup',headers=AUTH).content
    assert client.post('/api/admin/restore',headers=AUTH,content=backup).status_code==409
    activate(client,False)
    assert client.delete(f'/api/admin/round/{s["round"]}/votes',headers=AUTH).status_code==200
    assert client.post('/api/admin/restore',content=backup).status_code==401
    assert client.post('/api/admin/restore',headers=AUTH,content=b'invalid').status_code==422
    assert client.post('/api/admin/restore',headers=AUTH,content=backup).status_code==200
    fresh=client.get('/api/admin/state',headers=AUTH).json()
    assert not fresh['opened'] and fresh['display']=='hidden'
    assert fresh['event']['rounds'][0]['total']==1
    assert all('counts' not in r for r in client.get('/api/state').json()['event']['rounds'])
    assert list((a.DB.parent/'restore-backups').glob('*.db'))

def test_password_and_key_manager(client):
    assert client.get('/api/admin/keys').status_code==401
    initial=client.get('/api/admin/keys',headers=AUTH).json()
    assert initial['required'] and len(initial['keys'])==1 and 'digest' not in initial['keys'][0]
    assert client.put('/api/admin/password',headers=AUTH,json={'current':'wrong','password':'new-password'}).status_code==403
    changed = client.put('/api/admin/password',headers=AUTH,json={'current':'test-secret','password':'new-password'})
    assert changed.is_success
    newauth = {'Cookie': a.sessions.COOKIE + '=' + changed.cookies[a.sessions.COOKIE]}
    client.cookies.clear()
    assert client.get('/api/admin/state',headers=AUTH).status_code==401
    assert client.get('/api/admin/state',headers=newauth).is_success
    a.init()
    assert client.get('/api/admin/state',headers=newauth).is_success
    created=client.post('/api/admin/keys',headers=newauth,json={'label':'Зал','key':'my-terminal-key'})
    assert created.is_success
    kid=created.json()['id']; hdr={'X-Terminal-Key':'my-terminal-key'}
    data={'terminal':uuid.uuid4().hex}
    assert client.post('/api/terminal/heartbeat',headers=hdr,json=data).is_success
    assert client.post('/api/admin/keys',headers=newauth,json={'label':'Дубликат','key':'my-terminal-key'}).status_code==409
    assert client.put(f'/api/admin/keys/{kid}',headers=newauth,json={'label':'Зал','enabled':False}).is_success
    assert client.post('/api/terminal/heartbeat',headers=hdr,json=data).status_code==403
    assert client.put(f'/api/admin/keys/{kid}',headers=newauth,json={'label':'Зал 2','enabled':True}).is_success
    assert client.post('/api/terminal/heartbeat',headers=hdr,json=data).is_success
    rotated=client.post(f'/api/admin/keys/{kid}/rotate',headers=newauth,json={}).json()
    assert client.post('/api/terminal/heartbeat',headers=hdr,json=data).status_code==403
    assert client.post('/api/terminal/heartbeat',headers={'X-Terminal-Key':rotated['key']},json=data).is_success
    assert client.delete(f'/api/admin/keys/{kid}',headers=newauth).is_success
    assert client.post('/api/terminal/heartbeat',headers={'X-Terminal-Key':rotated['key']},json=data).status_code==403
    assert client.post('/api/terminal/heartbeat',headers=KEY,json=data).is_success

def test_event_management(client):
    s=activate(client)
    eid=s['event']['id']
    assert submit(client,payload(s)).is_success
    assert client.delete(f'/api/admin/event/{eid}?confirm_results=true',headers=AUTH).status_code==409
    clone=client.post(f'/api/admin/event/{eid}/copy',headers=AUTH).json()
    assert clone['id']!=eid
    assert client.post('/api/admin/control',headers=AUTH,json=dict(event=clone['id'],round=clone['round'],opened=False,display='hidden')).is_success
    assert client.delete(f'/api/admin/event/{eid}',headers=AUTH).status_code==409
    assert client.delete(f'/api/admin/event/{eid}?confirm_results=true',headers=AUTH).is_success
    assert client.get(f'/api/admin/event/{eid}',headers=AUTH).status_code==404
    events=client.get('/api/admin/state',headers=AUTH).json()['events']
    assert len(events)==1 and events[0]['total']==0

def test_timer_and_live_control(client,monkeypatch):
    s=activate(client)
    v=dict(event=s['event']['id'],round=s['round'],opened=True,display='live',duration=60)
    assert client.post('/api/admin/control',headers=AUTH,json=v).is_success
    timed=client.get('/api/admin/state',headers=AUTH).json()
    assert timed['deadline']>a.time.time()
    assert client.patch('/api/admin/live',headers=AUTH,json={'display':'hidden'}).is_success
    assert client.get('/api/admin/state',headers=AUTH).json()['deadline']==timed['deadline']
    with a.db(True) as c:c.execute('UPDATE runtime_config SET deadline=0 WHERE id=1')
    assert not client.get('/api/state').json()['opened']
    assert submit(client,payload(timed)).status_code==409
    reopened=client.patch('/api/admin/live',headers=AUTH,json={'opened':True,'duration':0}).json()
    assert reopened['opened'] and reopened['deadline'] is None and reopened['epoch']!=timed['epoch']

def test_display_change_at_deadline_keeps_voting_closed(client, monkeypatch):
    timed = client.patch('/api/admin/live', headers=AUTH, json={'opened': True, 'duration': 60}).json()
    end = timed['deadline']
    assert timed['opened']
    times = iter([end - .01, end])
    clock = SimpleNamespace(time=lambda: next(times, end + 1), monotonic=a.time.monotonic)
    monkeypatch.setattr(a, 'time', clock)

    response = client.patch('/api/admin/live', headers=AUTH, json={'display': 'hidden'})

    assert response.is_success
    fresh = client.get('/api/state').json()
    assert fresh['display'] == 'hidden'
    assert fresh['opened'] is False
    assert fresh['deadline'] == end
    assert fresh['epoch'] == timed['epoch']
    assert submit(client, payload(timed)).status_code == 409

def test_terminal_controls(client):
    s=activate(client);browser_id=uuid.uuid4().hex
    tid = client.post('/api/terminal/heartbeat',headers=KEY,json={'terminal':browser_id}).json()['device_id']
    assert client.put('/api/admin/terminal/'+tid,headers=AUTH,json={'label':'Зал','locked':True,'reload':True}).is_success
    hb=client.post('/api/terminal/heartbeat',headers=KEY,json={'terminal':uuid.uuid4().hex}).json()
    assert hb['device_id']==tid and hb['locked'] and hb['revision']==1 and hb['label']=='Зал'
    assert client.post('/api/vote',headers=KEY,json=payload(s,terminal=browser_id)).status_code==423
    assert client.put('/api/admin/terminal/'+tid,headers=AUTH,json={'label':'Зал','locked':False}).is_success
    assert client.post('/api/vote',headers=KEY,json=payload(s,terminal=browser_id)).is_success
    assert client.post('/api/vote',headers=KEY,json=payload(s)).status_code==429
    item=next(r for r in client.get('/api/admin/terminals',headers=AUTH).json()['terminals'] if r['device_id']==tid)
    assert item['label']=='Зал' and not item['locked']

def test_archive_reports_qr_and_audit(client):
    s=activate(client)
    e=s['event']['id']
    assert submit(client,payload(s)).is_success
    assert client.put(f'/api/admin/event/{e}/meta',headers=AUTH,json={'archived':True}).status_code==409
    copy=client.post(f'/api/admin/event/{e}/copy',headers=AUTH).json()
    assert client.put(f'/api/admin/event/{copy["id"]}/meta',headers=AUTH,json={'template':True,'archived':True,'brand':'Пример','accent':'#123456'}).is_success
    assert client.post('/api/admin/control',headers=AUTH,json={'event':copy['id'],'round':copy['round'],'opened':False,'display':'live'}).status_code==409
    assert client.get(f'/api/admin/report/{e}/pdf',headers=AUTH).content.startswith(b'%PDF')
    from openpyxl import load_workbook
    import io
    wb=load_workbook(io.BytesIO(client.get(f'/api/admin/report/{e}/xlsx',headers=AUTH).content))
    assert wb.active['E2'].value==1
    assert wb['Вопрос 1']._charts
    assert b'<svg' in client.get('/api/admin/qr',headers=AUTH,params={'url':'http://192.168.1.2:8080/vote'}).content
    assert client.get('/api/admin/qr',headers=AUTH,params={'url':'http://example.com/vote?key=secret'}).status_code==422
    assert client.get('/api/admin/audit',headers=AUTH).json()['entries']
    assert client.post('/api/display/heartbeat',json={'terminal':uuid.uuid4().hex}).is_success
    diag=client.get('/api/admin/diagnostics',headers=AUTH).json()
    assert diag['database_ok'] and diag['displays']>=1

def test_release_resolver(monkeypatch):
    import release_target as r
    import io
    monkeypatch.setattr(r.urllib.request,'urlopen',lambda *args,**kwargs:io.BytesIO(b'{"tag_name":"v0.11.0","draft":false,"prerelease":false}'))
    assert r.latest_release()['version']=='0.11.0'
    assert r.version_tuple('0.11.0')>r.version_tuple('0.9.2')
    monkeypatch.setattr(r.urllib.request,'urlopen',lambda *args,**kwargs:io.BytesIO(b'{"tag_name":"v0.12.0-rc1","draft":false,"prerelease":true}'))
    with pytest.raises(ValueError):r.latest_release()

def test_vote_style_and_stream_cache(client):
    state=client.get('/api/admin/state',headers=AUTH).json()
    assert state['settings']['vote_style']=='contrast'
    cfg=state['settings'];cfg['vote_style']='soft'
    assert client.put('/api/admin/settings',headers=AUTH,json=cfg).is_success
    assert client.get('/api/state?view=vote').json()['settings']['vote_style']=='soft'
    s=activate(client)
    import json
    before=json.loads(a.stream_snapshot('display'))
    assert before['event']['rounds'][0]['total']==0
    assert submit(client,payload(s)).is_success
    after=json.loads(a.stream_snapshot('display'))
    assert after['event']['rounds'][0]['total']==1
    assert 'results' not in json.loads(a.stream_snapshot('vote'))['event']['rounds'][0]

def test_yandex_integration_aggregate_and_privacy(client,monkeypatch):
    import yandex_forms as yf
    sid='a'*24
    def mock(org,token,path,params=None):
        assert org=='123456' and token=='oauth-test-secret'
        if path=='/v1/users/me/':return {'id':1}
        if path=='/v1/surveys':return {'result':[{'id':sid,'name':'Опрос','is_published':True}]}
        if path.endswith('/questions'):return {'pages':[{'items':[{'id':10,'label':'Выбор','type':'enum','widget':'checkbox','items':[{'label':'Да'},{'label':'Нет'}]},{'id':11,'label':'ФИО','type':'string'}]}]}
        if '/answers' in path:
            return {'columns':[{'id':10}],'answers':[{'id':1,'data':[{'value':['Да','Нет']}]},{'id':2,'data':[{'value':['Да']}]},{'id':2,'data':[{'value':['Да']}]}]}
        raise AssertionError(path)
    monkeypatch.setattr(yf,'request',mock)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'123456','token':'oauth-test-secret'}).is_success
    assert client.get('/api/admin/yandex/forms',headers=AUTH).json()['forms'][0]['id']==sid
    assert 'oauth-test-secret' not in client.get('/api/admin/yandex',headers=AUTH).text
    assert client.get('/api/admin/yandex/forms/'+sid,headers=AUTH).json()['questions'][1]['supported'] is False
    response=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Импорт','questions':[10]})
    assert response.is_success,response.text
    created=response.json();eid=created['id'];rid=created['round']
    assert a.yf_sync(eid)
    assert a.yf_sync(eid)
    assert client.post('/api/admin/control',headers=AUTH,json={'event':eid,'round':rid,'opened':False,'display':'live'}).is_success
    public=client.get('/api/state').json()
    assert public['event']['rounds'][0]['total']==2
    assert public['event']['rounds'][0]['results'][0]=={'total':2,'counts':[2,1]}
    assert 'oauth-test-secret' not in client.get('/api/state').text
    assert 'results' not in client.get('/api/state?view=vote').json()['event']['rounds'][0]
    assert client.get(f'/api/admin/report/{eid}/xlsx',headers=AUTH).is_success
    assert client.get(f'/api/admin/report/{eid}/pdf',headers=AUTH).is_success
    assert b'<svg' in client.get(f'/api/admin/yandex/events/{eid}/qr',headers=AUTH).content
    assert client.post('/api/admin/control',headers=AUTH,json={'event':eid,'round':rid,'opened':True,'display':'live'}).status_code==409
    def unavailable(*args,**kw):raise yf.FormsError('Нет связи')
    monkeypatch.setattr(yf,'request',unavailable)
    assert not a.yf_sync(eid)
    public=client.get('/api/state').json()
    assert public['external']['stale'] and public['event']['rounds'][0]['total']==2
    assert client.get('/api/admin/yandex').status_code==401
    assert b'oauth-test-secret' not in client.get('/api/admin/backup',headers=AUTH).content

def test_yandex_pagination_and_dedup(monkeypatch):
    import yandex_forms as yf
    sid='b'*24;path='/v1/surveys/'+sid+'/answers'
    def get(org,token,p,params=None):
        if params:
            assert params['questions']=='10' and params['date_from']=='2026-01-01T00:00:00+00:00'
            return {'columns':[{'id':10}],'answers':[{'id':1,'data':[{'value':['Да']}]}],'next':{'next_url':path+'?id=1'}}
        return {'answers':[{'id':1,'data':[{'value':['Да']}]},{'id':2,'data':[{'value':['Нет']}]}]}
    monkeypatch.setattr(yf,'request',get)
    spec=[{'id':10,'kind':'enum','multi':False,'options':[{'label':'Да'},{'label':'Нет'}]}]
    assert yf.aggregate('123','secret',sid,spec,'2026-01-01T00:00:00+00:00')=={'total':2,'results':[{'total':2,'counts':[1,1]}]}

@pytest.fixture
def yandex_event(client, monkeypatch):
    sid = 'a' * 24

    def request(org, token, path, params=None):
        if path.endswith('/questions'):
            return {'pages': [{'items': [{'id': 10, 'label': 'Вопрос', 'type': 'boolean'}]}]}
        if path == '/v1/surveys':
            return {'result': []}
        return {}

    monkeypatch.setattr(a.yf, 'request', request)
    monkeypatch.setattr(a, 'YF_DUE', {})
    assert client.put('/api/admin/yandex', headers=AUTH, json={'org': '123', 'token': 'mock-token'}).is_success
    response = client.post('/api/admin/yandex/events', headers=AUTH, json={
        'form_id': sid, 'title': 'Яндекс Формы', 'questions': [10], 'interval': 3600,
    })
    assert response.is_success
    return response.json()


def test_yandex_period_change_during_sync(client, monkeypatch, yandex_event):
    eid = yandex_event['id']
    path = f'/api/admin/yandex/events/{eid}'
    control = {'event': eid, 'round': yandex_event['round'], 'opened': False, 'display': 'live'}
    assert client.post('/api/admin/control', headers=AUTH, json=control).is_success
    config = {'interval': 3600, 'enabled': True}
    date = '2026-01-01T00:00:00+00:00'
    calls = []

    def aggregate(org, token, sid, spec, date_from, date_to):
        calls.append(date_from)
        if len(calls) == 2:
            assert client.put(path, headers=AUTH, json={**config, 'date_from': date}).is_success
        return {'total': 1, 'results': [{'total': 1, 'counts': [int(bool(date_from)), int(not date_from)]}]}

    monkeypatch.setattr(a.yf, 'aggregate', aggregate)
    assert a.yf_sync(eid)
    assert not a.yf_sync(eid)
    assert client.get('/api/state').json()['event']['rounds'][0]['total'] == 0
    a.yf_sync_pending(threading.Event())
    a.yf_sync_pending(threading.Event())
    assert calls == ['', '', date]
    assert client.get('/api/state').json()['event']['rounds'][0]['counts'] == [1, 0]


def test_yandex_manual_request_during_sync(client, monkeypatch, yandex_event):
    eid = yandex_event['id']
    calls = []

    def aggregate(*args):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            assert client.post(f'/api/admin/yandex/events/{eid}/sync', headers=AUTH).is_success
        return {'total': len(calls), 'results': [{'total': len(calls), 'counts': [len(calls), 0]}]}

    monkeypatch.setattr(a.yf, 'aggregate', aggregate)
    assert a.yf_sync(eid)
    a.yf_sync_pending(threading.Event())
    a.yf_sync_pending(threading.Event())
    assert calls == [1, 2]
    assert client.get('/api/admin/yandex', headers=AUTH).json()['sources'][0]['total'] == 2


def test_yandex_recovers_in_progress_job(client, monkeypatch, yandex_event):
    eid = yandex_event['id']
    assert client.post(f'/api/admin/yandex/events/{eid}/sync', headers=AUTH).is_success
    with a.db(True) as c:
        c.execute("UPDATE yandex_sync_jobs SET state='running' WHERE event_id=?", (eid,))
    a.init()
    monkeypatch.setattr(a.yf, 'aggregate', lambda *args: {'total':1,'results':[{'total':1,'counts':[1,0]}]})
    a.yf_sync_pending(threading.Event())
    source = client.get('/api/admin/yandex', headers=AUTH).json()['sources'][0]
    assert source['sync_state']=='success' and source['total']==1


def test_console_checks_full_backup_from_previous_release(client, tmp_path):
    import sqlite3
    import subprocess
    from contextlib import closing

    backup = tmp_path/'archive'
    backup.mkdir()
    (backup/'votemera.db').write_bytes(client.get('/api/admin/backup', headers=AUTH).content)
    with closing(sqlite3.connect(backup/'votemera.db')) as c, c:
        c.execute('DROP TABLE yandex_sync_jobs')
        c.execute('PRAGMA user_version=0')
    with a.access_db() as src, closing(sqlite3.connect(backup/'votemera.db.access')) as dst, dst:
        src.backup(dst)
        dst.execute('DROP TABLE access_sessions')
        dst.execute('DROP INDEX terminal_keys_device')
        dst.execute('ALTER TABLE terminal_keys DROP COLUMN device_id')
        dst.execute('PRAGMA user_version=0')
    (backup/'server.env').write_text('VOTEMERA_DB=/var/lib/votemera/votemera.db\nVOTEMERA_HOST=127.0.0.1\nVOTEMERA_PORT=8080\n')
    checked = subprocess.run(['bash','scripts/restore-backup.sh','--check',str(backup)], capture_output=True, text=True)
    assert checked.returncode==0, checked.stderr
    assert client.post('/api/admin/restore', headers=AUTH, content=(backup/'votemera.db').read_bytes()).is_success


def test_yandex_invalid_period_returns_validation_error(client, yandex_event):
    eid = yandex_event['id']
    response = client.put(f'/api/admin/yandex/events/{eid}', headers=AUTH, json={
        'interval': 5, 'enabled': True, 'date_from': '2026-01-01T09:00:00',
    })
    assert response.status_code == 422
    assert 'часовым поясом' in response.json()['detail']


def test_yandex_cloud_org_headers(client,monkeypatch):
    import yandex_forms as yf
    import json
    from contextlib import contextmanager
    cloud='bpf2c65rqcl8abcdefgh'
    captured=[]
    class MockResponse:
        def read(self,n):return b'{"result":[]}'
    class MockOpener:
        @contextmanager
        def open(self,req,timeout):
            captured.append(dict(req.header_items()))
            yield MockResponse()
    monkeypatch.setattr(yf,'build_opener',lambda *args:MockOpener())
    for org,header in [('123456','X-org-id'),(cloud,'X-cloud-org-id')]:
        response=client.put('/api/admin/yandex',headers=AUTH,json={'org':org,'token':'OAuth mock-secret-123'})
        assert response.is_success,response.text
        assert client.get('/api/admin/yandex/forms',headers=AUTH).is_success
        assert client.get('/api/admin/yandex',headers=AUTH).json()['org_header'].lower()==header.lower()
        for request_headers in captured[-3:]:
            assert request_headers[header.capitalize()]==org
            assert request_headers['Authorization']=='OAuth mock-secret-123'
            assert ('X-cloud-org-id' if header=='X-org-id' else 'X-org-id').capitalize() not in request_headers
    before=len(captured)
    response=client.put('/api/admin/yandex',headers=AUTH,json={'org':'X-Cloud-Org-Id: '+cloud,'token':'mock-secret-123'})
    assert response.status_code==422 and 'mock-secret-123' not in response.text
    assert len(captured)==before
    assert client.get('/api/admin/yandex',headers=AUTH).json()['org']==cloud
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':cloud,'token':'invalid token'}).status_code==422

def test_yandex_display_question_order(client,monkeypatch):
    import json
    import yandex_forms as yf
    sid='b'*24
    def mock(org,token,path,params=None):
        if path=='/v1/users/me/':return {}
        if path=='/v1/surveys':return {'result':[]}
        if path.endswith('/questions'):return {'pages':[{'items':[{'id':i,'label':f'Вопрос {i}','type':'enum','items':[{'label':'Да'},{'label':'Нет'}]} for i in (10,11)]}]}
        if '/answers' in path:return {'columns':[{'id':10},{'id':11}],'answers':[]}
        raise AssertionError(path)
    monkeypatch.setattr(yf,'request',mock)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'bpf123456789','token':'mock-secret-123'}).is_success
    created=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Настройка экрана','questions':[10,11]}).json()
    eid=created['id'];rid=created['round']
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json={'order':[1],'seconds':15,'slides':[]}).is_success
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json={'order':[1],'seconds':15,'slides':[{'mode':'live','question':1}]}).status_code==409
    assert client.post('/api/admin/control',headers=AUTH,json={'event':eid,'round':rid,'opened':False,'display':'hidden'}).is_success
    assert client.get('/api/admin/state',headers=AUTH).json()['event']['presentation']['order']==[1]
    assert 'results' not in client.get('/api/state').json()['event']['rounds'][0]

@pytest.mark.parametrize('size,multi',[(7,False),(30,True),(200,True)])
def test_yandex_many_options(client,monkeypatch,size,multi):
    import csv,io
    from openpyxl import load_workbook
    import yandex_forms as yf
    sid='c'*24
    labels=[f'Вариант {i+1}' for i in range(size)]
    def mock(org,token,path,params=None):
        if path=='/v1/users/me/':return {}
        if path=='/v1/surveys':return {'result':[]}
        if path.endswith('/questions'):return {'pages':[{'items':[{'id':10,'label':'Длинный вопрос','type':'enum','widget':'checkbox' if multi else 'radio','items':[{'label':v} for v in labels]}]}]}
        if '/answers' in path:return {'columns':[{'id':10}],'answers':[{'id':1,'data':[{'value':[labels[0],labels[-1]] if multi else labels[-1]}]},{'id':2,'data':[{'value':labels[-1]}]}]}
        raise AssertionError(path)
    monkeypatch.setattr(yf,'request',mock)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'123456','token':'mock-secret-123'}).is_success
    question=client.get('/api/admin/yandex/forms/'+sid,headers=AUTH).json()['questions'][0]
    assert question['supported'] and len(question['options'])==size
    result=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Длинный список','questions':[10]})
    assert result.is_success,result.text
    event=result.json()
    assert a.yf_sync(event['id'])
    assert client.post('/api/admin/control',headers=AUTH,json={'event':event['id'],'round':event['round'],'opened':False,'display':'live'}).is_success
    r=client.get('/api/state').json()['event']['rounds'][0]['results'][0]
    assert len(r['counts'])==size and r['total']==2 and r['counts'][-1]==2 and r['counts'][0]==int(multi)
    eid=event['id']
    csv_response=client.get(f'/api/admin/export/{eid}',headers=AUTH)
    assert len(list(csv.reader(io.StringIO(csv_response.content.decode('utf-8-sig')),delimiter=';')))==size+1
    xlsx=client.get(f'/api/admin/report/{eid}/xlsx',headers=AUTH)
    assert xlsx.is_success,xlsx.text if not xlsx.is_success else ''
    wb=load_workbook(io.BytesIO(xlsx.content))
    assert wb['Результаты'].max_row==size+1 and len(wb['Вопрос 1']._charts)==(size+19)//20
    assert client.get(f'/api/admin/report/{eid}/pdf',headers=AUTH).content.startswith(b'%PDF')
    backup=client.get('/api/admin/backup',headers=AUTH)
    assert client.post('/api/admin/restore',headers=AUTH,content=backup.content).is_success
    assert client.get('/api/admin/state',headers=AUTH).json()['event']['rounds'][0]['results'][0]==r
    # Local ballots retain the existing six-option limit.
    assert client.post('/api/admin/event',headers=AUTH,json={'title':'Локальное','rounds':['Этап'],'questions':[{'question':'Вопрос','options':question['options'][:7]}]}).status_code==422

def test_yandex_option_limit(monkeypatch):
    import yandex_forms as yf
    monkeypatch.setattr(yf,'request',lambda *args: {'pages':[{'items':[{'id':10,'label':'Вопрос','type':'enum','items':[{'label':str(i)} for i in range(yf.MAX_OPTIONS+1)]}]}]})
    q=yf.questions('123','secret','a'*24)[0]
    assert not q['supported'] and q['option_count']==yf.MAX_OPTIONS+1

def test_hide_zero_display_settings(client):
    state=client.get('/api/admin/state',headers=AUTH).json()
    cfg=state['settings']
    assert cfg['display_hide_zero'] is True and cfg['display_hide_zero_threshold']==7
    # A client from the previous release can still submit settings.
    old={k:v for k,v in cfg.items() if k not in ('display_hide_zero','display_hide_zero_threshold')}
    assert client.put('/api/admin/settings',headers=AUTH,json=old).is_success
    for enabled,threshold in [(False,7),(True,20)]:
        assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'display_hide_zero':enabled,'display_hide_zero_threshold':threshold}).is_success
        public=client.get('/api/state').json()['settings']
        assert public['display_hide_zero'] is enabled and public['display_hide_zero_threshold']==threshold
    for invalid in (6,201):
        assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'display_hide_zero_threshold':invalid}).status_code==422


@pytest.mark.parametrize('widget,sort,source,labels',[
    ('radio','natural',None,['Первый','Второй']),
    ('radio','sort',{},['А','Б','В']),
    ('dropdown','shuffle',{'name':'survey_question_choice','params':[]},['А','Б']),
    ('radio','',None,['Единственный']),
    ('checkbox','shuffle',None,['А','Б']),
])
def test_yandex_fixed_choice_order_and_single_option(client,monkeypatch,widget,sort,source,labels):
    sid='d'*24
    items=[{'label':label,'id':i+1} for i,label in enumerate(labels)]
    def request(org,token,path,params=None):
        if path=='/v1/surveys':return {'result':[]}
        if path.endswith('/questions'):
            return {'pages':[{'items':[{'id':10,'label':'Да или нет','type':'boolean'},{'id':11,'label':'Выберите ответ','type':'enum','widget':widget,'modify_choices':sort,'data_source':source,'items':items,'validators':[{'type':'single'}]}]}]}
        if '/answers' in path:
            return {'columns':[{'id':10},{'id':11}],'answers':[{'id':1,'data':[{'value':True},{'value':[{'label':labels[-1]}]}]},{'id':2,'data':[{'value':False},{'value':labels[0]}]}]}
        return {}
    monkeypatch.setattr(a.yf,'request',request)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'123456','token':'mock-token-123'}).is_success
    questions=client.get('/api/admin/yandex/forms/'+sid,headers=AUTH).json()['questions']
    assert all(q['supported'] for q in questions)
    assert questions[1]['multi'] is False
    assert [o['label'] for o in questions[1]['options']]==labels
    response=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Опрос','questions':[10,11]})
    assert response.is_success,response.text
    e=response.json()
    assert a.yf_sync(e['id'])
    assert client.post('/api/admin/control',headers=AUTH,json={'event':e['id'],'round':e['round'],'opened':False,'display':'live'}).is_success
    results=client.get('/api/state').json()['event']['rounds'][0]['results']
    counts=[0]*len(labels);counts[0]+=1;counts[-1]+=1
    assert results==[{'counts':[1,1],'total':2},{'counts':counts,'total':2}]
    backup=client.get('/api/admin/backup',headers=AUTH)
    assert client.post('/api/admin/restore',headers=AUTH,content=backup.content).is_success

def test_yandex_unsupported_reasons():
    import yandex_forms as yf
    base={'type':'enum','items':[{'label':'А'},{'label':'Б'}]}
    for q,reason in [
        ({'type':'string'},'Неподдерживаемый тип вопроса'),
        ({**base,'data_source':{'name':'city'}},'Динамический источник вариантов'),
        ({**base,'items':[]},'Нет заданных вариантов ответа'),
        ({**base,'items':[{'label':'А'},{'label':'А'}]},'Есть повторяющиеся названия вариантов'),
        ({**base,'items':[{'label':' '}]},'Есть пустые названия вариантов'),
    ]:
        assert yf.question_options(q)[1]==reason


def test_yandex_refresh_order_preserves_counts_colors_and_exports(client,monkeypatch):
    import csv,io
    sid='e'*24
    labels=['В','А','Б','Г','Д','Е','Ж']
    order=list(labels)
    def request(org,token,path,params=None):
        if path=='/v1/surveys':return {'result':[]}
        if path.endswith('/questions'):return {'pages':[{'items':[{'id':10,'label':'Вопрос','type':'enum','widget':'radio','modify_choices':'natural','items':[{'id':labels.index(v)+1 if v in labels else 99,'label':v} for v in order]}]}]}
        if '/answers' in path:return {'columns':[{'id':10}],'answers':[{'id':i,'data':[{'value':v}]} for i,v in enumerate(['В','В','Ж','А'],1)]}
        return {}
    monkeypatch.setattr(a.yf,'request',request)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'123456','token':'mock-token-123'}).is_success
    e=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Порядок формы','questions':[10]}).json()
    eid=e['id'];path=f'/api/admin/yandex/events/{eid}/order'
    assert a.yf_sync(eid)
    assert client.post('/api/admin/control',headers=AUTH,json={'event':eid,'round':e['round'],'opened':False,'display':'live'}).is_success
    def snapshot():return client.get('/api/state').json()['event']
    before=snapshot()
    assert [o['label'] for o in before['questions'][0]['options']]==labels
    colors={o['label']:o['color'] for o in before['questions'][0]['options']}
    assert before['rounds'][0]['results'][0]['counts']==[2,1,0,0,0,0,1]
    assert client.post(path).status_code==401
    assert client.post(path,headers=AUTH).json()=={'changed':False}
    order[:]=['Ж','Е','Д','Г','Б','А','В']
    assert client.post(path,headers=AUTH).json()=={'changed':True}
    after=snapshot()
    assert [o['label'] for o in after['questions'][0]['options']]==order
    assert {o['label']:o['color'] for o in after['questions'][0]['options']}==colors
    assert after['rounds'][0]['results'][0]=={'counts':[1,0,0,0,0,1,2],'total':4}
    assert a.yf_sync(eid)
    assert snapshot()['rounds'][0]['results'][0]==after['rounds'][0]['results'][0]
    rows=list(csv.reader(io.StringIO(client.get(f'/api/admin/export/{eid}',headers=AUTH).content.decode('utf-8-sig')),delimiter=';'))
    assert [r[3] for r in rows[1:]]==order
    order[0]='Новый вариант'
    assert client.post(path,headers=AUTH).status_code==409
    assert snapshot()['questions']==after['questions']


def test_yandex_refresh_structure_atomic_and_preserves_event(client,monkeypatch):
    sid='f'*24
    stage={'value':'old'}
    def request(org,token,path,params=None):
        if path=='/v1/surveys':return {'result':[]}
        if path.endswith('/questions'):
            old=stage['value']=='old'
            return {'pages':[{'items':[
                {'id':10,'type':'enum','label':'Старый вопрос' if old else 'Новый текст','items':[{'label':v} for v in (['А','Б'] if old else ['Б','А','В'])]},
                {'id':11,'type':'boolean','label':'Второй'},
                *([] if old else [{'id':12,'type':'boolean','label':'Добавленный'}])
            ]}]}
        if '/answers' in path:
            wanted=[int(x) for x in params['questions'].split(',')]
            values={10:'Неизвестно' if stage['value']=='broken' else 'Б',11:True,12:False}
            return {'columns':[{'id':qid} for qid in wanted],'answers':[{'id':1,'data':[{'value':values[qid]} for qid in wanted]}]}
        return {}
    monkeypatch.setattr(a.yf,'request',request)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'123456','token':'mock-token-123'}).is_success
    event=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Не менять','questions':[10,11],'interval':30,'date_from':'2026-01-01T00:00:00+00:00'}).json()
    eid=event['id'];rid=event['round'];path=f'/api/admin/yandex/events/{eid}/structure'
    assert a.yf_sync(eid)
    assert client.post('/api/admin/control',headers=AUTH,json={'event':eid,'round':rid,'opened':False,'display':'live'}).is_success
    assert client.put(f'/api/admin/presentation/{eid}',headers=AUTH,json={'order':[1],'slides':[],'seconds':25}).is_success
    def snapshot():return client.get('/api/admin/state',headers=AUTH).json()
    before=snapshot()
    assert client.get(path).status_code==401
    stage['value']='new'
    preview=client.get(path,headers=AUTH).json()
    assert preview['selected']==[10,11] and [q['id'] for q in preview['questions']]==[10,11,12]
    body={'questions':[12,11,10],'revision':preview['revision'],'schema':preview['schema']}
    stage['value']='broken'
    response=client.post(path,headers=AUTH,json=body)
    assert response.status_code==502 and 'не изменено' in response.json()['detail']
    assert snapshot()['event']==before['event']
    stage['value']='new'
    assert client.post(path,headers=AUTH,json={**body,'schema':'0'*64}).status_code==409
    assert client.post(path,headers=AUTH,json={**body,'questions':[10,10]}).status_code==422
    response=client.post(path,headers=AUTH,json=body)
    assert response.is_success,response.text
    after=snapshot()
    assert after['event']['id']==eid and after['round']==rid and after['display']=='live'
    assert after['event']['title']=='Не менять'
    assert [q['question'] for q in after['event']['questions']]==['Новый текст','Второй','Добавленный']
    assert after['event']['rounds'][0]['results']==[{'counts':[1,0,0],'total':1},{'counts':[1,0],'total':1},{'counts':[0,1],'total':1}]
    assert after['event']['presentation']['order']==[1,2] and after['event']['presentation']['seconds']==25
    old_colors={o['label']:o['color'] for o in before['event']['questions'][0]['options']}
    assert all(o['color']==old_colors[o['label']] for o in after['event']['questions'][0]['options'][:2])
    source=client.get('/api/admin/yandex',headers=AUTH).json()['sources'][0]
    assert source['interval']==30 and source['date_from']=='2026-01-01T00:00:00+00:00' and source['enabled']
    assert client.post(path,headers=AUTH,json=body).status_code==409
    preview=client.get(path,headers=AUTH).json()
    assert client.post(path,headers=AUTH,json={'questions':[12],'revision':preview['revision'],'schema':preview['schema']}).is_success
    after=snapshot()
    assert after['event']['presentation']['order']==[0]
    assert after['event']['rounds'][0]['results']==[{'counts':[0,1],'total':1}]
    assert a.yf_sync(eid)
    backup=client.get('/api/admin/backup',headers=AUTH)
    assert client.post('/api/admin/restore',headers=AUTH,content=backup.content).is_success


def test_yandex_cross_multi_pairs_and_visibility(client,monkeypatch):
    sid='9'*24
    def request(org,token,path,params=None):
        if path=='/v1/surveys':return {'result':[]}
        if path.endswith('/questions'):return {'pages':[{'items':[
            {'id':10,'label':'Группа','type':'enum','widget':'checkbox','items':[{'label':'А'},{'label':'Б'}]},
            {'id':11,'label':'Инструменты','type':'enum','widget':'checkbox','items':[{'label':'X'},{'label':'Y'}]}
        ]}]}
        if '/answers' in path:return {'columns':[{'id':10},{'id':11}],'answers':[
            {'id':1,'data':[{'value':['А','Б','А']},{'value':['X','Y','Y']}]},
            {'id':2,'data':[{'value':['А']},{'value':['Y']}]},
            {'id':3,'data':[{'value':['Б']},{'value':None}]},
            {'id':4,'data':[{'value':None},{'value':['X']}]},
            {'id':1,'data':[{'value':['А']},{'value':['X']}]}
        ]}
        return {}
    monkeypatch.setattr(a.yf,'request',request)
    assert client.put('/api/admin/yandex',headers=AUTH,json={'org':'123456','token':'mock-token-123'}).is_success
    e=client.post('/api/admin/yandex/events',headers=AUTH,json={'form_id':sid,'title':'Связи','questions':[10,11]}).json()
    eid=e['id'];rid=e['round']
    assert a.yf_sync(eid)
    assert client.post('/api/admin/control',headers=AUTH,json={'event':eid,'round':rid,'opened':False,'display':'analysis'}).is_success
    def cross():return client.get('/api/state').json()['event']['rounds'][0]['cross']
    assert cross()=={'matrix':[[1,2],[1,1]],'totals':[2,1],'total':2,'unpaired':2}
    assert 'cross' not in client.get('/api/state?view=vote').json()['event']['rounds'][0]
    assert client.get(f'/api/admin/cross-export/{eid}').status_code==401
    report=client.get(f'/api/admin/cross-export/{eid}',headers=AUTH)
    assert report.is_success and '100.00' in report.text
    assert client.put(f'/api/admin/analysis/{eid}',headers=AUTH,json={'first':1,'second':0,'chart':'heatmap'}).is_success
    assert cross() is None
    assert client.get(f'/api/admin/cross-export/{eid}',headers=AUTH).status_code==409
    a.yf_sync_pending(threading.Event())
    assert cross()=={'matrix':[[1,1],[2,1]],'totals':[1,2],'total':2,'unpaired':2}
    assert client.patch('/api/admin/live',headers=AUTH,json={'display':'hidden'}).is_success
    assert 'cross' not in client.get('/api/state').json()['event']['rounds'][0]
    assert client.get('/api/admin/state',headers=AUTH).json()['event']['rounds'][0]['cross']['total']==2
    backup=client.get('/api/admin/backup',headers=AUTH)
    assert client.post('/api/admin/restore',headers=AUTH,content=backup.content).is_success
    assert client.get('/api/admin/state',headers=AUTH).json()['event']['rounds'][0]['cross']['total']==2

def test_projector_display_style(client):
    cfg=client.get('/api/admin/state',headers=AUTH).json()['settings']
    assert cfg['display_style']=='standard'
    for style in ('projector','standard'):
        assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'display_style':style}).is_success
        assert client.get('/api/state').json()['settings']['display_style']==style
    assert client.put('/api/admin/settings',headers=AUTH,json={**cfg,'display_style':'invalid'}).status_code==422
    old={k:v for k,v in cfg.items() if k!='display_style'}
    assert client.put('/api/admin/settings',headers=AUTH,json=old).is_success
    assert client.get('/api/state').json()['settings']['display_style']=='standard'
