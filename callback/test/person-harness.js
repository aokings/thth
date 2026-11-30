import worker from '../src/worker.js';
import {Person,Account} from '../src/person-object.js';
import {personStub,accountStub} from '../src/person.js';
import {MediaObject} from '../src/media-object.js';
import {mediaStub} from '../src/media.js';
export {AuthRelay} from '../src/relay-object.js';
// The real media object with a clock, exactly like media-harness (3.13.0: no approval page).
export class TestMedia extends MediaObject {
  now(){return this.clock??Date.now();}
  configure(body){this.clock=body.clock;}
  inspect(){return [...this.ctx.storage.kv.list()];}
}
export class TestPerson extends Person {
  // 書いた行を数える（12/1 第25: 変わらない sync で書き直さないことの柵）。kv の put と delete を包む。
  constructor(ctx,env){super(ctx,env);const kv=ctx.storage.kv,put=kv.put.bind(kv),del=kv.delete.bind(kv);this.writes=0;
    kv.put=(k,v)=>{this.writes++;return put(k,v);};kv.delete=k=>{this.writes++;return del(k);};}
  writeCount(){return this.writes;}
  now(){return this.clock??Date.now();}
  async configure(body){this.clock=body.clock;this.fault=body.fault;}
  put(key,value){super.put(key,value);if(this.fault)throw new Error('synthetic_storage_failure');}
  inspect(){return [...this.ctx.storage.kv.list()];}
}
import {Login} from '../src/login-object.js';
// ブラウザ式の login（3.14.2）: 時計だけ差し替える。/__person/login/<code_hash> で引く。
export class TestLogin extends Login {
  now(){return this.clock??Date.now();}
  async configure(body){this.clock=body.clock;if(body.alarm)await this.alarm();}
  inspect(){return [...this.ctx.storage.kv.list()];}
}
export default {async fetch(request,env){
  const writes=/^\/__person\/writes\/(.+)$/.exec(new URL(request.url).pathname);
  if(writes)return Response.json(await (await personStub(env,writes[1])).writeCount());
  const match=/^\/__person\/(person|account|deletion|media|login)\/(.+)$/.exec(new URL(request.url).pathname);
  if(match){const stub=await(match[1]==='login'?env.LOGIN.getByName(match[2]):match[1]==='deletion'?env.DELETION_INBOX.getByName('pending-receipts-v1'):match[1]==='account'?accountStub(env,match[2]):match[1]==='media'?mediaStub(env,match[2]):personStub(env,match[2]));
    if(request.method==='POST')await stub.configure(await request.json());return Response.json(await stub.inspect());}
  return worker.fetch(request,env);
}};

export class TestAccount extends Account {
  now(){return this.clock??Date.now();}
  async configure(body){this.fault=body.fault;this.clock=body.clock;if(body.alarm)await this.alarm();}
  put(key,value){super.put(key,value);if(this.fault)throw new Error('synthetic_storage_failure');}
  inspect(){return [...this.ctx.storage.kv.list()];}
}

import {DeletionInbox} from '../src/deletion-object.js';
export class TestDeletion extends DeletionInbox {
  now(){return this.clock??Date.now();}
  async configure(body){this.clock=body.clock;if(body.alarm)await this.alarm();}
  inspect(){return [...this.ctx.storage.kv.list()];}
}
