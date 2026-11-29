// 監査 6.0.3 の範囲の外の気づき 3: 口座・括りの束が例外で使えないとき、その名を exchange_failed で VM に返す。
// VM はその名の結果に届いた印を付けず、次の sync で送り直す（前は 200 なら全部に印が付き、答えが消えた）。
import test from 'node:test';
import assert from 'node:assert/strict';
import {activityRelay} from '../src/person.js';

function env(broken){
  const stub=name=>({async apiExchange(){if(broken.has(name))throw new Error('down');return {status:200,body:{requests:[]}};}});
  return {
    PERSON:{getByName:()=>({async activitySync(){return {status:200,body:{actions:[]},
      exchange:{ok:[],down:[]},workspaceExchange:{good:[],bad:[]}};}})},
    ACCOUNT:{getByName:id=>stub(id)},
    _names:broken,
  };
}

test('使えない束の口座と括りの名を exchange_failed で返し、使える束は入れない',async()=>{
  const {digest}=await import('../src/relay.js');
  const broken=new Set([await digest('down'),await digest('ws:bad')]);
  const response=await activityRelay(env(broken),'p',{results:[],workspace_results:[]},null);
  const body=await response.json();
  assert.deepEqual(body.exchange_failed,{accounts:['down'],workspaces:['bad']});
});

test('どの束も使えれば exchange_failed の欄を付けない（古い VM の答えの形のまま）',async()=>{
  const response=await activityRelay(env(new Set()),'p',{results:[],workspace_results:[]},null);
  assert.equal('exchange_failed' in await response.json(),false);
});
