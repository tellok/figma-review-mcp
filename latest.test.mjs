import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {snapshotRequest} from './dist/src/snapshots.js';

test('resolve latest before every lookup and pin pages', async t=>{
    const dir=mkdtempSync(tmpdir()+'/latest-');
    process.env.SNAPSHOT_SOCKET=dir+'/test.sock';
    const reads=[];
    const server=createServer(async(req,res)=>{
        let text='';
        for await(const chunk of req) text+=chunk;
        const {args}=JSON.parse(text);
        reads.push(args.toVersion);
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
    const responses=[head('2'),head('3'),head('3'),new Response('',{status:429}),head(42),new Response('{}')];
    globalThis.fetch=async()=>responses.shift();
    assert.equal((await call()).resolvedToVersion,'2');
    assert.equal((await call()).resolvedToVersion,'3');
    assert.equal((await call('latest',0,'figma_compare_result')).resolvedToVersion,'3');
    for(let i=0;i<4;i++)assert.equal((await call()).error,'latest_lookup_failed');
    assert.equal((await call('latest',2)).state,'error');
    assert.deepEqual(reads,['2','3','3']);
    assert.equal((await call('2',2,'figma_compare_result')).snapshots[1].version,'2');
});

test('gateway schemas can be flattened without losing argument types', async () => {
    process.env.SNAPSHOT_SOCKET='/ipc/snapshot.sock';
    const {snapshotTools}=await import('./dist/src/snapshots.js?schema');
    assert.equal(snapshotTools.length,8);
    assert.ok(!JSON.stringify(snapshotTools).includes('"$ref"'));
});
