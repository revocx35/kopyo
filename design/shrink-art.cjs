// Re-encode art/ posters and backdrops to small WebP. Usage: node shrink-art.cjs <playwright-core dir> <chromium binary>
const fs=require('fs'),{chromium}=require(process.argv[2]);
(async()=>{const b=await chromium.launch({executablePath:process.argv[3]}),p=await b.newPage();let m=fs.readFileSync('art/meta.js','utf8');
for(const f of fs.readdirSync('art').filter(f=>/-[pb]\.(jpg|webp|png)$/.test(f)&&!/-s\./.test(f))){const w=f.includes('-b.')?1600:400;
const d=await p.evaluate(async([u,w])=>{const i=new Image;i.src=u;await i.decode();const c=document.createElement('canvas');c.width=Math.min(w,i.width);c.height=c.width*i.height/i.width;c.getContext('2d').drawImage(i,0,0,c.width,c.height);return c.toDataURL('image/webp',.8).split(',')[1]},['data:image/*;base64,'+fs.readFileSync('art/'+f,'base64'),w]);
const o=f.replace(/\.\w+$/,'-s.webp');fs.writeFileSync('art/'+o,Buffer.from(d,'base64'));m=m.replaceAll('art/'+f+'"','art/'+o+'"')}
fs.writeFileSync('art/meta.js',m);await b.close()})()
