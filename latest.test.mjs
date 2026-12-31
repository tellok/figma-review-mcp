import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {snapshotRequest} from './dist/src/snapshots.js';

test('resolve latest before every lookup and pin pages', async t=>{
    const dir=mkdtempSync(tmpdir()+'/latest-');
    process.env.SNAPSHOT_SOCKET=dir+'/test.sock';
    const reads=[], signals=[];
    const server=createServer(async(req,res)=>{
        let text='';
        for await(const chunk of req) text+=chunk;
        const {name,args}=JSON.parse(text);
        if(name==="activity") signals.push(args);
        else reads.push(args.toVersion);
        res.end(JSON.stringify({state:'ready',complete:true,snapshots:[
            {version:args.fromVersion},{version:args.toVersion}
        ]}));
    });
    const original=globalThis.fetch;
    t.after(()=>{globalThis.fetch=original;server.close();rmSync(dir,{recursive:true,force:true});});
    await new Promise(resolve=>server.listen(process.env.SNAPSHOT_SOCKET,resolve));
    const call=(toVersion='latest',offset=0,name='figma_compare_versions')=>
        snapshotRequest(name,{fileKey:'abc',fromVersion:'1',toVersion,offset},'test');
    const head=id=>new Response(JSON.stringify({versions:[{id,created_at:'2026-01-01T00:00:00Z'}]}));
    const responses=[head('2'),head('3'),head('3'),new Response('',{status:429,headers:{'Retry-After':'600'}}),head(42),new Response('{}')];
    globalThis.fetch=async()=>responses.shift();
    assert.equal((await call()).resolvedToVersion,'2');
    assert.equal((await call()).resolvedToVersion,'3');
    assert.equal((await call('latest',0,'figma_compare_result')).resolvedToVersion,'3');
    for(let i=0;i<4;i++)assert.equal((await call()).error,'latest_lookup_failed');
    assert.equal((await call('latest',2)).state,'error');
    for (const status of [401,403]) {
        responses.push(new Response('',{status}));
        assert.equal((await call()).status,status);
    }
    assert.deepEqual(signals,[{fileKey:'abc',retryAfter:'600'},
        {fileKey:'abc',accessDenied:401},{fileKey:'abc',accessDenied:403}]);
    assert.deepEqual(reads,['2','3','3']);
    assert.equal((await call('2',2,'figma_compare_result')).snapshots[1].version,'2');
});

test('gateway schemas can be flattened without losing argument types', async () => {
    process.env.SNAPSHOT_SOCKET='/ipc/snapshot.sock';
    const {snapshotTools}=await import('./dist/src/snapshots.js?schema');
    assert.equal(snapshotTools.length,6);
    assert.ok(!JSON.stringify(snapshotTools).includes('"$ref"'));
});

test('version diff contract has bounded pages and an export mode', async () => {
    process.env.SNAPSHOT_SOCKET='/ipc/snapshot.sock';
    const {snapshotTools}=await import('./dist/src/snapshots.js?contract');
    const names=snapshotTools.map(t=>t.name);
    assert.deepEqual(names.sort(),['figma_compare_result','figma_compare_versions','figma_download_snapshot','figma_get_snapshot_info','figma_prepare_snapshot','figma_read_nodes']);
    for (const {name,inputSchema} of snapshotTools.filter(t=>t.name.startsWith('figma_compare_'))) {
        assert.equal(inputSchema.properties.limit.maximum,50,name);
        assert.equal(inputSchema.properties.jobId.pattern,'^[0-9a-f]{64}$');
        assert.ok(!inputSchema.required.includes('jobId'));
        assert.deepEqual(inputSchema.properties.view.enum,['page','summary','export','overview','compact','detail']);
    }
});

import {dataTool, getData} from './dist/src/data.js';
import yaml from 'js-yaml';

test('get_figma_data checks live access, coalesces and pins cold reads', async t => {
    const dir=mkdtempSync(tmpdir()+'/data-');
    const env={...process.env}, original=globalThis.fetch;
    process.env.SNAPSHOT_SOCKET=dir+'/data.sock';
    delete process.env.OUTPUT_FORMAT;
    const args={fileKey:'file',nodeId:'I1-2;3-4',depth:1};
    const id='I1:2;3:4';
    const document={id,type:'FRAME',name:'Card',children:[
        {id:'5:6',type:'TEXT',name:'Label',characters:'Hello'},
        {id:'7:8',type:'TEXT',name:'Hidden',visible:false}
    ]};
    const calls=[], reads=[];
    let version='1', mode='ready', lastModified='2026-01-01T00:00:00Z';
    const server=createServer(async(req,res)=>{
        let body='';
        for await(const chunk of req) body+=chunk;
        const {name,args}=JSON.parse(body);
        if(name==='design_head') {
            calls.push(args);
            return res.end(JSON.stringify(version==='403'?{state:'error',status:403}:
                {state:'ready',name:'Demo',version,lastModified,latest:args.version===undefined,paths:args.paths}));
        }
        if(args.waiting) mode='ready';
        reads.push([name,args,req.headers['x-figma-token']]);
        res.end(JSON.stringify({state:mode,version:mode==='ready'?args.version:'0',
            cacheHit:true,latest:args.latest,lastModified:args.lastModified,paths:args.paths,data:{document,version:args.version,lastModified:args.lastModified},truncated:args.version==='2',omitted:['9:1']}));
    });
    t.after(()=>{globalThis.fetch=original;process.env=env;server.close();rmSync(dir,{recursive:true,force:true});});
    await new Promise(resolve=>server.listen(process.env.SNAPSHOT_SOCKET,resolve));
    let direct=0;
    globalThis.fetch=async()=>{ direct++; throw Error("unexpected direct read"); };
    const call=(token='one')=>getData(args,token);
    assert.deepEqual(Object.keys(dataTool.inputSchema.properties),['fileKey','nodeId','depth']);
    const results=await Promise.all([call(),call(),call('two')]);
    assert.equal(calls.length,2);
    assert.equal(reads.length,2);
    assert.deepEqual(reads.map(r=>r[2]).sort(),['one','two']);
    assert.equal(reads[0][1].paths,false);
    assert.equal(reads[0][1].nodeId,id);
    const output=yaml.load(results[0].content[0].text);
    assert.deepEqual(output.metadata,{name:'Demo',components:{},componentSets:{}});
    assert.equal(output.nodes[0].children.length,1);
    assert.equal(output.nodes[0].children[0].text,'Hello');
    version='2';
    process.env.OUTPUT_FORMAT='json';
    assert.equal(JSON.parse((await call()).content[0].text).metadata.truncated,true);
    assert.equal(reads.at(-1)[1].version,'2');
    mode='not_found';
    const cold=await call();
    assert.equal(cold._meta.cacheHit,false);
    assert.equal(cold._meta.truncated,true);
    assert.equal(reads.at(-2)[0],'figma_prepare_snapshot');
    assert.equal(reads.at(-1)[1].waiting,true);
    assert.equal(reads.at(-1)[1].version,'2');
    assert.equal(reads.at(-1)[1].nodeId,id);
    assert.equal((await call())._meta.cacheHit,true);
    const raw=await getData({fileKey:'file',version:'2',geometry:'paths',ids:'5:6'},'one','figma_get_file_nodes');
    assert.equal(reads.at(-1)[0],'design_rest');
    assert.equal(raw._meta.paths,true);
    assert.equal(JSON.parse(raw.content[0].text).version,'2');
    assert.ok((await getData({fileKey:'file',version:'1'},'one','figma_get_file')).isError);
    await getData({fileKey:'file',branch_data:true,plugin_data:'shared'},'one','figma_get_file');
    assert.equal(reads.at(-2)[0],'design_variant');
    assert.equal(reads.at(-2)[1].plugin_data,'shared');
    assert.equal(reads.at(-2)[1].branch_data,true);
    assert.equal(reads.at(-2)[1].version,'2');
    assert.equal(reads.at(-2)[1].lastModified,lastModified);
    lastModified=undefined;
    assert.ok((await call()).isError);
    lastModified='2026-01-01T00:00:02Z';
    assert.equal((await call())._meta.lastModified,lastModified);
    const count=reads.length;
    version='403';
    const err=await call();
    assert.ok(err.isError);
    assert.match(err.content[0].text,/^Error fetching file: .*403$/);
    assert.equal(reads.length,count);
    assert.ok((await getData({...args,paths:true},'one')).isError);
    delete process.env.SNAPSHOT_SOCKET;
    for(const tool of ['get_figma_data','figma_get_file','figma_get_file_nodes'])
        assert.ok((await getData({fileKey:'file'},'one',tool)).isError);
    assert.equal(direct,0);
});

test('overlapping reads of the same version cannot share different revisions', async t => {
    const dir=mkdtempSync(tmpdir()+'/revisions-');
    const original=process.env.SNAPSHOT_SOCKET;
    process.env.SNAPSHOT_SOCKET=dir+'/test.sock';
    const old='2026-01-01T00:00:00.001Z', current='2026-01-01T00:00:00.002Z';
    let stamp=old, notify, release;
    const started=new Promise(resolve=>{notify=resolve;});
    const held=new Promise(resolve=>{release=resolve;});
    const server=createServer(async(req,res)=>{
        let body='';
        for await(const chunk of req) body+=chunk;
        const {name,args}=JSON.parse(body);
        const common={state:'ready',version:'42',paths:false,latest:true};
        if(name==='design_head') return res.end(JSON.stringify({...common,lastModified:stamp}));
        if(args.lastModified===old) {
            notify();
            await held;
        }
        res.end(JSON.stringify({...common,lastModified:args.lastModified,
            data:{version:'42',lastModified:args.lastModified,document:{name:args.lastModified}}}));
    });
    t.after(()=>{
        release();
        server.close();
        if(original===undefined) delete process.env.SNAPSHOT_SOCKET;
        else process.env.SNAPSHOT_SOCKET=original;
        rmSync(dir,{recursive:true,force:true});
    });
    await new Promise(resolve=>server.listen(process.env.SNAPSHOT_SOCKET,resolve));
    const read=()=>getData({fileKey:'file'},'fixture','figma_get_file');
    const first=read();
    await started;
    stamp=current;
    const timer=setTimeout(release,2000);
    const second=await read();
    release();
    clearTimeout(timer);
    assert.equal(JSON.parse(second.content[0].text).document.name,current);
    assert.equal(JSON.parse((await first).content[0].text).document.name,old);
});

test('design reads bound retries and return structured pending and transient states', async t => {
    const dir=mkdtempSync(tmpdir()+'/recover-');
    const env={...process.env};
    process.env.SNAPSHOT_SOCKET=dir+'/worker.sock';
    process.env.FIGMA_HEAD_TTL_MS='10000';
    let mode, calls;
    const stamp='2026-12-30T06:16:39Z';
    const server=createServer(async(req,res)=>{
        let body='';
        for await (const chunk of req) body+=chunk;
        const {name,args}=JSON.parse(body);
        calls.push(name);
        const send=value=>res.end(JSON.stringify(value));
        const head={state:'ready',version:'42',latest:true,paths:false,lastModified:stamp};
        if(name==='design_head'){
            if(mode==='closed' || (mode==='recover' && calls.length===1)) return req.socket.destroy();
            if(mode==='503' && calls.length===1) return send({state:'error',status:503});
            if(mode==='limited') return send({state:'error',status:429,retryAfter:123});
            if(mode==='denied') return send({state:'error',status:403});
            if(mode==='busy') return send({state:'busy'});
            if(mode==='mismatch' && calls.length>2) assert.equal(args.maxAgeMs,0);
            else assert.equal(args.maxAgeMs,3000);
            return send(head);
        }
        if(name==='figma_prepare_snapshot'){
            if(mode==='lost-submit') return req.socket.destroy();
            return send({state:'queued',jobId:'abc'});
        }
        if(mode==='mismatch') return send({state:'failed',error:'RevisionMismatch'});
        if(mode==='pending' || mode==='lost-submit' || mode==='crash'){
            if(args.waiting && mode==='crash')
                return send({state:'failed',error:'BrokenPipeError',retryable:true,jobId:'abc'});
            return send({state:'not_found',stage:'indexing'});
        }
        send({...head,data:{version:'42',lastModified:stamp}});
    });
    t.after(()=>{process.env=env;server.close();rmSync(dir,{recursive:true,force:true});});
    await new Promise(resolve=>server.listen(process.env.SNAPSHOT_SOCKET,resolve));
    const run=async scenario=>{
        mode=scenario;
        calls=[];
        process.env.FIGMA_READ_TIMEOUT_MS=mode==='pending'?'250':'3000';
        return getData({fileKey:'file'},'x','figma_get_file');
    };
    for(const scenario of ['recover','503']){
        assert.equal((await run(scenario))._meta.version,'42');
        assert.deepEqual(calls,['design_head','design_head','design_rest']);
    }
    for(const [scenario,code,count] of [
        ['closed','worker_unavailable',2],['lost-submit','worker_unavailable',3],
        ['limited','upstream_unavailable',1],['busy','busy',1],
        ['mismatch','revision_changed',3],['crash','worker_unavailable',4],
        ['pending','snapshot_pending',4],
    ]){
        const result=await run(scenario);
        assert.ok(!result.isError);
        const status=JSON.parse(result.content[0].text);
        assert.equal(status.error,code);
        assert.equal(status.retryable,true);
        assert.equal(status.complete,false);
        assert.equal(calls.length,count,scenario);
        if(mode==='limited') assert.equal(status.retryAfter,123);
        if(mode==='pending') {
            assert.equal(status.stage,'indexing');
            assert.equal(status.jobId,'abc');
        }
    }
    assert.ok((await run('denied')).isError);
    assert.equal(calls.length,1);
});

for(const latest of [true,false]) test(`a long ${latest?'live':'pinned'} read revalidates a same-version edit before returning data`, async t=>{
    const dir=mkdtempSync(tmpdir()+'/slow-');
    const env={...process.env};
    const now=Date.now;
    let elapsed=0, probes=0, reads=0;
    Date.now=()=>now()+elapsed;
    process.env.SNAPSHOT_SOCKET=dir+'/test.sock';
    process.env.FIGMA_HEAD_TTL_MS='1000';
    const old='2026-12-30T06:16:08Z', current='2026-12-30T06:16:39Z';
    const server=createServer(async(req,res)=>{
        let body='';
        for await(const chunk of req) body+=chunk;
        const {name,args}=JSON.parse(body);
        const common={state:'ready',latest,version:'42',paths:false};
        if(name==='design_head'){
            probes++;
            if(probes>1) assert.equal(args.maxAgeMs,0);
            return res.end(JSON.stringify({...common,lastModified:probes===1?old:current}));
        }
        if(++reads===1) elapsed+=10000;
        res.end(JSON.stringify({...common,lastModified:args.lastModified,
            data:{version:'42',lastModified:args.lastModified}}));
    });
    t.after(()=>{Date.now=now;process.env=env;server.close();rmSync(dir,{recursive:true,force:true});});
    await new Promise(resolve=>server.listen(process.env.SNAPSHOT_SOCKET,resolve));
    const result=await getData({fileKey:'demo',version:latest?undefined:'42'},'x','figma_get_file');
    assert.equal(JSON.parse(result.content[0].text).lastModified,current);
    assert.equal(reads,2);
});

test('quick comparison views preserve scope and forward exact change IDs separately', async t=>{
    const dir=mkdtempSync(tmpdir()+'/quick-');
    const env={...process.env};
    process.env.SNAPSHOT_SOCKET=dir+'/worker.sock';
    const calls=[];
    const server=createServer(async(req,res)=>{
        let body='';
        for await(const chunk of req) body+=chunk;
        calls.push(JSON.parse(body));
        res.end(JSON.stringify({state:'ready',total:0,nextOffset:null}));
    });
    t.after(()=>{process.env=env;server.close();rmSync(dir,{recursive:true,force:true});});
    await new Promise(resolve=>server.listen(process.env.SNAPSHOT_SOCKET,resolve));
    const args={fileKey:'demo',fromVersion:'1',toVersion:'2',nodeIds:['1:3'],paths:true};
    for(const name of ['figma_compare_versions','figma_compare_result']) {
        for(const more of [{view:'overview',groupBy:'page',limit:50},
            {view:'compact',groupBy:'module',offset:20,jobId:'a'.repeat(64)},{view:'detail',changeIds:['2:5']}]) {
            const query={...args,...more};
            await snapshotRequest(name,query,'fixture');
            assert.deepEqual(calls.at(-1),{name,args:query});
        }
        for(const more of [{view:'detail'},{view:'detail',changeIds:[]},
            {view:'overview',changeIds:['2:5']},{view:'page',groupBy:'frame'},{jobId:'invalid'}])
            await assert.rejects(snapshotRequest(name,{...args,...more},'fixture'));
        const moving=await snapshotRequest(name,{...args,toVersion:'latest',view:'compact',offset:1},'fixture');
        assert.equal(moving.error,'pin_resolved_version_for_pagination');
    }
    assert.equal(calls.length,6);
});

import { exportImages } from './dist/src/images.js';

const pinned = {fileKey:'Example', version:'9007199254740993', ids:'1:2'};
test('historical renders pin both requests, preserve IDs and report partial failures', async () => {
  for (const version of [pinned.version, '9007199254740994']) {
    const paths = [];
    const url = 'https://example.org/' + version;
    const args = {...pinned, version, ids:['1-2','1:2','3:4','5:6','7:8'], scale:2, format:'SVG', use_absolute_bounds:true};
    const result = await exportImages(args, 'test', async (u, opts) => {
      paths.push(u.pathname);
      assert.equal(u.origin, 'https://api.figma.com');
      assert.equal(opts.redirect, 'error');
      assert.equal(opts.headers['X-Figma-Token'], 'test');
      assert.equal(u.searchParams.get('version'), version);
      if (paths.length === 1) {
        assert.equal(u.searchParams.get('ids'), '1:2,3:4,5:6,7:8');
        const nodes = Object.fromEntries(['1:2','3:4','5:6'].map(id=>[id,{document:{id}}]));
        return Response.json({version,nodes});
      }
      assert.deepEqual(Object.fromEntries(u.searchParams), {version,ids:'1:2,3:4,5:6',scale:'2',format:'svg',use_absolute_bounds:'true'});
      return Response.json({images:{'1:2':url,'3:4':null,'7:8':url}});
    });
    assert.deepEqual(paths, ['/v1/files/Example/nodes','/v1/images/Example']);
    assert.deepEqual(result.results[0], {id:'1:2',url});
    assert.deepEqual(result.results.slice(1).map(r=>r.id), ['3:4','5:6','7:8']);
    assert.ok(result.results.slice(1).every(r=>r.error && !r.url));
  }
});

test('never retry historical requests against current content', async () => {
  for (const version of [undefined, '9007199254740992']) {
    let calls = 0;
    await assert.rejects(exportImages(pinned, 'test', async () => {
      calls++;
      return Response.json({version,nodes:{}});
    }), /verify requested/);
    assert.equal(calls,1);
  }
  const meta = {version:pinned.version,nodes:{'1:2':{document:{id:'1:2'}}}};
  let calls = 0;
  await assert.rejects(exportImages(pinned,'test',async () =>
    Response.json(++calls === 1 ? meta : {version:'1',images:{}})), /mismatch/);
  assert.equal(calls,2);
  await assert.rejects(exportImages(pinned,'test',async () =>
    new Response('private', {status:429,headers:{'retry-after':'12'}})), /^Error: Figma HTTP 429 retry-after 12$/);
});

test('current node formats, unsafe URLs and invalid input', async () => {
  for (const format of [undefined,'JPG','pdf']) {
    const result = await exportImages({fileKey:'Example',ids:'1:2,I1:3;2:4',format},'test',async u=>{
      assert.deepEqual(Object.fromEntries(u.searchParams), {ids:'1:2,I1:3;2:4',format:format?.toLowerCase()??'png',scale:'1',use_absolute_bounds:'false'});
      return Response.json({images:{'1:2':'javascript:bad','I1:3;2:4':'https://example.org/a'}});
    });
    assert.ok(result.results[0].error);
    assert.ok(result.results[1].url);
  }
  for (const bad of [{version:''},{version:123},{version:'latest'},{ids:[]},{ids:'bad'},{ids:Array(33).fill('1:2')},{x:0},{scale:0},{scale:5},{format:'gif'},{fileKey:'../'}])
    await assert.rejects(exportImages({...pinned,...bad},'test', async ()=>assert.fail()), {name:'ZodError'});
});

import {buildSimplifiedLayout} from './dist/src/compat/transformers/layout.js';

test('auto layout only infers stretch from supplied children', () => {
    for (const layoutMode of ['HORIZONTAL', 'VERTICAL']) {
        const frame = {type:'FRAME', clipsContent:false, layoutMode, primaryAxisAlignItems:'CENTER', counterAxisAlignItems:'MAX'};
        for (const node of [frame, {...frame, children:[]}]) {
            const layout = buildSimplifiedLayout(node);
            assert.equal(layout.justifyContent, 'center');
            assert.equal(layout.alignItems, 'flex-end');
        }
        const fill = {type:'TEXT', layoutSizingHorizontal:'FILL', layoutSizingVertical:'FILL'};
        const layout = buildSimplifiedLayout({...frame, children:[fill]});
        assert.equal(layout.justifyContent, 'stretch');
        assert.equal(layout.alignItems, 'stretch');
    }
});
