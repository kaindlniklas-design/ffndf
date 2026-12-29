"""SQLite and route logic smoke test, with minimal mocked Flask transport.
Run with: python3 test_sqlite.py
No server or external modules required. Use only a temporary database.
"""
import os, tempfile, types, sys, importlib
class Response:
    def __init__(self,body=None,**kwargs): self.body=body;self.cookies={};self.headers=kwargs.get('headers',{})
    def set_cookie(self,k,v,**kwargs): self.cookies[k]=v
    def delete_cookie(self,k,**kwargs):self.cookies.pop(k,None)
class Flask:
    def __init__(self,*a):self.config={}
    def __getattr__(self,k):return lambda *args,**kwargs: args[0] if args and callable(args[0]) else lambda fn:fn
class Args(dict):
    def get(self,k,d=None,type=None):
        v=super().get(k,d)
        try:return type(v) if type else v
        except (ValueError,TypeError):return d
class Request:
    def __init__(self):self.body={};self.args=Args();self.cookies={}
    def get_json(self,**kwargs):return self.body
req=Request()
flask=types.ModuleType('flask');flask.Flask=Flask;flask.Response=Response;flask.jsonify=lambda **kw:Response(kw);flask.request=req
with tempfile.TemporaryDirectory() as tmp:
    os.environ['FFNDF_DB']=tmp+'/test.sqlite3';os.environ['REGISTRATION_CODE']='test-code-not-for-production'
    sys.modules['flask']=flask
    import app as a
    def call(fn,body=None,*args):
        req.body=body or {};result=fn(*args);return result if isinstance(result,tuple) else (result,200)
    def ok(fn,body=None,*args):
        res,status=call(fn,body,*args);assert status in (200,201),(fn.__name__,status,res.body);return res
    assert call(a.api_sponsors)[1]==401
    assert call(a.api_register,{'registration_code':'wrong'})[1]==403
    reg=ok(a.api_register,{'registration_code':os.environ['REGISTRATION_CODE'],'display_name':'Test','email':'test@example.invalid','password':'Strong-Password-Test'})
    req.cookies=reg.cookies
    assert a.current_user()['role']=='admin'
    assert call(a.api_login,{'email':'test@example.invalid','password':'wrong'})[1]==401
    req.cookies=ok(a.api_login,{'email':'test@example.invalid','password':'Strong-Password-Test'}).cookies
    year=2027;req.args=Args(year=str(year))
    sid=ok(a.api_sponsor_create,{'year':year,'company':'Muster A','package':'Gold','status':'Zugesagt','amount':'300','received_amount':'100','benefits':'A\nB','completed_benefits':['A','other']}).body['id']
    d=ok(a.api_dashboard).body;assert d['pledged']==300 and d['paid']==100 and d['open']==200,d
    s=ok(a.api_sponsors).body['sponsors'][0];assert s['completed_benefits']==['A'] and s['paid'] is False
    ok(a.api_sponsor_update,{'year':year,'company':'Muster A','package':'Gold','status':'Zugesagt','amount':'300','received_amount':'300','benefits':'A\nB','completed_benefits':['A','B']},sid)
    assert ok(a.api_dashboard).body['paid']==300
    assert ok(a.api_sponsors).body['sponsors'][0]['paid']
    number=ok(a.api_invoice_number,None,sid).body['invoice_number'];assert number=='2027-001',number
    assert ok(a.api_invoice_number,None,sid).body['invoice_number']==number
    assert call(a.api_sponsor_delete,None,sid)[1]==409
    did=ok(a.api_donation_create,{'year':year,'donor':'Testspender','kind':'Geldspende','amount':'100','received_amount':'20','purpose':'Fahrzeug'}).body['id']
    ok(a.api_donation_update,{'year':year,'donor':'Testspender','kind':'Geldspende','amount':'100','received_amount':'100','thanked':True},did)
    ok(a.api_donation_create,{'year':year,'kind':'Sachspende','amount':'200','description':'Getränke','received':True})
    assert call(a.api_donation_create,{'year':year,'kind':'Geldspende','amount':'-5','received_amount':'0'})[1]==400
    assert call(a.api_donation_update,{'year':year,'kind':'Geldspende','amount':'100','received_amount':'100','cancelled':True},did)[1]==400
    donations=ok(a.api_donations).body['donations']; assert len(donations)==2
    assert sum(x['received_amount'] for x in donations)==100
    assert 'Testspender' in ok(a.api_donation_export).body
    assert 'Zahlungseingang EUR' in ok(a.api_export).body
    assert ok(a.api_rollover,{'from_year':year,'to_year':year+1}).body['count']==1
    assert ok(a.api_rollover,{'from_year':year,'to_year':year+1}).body['count']==0
    req.args=Args(year=str(year+1))
    row=ok(a.api_sponsors).body['sponsors'][0];assert not row['paid'] and row['received_amount']==0 and row['invoice_number']=='' and row['completed_benefits']==[]
    assert ok(a.api_dashboard).body['paid']==0
    assert year in ok(a.api_years).body['years']
    a.init_db()
    assert len(ok(a.api_sponsors).body['sponsors'])==1
    req.args=Args()
    system=ok(a.api_system).body
    assert system["installed"]=="2.0.4" and len(system["history"])==5
    req.args=Args(check="1")
    class MockRelease:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,n): return b'{"version":"2.0.5","released_at":"2026-12-29","history":[{"version":"2.0.5","date":"2026-12-29","changes":["Test"]}]}'
    a.urllib.request.urlopen=lambda *args,**kwargs:MockRelease()
    remote=ok(a.api_system).body
    assert remote["update_available"] and remote["latest"]=="2.0.5"
    def unavailable(*args,**kwargs): raise OSError("offline")
    a.urllib.request.urlopen=unavailable
    offline=ok(a.api_system).body
    assert offline["check_error"] and offline["installed"]=="2.0.4"
    print("OK: Installierte Version, Versionshistorie, verfügbare Version und Offline-Fallback.")
    print('OK: SQLite-Schema, Registrierung/Login, Sponsoring, Teil-/Vollzahlung, Werbeleistungen, Rechnungsnummer, Geld-/Sachspenden, Export, Jahresübernahme, Wiederstart.')
