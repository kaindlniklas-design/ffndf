"""SQLite and route logic smoke test, with minimal mocked Flask transport.
Run with: python3 test_sqlite.py
No server or external modules required. Use only a temporary database.
"""
import os, tempfile, types, sys, importlib, io, json, sqlite3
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
    def __init__(self):self.body={};self.args=Args();self.cookies={};self.mimetype="application/json";self.form={};self.files={}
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
    admin_cookie=req.cookies
    commander=dict(display_name="Kommandant Test",email="cmd@example.invalid",role="commander",password="Test-Commander-123",active=True)
    treasurer=dict(display_name="Kassier Test",email="cash@example.invalid",role="treasurer",password="Test-Treasurer-123",active=True)
    cmd_id=ok(a.api_members_create,commander).body["id"]
    cash_id=ok(a.api_members_create,treasurer).body["id"]
    assert len(ok(a.api_members_list).body["members"])==3
    assert all("password_hash" not in m for m in ok(a.api_members_list).body["members"])
    assert call(a.api_members_create,commander)[1]==409
    assert call(a.api_members_create,dict(commander,email="new@example.invalid",role="admin"))[1]==400
    assert call(a.api_register,dict(commander,registration_code=os.environ["REGISTRATION_CODE"]))[1]==403
    assert call(a.api_members_update,commander,a.current_user()["id"])[1]==403
    req.cookies=ok(a.api_login,dict(email=commander["email"],password=commander["password"])).cookies
    cmd_cookie=req.cookies
    assert a.current_user()["role"]=="commander"
    assert call(a.api_members_list)[1]==403 and call(a.api_members_create,treasurer)[1]==403
    assert call(a.api_members_update,treasurer,cash_id)[1]==403
    assert call(a.api_dashboard)[1]==403
    assert ok(a.api_readonly_years).body["years"]
    req.cookies=admin_cookie
    ok(a.api_members_update,dict(commander,password="",active=False),cmd_id)
    req.cookies=cmd_cookie
    assert a.current_user() is None
    assert call(a.api_login,dict(email=commander["email"],password=commander["password"]))[1]==401
    req.cookies=admin_cookie
    ok(a.api_members_update,dict(commander,password="Reset-Commander-123",active=True),cmd_id)
    req.cookies=ok(a.api_login,dict(email=commander["email"],password="Reset-Commander-123")).cookies
    assert a.current_user()["role"]=="commander"
    ok(a.api_change_password,dict(current_password="Reset-Commander-123",new_password="New-Commander-123"))
    req.cookies=ok(a.api_login,dict(email=treasurer["email"],password=treasurer["password"])).cookies
    assert a.current_user()["role"]=="treasurer"
    treasurer_cookie=req.cookies
    req.cookies=admin_cookie
    print("OK: Mitglieder, Rollen, Sperre, Passwort-Reset, bestehende Sitzungen, Adminschutz.")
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
    # Simulate the predecessor schema: the new table does not yet exist.
    before=ok(a.api_sponsors).body["sponsors"][0]
    with a.db_connect() as conn:
        conn.execute("UPDATE app_settings SET tax_note=? WHERE id=1",(a.OLD_TAX_NOTE,))
        conn.execute("ALTER TABLE app_settings DROP COLUMN show_invoice_number")
        conn.execute("DROP TABLE invoice_layout")
        conn.execute("ALTER TABLE sponsors DROP COLUMN invoice_salutation")
        conn.execute("ALTER TABLE sponsors DROP COLUMN address_addition")
        conn.execute("ALTER TABLE sponsors DROP COLUMN salutation_mode")
        conn.execute("DROP TABLE fest_years")
        conn.execute("DROP TABLE sponsor_logos")
        conn.execute("DROP TABLE logo_assets")
        conn.execute("ALTER TABLE sponsors DROP COLUMN logo_received")
    a.init_db()
    assert ok(a.api_sponsors).body["sponsors"][0]==before
    assert ok(a.api_settings_get).body["settings"]["tax_note"]==a.DEFAULT_TAX_NOTE
    with a.db_connect() as conn:
        conn.execute("UPDATE app_settings SET tax_note=? WHERE id=1",("Eigener Hinweis",))
    a.init_db()
    assert ok(a.api_settings_get).body["settings"]["tax_note"]=="Eigener Hinweis"
    with a.db_connect() as conn:
        conn.execute("UPDATE app_settings SET tax_note=? WHERE id=1",(a.DEFAULT_TAX_NOTE,))
    annual=ok(a.api_fest_get,None,year).body
    assert annual["saved"] and annual["config"]["packages"]["Gold"]["amount"]==300
    cfg=annual["config"]
    cfg.update(event_name="Musterfest 2027",start_date="2027-08-07",end_date="2027-08-08",
               start_time="17:00",end_time="02:00",venue="Testplatz",contact="Testkontakt",
               sponsor_deadline="2027-07-01",payment_due="2027-07-15",event_notes="Programm",
               sponsoring_notes="Hinweis",catalog=["Plakat","Website","Tafel"])
    cfg["packages"]={"Bronze":{"amount":130,"benefits":["Plakat"]},
                     "Silber":{"amount":175,"benefits":["Website"]},
                     "Gold":{"amount":325,"benefits":["Website","Tafel"]}}
    assert call(a.api_fest_put,{"config":dict(cfg,end_date="2027-08-01")},year)[1]==400
    assert call(a.api_fest_put,{"config":dict(cfg,catalog=["Tafel"])},year)[1]==400
    assert call(a.api_fest_put,{"config":dict(cfg,catalog=["Plakat","Website","Tafel","tafel"])},year)[1]==400
    assert call(a.api_fest_get,None,1999)[1]==400
    ok(a.api_fest_put,{"config":cfg},year)
    assert ok(a.api_sponsors).body["sponsors"][0]==before
    assert ok(a.api_packages).body["packages"]["Gold"]==325
    assert ok(a.api_packages).body["benefits"]["Gold"]=="Website\nTafel"
    assert ok(a.api_fest_get,None,year+1).body["config"]["packages"]["Gold"]["amount"]==300
    new_id=ok(a.api_sponsor_create,{"year":year,"company":"Muster B","package":"Gold"}).body["id"]
    new=next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==new_id)
    assert new["amount"]==325 and new["benefits"]=="Website\nTafel" and new["completed_benefits"]==[]
    assert new["due_date"]=="2027-07-15"
    assert new["address_addition"]==""
    # Optional address line: create/update, validation, backward-compatible edit, export.
    assert call(a.api_sponsor_create,{"year":year,"company":"Muster","address_addition":{"invalid":True}})[1]==400
    assert call(a.api_sponsor_create,{"year":year,"company":"Muster","address_addition":"A\nB"})[1]==400
    payload={**new,"address_addition":" c/o Abteilung & Test "}
    ok(a.api_sponsor_update,payload,new_id)
    row=next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==new_id)
    assert row["address_addition"]=="c/o Abteilung & Test"
    assert call(a.api_sponsor_update,dict(row,address_addition="x"*251),new_id)[1]==400
    legacy={k:v for k,v in row.items() if k!="address_addition"}
    ok(a.api_sponsor_update,legacy,new_id)
    assert next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==new_id)["address_addition"]=="c/o Abteilung & Test"
    import csv
    rows=list(csv.DictReader(io.StringIO(ok(a.api_export).body.lstrip("\ufeff")),delimiter=";"))
    assert next(r for r in rows if r["Firma"]=="Muster B")["Adresszusatz"]=="c/o Abteilung & Test"
    ok(a.api_sponsor_update,dict(row,address_addition=""),new_id)
    assert next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==new_id)["address_addition"]==""
    ok(a.api_sponsor_update,dict(before,address_addition="Geschäftsstelle"),sid)
    before=next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==sid)
    assert before["address_addition"]=="Geschäftsstelle"

    # Explicitly deselected all default benefits and individually agreed amount.
    custom=ok(a.api_sponsor_create,{"year":year,"company":"Muster C","package":"Gold","amount":42,"benefits":""}).body["id"]
    custom_row=next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==custom)
    assert custom_row["amount"]==42 and custom_row["benefits"]==""
    ok(a.api_sponsor_delete,None,new_id)
    ok(a.api_sponsor_delete,None,custom)
    # Years with only festival settings are discoverable; values are independent.
    import copy
    target=copy.deepcopy(cfg);target.update(event_name="Musterfest 2029",start_date="2029-08-04",end_date="",payment_due="2029-07-15")
    target["packages"]["Gold"]={"amount":450,"benefits":["Plakat"]}
    assert call(a.api_rollover,{"from_year":year,"to_year":2029,"use_target_packages":True})[1]==409
    ok(a.api_fest_put,{"config":target},2029)
    assert 2029 in ok(a.api_years).body["years"]
    assert ok(a.api_rollover,{"from_year":year,"to_year":2029,"use_target_packages":True}).body["count"]==1
    req.args=Args(year="2029")
    rolled=ok(a.api_sponsors).body["sponsors"][0]
    assert rolled["amount"]==450 and rolled["benefits"]=="Plakat" and rolled["due_date"]=="2029-07-15"
    assert rolled["received_amount"]==0 and rolled["completed_benefits"]==[] and not rolled["invoice_number"]
    assert rolled["address_addition"]=="Geschäftsstelle"
    req.args=Args(year=str(year))
    assert ok(a.api_sponsors).body["sponsors"][0]==before
    assert ok(a.api_fest_get,None,year).body["config"]["packages"]["Gold"]["amount"]==325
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
    # The per-benefit endpoint changes one fulfilment at a time and preserves all other data.
    req.args=Args(year=str(year))
    assert call(a.api_benefit_completion,{"year":year,"benefit":"not agreed","completed":True},sid)[1]==409
    assert call(a.api_benefit_completion,{"year":year+1,"benefit":"A","completed":True},sid)[1]==404
    assert ok(a.api_benefit_completion,{"year":year,"benefit":"B","completed":False},sid).body["completed_benefits"]==["A"]
    assert ok(a.api_benefit_completion,{"year":year,"benefit":"B","completed":True},sid).body["completed_benefits"]==["A","B"]
    assert ok(a.api_benefit_completion,{"year":year,"benefit":"B","completed":True},sid).body["completed_benefits"]==["A","B"]
    assert ok(a.api_sponsors).body["sponsors"][0]["completed_benefits"]==["A","B"]
    logo_year=2030
    req.args=Args(year=str(logo_year))
    new={"year":logo_year,"company":"Logo Beispiel","package":"Silber","benefits":"Festflyer\nWebsite","logo_received":True}
    lid=ok(a.api_sponsor_create,new).body["id"]
    row=ok(a.api_sponsors).body["sponsors"][0]
    assert row["logo_received"] and not row["logo_name"]
    assert call(a.api_sponsor_logo,None,lid)[1]==404
    class Upload(io.BytesIO):
        def __init__(self,name,content):
            super().__init__(content);self.filename=name
    def multipart(fn,payload,name,content,*args):
        req.mimetype="multipart/form-data";req.form={"payload":json.dumps(payload)};req.files={"logo":Upload(name,content)}
        try:return call(fn,None,*args)
        finally:req.mimetype="application/json";req.form={};req.files={}
    sample=b"%PDF-1.4\n% test artwork\n"
    assert multipart(a.api_sponsor_update,new,"wrong.pdf",b"not a pdf",lid)[1]==400
    assert multipart(a.api_sponsor_update,new,"Logo Firma.pdf",sample,lid)[1]==200
    row=ok(a.api_sponsors).body["sponsors"][0]
    assert row["logo_received"] and row["logo_name"]=="Logo Firma.pdf" and row["logo_size"]==len(sample)
    downloaded=ok(a.api_sponsor_logo,None,lid)
    assert downloaded.body==sample and "attachment" in downloaded.headers["Content-Disposition"]
    assert "Logo%20Firma.pdf" in downloaded.headers["Content-Disposition"]
    old_cookies=req.cookies;req.cookies={}
    assert call(a.api_sponsor_logo,None,lid)[1]==401
    req.cookies=old_cookies
    assert ok(a.api_benefit_completion,{"year":logo_year,"benefit":"Festflyer","completed":True},lid).body["completed_benefits"]==["Festflyer"]
    assert ok(a.api_benefit_completion,{"year":logo_year,"benefit":"Website","completed":True},lid).body["completed_benefits"]==["Festflyer","Website"]
    row=ok(a.api_sponsors).body["sponsors"][0]
    assert row["logo_name"]=="Logo Firma.pdf" and row["completed_benefits"]==["Festflyer","Website"]
    assert "Logo vorhanden" in ok(a.api_export).body
    assert ok(a.api_rollover,{"from_year":logo_year,"to_year":logo_year+1}).body["count"]==1
    req.args=Args(year=str(logo_year+1))
    copied=ok(a.api_sponsors).body["sponsors"][0]
    assert copied["logo_received"] and copied["logo_name"]=="Logo Firma.pdf" and copied["completed_benefits"]==[]
    with a.db_connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM logo_assets").fetchone()["n"]==1
        assert conn.execute("SELECT COUNT(*) AS n FROM sponsor_logos").fetchone()["n"]==2
        with sqlite3.connect(tmp+"/backup.sqlite3") as dst:
            conn.backup(dst)
            assert dst.execute("SELECT content FROM logo_assets").fetchone()[0]==sample
    # Removing a link cannot destroy the other year's logo.
    req.args=Args(year=str(logo_year))
    ok(a.api_sponsor_update,dict(new,remove_logo=True,logo_received=False),lid)
    assert call(a.api_sponsor_logo,None,lid)[1]==404
    assert not ok(a.api_sponsors).body["sponsors"][0]["logo_received"]
    assert ok(a.api_sponsor_logo,None,copied["id"]).body==sample
    req.args=Args(year=str(logo_year+1))
    ok(a.api_sponsor_delete,None,copied["id"])
    with a.db_connect() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM logo_assets").fetchone()["n"]==0
    # Upload and create atomically, and reject oversize/unsupported artwork.
    resp,status=multipart(a.api_sponsor_create,dict(new,company="Neuer Sponsor"),"neues.svg",b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    assert status==200
    created=resp.body["id"]
    assert ok(a.api_sponsor_logo,None,created).body.startswith(b"<svg")
    assert multipart(a.api_sponsor_create,dict(new,company="Invalid"),"x.pdf",b"%PDF-"+b"x"*a.LOGO_MAX_BYTES)[1]==400
    assert call(a.api_benefit_completion,{"year":logo_year,"benefit":"Festflyer","completed":"true"},created)[1]==400
    ok(a.api_sponsor_update,dict(new,company="Neuer Sponsor",status="Abgesagt"),created)
    assert call(a.api_benefit_completion,{"year":logo_year,"benefit":"Festflyer","completed":True},created)[1]==409
    assert ok(a.api_sponsor_logo,None,created).body.startswith(b"<svg")
    # Private invoice template, both image slots, greeting, PDF and legacy number.
    default_layout=ok(a.api_invoice_layout_get).body["layout"]
    assert not default_layout["use_signature"]
    # A generated 1 px PNG, not a real logo or signature.
    import struct,zlib,base64
    def chunk(tag,data):
        return struct.pack(">I",len(data))+tag+data+struct.pack(">I",zlib.crc32(tag+data)&0xffffffff)
    px=b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",1,1,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(b"\x00\xff\xff\xff"))+chunk(b"IEND",b"")
    img="data:image/png;base64,"+base64.b64encode(px).decode()
    invoice_config={"layout":{"logo":img,"signature":img,"use_signature":True,"commander_name":"Testkommandant","editor_name":"Testbearbeiter","payment_reference":"Test {year} {invoice}"},"organization":{"organization":"Musterfeuerwehr","address":"Musterstraße 1\nA-0000 Musterort","email":"test@example.invalid","phone":"Testnummer","iban":"AT00 TEST","bic":"TEST"}}
    assert call(a.api_invoice_layout_put,{"layout":{"logo":"data:image/svg+xml;base64,abc"}})[1]==400
    assert ok(a.api_invoice_layout_put,invoice_config).body["layout"]["use_signature"]
    assert ok(a.api_invoice_layout_get).body["layout"]["logo"]==img
    assert call(a.api_invoice_layout_put,{"layout":{"use_signature":"yes"}})[1]==400
    assert ok(a.api_invoice_layout_get).body["layout"]["use_signature"]
    req.args=Args(year=str(year))
    assert ok(a.api_invoice_number,None,sid).body["invoice_number"]==number
    rendered=ok(a.api_sponsor_invoice,None,sid).body
    assert "A4" in rendered and "Musterfeuerwehr" in rendered and "AT00 TEST" in rendered
    assert "Unterschrift des Kommandanten" in rendered and "2027-001" not in rendered
    assert a.DEFAULT_TAX_NOTE in rendered
    assert "<th>Leistungen</th>" in rendered and "<th>Beschreibung</th>" not in rendered
    assert '<ul class="invoice-benefits"><li>A</li><li>B</li></ul>' in rendered
    assert a.invoice_benefit_lines({"benefits":" A \nB\nA\n"})==["A","B"]
    assert a.invoice_benefit_lines({"benefits":""})==["Sponsoring des Feuerwehrfestes"]
    settings=ok(a.api_settings_get).body["settings"]
    assert settings["show_invoice_number"] is False
    assert settings["tax_note"]==a.DEFAULT_TAX_NOTE
    # Number display is reversible without destroying the internal number.
    ok(a.api_settings_put,{"settings":dict(settings,show_invoice_number=True)})
    assert "2027-001" in ok(a.api_sponsor_invoice,None,sid).body
    ok(a.api_settings_put,{"settings":dict(settings,show_invoice_number=False)})
    assert "2027-001" not in ok(a.api_sponsor_invoice,None,sid).body
    assert ok(a.api_invoice_number,None,sid).body["invoice_number"]==number
    req.args=Args(embedded="1")
    assert '<div class="actions">' not in ok(a.api_sponsor_invoice,None,sid).body
    req.args=Args(year=str(year))
    # Frame permission is restricted to the same-origin invoice preview.
    req.path=f"/api/sponsors/{sid}/invoice"
    assert a.no_cache(Response()).headers["X-Frame-Options"]=="SAMEORIGIN"
    req.path="/api/settings"
    assert a.no_cache(Response()).headers["X-Frame-Options"]=="DENY"
    invoice_benefits=["Testleistung A","Testleistung B","Testleistung C","Testleistung D","Testleistung E","Logo & Website"]
    test_invoice=ok(a.api_sponsor_create,{"year":year,"company":"Muster <Firma>","package":"Silber","invoice_salutation":"Liebe Testperson","address":"Teststraße 2","address_addition":"Abteilung <Test>","benefits":"\n".join(invoice_benefits)}).body["id"]
    ok(a.api_invoice_number,None,test_invoice)
    rendered=ok(a.api_sponsor_invoice,None,test_invoice).body
    assert "Liebe Testperson," in rendered and "Muster &lt;Firma&gt;" in rendered
    assert "<li>Logo &amp; Website</li>" in rendered
    assert "Muster &lt;Firma&gt;<br>Abteilung &lt;Test&gt;<br>Teststraße 2" in rendered
    bank=rendered.split('<section class="bank">',1)[1].split('</section>',1)[0]
    assert '<div class="bank-details">' in bank and '<p class="bank-tax">' in bank
    assert bank.index("IBAN:")<bank.index("BIC:")<bank.index("Verwendungszweck:")<bank.index("Fällig am:")<bank.index('class="bank-tax"')

    if a.invoice_pdf_available():
        assert ok(a.api_sponsor_invoice_pdf,None,test_invoice).body.startswith(b"%PDF-")
    # Prepared PDF: synthetic background, no personal data. Metadata must
    # not appear in generated invoice; imported template is never public.
    if a.invoice_background_available():
        from pypdf import PdfReader,PdfWriter
        from reportlab.pdfgen import canvas
        from reportlab.lib.pagesizes import A4
        layout_source=ok(a.api_invoice_layout_get).body
        metadata={"format":"FFNDF_INVOICE_LAYOUT_V1",**layout_source}
        b=io.BytesIO();cv=canvas.Canvas(b,pagesize=A4);cv.drawString(60,790,"TESTBRIEFBOGEN");cv.save();b.seek(0)
        writer=PdfWriter();writer.add_page(PdfReader(b).pages[0])
        writer.add_metadata({"/FFNDfTemplate":json.dumps(metadata)})
        buf=io.BytesIO();writer.write(buf)
        encoded="data:application/pdf;base64,"+base64.b64encode(buf.getvalue()).decode()
        assert call(a.api_invoice_layout_preview_pdf,{"background_pdf":"data:application/pdf;base64,abc"})[1]==400
        preview=ok(a.api_invoice_layout_preview_pdf,{"background_pdf":encoded}).body
        assert preview["layout"]["background_pdf"]==encoded
        assert not ok(a.api_invoice_layout_get).body["layout"]["background_pdf"]
        assert ok(a.api_invoice_layout_put,preview).body["layout"]["background_pdf"]==encoded
        assert call(a.api_invoice_layout_put,{"layout":{"use_signature":False}})[1]==400
        output=ok(a.api_sponsor_invoice_pdf,None,test_invoice).body
        pdf=PdfReader(io.BytesIO(output))
        extracted=" ".join(page.extract_text() for page in pdf.pages)
        assert "TESTBRIEFBOGEN" in extracted
        assert "Leistungen" in extracted and "Beschreibung" not in extracted
        assert extracted.index("Muster <Firma>")<extracted.index("Abteilung <Test>")<extracted.index("Teststraße 2")
        assert len(pdf.pages)==1
        for benefit in invoice_benefits:
            assert any(line.strip().endswith(benefit) for line in extracted.splitlines()),benefit
        assert "nicht umsatzsteuerbar" in " ".join(extracted.split()) and "keine Umsatzsteuer ausgewiesen" in " ".join(extracted.split())
        assert extracted.index("IBAN:")<extracted.index("BIC:")<extracted.index("Verwendungszweck:")<extracted.index("Fällig am:")<extracted.index("nicht umsatzsteuerbar")

        assert "2027-002" not in extracted
        assert "/FFNDfTemplate" not in pdf.metadata
        assert ok(a.api_sponsor_invoice,None,test_invoice).body.startswith(b"%PDF-")
        req.args=Args(html="1",embedded="1")
        assert "A4" in ok(a.api_sponsor_invoice,None,test_invoice).body
        req.args=Args(year=str(year))
        if a.invoice_preview_available():
            image=ok(a.api_sponsor_invoice_preview,None,test_invoice,1)
            assert image.body.startswith(b"\xff\xd8")
            assert image.headers["X-FFNDF-Page-Count"]=="1"
            assert call(a.api_sponsor_invoice_preview,None,test_invoice,0)[1]==404
            assert call(a.api_sponsor_invoice_preview,None,test_invoice,2)[1]==404
        assert ok(a.api_invoice_layout_put,{"layout":{"background_pdf":""}}).body["layout"]["background_pdf"]==""
        assert "A4" in ok(a.api_sponsor_invoice,None,test_invoice).body
    old_cookies=req.cookies;req.cookies={}
    assert call(a.api_invoice_layout_get)[1]==401
    assert call(a.api_invoice_layout_preview_pdf,{"background_pdf":""})[1]==401
    assert call(a.api_sponsor_invoice,None,test_invoice)[1]==401
    assert call(a.api_sponsor_invoice_preview,None,test_invoice,1)[1]==401
    assert call(a.api_invoice_mail_draft,None,test_invoice)[1]==401
    assert call(a.api_mail_settings_get)[1]==401
    req.cookies=old_cookies
    # New salutation fields, filename and local SMTP (no real network or email).
    assert a.invoice_greeting({"salutation_mode":"du","contact":"Maria Test"})=="Hallo Maria,"
    assert a.invoice_greeting({"salutation_mode":"sie","contact":"Herr Test"})=="Sehr geehrter Herr Test,"
    assert a.invoice_greeting({"salutation_mode":"du","contact":""})=="Sehr geehrte Damen und Herren,"
    assert a.invoice_filename({"year":2026,"invoice_date":"2026-12-30","company":"Muster / Ä GmbH"}, {})=="2026-12-30 Rechnung Sponsoring FFNDF 2026 - Muster - Ä GmbH.pdf"
    assert call(a.api_sponsor_create,{"year":year,"company":"Test","salutation_mode":"invalid"})[1]==400
    with a.db_connect() as conn:
        conn.execute("UPDATE sponsors SET salutation_mode='du',contact='Maria Test',invoice_salutation='',email='sponsor@example.invalid' WHERE id=?",(test_invoice,))
    draft=ok(a.api_invoice_mail_draft,None,test_invoice).body["draft"]
    assert draft["recipient"]=="sponsor@example.invalid" and "Hallo Maria," in draft["body"] and "deine Unterstützung" in draft["body"]
    assert not draft["configured"] and draft["filename"].endswith(" - Muster -Firma-.pdf")
    assert call(a.api_invoice_mail_send,{"recipient":draft["recipient"],"subject":draft["subject"],"body":draft["body"]},test_invoice)[1]==400
    ok(a.api_mail_settings_put,{"host":"smtp.example.invalid","port":587,"security":"starttls","sender":"ff@example.invalid","sender_name":"Test Feuerwehr","username":"ff@example.invalid","password":"mock-private-password","signature":"Testsignatur"})
    mail_config=ok(a.api_mail_settings_get).body
    assert mail_config["configured"] and "password" not in mail_config["settings"]
    draft=ok(a.api_invoice_mail_draft,None,test_invoice).body["draft"]
    assert draft["configured"] and "Testsignatur" in draft["body"]
    if a.invoice_pdf_available():
        sent=[]
        class MockSMTP:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def ehlo(self):pass
            def starttls(self,context): assert context.check_hostname
            def login(self,username,password): assert username=="ff@example.invalid" and password=="mock-private-password"
            def send_message(self,msg):sent.append(msg);return {}
        a.smtplib.SMTP=MockSMTP
        assert call(a.api_invoice_mail_send,{"recipient":"test@example.invalid\nBCC: x@example.invalid","subject":"Test","body":"Test"},test_invoice)[1]==400
        assert not sent
        with a.db_connect() as conn:
            assert conn.execute("SELECT status FROM sponsors WHERE id=?",(test_invoice,)).fetchone()["status"]=="Rechnung erstellt"
        class FailedSMTP(MockSMTP):
            def send_message(self,msg):raise a.smtplib.SMTPException("mock failure")
        a.smtplib.SMTP=FailedSMTP
        assert call(a.api_invoice_mail_send,{"recipient":draft["recipient"],"subject":draft["subject"],"body":draft["body"]},test_invoice)[1]==502
        with a.db_connect() as conn:
            assert conn.execute("SELECT status,invoice_sent_at FROM sponsors WHERE id=?",(test_invoice,)).fetchone()=={"status":"Rechnung erstellt","invoice_sent_at":None}
        a.smtplib.SMTP=MockSMTP
        ok(a.api_invoice_mail_send,{"recipient":draft["recipient"],"subject":draft["subject"],"body":draft["body"]},test_invoice)
        with a.db_connect() as conn:
            row=conn.execute("SELECT status,invoice_sent_at FROM sponsors WHERE id=?",(test_invoice,)).fetchone()
            assert row["status"]=="Rechnung versendet" and row["invoice_sent_at"]
        assert len(sent)==1 and sent[0]["To"]==draft["recipient"]
        attachment=list(sent[0].iter_attachments())[0]
        assert attachment.get_filename()==draft["filename"] and attachment.get_payload(decode=True).startswith(b"%PDF-")
    print("OK: Du/Sie, Dateiname, SMTP-Konfiguration ohne Passwort-Rückgabe, Entwurf und simulierte PDF-E-Mail.")
    print("OK: Private Rechnungsvorlage, Bildvalidierung, Rechnungsanrede, Druckansicht/PDF und bestehende Rechnungsnummer.")
    # New workflow, independent year and no external email.
    req.args=Args(year="2040")
    def current(sid):
        return next(r for r in ok(a.api_sponsors).body["sponsors"] if r["id"]==sid)
    def edit(sid,**changes):
        row=current(sid);row.update(changes);ok(a.api_sponsor_update,row,sid);return current(sid)
    w=ok(a.api_sponsor_create,{"year":2040,"company":"Workflow Test","package":""}).body["id"]
    assert current(w)["status"]=="Noch nicht angefragt" and current(w)["amount"]==0
    assert edit(w,status="Angefragt",status_manual=True)["status"]=="Angefragt"
    assert edit(w,package="Gold",amount=300,benefits="Flyer\nWebsite",package_confirmed=True,status_manual=False)["status"]=="Zugesagt"
    assert ok(a.api_dashboard).body["pledged"]==300
    ok(a.api_invoice_number,None,w);assert current(w)["status"]=="Rechnung erstellt"
    # Re-opening invoice does not produce a new stage or send.
    ok(a.api_invoice_number,None,w);assert current(w)["status"]=="Rechnung erstellt"
    assert edit(w,status="Rechnung versendet",status_manual=True)["invoice_sent_at"]
    assert edit(w,received_amount=150,status_manual=False)["status"]=="Rechnung versendet"
    assert ok(a.api_dashboard).body["open"]==150
    assert edit(w,received_amount=300,status_manual=False)["status"]=="Bezahlt"
    assert ok(a.api_dashboard).body["pledged"]==300 and ok(a.api_dashboard).body["open"]==0
    assert ok(a.api_benefit_completion,{"year":2040,"benefit":"Flyer","completed":True},w).body["status"]=="Bezahlt"
    assert ok(a.api_benefit_completion,{"year":2040,"benefit":"Website","completed":True},w).body["status"]=="Abgeschlossen"
    assert ok(a.api_benefit_completion,{"year":2040,"benefit":"Website","completed":False},w).body["status"]=="Bezahlt"
    assert edit(w,received_amount=200,status_manual=False)["status"]=="Rechnung versendet"
    assert call(a.api_sponsor_update,dict(current(w),status="Abgeschlossen",status_manual=True),w)[1]==400
    assert edit(w,status="Abgesagt",status_manual=True)["status"]=="Abgesagt"
    assert ok(a.api_dashboard).body["paid"]==200  # cancelled never erases money
    ok(a.api_rollover,{"from_year":2040,"to_year":2041});req.args=Args(year="2041")
    copied=ok(a.api_sponsors).body["sponsors"][0]
    assert copied["status"]=="Noch nicht angefragt" and copied["package"]=="Gold" and copied["invoice_sent_at"] is None
    assert edit(copied["id"],company="Workflow Test geändert",status_manual=False)["status"]=="Noch nicht angefragt"
    assert edit(copied["id"],package_confirmed=True,status_manual=False)["status"]=="Zugesagt"
    # Exercise one-time migration against deliberately old statuses; preserve amounts.
    old_db=a.DB_PATH
    from pathlib import Path
    a.DB_PATH=Path(tmp)/"legacy-workflow.sqlite3"
    a.init_db()
    with a.db_connect() as conn:
        conn.execute("ALTER TABLE sponsors DROP COLUMN invoice_sent_at")
        conn.execute("ALTER TABLE sponsors DROP COLUMN follow_up_needed")
        for company,st,paid,received,number,done in [
            ("Alt offen","Zugesagt",0,100,"2026-001","[]"),("Alt bezahlt","Zugesagt",1,300,"","[]"),
            ("Alt abgeschlossen","Zugesagt",1,300,"",json.dumps(["Flyer"])),("Alt nachfassen","Nachfassen",0,0,"","[]"),
            ("Alt abgesagt","Abgesagt",0,0,"","[]")]:
            conn.execute("INSERT INTO sponsors(year,company,status,paid,received_amount,amount,invoice_number,benefits,completed_benefits) VALUES(2026,?,?,?,?,300,?,?,?)",(company,st,paid,received,number,"Flyer",done))
    a.init_db();a.init_db()
    with a.db_connect() as conn:
        legacy={x["company"]:x for x in conn.execute("SELECT * FROM sponsors")}
        assert legacy["Alt offen"]["status"]=="Rechnung erstellt" and legacy["Alt offen"]["received_amount"]==100
        assert legacy["Alt bezahlt"]["status"]=="Bezahlt"
        assert legacy["Alt abgeschlossen"]["status"]=="Abgeschlossen"
        assert legacy["Alt nachfassen"]["status"]=="Angefragt" and legacy["Alt nachfassen"]["follow_up_needed"]==1
        assert legacy["Alt abgesagt"]["status"]=="Abgesagt"
        assert all(x["invoice_sent_at"] is None for x in legacy.values())
    a.DB_PATH=old_db
    print("OK: Status-Ablauf, echte Zahlungssummen, Abbruch, erneute Paketzusage, Altbestand und Versandstatus.")
    # 2.4.0: lock, approval, requests, cash receipt, exclusive main, natural non-cash.
    req.args=Args(year="2045")
    cfg=ok(a.api_fest_get,None,2045).body["config"]
    cfg.update(start_date="2045-08-05",sponsor_deadline="2045-06-16",main_surcharge=200)
    cfg["packages"]["Gold"]["label"]="Premium"
    cfg["descriptions"]={"Festflyer":"Beispiel-Beschreibung mit Details."}
    ok(a.api_fest_put,{"config":cfg},2045)
    main=ok(a.api_sponsor_create,{"year":2045,"company":"Haupt Test","package":"Gold","main_sponsor":True}).body["id"]
    assert current(main)["amount"]==500 and current(main)["main_sponsor"]
    assert set(a.MAIN_BENEFITS).issubset(current(main)["benefits"].splitlines())
    assert call(a.api_sponsor_create,{"year":2045,"company":"Zweiter","package":"Gold","main_sponsor":True})[1]==409
    nat=ok(a.api_sponsor_create,{"year":2045,"company":"Natural Test","package":"Bronze","natural":True,"natural_description":"Transport"}).body["id"]
    assert current(nat)["package"]=="Gold" and current(nat)["natural_value"]==300 and current(nat)["received_amount"]==0
    assert ok(a.api_dashboard).body["paid"]==0 and ok(a.api_dashboard).body["open"]==500
    cash=ok(a.api_sponsor_create,{"year":2045,"company":"Bar Test","package":"Bronze","payment_method":"bar","email":"bar@example.invalid"}).body["id"]
    assert current(cash)["received_amount"]==125 and current(cash)["paid"] and not current(cash)["receipt_done"]
    ok(a.api_receipt_done,None,cash)
    assert current(cash)["receipt_done"]
    ask=ok(a.api_sponsor_create,{"year":2045,"company":"Anfrage Test","package":"","email":"request@example.invalid","contact":"Martin Test","salutation_mode":"du"}).body["id"]
    assert call(a.api_extra_doc_draft,None,ask,"request")[1]==409
    if a.invoice_pdf_available():
        gen=ok(a.api_overview_generate,None,2045).body["revision"]
        pdf=ok(a.api_overview_pdf,None,2045,gen).body
        assert pdf.startswith(b"%PDF")
        with a.db_connect() as conn:
            org=conn.execute("SELECT * FROM app_settings WHERE id=1").fetchone()
            fest=a.fest_config(conn,2045)
            layout=a.get_invoice_layout(conn)
        # Generate a checksum-valid synthetic Austrian IBAN (all-zero account data).
        synthetic="AT"+str(98-int("0"*16+"102900")%97).zfill(2)+"0"*16
        org.update(iban=synthetic,bic="")
        row=current(main)
        assert a.epc_payload(row,org,layout).splitlines()[7]=="EUR500.00"
        assert a.epc_payload(dict(row,received_amount=500),org,layout).splitlines()[7]=="EUR500.00"
        assert a.epc_payload(dict(row,received_amount=100),org,layout).splitlines()[7]=="EUR500.00"
        assert a.epc_payload(current(nat),org,layout) is None
        ok(a.api_invoice_number,None,main)
        row=current(main)
        from pypdf import PdfReader
        pdf2=a.invoice_pdf(row,org,layout,fest)
        parsed=PdfReader(io.BytesIO(pdf2))
        words=" ".join(page.extract_text() for page in parsed.pages)
        assert "Zusatz Hauptsponsor" in words and "PREMIUM" in words and "Festplakat" in words and "200,00" in words and "500,00" in words
        a.archive_invoice(row,org,pdf2)
        import zipfile
        assert any("Archivierte PDFs/" in x for x in zipfile.ZipFile(io.BytesIO(ok(a.api_invoice_zip).body)).namelist())
        # Release requires exact current version/config; draft mutation is guarded.
        stale=dict(cfg,venue="Andere Halle")
        ok(a.api_fest_put,{"config":stale},2045)
        assert call(a.api_overview_release,{"revision":gen},2045)[1]==409
        gen2=ok(a.api_overview_generate,None,2045).body["revision"]
        ok(a.api_overview_release,{"revision":gen2},2045)
        assert call(a.api_fest_put,{"config":cfg},2045)[1]==409
        assert ok(a.api_overview_pdf,None,2045,gen).body==pdf
        draft=ok(a.api_extra_doc_draft,None,ask,"request").body["draft"]
        assert draft["revision"]==gen2 and "Servus Martin," in draft["body"] and "16.06.2045" in draft["body"]
        a.smtplib.SMTP=FailedSMTP
        assert call(a.api_extra_doc_send,draft,ask,"request")[1]==502
        assert current(ask)["status"]=="Noch nicht angefragt"
        a.smtplib.SMTP=MockSMTP
        ok(a.api_extra_doc_send,draft,ask,"request")
        assert current(ask)["status"]=="Angefragt" and current(ask)["request_revision"]==gen2
        assert list(sent[-1].iter_attachments())[0].get_payload(decode=True)==ok(a.api_overview_pdf,None,2045,gen2).body
        ok(a.api_overview_revise,None,2045)
        assert call(a.api_extra_doc_draft,None,ask,"request")[1]==409
        assert ok(a.api_extra_doc_pdf,None,cash,"receipt").body.startswith(b"%PDF")
        # Save demo PDFs to temp scratch only when explicitly testing visual output.
        if os.environ.get("FFNDF_TEST_PDF_DIR"):
            from pathlib import Path
            out=Path(os.environ["FFNDF_TEST_PDF_DIR"])
            (out/"main-sponsor-demo.pdf").write_bytes(pdf2)
            (out/"overview-demo.pdf").write_bytes(pdf)
    print("OK: 2.4.0 Hauptsponsor, Naturalvergütung, Barzahlung, Zahlungsbestätigung, QR, PDF-Archiv, Freigabe und unveränderter E-Mail-Anhang.")
    # 2.5.0: tariff rates, rounding, 12h periods, excluded equipment, draft and immutable final PDF.
    req.args=Args(date="2026-01-01")
    tariff=ok(a.api_tariffs).body["tariff"]
    assert len(tariff["items"])>100 and not tariff["approved"]
    items={x["code"]:x for x in tariff["items"]}
    def amount(code,minutes=60,**kwargs):
        return a.Decimal(a.tariff_line(items[code],dict(minutes=minutes,**kwargs))["amount"])
    assert [amount("1.01",m) for m in (1,60,61,90,91)]==list(map(a.Decimal,("34.40","34.40","51.60","51.60","68.80")))
    assert amount("1.01",60,quantity=10)==a.Decimal("344.00")
    assert amount("D.1",quantity="0.125",manual_rate="10",note="Beleg")==a.Decimal("1.25")
    assert amount("2.04",240)==a.Decimal("519.20")
    assert amount("2.04",241)==amount("2.04",720)==a.Decimal("649.00")
    assert amount("2.04",721)==a.Decimal("778.80")
    assert amount("2.04",60,standby=True)==a.Decimal("77.88")
    assert amount("3.03",1)==a.Decimal("12.50")
    assert amount("3.03",1441)==a.Decimal("25.00")
    assert amount("10.01",manual_rate="20",note="Nachweis")==a.Decimal("114.90")
    assert amount("D.1",quantity="1.5",manual_rate="10",note="Beleg")==a.Decimal("15.00")
    p={"incident_date":"2026-07-01","incident_number":"TEST-2026-01","description":"Muster Testeinsatz","location":"Musterort","recipient":"Test Firma","address":"Musterstraße 1","email":"test@example.invalid","legal_reason":"Test Tarifprüfung","reviewed":True,"chargeable":"yes","lines":[{"code":"1.01","quantity":2,"minutes":61},{"code":"2.04","quantity":1,"minutes":61},{"code":"4.01","quantity":1,"minutes":61,"included":True}]}
    calc=ok(a.api_incident_calc,p).body["payload"];assert calc["total"]=="297.90",calc
    line=ok(a.api_incident_line_preview,{"incident_date":"2026-07-01","line":{"code":"1.01","quantity":10,"minutes":60}}).body["line"]
    assert line["amount"]=="344.00"
    assert call(a.api_incident_line_preview,{"incident_date":"2026-07-01","line":{"code":"1.01","quantity":0,"minutes":60}})[1]==400
    iid=ok(a.api_incident_save,p).body["id"]
    assert call(a.api_incident_issue,{"confirmed":True},iid)[1]==409
    ok(a.api_tariff_approve,{"confirmed":True},tariff["id"])
    req.args=Args(year="2026")
    assert ok(a.api_incidents).body["incidents"][0]["status"]=="Entwurf"
    if a.invoice_pdf_available():
        with a.db_connect() as conn:conn.execute("UPDATE app_settings SET iban=?,bic='TESTAT11' WHERE id=1",(synthetic,))
        # Missing Raiffeisen never falls back to Sparkasse.
        assert call(a.api_incident_issue,{"confirmed":True},iid)[1]==400
        raika="AT"+str(98-int("1"*16+"102900")%97).zfill(2)+"1"*16
        org=ok(a.api_settings_get).body["settings"]
        assert org["iban"]==synthetic and not org["raika_iban"]
        assert call(a.api_settings_put,{"settings":dict(org,raika_iban="AT000000000000000000")})[1]==400
        assert call(a.api_settings_put,{"settings":dict(org,raika_iban=synthetic,raika_bic="TESTAT22")})[1]==400
        ok(a.api_settings_put,{"settings":dict(org,raika_iban=raika,raika_bic="TESTAT22",raika_bank="Musterbank")})
        org=ok(a.api_settings_get).body["settings"]
        assert org["iban"]==synthetic and org["raika_iban"]==raika
        draft_pdf=ok(a.api_incident_pdf,None,iid).body
        draft_words=" ".join(page.extract_text() for page in PdfReader(io.BytesIO(draft_pdf)).pages)
        assert "ENTWURF" in draft_words and raika in draft_words and synthetic not in draft_words
        if a.invoice_preview_available():
            preview=ok(a.api_incident_invoice_preview,None,iid,1)
            assert preview.body.startswith(b"\xff\xd8") and preview.headers["X-FFNDF-Page-Count"]=="1"
            assert call(a.api_incident_invoice_preview,None,iid,2)[1]==404
            assert ok(a.api_incidents).body["incidents"][0]["status"]=="Entwurf"
        ok(a.api_incident_issue,{"confirmed":True},iid)
        frozen=ok(a.api_incident_pdf,None,iid).body
        assert frozen.startswith(b"%PDF")
        frozen_words=" ".join(page.extract_text() for page in PdfReader(io.BytesIO(frozen)).pages)
        assert raika in frozen_words and synthetic not in frozen_words and "Zusatzinfo" in frozen_words and "Betreff:" in frozen_words
        assert len(PdfReader(io.BytesIO(frozen)).pages)==1
        if a.invoice_preview_available():
            assert ok(a.api_incident_invoice_preview,None,iid,1).body.startswith(b"\xff\xd8")
            assert ok(a.api_incident_pdf,None,iid).body==frozen
        with a.db_connect() as conn:
            incident=conn.execute("SELECT * FROM incident_bills WHERE id=?",(iid,)).fetchone()
            payload=json.loads(incident["payload"])
            ps,pbank,pletter,ref=a.incident_payment_context(incident,payload,org,layout)
        qr_payload=a.epc_payload(ps,pbank,pletter)
        assert qr_payload.splitlines()[6]==raika and qr_payload.splitlines()[7]=="EUR297.90" and qr_payload.splitlines()[-1]==ref
        assert a.epc_payload(dict(ps,received_amount=ps["amount"]),pbank,pletter)==qr_payload
        assert a.epc_payload(row,org,layout).splitlines()[6]==synthetic
        ok(a.api_settings_put,{"settings":dict(org,raika_bank="Geänderte Musterbank")})
        assert ok(a.api_incident_pdf,None,iid).body==frozen
        test_donation=ok(a.api_donation_create,{"year":2026,"donor":"Test Spendende","kind":"Geldspende","amount":100,"received_amount":50,"donation_date":"2026-06-01"}).body["id"]
        donation_pdf=ok(a.api_donation_receipt,None,test_donation).body
        donation_words=" ".join(page.extract_text() for page in PdfReader(io.BytesIO(donation_pdf)).pages)
        assert "Betreff:" in donation_words and "50,00" in donation_words and "100,00" not in donation_words
        pledge=ok(a.api_donation_create,{"year":2026,"kind":"Geldspende","amount":100}).body["id"]
        assert call(a.api_donation_receipt,None,pledge)[1]==409
        receipt=ok(a.api_extra_doc_pdf,None,cash,"receipt").body
        assert "Betreff:" in " ".join(page.extract_text() for page in PdfReader(io.BytesIO(receipt)).pages)

        assert call(a.api_incident_save,p,iid)[1]==409
        assert call(a.api_incident_delete,None,iid)[1]==409
        ok(a.api_incident_payment,{"received":"100","payment_date":"2026-07-02"},iid)
        assert ok(a.api_incidents).body["incidents"][0]["status"]=="Teilzahlung"
        ok(a.api_incident_payment,{"received":"297.90","payment_date":"2026-07-03"},iid)
        assert ok(a.api_incidents).body["incidents"][0]["status"]=="Bezahlt"
        assert ok(a.api_incident_pdf,None,iid).body==frozen
        assert len(zipfile.ZipFile(io.BytesIO(ok(a.api_incident_zip).body)).namelist())==1
        draft=ok(a.api_incident_mail_draft,None,iid).body["draft"]
        ok(a.api_incident_mail,draft,iid)
        assert list(sent[-1].iter_attachments())[0].get_payload(decode=True)==frozen
        assert ok(a.api_incidents).body["incidents"][0]["status"]=="Bezahlt"
        req.files={"pdf":io.BytesIO(pdf)}
        uploaded=ok(a.api_overview_upload,None,2045).body["revision"]
        req.files={}
        ok(a.api_overview_release,{"revision":uploaded},2045)
        assert call(a.api_fest_put,{"config":cfg},2045)[1]==409
        if os.environ.get("FFNDF_TEST_PDF_DIR"):
            (out/"incident-demo.pdf").write_bytes(frozen)
            (out/"donation-demo.pdf").write_bytes(donation_pdf)
            (out/"receipt-demo.pdf").write_bytes(receipt)
            # Default 2026 design, with actual annual templates and test contact.
            with a.db_connect() as conn:
                fest=a.fest_config(conn,2026);fest.update(start_date="2026-08-01",sponsor_deadline="2026-06-19")
            (out/"overview-2026-demo.pdf").write_bytes(a.overview_pdf(2026,fest,org,layout))
    print("OK: 2.5.0 Einsatzverrechnung, Tarifberechnung, Freigabe, unveränderliches PDF, Zahlung, Archiv und eigener PDF-Upload.")
    # 2.6.0: independent calendar, cutoff, priority, exception and reminder guards.
    plan_year=2048
    today=a.date.today()
    past=(today-a.timedelta(days=1)).isoformat()
    future=(today+a.timedelta(days=5)).isoformat()
    req.args=Args(year=str(plan_year))
    plan={"start":"","request":"","cutoff":past,"close":"","reminder1":14,"reminder2":7,"events":[{"title":"Festflyer","date":future,"benefit":"Festflyer","kind":"Druck","done":False}]}
    assert ok(a.api_sponsor_plan_put,{"plan":plan},plan_year).body["plan"]["cutoff"]==past
    assert call(a.api_sponsor_plan_put,{"plan":dict(plan,reminder1=1)},plan_year)[1]==400
    assert ok(a.api_sponsor_plan_get,None,plan_year).body["plan"]["events"][0]["title"]=="Festflyer"
    sp=ok(a.api_sponsor_create,{"year":plan_year,"company":"Plan Test","contact":"Test Martin","first_name":"Martin","email":"plan@example.invalid","package":"Gold","early_invoice":True,"payment_note":"Intern","logo_confirmed":False}).body["id"]
    row=ok(a.api_sponsors).body["sponsors"][0]
    assert row["early_invoice"] and row["plan_excluded"] and row["salutation_mode"]=="du" and a.invoice_greeting(row)=="Hallo Martin,"
    assert call(a.api_benefit_completion,{"year":plan_year,"benefit":"Festflyer","completed":True},sp)[1]==409
    with a.db_connect() as conn:conn.execute("UPDATE sponsors SET payment_exception=1 WHERE id=?",(sp,))
    assert not ok(a.api_sponsors).body["sponsors"][0]["plan_excluded"]
    ok(a.api_benefit_completion,{"year":plan_year,"benefit":"Festflyer","completed":True},sp)
    with a.db_connect() as conn:
        conn.execute("UPDATE sponsors SET payment_exception=0,invoice_sent_at='2027-01-01',status='Rechnung versendet' WHERE id=?",(sp,))
    ok(a.api_sponsor_plan_put,{"plan":dict(plan,cutoff=future)},plan_year)
    reminder=ok(a.api_extra_doc_draft,None,sp,"reminder1").body["draft"]
    assert "Servus Martin," in reminder["body"] and "300,00" in reminder["body"] and reminder["filename"]==""
    if a.invoice_pdf_available():
        # SMTP is still mocked from the existing transport tests.
        ok(a.api_extra_doc_send,reminder,sp,"reminder1")
        assert call(a.api_extra_doc_send,reminder,sp,"reminder1")[1] in (400,409)
        assert not list(sent[-1].iter_attachments())
    assert ok(a.api_rollover,{"from_year":plan_year,"to_year":2049}).body["count"]==1
    req.args=Args(year="2049")
    copied=ok(a.api_sponsors).body["sponsors"][0]
    assert copied["early_invoice"] and copied["first_name"]=="Martin" and not copied["payment_exception"] and not copied["logo_confirmed"]
    print("OK: 2.6.0 Zeitplan, Zahlungsschluss, Ausnahme, personalisierte Erinnerung, Doppelversandschutz, Jahresübernahme.")
    # Multi-year comparison validates separate sources and ignores incident drafts.
    with a.db_connect() as conn:
        conn.execute("INSERT INTO sponsors(year,company,amount,received_amount,status,natural_value,natural) VALUES(2023,'Historisch',300,200,'Bezahlt',100,1)")
        conn.execute("INSERT INTO donations(year,donor,amount,received_amount,received) VALUES(2023,'Test',50,50,1)")
        conn.execute("INSERT INTO donations(year,donor,amount,received_amount,cancelled) VALUES(2023,'Storno',50,50,1)")
        conn.execute("INSERT INTO historical_overviews(year,pdf) VALUES(2023,?)",(b'%PDF-test',))
        assert a.fest_config(conn,2023)["packages"]["Bronze"]["label"]=="Festflyer"
    multi=ok(a.api_reports_years).body["years"]
    historic=next(r for r in multi if r["year"]==2023)
    assert historic["total"]==250 and historic["natural_value"]==100 and historic["historical_pdf"] and historic["open"]==0,historic
    assert next(r for r in multi if r["year"]==2024)["has_data"] is False
    assert set(range(2016,2027)) <= set(ok(a.api_years).body["years"])
    byyear={r["year"]:r for r in multi}
    assert byyear[2018]["data_status"]=="missing" and not byyear[2018]["has_sponsoring_data"]
    assert all(byyear[y]["no_fest"] and byyear[y]["data_status"]=="no_fest" for y in (2020,2021))
    with a.db_connect() as conn:
        conn.execute("INSERT INTO donations(year,donor,amount,received_amount,received) VALUES(2020,'Corona-Spende',40,40,1)")
        conn.execute("INSERT INTO sponsors(year,company,amount,received_amount,status) VALUES(2018,'Später importiert',100,80,'Zugesagt')")
    byyear={r["year"]:r for r in ok(a.api_reports_years).body["years"]}
    assert byyear[2020]["no_fest"] and byyear[2020]["total"]==40 and byyear[2020]["has_sponsoring_data"]
    assert byyear[2018]["data_status"]=="available" and byyear[2018]["sponsoring_open"]==20
    assert ok(a.api_historical_overview,None,2023).body==b'%PDF-test'
    assert call(a.api_historical_overview,None,2024)[1]==404
    # 2.7.3: restricted viewers can only retrieve explicitly projected financial data.
    with a.db_connect() as conn:
        conn.execute("INSERT INTO sponsors(year,company,package,amount,received_amount,status,natural_value,natural,email,notes) VALUES(2023,'Viewer Test','Bronze',125,100,'Bezahlt',25,1,'private@example.invalid','PRIVATE NOTE')")
        conn.execute("INSERT INTO sponsors(year,company,package,amount,received_amount,status) VALUES(2023,'Prospect','Bronze',125,0,'Noch nicht angefragt')")
    import ast,re
    for email,password in [(commander["email"],"New-Commander-123"),(treasurer["email"],treasurer["password"])]:
        req.cookies=ok(a.api_login,dict(email=email,password=password)).cookies
        req.args=Args(year="2023")
        limited=ok(a.api_readonly_sponsors).body["sponsors"]
        row=next(r for r in limited if r["company"]=="Viewer Test")
        assert set(row)=={"company","package","amount","received","natural_value"}
        assert row["package"]=="Festflyer" and row["amount"]==100 and row["received"]==100 and row["natural_value"]==25
        assert not any(r["company"]=="Prospect" for r in limited)
        y=next(r for r in ok(a.api_readonly_years).body["years"] if r["year"]==2023)
        assert set(y)=={"year","has_sponsoring_data","no_fest","event_note","sponsoring","donations","sponsoring_pledged","sponsoring_open","natural_value","sponsors"}
        # Every registered protected API handler and request path not explicitly approved is denied.
        approved={"api_readonly_years","api_readonly_sponsors","api_change_password","api_me","api_logout"}
        for n in ast.parse(open(a.__file__).read()).body:
            if not isinstance(n,ast.FunctionDef):continue
            for dec in n.decorator_list:
                if not isinstance(dec,ast.Call) or not isinstance(dec.func,ast.Attribute) or not dec.args:continue
                if dec.func.attr not in ("get","post","put","delete"):continue
                path=ast.literal_eval(dec.args[0])
                if not path.startswith("/api/") or n.name in approved:continue
                req.path=re.sub(r"<int:[^>]+>","1",path)
                req.path=re.sub(r"<[^>]+>","test",req.path)
                req.method=dec.func.attr.upper()
                assert a.require_json()[1]==403,(n.name,req.path,req.method)
                if any(isinstance(d,ast.Name) and d.id=="require_user" for d in n.decorator_list):
                    assert call(getattr(a,n.name),None,*([1]*len(n.args.args)))[1]==403,n.name
        req.path="/api/readonly/sponsors";req.method="GET"
        assert a.require_json() is None
        req.path="/api/me";assert a.require_json() is None
    req.cookies=admin_cookie
    assert ok(a.api_sponsors).body["sponsors"]
    assert ok(a.api_reports_years).body["years"]
    print("OK: Kommandant/Kassier: sichere Positivliste aller API-Routen, minimierte Lesedaten, historische Paketnamen, keine Bearbeitung.")
    req.args=Args()
    system=ok(a.api_system).body
    assert system["installed"]=="2.7.3" and len(system["history"])==27
    req.args=Args(check="1")
    class MockRelease:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,n): return b'{"version":"2.7.4","released_at":"2027-01-01","history":[{"version":"2.7.4","date":"2026-12-29","changes":["Test"]}]}'
    a.urllib.request.urlopen=lambda *args,**kwargs:MockRelease()
    remote=ok(a.api_system).body
    assert remote["update_available"] and remote["latest"]=="2.7.4"
    def unavailable(*args,**kwargs): raise OSError("offline")
    a.urllib.request.urlopen=unavailable
    offline=ok(a.api_system).body
    assert offline["check_error"] and offline["installed"]=="2.7.3"
    print("OK: Logo-Status, Upload, sichere Downloads, Jahresübernahme/Deduplizierung, Sicherung und atomare Werbeleistungs-Checkliste.")
    print("OK: Migration Altbestand; Jahresvorlagen, Eingabeprüfung, Jahreswechsel, unabhängige Paketpreise und Leistungen, individuelle Vereinbarungen und Jahresübernahme.")
    print("OK: Installierte Version, Versionshistorie, verfügbare Version und Offline-Fallback.")
    print('OK: SQLite-Schema, Registrierung/Login, Sponsoring, Teil-/Vollzahlung, Werbeleistungen, Rechnungsnummer, Geld-/Sachspenden, Export, Jahresübernahme, Wiederstart.')
