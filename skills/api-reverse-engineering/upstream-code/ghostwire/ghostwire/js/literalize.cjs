const acorn = require('acorn'), fs = require('node:fs');
const bindings = JSON.parse(fs.readFileSync(0, 'utf8'));
const parsed = new Map(), decoders = new Map();
let count = 0;
function walk(node, visit, ancestors = []) {
  if (!node || typeof node !== 'object' || !node.type) return;
  visit(node, ancestors);
  for (const value of Object.values(node)) {
    if (Array.isArray(value)) value.forEach(n => walk(n, visit, [...ancestors, node]));
    else if (value && typeof value === 'object') walk(value, visit, [...ancestors, node]);
  }
}
function shadows(fn, name, position) {
  let shadowed = false;
  walk(fn, (node, ancestors) => {
    if (/Function/.test(node.type) || node.type === 'ArrowFunctionExpression') {
      if (node.params.some(p => p.type !== 'Identifier')) { shadowed = true; return; }
      if (node.params.some(p => p.name === name) && position >= node.start && position < node.end) shadowed = true;
    }
    if (node.type === 'VariableDeclarator') {
      if (node.id.type !== 'Identifier') { shadowed = true; return; }
      if (node.id.name !== name) return;
      const declaration = ancestors[ancestors.length - 1];
      const scope = [...ancestors].reverse().find(a => declaration.kind === 'var'
        ? /Function/.test(a.type) || a.type === 'ArrowFunctionExpression'
        : ['BlockStatement', 'ForStatement', 'ForOfStatement', 'ForInStatement', 'SwitchStatement'].includes(a.type));
      if (!scope || position >= scope.start && position < scope.end) shadowed = true;
    }
    if (node.type === 'CatchClause' || node.type === 'ClassDeclaration' || node.type === 'FunctionDeclaration' && node !== fn) shadowed = true;
  });
  return shadowed;
}
for (const [name, b] of Object.entries(bindings)) if (b.kind === 'function')
  parsed.set(name, acorn.parse('(' + b.source + ')', {ecmaVersion: 'latest'}).body[0].expression);
for (const [name, fn] of parsed) {
  const ret = fn.body?.body;
  if (fn.params.length !== 1 || fn.params[0].type !== 'Identifier' || ret?.length !== 1 || ret[0].type !== 'ReturnStatement') continue;
  const m = ret[0].argument;
  if (m?.type !== 'MemberExpression' || !m.computed || m.object.type !== 'Identifier' || m.property.type !== 'Identifier' || m.property.name !== fn.params[0].name) continue;
  const table = bindings[m.object.name];
  if (table?.kind !== 'value' || !Array.isArray(table.value) || !table.value.every(v => typeof v === 'string') || shadows(fn, m.object.name, m.start)) continue;
  let unsafe = false;
  for (const [other, node] of parsed) if (other !== name) walk(node, n => {
    if (n.type === 'Identifier' && n.name === m.object.name && !shadows(node, n.name, n.start)) unsafe = true;
  });
  if (!unsafe) decoders.set(name, table.value);
}
for (const [name, fn] of parsed) {
  const patches = [];
  walk(fn, n => {
    if (n.type !== 'CallExpression' || n.callee.type !== 'Identifier' || !decoders.has(n.callee.name) || shadows(fn, n.callee.name, n.start) || n.arguments.length !== 1 || n.arguments[0].type !== 'Literal' || !Number.isInteger(n.arguments[0].value)) return;
    const value = decoders.get(n.callee.name)[n.arguments[0].value];
    if (typeof value === 'string') patches.push({start: n.start - 1, end: n.end - 1, text: JSON.stringify(value)});
  });
  let source = bindings[name].source;
  for (const p of patches.sort((a, b) => b.start - a.start)) source = source.slice(0, p.start) + p.text + source.slice(p.end);
  bindings[name] = {...bindings[name], source}; count += patches.length;
}
process.stdout.write(JSON.stringify({bindings, count}));
