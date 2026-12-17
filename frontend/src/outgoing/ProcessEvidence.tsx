import {useState} from "react";
import {useQuery} from "@tanstack/react-query";
import {apiRequest} from "../client";
import {useAuth} from "../auth";
import {formatDate} from "../navigation";
import "./process-evidence.css";

type FileRef = {kind:"attachment"|"chart";ref:string;sha256:string;parts:string[];name:string;size:number;station:string};
type Row = {row_key:string;test_name:string;started_at:string;ended_at:string;operator:string;station:string;verdict:string;actual_result:string;notes:string};
type Detail = {rows:Row[];projects:{row_key:string;name:string;display:string}[];files:FileRef[];missing:string[]};
type Point = [number,number|null,number|null,number|null,number,number,boolean];
type Chart = {test_type:string;started_at:string;duration_seconds:number|null;fault:string;
  metrics:Record<string,{minimum?:number;maximum?:number;mean?:number;valid?:number;missing?:number}>;
  trends:{label:string;key:string;unit:string;points:Point[]}[];events:{at:string;detail:unknown}[]};
const names:Record<string,string>={standing:"站立",walking:"行走",running:"跑步",stunt:"UFO 特技"};
const fmt=(x:number|null|undefined)=>x==null?"缺失":String(Number(x.toPrecision(5)));

async function digest(data:Uint8Array<ArrayBuffer>){
  const raw=await crypto.subtle.digest("SHA-256",data);
  return Array.from(new Uint8Array(raw),b=>b.toString(16).padStart(2,"0")).join("");
}
async function loadFile(path:string,file:FileRef,signal?:AbortSignal){
  if(file.size>64*1024*1024)throw Error("原件较大，请在上位机取回。");
  const data=new Uint8Array(file.size);
  let offset=0;
  for(const [i,key] of file.parts.entries()){
    const block=await apiRequest<{data:string}>(path+"/"+file.sha256+"/"+i,{signal,timeoutMs:30000});
    const bytes=Uint8Array.from(atob(block.data),s=>s.charCodeAt(0));
    if(await digest(bytes)!==key)throw Error("原件分块校验失败");
    data.set(bytes,offset);
    offset+=bytes.length;
  }
  if(offset!==file.size||await digest(data)!==file.sha256)throw Error("完整性校验失败");
  return data;
}

function Curve({data}:{data:Chart}){
  const [key,select]=useState("");
  const t=data.trends.find(x=>x.key===key)??data.trends[0];
  const stat=t?data.metrics[t.key]:undefined;
  const points=t?.points??[];
  const valid=points.flatMap(p=>p[1]==null?[]:[p[1]]);
  const lo=Math.min(...valid),hi=Math.max(...valid);
  const end=Math.max(...points.map(p=>p[0]),0);

  const dots=points.flatMap(([time,v,, ,,,breakBefore],i)=>{
    if(v===null)return [];
    const x=60+690*time/(end||1),y=hi===lo?93:160-134*(v-lo)/(hi-lo);
    const move=i===0||points[i-1][1]===null||breakBefore;
    return [{x,y,move,time,v}];
  });
  return <div className="process-curve">
    <strong>{names[data.test_type]??data.test_type} · {formatDate(data.started_at)} · {fmt(data.duration_seconds)} 秒</strong>
    {t&&<select value={t.key} aria-label="运动指标" onChange={e=>select(e.target.value)}>
      {data.trends.map(x=><option key={x.key} value={x.key}>{x.label||x.key} {x.unit}</option>)}</select>}
    {stat&&<p>最小 {fmt(stat.minimum)} · 均值 {fmt(stat.mean)} · 最大 {fmt(stat.maximum)} {t.unit} · 有效 {stat.valid??"未知"} · 缺失 {stat.missing??"未知"}</p>}
    {dots.length?<svg viewBox="0 0 780 198" role="img" aria-label="分段均值曲线，缺失处断开">
      <path d="M60 26H750 M60 93H750 M60 160H750" stroke="#d7e1ef"/>
      <text x="1" y="32">{fmt(hi)}</text><text x="1" y="162">{fmt(lo)}</text>
      <text x="60" y="186">0 s</text><text x="750" y="186" textAnchor="end">{fmt(end)} s</text>
      <path fill="none" stroke="currentColor" strokeWidth="2" d={dots.map(p=>(p.move?"M":"L")+p.x+" "+p.y).join(" ")}/>
      {dots.map((p,i)=><circle key={i} cx={p.x} cy={p.y} r={p.move?3:1.7} fill="currentColor">
        <title>{fmt(p.time)} 秒 · {fmt(p.v)} {t.unit}</title></circle>)}
    </svg>:<p>未取得有效曲线</p>}
    {data.fault&&<p role="alert">{data.fault}</p>}
    {data.events?.map((e,i)=><p key={i}>{formatDate(e.at)} · {JSON.stringify(e.detail)}</p>)}
  </div>;
}

function Asset({file,path}:{file:FileRef;path:string}){
  const [show,setShow]=useState(false);
  const {session}=useAuth();
  const query=useQuery({queryKey:["outgoing",session?.user.id,path,file.sha256],retry:false,gcTime:0,enabled:show,
    queryFn:async({signal})=>{
      const bytes=await loadFile(path,file,signal);
      if(file.kind==="chart")return {chart:JSON.parse(new TextDecoder().decode(bytes)) as Chart};
      const mime=bytes[0]===137&&bytes[1]===80?"image/png":bytes[0]===255&&bytes[1]===216?"image/jpeg":"";
      let b64="";
      for(let i=0;i<bytes.length;i+=24576)b64+=btoa(String.fromCharCode(...bytes.subarray(i,i+24576)));
      return {mime,url:"data:"+(mime||"application/octet-stream")+";base64,"+b64};
    }});
  return <div><button aria-expanded={show} onClick={()=>setShow(!show)}>{show?"收起":"查看"} · {file.station} · {file.name} · {file.ref.slice(0,8)}</button>
    {show&&(query.isError?<p role="alert">原件读取或校验失败，请重试或在上位机取回。</p>
      :!query.data?<p>正在读取并校验…</p>:query.data.chart?<Curve data={query.data.chart}/>
      :<div>{query.data.mime&&<img src={query.data.url} alt={file.name}/>}<a href={query.data.url} download={file.name}>下载附件</a></div>)}
  </div>;
}

export function ProcessEvidence({sn,n,close}:{sn:string;n:number;close:()=>void}){
  const {session}=useAuth();
  const path="/api/v1/factory/outgoing/ledger/"+encodeURIComponent(sn)+"/cycles/"+n+"/evidence";
  const {data,isError,refetch}=useQuery({queryKey:["outgoing",session?.user.id,path],retry:false,gcTime:0,
    queryFn:({signal})=>apiRequest<Detail>(path,{signal,timeoutMs:30000})});
  return <section className="process-evidence">
    <div><button onClick={close}>收起详情</button> <button onClick={()=>void refetch()}>刷新详情</button></div>
    <h3>{sn} · 第 {n} 轮 · 过程证据</h3>
    <p>仅显示已同步的实测与复测历史。未提交的数据不计入正式统计。</p>
    {isError?<p role="alert">未能读取该轮证据，请重试。</p>:!data?<p>正在读取…</p>:<>
      {data.missing.map((m,i)=><p role="alert" key={i}>{m}</p>)}
      {data.projects.map(p=>{
        const rows=data.rows.filter(r=>r.row_key===p.row_key||r.row_key.startsWith(p.row_key+"/"));
        return <details key={p.row_key}><summary>{p.row_key} · {p.name} · {p.display} · {rows.length} 条明细</summary>
          {!rows.length&&<p>缺少实测数据</p>}
          {rows.map((r,i)=><article key={i}>
            <strong>{r.row_key} · {r.test_name} · {r.verdict||"结论未填"}</strong>
            <p>{r.station} · {r.operator||"测试人未填"} · {r.started_at||"开始时间缺失"} 至 {r.ended_at||"结束时间缺失"}</p>
            <pre>{r.actual_result||"缺少实测数据"}</pre>{r.notes&&<p>备注 · {r.notes}</p>}
          </article>)}</details>;
      })}
      <h4>运动曲线、事件与附件</h4>
      {data.files.length?data.files.map(f=><Asset key={f.ref+f.sha256} path={path} file={f}/>):<p>本轮尚无曲线或附件原件</p>}
    </>}
  </section>;
}
