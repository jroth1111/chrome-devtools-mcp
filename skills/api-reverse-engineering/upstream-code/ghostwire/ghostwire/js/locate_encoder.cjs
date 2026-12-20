const acorn = require('acorn');
const fs = require('node:fs');
const request = JSON.parse(fs.readFileSync(0,'utf8'));
const ast = acorn.parse(request.source,{ecmaVersion:'latest',locations:true});
let enclosing=null;const arrays=[];
const lines=request.source.split('\n');
const offset=lines.slice(0,request.line).reduce((n,s)=>n+s.length+1,0)+request.column;
function walk(n){
 if(!n||typeof n!=='object')return;
 if(['FunctionDeclaration','FunctionExpression','ArrowFunctionExpression'].includes(n.type)&&n.start<=offset&&offset<n.end&&(!enclosing||n.end-n.start<enclosing.end-enclosing.start))enclosing=n;
 if(n.type==='VariableDeclarator'&&n.id.type==='Identifier'&&n.init?.type==='ArrayExpression'&&n.init.elements.every(e=>e?.type==='Literal'))arrays.push({name:n.id.name,value:n.init.elements.map(e=>e.value)});
 for(const [k,v] of Object.entries(n)){if(k==='loc')continue;if(Array.isArray(v))v.forEach(walk);else if(v&&typeof v==='object')walk(v);}
}
walk(ast);
if(!enclosing)throw Error('No enclosing JavaScript function at the request location');
let initializer=null;
function local(n){if(!n||typeof n!=='object')return;if(n!==enclosing&&['FunctionDeclaration','FunctionExpression','ArrowFunctionExpression'].includes(n.type))return;
 if(n.type==='VariableDeclarator'&&n.id.name===request.binding)initializer=n.init;
 for(const [k,v] of Object.entries(n)){if(k==='loc')continue;if(Array.isArray(v))v.forEach(local);else if(v&&typeof v==='object')local(v);}}
local(enclosing);
if(initializer?.type!=='CallExpression'||initializer.callee.type!=='Identifier')throw Error('This PoC requires a local payload initialized by a direct function call');
process.stdout.write(JSON.stringify({callee:initializer.callee.name,arguments:initializer.arguments.map(n=>{if(n.type!=='Identifier'&&n.type!=='Literal')throw Error('Argument expression needs manual inspection');return request.source.slice(n.start,n.end);}),handler_source:request.source.slice(enclosing.start,enclosing.end),call_source:request.source.slice(initializer.start,initializer.end),arrays}));
