import fs from 'node:fs';
const prefix='plugins.codex-app-tools@openai-bundled.mcp_servers.codex_app';
/** Preserve the App's tool selection and approval policy. Supply only the
 * App-local environment which stdio startup normally inherits. Never for QQ. */
export function desktopToolsConfig(config,{pipePath,nodePath}){
 if(!/^\\\\\.\\pipe\\codex-app-tools-[0-9a-f-]{36}$/.test(pipePath??'')||!nodePath)throw Error('desktop_tools_binding_unverified');
 const definition=JSON.parse(fs.readFileSync('C:/Users/LocalUser/.codex/plugins/cache/openai-bundled/codex-app-tools/26.1027.30824/.mcp.json','utf8')).mcpServers.codex_app;
 if(config?.[prefix+'.enabled']===false||config?.['mcp_servers.codex_app.enabled']===false)return {...config};
 const selected={};
 for(const key of ['enabled_tools','disabled_tools','tools','default_tools_approval_mode']){
  if(Object.hasOwn(config??{},prefix+'.'+key))selected[key]=config[prefix+'.'+key];
 }
 return {...config,[prefix+'.enabled']:false,'mcp_servers.codex_app':{...definition,...selected,enabled:true,env:{...definition.env,CODEX_APP_TOOLS_PIPE_PATH:pipePath,CODEX_MCP_NODE_PATH:nodePath}}};
}
export function currentDesktopToolsBinding(){
 const names=fs.readdirSync('\\\\.\\pipe\\').filter(x=>/^codex-app-tools-[0-9a-f-]{36}$/.test(x));
 if(names.length!==1)throw Error('desktop_tools_pipe_ambiguous');
 const nodePath='C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe';
 if(!fs.statSync(nodePath).isFile())throw Error('desktop_tools_runtime_unavailable');
 return {pipePath:'\\\\.\\pipe\\'+names[0],nodePath};
}
