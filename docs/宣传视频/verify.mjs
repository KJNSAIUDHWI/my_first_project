import assert from 'node:assert/strict';
import {readFile, access} from 'node:fs/promises';
import {createHash} from 'node:crypto';
const json=async p=>JSON.parse(await readFile(new URL(p,import.meta.url),'utf8'));
const data=await json('src/data.json');
const captions=await json('src/captions.json');
const manifest=await json('asset-manifest.json');
assert.equal(data.page.id,'p004');
assert.equal(data.page.items.filter(i=>i.kind==='identity').length,0);
assert.equal(data.page.items.find(i=>i.number===11&&i.kind==='choice').answer,'BC');
assert.equal(data.page.items.find(i=>i.number===12&&i.kind==='choice').answer,'AD');
assert.equal(data.benchmark.seconds,36.768);
assert.equal(data.benchmark.requests,14);
assert.ok(Math.abs(data.benchmark.cost-.0448677)<1e-9);
assert.ok(Math.abs(data.benchmark.seconds/10-3.6768)<1e-9);
assert.ok(Math.abs(data.benchmark.cost/10-.00448677)<1e-9);
for(const a of manifest.assets){
 const bytes=await readFile(new URL('public/assets/'+a.file,import.meta.url));
 assert.equal(createHash('sha256').update(bytes).digest('hex'),a.sha256,a.file);
}
for(const g of data.grids)for(const item of g.items){
 await access(new URL('public/'+item.crop,import.meta.url));
 assert.equal(item.id.split('_')[0],item.page);
 assert.ok(item.box[0]>=0&&item.box[1]>=0&&item.box[2]<=1500&&item.box[3]<=1500);
}
for(const number of [11,12]){
 const item=data.page.items.find(i=>i.kind==='choice'&&i.number===number);
 for(const path of [item.cnnInput,item.cnnTensor])await access(new URL('public/'+path,import.meta.url));
 const tensor=await readFile(new URL('public/'+item.cnnTensor,import.meta.url));
 assert.equal(tensor.readUInt32BE(16),192);
 assert.equal(tensor.readUInt32BE(20),48);
}
for(let i=0;i<captions.length;i++){
 const c=captions[i];
 assert.ok(c.start>=0&&c.end>c.start&&c.end<=263);
 assert.ok(Number.isInteger(c.startFrame)&&Number.isInteger(c.endFrame));
 assert.ok(c.endFrame-c.startFrame>=60,'subtitle shorter than 2 seconds: '+c.text);
 if(i)assert.ok(c.start>=captions[i-1].end);
 assert.ok(c.text.length<=30);
}
for(const font of ['journey-regular.woff2','journey-bold.woff2'])await access(new URL('public/assets/'+font,import.meta.url));
await access(new URL('public/audio/narration.mp3',import.meta.url));
console.log(`PASS: ${manifest.assets.length} asset hashes; real answers and benchmark; ${captions.length} ordered subtitle cues; no identity item exported.`);
