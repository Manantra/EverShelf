#!/usr/bin/env node
'use strict';
const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm'), assert = require('node:assert/strict');
const src = fs.readFileSync(path.join(__dirname,'../assets/js/app.js'),'utf8');
function extract(a,b) {
    const start=src.indexOf(a),end=src.indexOf(b,start+1);
    assert(start>=0 && end>start,a);
    return src.slice(start,end);
}
const common=extract('function _parseRecipeQtyString(', 'function _formatRecipeStockQty(');
const c=vm.createContext({});
vm.runInContext(common+'\nthis.hint=_computeRecipeIngStockHint;',c);
if(process.argv.includes('--matrix')){
    const cases=JSON.parse(fs.readFileSync(0,'utf8'));
    process.stdout.write(JSON.stringify(cases.map(x=>{ c.hint(x.ing,x.stock);return x.ing; })));
} else {
    (async()=>{
        const input=process.argv.includes('--payload')?JSON.parse(fs.readFileSync(0,'utf8')):{product_id:42};
        const pid=input.product_id;
        const calls=[],toasts=[],elements={};
        const classes={add(){},remove(){}};
        const btn={disabled:false,classList:classes,closest:()=>({querySelector:()=>({textContent:'200 ml'})})};
        const items=[{product_id:pid,unit:'conf',quantity:1.5,default_quantity:1000,package_unit:'ml',name:'QA',location:'dispensa'}];
        const context=vm.createContext({
            _recipeUseContext:null,_recipeUseConfMode:null,_recipeUseNormalUnit:'pz',_scaleLatestWeight:null,_scaleConnected:false,
            _scaleRecipeAutoFillPaused:false,_cachedRecipe:null,
            _cancelScaleAutoConfirm(){},_isOpenedInventoryItem:()=>false,_locationHasOpenedPackage:()=>false,
            LOCATIONS:{dispensa:{icon:'X',label:'Shelf'}},formatQuantity:q=>String(q),escapeHtml:x=>String(x),
            t:x=>x,getSubUnitStep:()=>1,_fmtRecipeUseQty:x=>String(x),
            showToast:(...x)=>toasts.push(x),syncRecipeUseQtyUnitBadge(){},_updateRecipeUseScaleCompare(){},
            document:{getElementById:id=>elements[id]??=({value:'',style:{},classList:classes,innerHTML:''}),querySelector:()=>null},
            api:async(action,params,method,payload)=>{if(action==='inventory_list')return {inventory:items};calls.push(payload);return {success:true,remaining:1.3};},
            closeModal(){},maybeAutoLogRecipeMeal(){},setTimeout(){},console
        });
        vm.runInContext(common+extract('async function useRecipeIngredient(', 'function showRecipeMoveModal(')
            +'\nthis.open=useRecipeIngredient;this.submit=submitRecipeUse;this.switchUnit=switchRecipeUseUnit;',context);
        // Archive numeric value is wrong, rendered (possibly scaled) text is authoritative.
        await context.open(0,pid,'dispensa',1.5,btn,'100 ml');
        assert.equal(context._recipeUseContext.targetQty,200);
        assert.match(elements['modal-content'].innerHTML,/id="ruse-quantity" value="200"/);
        context.document.getElementById('ruse-location').value='dispensa';
        context.document.getElementById('ruse-quantity').value='200';
        context.switchUnit('conf');
        assert.equal(elements['ruse-quantity'].value,.2);
        context.switchUnit('sub');
        assert.equal(elements['ruse-quantity'].value,200);
        for(const value of ['',0,-1,2000]){
            elements['ruse-quantity'].value=value;
            await context.submit(false);
            assert.equal(calls.length,0);
        }
        context.document.getElementById('ruse-quantity').value='200';
        await context.submit(false);
        assert.equal(calls.length,1);
        assert.equal(calls[0].quantity,.2);
        if(process.argv.includes('--payload')) process.stdout.write(JSON.stringify(calls[0]));
        else console.log('PASS actual recipe use modal, scaled/legacy quantity, unit toggle, invalid amounts, submission');
    })().catch(e=>{console.error(e);process.exit(1);});
}
