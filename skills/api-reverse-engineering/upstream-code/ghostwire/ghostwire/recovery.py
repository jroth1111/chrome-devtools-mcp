"""Request-led extraction of closure-held string payload producers."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading


class RecoveryError(RuntimeError):
    pass


def _parse(source, location, binding):
    node = shutil.which('node')
    if not node:
        raise RecoveryError('Node.js and npm ci are required')
    run = subprocess.run([node, str(Path(__file__).parent/'js/locate_encoder.cjs')],
                         input=json.dumps({'source':source,'binding':binding,'line':location['lineNumber'],
                                           'column':location.get('columnNumber',0)}),
                         text=True,capture_output=True,timeout=10)
    if run.returncode:
        raise RecoveryError('Could not resolve the payload initializer: '+run.stderr[-1200:])
    return json.loads(run.stdout)


def _read_simple(cdp, sid, value):
    if value.get('subtype') == 'null':
        return None
    if value.get('type') in ('string','number','boolean') and 'value' in value:
        return value['value']
    if value.get('subtype') == 'array':
        props = cdp.send('Runtime.getProperties',{'objectId':value['objectId'],'ownProperties':True},session_id=sid)['result']
        by_name={p['name']:p.get('value',{}) for p in props}
        size=by_name.get('length',{}).get('value',0)
        if size>2048:
            raise RecoveryError('Closure array is too large for this extractor')
        return [_read_simple(cdp,sid,by_name[str(i)]) for i in range(size)]
    if value.get('type') == 'object' and value.get('objectId'):
        props = cdp.send('Runtime.getProperties', {'objectId': value['objectId'],
                         'ownProperties': True}, session_id=sid)['result']
        if len(props) > 2048:
            raise RecoveryError('Closure object is too large for this extractor')
        result = {}
        for prop in props:
            if not prop.get('enumerable') or 'value' not in prop:
                continue
            result[prop['name']] = _read_simple(cdp, sid, prop['value'])
        return result
    raise RecoveryError('Unsupported closure state: '+str(value.get('description',value.get('type'))))


def _closure(cdp,sid,object_id,root_name):
    """Capture only lexical dependencies reachable from the selected function."""
    def function_source(oid):
        return cdp.send('Runtime.callFunctionOn',{'objectId':oid,
                 'functionDeclaration':'function(){return Function.prototype.toString.call(this)}',
                 'returnByValue':True},session_id=sid).get('result',{}).get('value')

    root_source=function_source(object_id)
    if not root_source or '[native code]' in root_source:
        raise RecoveryError('Function source is unavailable')
    bindings={root_name:{'kind':'function','source':root_source}}
    required=set(re.findall(r'\b[A-Za-z_$][A-Za-z0-9_$]*\b',root_source))-{root_name}
    available={}
    functions=[object_id]
    inspected_functions=set()
    inspected_scopes=set()
    while functions or any(name in available and name not in bindings for name in required):
        while functions:
            function_id=functions.pop()
            if function_id in inspected_functions:
                continue
            inspected_functions.add(function_id)
            if len(inspected_functions)>256:
                raise RecoveryError('Closure dependency graph exceeds the function budget')
            internals=cdp.send('Runtime.getProperties',{'objectId':function_id,'ownProperties':True},session_id=sid).get('internalProperties',[])
            scopes_id=next((p['value']['objectId'] for p in internals if p['name']=='[[Scopes]]'),None)
            if not scopes_id:
                continue
            scopes=cdp.send('Runtime.getProperties',{'objectId':scopes_id,'ownProperties':True},session_id=sid)['result']
            for scope in scopes:
                remote=scope.get('value',{})
                scope_id=remote.get('objectId')
                if not scope_id or scope_id in inspected_scopes or not remote.get('description','').startswith(('Closure','Script','Block')):
                    continue
                inspected_scopes.add(scope_id)
                props=cdp.send('Runtime.getProperties',{'objectId':scope_id,'ownProperties':True},session_id=sid)['result']
                for prop in props:
                    if re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$]*',prop['name']) and prop.get('value'):
                        available.setdefault(prop['name'],prop['value'])
        progress=False
        for name in list(required):
            if name in bindings or name not in available:
                continue
            value=available[name]
            if value.get('type')=='function':
                source=function_source(value['objectId'])
                if not source or '[native code]' in source:
                    continue
                bindings[name]={'kind':'function','source':source}
                required.update(re.findall(r'\b[A-Za-z_$][A-Za-z0-9_$]*\b',source))
                functions.append(value['objectId'])
            else:
                try:
                    bindings[name]={'kind':'value','value':_read_simple(cdp,sid,value)}
                except RecoveryError:
                    continue
            progress=True
        if not progress and not functions:
            break
    return bindings


def _candidate(bindings,callee,overrides=None):
    declarations=[]
    for name,binding in bindings.items():
        value='('+binding['source']+')' if binding['kind']=='function' else json.dumps((overrides or {}).get(name,binding['value']),ensure_ascii=True)
        declarations.append('const '+name+' = '+value+';')
    if callee not in bindings:
        raise RecoveryError('Encoder binding missing from its closure')
    return '(...args)=>{\n'+'\n'.join(declarations)+'\nreturn '+callee+'(...args);\n}'


def recover_request_encoder(inspector, url_substr, trigger, fresh_inputs=None, payload_field='payload', timeout=10,
                            expose_as=None):
    """Locate, extract, and verify a direct-call payload producer."""
    requests=[r for r in inspector.net.find(url_substr) if r.get('post')]
    if not requests:
        raise RecoveryError('First trigger the app action so Ghostwire captures its request')
    request=requests[-1]
    payload=json.loads(request['post'])[payload_field]
    if not isinstance(payload,str):
        raise RecoveryError('This PoC expects a string payload field')
    frames=request.get('initiator_frames',[])
    if not frames:
        raise RecoveryError('The request has no captured initiator locations')
    location=frames[0]
    sid=request['session'];cdp=inspector.engine.cdp
    script_id=location.get('scriptId')
    source=cdp.send('Debugger.getScriptSource',{'scriptId':script_id},session_id=sid)['scriptSource']
    ready=threading.Event();paused={};saved=list(cdp.handlers.get('Debugger.paused',[]));bp=None
    lock=inspector.engine.string_trace_lock
    if not lock.acquire(False):
        raise RecoveryError('Another trace is active')
    def on_pause(params,session=None):
        if session==sid and bp in params.get('hitBreakpoints',[]):
            paused.update(params);ready.set()
        else:
            for handler in saved:
                handler(params,session)
    try:
        cdp.handlers['Debugger.paused']=[on_pause]
        bp=cdp.send('Debugger.setBreakpoint',{'location':{'scriptId':script_id,'lineNumber':location['lineNumber'],
                        'columnNumber':location.get('columnNumber',0)}},session_id=sid)['breakpointId']
        cdp.send('Runtime.evaluate',{'expression':trigger},session_id=sid,wait=False)
        if not ready.wait(timeout):
            raise RecoveryError('Request callsite was not reached again')
        frame=paused['callFrames'][0]
        candidates=[]
        for scope in frame.get('scopeChain',[]):
            if scope['type'] not in ('local','block'):
                continue
            props=cdp.send('Runtime.getProperties',{'objectId':scope['object']['objectId'],'ownProperties':True},session_id=sid)['result']
            candidates.extend(p['name'] for p in props if p.get('value',{}).get('type')=='string' and p['value'].get('value')==payload)
        if len(candidates)!=1:
            raise RecoveryError(f'Expected one local holding the payload; found {candidates}. Inspect manually.')
        discovered=_parse(source,location,candidates[0])
        def evaluate(expression):
            result=cdp.send('Debugger.evaluateOnCallFrame',{'callFrameId':frame['callFrameId'],'expression':expression,
                    'throwOnSideEffect':True,'returnByValue':False},session_id=sid)
            if result.get('exceptionDetails'):
                raise RecoveryError('Could not inspect '+expression)
            return result['result']
        producer=evaluate(discovered['callee'])
        if producer.get('type')!='function':
            raise RecoveryError('Payload producer is not a function')
        if expose_as:
            if not re.fullmatch(r'[A-Za-z_$][A-Za-z0-9_$]*',expose_as):
                raise RecoveryError('expose_as must be a simple JavaScript identifier')
            exposed=cdp.send('Debugger.evaluateOnCallFrame',{'callFrameId':frame['callFrameId'],
                        'expression':'globalThis['+json.dumps(expose_as)+']='+discovered['callee'],
                        'returnByValue':False},session_id=sid)
            if exposed.get('exceptionDetails'):
                raise RecoveryError('Could not expose the recovered producer for live tracing')
        inputs=[_read_simple(cdp,sid,evaluate(arg)) for arg in discovered['arguments']]
        bindings=_closure(cdp,sid,producer['objectId'],discovered['callee'])
        simplified=subprocess.run([shutil.which('node'),str(Path(__file__).parent/'js/literalize.cjs')],
                                  input=json.dumps(bindings),text=True,capture_output=True,timeout=10)
        if simplified.returncode:
            raise RecoveryError('Runtime lookup simplification failed: '+simplified.stderr[-500:])
        simplification=json.loads(simplified.stdout)
        candidate=_candidate(simplification['bindings'],discovered['callee'])
    finally:
        if bp:
            try:cdp.send('Debugger.removeBreakpoint',{'breakpointId':bp},session_id=sid)
            except Exception:pass
        if paused:
            try:cdp.send('Debugger.resume',session_id=sid)
            except Exception:pass
        cdp.handlers['Debugger.paused']=saved
        lock.release()
    tests=[inputs]+list(fresh_inputs or [])
    expected=[payload]
    for args in tests[1:]:
        live=cdp.send('Runtime.callFunctionOn',{'objectId':producer['objectId'],
                  'functionDeclaration':'function(...args){return this(...args)}',
                  'arguments':[{'value':v} for v in args],'returnByValue':True},session_id=sid)
        if live.get('exceptionDetails') or live.get('result',{}).get('type')!='string':
            raise RecoveryError('A fresh live query failed; no verification claim made')
        expected.append(live['result']['value'])
    def compare(code):
        actual=inspector.oracle.run_candidate(code,tests)
        rows=[{'input':args,'expected':want,'actual':got,'matched':want==got} for args,want,got in zip(tests,expected,actual)]
        return {'matched':sum(r['matched'] for r in rows),'tested':len(rows),'cases':rows}
    verified=compare(candidate)
    static_arrays={a['name']:a['value'] for a in discovered['arrays'] if a['name'] in bindings and bindings[a['name']]['kind']=='value'}
    negative=compare(_candidate(bindings,discovered['callee'],static_arrays)) if static_arrays else None
    return {'request':request,'payload_binding':candidates[0],'producer':discovered['callee'],
            'initializer':discovered['call_source'],'handler_source':discovered['handler_source'],
            'script_source':source,'closure':bindings,'candidate':candidate,'verification':verified,
            'resolved_lookups':simplification['count'],
            'static_table_control':negative,'static_arrays':static_arrays,
            'limits':['Known local lab; a direct local initializer identifies the candidate producer.',
                      'Closure extraction supports this shared-scope fixture, not arbitrary nested closures or host state.',
                      'Passing captured and fresh cases is not proof of semantic equivalence.']}
