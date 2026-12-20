"""Bounded live observations; deliberately does not infer string provenance."""
import threading


def _primitive(remote):
    kind = remote.get("type")
    if remote.get("subtype") == "null":
        return {"type": "null", "value": None}
    if kind not in ("string", "number", "boolean", "undefined", "bigint"):
        return None
    result = {"type": kind}
    if "unserializableValue" in remote:
        result["value"] = remote["unserializableValue"]
    elif "value" in remote:
        result["value"] = remote["value"]
    return result


def _array(cdp, session_id, remote, limit=512):
    if remote.get('subtype') != 'array' or not remote.get('objectId'):
        return None
    props = cdp.send('Runtime.getProperties', {'objectId': remote['objectId'],
                     'ownProperties': True}, session_id=session_id).get('result', [])
    values = {p['name']: _primitive(p.get('value', {})) for p in props if 'value' in p}
    length = values.get('length', {}).get('value') if values.get('length') else None
    if not isinstance(length, int) or length > limit:
        return None
    items = []
    for index in range(length):
        item = values.get(str(index))
        if item is None:
            return None
        items.append(item.get('value'))
    return {'type': 'array', 'value': items}


class StringTraceCollector:
    def __init__(self, engine):
        self.engine = engine
        if not hasattr(engine, "string_trace_lock"):
            engine.string_trace_lock = threading.Lock()

    def trace(self, enter, trigger=None, target_url=None, max_steps=100, timeout=10):
        """Observe one synchronous invocation in a selected target.

        The selected target's pause handlers are suspended for this exclusive operation.
        Other targets retain their handlers. Scopes are inspected using descriptors.
        """
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= 2000:
            raise ValueError("max_steps must be between 1 and 2000")
        if not isinstance(timeout, (int, float)) or not 0 < timeout <= 120:
            raise ValueError("timeout must be between 0 and 120 seconds")
        lock = self.engine.string_trace_lock
        if not lock.acquire(blocking=False):
            raise RuntimeError("A live string trace is already running")
        try:
            return self._trace(enter, trigger, target_url, max_steps, timeout)
        finally:
            lock.release()

    def _trace(self, enter, trigger, target_url, max_steps, timeout):
        engine, cdp = self.engine, self.engine.cdp
        sid = engine.resolve_session(target_url)
        artifact = {"version": 1, "mode": "live", "source": "", "source_name": enter,
                    "events": [], "observations": [], "result": None, "validation": None,
                    "gaps": ["Named primitive values and simple arrays at debugger pauses only; intermediate expressions are not observed.",
                             "No provenance edges are inferred from equal values.",
                             "Stepping changes timing; objects, buffers and accessors are not inspected.",
                             "One synchronous invocation only; async continuations are not followed."]}
        done, handler_lock = threading.Event(), threading.RLock()
        saved = list(cdp.handlers.get("Debugger.paused", []))
        state = {"active": False, "depth": None, "steps": 0, "bp": None, "stopping": False}
        source_id = None

        def finish(reason):
            artifact["stop_reason"] = reason
            state["active"] = False
            done.set()

        def on_pause(params, session=None):
            nonlocal source_id
            if session != sid:
                for handler in saved:
                    handler(params, session)
                return
            with handler_lock:
                if state["stopping"] or done.is_set():
                    cdp.send("Debugger.resume", session_id=sid)
                    return
                try:
                    frames = params.get("callFrames", [])
                    if not frames:
                        finish("no_frames")
                        cdp.send("Debugger.resume", session_id=sid)
                        return
                    if not state["active"]:
                        if state["bp"] not in params.get("hitBreakpoints", []):
                            for handler in saved:
                                handler(params, session)
                            return
                        state["active"], state["depth"] = True, len(frames)
                        source_id = frames[0]["location"]["scriptId"]
                        artifact["source"] = cdp.send("Debugger.getScriptSource", {"scriptId": source_id}, session_id=sid).get("scriptSource", "")
                        artifact["source_name"] = frames[0].get("url") or enter
                        cdp.send("Debugger.removeBreakpoint", {"breakpointId": state["bp"]}, session_id=sid)
                        state["bp"] = None
                    elif len(frames) < state["depth"]:
                        finish("left_function_without_return_value")
                        cdp.send("Debugger.resume", session_id=sid)
                        return
                    frame = frames[0]
                    location = {"line": frame["location"]["lineNumber"] + 1,
                                "column": frame["location"].get("columnNumber", 0)}
                    phase = "return" if "returnValue" in frame else "entry" if not state["steps"] else "step"
                    observation = {"phase": phase, "location": location, "function": frame.get("functionName"), "bindings": []}
                    def record(name, value):
                        if len(artifact["events"]) >= 10000:
                            raise RuntimeError("Live event budget exceeded")
                        if value["type"] == "string" and len(value.get("value", "")) > 4096:
                            value = {**value, "value": value["value"][:4096], "truncated": True}
                        event = {"id": "v" + str(len(artifact["events"])), "op": name,
                                 "inputs": [], "value": value, "location": location, "invocation": 1,
                                 "evidence": "observed-live", "step": state["steps"]}
                        artifact["events"].append(event)
                        return event["id"]
                    for scope in frame.get("scopeChain", []):
                        if scope.get("type") not in ("local", "closure", "block"):
                            continue
                        oid = scope.get("object", {}).get("objectId")
                        if not oid:
                            continue
                        props = cdp.send("Runtime.getProperties", {"objectId": oid, "ownProperties": True,
                                         "generatePreview": False}, session_id=sid).get("result", [])
                        if len(props) > 100 and "Scope property limit reached." not in artifact["gaps"]:
                            artifact["gaps"].append("Scope property limit reached.")
                        for prop in props[:100]:
                            if "value" not in prop:
                                continue
                            value = _primitive(prop["value"]) or _array(cdp, sid, prop["value"])
                            if value is None:
                                continue
                            if value["type"] == "string" and len(value.get("value", "")) > 4096:
                                value = {**value, "value": value["value"][:4096], "truncated": True}
                            observation["bindings"].append({"name": prop["name"], "scope": scope["type"], **value})
                            record("observe " + prop["name"], value)
                    if phase == "return":
                        value = _primitive(frame["returnValue"])
                        if value is not None:
                            artifact["result"] = record("return", value)
                        else:
                            artifact["gaps"].append("Return value is not a supported primitive.")
                    artifact["observations"].append(observation)
                    state["steps"] += 1
                    if phase == "return" or state["steps"] >= max_steps or params.get("reason") in ("exception", "promiseRejection"):
                        finish("returned" if phase == "return" else "step_budget" if state["steps"] >= max_steps else "exception")
                        cdp.send("Debugger.resume", session_id=sid)
                    else:
                        cdp.send("Debugger.stepOver", session_id=sid)
                except Exception as exc:
                    artifact["gaps"].append(str(exc))
                    finish("error")
                    try:
                        cdp.send("Debugger.resume", session_id=sid)
                    except Exception:
                        pass

        installed = False
        try:
            resolved = cdp.send("Runtime.evaluate", {"expression": enter, "throwOnSideEffect": True,
                                "generatePreview": False}, session_id=sid)
            function = resolved.get("result", {})
            if resolved.get("exceptionDetails") or function.get("type") != "function":
                raise ValueError("enter must resolve to a function without side effects")
            cdp.handlers["Debugger.paused"] = [on_pause]
            installed = True
            state["bp"] = cdp.send("Debugger.setBreakpointOnFunctionCall", {"objectId": function["objectId"]}, session_id=sid)["breakpointId"]
            if trigger:
                def run_trigger():
                    try:
                        response = cdp.send("Runtime.evaluate", {"expression": trigger, "returnByValue": False}, session_id=sid, timeout=timeout)
                        if response.get("exceptionDetails"):
                            artifact["gaps"].append("Trigger threw: " + response["exceptionDetails"].get("text", "exception"))
                    except Exception as exc:
                        artifact["gaps"].append("Trigger: " + str(exc))
                trigger_thread = threading.Thread(target=run_trigger, daemon=True)
                trigger_thread.start()
            if not done.wait(timeout):
                artifact["stop_reason"] = "timeout"
            artifact["steps"] = state["steps"]
            artifact["session"] = sid
            artifact["complete"] = artifact.get("stop_reason") == "returned"
            return artifact
        finally:
            with handler_lock:
                state["stopping"] = True
                if state["bp"]:
                    try:
                        cdp.send("Debugger.removeBreakpoint", {"breakpointId": state["bp"]}, session_id=sid)
                    except Exception:
                        pass
                if state["active"]:
                    try:
                        cdp.send("Debugger.resume", session_id=sid)
                    except Exception:
                        pass
                if installed:
                    cdp.handlers["Debugger.paused"] = saved
            if trigger and 'trigger_thread' in locals():
                trigger_thread.join(timeout=1)
