"""Approved GUI semantics, disclosure and layout contracts on real rendered pages."""
from html.parser import HTMLParser
from pathlib import Path
import re

import pytest
from test_orchestrator import env
from test_workspace import HDR, client, job, accepted
from test_local_acceptance import new, success


class Markup(HTMLParser):
    def __init__(self, text):
        super().__init__(); self.ids=[]; self.form_depth=0; self.forms=[]; self.in_title=False
        self.title_text='';self.main_nav=False;self.main_links=[];self.details=[]
        self.feed(text)
    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if self.in_title: assert tag not in ('form','section','div','details','h1'), 'Markup leaked into title'
        if tag=='title':self.in_title=True
        if a.get('id'):self.ids.append(a['id'])
        if tag=='nav' and a.get('aria-label')=='Navegación principal': self.main_nav=True
        if tag=='a' and self.main_nav:self.main_links.append(a)
        if tag=='form':
            self.form_depth+=1;assert self.form_depth==1,'Nested forms';self.forms.append(a)
        if tag=='details':self.details.append(a)
    def handle_endtag(self,tag):
        if tag=='form':self.form_depth-=1
        if tag=='nav':self.main_nav=False
        if tag=='title':self.in_title=False
    def handle_data(self,data):
        if self.in_title:self.title_text+=data


def test_six_areas_real_routes_one_h1_and_no_duplicate_ids(env):
    record=job(env,'read',status='succeeded',result_json=accepted())
    c,_=client(env)
    for path in ('/','/tasks','/projects','/agents','/inbox','/settings','/operation',f'/jobs/{record["id"]}'):
        response=c.get(path,headers=HDR);assert response.status_code==200
        dom=Markup(response.text)
        assert len(dom.main_links)==6,path
        assert len(dom.ids)==len(set(dom.ids)),path
        assert response.text.count('<h1>')==1,path
        assert len(dom.title_text)<180,path
        assert all(a.get('href','').startswith('/') for a in dom.main_links)
        assert sum('aria-current' in a for a in dom.main_links)==1,path


def test_home_attention_precedes_agenda_and_avoids_stale_guarantees(env):
    c,_=client(env);text=c.get('/',headers=HDR).text
    assert text.index('id="attention"')<text.index('Agenda del día')
    assert 'Entregas por revisar' in text
    assert 'Esperan tu aceptación' not in text


def test_provenance_and_human_decision_remain_separate(env):
    jid=new(env.db);success(env.db,jid)
    c,_=client(env);text=c.get('/jobs/'+jid,headers=HDR).text
    assert all(value in text for value in ('AIO registró','Informe del agente','Opinión de','Decisión de una persona'))
    assert text.index('id="ticket-summary"') < text.index('id="result"') < text.index('id="workflow"')
    assert text.index('id="result"')<text.index('id="local-acceptance"')
    assert 'data-reading-toggle="job-reading"' in text
    assert 'id="technical-details" data-remember-open data-reading-detail >' in text
    assert f'action="/jobs/{jid}/acceptance"' in text
    assert 'name="fingerprint"' in text and 'name="expected_sequence"' in text
    assert 'name="checked_criteria"' in text and ' required' in text
    assert not re.search(r'name="checked_criteria"[^>]* checked',text)
    assert 'Registrar mi decisión' in text


def test_all_titles_plain_and_native_disclosure_available_without_js():
    for file in (Path(__file__).parents[1]/'orchestrator/templates').glob('*.html'):
        for title in re.findall(r'{% block title %}(.*?){% endblock %}',file.read_text(),re.S):
            assert not re.search(r'<(?:div|form|details|section)',title),file
    source=(Path(__file__).parents[1]/'orchestrator/templates/job.html').read_text()
    assert '<details' in source and '<summary>' in source
    assert 'data-reading-toggle="job-reading"' in source
    assert 'aria-expanded="false" hidden' in source


def test_b_visual_tokens_text_contrast():
    def luminance(color):
        values=[int(color[i:i+2],16)/255 for i in (0,2,4)]
        values=[x/12.92 if x<=.04045 else ((x+.055)/1.055)**2.4 for x in values]
        return sum(x*w for x,w in zip(values,(.2126,.7152,.0722)))
    for foreground,background in [('18232e','f6f7f9'),('5e6977','ffffff'),('4c3f8d','ffffff'),('ffffff','4c3f8d'),('382d70','efedf8'),('176449','ffffff'),('815512','fff0cb')]:
        a,b=sorted((luminance(foreground),luminance(background)))
        assert (b+.05)/(a+.05)>=4.5,(foreground,background)
