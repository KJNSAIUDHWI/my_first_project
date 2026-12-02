import React, {useEffect, useState} from 'react';
import {AbsoluteFill, Composition, cancelRender, continueRender, delayRender, Easing, Img, Sequence, interpolate, staticFile, useCurrentFrame} from 'remotion';
import {Audio} from '@remotion/media';
import raw from './data.json';
import captions from './captions.json';
import './style.css';

const C={ink:'#22362f',muted:'#6c776e',paper:'#f6f3eb',blue:'#347eab',orange:'#c47943',sage:'#77917f'};
const P=raw.page;
const cuts=[0,15,40,93,108,138,173,201,231,255,263];
const clamp={extrapolateLeft:'clamp',extrapolateRight:'clamp'} as const;
const ease={...clamp,easing:Easing.inOut(Easing.cubic)};
const ramp=(t:number,a:number,b:number)=>interpolate(t,[a,b],[0,1],ease);
const mix=(t:number,a:number,b:number,x:number,y:number)=>interpolate(t,[a,b],[x,y],ease);
const fills=P.items.filter(i=>i.kind==='fill');
const choices=P.items.filter(i=>i.kind==='choice');
const q21=fills.find(i=>i.number===21)!;
const q13=fills.find(i=>i.number===13)!;
const q11=choices.find(i=>i.number===11)!;
const q12=choices.find(i=>i.number===12)!;
const titleFor=(t:number)=>t<15?'一张答题卡，电脑怎样读懂它？':t<40?'先分清：哪里是什么题':t<93?'选择题：找到一行，读出答案':t<108?'回到整卷，看看另一条路线':t<138?'填空题：把每道大题取出来':t<173?'紧凑拼图，让题目一起出发':t<201?'先保护身份，再发送答案':t<231?'交给豆包，答案按编号回来':t<255?'整批用量与平均每页，分开看':'M1分区域，M2读选择，M3取手写题。';

function Pill({children,color=C.ink}:{children:React.ReactNode;color?:string}){
 return <div style={{display:'inline-flex',alignItems:'center',gap:14,fontSize:30,fontWeight:600,color,padding:'11px 21px',border:`1px solid ${color}40`,borderRadius:30,background:`${color}0b`}}><span style={{width:9,height:9,borderRadius:10,background:color}}/>{children}</div>;
}
function Tech({name,children,color=C.blue,detail}:{name:string;children:React.ReactNode;color?:string;detail?:string}){
 return <div style={{borderTop:`2px solid ${color}`,paddingTop:20,marginTop:26}}><div style={{fontSize:42,color,fontWeight:700,letterSpacing:1}}>{name}</div><div style={{fontSize:43,lineHeight:1.45,marginTop:10,fontWeight:600}}>{children}</div>{detail&&<div style={{fontSize:29,lineHeight:1.6,color:C.muted,marginTop:14}}>{detail}</div>}</div>;
}
function Note({children}:{children:React.ReactNode}){return <div style={{fontSize:31,lineHeight:1.6,color:C.muted,marginTop:20}}>{children}</div>;}
function Stat({name,value,color=C.blue}:{name:string;value:string;color?:string}){return <div style={{marginTop:18,display:'flex',gap:18,alignItems:'baseline'}}><span style={{fontSize:28,color:C.muted}}>{name}</span><b style={{fontSize:42,color,fontVariantNumeric:'tabular-nums'}}>{value}</b></div>;}
function Photo({src,style}:{src:string;style?:React.CSSProperties}){return <Img src={staticFile(src)} style={{display:'block',...style}}/>;}

function Camera({t}:{t:number}){
 const times=[0,8,15,18,38,44,52.2,56.27,69,78,84,91,98,105,112,130];
 const zoom=interpolate(t,times,[1,1,1,1,1,2.28,2.28,7,7,4.7,4.7,1,1,1.45,1.45,1.45],ease);
 const cx=interpolate(t,times,[1504,1504,1504,1504,1504,822,822,300,300,460,460,1504,1504,2210,2210,2210],ease);
 const cy=interpolate(t,times,[1031,1031,1031,1031,1031,992,992,881,881,1108,1108,1031,1031,1235,1235,1235],ease);
 const width=mix(t,15,18,830,1100),height=mix(t,15,18,605,690);
 const left=mix(t,15,18,990,85),top=mix(t,15,18,235,213);
 const scale=Math.min(width/P.width,height/P.height)*zoom;
 const x=width/2-cx*scale,y=height/2-cy*scale;
 const showM1=t>=18&&(t<43||t>=86&&t<105),showM2=t>=45&&t<85,showM3=t>=107;
 const boxes=P.boxes.filter(b=>showM1&&b.stage==='m1'||showM2&&b.stage==='m2'||showM3&&b.stage==='m3');
 return <div style={{position:'absolute',left,top,width,height,perspective:1600,opacity:1-ramp(t,130,131.2)}}>
  <div style={{position:'absolute',inset:0,rotate:`${mix(t,0,9,-7,0)}deg`,borderRadius:12,overflow:'hidden',background:'#fff',boxShadow:'0 24px 65px #27372b22',border:'1px solid #dfe3d9'}}>
   <div style={{position:'absolute',left:x,top:y,width:P.width,height:P.height,scale,transformOrigin:'0 0'}}>
    <Photo src={P.image} style={{width:P.width,height:P.height}}/>
    <svg width={P.width} height={P.height} style={{position:'absolute',inset:0,overflow:'visible'}}>
    {boxes.map((b,i)=>{const [x1,y1,x2,y2]=b.box;const color=b.cls===0?C.sage:b.cls===1||b.cls===2||b.cls===3?C.blue:C.orange;const start=(showM1?18:showM2?45:107)+i*.08;return <g key={b.stage+'-'+i} opacity={ramp(t,start,start+.8)}><rect x={x1} y={y1} width={x2-x1} height={y2-y1} rx={5/scale} fill={color+(b.stage==='m1'?'12':'06')} stroke={color} strokeWidth={(b.cls===2||b.cls===6?2:3)/scale}/>{b.stage==='m1'&&<g><rect x={x1} y={y1} width={b.cls===0?270:310} height={88} rx={10} fill={color}/><text x={x1+20} y={y1+61} fill='white' fontSize={49} fontWeight={700}>{b.cls===0?'身份信息':b.cls===1?'选择题区':'填空／实验区'}</text></g>}</g>;})}
    {t>=52.2&&t<56.27&&<g opacity={ramp(t,52.2,53.2)}><path d='M 218 880 L 390 880' stroke={C.orange} strokeWidth={3/scale} strokeDasharray={`${6/scale} ${4/scale}`}/><rect x={204} y={857} width={29} height={47} fill='none' stroke={C.orange} strokeWidth={3/scale}/></g>}
    </svg>
    {t>=117&&fills.filter(i=>[20,21,22].includes(i.number!)).map((i,n)=><div key={i.id} style={{position:'absolute',left:i.box[0],top:i.box[1],width:i.box[2]-i.box[0],height:i.box[3]-i.box[1],translate:`${ramp(t,117+n,119+n)*30}px ${-ramp(t,117+n,119+n)*25}px`,opacity:ramp(t,117+n,118+n),boxShadow:'12px 18px 30px #27372b44',border:'3px solid #c47943'}}><Photo src={i.crop} style={{width:'100%',height:'100%'}}/></div>)}
   </div>
  </div>
 </div>;
}

function Journey(){
 const actual=useCurrentFrame()/30;
 const t=actual<85?actual:actual<93?84.999:actual-8;
 return <AbsoluteFill>
 <div style={{opacity:actual>=69&&actual<93?1-ramp(actual,68,70):1}}><Camera t={t}/></div>
 {actual>=69&&actual<93&&<CnnInputs t={actual-69}/>}
 {t<15&&<div style={{position:'absolute',left:110,top:285,width:790,opacity:ramp(t,.4,2)}}><Pill>从真实学生试卷出发</Pill><div style={{fontSize:88,fontWeight:700,lineHeight:1.3,marginTop:30}}>涂出来的选择，<br/>写下来的答案。</div><div style={{fontSize:37,lineHeight:1.65,color:C.muted,marginTop:28}}>让电脑帮忙找到、读出、整理。<br/>跟着同一张卷子，看懂每一步。</div><div style={{marginTop:52,display:'flex',gap:18}}><Pill color={C.blue}>选择题</Pill><Pill color={C.orange}>填空／实验题</Pill></div></div>}
 {t>=15&&t<40&&<div className='side' style={{opacity:ramp(t,15.5,17)}}><Pill color={C.sage}>M1 · 整页分区</Pill><h2>先找位置，<br/>再分别处理。</h2><div className='legend'><i style={{background:C.blue}}/>选择题区域</div><div className='legend'><i style={{background:C.orange}}/>填空／实验区域</div><Tech name='YOLO' detail='M1、M2、M3都使用目标检测。'>在图片里找到目标，<br/>框出它的位置。</Tech><Stat name='本批10页 · M1累计' value='1.21 秒'/></div>}
 {t>=40&&t<85&&<ChoiceDetails t={t}/>}
 {t>=85&&t<100&&<div className='side' style={{opacity:ramp(t,85,87)}}><Pill color={C.blue}>第一条路线完成</Pill><h2>选择题已整理，<br/>现在回到整卷。</h2><div className='answer-row'><span>第11题</span><b>B、C</b></div><div className='answer-row'><span>第12题</span><b>A、D</b></div><Tech name='接下来 · 填空题' color={C.orange}>进入M1分出的<br/>橙色答题区域。</Tech><Note>镜头返回已有的分区结果。</Note></div>}
 {t>=100&&t<131.2&&<div className='side' style={{opacity:ramp(t,100,102)*(1-ramp(t,130,131.2))}}><Pill color={C.orange}>M3 · 找大题与题号</Pill><h2 style={{fontSize:52}}>M1分区域，<br/>M3分大题。</h2><Tech name='YOLO + OCR' color={C.orange}>裁图保留原卷与题号。</Tech><div style={{marginTop:24,padding:14,border:'1px solid #d8b99c',borderRadius:12,background:'#fff',opacity:ramp(t,114,116),translate:`0 ${mix(t,114,116,35,0)}px`}}><Photo src={q21.crop} style={{width:'100%'}}/><div style={{fontSize:29,color:C.orange,marginTop:10}}>示例卷A · 第21题 · {q21.id}</div></div><Stat name='本批10页 · M3累计' value='4.37 秒' color={C.orange}/></div>}
 </AbsoluteFill>;
}

function ChoiceDetails({t}:{t:number}){
 const phase=t<52.2?0:t<56.27?1:t<64.7?2:3;
 return <div className='side'>
  <Pill color={C.blue}>M2 · 选择题定位</Pill>
  {phase===0&&<><h2>题号一框，<br/>选项一框。</h2><Tech name='YOLO · 继续细分'>先找到每一行，<br/>再一对一配对。</Tech><Note>位置对上，才能把“第几题”<br/>和“选了什么”连在一起。</Note><Stat name='本批10页 · M2累计' value='0.82 秒'/></>}
  {phase===1&&<><h2>题号与选项，<br/>先配成一对。</h2><div style={{marginTop:40,display:'flex',alignItems:'center',gap:20}}><div className='number'>1</div><div style={{width:60,height:3,background:C.orange}}/><div style={{fontSize:42,fontWeight:700,color:C.blue}}>A B C D</div></div><Tech name='几何位置配对' detail='按同排、左右位置和距离，做一对一匹配。'>避免题号串行。</Tech></>}
  {phase===2&&<><h2>图片里的数字，<br/>变成清楚的题号。</h2><Tech name='OCR · 文字识别' detail='本项目使用PaddleOCR读取印刷题号。'>把图片里的文字<br/>读出来。</Tech><div style={{display:'flex',alignItems:'center',gap:28,marginTop:35}}><span style={{fontSize:33,color:C.muted}}>题号图片</span><span style={{fontSize:48}}>→</span><span className='number'>1</span></div></>}
  {phase===3&&<><h2>涂了哪些，<br/>就读出哪些。</h2><Tech name='CNN · 卷积神经网络' detail='图中亮色笔画是模型实际接收的像素。'>整行输入，保留多选。</Tech><div className='answer-row'><span>第11题</span><b>{q11.answer?.split('').join('、')}</b></div><div className='answer-row'><span>第12题</span><b>{q12.answer?.split('').join('、')}</b></div></>}
 </div>;
}

function CnnInputs({t}:{t:number}){
 return <div style={{position:'absolute',left:100,top:225,width:1085,padding:'20px 32px',background:'#fff',border:'1px solid #b9cfdd',borderRadius:16,opacity:ramp(t,0,1)}}>
  <div style={{fontSize:36,color:C.blue,fontWeight:700}}>① M2裁出的第11题选项行</div>
  <Photo src={q11.cnnInput!} style={{width:640,height:110,objectFit:'contain',margin:'12px auto'}}/>
  <div style={{fontSize:30,color:C.muted,textAlign:'center'}}>去掉题号，保留完整的 A、B、C、D 选项</div>
  <div style={{fontSize:34,color:C.blue,fontWeight:700,marginTop:14}}>② 等比缩放、补白、转灰度与反色</div>
  <Photo src={q11.cnnTensor!} style={{width:640,height:160,imageRendering:'pixelated',margin:'16px auto',border:'1px solid #bed0dc'}}/>
  <div style={{display:'flex',justifyContent:'space-between',alignItems:'center',fontSize:35}}><span>实际输入：192 × 48 像素</span><b style={{color:C.blue}}>CNN → B、C</b></div>
  <div style={{borderTop:'1px solid #d9dfd3',marginTop:14,paddingTop:14,display:'flex',alignItems:'center',gap:20,fontSize:30}}><span>第12题</span><Photo src={q12.cnnInput!} style={{width:420,height:60,objectFit:'contain'}}/><b style={{color:C.blue}}>→ A、D</b></div>
 </div>;
}

function Packing(){
 const t=useCurrentFrame()/30,g=raw.grids[t<15?1:0];
 return <AbsoluteFill style={{opacity:ramp(t,0,1.2)}}>
  <div style={{position:'absolute',left:95,top:211,width:700,height:700,perspective:1600}}>
   <div style={{position:'absolute',inset:0,rotate:`${mix(t,0,7,-4,0)}deg`,background:'#fff',border:'2px solid #d7cfbf',borderRadius:6,boxShadow:'0 22px 55px #27372b18'}}>
    <Photo src={g.image} style={{width:700,height:700,opacity:ramp(t,22,26)}}/>
    {g.items.map((i,n)=>{const [x1,y1,x2,y2]=i.box,targetX=x1/1500*700,targetY=y1/1500*700,p=ramp(t,2+n*1.8,4+n*1.8);return <div key={i.id} style={{position:'absolute',left:mix(p,0,1,targetX+(n%2?70:-25),targetX),top:mix(p,0,1,targetY+35,targetY),width:(x2-x1)/1500*700,height:(y2-y1)/1500*700,opacity:1-ramp(t,23,26),rotate:`${(1-p)*(n%2?3:-3)}deg`,boxShadow:p<.99?'0 10px 25px #27372b28':'none'}}><Photo src={i.crop} style={{width:'100%',height:'100%'}}/><div style={{position:'absolute',top:-18,fontSize:13,fontWeight:700,color:i.page==='p004'?C.orange:C.blue,background:'#fff',padding:'1px 4px'}}>{i.page==='p004'?'示例卷A':'其他卷'} · 第{i.number}题 · {i.id}</div></div>;})}
   </div>
   <div style={{position:'absolute',right:-55,top:60,writingMode:'vertical-rl',fontSize:25,color:C.muted,letterSpacing:3}}>1500 px</div>
  </div>
  <div style={{position:'absolute',left:945,top:232,width:840}}><Pill color={C.orange}>实际API输入 · {g.id}</Pill><h2 style={{fontSize:68}}>每道题保留完整，<br/>紧凑装进一张方图。</h2>
   {t<14?<><Tech name='为什么要拼图？' color={C.orange}>减少空白，<br/>减少零散请求。</Tech><Note>保持比例，按画布空间紧凑排列。<br/>这段动画演示实际拼图的装入过程。</Note></>:<><Tech name='独立编号 · 不混题' color={C.orange}>不同卷子的同一道题，<br/>仍然分得清。</Tech><div style={{display:'flex',gap:18,marginTop:30}}><Pill color={C.orange}>示例卷A · 第13题</Pill><Pill color={C.blue}>示例卷B · 第13题</Pill></div><Note>编号 p004_006 / p003_020<br/>图块编号 → 原页 → 原题位置。</Note></>}
  </div>
 </AbsoluteFill>;
}

function Cloud(){
 const t=useCurrentFrame()/30,returned=t>=18.2;
 return <AbsoluteFill style={{opacity:ramp(t,0,.7)}}>
  <div style={{position:'absolute',left:105,top:235,width:480}}><Pill color={C.orange}>本地电脑</Pill><div style={{marginTop:30,padding:15,background:'#fff',borderRadius:13,border:'1px solid #d9dcd1',boxShadow:'0 15px 35px #27372b13'}}><Photo src={raw.grids[1].image} style={{width:420,height:420}}/></div><Note>真实拼图 · 约1500 × 1500</Note></div>
  <div style={{position:'absolute',left:650,top:300,width:535,textAlign:'center'}}><div style={{fontSize:45,fontWeight:700}}>API调用</div><div style={{fontSize:31,color:C.muted,marginTop:12}}>程序之间的接口</div><svg width={535} height={100} style={{marginTop:14}}><path d={returned?'M 510 50 H 8 L 29 32 M 8 50 L 29 68':'M 8 50 H 510 L 489 32 M 510 50 L 489 68'} fill='none' stroke={C.orange} strokeWidth={4}/><circle cx={returned?510-ramp(t%5,0,4.3)*480:15+ramp(t%5,0,4.3)*480} cy={50} r={9} fill={C.orange}/></svg><div style={{fontSize:36}}>发送图片 → 接收结果</div><div style={{fontSize:30,color:C.muted,marginTop:40,lineHeight:1.7}}>按编号返回，<br/>逐题、逐空对应。</div></div>
  <div style={{position:'absolute',left:1250,top:235,width:550}}><Pill color={C.orange}>豆包Lite · 手写转录</Pill><h2 style={{fontSize:50,marginBottom:20}}>{returned?'手写答案，\n变成可读文字。':'最多4个请求，\n同时处理。'}</h2>
  {!returned?<><div style={{display:'grid',gridTemplateColumns:'1fr 1fr',gap:16}}>{raw.grids.map((g,n)=><div key={g.id} style={{padding:14,border:'1px solid #d8bc9f',borderRadius:14,background:'#fffcf6',opacity:ramp(t,n*.8+3,n*.8+4)}}><Photo src={g.image} style={{width:120,height:120,margin:'0 auto'}}/><div style={{fontSize:27,textAlign:'center',marginTop:8,color:C.orange}}>请求 {n+1} · 处理中</div></div>)}</div><Note>并行处理流程示意。</Note></>:<><div style={{padding:22,background:'#fff',border:'1px solid #d8bc9f',borderRadius:16}}><div style={{fontSize:29,color:C.orange}}>示例卷A · 第13题 · {q13.id}</div><Photo src={q13.crop} style={{width:'100%',marginTop:18}}/><div style={{textAlign:'center',fontSize:40,margin:'8px 0'}}>↓</div><div style={{fontSize:49,fontWeight:700}}>相互{'\u3000'}／{'\u3000'}墙</div></div><Note>按匿名编号，回到对应原题。</Note></>}
  </div>
  {t>1&&t<6&&<div style={{position:'absolute',left:mix(t,1,6,170,1390),top:mix(t,1,6,360,490),width:mix(t,1,6,320,110),padding:7,background:'#fff',boxShadow:'0 10px 28px #27372b33',rotate:`${mix(t,1,6,-3,0)}deg`}}><Photo src={raw.grids[1].image} style={{width:'100%'}}/></div>}
  {t>24&&t<29&&<div style={{position:'absolute',left:mix(t,24,29,1250,150),top:mix(t,24,29,700,600),padding:18,border:'1px solid #c47943',borderRadius:12,background:'#fff',fontSize:32,boxShadow:'0 10px 28px #27372b22'}}>p004_006 · 第13题<br/><b>相互 ／ 墙</b></div>}
 </AbsoluteFill>;
}


function Privacy(){
 const t=useCurrentFrame()/30;
 return <AbsoluteFill>
  <div style={{position:'absolute',left:110,top:235,right:110,textAlign:'center',opacity:1-ramp(t,6,8)}}><Pill color={C.sage}>隐私设计 · 身份留在自己的电脑</Pill><div style={{fontSize:82,fontWeight:700,marginTop:46,lineHeight:1.5}}>学校、姓名、学号<br/><span style={{color:C.sage}}>留在本地，不随答案上传。</span></div><div style={{fontSize:38,color:C.muted,marginTop:40}}>联网时，只发送匿名编号和答题区域。</div></div>
  <div style={{opacity:ramp(t,6,8)}}>
   <div style={{position:'absolute',left:105,top:222,width:790}}><Pill color={C.sage}>本地电脑</Pill><h2>身份与卷面分析，<br/>留在本机。</h2><div className='privacy-card'><b>M1 / M2 / M3 + OCR / CNN</b><div>分区、定位、题号和涂黑识别</div></div><div className='privacy-card' style={{borderColor:C.sage}}><b>姓名、学号 → 本地大模型</b><div style={{fontSize:35}}>Qwen3.6 35B A3B</div><div style={{fontSize:31,color:C.sage}}>在自己电脑里读取身份信息</div></div><Note>原卷、身份信息、来源对应表保存在本地。</Note></div>
   <div style={{position:'absolute',left:1010,top:222,width:790}}><Pill color={C.orange}>联网云端 · 豆包手写转录</Pill><h2>只发答题区域，<br/>不带身份信息。</h2><div style={{display:'flex',gap:28,alignItems:'center'}}><Photo src={raw.grids[1].image} style={{width:270,height:270,border:'1px solid #c47943'}}/><div style={{fontSize:36,lineHeight:1.8}}>✓ 答题裁图、匿名编号<br/>✕ 学校名称<br/>✕ 学生姓名、学号</div></div><Note>豆包读取手写文字和公式，<br/>返回结果后由本地编号找回原题。</Note></div>
  </div>
 </AbsoluteFill>;
}

function Evidence(){
 const t=useCurrentFrame()/30;
 return <AbsoluteFill style={{opacity:ramp(t,0,.8)}}>
  <div style={{position:'absolute',left:110,top:220,right:110,display:'flex',alignItems:'center',justifyContent:'space-between'}}><Pill>2026.11.01 · 10页连续实测</Pill><div style={{fontSize:30,color:C.muted}}>已转正图片 · 含首次模型加载</div></div>
  <div style={{position:'absolute',left:110,top:315,width:810}}><Pill color={C.blue}>整批合计 · 10页</Pill><div className='metric'><span>全流程用时</span><b>36.8 <small>秒 / 批</small></b></div><div className='metric' style={{opacity:ramp(t,10,11)}}><span>API估算费用</span><b style={{color:C.orange}}>0.045 <small>元 / 批</small></b><div style={{fontSize:37,color:C.orange}}>约4分5厘</div></div></div>
  <div style={{position:'absolute',left:1000,top:315,width:810,paddingLeft:48,borderLeft:'2px solid #d5dccf',opacity:ramp(t,4,5)}}><Pill color={C.sage}>平均每页 · 整批总数 ÷ 10</Pill><div className='metric'><span>平均摊算用时</span><b>3.68 <small>秒 / 页</small></b></div><div className='metric' style={{opacity:ramp(t,14,15)}}><span>平均API费用</span><b style={{color:C.orange}}>0.0045 <small>元 / 页</small></b><div style={{fontSize:37,color:C.orange}}>约0.45分，平均不到1分钱</div></div></div>
  <div style={{position:'absolute',left:115,right:115,top:810,fontSize:30,lineHeight:1.6,color:C.muted}}>每页平均 = 整批合计 ÷ 10；单独处理一页的等待时间会变化。<br/>费用为测试批次的API用量估算。</div>
 </AbsoluteFill>;
}

function Closing(){
 const t=useCurrentFrame()/30;
 return <AbsoluteFill style={{opacity:ramp(t,0,.7)}}>
 <div style={{position:'absolute',left:110,top:280,display:'flex',gap:28}}>{[['M1','整卷分区','找到答题区域',C.sage],['M2','选择题','题号 + 涂黑识别',C.blue],['M3','手写题','逐题裁图 + 拼图转录',C.orange]].map(([n,label,text,color],i)=><div key={n} style={{width:535,padding:'35px 28px',borderTop:`3px solid ${color}`,opacity:ramp(t,i*.5,i*.5+.6)}}><div style={{fontSize:65,color,fontWeight:700}}>{n}</div><div style={{fontSize:55,fontWeight:700,marginTop:22}}>{label}</div><div style={{fontSize:37,color:C.muted,marginTop:25}}>{text}</div></div>)}</div>
 <div style={{position:'absolute',left:140,top:640,width:1640,padding:'35px 40px',background:'#fff9',border:'1px solid #d9dfd3',borderRadius:18,fontSize:47,color:C.sage,textAlign:'center'}}>身份留在本地，答案按编号整理。</div>
 </AbsoluteFill>;
}

function Subtitle({text}:{text:string}){
 return <>{text.split(/(蓝色|选择题|M2|B和C|A和D|B、C|A、D|橙色|填空和实验题|填空题|手写答题区|M3|灰蓝色|身份信息|姓名|学号|学校名称|本地)/g).map((part,i)=><span key={i} style={{color:/^(蓝色|选择题|M2|B和C|A和D|B、C|A、D)$/.test(part)?C.blue:/^(橙色|填空和实验题|填空题|手写答题区|M3)$/.test(part)?C.orange:/^(灰蓝色|身份信息|姓名|学号|学校名称|本地)$/.test(part)?C.sage:undefined}}>{part}</span>)}</>;
}

export const Film:React.FC=()=>{
 const t=useCurrentFrame()/30;
 const [fontsReady]=useState(()=>delayRender('等待统一的本地字体'));
 useEffect(()=>{
  Promise.all([['400','journey-regular.woff2'],['600','journey-bold.woff2'],['700','journey-bold.woff2']].map(async ([weight,file])=>{
   const font=new FontFace('Journey Sans',`url("${staticFile('assets/'+file)}")`,{weight});
   document.fonts.add(await font.load());
  })).then(()=>continueRender(fontsReady)).catch(cancelRender);
 },[fontsReady]);
 const chapter=t<40?'准备 · 整卷分区':t<108?'第一章 · 选择题':t<173?'第二章 · 填空与实验题':t<201?'隐私 · 身份留在本地':t<231?'联网 · 手写转录':t<255?'实测 · 整批与平均每页':'总结 · M1 / M2 / M3';
 const frame=useCurrentFrame();
 const caption=captions.find(c=>frame>=c.startFrame&&frame<c.endFrame);
 const active=Math.max(0,cuts.findIndex((v,i)=>i<10&&t>=v&&t<cuts[i+1]));
 return <AbsoluteFill style={{background:C.paper,color:C.ink,fontFamily:'"Journey Sans", "Microsoft YaHei", sans-serif'}}>
  <div style={{position:'absolute',inset:0,backgroundImage:'radial-gradient(#78917b18 1px, transparent 1px)',backgroundSize:'28px 28px'}}/>
  <div style={{position:'absolute',top:-500,right:-250,width:1500,height:1300,borderRadius:'50%',background:'radial-gradient(ellipse,#e1e8d17a,transparent 70%)'}}/>
  <div style={{position:'absolute',left:100,top:44,right:100,display:'flex',justifyContent:'space-between',alignItems:'center',fontSize:27,letterSpacing:2,color:C.muted}}><span>自动改卷 / 一张答题卡的旅程</span><span>{chapter}</span></div>
  <div style={{position:'absolute',left:100,top:105,fontSize:62,fontWeight:700,letterSpacing:1}}>{titleFor(t)}</div>
  <div data-scene-viewport style={{position:'absolute',inset:'190px 0 152px',overflow:'hidden'}}><div style={{position:'absolute',top:-190,width:1920,height:1080,transform:'scale(.94)',transformOrigin:'960px 190px'}}>
  <Sequence durationInFrames={4176} name='整卷 → M1 → M2 → 返回M1 → M3'><Journey/></Sequence>
  <Sequence from={4140} durationInFrames={1050} name='真实拼图 · 来源与编号'><Packing/></Sequence>
  <Sequence from={5190} durationInFrames={840} name='先强调隐私 · 本地与联网分工'><Privacy/></Sequence>
  <Sequence from={6030} durationInFrames={900} name='豆包API · 四并发与结果返回'><Cloud/></Sequence>
  <Sequence from={6930} durationInFrames={720} name='整批与平均每页'><Evidence/></Sequence>
  <Sequence from={7650} durationInFrames={240} name='结束 · M1 M2 M3'><Closing/></Sequence>
  </div></div>
  <div data-subtitle-band style={{position:'absolute',left:0,right:0,top:938,height:112,display:'flex',alignItems:'center',justifyContent:'center',padding:'0 100px',borderTop:'1px solid #d9dfd3',background:C.paper}}><div data-subtitle style={{fontSize:48,fontWeight:600,lineHeight:1.45,textAlign:'center',whiteSpace:'pre-line',color:t>=40&&t<108?C.blue:t>=108&&t<173||t>=201&&t<231?C.orange:t>=173&&t<201?C.sage:C.ink}}><Subtitle text={caption?.text??''}/></div></div>
  <div style={{position:'absolute',bottom:19,left:100,right:100,display:'flex',gap:9}}>{cuts.slice(0,10).map((start,i)=><div key={start} style={{height:4,flex:cuts[i+1]-start,background:i<=active?i>=4&&i<7?C.orange:C.blue:'#dce0d5',opacity:i===active?1:.6}}/>)}</div>
  <Audio src={staticFile('audio/narration.mp3')}/>
 </AbsoluteFill>;
};
export const MyComposition=()=> <Composition id='AnswerCardJourney' component={Film} durationInFrames={7890} fps={30} width={1920} height={1080}/>;



