"""Exercise read-only projections and the real, aligned three-column renderer."""
import json
import shutil
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase
from django.template.loader import get_template

from customer.services.merge_ai import CustomerMergeAIService
from customer.test_merge_ai import snapshot, plan, operation, SWC

ROOT = Path(__file__).resolve().parents[1]


@skipUnless(shutil.which('node'), 'Node is needed for JavaScript regression checks')
class MergeAIPreviewTests(SimpleTestCase):
    def run_js(self, assertions, proposal=None, data=None):
        template=(ROOT/'templates/admin/customer_merge_ai.html').read_text()
        self.assertIn('{% include "admin/_customer_merge_comparison.js" %}', template)
        shared=get_template("admin/_customer_merge_identifiers.js").render({})
        shared+=get_template("admin/_customer_merge_comparison.js").render({})
        shared+=get_template("admin/_customer_merge_draft.js").render({})
        shared+=template[template.index('function renderCustomerAIRecommendations('):template.index("window.addEventListener('resize'")]
        snap=data or snapshot();proposal=proposal or plan()
        proposal['changes']=CustomerMergeAIService().compile_plan(proposal,snap)
        harness="""
const assert=require('node:assert/strict');
const window={};let searchData={};
const SYSTEMS=[{key:'shopware',label:'SW6'},{key:'django',label:'GC-Bridge'},{key:'microtech',label:'Microtech'}];
const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fetch=()=>{throw Error('A proposal must not reload data');};
"""+shared+(ROOT/'customer/static/customer/js/merge_ai_preview.js').read_text()
        harness+='\nconst preview=window.CustomerMergePreview,snap='+json.dumps(snap)+',plan='+json.dumps(proposal)+';\n'+assertions
        result=subprocess.run([shutil.which('node'),'-e',harness],text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_mapping_and_roles_are_projected_without_mutating_search(self):
        self.run_js("""
const original=structuredClone(snap),projected=preview.project(snap,plan);
assert.deepEqual(snap,original);
const sources=preview.sources(projected)['12196'];
assert.equal(sources.django.addresses[0].api_id,'b'.repeat(32));
assert.equal(sources.django.addresses[0].erp_ans_nr,7);
assert.equal(sources.django.addresses[0].is_shipping,true);
assert.equal(sources.shopware.addresses[0].is_shipping,true);
assert.equal(sources.microtech.addresses[0].is_shipping,true);
const html=preview.render(snap,plan),before=preview.render(snap,plan,true);
for(const text of ['SW6','GC-Bridge','Microtech','Gartenweg 8','Lieferadresse'])assert.ok(html.includes(text),text);
assert.ok(html.includes('customer-ai-changed'));assert.ok(!before.includes('customer-ai-changed'));
for(const view of [html,before]){
  assert.ok(view.includes('<h3>Konto</h3>'));
  assert.ok(view.indexOf('<h3>Adressen</h3>') > view.indexOf('<h3>Konto</h3>'));
}
assert.equal(html.split('<small>AnsNr 7 · AnspNr 0</small>').length-1,1);
assert.ok(html.includes('class="microtech-references"'));
assert.ok(html.includes('<span>AnsNr 7</span>'));
assert.ok(html.includes('<span>AnspNr 0</span>'));
assert.doesNotMatch(html,/<(?:input|select|button)|onclick=/);
""")

    def test_inline_contact_proposal_only_marks_changed_ids(self):
        snap=snapshot()
        snap['records'][1]['fields'].update(firstName='Ada')
        snap['records'][3]['fields'].update(api_id='b'*32,erp_ans_nr=7,erp_asp_nr=0,first_name='Ada')
        snap['records'][6]['fields'].update(firstName='Ada',isDefault=False)
        self.run_js("""
const CustomerMergePreview=preview,selectedAddressIds=new Map();
let customerAIDraft=null;
const rows={dataset:{},querySelectorAll:()=>[],_aiArrowLayout:()=>assert.fail('stale arrows')};
const document={getElementById(id){assert.equal(id,'results-rows');return rows;}};
const renderCustomerState=number=>renderContactGroups(number,addressComparisonGroups(number));
renderCustomerAIRecommendations(snap,plan);
assert.equal(rows._aiArrowLayout,null);
assert.ok(rows.innerHTML.includes('contact-agreement'));
assert.ok(!rows.innerHTML.includes('Nach Übernahme stimmen alle drei überein'));
assert.ok(!rows.innerHTML.includes('✓ Alle drei stimmen überein'));
assert.ok(!rows.innerHTML.includes('✓ Standard'));
let links;
drawCustomerAIArrows=(_,changes)=>{links=changes};
const sw={kind:'link_shopware_address',target:'dj:address:2',before:{api_id:'A-B'},after:{api_id:'ab'}};
const mt={kind:'link_microtech_address',target:'dj:address:2',before:{erp_ans_nr:7,erp_asp_nr:0},after:{erp_ans_nr:7,erp_asp_nr:'0'}};
renderCustomerAIRecommendations(snap,{changes:[sw,mt]});
assert.deepEqual(links,[]);
sw.after.api_id='other';mt.before.erp_asp_nr=null;
renderCustomerAIRecommendations(snap,{changes:[sw,mt]});
assert.deepEqual(links,[sw,mt]);
""",plan([operation('set_shipping','dj:address:2','dj:customer:1')]),snap)

    def test_contact_zero_mapping_aligns_all_three_systems(self):
        proposal=plan([operation('link_shopware_address','sw:address:'+'b'*32,'dj:address:2'),operation('link_microtech_address','mt:contact:12196:7:0','dj:address:2')])
        self.run_js("""
const projected=preview.sources(preview.project(snap,plan));
const groups=addressComparisonGroups('12196',projected);
assert.equal(groups.length,1);
for(const key of ['shopware','django','microtech'])assert.equal(groups[0][key].length,1,key);
assert.equal(groups[0].microtech[0].contacts[0].microtechContactNumber,0);
""",proposal)

    def test_contact_roles_and_conflicts_are_visible_in_read_only_preview(self):
        self.run_js("""
const projected=preview.project(snap,plan);
projected.records[1].fields.firstName='Ada';
projected.records[3].fields.first_name='Ada';
projected.records[6].fields.firstName='Ada';
const render=()=>preview.render(projected,null,true);
assert.equal((render().match(/contact-agreement/g)||[]).length,4);
assert.equal((render().match(/contact-role active/g)||[]).length,3);
assert.doesNotMatch(render(),/<(?:input|select|button)|onclick=/);
projected.records[1].fields.firstName='Grace';
assert.ok(render().includes('Ansprechpartner weicht ab'));
assert.ok(!render().includes('contact-agreement'));
projected.records[3].fields.api_id=projected.records[0].fields.id;
assert.ok(render().includes('SW6-Kunden-ID im Feld für die Adress-ID'));
""")

    def test_proposed_default_names_both_people_without_changing_original_selection(self):
        import copy
        snap = snapshot()
        snap['records'][5]['fields'].update(isDefaultShipping=True)
        snap['records'][6]['fields'].update(firstName='Ada', lastName='Muster', isDefault=False)
        old = copy.deepcopy(snap['records'][6])
        old.update(ref='mt:contact:12196:7:1')
        old['fields'].update(firstName='Grace', contactNumber=1, isDefault=True)
        snap['records'].append(old)
        self.run_js("""
const original=structuredClone(snap);
const before=preview.render(snap,plan,true),html=preview.render(snap,plan);
assert.ok(before.includes('Std. Lieferadresse'));
assert.ok(before.includes('contact-person'));
assert.ok(!before.includes('>Standard-Ansprechpartner<'));
assert.ok(html.includes('Vorschlag · Neuer Standard'));
assert.doesNotMatch(html,/<(?:input|select|button)|onclick=/);
assert.ok(!before.includes('→ Vorschlag'));
assert.ok(html.includes('Bisher Grace Muster (AnspNr 1)'));
assert.ok(html.includes('→ Vorschlag Ada Muster (AnspNr 0)'));
const contacts=preview.sources(preview.project(snap,plan))['12196'].microtech.addresses[0].contacts;
assert.deepEqual(contacts.map(c=>c.is_default),[true,false]);
assert.deepEqual(snap,original);
""",plan(),snap)

    def test_duplicate_standard_addresses_keep_their_roles_when_both_are_linked(self):
        from customer.test_merge_ai_standard_addresses import duplicate_standard_snapshot, standard_plan
        self.run_js("""
const before=preview.sources(snap)['12196'],after=preview.sources(preview.project(snap,plan))['12196'];
for(const system of ['shopware','django','microtech']) {
  const roles=customer=>customer.addresses.map(a=>[a.id??a.ans_nr,a.is_invoice,a.is_shipping]);
  assert.deepEqual(roles(after[system]),roles(before[system]),system+' defaults must remain unchanged');
}
const addresses=after.django.addresses;
assert.equal(addresses.find(a=>a.is_invoice).erp_ans_nr,7);
assert.equal(addresses.find(a=>a.is_shipping).erp_asp_nr,0);
assert.equal(addresses.find(a=>a.id===2).erp_ans_nr,null);
const groups=addressComparisonGroups('12196',preview.sources(preview.project(snap,plan)));
for(const id of [3,4]) {
  const group=groups.find(g=>g.django.some(a=>a.id===id));
  assert.ok(group.microtech.length,'Standard address '+id+' must visibly align with Microtech');
}
assert.ok(preview.render(snap,plan).includes('Rechnungsadresse'));
""", standard_plan(), duplicate_standard_snapshot())

    def test_identical_billing_shipping_and_extra_copies_render_as_one_address(self):
        from customer.test_merge_ai_standard_addresses import duplicate_standard_snapshot, standard_plan
        self.run_js("""
const original=structuredClone(snap),html=preview.render(snap,plan);
assert.ok(html.includes('Rechnung &amp; Lieferung')||html.includes('Rechnung & Lieferung'));
assert.equal((html.match(/data-address-count="3"/g)||[]).length,2,'One combined card in SW6 and Bridge');
const combined=html.match(/<article data-address-count="3"[\\s\\S]*?<\\/article>/g);
for(const card of combined){assert.ok(card.includes('Rechnungsadresse'));assert.ok(card.includes('Lieferadresse'));assert.equal((card.match(/Gartenweg 8/g)||[]).length,1);}
for(const id of [2,3,4])assert.ok(html.includes('Bridge '+id),'All underlying mappings remain inspectable');
assert.equal((html.match(/comparison-address-card/g)||[]).length,4,'Two distinct physical ERP addresses, one SW6 and one Bridge card');
assert.deepEqual(snap,original);
""", standard_plan(), duplicate_standard_snapshot())

    def test_actual_consolidation_preview_removes_copies_and_transfers_both_roles(self):
        from customer.test_merge_ai_standard_addresses import duplicate_standard_snapshot
        from customer.test_address_consolidation import consolidation_plan
        snap=duplicate_standard_snapshot()
        snap['records'].append({'ref':'dj:order:9','system':'dj','kind':'order','number':'12196','parent':'dj:customer:1',
            'fields':{'id':9,'billing_address_id':4,'shipping_address_id':2}})
        self.run_js("""
const original=structuredClone(snap),after=preview.project(snap,plan),addresses=after.records.filter(r=>r.system==='dj'&&r.kind==='address');
assert.equal(addresses.length,1);assert.equal(addresses[0].fields.id,3);
assert.equal(addresses[0].fields.is_invoice,true);assert.equal(addresses[0].fields.is_shipping,true);
assert.equal(after.records.filter(r=>r.system==='sw'&&r.kind==='address').length,1);
const order=after.records.find(r=>r.ref==='dj:order:9');assert.equal(order.fields.billing_address_id,3);assert.equal(order.fields.shipping_address_id,3);
assert.deepEqual(after.records.filter(r=>r.system==='mt'),snap.records.filter(r=>r.system==='mt'));
assert.ok(preview.render(snap,plan).includes('3 Adresskopien → 1 Adresse'));
assert.ok(preview.render(snap,plan).includes('2 Kopien werden entfernt'));
assert.ok(!preview.render(snap,plan,true).includes('Kopien werden entfernt'));
assert.deepEqual(snap,original);
""", consolidation_plan(snap),snap)

    def test_different_recipients_or_hidden_business_fields_are_not_visually_combined(self):
        from customer.test_merge_ai_standard_addresses import duplicate_standard_snapshot, standard_plan
        for system, field in [('dj','last_name'),('dj','department'),('sw','additionalAddressLine1')]:
            with self.subTest(system=system, field=field):
                snap=duplicate_standard_snapshot()
                record=next(r for r in snap['records'] if r['system']==system and r['kind']=='address')
                record['fields'][field]='Andere Abteilung'
                self.run_js("""
const html=preview.render(snap,plan);
assert.equal((html.match(/data-address-count="3"/g)||[]).length,0,'The differing copy and its real partner must stay separate');
assert.ok(html.includes('data-address-count="2"'),'Only the two identical standard copies combine');
""", standard_plan(), snap)

    def test_merge_keeps_target_roles_and_shows_server_selected_login(self):
        import copy
        snap=snapshot();snap['records'][0]['fields'].update(defaultBillingAddressId='b'*32,defaultShippingAddressId='b'*32)
        source=copy.deepcopy(snap['records'][0]);source.update(ref='sw:customer:'+'d'*32,number='950059');source['fields'].update(id='d'*32,email='new@example.com')
        address=copy.deepcopy(snap['records'][1]);address.update(ref='sw:address:'+'e'*32,number='950059',parent=source['ref']);address['fields']['id']='e'*32
        snap['records'] += [source,address]
        proposal=plan([operation('merge_shopware',source['ref'],'sw:customer:'+SWC)])
        proposal['merge_preview']={'credentialSourceId':'d'*32}
        self.run_js("""
const original=structuredClone(snap),data=preview.sources(preview.project(snap,plan));
assert.equal(data['12196'].shopware.email,'new@example.com');
assert.equal(data['12196'].shopware.defaultShippingAddressId,'b'.repeat(32));
assert.equal(data['12196'].shopware.addresses.length,2);
assert.equal(data['950059'].shopware._mergedInto,'12196');
assert.deepEqual(data['12196'].microtech,preview.sources(snap)['12196'].microtech);
assert.deepEqual(snap,original);
assert.ok(preview.render(snap,plan).includes('Zusammenführen → 12196'));
""",proposal,snap)

    def test_import_is_clearly_shown_as_new_and_values_are_escaped(self):
        snap=snapshot();snap['records'][1]['fields']['street']='<img src=x onerror=alert(1)>'
        proposal=plan([operation('import_shopware_address','sw:address:'+'b'*32,'sw:customer:'+SWC)])
        self.run_js("""
const html=preview.render(snap,plan);
assert.ok(html.includes('>Neu</span>'));
assert.ok(html.includes('&lt;img'));assert.ok(!html.includes('<img'));
assert.deepEqual(snap.records.filter(r=>r.kind==='address'&&r.system==='dj').length,1);
""",proposal,snap)

    def test_export_updates_existing_address_without_duplicate_and_preserves_target_role(self):
        snap=snapshot();snap['records'][0]['fields'].update(defaultBillingAddressId='b'*32,defaultShippingAddressId='b'*32)
        snap['records'][3]['fields'].update(api_id='b'*32,first_name='Nina',last_name='Beispiel',
                                            name1='Firma',name2='Test GmbH',street='Neue Straße 5',country_code='DE')
        proposal=plan([operation('export_django_address','dj:address:2','dj:customer:1')])
        self.run_js("""
const data=preview.sources(preview.project(snap,plan))['12196'];
assert.equal(data.shopware.addresses.length,1);
assert.equal(data.shopware.addresses[0].street,'Neue Straße 5');
assert.equal(data.shopware.addresses[0].company,'Test GmbH');
assert.equal(data.shopware.addresses[0].is_invoice,true);
assert.equal(data.shopware.addresses[0]._new,undefined);
""",proposal,snap)

    def test_import_updates_existing_address_and_customer_without_duplicate(self):
        snap=snapshot();snap['records'][0]['fields'].update(firstName='Nina',lastName='Beispiel',defaultShippingAddressId='b'*32)
        snap['records'][3]['fields']['api_id']='b'*32
        proposal=plan([operation('import_shopware_address','sw:address:'+'b'*32,'sw:customer:'+SWC)])
        self.run_js("""
const data=preview.sources(preview.project(snap,plan))['12196'];
assert.equal(data.django.addresses.length,1);
assert.equal(data.django.name,'Nina Beispiel');
assert.equal(data.django.addresses[0].name1,'');
assert.equal(data.django.addresses[0].is_shipping,true);
assert.equal(data.django.addresses[0]._new,undefined);
""",proposal,snap)
