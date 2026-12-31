import React,{useEffect,useState} from 'react'; import {createRoot} from 'react-dom/client'; import {invoke} from '@tauri-apps/api/core';
type Info={name:string;version:string;platform:string;nativeRuntime:boolean;backendStatus:string};
const fallback:Info={name:'Agentoria Validation',version:'0.1.0',platform:'browser-preview',nativeRuntime:false,backendStatus:'placeholder'};
function App(){const [info,setInfo]=useState(fallback);useEffect(()=>{invoke<Info>('app_info').then(setInfo).catch(()=>setInfo(fallback));},[]);
return <main style={{fontFamily:'system-ui',maxWidth:720,margin:'48px auto',padding:24}}><h1>{info.name}</h1><dl><dt>Version</dt><dd>{info.version}</dd><dt>Platform</dt><dd>{info.platform}</dd><dt>Native runtime</dt><dd>{info.nativeRuntime?'available':'not available in preview'}</dd><dt>Backend</dt><dd>{info.backendStatus}</dd></dl></main>}
createRoot(document.getElementById('root')!).render(<React.StrictMode><App/></React.StrictMode>);
